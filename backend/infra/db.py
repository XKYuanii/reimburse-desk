import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from backend.core.bundler import draft_title
from backend.core.models import ORDER_LABEL, PAYMENT_LABEL, ExpenseItem, SourceFile

SCHEMA_VERSION = 18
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
    def __init__(self, location: Path):
        self.location = location

    def initialize(self):
        self.location.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.location, timeout=20)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
                raise ValueError("数据库版本超过本程序支持范围")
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
                # Track actual amount changes from manual edits, OCR and global recalculation, including NULL transitions.
                db.execute("""CREATE TRIGGER IF NOT EXISTS expense_amount_version AFTER UPDATE OF
                           manual_amount_cents,claim_amount_cents,confirmed_amount_cents,submitted_amount_cents ON expenses
                           WHEN OLD.manual_amount_cents IS NOT NEW.manual_amount_cents
                             OR OLD.claim_amount_cents IS NOT NEW.claim_amount_cents
                             OR OLD.confirmed_amount_cents IS NOT NEW.confirmed_amount_cents
                             OR OLD.submitted_amount_cents IS NOT NEW.submitted_amount_cents
                           BEGIN UPDATE expenses SET amount_version=amount_version+1 WHERE id=NEW.id; END""")
                for table in ("sources", "recognition_jobs", "attachments", "expenses", "captures",
                              "ignored_candidates", "transactions", "bundle_rejections", "bundle_group_rejections", "payout_reconciliations"):
                    for event in ("INSERT", "UPDATE", "DELETE"):
                        db.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_{table}_{event} AFTER {event} ON {table}
                                       BEGIN UPDATE workspace_revision SET revision=revision+1 WHERE id=1; END""")
                if db.execute("PRAGMA user_version").fetchone()[0] < 1:
                    # Older copies predate the OFL/subset and placement checks.
                    db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE copy_hash IS NOT NULL")
                    db.execute("PRAGMA user_version=1")
                # Recover any recognition jobs interrupted by an abrupt shutdown.
                db.execute("UPDATE recognition_jobs SET status='queued' WHERE status='running'")

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.location, timeout=20)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db


def source_from_row(row) -> SourceFile:
    record = SourceFile.model_validate_json(row["parse_json"])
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
    if row["role"] != record.role or record.manual_role:
        return record.model_copy(update={"role": row["role"], "manual_role": True, "role_review_required": False})
    legacy_guess = ("role_review_required" not in record.model_fields_set and record.status == "unrecognized"
                    and row["role"] == record.role and record.role in ("payment", "detail"))
    pending = record.role_review_required or legacy_guess
    provenance = record.role_source
    if pending and not provenance:
        provenance = "llm" if record.status == "parsed" else "filename"
    return record.model_copy(update={"role": row["role"], "role_review_required": pending, "role_source": provenance})


def sources(db) -> list[SourceFile]:
    return [source_from_row(r) for r in db.execute("SELECT role, parse_json FROM sources ORDER BY rowid")]


def source(db, digest) -> SourceFile:
    r = db.execute("SELECT role, parse_json FROM sources WHERE sha256=?", (digest,)).fetchone()
    if r is None:
        raise MissingRecord("文件不存在")
    return source_from_row(r)


def expense(db, item_id) -> ExpenseItem:
    r = db.execute("SELECT * FROM expenses WHERE id=?", (item_id,)).fetchone()
    if r is None:
        raise MissingRecord("报销事项不存在")
    return ExpenseItem(**dict(r))
