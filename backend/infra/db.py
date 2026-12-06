import json
import re
import sqlite3
from collections import deque
from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from threading import Lock
from weakref import WeakSet

from backend.core.bundler import draft_title
from backend.core.models import ORDER_LABEL, PAYMENT_LABEL, ExpenseItem, SourceFile

SCHEMA_VERSION = 18
PROJECTION_VERSION = 1
_REVISION_TABLES = (
    "sources", "recognition_jobs", "attachments", "expenses", "captures",
    "ignored_candidates", "transactions", "bundle_rejections",
    "bundle_group_rejections", "bundle_group_members_rejected",
    "bundle_coverage", "auto_bundle_members", "payout_reconciliations",
)
_EXPENSE_SNAPSHOT_TABLES = (
    "sources", "expenses", "attachments", "transactions", "auto_bundle_members", "bundle_coverage",
)
_REQUIRED_TABLES = frozenset({
    "workspace_revision", "runtime_meta", "text_llm_usage", "text_llm_cache",
    "sources", "source_epochs", "source_cleanups", "cleanup_obligations",
    "expenses", "attachments", "ignored_candidates",
    "retired_copies", "retired_originals", "retired_ocr_staging", "preview_bindings",
    "payout_reconciliations", "transactions", "bundle_rejections",
    "bundle_group_rejections", "bundle_group_members_rejected",
    "bundle_coverage", "auto_bundle_members", "devices", "captures",
    "pairing_codes", "browser_tokens", "pairing_failures", "recognition_jobs",
})
_REQUIRED_INDEXES = frozenset({
    "attachments_by_copy", "attachments_by_file", "attachments_by_transaction",
    "transactions_by_expense", "jobs_by_status", "jobs_by_sha256",
    "captures_by_received", "captures_by_material", "captures_by_origin",
    "source_cleanups_by_sha", "cleanup_obligations_by_target",
})
_CORE_TRIGGER_DEFS = {
    "retire_replaced_copy": (
        "CREATE TRIGGER retire_replaced_copy AFTER UPDATE OF copy_hash ON attachments "
        "WHEN OLD.copy_hash IS NOT NULL AND OLD.copy_hash IS NOT NEW.copy_hash BEGIN "
        "INSERT OR IGNORE INTO retired_copies VALUES (OLD.copy_hash); END"
    ),
    "retire_removed_copy": (
        "CREATE TRIGGER retire_removed_copy AFTER DELETE ON attachments "
        "WHEN OLD.copy_hash IS NOT NULL BEGIN "
        "INSERT OR IGNORE INTO retired_copies VALUES (OLD.copy_hash); END"
    ),
    "invalidate_statement_summary": (
        "CREATE TRIGGER invalidate_statement_summary AFTER UPDATE OF title,expense_date ON expenses "
        "WHEN OLD.title IS NOT NEW.title OR OLD.expense_date IS NOT NEW.expense_date BEGIN "
        "UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE expense_id=NEW.id AND copy_mode='standalone'; END"
    ),
    "invalidate_moved_statement": (
        "CREATE TRIGGER invalidate_moved_statement AFTER UPDATE OF expense_id ON attachments "
        "WHEN OLD.expense_id != NEW.expense_id AND NEW.copy_hash IS NOT NULL AND "
        "(NEW.copy_mode='standalone' OR EXISTS (SELECT 1 FROM attachments "
        "WHERE expense_id=NEW.expense_id AND copy_mode='standalone')) BEGIN "
        "UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE expense_id=NEW.expense_id AND sha256=NEW.sha256; END"
    ),
    "expense_amount_version": (
        "CREATE TRIGGER expense_amount_version AFTER UPDATE OF "
        "manual_amount_cents,claim_amount_cents,confirmed_amount_cents,submitted_amount_cents ON expenses "
        "WHEN OLD.manual_amount_cents IS NOT NEW.manual_amount_cents "
        "OR OLD.claim_amount_cents IS NOT NEW.claim_amount_cents "
        "OR OLD.confirmed_amount_cents IS NOT NEW.confirmed_amount_cents "
        "OR OLD.submitted_amount_cents IS NOT NEW.submitted_amount_cents "
        "BEGIN UPDATE expenses SET amount_version=amount_version+1 WHERE id=NEW.id; END"
    ),
    "clear_reimported_retired_original": (
        "CREATE TRIGGER clear_reimported_retired_original AFTER INSERT ON sources BEGIN "
        "DELETE FROM retired_originals WHERE sha256=NEW.sha256; "
        "UPDATE source_cleanups SET completed=1 WHERE completed=0 AND sha256=NEW.sha256 "
        "AND EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND co.kind='original' AND co.digest=NEW.sha256) "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND NOT (co.kind='original' AND co.digest=NEW.sha256)); "
        "DELETE FROM cleanup_obligations WHERE kind='original' AND digest=NEW.sha256; END"
    ),
    "claim_active_copy_insert": (
        "CREATE TRIGGER claim_active_copy_insert AFTER INSERT ON attachments "
        "WHEN NEW.copy_hash IS NOT NULL BEGIN "
        "DELETE FROM retired_copies WHERE digest=NEW.copy_hash; "
        "UPDATE source_cleanups SET completed=1 WHERE completed=0 "
        "AND EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND co.kind='copy' AND co.digest=NEW.copy_hash) "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND NOT (co.kind='copy' AND co.digest=NEW.copy_hash)); "
        "DELETE FROM cleanup_obligations WHERE kind='copy' AND digest=NEW.copy_hash; END"
    ),
    "claim_active_copy_update": (
        "CREATE TRIGGER claim_active_copy_update AFTER UPDATE OF copy_hash ON attachments "
        "WHEN NEW.copy_hash IS NOT NULL AND OLD.copy_hash IS NOT NEW.copy_hash BEGIN "
        "DELETE FROM retired_copies WHERE digest=NEW.copy_hash; "
        "UPDATE source_cleanups SET completed=1 WHERE completed=0 "
        "AND EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND co.kind='copy' AND co.digest=NEW.copy_hash) "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND NOT (co.kind='copy' AND co.digest=NEW.copy_hash)); "
        "DELETE FROM cleanup_obligations WHERE kind='copy' AND digest=NEW.copy_hash; END"
    ),
    "claim_active_ocr_insert": (
        "CREATE TRIGGER claim_active_ocr_insert AFTER INSERT ON recognition_jobs "
        "WHEN NEW.ocr_copy_hash IS NOT NULL AND NEW.status IN ('queued', 'running') BEGIN "
        "DELETE FROM retired_ocr_staging WHERE digest=NEW.ocr_copy_hash; "
        "UPDATE source_cleanups SET completed=1 WHERE completed=0 "
        "AND EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND co.kind='ocr' AND co.digest=NEW.ocr_copy_hash) "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND NOT (co.kind='ocr' AND co.digest=NEW.ocr_copy_hash)); "
        "DELETE FROM cleanup_obligations WHERE kind='ocr' AND digest=NEW.ocr_copy_hash; END"
    ),
    "claim_active_ocr_update": (
        "CREATE TRIGGER claim_active_ocr_update AFTER UPDATE OF ocr_copy_hash, status ON recognition_jobs "
        "WHEN NEW.ocr_copy_hash IS NOT NULL AND NEW.status IN ('queued', 'running') BEGIN "
        "DELETE FROM retired_ocr_staging WHERE digest=NEW.ocr_copy_hash; "
        "UPDATE source_cleanups SET completed=1 WHERE completed=0 "
        "AND EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND co.kind='ocr' AND co.digest=NEW.ocr_copy_hash) "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id AND NOT (co.kind='ocr' AND co.digest=NEW.ocr_copy_hash)); "
        "DELETE FROM cleanup_obligations WHERE kind='ocr' AND digest=NEW.ocr_copy_hash; END"
    ),
    "assign_source_import_epoch": (
        "CREATE TRIGGER assign_source_import_epoch AFTER INSERT ON sources BEGIN "
        "INSERT INTO runtime_meta(key, int_value) VALUES ('next_import_epoch', 1) "
        "ON CONFLICT(key) DO UPDATE SET int_value=int_value+1; "
        "INSERT OR REPLACE INTO source_epochs(sha256, import_epoch) "
        "VALUES (NEW.sha256, (SELECT int_value FROM runtime_meta WHERE key='next_import_epoch')); END"
    ),
}


def _build_revision_triggers() -> dict[str, str]:
    defs: dict[str, str] = {}
    for table in _REVISION_TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            name = f"revision_{table}_{event}"
            defs[name] = (
                f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                "BEGIN UPDATE workspace_revision SET revision=revision+1 WHERE id=1; END"
            )
    for event in ("INSERT", "UPDATE", "DELETE"):
        name = f"domain_sources_{event}"
        defs[name] = (
            f"CREATE TRIGGER {name} AFTER {event} ON sources "
            "BEGIN UPDATE runtime_meta SET int_value=int_value+1 WHERE key='sources_rev'; END"
        )
    for table in _EXPENSE_SNAPSHOT_TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            name = f"domain_expenses_{table}_{event}"
            defs[name] = (
                f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                "BEGIN UPDATE runtime_meta SET int_value=int_value+1 WHERE key='expenses_rev'; END"
            )
    return defs


_MANAGED_TRIGGERS = {**_CORE_TRIGGER_DEFS, **_build_revision_triggers()}


def _normalize_sql(sql: str | None) -> str:
    return " ".join((sql or "").split()).rstrip(";")


_EXPECTED_TRIGGER_SQL = {
    name: _normalize_sql(stmt)
    for name, stmt in _MANAGED_TRIGGERS.items()
}
_SCHEMA_FP_INT = int.from_bytes(
    sha256(
        (
            "schema_rev:r12\n"
            + "tables:" + ",".join(sorted(_REQUIRED_TABLES)) + "\n"
            + "indexes:" + ",".join(sorted(_REQUIRED_INDEXES)) + "\n"
            + "\n".join(f"{k}:{v}" for k, v in sorted(_EXPECTED_TRIGGER_SQL.items()))
        ).encode("utf-8")
    ).digest()[:4],
    "big",
) & 0x7FFF_FFFF
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _invalid_hex_sql(col: str) -> str:
    return (
        f"typeof({col}) != 'text' OR instr({col}, char(0)) > 0 "
        f"OR length({col}) != 64 OR {col} GLOB '*[^0-9a-f]*'"
    )


_CORRUPT_RETIRED_PROBE_SQL = (
    f"SELECT 1 FROM retired_copies WHERE {_invalid_hex_sql('digest')} "
    f"UNION ALL SELECT 1 FROM retired_ocr_staging WHERE {_invalid_hex_sql('digest')} "
    f"UNION ALL SELECT 1 FROM retired_originals WHERE {_invalid_hex_sql('sha256')} "
    "OR typeof(import_epoch) != 'integer' OR import_epoch < 0 "
    f"UNION ALL SELECT 1 FROM cleanup_obligations WHERE {_invalid_hex_sql('digest')} "
    "OR typeof(kind) != 'text' OR instr(kind, char(0)) > 0 OR kind NOT IN ('original', 'copy', 'ocr') "
    "LIMIT 1"
)


def prune_corrupt_retired_rows(db: sqlite3.Connection) -> None:
    db.execute(f"DELETE FROM retired_copies WHERE {_invalid_hex_sql('digest')}")
    db.execute(f"DELETE FROM retired_ocr_staging WHERE {_invalid_hex_sql('digest')}")
    db.execute(f"DELETE FROM retired_originals WHERE {_invalid_hex_sql('sha256')}")
    db.execute(
        "UPDATE retired_originals SET import_epoch = 0 "
        "WHERE typeof(import_epoch) != 'integer' OR import_epoch < 0"
    )
    db.execute(
        f"DELETE FROM cleanup_obligations WHERE {_invalid_hex_sql('digest')} "
        "OR typeof(kind) != 'text' OR instr(kind, char(0)) > 0 OR kind NOT IN ('original', 'copy', 'ocr')"
    )


def settle_completed_cleanups(db: sqlite3.Connection) -> None:
    db.execute(
        "UPDATE source_cleanups SET completed=1 WHERE completed=0 "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_obligations co WHERE co.cleanup_id=source_cleanups.cleanup_id)"
    )
_LIVE_DATABASES: WeakSet["Database"] = WeakSet()
_LIVE_GUARD = Lock()


def close_databases_under(directory: Path) -> None:
    root = Path(directory).resolve()
    with _LIVE_GUARD:
        dbs = list(_LIVE_DATABASES)
    for db in dbs:
        try:
            if db.location.resolve().is_relative_to(root):
                db.close()
        except OSError:
            db.close()
_TEXT_LLM_CACHE = """
CREATE TABLE IF NOT EXISTS text_llm_cache (
    text_sha256 TEXT NOT NULL, prompt_version TEXT NOT NULL, model TEXT NOT NULL, base_url TEXT NOT NULL,
    selection_json TEXT NOT NULL, PRIMARY KEY(text_sha256, prompt_version, model, base_url)
);
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_revision (
    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO workspace_revision VALUES (1,0);
CREATE TABLE IF NOT EXISTS runtime_meta (
    key TEXT PRIMARY KEY, int_value INTEGER NOT NULL
);
INSERT OR IGNORE INTO runtime_meta VALUES ('sources_rev', 0), ('expenses_rev', 0), ('next_import_epoch', 0);
CREATE TABLE IF NOT EXISTS text_llm_usage (
    month TEXT PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0, cache_hits INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, estimated_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sources (
    sha256 TEXT PRIMARY KEY, role TEXT NOT NULL, parse_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS expenses (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL,
    claim_amount_cents INTEGER NOT NULL CHECK(claim_amount_cents >= 0),
    reason TEXT NOT NULL, expense_date TEXT,
    amount_source TEXT NOT NULL DEFAULT 'manual', auto_created INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS attachments (
    expense_id TEXT NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL REFERENCES sources(sha256),
    allocation_cents INTEGER CHECK(allocation_cents >= 0),
    copy_hash TEXT, copy_mode TEXT,
    PRIMARY KEY(expense_id, sha256)
);
CREATE TABLE IF NOT EXISTS ignored_candidates (
    expense_id TEXT NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL REFERENCES sources(sha256) ON DELETE CASCADE,
    PRIMARY KEY(expense_id, sha256)
);
CREATE TABLE IF NOT EXISTS retired_copies (digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS retired_originals (
    sha256 TEXT PRIMARY KEY,
    import_epoch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS retired_ocr_staging (digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS source_epochs (
    sha256 TEXT PRIMARY KEY REFERENCES sources(sha256) ON DELETE CASCADE,
    import_epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS source_cleanups (
    cleanup_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL,
    import_epoch INTEGER NOT NULL,
    op_id TEXT UNIQUE,
    copies_json TEXT NOT NULL,
    ocr_json TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS source_cleanups_by_sha ON source_cleanups(sha256, completed);
CREATE TABLE IF NOT EXISTS cleanup_obligations (
    cleanup_id INTEGER NOT NULL REFERENCES source_cleanups(cleanup_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('original', 'copy', 'ocr')),
    digest TEXT NOT NULL,
    PRIMARY KEY(cleanup_id, kind, digest)
);
CREATE INDEX IF NOT EXISTS cleanup_obligations_by_target ON cleanup_obligations(kind, digest);
CREATE TABLE IF NOT EXISTS preview_bindings (
    source_sha TEXT NOT NULL,
    variant TEXT NOT NULL,
    blob_sha TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    PRIMARY KEY(source_sha, variant)
);
CREATE TABLE IF NOT EXISTS payout_reconciliations (
    idempotency_key TEXT PRIMARY KEY NOT NULL,
    received_amount_cents INTEGER NOT NULL CHECK(received_amount_cents BETWEEN 0 AND 999999999999),
    matched_items_json TEXT NOT NULL,
    difference_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS retire_replaced_copy AFTER UPDATE OF copy_hash ON attachments
WHEN OLD.copy_hash IS NOT NULL AND OLD.copy_hash IS NOT NEW.copy_hash BEGIN
    INSERT OR IGNORE INTO retired_copies VALUES (OLD.copy_hash);
END;
CREATE TRIGGER IF NOT EXISTS retire_removed_copy AFTER DELETE ON attachments
WHEN OLD.copy_hash IS NOT NULL BEGIN
    INSERT OR IGNORE INTO retired_copies VALUES (OLD.copy_hash);
END;
CREATE INDEX IF NOT EXISTS attachments_by_copy ON attachments(copy_hash);
CREATE INDEX IF NOT EXISTS attachments_by_file ON attachments(sha256);
CREATE TRIGGER IF NOT EXISTS invalidate_statement_summary AFTER UPDATE OF title,expense_date ON expenses
WHEN OLD.title IS NOT NEW.title OR OLD.expense_date IS NOT NEW.expense_date BEGIN
    UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE expense_id=NEW.id AND copy_mode='standalone';
END;
CREATE TRIGGER IF NOT EXISTS invalidate_moved_statement AFTER UPDATE OF expense_id ON attachments
WHEN OLD.expense_id != NEW.expense_id AND NEW.copy_hash IS NOT NULL AND
    (NEW.copy_mode='standalone' OR EXISTS (SELECT 1 FROM attachments
        WHERE expense_id=NEW.expense_id AND copy_mode='standalone')) BEGIN
    UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE expense_id=NEW.expense_id AND sha256=NEW.sha256;
END;
CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY, expense_id TEXT NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
    legacy INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS transactions_by_expense ON transactions(expense_id);
CREATE TABLE IF NOT EXISTS bundle_rejections (
    left_sha TEXT NOT NULL REFERENCES sources(sha256),
    right_sha TEXT NOT NULL REFERENCES sources(sha256),
    decision TEXT NOT NULL, PRIMARY KEY(left_sha, right_sha), CHECK(left_sha < right_sha)
);
CREATE TABLE IF NOT EXISTS bundle_group_rejections (group_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS bundle_group_members_rejected (
    group_key TEXT NOT NULL REFERENCES bundle_group_rejections(group_key) ON DELETE CASCADE,
    sha256 TEXT NOT NULL, PRIMARY KEY(group_key,sha256)
);
CREATE TABLE IF NOT EXISTS bundle_coverage (
    payment_sha TEXT NOT NULL REFERENCES sources(sha256) ON DELETE CASCADE,
    invoice_sha TEXT NOT NULL REFERENCES sources(sha256) ON DELETE CASCADE,
    PRIMARY KEY(payment_sha, invoice_sha)
);
CREATE TABLE IF NOT EXISTS auto_bundle_members (
    sha256 TEXT PRIMARY KEY REFERENCES sources(sha256) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS captures (
    capture_id TEXT PRIMARY KEY,
    device_id TEXT REFERENCES devices(device_id),
    sha256 TEXT NOT NULL REFERENCES sources(sha256),
    size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
    original_name TEXT NOT NULL,
    format TEXT NOT NULL,
    group_mode TEXT NOT NULL,
    expense_id TEXT REFERENCES expenses(id) ON DELETE SET NULL,
    received_at TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'local',
    receipt_json TEXT,
    auto_handled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pairing_codes (
    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    code_hash TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY(device_id, kind)
);
CREATE TABLE IF NOT EXISTS browser_tokens (
    token_hash TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS pairing_failures (
    peer TEXT PRIMARY KEY, failures INTEGER NOT NULL, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS recognition_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL REFERENCES sources(sha256),
    capture_id TEXT REFERENCES captures(capture_id) ON DELETE SET NULL,
    ocr_copy_hash TEXT,
    text_role_check INTEGER NOT NULL DEFAULT 0,
    text_only INTEGER NOT NULL DEFAULT 0,
    title_only INTEGER NOT NULL DEFAULT 0,
    local_repair INTEGER NOT NULL DEFAULT 0,
    orientation_version INTEGER,
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_by_status ON recognition_jobs(status, id);
CREATE INDEX IF NOT EXISTS jobs_by_sha256 ON recognition_jobs(sha256, id);
CREATE INDEX IF NOT EXISTS captures_by_received ON captures(received_at);
CREATE INDEX IF NOT EXISTS captures_by_material ON captures(sha256, group_mode);
"""


class MissingRecord(Exception):
    pass


class Database:
    def __init__(self, location: Path, *, pool_size: int = 0):
        self.location = location
        self._pool_size = max(0, pool_size)
        self._pool: deque[sqlite3.Connection] = deque()
        self._pool_lock = Lock()
        self.init_epoch = 0
        self.has_revision_triggers = False
        with _LIVE_GUARD:
            _LIVE_DATABASES.add(self)

    def set_pool_size(self, pool_size: int) -> None:
        size = max(0, pool_size)
        to_close: list[sqlite3.Connection] = []
        with self._pool_lock:
            if size == 0:
                self.init_epoch += 1
            self._pool_size = size
            while len(self._pool) > size:
                to_close.append(self._pool.pop())
        for conn in to_close:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._pool_lock:
            self.init_epoch += 1
            conns = list(self._pool)
            self._pool.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def _open_connection(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.location, timeout=20, check_same_thread=False, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA cache_size=-8000")
        return db

    def initialize(self):
        self.close()
        self.location.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.location, timeout=20)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            user_ver = db.execute("PRAGMA user_version").fetchone()[0]
            if user_ver > SCHEMA_VERSION:
                raise ValueError("数据库版本超过本程序支持范围")
            if user_ver == SCHEMA_VERSION:
                master_rows = db.execute(
                    "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'trigger', 'index')"
                ).fetchall()
                tables = {name for kind, name, _ in master_rows if kind == "table"}
                indexes = {name for kind, name, _ in master_rows if kind == "index"}
                triggers = {name: _normalize_sql(sql) for kind, name, sql in master_rows if kind == "trigger"}
                schema_ok = (
                    _REQUIRED_TABLES.issubset(tables)
                    and _REQUIRED_INDEXES.issubset(indexes)
                    and all(triggers.get(name) == expected for name, expected in _EXPECTED_TRIGGER_SQL.items())
                )
                if schema_ok:
                    meta_rows = dict(db.execute(
                        "SELECT key, int_value FROM runtime_meta "
                        "WHERE key IN ('schema_fp', 'sources_rev', 'expenses_rev', 'next_import_epoch', 'obligations_seeded')"
                    ).fetchall())
                    has_rev_row = db.execute("SELECT 1 FROM workspace_revision WHERE id=1").fetchone() is not None
                    if (has_rev_row and meta_rows.get("schema_fp") == _SCHEMA_FP_INT
                            and meta_rows.get("obligations_seeded") == 6
                            and "sources_rev" in meta_rows and "expenses_rev" in meta_rows
                            and "next_import_epoch" in meta_rows):
                        if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                            db.execute("PRAGMA journal_mode=WAL")
                        has_corrupt_retired = db.execute(_CORRUPT_RETIRED_PROBE_SQL).fetchone()
                        has_running = db.execute("SELECT 1 FROM recognition_jobs WHERE status='running' LIMIT 1").fetchone()
                        if has_corrupt_retired or has_running:
                            with db:
                                db.execute("BEGIN IMMEDIATE")
                                if has_corrupt_retired:
                                    prune_corrupt_retired_rows(db)
                                    settle_completed_cleanups(db)
                                if has_running:
                                    db.execute("UPDATE recognition_jobs SET status='queued' WHERE status='running'")
                        self.has_revision_triggers = True
                        return
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            with db:
                db.execute("BEGIN IMMEDIATE")
                cache_columns = {r[1] for r in db.execute("PRAGMA table_info(text_llm_cache)")}
                if cache_columns and "base_url" not in cache_columns:
                    # V11 recorded no provider identity. No old row can safely be
                    # attributed to the currently configured endpoint after a restore.
                    db.execute("DROP TABLE text_llm_cache")
                db.execute(_TEXT_LLM_CACHE)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_pairing'").fetchone():
                    db.execute("""INSERT INTO pairing_codes SELECT device_id, 'link', code_hash, expires_at
                                  FROM device_pairing WHERE code_hash IS NOT NULL""")
                    db.execute("""INSERT INTO browser_tokens SELECT browser_hash, device_id
                                  FROM device_pairing WHERE browser_hash IS NOT NULL""")
                    db.execute("DROP TABLE device_pairing")
                # table_xinfo includes the generated effective lock on subsequent starts.
                expense_columns = {r[1] for r in db.execute("PRAGMA table_xinfo(expenses)")}
                if "sealed" in expense_columns and "legacy_sealed" not in expense_columns:
                    db.execute("ALTER TABLE expenses RENAME COLUMN sealed TO legacy_sealed")
                    expense_columns.remove("sealed")
                    expense_columns.add("legacy_sealed")
                if "amount_source" not in expense_columns:
                    db.execute("ALTER TABLE expenses ADD COLUMN amount_source TEXT NOT NULL DEFAULT 'manual'")
                if "auto_created" not in expense_columns:
                    db.execute("ALTER TABLE expenses ADD COLUMN auto_created INTEGER NOT NULL DEFAULT 0")
                for column, definition in (
                    ("title_locked", "INTEGER NOT NULL DEFAULT 0"), ("category_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("reason_locked", "INTEGER NOT NULL DEFAULT 0"), ("legacy_sealed", "INTEGER NOT NULL DEFAULT 0"),
                    ("expense_date_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("progress", "TEXT NOT NULL DEFAULT 'unsubmitted' CHECK(progress IN ('unsubmitted','submitted','reimbursed'))"),
                    ("submitted_amount_cents", "INTEGER CHECK(submitted_amount_cents BETWEEN 0 AND 999999999999)"),
                    ("submitted_at", "TEXT"), ("reimbursed_at", "TEXT"),
                    ("state_version", "INTEGER NOT NULL DEFAULT 0"), ("amount_version", "INTEGER NOT NULL DEFAULT 0"),
                    ("sealed", "INTEGER GENERATED ALWAYS AS (legacy_sealed OR progress != 'unsubmitted') VIRTUAL"),
                    ("amount_locked", "INTEGER NOT NULL DEFAULT 0"), ("lock_evidence", "TEXT NOT NULL DEFAULT ''"), ("manual_amount_cents", "INTEGER"),
                    ("confirmed_amount_cents", "INTEGER"), ("payment_state", "TEXT NOT NULL DEFAULT 'missing'"),
                    ("payment_warning", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if column not in expense_columns:
                        db.execute(f"ALTER TABLE expenses ADD COLUMN {column} {definition}")
                if "manual_amount_cents" not in expense_columns:
                    db.execute("UPDATE expenses SET manual_amount_cents=claim_amount_cents WHERE auto_created=0 OR amount_source='manual'")
                if "expense_date_locked" not in expense_columns:
                    db.execute("UPDATE expenses SET expense_date_locked=1 WHERE NOT auto_created AND expense_date IS NOT NULL")
                    for item_id, exp_date in db.execute("SELECT id, expense_date FROM expenses WHERE auto_created").fetchall():
                        originals = [SourceFile.model_validate_json(r[0]) for r in db.execute(
                            "SELECT parse_json FROM sources JOIN attachments USING(sha256) WHERE expense_id=?", (item_id,))]
                        derived = min((s.event_date.isoformat() for s in originals if s.event_date), default=None)
                        if exp_date != derived:
                            db.execute("UPDATE expenses SET expense_date_locked=1 WHERE id=?", (item_id,))
                if "transaction_id" not in {r[1] for r in db.execute("PRAGMA table_info(attachments)")}:
                    db.execute("ALTER TABLE attachments ADD COLUMN transaction_id TEXT REFERENCES transactions(id)")
                    db.execute("""INSERT INTO transactions(id,expense_id,legacy)
                                  SELECT id,id,NOT auto_created FROM expenses
                                  WHERE EXISTS (SELECT 1 FROM attachments WHERE expense_id=expenses.id)""")
                    db.execute("UPDATE attachments SET transaction_id=expense_id")
                    # V9 has no edit history. Preserve historical user text during subsequent recognition.
                    db.execute("UPDATE expenses SET title_locked=1,category_locked=1,reason_locked=(reason!='')")
                    for item_id, title, category in db.execute("SELECT id,title,category FROM expenses WHERE auto_created"):
                        originals = [SourceFile.model_validate_json(r[0]) for r in db.execute(
                            "SELECT parse_json FROM sources JOIN attachments USING(sha256) WHERE expense_id=?", (item_id,))]
                        if len(originals) == 1:
                            src = originals[0]
                            old_title = src.item_title or ((src.provider or "行程单") + "车费"
                                                         if src.role == "itinerary" else src.merchant)
                            db.execute("UPDATE expenses SET title_locked=?,category_locked=? WHERE id=?",
                                       (title not in (old_title, draft_title(originals)),
                                        category != ("transport" if src.role == "itinerary" else "general"), item_id))
                db.execute("CREATE INDEX IF NOT EXISTS attachments_by_transaction ON attachments(transaction_id)")
                if "origin" not in {r[1] for r in db.execute("PRAGMA table_info(captures)")}:
                    db.execute("ALTER TABLE captures ADD COLUMN origin TEXT NOT NULL DEFAULT 'local'")
                    db.execute("UPDATE captures SET origin='device' WHERE device_id IS NOT NULL")
                db.execute("CREATE INDEX IF NOT EXISTS captures_by_origin ON captures(origin, received_at)")
                if "receipt_json" not in {r[1] for r in db.execute("PRAGMA table_info(captures)")}:
                    db.execute("ALTER TABLE captures ADD COLUMN receipt_json TEXT")
                if "auto_handled" not in {r[1] for r in db.execute("PRAGMA table_info(captures)")}:
                    db.execute("ALTER TABLE captures ADD COLUMN auto_handled INTEGER NOT NULL DEFAULT 0")
                if "text_role_check" not in {r[1] for r in db.execute("PRAGMA table_info(recognition_jobs)")}:
                    db.execute("ALTER TABLE recognition_jobs ADD COLUMN text_role_check INTEGER NOT NULL DEFAULT 0")
                if "text_only" not in {r[1] for r in db.execute("PRAGMA table_info(recognition_jobs)")}:
                    db.execute("ALTER TABLE recognition_jobs ADD COLUMN text_only INTEGER NOT NULL DEFAULT 0")
                if "title_only" not in {r[1] for r in db.execute("PRAGMA table_info(recognition_jobs)")}:
                    db.execute("ALTER TABLE recognition_jobs ADD COLUMN title_only INTEGER NOT NULL DEFAULT 0")
                if "local_repair" not in {r[1] for r in db.execute("PRAGMA table_info(recognition_jobs)")}:
                    db.execute("ALTER TABLE recognition_jobs ADD COLUMN local_repair INTEGER NOT NULL DEFAULT 0")
                if "orientation_version" not in {r[1] for r in db.execute("PRAGMA table_info(recognition_jobs)")}:
                    db.execute("ALTER TABLE recognition_jobs ADD COLUMN orientation_version INTEGER")
                ro_cols = {r[1] for r in db.execute("PRAGMA table_info(retired_originals)")}
                if "import_epoch" not in ro_cols:
                    db.execute("ALTER TABLE retired_originals ADD COLUMN import_epoch INTEGER NOT NULL DEFAULT 0")
                pb_cols = {r[1] for r in db.execute("PRAGMA table_info(preview_bindings)")}
                if "width" not in pb_cols:
                    db.execute("ALTER TABLE preview_bindings ADD COLUMN width INTEGER")
                if "height" not in pb_cols:
                    db.execute("ALTER TABLE preview_bindings ADD COLUMN height INTEGER")
                db.execute(
                    "INSERT OR IGNORE INTO runtime_meta(key, int_value) "
                    "VALUES ('sources_rev', 0), ('expenses_rev', 0), ('next_import_epoch', 0)"
                )
                db.execute(
                    "INSERT OR IGNORE INTO source_epochs(sha256, import_epoch) "
                    "SELECT sha256, rowid FROM sources"
                )
                db.execute(
                    "UPDATE runtime_meta SET int_value=MAX(int_value, COALESCE((SELECT MAX(import_epoch) FROM source_epochs), 0)) "
                    "WHERE key='next_import_epoch'"
                )
                if db.execute("PRAGMA user_version").fetchone()[0] < 1:
                    # Older copies predate the OFL/subset and placement checks.
                    db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE copy_hash IS NOT NULL")
                    db.execute("PRAGMA user_version=1")

                # 1. Clean corrupt retired rows and seed obligations BEFORE installing claim_* triggers
                #    or flipping running -> queued on recognition_jobs!
                for trig_name in (
                    "clear_reimported_retired_original",
                    "claim_active_copy_insert",
                    "claim_active_copy_update",
                    "claim_active_ocr_insert",
                    "claim_active_ocr_update",
                ):
                    db.execute(f"DROP TRIGGER IF EXISTS {trig_name}")
                prune_corrupt_retired_rows(db)
                db.execute("DELETE FROM retired_originals WHERE sha256 IN (SELECT sha256 FROM sources)")
                db.execute(
                    "UPDATE retired_originals SET import_epoch = COALESCE("
                    "(SELECT sc.import_epoch FROM source_cleanups sc "
                    "WHERE sc.sha256 = retired_originals.sha256 AND sc.completed = 0 "
                    "ORDER BY sc.cleanup_id DESC LIMIT 1), 0) "
                    "WHERE import_epoch = 0"
                )
                seeded_row = db.execute("SELECT int_value FROM runtime_meta WHERE key='obligations_seeded'").fetchone()
                seeded_ver = seeded_row[0] if seeded_row is not None else None
                if seeded_ver != 6:
                    db.execute(
                        "DELETE FROM retired_copies WHERE EXISTS ("
                        "SELECT 1 FROM attachments WHERE attachments.copy_hash = retired_copies.digest)"
                    )
                    db.execute(
                        "DELETE FROM retired_ocr_staging WHERE EXISTS ("
                        "SELECT 1 FROM recognition_jobs WHERE recognition_jobs.ocr_copy_hash = retired_ocr_staging.digest "
                        "AND recognition_jobs.status IN ('queued', 'running'))"
                    )
                    ret_orig_map = dict(db.execute("SELECT sha256, import_epoch FROM retired_originals").fetchall())
                    # Pre-R11 ledgers (seeded_ver is None or 1..5) cannot reconstruct unique DELETE ownership
                    # when a retired OCR companion H was also used by another material's historical job or another
                    # source_cleanups record (the 28 tables are row-identical across swap of B-finish vs A-delete).
                    # Unambiguous sole-material items stay bound to cleanup_obligations; ambiguous shared legacy
                    # items are detached from per-DELETE obligations and finalized independently via retired_ocr_staging.
                    def _is_ambiguous_legacy_ocr(o_sha: str, owner_sha: str, owner_cid: int) -> bool:
                        if db.execute(
                            "SELECT 1 FROM recognition_jobs WHERE ocr_copy_hash=? AND sha256!=? LIMIT 1",
                            (o_sha, owner_sha),
                        ).fetchone():
                            return True
                        if db.execute(
                            "SELECT 1 FROM source_cleanups sc2 "
                            "WHERE sc2.cleanup_id != ? AND sc2.sha256 != ? "
                            "AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(sc2.ocr_json) THEN sc2.ocr_json ELSE '[]' END) "
                            "WHERE value = ?) LIMIT 1",
                            (owner_cid, owner_sha, o_sha),
                        ).fetchone():
                            return True
                        return False

                    if seeded_ver is None:
                        ret_copy_set = {r[0] for r in db.execute("SELECT digest FROM retired_copies").fetchall()}
                        ret_ocr_set = {r[0] for r in db.execute("SELECT digest FROM retired_ocr_staging").fetchall()}
                        db.execute("DELETE FROM cleanup_obligations")
                        for cid, sha_hex, ep, cps_raw, ocrs_raw in db.execute(
                            "SELECT cleanup_id, sha256, import_epoch, copies_json, ocr_json "
                            "FROM source_cleanups WHERE completed=0 ORDER BY cleanup_id ASC"
                        ).fetchall():
                            if ep != 0 and ret_orig_map.get(sha_hex) == ep:
                                db.execute("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", (sha_hex,))
                                db.execute("INSERT OR IGNORE INTO cleanup_obligations VALUES (?, 'original', ?)", (cid, sha_hex))
                            for c_sha in json.loads(cps_raw or "[]"):
                                if isinstance(c_sha, str) and c_sha in ret_copy_set:
                                    db.execute("DELETE FROM cleanup_obligations WHERE kind='copy' AND digest=?", (c_sha,))
                                    db.execute("INSERT OR IGNORE INTO cleanup_obligations VALUES (?, 'copy', ?)", (cid, c_sha))
                            for o_sha in json.loads(ocrs_raw or "[]"):
                                if (
                                    isinstance(o_sha, str)
                                    and o_sha in ret_ocr_set
                                    and not _is_ambiguous_legacy_ocr(o_sha, sha_hex, cid)
                                ):
                                    db.execute("DELETE FROM cleanup_obligations WHERE kind='ocr' AND digest=?", (o_sha,))
                                    db.execute("INSERT OR IGNORE INTO cleanup_obligations VALUES (?, 'ocr', ?)", (cid, o_sha))
                    else:
                        if seeded_ver == 1:
                            for sha_hex, ep in ret_orig_map.items():
                                if ep > 0:
                                    latest_sc = db.execute(
                                        "SELECT cleanup_id, import_epoch, completed FROM source_cleanups "
                                        "WHERE sha256=? ORDER BY cleanup_id DESC LIMIT 1",
                                        (sha_hex,),
                                    ).fetchone()
                                    if latest_sc is not None and latest_sc[1] == ep:
                                        if latest_sc[2] == 1:
                                            db.execute("UPDATE source_cleanups SET completed=0 WHERE cleanup_id=?", (latest_sc[0],))
                                        db.execute("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", (sha_hex,))
                                        db.execute(
                                            "INSERT OR IGNORE INTO cleanup_obligations VALUES (?, 'original', ?)",
                                            (latest_sc[0], sha_hex),
                                        )
                        for ob_cid, ob_sha, ob_digest in db.execute(
                            "SELECT co.cleanup_id, sc.sha256, co.digest "
                            "FROM cleanup_obligations co "
                            "JOIN source_cleanups sc ON sc.cleanup_id = co.cleanup_id "
                            "WHERE co.kind = 'ocr'"
                        ).fetchall():
                            if _is_ambiguous_legacy_ocr(ob_digest, ob_sha, ob_cid):
                                db.execute(
                                    "DELETE FROM cleanup_obligations WHERE cleanup_id=? AND kind='ocr' AND digest=?",
                                    (ob_cid, ob_digest),
                                )
                        db.execute(
                            "DELETE FROM cleanup_obligations "
                            "WHERE NOT EXISTS ("
                            "SELECT 1 FROM source_cleanups sc "
                            "WHERE sc.cleanup_id = cleanup_obligations.cleanup_id AND sc.completed = 0"
                            ") OR (kind = 'original' AND NOT EXISTS ("
                            "SELECT 1 FROM source_cleanups sc "
                            "JOIN retired_originals ro ON ro.sha256 = cleanup_obligations.digest "
                            "WHERE sc.cleanup_id = cleanup_obligations.cleanup_id "
                            "AND sc.sha256 = cleanup_obligations.digest "
                            "AND sc.import_epoch > 0 AND ro.import_epoch = sc.import_epoch"
                            ")) OR (kind = 'copy' AND NOT EXISTS ("
                            "SELECT 1 FROM retired_copies rc WHERE rc.digest = cleanup_obligations.digest"
                            ")) OR (kind = 'ocr' AND NOT EXISTS ("
                            "SELECT 1 FROM retired_ocr_staging ros WHERE ros.digest = cleanup_obligations.digest"
                            "))"
                        )
                    settle_completed_cleanups(db)
                    db.execute(
                        "INSERT INTO runtime_meta(key, int_value) VALUES ('obligations_seeded', 6) "
                        "ON CONFLICT(key) DO UPDATE SET int_value=6"
                    )

                # 2. Install & verify managed triggers AFTER obligations are consistent, then recover interrupted jobs.
                existing_triggers = {
                    name: _normalize_sql(sql)
                    for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
                }
                for name, create_sql in _MANAGED_TRIGGERS.items():
                    if existing_triggers.get(name) != _EXPECTED_TRIGGER_SQL[name]:
                        db.execute(f"DROP TRIGGER IF EXISTS {name}")
                        db.execute(create_sql)
                verified_triggers = {
                    name: _normalize_sql(sql)
                    for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
                }
                if not all(verified_triggers.get(name) == expected for name, expected in _EXPECTED_TRIGGER_SQL.items()):
                    raise sqlite3.IntegrityError("数据库触发器定义校验失败")
                db.execute("UPDATE recognition_jobs SET status='queued' WHERE status='running'")
                db.execute(
                    "INSERT INTO runtime_meta(key, int_value) VALUES ('schema_fp', ?) "
                    "ON CONFLICT(key) DO UPDATE SET int_value=excluded.int_value",
                    (_SCHEMA_FP_INT,),
                )
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("数据库外键完整性校验失败")
            self.has_revision_triggers = True

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._pool_size:
            with closing(sqlite3.connect(self.location, timeout=20)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                with db:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield db
            return
        db = None
        with self._pool_lock:
            conn_epoch = self.init_epoch
            if self._pool:
                db = self._pool.pop()
        if db is None or db.in_transaction:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
            db = self._open_connection()
        healthy = False
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            else:
                if db.in_transaction:
                    db.execute("COMMIT")
            healthy = True
        finally:
            if healthy:
                returned = False
                with self._pool_lock:
                    if self.init_epoch == conn_epoch and len(self._pool) < self._pool_size:
                        self._pool.append(db)
                        returned = True
                if not returned:
                    db.close()
            else:
                try:
                    db.close()
                except Exception:
                    pass


@lru_cache(maxsize=4096)
def _decode_source_row(role: str, parse_json: str, import_epoch: int | None = None) -> SourceFile:
    record = SourceFile.model_validate_json(parse_json)
    if record.role in ("payment", "detail") and "payment_no" not in record.model_fields_set and record.order_no:
        # Earlier receipts stored both kinds under order_no. Recover only identifiers
        # whose original OCR label survives. Keep unclassified values for manual review.
        facts = []
        ids = {}
        for fact in record.extracted_facts:
            if fact.get("field") == "order_no":
                label = str(fact.get("snippet", "")).split(" ", 1)[0]
                key = ("payment_no" if re.fullmatch(PAYMENT_LABEL, label) else
                       "order_no" if re.fullmatch(ORDER_LABEL, label) else "legacy_identifier")
                fact = {**fact, "field": key}
                ids.setdefault(key, fact.get("value"))
            facts.append(fact)
        if not ids:
            facts.append(dict(field="legacy_identifier", value=record.order_no))
        record = record.model_copy(update={"order_no": ids.get("order_no"), "payment_no": ids.get("payment_no"),
                                           "extracted_facts": facts})
    # A different stored role is evidence of an edit in the original schema.
    if role != record.role or record.manual_role:
        return record.model_copy(update={"role": role, "manual_role": True, "role_review_required": False, "import_epoch": import_epoch})
    legacy_guess = ("role_review_required" not in record.model_fields_set and record.status == "unrecognized"
                    and role == record.role and record.role in ("payment", "detail"))
    pending = record.role_review_required or legacy_guess
    provenance = record.role_source
    if pending and not provenance:
        provenance = "llm" if record.status == "parsed" else "filename"
    return record.model_copy(update={"role": role, "role_review_required": pending, "role_source": provenance, "import_epoch": import_epoch})


def source_from_row(row) -> SourceFile:
    epoch = row["import_epoch"] if "import_epoch" in row.keys() else None
    return _decode_source_row(row["role"], row["parse_json"], epoch)


def sources(db) -> list[SourceFile]:
    return [
        _decode_source_row(r[0], r[1], r[2])
        for r in db.execute(
            "SELECT s.role, s.parse_json, e.import_epoch "
            "FROM sources s LEFT JOIN source_epochs e USING(sha256) ORDER BY s.rowid"
        )
    ]


def source(db, digest) -> SourceFile:
    r = db.execute(
        "SELECT s.role, s.parse_json, e.import_epoch "
        "FROM sources s LEFT JOIN source_epochs e USING(sha256) WHERE s.sha256=?",
        (digest,),
    ).fetchone()
    if r is None:
        raise MissingRecord("文件不存在")
    return _decode_source_row(r[0], r[1], r[2])


def expense(db, item_id) -> ExpenseItem:
    r = db.execute("SELECT * FROM expenses WHERE id=?", (item_id,)).fetchone()
    if r is None:
        raise MissingRecord("报销事项不存在")
    return ExpenseItem(**dict(r))
