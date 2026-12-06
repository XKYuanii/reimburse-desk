from collections import OrderedDict, defaultdict
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path, PureWindowsPath
import json
import logging
import math
import os
import re
import secrets
import socket
import sqlite3
import struct
import subprocess
from threading import Lock
import time
from typing import Any, NamedTuple
from uuid import NAMESPACE_URL, uuid4, uuid5
from weakref import WeakValueDictionary

from pydantic import TypeAdapter

from backend.core.capture import (
    CaptureId,
    CaptureReceipt,
    DeviceName,
    DeviceRecord,
    GroupMode,
    decide_capture_idempotency,
    default_draft_title,
    hash_token,
    merge_background_parse,
    verify_capture_integrity,
)
from backend.core.exporter import Copy, ExportFile, ExportItem, export_zip, project_expense
from backend.core.itinerary import annotate_pdf, standalone_pdf
from backend.core.orientation import image_info
from backend.core.reconcile import solve
from backend.core.text_assist import needs_assist, retain_on_fallback
from backend.core.parsers.pdf_parser import parse_pdf
from backend.core.parsers.screenshot_parser import parse_screenshot
from backend.core.product_names import extended_name, needs_product_name
from backend.core.matcher import candidates, content_hash, invoice_index, matches, trip_rows
from backend.core.models import (
    PAYMENT_BLOCKERS,
    BatchDelete,
    Category,
    ExpenseAttachment,
    ExpenseFields,
    ExpenseItem,
    InvoiceRecord,
    ManualRecognitionFeedback,
    Mode,
    ProgressChange,
    PayoutQuery,
    PayoutConfirm,
    Role,
    SourceFile,
    VisionCandidate,
)

from backend.core.bundler import denied, draft_title, expense_draft_title, lock_evidence, order_numbers, reconcile_expense, duplicate_payment_warnings
from . import bundles
from .bundle_assist import Candidates, fingerprint
from .bundles import StateConflict
from .backup import active_workspace
from .db import Database, MissingRecord, PROJECTION_VERSION, SCHEMA_VERSION, expense, prune_corrupt_retired_rows, settle_completed_cleanups, source, source_from_row, sources
from .documents import (
    HEIF_FORMATS,
    OCR_FORMATS,
    PARSERS,
    PREVIEW_TYPES,
    RASTER_TYPES,
    SUPPORTED,
    build_manual_feedback,
    enhance_image,
    extract_source_text,
    format_recognition_summary,
    inspect_source,
    manual_vision_denial,
    preview_type,
    recognition_details,
    recognize_vision_observation,
    source_format,
    system_font,
    verified_recognition_paid,
    vision_allowed,
)
from .filestore import FileStore, is_safe_real_dir
from .ocr import LocalOCR, OCRProvider, _ORIG_RUN_BYTES, _ORIG_SUBPROCESS_RUN, llm_vision
from .ocr.text_llm import TextAssistant
from .settings import SettingsStore, VirtualEndpointError
from .worker import WritebackError

_CAPTURE_ID = TypeAdapter(CaptureId)
_DEVICE_NAME = TypeAdapter(DeviceName)
_SOURCE_LIST_ADAPTER = TypeAdapter(list[SourceFile])
_ANY_JSON_ADAPTER = TypeAdapter(Any)
_ORIG_LOCAL_PDF_PAGE = getattr(LocalOCR.pdf_page, "__func__", LocalOCR.pdf_page)
_MISSING_TITLE_PNG = "HEIC/HEIF 材料补识别商品名需要 PNG 副本，请到手机采集页补传识别 PNG"
_ORIENTATION_RETAINED = "新方向未能识别出有效内容，已保留原识别结果"
_LOCAL_REPAIR_VERSION = 1
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_TMP_STAGED_RE = re.compile(r"^tmp[a-z0-9_]{8}$")


def _is_valid_sharded_sha256(name: str, path: Path) -> bool:
    return bool(_HEX64_RE.fullmatch(name)) and path.parent.name == name[:2]


def _scan_two_level_files(area: Path):
    try:
        root_info = area.lstat()
    except FileNotFoundError:
        return
    if not is_safe_real_dir(root_info):
        return
    with os.scandir(area) as shards:
        for shard in shards:
            if len(shard.name) != 2 or not all(c in "0123456789abcdef" for c in shard.name):
                continue
            try:
                shard_info = shard.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not is_safe_real_dir(shard_info):
                continue
            shard_path = Path(shard.path)
            with os.scandir(shard_path) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            yield entry.name, shard_path / entry.name
                    except FileNotFoundError:
                        continue


def _resolve_pdf_obj(obj):
    from pypdf.generic import IndirectObject

    steps = 0
    while isinstance(obj, IndirectObject):
        steps += 1
        if steps > 16:
            raise ValueError("PDF indirect cycle")
        obj = obj.get_object()
    return obj


def _parse_pdf_box(raw) -> tuple[float, float, float, float] | None:
    raw = _resolve_pdf_obj(raw)
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    coords = []
    for item in raw:
        val = _resolve_pdf_obj(item)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            try:
                val = float(val)
            except Exception:
                return None
        fval = float(val)
        if not math.isfinite(fval):
            return None
        coords.append(fval)
    return coords[0], coords[1], coords[2], coords[3]


def _fast_pdf_pages_info(data: bytes) -> dict | None:
    if len(data) > 32 * 1024 * 1024:
        return None
    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(data), strict=True)
        if reader.is_encrypted:
            return None
        root = _resolve_pdf_obj(reader.trailer.get("/Root"))
        if not isinstance(root, dict):
            return None
        pages_root = _resolve_pdf_obj(root.get("/Pages"))
        if not isinstance(pages_root, dict):
            return None
        raw_total = _resolve_pdf_obj(pages_root.get("/Count"))
        if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total <= 0 or raw_total > 5000:
            return None
        target = min(12, raw_total)
        leaves: list[tuple[dict, tuple[float, float, float, float] | None, tuple[float, float, float, float] | None, object, object]] = []
        # Lazy cursor DFS over /Pages tree (max 64 visited nodes, O(depth) stack) without expanding huge /Kids arrays.
        stack: list[list[object]] = [[pages_root, None, 0, None, None, 0, None]]
        seen_ids: set[int] = set()
        visited = 0
        while stack and (len(leaves) < target or raw_total <= 12):
            frame = stack[-1]
            if frame[1] is None:
                visited += 1
                if visited > 64:
                    return None
                node = _resolve_pdf_obj(frame[0])
                if not isinstance(node, dict):
                    return None
                obj_id = id(node)
                if obj_id in seen_ids:
                    return None
                seen_ids.add(obj_id)
                mb = _parse_pdf_box(node["/MediaBox"]) if "/MediaBox" in node else frame[3]
                if "/MediaBox" in node and mb is None:
                    return None
                cb = _parse_pdf_box(node["/CropBox"]) if "/CropBox" in node else frame[4]
                if "/CropBox" in node and cb is None:
                    return None
                rot = _resolve_pdf_obj(node["/Rotate"]) if "/Rotate" in node else frame[5]
                unit = _resolve_pdf_obj(node["/UserUnit"]) if "/UserUnit" in node else frame[6]
                ntype = str(_resolve_pdf_obj(node.get("/Type", "")))
                if ntype == "/Pages":
                    kids = _resolve_pdf_obj(node.get("/Kids"))
                    if not isinstance(kids, (list, tuple)) or len(kids) > 5000:
                        return None
                    frame[0] = node
                    frame[1] = kids
                    frame[2] = 0
                    frame[3], frame[4], frame[5], frame[6] = mb, cb, rot, unit
                elif ntype == "/Page":
                    stack.pop()
                    leaves.append((node, mb, cb, rot, unit))
                    if len(leaves) >= target and raw_total > 12:
                        break
                else:
                    return None
            else:
                kids = frame[1]
                idx = frame[2]
                if idx >= len(kids):  # type: ignore[arg-type]
                    stack.pop()
                else:
                    frame[2] = idx + 1  # type: ignore[operator]
                    stack.append([kids[idx], None, 0, frame[3], frame[4], frame[5], frame[6]])  # type: ignore[index]
        if raw_total <= 12 and len(leaves) != raw_total:
            return None
        if len(leaves) < target:
            return None
        pages = []
        for _, mb_coords, cb_coords, raw_rot, raw_unit in leaves[:target]:
            if mb_coords is None or mb_coords[:2] != (0.0, 0.0):
                return None
            if cb_coords is not None and cb_coords != mb_coords:
                return None
            if raw_unit is not None:
                if isinstance(raw_unit, bool):
                    return None
                try:
                    uval = float(raw_unit)
                except Exception:
                    return None
                if uval != 1.0:
                    return None
            if raw_rot is None:
                rot_deg = 0
            elif isinstance(raw_rot, int) and not isinstance(raw_rot, bool):
                rot_deg = raw_rot % 360
            else:
                return None
            if rot_deg not in (0, 90, 180, 270):
                return None
            pw = mb_coords[2] - mb_coords[0]
            ph = mb_coords[3] - mb_coords[1]
            if not (pw > 0 and ph > 0 and math.isfinite(pw) and math.isfinite(ph)):
                return None
            if rot_deg in (90, 270):
                pw, ph = ph, pw
            ratio = 2400.0 / max(pw, ph)
            raw_w = pw * ratio
            raw_h = ph * ratio
            # WinRT PdfPage.Size uses float32 DIPs + Round-Half-To-Even; defer ambiguous half-pixel ties to WinRT.
            if abs((raw_w - math.floor(raw_w)) - 0.5) < 0.02 or abs((raw_h - math.floor(raw_h)) - 0.5) < 0.02:
                return None
            w = max(1, int(round(raw_w)))
            h = max(1, int(round(raw_h)))
            pages.append({"width": w, "height": h})
        return {"page_count": raw_total, "pages": pages}
    except Exception:
        return None


def _utc_now(*, timespec="seconds") -> str:
    return datetime.now(timezone.utc).isoformat(timespec=timespec).replace("+00:00", "Z")


def _trip_date(record):
    days = sorted({row["date"] for row in trip_rows(record) if isinstance(row["date"], str)})
    if len(days) > 1:
        return f"{days[0]} 至 {days[-1]}"
    return days[0] if days else str(record.event_date or "")


class _ItineraryInput(NamedTuple):
    format: str
    travel_date: str
    copy_hash: str | None
    copy_mode: Mode | None

class DeviceAuthError(Exception):
    pass


class PairingRateLimited(Exception):
    pass


class Service:
    _lock_evidence = staticmethod(lock_evidence)

    def __init__(self, root: Path, ocr: OCRProvider, font_path: Path | None, *, llm_transport=llm_vision.transport):
        self.settings = SettingsStore(root)
        self.llm_transport = llm_transport
        self._review_locks = WeakValueDictionary()
        self._review_locks_guard = Lock()
        self._recognition_sequences: dict[str, int] = {}
        self.db = Database(root / "reimburse.sqlite3")
        self.text_assistant = TextAssistant(self.db, llm_transport)
        self._assist_plans = {}
        self._assist_endpoint = None
        self.store = FileStore(root)
        self.ocr = ocr
        self.font_path = font_path
        self._wake: Callable[[], None] | None = None
        self._meta_lock = Lock()
        self._pdf_inflight = WeakValueDictionary()
        self._codec_ok: OrderedDict[str, bool] = OrderedDict()
        self._pdf_meta: OrderedDict[str, dict] = OrderedDict()
        self._snap_lock = Lock()
        self._snap_cache: OrderedDict[tuple[int, int, str, int], bytes] = OrderedDict()

    def set_wake(self, wake: Callable[[], None] | None) -> None:
        self._wake = wake

    def initialize(self):
        with active_workspace(self.db.location.parent):
            self._initialize()

    def _initialize(self):
        with self.settings.lock:
            if not self.settings.path.exists():
                self.settings.save(self.settings.load())
        self.db.initialize()
        self._upgrade_legacy_parses()
        # Reconcile files left by earlier versions or an interrupted publication.
        with self.db.transaction(write=True) as db:
            indexed_sources = {row[0] for row in db.execute("SELECT sha256 FROM sources")}
            deferred_orig = self.store.collect_originals(indexed_sources)
            deferred_up = self.store.collect_upright(indexed_sources)
            db.execute("DELETE FROM preview_bindings WHERE source_sha NOT IN (SELECT sha256 FROM sources)")
            db.execute("DELETE FROM retired_originals WHERE sha256 IN (SELECT sha256 FROM sources)")
            still_locked = (deferred_orig | deferred_up) - indexed_sources
            if still_locked:
                db.executemany("INSERT OR IGNORE INTO retired_originals(sha256, import_epoch) VALUES (?, 0)", [(d,) for d in still_locked])
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version < 4:
                now = _utc_now()
                for record in sources(db):
                    if record.format != "pdf" or record.manually_verified or record.manual_role:
                        continue
                    # Retain the v3 scan backfill for older databases. V4 only
                    # revisits invoice/detail decisions backed by the text layer.
                    full_parse = version < 3 and record.role in ("detail", "payment", "other")
                    if full_parse or record.role in ("detail", "invoice"):
                        db.execute("""INSERT INTO recognition_jobs(sha256, text_role_check, status, created_at, updated_at)
                                   SELECT ?, ?, 'queued', ?, ? WHERE NOT EXISTS
                                   (SELECT 1 FROM recognition_jobs WHERE sha256=? AND status IN ('queued','running'))""",
                                   (record.sha256, not full_parse, now, now, record.sha256))
            if version < 9:
                now = _utc_now()
                for record in sources(db):
                    receipt_image = record.role in ("payment", "detail") and record.format in OCR_FORMATS | HEIF_FORMATS
                    payment_pdf = record.role == "payment" and record.format == "pdf"
                    old_payment = version < 7 and record.role == "payment" and record.paid_amount_cents is not None
                    if not (receipt_image or payment_pdf or old_payment) or self._material_sealed(db, record.sha256):
                        continue
                    # Invalidate the old evidence in the same transaction that queues its replacement.
                    pending = record.model_copy(update={"paid_amount_cents": None, "extracted_facts": [
                        f for f in record.extracted_facts if f.get("field") != "paid_amount_cents"]})
                    db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (pending.source_json(), record.sha256))
                    if record.manually_verified:
                        continue
                    db.execute("""UPDATE recognition_jobs SET text_role_check=0 WHERE sha256=?
                               AND status='queued' AND text_role_check=1""", (record.sha256,))
                    db.execute("""INSERT INTO recognition_jobs(sha256,status,created_at,updated_at)
                               SELECT ?, 'queued', ?, ? WHERE NOT EXISTS
                               (SELECT 1 FROM recognition_jobs WHERE sha256=? AND status IN ('queued','running'))""",
                               (record.sha256, now, now, record.sha256))
            if version < 18:
                bundles.migrate_group_scopes(db)
            if version < 17:
                self._reconcile(db)
                db.execute(
                    "INSERT INTO runtime_meta(key, int_value) VALUES ('projection_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET int_value=excluded.int_value",
                    (PROJECTION_VERSION,),
                )
            else:
                proj_row = db.execute("SELECT int_value FROM runtime_meta WHERE key='projection_version'").fetchone()
                if version < SCHEMA_VERSION or proj_row is None or proj_row[0] != PROJECTION_VERSION:
                    self._recalculate_all(db)
                    db.execute(
                        "INSERT INTO runtime_meta(key, int_value) VALUES ('projection_version', ?) "
                        "ON CONFLICT(key) DO UPDATE SET int_value=excluded.int_value",
                        (PROJECTION_VERSION,),
                    )
            if version < SCHEMA_VERSION:
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            referenced_copies = {
                row[0] for row in db.execute("SELECT DISTINCT copy_hash FROM attachments WHERE copy_hash IS NOT NULL")
            }
            derived_names: list[tuple[str]] = []
            for name, path in _scan_two_level_files(self.store.derived):
                if _is_valid_sharded_sha256(name, path):
                    if name not in referenced_copies:
                        derived_names.append((name,))
                elif _TMP_STAGED_RE.fullmatch(name) and path.is_relative_to(self.store.root):
                    try:
                        self.store.unlink(path)
                    except OSError as exc:
                        if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)):
                            raise
            if derived_names:
                db.executemany("INSERT OR IGNORE INTO retired_copies VALUES (?)", derived_names)
            active_ocr = {
                row["ocr_copy_hash"]
                for row in db.execute(
                    "SELECT DISTINCT ocr_copy_hash FROM recognition_jobs "
                    "WHERE ocr_copy_hash IS NOT NULL AND status IN ('queued', 'running')"
                ).fetchall()
            }
            retired_ocr: list[tuple[str]] = []
            for name, path in _scan_two_level_files(self.store.ocr_staging):
                if name in active_ocr:
                    continue
                if _is_valid_sharded_sha256(name, path):
                    retired_ocr.append((name,))
                elif path.is_relative_to(self.store.root):
                    try:
                        self.store.unlink(path)
                    except OSError as exc:
                        if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)):
                            raise
            if retired_ocr:
                db.executemany("INSERT OR IGNORE INTO retired_ocr_staging VALUES (?)", retired_ocr)
        self.store.collect_ocr_tempdirs()
        self._collect_copies(retry=False)
        self._collect_ocr_staging(retry=False)
        self._collect_retired_originals_best_effort()

    def _upgrade_legacy_parses(self):
        # Historic parse_json contains the detected role. The separate SQL
        # column may contain a later user correction, which takes precedence.
        with self.db.transaction() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
                return
            rows = db.execute("SELECT * FROM sources").fetchall()
        for row in rows:
            detected = SourceFile.model_validate_json(row["parse_json"])
            if "manually_verified" in detected.model_fields_set:
                continue
            if detected.format not in PARSERS and not (detected.format in OCR_FORMATS and detected.role == "invoice"):
                continue
            try:
                data = self.store.verified_original(detected.sha256)
            except (FileNotFoundError, ValueError):
                record = detected.model_copy(update={"invoice": None, "amount_cents": None, "status": "invalid"})
            else:
                record = inspect_source(data, detected.original_name, detected.sha256, self.store, self.ocr, detected.format)
            current = source_from_row(row)
            if current.manual_role:
                record = merge_background_parse(current, record)
            elif detected.role == "invoice" and record.role == "other":
                record = record.model_copy(update={"role": "invoice"})
            with self.db.transaction(write=True) as db:
                if self._material_sealed(db, record.sha256):
                    continue
                db.execute("""UPDATE sources SET role=?, parse_json=? WHERE sha256=? AND role=? AND parse_json=?""",
                           (record.role, record.source_json(), record.sha256, row["role"], row["parse_json"]))
        with self.db.transaction(write=True) as db:
            db.execute("PRAGMA user_version=2")

    def _collect_copies(
        self,
        *,
        only_digests: set[str] | None = None,
        strict_digests: set[str] | None = None,
        obligation_cleanup_ids: set[int] | None = None,
        retry: bool = False,
    ):
        with self.db.transaction() as db:
            if not db.execute("SELECT 1 FROM retired_copies LIMIT 1").fetchone():
                return
        if not retry:
            with self.db.transaction(write=True) as db:
                prune_corrupt_retired_rows(db)
                db.execute(
                    "DELETE FROM retired_copies "
                    "WHERE EXISTS (SELECT 1 FROM attachments WHERE attachments.copy_hash = retired_copies.digest)"
                )
                db.execute(
                    "DELETE FROM cleanup_obligations WHERE kind='copy' "
                    "AND EXISTS (SELECT 1 FROM attachments WHERE attachments.copy_hash = cleanup_obligations.digest)"
                )
                rows = [r["digest"] for r in db.execute("SELECT digest FROM retired_copies").fetchall()]
                if only_digests is not None:
                    rows = [d for d in rows if d in only_digests]
                cleaned: list[tuple[str]] = []
                for digest in rows:
                    try:
                        self.store.unlink(self.store.path(self.store.derived, digest))
                        cleaned.append((digest,))
                    except OSError as exc:
                        transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                        if not transient:
                            raise
                if cleaned:
                    db.executemany("DELETE FROM retired_copies WHERE digest=?", cleaned)
                    db.executemany("DELETE FROM cleanup_obligations WHERE kind='copy' AND digest=?", cleaned)
                settle_completed_cleanups(db)
            return

        with self.db.transaction(write=True) as db:
            prune_corrupt_retired_rows(db)
            db.execute(
                "DELETE FROM retired_copies "
                "WHERE EXISTS (SELECT 1 FROM attachments WHERE attachments.copy_hash = retired_copies.digest)"
            )
            db.execute(
                "DELETE FROM cleanup_obligations WHERE kind='copy' "
                "AND EXISTS (SELECT 1 FROM attachments WHERE attachments.copy_hash = cleanup_obligations.digest)"
            )
            settle_completed_cleanups(db)
            rows = [r["digest"] for r in db.execute("SELECT digest FROM retired_copies").fetchall()]
        if only_digests is not None:
            rows = [d for d in rows if d in only_digests]
        if not rows:
            return
        cid_json = json.dumps(sorted(obligation_cleanup_ids)) if obligation_cleanup_ids is not None else None
        first_err: OSError | None = None
        for digest in rows:
            is_strict = bool(strict_digests and digest in strict_digests)
            backoffs = (0.002, 0.005, 0.01, 0.025, 0.05, 0.08, 0.12, None) if is_strict else (None,)
            for delay in backoffs:
                try:
                    with self.db.transaction(write=True) as db:
                        if is_strict and cid_json is not None:
                            still_owed = db.execute(
                                "SELECT 1 FROM cleanup_obligations "
                                "WHERE kind='copy' AND digest=? AND cleanup_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                                (digest, cid_json),
                            ).fetchone()
                            if still_owed is None:
                                break
                        if not db.execute("SELECT 1 FROM attachments WHERE copy_hash=? LIMIT 1", (digest,)).fetchone():
                            self.store.unlink(self.store.path(self.store.derived, digest))
                        db.execute("DELETE FROM retired_copies WHERE digest=?", (digest,))
                        db.execute("DELETE FROM cleanup_obligations WHERE kind='copy' AND digest=?", (digest,))
                        settle_completed_cleanups(db)
                    break
                except OSError as exc:
                    transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                    if not transient:
                        raise
                    if delay is None:
                        if is_strict and first_err is None:
                            first_err = exc
                        break
                    time.sleep(delay)
        if first_err is not None:
            raise first_err

    def _collect_ocr_staging(
        self,
        *,
        only_digests: set[str] | None = None,
        strict_digests: set[str] | None = None,
        obligation_cleanup_ids: set[int] | None = None,
        retry: bool = False,
    ):
        with self.db.transaction() as db:
            if not db.execute("SELECT 1 FROM retired_ocr_staging LIMIT 1").fetchone():
                return
        if not retry:
            with self.db.transaction(write=True) as db:
                prune_corrupt_retired_rows(db)
                db.execute(
                    "DELETE FROM retired_ocr_staging WHERE EXISTS ("
                    "SELECT 1 FROM recognition_jobs "
                    "WHERE recognition_jobs.ocr_copy_hash = retired_ocr_staging.digest "
                    "AND recognition_jobs.status IN ('queued', 'running'))"
                )
                db.execute(
                    "DELETE FROM cleanup_obligations WHERE kind='ocr' AND EXISTS ("
                    "SELECT 1 FROM recognition_jobs "
                    "WHERE recognition_jobs.ocr_copy_hash = cleanup_obligations.digest "
                    "AND recognition_jobs.status IN ('queued', 'running'))"
                )
                rows = [r["digest"] for r in db.execute("SELECT digest FROM retired_ocr_staging").fetchall()]
                if only_digests is not None:
                    rows = [d for d in rows if d in only_digests]
                cleaned: list[tuple[str]] = []
                for digest in rows:
                    try:
                        self.store.unlink(self.store.path(self.store.ocr_staging, digest))
                        cleaned.append((digest,))
                    except OSError as exc:
                        transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                        if not transient:
                            raise
                if cleaned:
                    db.executemany("DELETE FROM retired_ocr_staging WHERE digest=?", cleaned)
                    db.executemany("DELETE FROM cleanup_obligations WHERE kind='ocr' AND digest=?", cleaned)
                settle_completed_cleanups(db)
            return

        with self.db.transaction(write=True) as db:
            prune_corrupt_retired_rows(db)
            db.execute(
                "DELETE FROM retired_ocr_staging WHERE EXISTS ("
                "SELECT 1 FROM recognition_jobs "
                "WHERE recognition_jobs.ocr_copy_hash = retired_ocr_staging.digest "
                "AND recognition_jobs.status IN ('queued', 'running'))"
            )
            db.execute(
                "DELETE FROM cleanup_obligations WHERE kind='ocr' AND EXISTS ("
                "SELECT 1 FROM recognition_jobs "
                "WHERE recognition_jobs.ocr_copy_hash = cleanup_obligations.digest "
                "AND recognition_jobs.status IN ('queued', 'running'))"
            )
            settle_completed_cleanups(db)
            rows = [r["digest"] for r in db.execute("SELECT digest FROM retired_ocr_staging").fetchall()]
        if only_digests is not None:
            rows = [d for d in rows if d in only_digests]
        if not rows:
            return
        cid_json = json.dumps(sorted(obligation_cleanup_ids)) if obligation_cleanup_ids is not None else None
        first_err: OSError | None = None
        for digest in rows:
            is_strict = bool(strict_digests and digest in strict_digests)
            backoffs = (0.002, 0.005, 0.01, 0.025, 0.05, 0.08, 0.12, None) if is_strict else (None,)
            for delay in backoffs:
                try:
                    with self.db.transaction(write=True) as db:
                        if is_strict and cid_json is not None:
                            still_owed = db.execute(
                                "SELECT 1 FROM cleanup_obligations "
                                "WHERE kind='ocr' AND digest=? AND cleanup_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                                (digest, cid_json),
                            ).fetchone()
                            if still_owed is None:
                                break
                        active = db.execute(
                            "SELECT 1 FROM recognition_jobs WHERE ocr_copy_hash=? AND status IN ('queued', 'running') LIMIT 1",
                            (digest,),
                        ).fetchone()
                        if active is None:
                            self.store.unlink(self.store.path(self.store.ocr_staging, digest))
                        db.execute("DELETE FROM retired_ocr_staging WHERE digest=?", (digest,))
                        db.execute("DELETE FROM cleanup_obligations WHERE kind='ocr' AND digest=?", (digest,))
                        settle_completed_cleanups(db)
                    break
                except OSError as exc:
                    transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                    if not transient:
                        raise
                    if delay is None:
                        if is_strict and first_err is None:
                            first_err = exc
                        break
                    time.sleep(delay)
        if first_err is not None:
            raise first_err

    @contextmanager
    def _copy_change(self):
        with self.db.transaction(write=True) as db:
            yield db
        # The referencing transaction must commit before files can be removed.
        self._collect_copies()

    def import_file(self, data: bytes, name: str, media_type: str | None = None):
        digest = content_hash(data)
        fmt = source_format(data, name, media_type)
        new_extension = PureWindowsPath(name).suffix.lower()

        def refreshable(record):
            corrected_name = (new_extension == "." + fmt and
                              PureWindowsPath(record.original_name).suffix.lower() != new_extension)
            return (not record.manually_verified and record.status == "unrecognized" and fmt in SUPPORTED and
                    (record.format != fmt or corrected_name))

        with self.db.transaction(write=True) as db:
            row = db.execute(
                "SELECT s.role, s.parse_json, e.import_epoch "
                "FROM sources s LEFT JOIN source_epochs e USING(sha256) WHERE s.sha256=?",
                (digest,),
            ).fetchone()
            previous = source_from_row(row) if row else None
            if previous and (not refreshable(previous) or self._material_sealed(db, digest)):
                self.store.put(self.store.originals, data)
                return previous, False
        settings = self.settings.load()
        ocr_text = []
        record = inspect_source(data, name, digest, self.store, self.ocr, fmt, orientation=previous,
                                collect_ocr=ocr_text.append if settings.text_llm.enabled else None)
        record = self._with_direction(record, record, previous)
        with self._review_lock(digest), self.db.transaction(write=True) as db:
            self.store.put(self.store.originals, data)
            inserted = db.execute("INSERT INTO sources VALUES (?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
                                  (digest, record.role, record.source_json())).rowcount
            changed = bool(inserted)
            if not inserted:
                current = source(db, digest)
                magic = preview_type(data)
                corrected_type = magic and magic == PREVIEW_TYPES.get(fmt) and magic != PREVIEW_TYPES.get(current.format)
                if (current.role_version == (previous.role_version if previous else 0)
                        and current.rotation_version == (previous.rotation_version if previous else 0)
                        and not self._material_sealed(db, digest) and refreshable(current)
                        and (current.format not in SUPPORTED or current.format == fmt or corrected_type or record.status == "parsed")):
                    if current.manual_role:
                        record = record.model_copy(update={"role": current.role, "manual_role": True, "role_review_required": False,
                                                           "invoice": record.invoice if current.role == "invoice" else None})
                    elif current.role != "other" and record.role == "other":
                        record = record.model_copy(update={"role": current.role, "role_review_required": current.role_review_required})
                    self._save_source(db, record)
                    changed = True
            if inserted and record.invoice:
                self._recalculate_all(db)
            saved = source(db, digest)
            scheduled = changed and (bool(ocr_text and needs_assist(saved)) or
                                     (fmt in OCR_FORMATS and vision_allowed(saved, saved, settings.llm)))
            if scheduled:
                now = _utc_now()
                db.execute("""INSERT INTO recognition_jobs(sha256, status, created_at, updated_at)
                              VALUES (?, 'queued', ?, ?)""", (digest, now, now))
        if scheduled and self._wake:
            self._wake()
        return saved, bool(inserted)

    @classmethod
    def _save_source(cls, db, record, *, reconcile=True):
        previous = source(db, record.sha256)
        if previous.role == "itinerary":
            if record.role != "itinerary":
                db.execute("UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE sha256=?", (record.sha256,))
            elif _trip_date(record) != _trip_date(previous):
                db.execute("UPDATE attachments SET copy_hash=NULL,copy_mode=NULL WHERE sha256=? AND copy_mode='standalone'",
                           (record.sha256,))
        if (record.role, record.role_review_required) != (previous.role, previous.role_review_required):
            record = record.model_copy(update={"role_version": max(record.role_version, previous.role_version + 1)})
        db.execute("UPDATE sources SET role=?, parse_json=? WHERE sha256=?",
                   (record.role, record.source_json(), record.sha256))
        if record.role not in bundles.SUPPORTING and previous.role != record.role:
            for (owner,) in db.execute("SELECT expense_id FROM attachments WHERE sha256=? AND transaction_id IS NULL",
                                       (record.sha256,)).fetchall():
                tx = bundles.choose_transaction(db, expense(db, owner), record)
                db.execute("UPDATE attachments SET transaction_id=? WHERE expense_id=? AND sha256=?", (tx, owner, record.sha256))
        if reconcile:
            cls._reconcile(db)

    @staticmethod
    def _with_direction(merged, detected, previous):
        previous_angle = previous.rotation if previous else 0
        version = previous.rotation_version if previous else 0
        automatic = previous.auto_rotation if previous else 0
        return merged.model_copy(update={"rotation": detected.rotation, "rotation_source": detected.rotation_source,
                                         "role_version": previous.role_version if previous else merged.role_version,
                                         "auto_rotation": detected.rotation if detected.rotation_source == "auto" else automatic,
                                         "rotation_version": version + int(detected.rotation != previous_angle)})



    @classmethod
    def _reconcile(cls, db):
        while True:
            cls._recalculate_all(db)
            for proposal in bundles.proposals(db, automatic=True):
                if bundles.bind(db, *proposal.parts, automatic=True):
                    db.executemany("INSERT OR IGNORE INTO auto_bundle_members VALUES (?)",
                                   [(h,) for t in proposal.parts for h in t.hashes])
                    break
            else:
                return

    @classmethod
    def _recalculate_all(cls, db):
        all_bills = [source_from_row(r) for r in db.execute("SELECT * FROM sources WHERE role='invoice'")]
        conflicts = {n for n, bill in invoice_index(all_bills).items() if bill["conflict"]}
        transactions = bundles.transactions(db)
        warnings = duplicate_payment_warnings(transactions)
        shared = bundles.shared_files(db)
        by_owner = defaultdict(list)
        for t in transactions:
            by_owner[t.expense_id].append(t)
        for row in db.execute("SELECT * FROM expenses").fetchall():
            item = ExpenseItem(**dict(row))
            updated = reconcile_expense(item, by_owner[item.id], conflicts, warnings, shared[item.id])
            if updated != item:
                # Live evidence may change after submission. Only a progress transition writes the snapshot.
                db.execute("""UPDATE expenses SET claim_amount_cents=:claim_amount_cents, amount_source=:amount_source,
                           confirmed_amount_cents=:confirmed_amount_cents, payment_state=:payment_state,
                           payment_warning=:payment_warning,title=:title,category=:category,expense_date=:expense_date
                           WHERE id=:id""", updated.model_dump(mode="json"))

    def _review_lock(self, digest):
        # Only concurrent users of this digest need to keep its lock alive.
        with self._review_locks_guard:
            return self._review_locks.setdefault(digest, Lock())

    def _editable_material(self, db, digest):
        if self._material_sealed(db, digest):
            raise StateConflict("已封板事项包含此材料，请先解封后再修改")
        return source(db, digest)

    def file_image(self, digest, expected_version=None):
        try:
            data = self.store.original(digest)
        except FileNotFoundError:
            with self.db.transaction() as db:
                source(db, digest)
            raise
        if content_hash(data) != digest:
            with self.db.transaction() as db:
                source(db, digest)
            raise ValueError("原件 SHA-256 校验失败")
        with self.db.transaction() as db:
            record = source(db, digest)
            self.check_direction(record, expected_version)
            locked = self._material_sealed(db, digest)
        info = image_info(data)
        declared = PureWindowsPath(record.original_name).suffix.lower().lstrip(".")
        types = PREVIEW_TYPES | RASTER_TYPES
        mime = types.get(record.format.lower())
        if mime != (info.mime or preview_type(data)) or types.get(declared, mime) != mime:
            mime = None
        return record, data, info, mime, locked

    @staticmethod
    def check_direction(record, expected):
        if expected is not None and expected != record.rotation_version:
            raise StateConflict("材料方向已更新，请刷新后重试")

    def _bound_upright_hash(self, digest: str, exif: int, rotation: int) -> str | None:
        variant = f"upright:v1:{int(exif)}:{int(rotation)}"
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT blob_sha FROM preview_bindings WHERE source_sha=? AND variant=?",
                (digest, variant),
            ).fetchone()
        if not row:
            return None
        sha = row[0]
        try:
            blobs = self.store.path(self.store.upright, digest) / "blobs"
            target = self.store.path(blobs, sha)
            self.store._ensure_safe_dir(target.parent, create=False)
            return sha if target.is_file() else None
        except FileNotFoundError:
            return None

    def _ensure_upright_png_locked(self, data: bytes, digest: str, exif: int, rotation: int, *, verified: bool = False):
        if not verified and content_hash(data) != digest:
            raise ValueError("原件 SHA-256 校验失败")
        variant = f"upright:v1:{int(exif)}:{int(rotation)}"
        idx_name = f"png-v1-{int(exif)}-{int(rotation)}.sha256"
        if getattr(self.store.upright_png, "__func__", self.store.upright_png) is not getattr(FileStore.upright_png, "__func__", FileStore.upright_png):
            with self.db.transaction() as db:
                source(db, digest)
            res = self.store.upright_png(data, digest, exif, rotation)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], str) and res[1]:
                with self.db.transaction(write=True) as db:
                    source(db, digest)
                    db.execute(
                        "INSERT INTO preview_bindings(source_sha, variant, blob_sha) VALUES (?, ?, ?) "
                        "ON CONFLICT(source_sha, variant) DO UPDATE SET blob_sha=excluded.blob_sha",
                        (digest, variant, res[1]),
                    )
            return res
        with self.db.transaction() as db:
            source(db, digest)
            row = db.execute(
                "SELECT blob_sha FROM preview_bindings WHERE source_sha=? AND variant=?",
                (digest, variant),
            ).fetchone()
        if row:
            png = self.store.read_verified_upright_blob(digest, row[0])
            if png is not None:
                return png, row[0]
        png = LocalOCR.encode_png(data, exif, rotation)
        sha = self.store.store_upright_blob(digest, png, idx_name)
        with self.db.transaction(write=True) as db:
            source(db, digest)
            db.execute(
                "INSERT INTO preview_bindings(source_sha, variant, blob_sha) VALUES (?, ?, ?) "
                "ON CONFLICT(source_sha, variant) DO UPDATE SET blob_sha=excluded.blob_sha",
                (digest, variant, sha),
            )
        return png, sha

    def upright_png(self, data, digest, exif, rotation, *, verified: bool = False):
        # A concurrent preview/export must not recreate a deleted material's cache.
        with self._review_lock(digest):
            return self._ensure_upright_png_locked(data, digest, exif, rotation, verified=verified)

    @staticmethod
    def _extract_png_size(png: bytes) -> tuple[int, int] | None:
        if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        w, h = struct.unpack_from(">II", png, 16)
        if 0 < w <= 2400 and 0 < h <= 2400:
            return int(w), int(h)
        return None

    def _sync_rendered_pdf_page_size(self, digest: str, page: int, size: tuple[int, int] | None) -> None:
        if size is None:
            return
        w, h = size
        with self._pdf_meta_lock(digest):
            with self._meta_lock:
                cached = self._pdf_meta.get(digest)
                if cached is not None and 1 <= page <= len(cached["pages"]):
                    pages = list(cached["pages"])
                    pages[page - 1] = {"width": w, "height": h}
                    cached["pages"] = pages

    def _overlay_rendered_pdf_sizes(self, digest: str, pages: list[dict]) -> list[dict]:
        with self.db.transaction() as db:
            rows = db.execute(
                "SELECT variant, blob_sha, width, height FROM preview_bindings "
                "WHERE source_sha=? AND variant LIKE 'pdf:v1:%'",
                (digest,),
            ).fetchall()
        if not rows:
            return list(pages)
        updated = list(pages)
        backfills: list[tuple[int, int, str, str, str]] = []
        for variant, blob_sha, w, h in rows:
            try:
                pnum = int(str(variant).rsplit(":", 1)[-1])
                if not (1 <= pnum <= len(updated)):
                    continue
                if isinstance(w, int) and isinstance(h, int) and 0 < w <= 2400 and 0 < h <= 2400:
                    updated[pnum - 1] = {"width": w, "height": h}
                    continue
                png = self.store.read_verified_upright_blob(digest, str(blob_sha))
                if png is None:
                    continue
                dims = self._extract_png_size(png)
                if dims is not None:
                    updated[pnum - 1] = {"width": dims[0], "height": dims[1]}
                    backfills.append((dims[0], dims[1], digest, str(variant), str(blob_sha)))
            except (OSError, ValueError):
                continue
        if backfills:
            with self.db.transaction(write=True) as db:
                db.executemany(
                    "UPDATE preview_bindings SET width=?, height=? "
                    "WHERE source_sha=? AND variant=? AND blob_sha=?",
                    backfills,
                )
        return updated

    def pdf_page_png_with_hash(self, data, digest, page):
        variant = f"pdf:v1:{int(page)}"
        idx_name = f"pdf-page-v1-{int(page)}.sha256"
        dims: tuple[int, int] | None = None
        with self._review_lock(digest):
            if getattr(self.store.pdf_page_png_with_hash, "__func__", self.store.pdf_page_png_with_hash) is not getattr(FileStore.pdf_page_png_with_hash, "__func__", FileStore.pdf_page_png_with_hash):
                with self.db.transaction() as db:
                    source(db, digest)
                return self.store.pdf_page_png_with_hash(data, digest, page)
            with self.db.transaction() as db:
                source(db, digest)
                row = db.execute(
                    "SELECT blob_sha, width, height FROM preview_bindings WHERE source_sha=? AND variant=?",
                    (digest, variant),
                ).fetchone()
            if row:
                blob_sha, bw, bh = str(row[0]), row[1], row[2]
                png = self.store.read_verified_upright_blob(digest, blob_sha)
                if png is not None:
                    dims = self._extract_png_size(png)
                    if dims is not None and not (isinstance(bw, int) and isinstance(bh, int) and (bw, bh) == dims):
                        with self.db.transaction(write=True) as db:
                            db.execute(
                                "UPDATE preview_bindings SET width=?, height=? "
                                "WHERE source_sha=? AND variant=? AND blob_sha=?",
                                (dims[0], dims[1], digest, variant, blob_sha),
                            )
                    result_pair = (png, blob_sha)
                else:
                    result_pair = None
            else:
                result_pair = None
            if result_pair is None:
                png = LocalOCR.pdf_page(data, page)
                dims = self._extract_png_size(png)
                sha = self.store.store_upright_blob(digest, png, idx_name)
                with self.db.transaction(write=True) as db:
                    source(db, digest)
                    db.execute(
                        "INSERT INTO preview_bindings(source_sha, variant, blob_sha, width, height) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(source_sha, variant) DO UPDATE SET "
                        "blob_sha=excluded.blob_sha, width=excluded.width, height=excluded.height",
                        (digest, variant, sha, dims[0] if dims else None, dims[1] if dims else None),
                    )
                result_pair = (png, sha)
        self._sync_rendered_pdf_page_size(digest, int(page), dims)
        return result_pair

    def pdf_page_png(self, data, digest, page):
        return self.pdf_page_png_with_hash(data, digest, page)[0]

    def _pdf_meta_lock(self, digest: str) -> Lock:
        with self._meta_lock:
            return self._pdf_inflight.setdefault(digest, Lock())

    def pdf_pages_info(self, digest: str, data: bytes) -> dict:
        if os.name != "nt":
            return {"available": False, "page_count": None, "pages": []}
        cur_pdf_fn = getattr(LocalOCR.pdf_page, "__func__", LocalOCR.pdf_page)
        if cur_pdf_fn is not _ORIG_LOCAL_PDF_PAGE or subprocess.run is not _ORIG_SUBPROCESS_RUN:
            return {**json.loads(LocalOCR.pdf_page(data, 0)), "available": True}
        with self._meta_lock:
            cached = self._pdf_meta.get(digest)
            if cached is not None:
                self._pdf_meta.move_to_end(digest)
                return {**cached, "pages": list(cached["pages"])}
        with self._pdf_meta_lock(digest):
            with self._meta_lock:
                cached = self._pdf_meta.get(digest)
                if cached is not None:
                    self._pdf_meta.move_to_end(digest)
                    return {**cached, "pages": list(cached["pages"])}
            parsed = _fast_pdf_pages_info(data)
            if parsed is None:
                parsed = json.loads(LocalOCR.pdf_page(data, 0))
            synced_pages = self._overlay_rendered_pdf_sizes(digest, parsed["pages"])
            result = {**parsed, "pages": synced_pages, "available": True}
            with self._meta_lock:
                self._pdf_meta[digest] = result
                while len(self._pdf_meta) > 1024:
                    self._pdf_meta.popitem(last=False)
            return {**result, "pages": list(result["pages"])}

    def check_upright(self, digest, copy_hash, version):
        record, _, info, mime, locked = self.file_image(digest, version)
        if self._orientation_status(record, info, mime, locked)["copy_hash"] != copy_hash:
            raise StateConflict("回正副本已变更，请刷新预览")

    def _orientation_status(self, record, info, mime, locked):
        supported = mime in RASTER_TYPES.values() and not info.reason
        convert = supported and (info.needs_upright(record.rotation) or mime in ("image/tiff", "image/bmp"))
        sha = self._bound_upright_hash(record.sha256, info.exif, record.rotation) if convert else None
        return {"rotation": record.rotation, "rotation_source": record.rotation_source,
                "rotation_version": record.rotation_version, "exif_orientation": info.exif,
                "supports_rotation": supported, "rotation_reason": None if supported else info.reason or "格式与原件不符",
                "locked": locked, "needs_upright_copy": convert, "has_upright_copy": sha is not None, "copy_hash": sha}

    @staticmethod
    def _check_image_codec(data):
        try:
            LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], data)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc

    def orientation(self, digest):
        record, data, info, mime, locked = self.file_image(digest)
        status = self._orientation_status(record, info, mime, locked)
        if status["supports_rotation"]:
            can_cache = (
                getattr(self._check_image_codec, "__func__", self._check_image_codec)
                is getattr(Service._check_image_codec, "__func__", Service._check_image_codec)
                and getattr(LocalOCR.run_bytes, "__func__", LocalOCR.run_bytes) is _ORIG_RUN_BYTES
                and subprocess.run is _ORIG_SUBPROCESS_RUN
            )
            ok = False
            if can_cache:
                with self._meta_lock:
                    ok = self._codec_ok.get(digest, False)
                    if ok:
                        self._codec_ok.move_to_end(digest)
            if not ok:
                try:
                    self._check_image_codec(data)
                except ValueError as exc:
                    status.update(supports_rotation=False, rotation_reason=str(exc))
                else:
                    if can_cache:
                        with self._meta_lock:
                            self._codec_ok[digest] = True
                            while len(self._codec_ok) > 1024:
                                self._codec_ok.popitem(last=False)
        return status

    def set_orientation(self, digest, change):
        with self._review_lock(digest):
            record, data, info, mime, locked = self.file_image(digest, change.expected_rotation_version)
            if locked:
                raise StateConflict("受保护事项的材料无法修改方向")
            if mime not in RASTER_TYPES.values() or info.reason:
                raise ValueError(info.reason or "此材料格式不支持旋转")
            automatic = record.rotation if record.rotation_source == "auto" else record.auto_rotation
            angle = change.rotation if change.mode == "manual" else automatic
            if info.needs_upright(angle) or mime in ("image/tiff", "image/bmp"):
                if self._bound_upright_hash(digest, info.exif, angle):
                    self._check_image_codec(data)
                self._ensure_upright_png_locked(data, digest, info.exif, angle, verified=True)
            else:
                self._check_image_codec(data)
            with self.db.transaction(write=True) as db:
                current = self._editable_material(db, digest)
                self.check_direction(current, change.expected_rotation_version)
                record = current.model_copy(update={"rotation": angle, "rotation_source": change.mode,
                                                    "auto_rotation": automatic, "local_repair_version": 0,
                                                    "rotation_version": current.rotation_version + 1})
                db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (record.source_json(), digest))
            return self._orientation_status(record, info, mime, False)

    @staticmethod
    def _loses_direction_evidence(current, candidate):
        if current.status != "parsed" or current.role == "other":
            return False
        orders = order_numbers(current)
        return (not candidate.preserves_evidence(current)
                or bool(orders and order_numbers(candidate) != orders)
                or (current.valid_paid_amount is not None and candidate.valid_paid_amount != current.valid_paid_amount))

    def _apply_orientation_read(self, db, current, candidate):
        if current.manually_verified:
            raise StateConflict("材料已人工核定")
        if (candidate.status != "parsed" or candidate.role == "other" or candidate.role_review_required
                or (current.manual_role and current.role != candidate.role) or self._loses_direction_evidence(current, candidate)):
            return _ORIENTATION_RETAINED
        merged = merge_background_parse(current, candidate)
        record = merged.model_copy(update={"rotation": current.rotation, "rotation_version": current.rotation_version,
                                           "rotation_source": current.rotation_source, "auto_rotation": current.auto_rotation})
        if record != current:
            self._save_source(db, record)
        return "已按当前方向重新识别"

    def reprocess_orientation(self, digest, change):
        record, data, info, mime, locked = self.file_image(digest, change.expected_rotation_version)
        if locked or record.manually_verified:
            raise StateConflict("材料已核定或所属事项已封板")
        if mime not in RASTER_TYPES.values() or info.reason:
            raise ValueError(info.reason or "此材料格式不支持旋转")
        state = record.model_copy(update={"rotation": change.rotation, "rotation_source": "manual"})
        candidate = inspect_source(data, record.original_name, digest, self.store, self.ocr, record.format, orientation=state)
        with self._review_lock(digest), self.db.transaction(write=True) as db:
            current = self._editable_material(db, digest)
            if current != record:
                raise StateConflict("材料已更新，请刷新后重试")
            if db.execute("SELECT 1 FROM recognition_jobs WHERE sha256=? AND status IN ('queued','running')",
                          (digest,)).fetchone():
                raise StateConflict("材料正在识别中，请稍后重试")
            notice = self._apply_orientation_read(db, current, candidate)
            now = _utc_now()
            db.execute("""INSERT INTO recognition_jobs(sha256,orientation_version,status,attempts,error,created_at,updated_at)
                          VALUES (?,?,'done',1,?,?,?)""",
                       (digest, current.rotation_version, notice if notice == _ORIENTATION_RETAINED else None, now, now))
            return {"notice": notice}

    def set_role(self, digest: str, role: Role, expected_version=None):
        with self._review_lock(digest), self._copy_change() as db:
            record = self._change_role(db, digest, role, expected_version)
            self._reconcile(db)
        return record

    def _change_role(self, db, digest, role, expected_version):
        current = self._editable_material(db, digest)
        if expected_version is not None and expected_version != current.role_version:
            raise StateConflict("材料角色已更新，请刷新后重试")
        changes: dict[str, Any] = dict(
            role=role,
            role_review_required=False,
            manual_role=True,
            role_source=None,
            local_repair_version=0,
            last_recognition=None,
            role_version=current.role_version + 1,
        )
        if role != current.role:
            facts = list(current.extracted_facts)
            if not any(f.get("field") == "role" for f in facts):
                facts.append(dict(field="role", value=current.role, source="initial"))
            changes["extracted_facts"] = facts
            if current.role == "payment" and not current.manually_verified:
                changes["paid_amount_cents"] = None
            if current.role == "invoice":
                changes["invoice"] = None
            if current.manually_verified:
                changes["manually_verified"] = False
        candidate = current.vision_candidate
        if candidate and candidate.weak_role:
            changes.update(vision_candidate=None, llm_error=None, llm_error_code=None)
            if candidate.role == role and role in ("detail", "payment") and current.amount_cents is None:
                changes.update(amount_cents=candidate.amount_cents, event_date=current.event_date or candidate.event_date)
                base_facts = list(changes.get("extracted_facts", current.extracted_facts))
                changes["extracted_facts"] = [*base_facts, dict(field="amount_cents", value=candidate.amount_cents, source="vision")]
        elif not candidate:
            if current.llm_error == "大模型结果与本地材料不一致，请人工核对":
                changes.update(llm_error=None, llm_error_code=None)
        record = current.model_copy(update=changes)
        self._save_source(db, record, reconcile=False)
        if role != "itinerary":
            db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE sha256=?", (digest,))
        return record

    def verify_invoice(self, digest: str, invoice: InvoiceRecord):
        with self._review_lock(digest), self._copy_change() as db:
            current = self._editable_material(db, digest)
            record = current.model_copy(update={
                "role": "invoice", "status": "parsed", "invoice": invoice, "amount_cents": invoice.amount_cents,
                "event_date": invoice.issue_date, "manually_verified": True, "role_review_required": False,
                "role_version": current.role_version+1, "vision_candidate": None, "llm_error": None, "llm_error_code": None,
                "last_recognition": None})
            self._save_source(db, record)
            db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE sha256=?", (digest,))
            return record

    @staticmethod
    def _insert_expense(db, item):
        db.execute("""INSERT INTO expenses
                   (id,title,category,claim_amount_cents,reason,expense_date,amount_source,auto_created,manual_amount_cents,
                    title_locked,category_locked,reason_locked)
                   VALUES (:id,:title,:category,:claim_amount_cents,:reason,:expense_date,:amount_source,:auto_created,:manual_amount_cents,
                           :title_locked,:category_locked,:reason_locked)""",
                   item.model_dump(mode="json"))

    @staticmethod
    def _draft_amount(src):
        if (paid := src.valid_paid_amount) is not None:
            return paid, "payment"
        if src.role in ("invoice", "detail", "itinerary") and src.amount_cents is not None:
            return src.amount_cents, "estimated"
        return 0, "pending"

    def _finish_auto(self, db, digest):
        # Both callers hold a write transaction. Duplicate arrivals during OCR
        # share the same material and the same draft.
        if not db.execute("SELECT 1 FROM captures WHERE sha256=? AND group_mode='auto'", (digest,)).fetchone():
            return
        src = source(db, digest)
        amount, provenance = self._draft_amount(src)
        links = db.execute("SELECT expense_id FROM attachments WHERE sha256=? LIMIT 2", (digest,)).fetchall()
        if len(links) > 1:
            return
        if links:
            target = links[0][0]
        else:
            if not db.execute("SELECT 1 FROM captures WHERE sha256=? AND group_mode='auto' AND auto_handled=0",
                              (digest,)).fetchone():
                return
            ride = src.role == "itinerary"
            draft_id = uuid5(NAMESPACE_URL, "reimburse:auto:" + digest).hex
            if db.execute("SELECT 1 FROM expenses WHERE id=?", (draft_id,)).fetchone():
                draft_id = uuid4().hex
            item = ExpenseItem(id=draft_id, title=draft_title([src]),
                               claim_amount_cents=amount, amount_source=provenance, auto_created=True,
                               category="transport" if ride else "general", expense_date=src.event_date)
            self._insert_expense(db, item)
            target = item.id
            bundles.attach(db, target, digest)
        db.execute("UPDATE captures SET expense_id=?, auto_handled=1 WHERE sha256=? AND group_mode='auto' AND auto_handled=0",
                   (target, digest))
        # Duplicate deliveries can finish against an already submitted owner. Link the receipt only.
        if self._material_sealed(db, digest):
            return
        self._reconcile(db)
        return True

    def create(self, fields: ExpenseFields):
        item = ExpenseItem(**fields.model_dump(), id=uuid4().hex, manual_amount_cents=fields.claim_amount_cents,
                           title_locked=True, category_locked=True, reason_locked=bool(fields.reason))
        with self.db.transaction(write=True) as db:
            self._insert_expense(db, item)
        return item

    def update(self, item_id: str, changes: dict, expected_reason: str | None = None):
        with self._copy_change() as db:
            old = bundles.editable(db, item_id)
            for field in ("title", "category", "reason"):
                if field in changes and changes[field] != getattr(old, field):
                    changes.setdefault(field + "_locked", True)
            if changes.get("claim_amount_cents", old.claim_amount_cents) != old.claim_amount_cents:
                changes.setdefault("amount_locked", True)
            if expected_reason is not None and old.reason != expected_reason:
                raise StateConflict("事由已在其他窗口修改，请重新打开编辑器")
            if changes.get("amount_locked"):
                payments = (source_from_row(row) for row in db.execute(
                    """SELECT s.* FROM sources s JOIN attachments a USING(sha256)
                       WHERE a.expense_id=? AND s.role='payment'""", (item_id,)))
                signature = lock_evidence(payments)
                if not signature and "claim_amount_cents" not in changes:
                    raise ValueError("请先关联支付凭证再核对锁定")
                changes = {**changes, "lock_evidence": signature}
            elif changes.get("amount_locked") is False:
                changes = {**changes, "lock_evidence": ""}
            if ("claim_amount_cents" in changes and changes["claim_amount_cents"] != old.claim_amount_cents
                    or changes.get("amount_locked") and not old.amount_locked):
                changes = {**changes, "manual_amount_cents": changes.get("claim_amount_cents", old.claim_amount_cents)}
            if old.auto_created and "expense_date" in changes:
                changes = {**changes, "expense_date_locked": True}
            updated = ExpenseItem(**(old.model_dump() | changes))
            values = updated.model_dump(mode="json")
            columns = [k for k in ("title", "category", "reason", "expense_date", "title_locked", "category_locked",
                                   "reason_locked", "expense_date_locked", "amount_locked", "lock_evidence", "manual_amount_cents") if k in changes]
            if columns:
                assignments = ", ".join(f"{k}=:{k}" for k in columns)
                db.execute(f"UPDATE expenses SET {assignments} WHERE id=:id", values)
            self._recalculate_all(db)
            if (updated.reason, updated.category) != (old.reason, old.category):
                db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE expense_id=?", (item_id,))
            return expense(db, item_id)

    def confirm_paid_total(self, item_id, cents, expected_version, *,
                           expected_attachments=None, payments=(), invoices=(), allocations=()):
        hard_blockers = PAYMENT_BLOCKERS - {"支付金额证据冲突"}
        review_digests = sorted({*(u.sha256 for u in payments), *(u.sha256 for u in invoices)})
        with ExitStack() as stack:
            for digest in review_digests:
                stack.enter_context(self._review_lock(digest))
            ctx = self._copy_change() if (payments or invoices or allocations) else self.db.transaction(write=True)
            with ctx as db:
                item = bundles.editable(db, item_id)
                if item.amount_version != expected_version:
                    raise StateConflict("核对金额已变更，请刷新后重试")
                attached = {r[0] for r in db.execute("SELECT sha256 FROM attachments WHERE expense_id=?", (item_id,))}
                if expected_attachments is not None and attached != set(expected_attachments):
                    raise StateConflict("关联材料已变更，请刷新后重试")
                if any(u.sha256 not in attached for u in (*payments, *invoices, *allocations)):
                    raise StateConflict("关联材料已变更，请刷新后重试")
                for u in payments:
                    current = self._editable_material(db, u.sha256)
                    bundles.check_cross_owner(db, item_id, u.sha256)
                    if u.expected_role_version is not None and current.role_version != u.expected_role_version:
                        raise StateConflict("材料已更新，请刷新后重试")
                    if current.role != "payment":
                        raise StateConflict("材料角色已变更，请刷新后重试")
                    kept_facts = [
                        f for f in current.extracted_facts
                        if f.get("field") not in {"role", "paid_amount_cents", "amount_cents"}
                        and not (f.get("field") == "payment_exception" and f.get("value") not in hard_blockers)
                    ]
                    kept_facts.extend([
                        dict(field="role", value="payment", source="manual"),
                        dict(field="paid_amount_cents", value=u.paid_amount_cents, source="manual"),
                    ])
                    record = current.model_copy(update={
                        "status": "parsed", "paid_amount_cents": u.paid_amount_cents, "amount_cents": u.paid_amount_cents,
                        "manually_verified": True, "role_review_required": False, "role_version": current.role_version + 1,
                        "vision_candidate": None, "ocr_error": None, "llm_error": None, "llm_error_code": None,
                        "extracted_facts": kept_facts, "last_recognition": None,
                    })
                    self._save_source(db, record, reconcile=False)
                    db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE sha256=?", (u.sha256,))
                for inv in invoices:
                    current = self._editable_material(db, inv.sha256)
                    bundles.check_cross_owner(db, item_id, inv.sha256)
                    if inv.expected_role_version is not None and current.role_version != inv.expected_role_version:
                        raise StateConflict("材料已更新，请刷新后重试")
                    if current.role != "invoice":
                        raise StateConflict("材料角色已变更，请刷新后重试")
                    invoice_rec = InvoiceRecord(invoice_no=inv.invoice_no, amount_cents=inv.amount_cents, issue_date=inv.issue_date)
                    record = current.model_copy(update={
                        "role": "invoice", "status": "parsed", "invoice": invoice_rec, "amount_cents": invoice_rec.amount_cents,
                        "event_date": invoice_rec.issue_date, "manually_verified": True, "role_review_required": False,
                        "role_version": current.role_version + 1, "vision_candidate": None, "ocr_error": None,
                        "llm_error": None, "llm_error_code": None, "last_recognition": None,
                    })
                    self._save_source(db, record, reconcile=False)
                    db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE sha256=?", (inv.sha256,))
                for alloc in allocations:
                    if alloc.allocation_cents is None:
                        bundles.check_cross_owner(db, item_id, alloc.sha256)
                    db.execute("UPDATE attachments SET allocation_cents=? WHERE expense_id=? AND sha256=?",
                               (alloc.allocation_cents, item_id, alloc.sha256))
                payment_files = [f for t in bundles.transactions(db, item_id) for f in t.files if f.role == "payment"]
                db.execute("""UPDATE expenses SET manual_amount_cents=?,amount_locked=1,lock_evidence=?
                              WHERE id=?""", (cents, lock_evidence(payment_files), item_id))
                if payments or invoices or allocations:
                    self._reconcile(db)
                else:
                    self._recalculate_all(db)
                updated = expense(db, item_id)
                if updated.confirmed_amount_cents != cents:
                    raise StateConflict(updated.payment_warning or "实付依据已变更，请刷新后核对")
                return updated

    def delete(self, item_id: str):
        with self._progress_transaction([item_id]) as db:
            bundles.editable(db, item_id)
            self._delete_expenses(db, [item_id])
        self._collect_copies()

    def _delete_expenses(self, db, ids):
        owners = json.dumps(ids)
        # A duplicate auto capture can be queued with an owner or still awaiting its first link.
        db.execute("""WITH selected(id) AS (SELECT value FROM json_each(?))
                      UPDATE captures SET auto_handled=1 WHERE group_mode='auto' AND auto_handled=0 AND
                      (expense_id IN selected OR (expense_id IS NULL AND sha256 IN
                       (SELECT sha256 FROM attachments WHERE expense_id IN selected
                        EXCEPT SELECT sha256 FROM attachments WHERE expense_id NOT IN selected)))""", (owners,))
        db.execute("DELETE FROM expenses WHERE id IN (SELECT value FROM json_each(?))", (owners,))
        self._recalculate_all(db)

    def batch_delete(self, change: BatchDelete):
        ids = [entry.id for entry in change.items]
        if len(set(ids)) != len(ids):
            raise ValueError("所选事项重复")
        with self._progress_transaction(ids) as db:
            for expected in change.items:
                item = self._expected_expense(db, expected)
                if item.sealed and not change.allow_protected:
                    raise StateConflict("包含受保护事项，请重新确认删除")
            self._delete_expenses(db, ids)
        self._collect_copies()

    def _drain_retired_original(
        self,
        digest: str,
        *,
        expected_epochs: set[int] | None = None,
        obligation_cleanup_ids: set[int] | None = None,
        retry: bool = True,
    ) -> None:
        original = self.store.path(self.store.originals, digest)
        cid_json = json.dumps(sorted(obligation_cleanup_ids)) if obligation_cleanup_ids is not None else None
        backoffs = (0.002, 0.005, 0.01, 0.025, 0.05, 0.08, 0.12, None) if retry else (None,)
        for delay in backoffs:
            try:
                with self.db.transaction(write=True) as db:
                    if db.execute("SELECT 1 FROM sources WHERE sha256=?", (digest,)).fetchone():
                        db.execute("DELETE FROM retired_originals WHERE sha256=?", (digest,))
                        db.execute("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", (digest,))
                        settle_completed_cleanups(db)
                        return
                    if cid_json is not None:
                        still_owed = db.execute(
                            "SELECT 1 FROM cleanup_obligations "
                            "WHERE kind='original' AND digest=? AND cleanup_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                            (digest, cid_json),
                        ).fetchone()
                        if still_owed is None:
                            return
                    ret_row = db.execute(
                        "SELECT import_epoch FROM retired_originals WHERE sha256=?",
                        (digest,),
                    ).fetchone()
                    if ret_row is None:
                        db.execute("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", (digest,))
                        settle_completed_cleanups(db)
                        return
                    ret_epoch = int(ret_row[0])
                    if expected_epochs is not None and (ret_epoch == 0 or ret_epoch not in expected_epochs):
                        return
                    self.store.unlink(original)
                    self.store.clear_upright(digest)
                    db.execute("DELETE FROM preview_bindings WHERE source_sha=?", (digest,))
                    db.execute("DELETE FROM retired_originals WHERE sha256=?", (digest,))
                    db.execute("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", (digest,))
                    settle_completed_cleanups(db)
                return
            except OSError as exc:
                transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                if delay is None or not transient:
                    raise
                time.sleep(delay)

    def _collect_retired_originals_best_effort(self) -> None:
        with self.db.transaction() as db:
            pending = [r[0] for r in db.execute("SELECT sha256 FROM retired_originals").fetchall()]
        if not pending:
            return
        valid_pending = sorted({d for d in pending if isinstance(d, str) and _HEX64_RE.fullmatch(d)})
        with ExitStack() as stack:
            for digest in valid_pending:
                stack.enter_context(self._review_lock(digest))
            with self.db.transaction(write=True) as db:
                prune_corrupt_retired_rows(db)
                db.execute("DELETE FROM retired_originals WHERE sha256 IN (SELECT sha256 FROM sources)")
                db.execute(
                    "DELETE FROM cleanup_obligations WHERE kind='original' "
                    "AND digest IN (SELECT sha256 FROM sources)"
                )
                rows = [r[0] for r in db.execute("SELECT sha256 FROM retired_originals").fetchall()]
                cleaned: list[tuple[str]] = []
                for digest in rows:
                    try:
                        self.store.unlink(self.store.path(self.store.originals, digest))
                        self.store.clear_upright(digest)
                        cleaned.append((digest,))
                    except OSError as exc:
                        transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                        if not transient:
                            raise
                if cleaned:
                    db.executemany("DELETE FROM preview_bindings WHERE source_sha=?", cleaned)
                    db.executemany("DELETE FROM retired_originals WHERE sha256=?", cleaned)
                    db.executemany("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", cleaned)
                settle_completed_cleanups(db)

    def delete_file(
        self,
        digest: str,
        *,
        op_id: str | None = None,
        expected_import_epoch: int | None = None,
    ):
        if op_id is not None and expected_import_epoch is None:
            raise ValueError("携带删除操作标识时必须同时指定入库代次")
        target_cleanup_ids: set[int] = set()
        target_epochs: set[int] = set()
        deleted_now = False
        source_still_live = False
        already_completed = False
        legacy_untracked_orig = False
        need_orig = False
        strict_copies: set[str] = set()
        strict_ocr: set[str] = set()
        with self._review_lock(digest):
            with self.db.transaction(write=True) as db:
                prior_op = (
                    db.execute(
                        "SELECT cleanup_id, sha256, import_epoch, completed "
                        "FROM source_cleanups WHERE op_id=?",
                        (op_id,),
                    ).fetchone()
                    if op_id is not None else None
                )
                try:
                    record = source(db, digest)
                except MissingRecord:
                    record = None

                def collect_active_cleanup(cid: int, ep: int) -> None:
                    has_obl = db.execute(
                        "SELECT 1 FROM cleanup_obligations WHERE cleanup_id=? LIMIT 1",
                        (cid,),
                    ).fetchone()
                    if has_obl is None:
                        db.execute("UPDATE source_cleanups SET completed=1 WHERE cleanup_id=?", (cid,))
                    else:
                        target_cleanup_ids.add(cid)
                        if ep > 0:
                            target_epochs.add(ep)

                if prior_op is not None:
                    if prior_op["sha256"] != digest:
                        raise StateConflict("删除操作标识与目标材料不匹配")
                    if expected_import_epoch is not None and prior_op["import_epoch"] != expected_import_epoch:
                        raise StateConflict("删除操作标识与入库版本不匹配")
                    if prior_op["completed"]:
                        already_completed = True
                    else:
                        collect_active_cleanup(int(prior_op["cleanup_id"]), int(prior_op["import_epoch"]))
                        if not target_cleanup_ids:
                            already_completed = True
                    source_still_live = record is not None
                elif record is not None:
                    cur_epoch = int(record.import_epoch or 1)
                    if expected_import_epoch is not None and expected_import_epoch != cur_epoch:
                        if expected_import_epoch > cur_epoch:
                            raise StateConflict("材料入库版本已变更，请刷新后重试")
                        old_rows = db.execute(
                            "SELECT cleanup_id, import_epoch, completed FROM source_cleanups "
                            "WHERE sha256=? AND import_epoch=?",
                            (digest, expected_import_epoch),
                        ).fetchall()
                        for r in old_rows:
                            if not r["completed"]:
                                collect_active_cleanup(int(r[0]), int(r[1]))
                        if not target_cleanup_ids:
                            already_completed = True
                        source_still_live = True
                    else:
                        if self._material_sealed(db, digest):
                            raise StateConflict("已封板事项包含此材料，请先解封后再删除")
                        links = db.execute("SELECT expense_id,copy_hash FROM attachments WHERE sha256=?", (digest,)).fetchall()
                        copies = sorted({copy_hash for _, copy_hash in links if copy_hash})
                        companions = [r[0] for r in db.execute(
                            "SELECT DISTINCT ocr_copy_hash FROM recognition_jobs WHERE sha256=? AND ocr_copy_hash IS NOT NULL",
                            (digest,))]
                        original = self.store.path(self.store.originals, digest)
                        self.store.check_cleanup_path(original)
                        for copy_hash in copies:
                            self.store.check_cleanup_path(self.store.path(self.store.derived, copy_hash))
                        for companion in companions:
                            self.store.check_cleanup_path(self.store.path(self.store.ocr_staging, companion))

                        db.execute("DELETE FROM attachments WHERE sha256=?", (digest,))
                        bundles.prune(db)
                        self._cleanup_empty_auto_expenses(db, [item_id for item_id, _ in links])
                        db.execute("DELETE FROM recognition_jobs WHERE sha256=?", (digest,))
                        db.execute("DELETE FROM bundle_rejections WHERE left_sha=? OR right_sha=?", (digest, digest))
                        db.execute("DELETE FROM captures WHERE sha256=?", (digest,))
                        db.execute("DELETE FROM preview_bindings WHERE source_sha=?", (digest,))
                        db.execute("DELETE FROM sources WHERE sha256=?", (digest,))
                        db.execute(
                            "INSERT INTO retired_originals(sha256, import_epoch) VALUES (?, ?) "
                            "ON CONFLICT(sha256) DO UPDATE SET import_epoch=excluded.import_epoch",
                            (digest, cur_epoch),
                        )
                        owned_copies = [
                            c_sha for c_sha in copies
                            if not db.execute("SELECT 1 FROM attachments WHERE copy_hash=? LIMIT 1", (c_sha,)).fetchone()
                        ]
                        owned_companions = [
                            o_sha for o_sha in companions
                            if not db.execute(
                                "SELECT 1 FROM recognition_jobs WHERE ocr_copy_hash=? AND status IN ('queued', 'running') LIMIT 1",
                                (o_sha,),
                            ).fetchone()
                        ]
                        cur = db.execute(
                            "INSERT INTO source_cleanups(sha256, import_epoch, op_id, copies_json, ocr_json, completed) "
                            "VALUES (?, ?, ?, ?, ?, 0)",
                            (digest, cur_epoch, op_id, json.dumps(owned_copies), json.dumps(owned_companions)),
                        )
                        new_cid = int(cur.lastrowid)
                        db.execute("DELETE FROM cleanup_obligations WHERE kind='original' AND digest=?", (digest,))
                        db.execute("INSERT INTO cleanup_obligations VALUES (?, 'original', ?)", (new_cid, digest))
                        for c_sha in owned_copies:
                            db.execute("INSERT OR IGNORE INTO retired_copies VALUES (?)", (c_sha,))
                            db.execute("DELETE FROM cleanup_obligations WHERE kind='copy' AND digest=?", (c_sha,))
                            db.execute("INSERT INTO cleanup_obligations VALUES (?, 'copy', ?)", (new_cid, c_sha))
                        for o_sha in owned_companions:
                            db.execute("INSERT OR IGNORE INTO retired_ocr_staging VALUES (?)", (o_sha,))
                            db.execute("DELETE FROM cleanup_obligations WHERE kind='ocr' AND digest=?", (o_sha,))
                            db.execute("INSERT INTO cleanup_obligations VALUES (?, 'ocr', ?)", (new_cid, o_sha))
                        settle_completed_cleanups(db)
                        target_cleanup_ids.add(new_cid)
                        target_epochs.add(cur_epoch)
                        self._recalculate_all(db)
                        deleted_now = True
                else:
                    if expected_import_epoch is not None:
                        pending_rows = db.execute(
                            "SELECT cleanup_id, import_epoch, completed FROM source_cleanups "
                            "WHERE sha256=? AND import_epoch=?",
                            (digest, expected_import_epoch),
                        ).fetchall()
                        if not pending_rows:
                            raise MissingRecord("文件不存在")
                        for r in pending_rows:
                            if not r["completed"]:
                                collect_active_cleanup(int(r[0]), int(r[1]))
                        if not target_cleanup_ids:
                            already_completed = True
                    else:
                        pending_rows = db.execute(
                            "SELECT cleanup_id, import_epoch FROM source_cleanups WHERE sha256=? AND completed=0",
                            (digest,),
                        ).fetchall()
                        has_retired_orig = db.execute("SELECT 1 FROM retired_originals WHERE sha256=?", (digest,)).fetchone() is not None
                        if not pending_rows and not has_retired_orig:
                            raise MissingRecord("文件不存在")
                        for r in pending_rows:
                            collect_active_cleanup(int(r[0]), int(r[1]))
                        if not target_cleanup_ids and has_retired_orig:
                            legacy_untracked_orig = True
                        elif not target_cleanup_ids:
                            already_completed = True

                if target_cleanup_ids:
                    for kind, target_digest in db.execute(
                        "SELECT DISTINCT kind, digest FROM cleanup_obligations "
                        "WHERE cleanup_id IN (SELECT value FROM json_each(?))",
                        (json.dumps(sorted(target_cleanup_ids)),),
                    ).fetchall():
                        if kind == "original":
                            need_orig = True
                        elif kind == "copy":
                            strict_copies.add(target_digest)
                        elif kind == "ocr":
                            strict_ocr.add(target_digest)
                    if not need_orig and not strict_copies and not strict_ocr and not deleted_now:
                        already_completed = True
                elif legacy_untracked_orig:
                    need_orig = True

            if already_completed:
                return

            if deleted_now or not source_still_live:
                with self._meta_lock:
                    self._pdf_meta.pop(digest, None)
                    self._codec_ok.pop(digest, None)

            first_err: OSError | None = None
            if need_orig:
                try:
                    self._drain_retired_original(
                        digest,
                        expected_epochs=target_epochs if not legacy_untracked_orig else None,
                        obligation_cleanup_ids=target_cleanup_ids if not legacy_untracked_orig else None,
                        retry=True,
                    )
                except OSError as exc:
                    first_err = exc
            if strict_copies or deleted_now:
                try:
                    self._collect_copies(
                        only_digests=strict_copies if not deleted_now else None,
                        strict_digests=strict_copies,
                        obligation_cleanup_ids=target_cleanup_ids,
                        retry=True,
                    )
                except OSError as exc:
                    if first_err is None:
                        first_err = exc
            if strict_ocr or deleted_now:
                try:
                    self._collect_ocr_staging(
                        only_digests=strict_ocr if not deleted_now else None,
                        strict_digests=strict_ocr,
                        obligation_cleanup_ids=target_cleanup_ids,
                        retry=True,
                    )
                except OSError as exc:
                    if first_err is None:
                        first_err = exc
            if first_err is not None:
                raise first_err
            if target_cleanup_ids:
                with self.db.transaction(write=True) as db:
                    settle_completed_cleanups(db)

    def sync_state(self):
        with self.db.transaction() as db:
            revision = db.execute("SELECT revision FROM workspace_revision WHERE id=1").fetchone()[0]
            active = db.execute("""SELECT sha256,status,title_only FROM recognition_jobs
                                   WHERE status IN ('queued','running') ORDER BY id""")
            return {"revision": revision, "active_jobs": [
                {"sha256": row[0], "status": row[1], "title_only": bool(row[2])} for row in active]}

    @staticmethod
    def _singleton_draft(db, record, target):
        links = db.execute("SELECT expense_id,allocation_cents,copy_hash FROM attachments WHERE sha256=?",
                           (record.sha256,)).fetchall()
        if len(links) != 1:
            return None
        owner, allocation, copy_hash = links[0]
        if owner == target or allocation is not None or copy_hash:
            return None
        item = expense(db, owner)
        if (not item.auto_created or item.sealed or item.title_locked or item.category_locked or item.reason_locked
                or item.amount_locked or item.expense_date_locked or item.reason or item.manual_amount_cents is not None or item.lock_evidence
                or (item.expense_date is not None and item.expense_date != record.event_date)):
            return None
        if db.execute("SELECT 1 FROM attachments WHERE expense_id=? AND sha256!=?", (owner, record.sha256)).fetchone():
            return None
        if db.execute("SELECT 1 FROM bundle_rejections WHERE decision='split' AND (left_sha=? OR right_sha=?)",
                      (record.sha256, record.sha256)).fetchone():
            return None
        return owner

    @staticmethod
    def _cleanup_empty_auto_expenses(db, candidate_ids) -> list[str]:
        removed: list[str] = []
        seen: set[str] = set()
        for eid in candidate_ids:
            if not eid or eid in seen:
                continue
            seen.add(eid)
            if db.execute("SELECT 1 FROM attachments WHERE expense_id=? LIMIT 1", (eid,)).fetchone():
                continue
            db.execute("UPDATE captures SET auto_handled=1 WHERE expense_id=?", (eid,))
            deleted = db.execute(
                """DELETE FROM expenses
                   WHERE id=? AND auto_created=1 AND NOT sealed
                     AND NOT (title_locked OR category_locked OR reason_locked OR amount_locked OR expense_date_locked)
                     AND reason='' AND manual_amount_cents IS NULL AND lock_evidence=''
                     AND NOT EXISTS (SELECT 1 FROM attachments WHERE expense_id=expenses.id)""",
                (eid,),
            ).rowcount
            if deleted:
                removed.append(eid)
        return removed

    def attach(
        self,
        link: ExpenseAttachment,
        *,
        expected_role: Role | None = None,
        target_role: Role | None = None,
        expected_role_version=None,
        replace_allocation=None,
        move_from_others: bool = False,
        expected_owner_ids: list[str] | None = None,
    ):
        review = self._review_lock(link.sha256) if expected_role or target_role or move_from_others else nullcontext()
        with review, self._copy_change() as db:
            bundles.editable(db, link.expense_id)
            record = source(db, link.sha256)
            other_owners = []
            if expected_owner_ids is not None:
                other_owners = [r[0] for r in db.execute(
                    "SELECT expense_id FROM attachments WHERE sha256=? AND expense_id!=? ORDER BY expense_id",
                    (link.sha256, link.expense_id),
                )]
                if other_owners != sorted(set(expected_owner_ids)):
                    raise StateConflict("材料归属已变更，请刷新材料列表")
            if move_from_others:
                if expected_owner_ids is None:
                    raise StateConflict("跨事项移入需携带原归属事项校验")
                if self._material_sealed(db, link.sha256):
                    raise StateConflict("已封板事项包含此材料，请先解封后再移入")
                if expected_role is not None and record.role != expected_role:
                    raise StateConflict("材料角色已变更，请刷新后重新确认")
                if expected_role_version is not None and expected_role_version != record.role_version:
                    raise StateConflict("材料角色已更新，请刷新后重试")
                if db.execute(
                    "SELECT 1 FROM attachments WHERE expense_id=? AND sha256=?",
                    (link.expense_id, link.sha256),
                ).fetchone() and not replace_allocation:
                    raise StateConflict("此材料已关联到当前事项")
                for old_owner in other_owners:
                    peers = {
                        r[0]
                        for r in db.execute(
                            "SELECT sha256 FROM attachments WHERE expense_id=? AND sha256!=?",
                            (old_owner, link.sha256),
                        ).fetchall()
                    }
                    if peers:
                        bundles.reject(db, {link.sha256}, peers, "detach")
                    db.execute("DELETE FROM attachments WHERE expense_id=? AND sha256=?", (old_owner, link.sha256))
                    db.execute(
                        "UPDATE captures SET expense_id=? WHERE sha256=? AND expense_id=?",
                        (link.expense_id, link.sha256, old_owner),
                    )
                if target_role is not None and (target_role != record.role or record.role_review_required):
                    self._change_role(db, link.sha256, target_role, expected_role_version)
                elif expected_role and expected_role != "other" and record.role_review_required:
                    self._editable_material(db, link.sha256)
                    record = record.model_copy(
                        update={
                            "role_review_required": False,
                            "manual_role": True,
                            "role_version": record.role_version + 1,
                        }
                    )
                    self._save_source(db, record, reconcile=False)
                bundles.prune(db)
                if replace_allocation is None:
                    replace_allocation = "allocation_cents" in link.model_fields_set
                bundles.attach(db, link.expense_id, link.sha256, link.allocation_cents, replace=replace_allocation)
                db.execute("DELETE FROM ignored_candidates WHERE expense_id=? AND sha256=?", (link.expense_id, link.sha256))
                self._cleanup_empty_auto_expenses(db, other_owners)
                self._reconcile(db)
            else:
                explicit_share = link.allocation_cents is not None and record.role == "payment" and target_role is None
                if not explicit_share:
                    bundles.check_cross_owner(db, link.expense_id, link.sha256)
                if expected_role is not None and record.role != expected_role:
                    raise StateConflict("材料角色已变更，请刷新后重新确认")
                owner = self._singleton_draft(db, record, link.expense_id) if link.allocation_cents is None else None
                if target_role is not None:
                    if expected_role_version != record.role_version:
                        raise StateConflict("材料角色已更新，请刷新后重试")
                    used = db.execute("SELECT 1 FROM attachments WHERE sha256=?", (link.sha256,)).fetchone()
                    if used and not owner:
                        raise StateConflict("材料已关联到其他事项，请刷新材料列表")
                    if target_role != record.role or record.role_review_required:
                        self._change_role(db, link.sha256, target_role, expected_role_version)
                elif expected_role and expected_role != "other" and record.role_review_required:
                    self._editable_material(db, link.sha256)
                    record = record.model_copy(
                        update={
                            "role_review_required": False,
                            "manual_role": True,
                            "role_version": record.role_version + 1,
                        }
                    )
                    self._save_source(db, record, reconcile=False)
                if owner and (expected_role or target_role is not None):
                    db.execute("UPDATE captures SET expense_id=? WHERE sha256=? AND expense_id=?", (link.expense_id, link.sha256, owner))
                    db.execute("DELETE FROM attachments WHERE expense_id=? AND sha256=?", (owner, link.sha256))
                    bundles.prune(db)
                    self._cleanup_empty_auto_expenses(db, [owner])
                if replace_allocation is None:
                    replace_allocation = "allocation_cents" in link.model_fields_set
                bundles.attach(db, link.expense_id, link.sha256, link.allocation_cents, replace=replace_allocation)
                db.execute("DELETE FROM ignored_candidates WHERE expense_id=? AND sha256=?", (link.expense_id, link.sha256))
                self._reconcile(db)
            result = db.execute(
                "SELECT allocation_cents,transaction_id FROM attachments WHERE expense_id=? AND sha256=?",
                (link.expense_id, link.sha256),
            ).fetchone()
        return link.model_copy(update=dict(result)) if result else link

    def detach(self, item_id, digest) -> list[str]:
        with self._copy_change() as db:
            bundles.editable(db, item_id)
            others = {r[0] for r in db.execute("SELECT sha256 FROM attachments WHERE expense_id=?", (item_id,))}
            bundles.reject(db, {digest}, others, "detach")
            if not db.execute("DELETE FROM attachments WHERE expense_id=? AND sha256=?", (item_id, digest)).rowcount:
                raise MissingRecord("附件关联不存在")
            db.execute("UPDATE captures SET expense_id=NULL, auto_handled=1 WHERE sha256=? AND expense_id=?", (digest, item_id))
            bundles.prune(db)
            removed = self._cleanup_empty_auto_expenses(db, [item_id])
            self._recalculate_all(db)
            return removed

    @staticmethod
    def _graph_with_conflicts(db, item_id=None):
        all_sources = sources(db)
        by_hash = {s.sha256: s for s in all_sources}
        items = ([expense(db, item_id)] if item_id is not None else
                 [ExpenseItem(**dict(r)) for r in db.execute("SELECT * FROM expenses ORDER BY rowid")])
        linked = defaultdict(list)
        sql = "SELECT * FROM attachments"
        params = ()
        if item_id is not None:
            sql += " WHERE expense_id=?"
            params = (item_id,)
        for row in db.execute(sql + " ORDER BY rowid", params):
            link = ExpenseAttachment(**{k: row[k] for k in ExpenseAttachment.model_fields})
            copy = Copy(row["copy_hash"], row["copy_mode"]) if row["copy_hash"] else None
            linked[link.expense_id].append(ExportFile(by_hash[link.sha256], link, copy))
        groups = defaultdict(list)
        transactions = bundles.transactions(db, by_hash=by_hash)
        warnings = duplicate_payment_warnings(transactions)
        auto_members = {r[0] for r in db.execute("SELECT sha256 FROM auto_bundle_members")}
        conflicts = {n for n, r in invoice_index(all_sources).items() if r["conflict"]}
        for t in transactions:
            if item_id is None or item_id == t.expense_id:
                groups[t.expense_id].append(dict(**t.summary(warnings.get(t.id), conflicts),
                                                 auto_bound_hashes=sorted(auto_members & t.hashes)))
        for item in items:
            if item.auto_created:
                linked[item.id].sort(key=lambda f: f.source.sha256)
        return all_sources, [ExportItem(item, linked[item.id], groups[item.id]) for item in items], conflicts

    @classmethod
    def _graph(cls, db, item_id=None):
        all_sources, entries, _ = cls._graph_with_conflicts(db, item_id)
        return all_sources, entries

    @classmethod
    def _items_from_db(cls, db, item_id=None):
        _, entries, conflicts = cls._graph_with_conflicts(db, item_id)
        covered = defaultdict(set)
        for owner, _, digest in bundles.covered_payments(db):
            covered[owner].add(digest)
        lock_messages = {"关联支付凭证已变更，请重新核对锁定", "锁定金额与支付实付不一致"}
        result = []
        for e in entries:
            files = [f.source for f in e.files]
            bills = invoice_index(files)
            invoice_total = (sum(r["amount_cents"] for r in bills.values())
                             if bills and not conflicts.intersection(bills)
                             and all(f.invoice and f.status == "parsed" for f in files if f.role == "invoice") else None)
            # A stale manual lock can be corrected if every debit is still supported.
            review_total = e.item.confirmed_amount_cents
            if (review_total is None and e.transactions and e.item.amount_locked
                    and set(e.item.payment_warning.split("；")) <= lock_messages
                    and all(t["paid_cents"] is not None for t in e.transactions)):
                review_total = sum(t["paid_cents"] for t in e.transactions)
            result.append(dict(review_amount_cents=review_total, **e.item.model_dump(), transactions=e.transactions, invoice_total_cents=invoice_total,
                               excel_project=project_expense(e, None)[1],
                               status=bundles.material_status(e.item, files, conflicts,
                                      {f.source.sha256 for f in e.files if f.copy}, covered[e.item.id],
                                      {f.source.sha256: f.link.transaction_id for f in e.files}),
                               attachments=[dict(**f.link.model_dump(), derived=f.copy) for f in e.files]))
        return result

    def items(self, item_id=None):
        with self.db.transaction() as db:
            return self._items_from_db(db, item_id)

    def _read_cached_json(
        self, kind: str, domain_meta_key: str | None, compute: Callable[[sqlite3.Connection], bytes]
    ) -> tuple[bytes, int]:
        with self.db.transaction() as db:
            row = db.execute("SELECT revision FROM workspace_revision WHERE id=1").fetchone()
            if row is None:
                raise sqlite3.IntegrityError("工作区版本元数据缺失")
            ws_rev = int(row[0])
            if not self.db.has_revision_triggers:
                return compute(db), ws_rev
            if domain_meta_key is not None:
                drow = db.execute("SELECT int_value FROM runtime_meta WHERE key=?", (domain_meta_key,)).fetchone()
                domain_rev = int(drow[0]) if drow is not None else ws_rev
            else:
                domain_rev = ws_rev
            key = (id(self.db), self.db.init_epoch, kind, domain_rev)
            with self._snap_lock:
                cached = self._snap_cache.get(key)
                if cached is not None:
                    self._snap_cache.move_to_end(key)
                    return cached, ws_rev
            payload = compute(db)
            with self._snap_lock:
                self._snap_cache[key] = payload
                while len(self._snap_cache) > 12:
                    self._snap_cache.popitem(last=False)
            return payload, ws_rev

    def files_json_with_revision(self) -> tuple[bytes, int]:
        return self._read_cached_json("files", "sources_rev", lambda db: _SOURCE_LIST_ADAPTER.dump_json(sources(db), by_alias=True))

    def items_json_with_revision(self) -> tuple[bytes, int]:
        return self._read_cached_json("expenses", "expenses_rev", lambda db: _ANY_JSON_ADAPTER.dump_json(self._items_from_db(db, None)))

    def suggestions_json_with_revision(self) -> tuple[bytes, int]:
        return self._read_cached_json(
            "suggestions",
            None,
            lambda db: _ANY_JSON_ADAPTER.dump_json([proposal.card() for proposal in bundles.proposals(db)]),
        )

    def files_json(self) -> bytes:
        return self.files_json_with_revision()[0]

    def items_json(self) -> bytes:
        return self.items_json_with_revision()[0]

    def suggestions_json(self) -> bytes:
        return self.suggestions_json_with_revision()[0]

    def legacy_detail(self, item_id):
        # The original single-item endpoint exposed the manually reviewed value on a mismatch.
        # Accounting, the board, exports, and V2.1b detail all consume the strict stored amount.
        detail = self.items(item_id)[0]
        if (not detail["auto_created"] and len(detail["transactions"]) == 1
                and detail["payment_warning"] == "锁定金额与支付实付不一致"):
            detail["confirmed_amount_cents"] = detail["manual_amount_cents"]
        return detail

    def suggestions(self):
        with self.db.transaction() as db:
            return [proposal.card() for proposal in bundles.proposals(db)]

    def _current_assist_plans(self, candidates, config):
        if not (config.enabled and config.bundle_assist_enabled and self._assist_endpoint == (config.request_endpoint, config.model)):
            return []
        plans = []
        for key, spec in self._assist_plans.items():
            plan = candidates.proposal(*spec)
            if plan and plan.key == key:
                plans.append(plan)
        return plans

    def assist_state(self):
        with self.settings.lock:
            config = self.settings.load().text_llm
            if not (config.enabled and config.bundle_assist_enabled):
                return {"available": False, "suggestions": []}
            with self.db.transaction() as db:
                candidates = Candidates.read(db)
                return {"available": len(candidates.transactions) >= 2,
                        "suggestions": [p.card() for p in self._current_assist_plans(candidates, config)]}

    def analyze_bundles(self):
        config = self.settings.load().text_llm
        if not (config.enabled and config.bundle_assist_enabled and config.base_url.startswith("https://") and config.model.strip()):
            raise ValueError("请先启用纯文本字段整理和大模型辅助归集，并配置公网 HTTPS 端点与模型名称")
        with self.db.transaction() as db:
            candidates = Candidates.read(db)
        if len(candidates.transactions) < 2:
            return {"suggestions": [], "notice": "没有可以分析的未归集事项"}
        aliases, projection = candidates.projection()
        digest = fingerprint((projection, list(candidates.versions.items()), sorted(candidates.ignored)))

        @contextmanager
        def authorize():
            with self.settings.lock:
                if self.settings.load().text_llm != config:
                    raise llm_vision.VisionCancelled("纯文本归集设置已变更，请重新分析")
                yield

        def check_snapshot(db):
            current = Candidates.read(db)
            if current.versions != candidates.versions or current.ignored != candidates.ignored:
                raise StateConflict("未归集事项已变更，请重新分析")

        groups = self.text_assistant.analyze_bundles(config, authorize, check_snapshot, digest, projection,
                                                     lambda reply: candidates.validate(reply, aliases))
        cards, specs = [], {}
        with authorize(), self.db.transaction() as db:
            check_snapshot(db)
            for group in groups:
                spec = group["kind"], [aliases[i] for i in group["ids"]], group["reason"]
                proposal = candidates.proposal(*spec)
                cards.append(proposal.card())
                specs[proposal.key] = spec
            self._assist_plans = specs
            self._assist_endpoint = config.request_endpoint, config.model
        return {"suggestions": cards, "notice": "" if cards else "本次分析未发现可确认的归集建议"}

    def decide(self, key, accept):
        with self.settings.lock, self._copy_change() as db:
            if key in self._assist_plans:
                plans = self._current_assist_plans(Candidates.read(db), self.settings.load().text_llm)
            else:
                plans = bundles.proposals(db)
            proposal = next((p for p in plans if p.key == key), None)
            if proposal is None:
                raise StateConflict("建议已处理或依据已变更，请刷新")
            grouped = proposal.kind in ("multi_order", "trip", "multi_invoice")
            if not grouped:
                a, b = proposal.parts
            if not accept:
                if grouped:
                    db.execute("INSERT OR IGNORE INTO bundle_group_rejections VALUES (?)", (proposal.group_key(),))
                    db.executemany("INSERT OR IGNORE INTO bundle_group_members_rejected VALUES (?,?)",
                                   [(proposal.group_key(), f.sha256) for t in proposal.parts for f in t.files])
                else:
                    bundles.reject(db, a.hashes, b.hashes, "reject")
                return {"decision": "rejected"}
            if grouped:
                target = bundles.confirm_group(db, proposal)
            elif proposal.kind == "bind":
                target = bundles.bind(db, a, b)
            else:
                target = bundles.merge_items(db, [a.expense_id, b.expense_id])
            self._recalculate_all(db)
            return {"decision": "confirmed", "expense_id": target}

    def merge_expenses(self, ids):
        if len(set(ids)) != len(ids) or len(ids) < 2:
            raise ValueError("请至少选择两个不同的事项")
        with self._copy_change() as db:
            target = bundles.merge_items(db, ids)
            self._recalculate_all(db)
            return {"expense_id": target}

    def split(self, item_id, *, tx=None, digest=None):
        with self._copy_change() as db:
            old = bundles.editable(db, item_id)
            groups = bundles.transactions(db, item_id)
            group = next((t for t in groups if t.id == tx or digest in t.hashes), None)
            originals = {r[0] for r in db.execute("SELECT sha256 FROM attachments WHERE expense_id=?", (item_id,))}
            if not group and digest not in originals:
                raise MissingRecord("该事项中找不到所选交易或原件")
            selected = {digest} if digest else group.hashes
            remaining = originals - selected
            if not remaining:
                raise ValueError("该事项只包含所选材料")
            bundles.reject(db, selected, remaining, "split")
            files = [source(db, digest)] if digest else group.files
            new = ExpenseItem(id=uuid4().hex, title=draft_title(files), reason=old.reason,
                              reason_locked=old.reason_locked, auto_created=True, claim_amount_cents=0,
                              category="transport" if any(f.role=="itinerary" for f in files) else "general")
            self._insert_expense(db, new)
            if group and selected == group.hashes:
                new_tx = group.id
                db.execute("UPDATE transactions SET expense_id=? WHERE id=?", (new.id, new_tx))
            else:
                new_tx = uuid4().hex
                db.execute("INSERT INTO transactions VALUES (?,?,0)", (new_tx, new.id))
            for sha in selected:
                db.execute("UPDATE attachments SET expense_id=?,transaction_id=? WHERE expense_id=? AND sha256=?",
                           (new.id, new_tx, old.id, sha))
                db.execute("UPDATE captures SET expense_id=? WHERE expense_id=? AND sha256=?", (new.id, old.id, sha))
            self._recalculate_all(db)
            return {"expense_id": new.id}

    @contextmanager
    def _progress_transaction(self, ids, *, retry_members=False):
        owners = json.dumps(ids)

        def members(db):
            return db.execute("""SELECT expense_id,sha256 FROM attachments
                              WHERE expense_id IN (SELECT value FROM json_each(?))
                              ORDER BY expense_id,sha256""", (owners,)).fetchall()

        while True:
            with self.db.transaction() as db:
                attachments = members(db)
            # Upload authorization takes the digest lock before opening SQLite.
            # Wait in that same order, outside a write transaction.
            with ExitStack() as reviews:
                for digest in sorted({digest for _, digest in attachments}):
                    reviews.enter_context(self._review_lock(digest))
                with self.db.transaction(write=True) as db:
                    if members(db) != attachments:
                        if retry_members:
                            continue
                        raise StateConflict("关联材料已变更，请刷新后重试")
                    yield db
                    return

    def seal(self, item_id, sealed):
        with self._progress_transaction([item_id], retry_members=True) as db:
            current = expense(db, item_id)
            if current.progress != "unsubmitted":
                raise StateConflict("事项进度已锁定，请通过报销进度撤回")
            if current.legacy_sealed != sealed:
                db.execute("UPDATE expenses SET legacy_sealed=?,state_version=state_version+1 WHERE id=?", (sealed, item_id))
            if not sealed:
                self._reconcile(db)
            return {"sealed": sealed}

    @staticmethod
    def _expected_expense(db, expected):
        try:
            item = expense(db, expected.id)
        except MissingRecord as exc:
            raise StateConflict("所选事项已不存在，请刷新后重试") from exc
        if (item.progress != expected.expected_progress or item.state_version != expected.expected_state_version
                or item.amount_version != expected.expected_amount_version):
            raise StateConflict(f"「{item.title}」的进度或金额已变更，请刷新后重试")
        return item

    def change_progress(self, change: ProgressChange):
        ids = [entry.id for entry in change.items]
        if len(set(ids)) != len(ids):
            raise ValueError("批量进度请求包含重复事项")
        target = change.target_progress
        with self._progress_transaction(ids) as db:
            now = _utc_now()
            for expected in change.items:
                item = self._expected_expense(db, expected)

                amount = item.submitted_amount_cents
                submitted = item.submitted_at
                reimbursed = None
                if target == "unsubmitted" and (item.progress == "submitted" or item.legacy_sealed):
                    amount = submitted = None
                elif target == "submitted" and item.progress in ("unsubmitted", "reimbursed"):
                    if item.progress == "unsubmitted":
                        amount = item.confirmed_amount_cents
                    submitted = submitted or now
                elif target == "reimbursed" and item.progress in ("unsubmitted", "submitted"):
                    if item.progress == "unsubmitted":
                        amount = item.confirmed_amount_cents
                    reimbursed = now
                else:
                    raise StateConflict("不支持此报销进度变更，请刷新后核对")
                db.execute("""UPDATE expenses SET progress=?,legacy_sealed=0,submitted_amount_cents=?,
                           submitted_at=?,reimbursed_at=?,state_version=state_version+1 WHERE id=?""",
                           (target, amount, submitted, reimbursed, item.id))

            if target == "unsubmitted":
                self._reconcile(db)
            revision = db.execute("SELECT revision FROM workspace_revision WHERE id=1").fetchone()[0]
            return {"expense_ids": ids, "progress": target, "revision": revision}

    @staticmethod
    def _payout_pool(db, query):
        scope = query.scope
        if scope is None:
            has_submitted = db.execute("SELECT 1 FROM expenses WHERE progress='submitted' LIMIT 1").fetchone()
            scope = "submitted" if has_submitted else "unreimbursed"
        condition = {"submitted": "progress='submitted'", "unreimbursed": "1",
                     "selected": "id IN (SELECT value FROM json_each(?))"}[scope]
        args = (json.dumps(query.selected_ids),) if scope == "selected" else ()
        rows = db.execute(f"""SELECT id,title,expense_date,progress,state_version,amount_version,
                              CASE WHEN progress='submitted' THEN submitted_amount_cents
                              ELSE confirmed_amount_cents END AS amount_cents FROM expenses
                              WHERE NOT legacy_sealed AND progress!='reimbursed' AND {condition}
                              ORDER BY expense_date,id""", args)
        candidates, skipped = [], []
        for row in rows:
            if row["amount_cents"] is None:
                skipped.append({**row, "reason": "提交时金额待核对" if row["progress"]=="submitted" else "实付金额待核对"})
            else:
                candidates.append(dict(row))
        return scope, candidates, skipped

    def payout_preview(self, query: PayoutQuery):
        with self.db.transaction() as db:
            scope, candidates, skipped = self._payout_pool(db, query)
        amounts = {r["id"]: r["amount_cents"] for r in candidates}
        return dict(scope=scope, fallback=query.scope is None and scope=="unreimbursed", candidates=candidates,
                    skipped=skipped, skipped_count=len(skipped), total_cents=sum(amounts.values()),
                    premise="假设这笔到账只涉及当前范围，每个匹配事项按完整确认金额报销。差额单独登记。",
                    result=solve(amounts, query.received_amount_cents, query.required_ids, query.excluded_ids))

    def payout_confirm(self, change: PayoutConfirm):
        ids = [r.id for r in change.snapshot]
        if len(ids)!=len(set(ids)):
            raise ValueError("试算快照包含重复事项")
        fingerprint = content_hash(change.model_dump_json(exclude={"idempotency_key"}).encode())
        with self._progress_transaction(ids, retry_members=True) as db:
            prior = db.execute("SELECT matched_items_json FROM payout_reconciliations WHERE idempotency_key=?",
                               (change.idempotency_key,)).fetchone()
            if prior:
                saved = json.loads(prior[0])
                if saved["fingerprint"] != fingerprint:
                    raise StateConflict("该确认编号已用于另一笔登记")
                return saved["receipt"]
            _, candidates, skipped = self._payout_pool(db, change)
            rows = {r["id"]: r for r in candidates + skipped}
            if set(rows)!=set(ids) or any(any(rows[r.id][key]!=value for key,value in r.model_dump().items())
                                          for r in change.snapshot):
                raise StateConflict("候选事项、进度或金额已变更，请重新试算")
            amounts = {r["id"]:r["amount_cents"] for r in candidates}
            matched, returned = set(change.matched_ids), set(change.return_ids)
            required, excluded = set(change.required_ids), set(change.excluded_ids)
            if (len(matched)!=len(change.matched_ids) or len(returned)!=len(change.return_ids)
                    or (matched | returned | required | excluded) - amounts.keys() or required - matched
                    or matched & (excluded | returned)):
                raise ValueError("匹配或退回事项与试算范围、约束不符")
            if any(amounts[k]==0 and k not in required for k in matched):
                raise ValueError("零元事项须明确设为必含")
            if any(rows[k]["progress"]!="submitted" or (amounts[k]==0 and k not in excluded) for k in returned):
                raise ValueError("仅可退回明确未匹配的已提交事项")
            difference = change.received_amount_cents - sum(amounts[k] for k in matched)
            if difference and not change.confirm_difference:
                raise ValueError("请明确确认本次到账差额")
            now = _utc_now()
            db.executemany("""UPDATE expenses SET progress='reimbursed',submitted_amount_cents=?,reimbursed_at=?,
                              state_version=state_version+1 WHERE id=?""", [(amounts[k],now,k) for k in matched])
            if returned:
                db.executemany("""UPDATE expenses SET progress='unsubmitted',submitted_amount_cents=NULL,
                               submitted_at=NULL,state_version=state_version+1 WHERE id=?""", [(k,) for k in returned])
                self._reconcile(db)
            receipt = dict(idempotency_key=change.idempotency_key, matched_ids=sorted(matched),
                           returned_ids=sorted(returned), difference_cents=difference, created_at=now)
            payload = dict(fingerprint=fingerprint, receipt=receipt, matched_items=[rows[k] for k in sorted(matched)])
            db.execute("""INSERT INTO payout_reconciliations
                          (idempotency_key,received_amount_cents,matched_items_json,difference_cents,created_at)
                          VALUES (?,?,?,?,?)""", (change.idempotency_key,change.received_amount_cents,
                          json.dumps(payload, ensure_ascii=False),difference,now))
            return receipt

    def material_options(self, item_id):
        with self.db.transaction() as db:
            if expense(db, item_id).sealed:
                return []
            all_sources = sources(db)
            owners = defaultdict(set)
            for owner, digest in db.execute("SELECT expense_id,sha256 FROM attachments"):
                owners[digest].add(owner)
            expense_rows = {r["id"]: (r["title"], bool(r["sealed"])) for r in db.execute("SELECT id, title, sealed FROM expenses")}
            free, owned = [], []
            for record in all_sources:
                origin = sorted(owners[record.sha256])
                if not origin:
                    free.append({"file": record, "draft_title": None, "owner_ids": [], "owner_titles": []})
                elif item_id not in origin and not any(expense_rows.get(oid, ("", True))[1] for oid in origin):
                    otitles = [expense_rows[oid][0] for oid in origin if oid in expense_rows]
                    owned.append({
                        "file": record,
                        "draft_title": "、".join(otitles) or None,
                        "owner_ids": origin,
                        "owner_titles": otitles,
                    })
            return free + owned

    def ignore_candidate(self, item_id, digest, ignore):
        with self.db.transaction(write=True) as db:
            bundles.editable(db, item_id)
            source(db, digest)
            if ignore:
                db.execute("INSERT OR IGNORE INTO ignored_candidates VALUES (?,?)", (item_id, digest))
            else:
                db.execute("DELETE FROM ignored_candidates WHERE expense_id=? AND sha256=?", (item_id, digest))

    def ignored_candidates(self, item_id):
        with self.db.transaction() as db:
            expense(db, item_id)
            return [
                source_from_row(r)
                for r in db.execute(
                    "SELECT s.role, s.parse_json, e.import_epoch FROM ignored_candidates "
                    "JOIN sources s USING(sha256) LEFT JOIN source_epochs e USING(sha256) "
                    "WHERE expense_id=? ORDER BY ignored_candidates.rowid",
                    (item_id,),
                )
            ]

    def adjust_scope(self, item_id, digest, tx, expected_tx, *, preview):
        with self.db.transaction(write=True) as db:
            bundles.editable(db, item_id)
            link = db.execute("SELECT transaction_id FROM attachments WHERE expense_id=? AND sha256=?",
                              (item_id, digest)).fetchone()
            if not link or link[0] != expected_tx:
                raise StateConflict("材料归属已变更，请刷新")
            if tx is None:
                if source(db, digest).role not in bundles.SUPPORTING:
                    raise ValueError("只有订单详情、发票或行程单可设为事项共用")
            elif not db.execute("SELECT 1 FROM transactions WHERE expense_id=? AND id=?", (item_id, tx)).fetchone():
                raise StateConflict("所选交易已变更，请刷新")
            db.execute("SAVEPOINT adjust_scope")
            db.execute("UPDATE attachments SET transaction_id=? WHERE expense_id=? AND sha256=?", (tx, item_id, digest))
            bundles.prune(db)
            self._recalculate_all(db)
            item = expense(db, item_id)
            if preview:
                db.execute("ROLLBACK TO adjust_scope")
            db.execute("RELEASE adjust_scope")
            return item

    def candidates(self, item_id):
        with self.db.transaction() as db:
            all_sources, (entry,) = self._graph(db, item_id)
            if entry.item.sealed:
                return []
            linked = {f.source.sha256 for f in entry.files}
            owners = bundles.protected_owners(db) - {item_id}
            protected = {h for owner, h in db.execute("SELECT expense_id,sha256 FROM attachments") if owner in owners}
            protected.update(r[0] for r in db.execute("SELECT sha256 FROM ignored_candidates WHERE expense_id=?", (item_id,)))
            blocked = bundles.rejections(db)
            return [s for s in candidates(entry.item, all_sources, linked | protected, [f.source for f in entry.files])
                    if not denied({s.sha256}, linked, blocked)]

    def candidate_items(self, digest):
        with self.db.transaction() as db:
            record = source(db, digest)
            owners = {r[0] for r in db.execute("SELECT expense_id FROM attachments WHERE sha256=?", (digest,))}
            if owners & bundles.protected_owners(db):
                return []
            rows = db.execute("""SELECT * FROM expenses WHERE NOT sealed AND id NOT IN
                              (SELECT expense_id FROM attachments WHERE sha256=? UNION
                               SELECT expense_id FROM ignored_candidates WHERE sha256=?) ORDER BY rowid""", (digest, digest)).fetchall()
            if not rows:
                return []
            blocked = bundles.rejections(db)
            cand_ids = [r["id"] for r in rows]
            attached_by_item = defaultdict(list)
            for row in db.execute(
                "SELECT a.expense_id, s.role, s.parse_json FROM attachments a JOIN sources s USING(sha256) "
                "WHERE a.expense_id IN (SELECT value FROM json_each(?))",
                (json.dumps(cand_ids),),
            ):
                attached_by_item[row["expense_id"]].append(source_from_row(row))
            result = []
            for r in rows:
                item = ExpenseItem(**dict(r))
                attached = attached_by_item[item.id]
                if matches(item, record, attached) and not denied({digest}, {f.sha256 for f in attached}, blocked):
                    result.append(item)
            return result

    @staticmethod
    def _itinerary(db, item_id, digest):
        item = expense(db, item_id)
        original = source(db, digest)
        row = db.execute("SELECT * FROM attachments WHERE expense_id=? AND sha256=?", (item_id, digest)).fetchone()
        if row is None:
            raise MissingRecord("附件关联不存在")
        if item.category != "transport" or original.role != "itinerary":
            raise ValueError("请选择交通费事项已关联的行程单")
        return item, row

    def annotate(self, item_id, digest, mode: Mode, expected_reason: str):
        return self.annotate_all(item_id, mode, expected_reason, digest=digest)[digest]

    def annotate_all(self, item_id, mode, expected_reason, *, reason=None, expected_itineraries=None, digest=None):
        text = (expected_reason if reason is None else reason).strip()
        if not text:
            raise ValueError("请填写出行事由")

        def inputs(db):
            item = bundles.editable(db, item_id)
            if item.reason != expected_reason:
                raise StateConflict("事项事由已变更，请重新打开编辑器")
            if item.category != "transport":
                raise ValueError("请选择交通费事项")
            rows = db.execute("""SELECT s.*,a.copy_hash,a.copy_mode FROM attachments a JOIN sources s USING(sha256)
                               WHERE expense_id=? AND role='itinerary' ORDER BY sha256""", (item_id,))
            trips = {}
            for row in rows:
                trip = source_from_row(row)
                trips[trip.sha256] = _ItineraryInput(trip.format, _trip_date(trip) or str(item.expense_date or ""),
                                                     row["copy_hash"], row["copy_mode"])
            if expected_itineraries is not None and sorted(expected_itineraries) != list(trips):
                raise StateConflict("关联行程单已变更，请重新打开编辑器")
            if digest is not None and digest not in trips:
                raise MissingRecord("找不到已关联的行程单")
            title = item.title
            if mode == "standalone" and item.auto_created and not item.title_locked and text != item.reason:
                groups = bundles.transactions(db, item_id)
                title = expense_draft_title(groups, text) if groups else draft_title(bundles.shared_files(db)[item_id], text)
            return title, trips

        with self.db.transaction() as db:
            title, trips = inputs(db)
        if not trips and reason is None:
            raise ValueError("请先关联行程单")
        # Legacy attachment requests may annotate one PDF. Switching delivery method is item-wide.
        item_wide = digest is None or mode == "standalone" or any(t.copy_mode == "standalone" for t in trips.values())
        selected = trips if item_wide else {digest: trips[digest]}
        if mode != "standalone" and any(t.format != "pdf" for t in selected.values()):
            raise ValueError("当前行程单包含非 PDF 文件，请选择生成独立说明 PDF")
        rendered = {}
        statements = {}
        if selected:
            font = system_font(self.font_path)
            for sha, trip in selected.items():
                if mode == "standalone":
                    day = trip.travel_date
                    if day not in statements:
                        statements[day] = standalone_pdf(text, title=title, travel_date=day, font_path=font)
                    rendered[sha] = statements[day]
                else:
                    rendered[sha] = annotate_pdf(self.store.verified_original(sha), text, font_path=font, mode=mode)

        copies = {}
        try:
            with self.db.transaction(write=True) as db:
                if inputs(db) != (title, trips):
                    raise StateConflict("行程单或事由文件已变更，请重新打开编辑器")
                if text != expected_reason:
                    db.execute("UPDATE expenses SET reason=?,reason_locked=1 WHERE id=?", (text, item_id))
                    self._recalculate_all(db)
                for sha, result in rendered.items():
                    copy_hash = self.store.put(self.store.derived, result.data)
                    copies[sha] = Copy(copy_hash, result.mode)
                    db.execute("UPDATE attachments SET copy_hash=?,copy_mode=? WHERE expense_id=? AND sha256=?",
                               (copy_hash, result.mode, item_id, sha))
        except Exception:
            if copies:
                # A file published before a later write failed may also be referenced by another item.
                with self._copy_change() as db:
                    db.executemany("INSERT OR IGNORE INTO retired_copies VALUES (?)", [(c.sha256,) for c in copies.values()])
            raise
        try:
            self._collect_copies()
        except (OSError, ValueError, sqlite3.Error):
            # The save has committed. Retired files remain queued for the next collection.
            logging.getLogger(__name__).warning("事由文件已保存，旧副本将在下次清理时回收")
        return copies

    def preview_copy(self, item_id, digest, expected_hash, *, metadata_only=False):
        with self.db.transaction(write=not metadata_only) as db:
            _, row = self._itinerary(db, item_id, digest)
            if not row["copy_hash"]:
                raise MissingRecord("尚无当前事由的副本")
            if expected_hash != row["copy_hash"]:
                raise StateConflict("副本已更新，请刷新预览")
            if not metadata_only:
                return self.store.copy(expected_hash)

    def export(self, item_ids: list[str] | None = None, *, expected=()):
        with self.db.transaction(write=True) as db:
            for snapshot in expected:
                self._expected_expense(db, snapshot)
            observations, items = self._graph(db)
            if item_ids is not None:
                selected = set(item_ids)
                items = [entry for entry in items if entry.item.id in selected]
                if len(items) != len(selected):
                    raise MissingRecord("所选报销事项已不存在，请刷新后重试")
            copies = {f.copy.sha256 for entry in items for f in entry.files if f.copy}
            snapshot = {digest: self.store.copy(digest) for digest in copies}
        try:
            return export_zip(items, self.store.original, snapshot.__getitem__, observations=observations,
                              read_upright=self.upright_png)
        except (FileNotFoundError, MissingRecord) as exc:
            raise StateConflict("待导出的材料已不存在，请刷新后重新导出") from exc

    # --- M2: Device pairing, idempotent mobile capture, and async recognition queue ---

    @staticmethod
    def _device_from_row(row) -> DeviceRecord:
        return DeviceRecord(
            device_id=row["device_id"],
            name=row["name"],
            created_at=row["created_at"],
            last_seen_at=row["last_seen_at"],
            revoked_at=row["revoked_at"],
        )

    def register_device(self, name: str) -> tuple[DeviceRecord, str]:
        clean_name = _DEVICE_NAME.validate_python(name)
        device_id = uuid4().hex
        token = secrets.token_urlsafe(32)
        now = _utc_now()
        with self.db.transaction(write=True) as db:
            db.execute(
                "INSERT INTO devices(device_id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
                (device_id, clean_name, hash_token(token), now),
            )
            row = db.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
        return self._device_from_row(row), token

    def list_devices(self) -> list[DeviceRecord]:
        with self.db.transaction() as db:
            rows = db.execute("SELECT * FROM devices ORDER BY rowid DESC").fetchall()
        return [self._device_from_row(row) for row in rows]

    def pairing_code(self, device_id: str, *, numeric: bool = False):
        with self.db.transaction(write=True) as db:
            self._active_device(db, device_id)
            now = int(time.time())
            db.execute("DELETE FROM pairing_codes WHERE expires_at<=?", (now,))
            if numeric:
                for _ in range(32):
                    code = f"{secrets.randbelow(1_000_000):06d}"
                    if not db.execute("SELECT 1 FROM pairing_codes WHERE code_hash=?", (hash_token(code),)).fetchone():
                        break
                else:
                    raise StateConflict("暂时无法分配六位配对码，请稍后重试")
            else:
                code = secrets.token_urlsafe(32)
            expires = now + (600 if numeric else 300)
            db.execute("""INSERT INTO pairing_codes(device_id, kind, code_hash, expires_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(device_id, kind) DO UPDATE SET code_hash=excluded.code_hash, expires_at=excluded.expires_at""",
                       (device_id, "numeric" if numeric else "link", hash_token(code), expires))
        return {"code": code, "expires_at": expires}

    def exchange_code(self, code: str, peer: str):
        code = "".join(code.split())
        numeric = len(code) == 6 and code.isascii() and code.isdigit()
        with self.db.transaction(write=True) as db:
            now = int(time.time())
            if numeric:
                db.execute("DELETE FROM pairing_failures WHERE expires_at<=?", (now,))
                blocked = db.execute("SELECT 1 FROM pairing_failures WHERE peer=? AND failures>=5", (peer,)).fetchone()
                if blocked:
                    raise PairingRateLimited("配对码连续输错次数过多，请在 10 分钟后重试")
            row = db.execute("""DELETE FROM pairing_codes WHERE code_hash=? AND expires_at>? AND device_id IN
                                (SELECT device_id FROM devices WHERE revoked_at IS NULL) RETURNING device_id""",
                             (hash_token(code), now)).fetchone()
            if row:
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO browser_tokens(token_hash, device_id) VALUES (?, ?)", (hash_token(token), row[0]))
                db.execute("DELETE FROM pairing_failures WHERE peer=?", (peer,))
                return {"token": token}
            if numeric:
                db.execute("""INSERT INTO pairing_failures VALUES (?, 1, ?) ON CONFLICT(peer) DO UPDATE
                              SET failures=failures+1, expires_at=excluded.expires_at""", (peer, now + 600))
        # Commit the failed attempt before reporting the invalid code.
        raise DeviceAuthError("配对码无效、已兑换或已过期，请在电脑上重新生成")

    @staticmethod
    def _active_device(db, device_id):
        if not db.execute("SELECT 1 FROM devices WHERE device_id=? AND revoked_at IS NULL", (device_id,)).fetchone():
            raise DeviceAuthError("设备配对凭据无效或已吊销")

    def revoke_device(self, device_id: str) -> DeviceRecord:
        now = _utc_now()
        with self.db.transaction(write=True) as db:
            row = db.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
            if row is None:
                raise MissingRecord("设备不存在")
            if row["revoked_at"] is None:
                db.execute("UPDATE devices SET revoked_at=? WHERE device_id=?", (now, device_id))
                row = db.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
        return self._device_from_row(row)

    def delete_revoked_devices(self, device_id: str | None = None) -> int:
        with self.db.transaction(write=True) as db:
            target = "revoked_at IS NOT NULL"
            params = ()
            if device_id is not None:
                row = db.execute("SELECT revoked_at FROM devices WHERE device_id=?", (device_id,)).fetchone()
                if row is None:
                    raise MissingRecord("设备不存在")
                if row["revoked_at"] is None:
                    raise StateConflict("请先吊销设备，再删除记录")
                target += " AND device_id=?"
                params = (device_id,)
            selected = f"SELECT device_id FROM devices WHERE {target}"
            db.execute(f"UPDATE captures SET device_id=NULL WHERE device_id IN ({selected})", params)
            db.execute(f"DELETE FROM pairing_codes WHERE device_id IN ({selected})", params)
            # browser_tokens are removed by their ON DELETE CASCADE foreign key.
            return db.execute(f"DELETE FROM devices WHERE {target}", params).rowcount

    def authenticate_device(self, token: str | None) -> DeviceRecord:
        if not token or not token.strip():
            raise DeviceAuthError("缺少设备配对凭据（X-Device-Token）")
        cleaned = token.strip()
        digest = hash_token(cleaned)
        now = _utc_now()
        query = (
            "SELECT * FROM devices WHERE revoked_at IS NULL AND (token_hash=? OR device_id="
            "(SELECT device_id FROM browser_tokens WHERE token_hash=?))"
        )
        with self.db.transaction() as db:
            row = db.execute(query, (digest, digest)).fetchone()
        if row is None:
            raise DeviceAuthError("设备配对凭据无效或已吊销")
        if row["last_seen_at"] == now:
            return self._device_from_row(row)
        with self.db.transaction(write=True) as db:
            row = db.execute(query, (digest, digest)).fetchone()
            if row is None:
                raise DeviceAuthError("设备配对凭据无效或已吊销")
            if row["last_seen_at"] != now:
                row = db.execute(
                    "UPDATE devices SET last_seen_at=? WHERE device_id=? RETURNING *",
                    (now, row["device_id"]),
                ).fetchone()
        return self._device_from_row(row)

    @staticmethod
    def lan_addresses() -> list[str]:
        found: list[str] = []
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("10.255.255.255", 1))
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127."):
                    found.append(ip)
        except OSError:
            pass
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith("127.") and ip not in found:
                    found.append(ip)
        except OSError:
            pass
        return found

    def _capture_receipt(self, db, row, *, file_reused: bool = False, jobs_by_sha: dict | None = None) -> CaptureReceipt:
        if jobs_by_sha is not None:
            job = jobs_by_sha.get(row["sha256"])
        else:
            job = db.execute(
                "SELECT status, error FROM recognition_jobs WHERE sha256=? ORDER BY id DESC LIMIT 1",
                (row["sha256"],),
            ).fetchone()
        if job is not None:
            job_status, job_error = job["status"], job["error"]
        else:
            job_status, job_error = "done", None
        if row["receipt_json"]:
            return CaptureReceipt.model_validate_json(row["receipt_json"]).model_copy(update={
                "expense_id": row["expense_id"], "job_status": job_status, "job_error": job_error,
            })
        return CaptureReceipt(
            capture_id=row["capture_id"],
            sha256=row["sha256"],
            size_bytes=row["size_bytes"],
            original_name=row["original_name"],
            format=row["format"],
            received_at=row["received_at"],
            group_mode=row["group_mode"],
            expense_id=row["expense_id"],
            job_status=job_status,
            job_error=job_error,
            file_reused=file_reused,
        )

    def _cleanup_ocr_staging(self, ocr_copy_hash: str | None) -> None:
        if not ocr_copy_hash:
            return
        with self.db.transaction(write=True) as db:
            active = db.execute(
                "SELECT 1 FROM recognition_jobs WHERE ocr_copy_hash=? AND status IN ('queued', 'running') LIMIT 1",
                (ocr_copy_hash,),
            ).fetchone()
            if active is None:
                db.execute("INSERT OR IGNORE INTO retired_ocr_staging VALUES (?)", (ocr_copy_hash,))
        self._collect_ocr_staging(retry=False)

    def capture_file(
        self,
        data: bytes,
        name: str,
        capture_id: str,
        *,
        device_id: str | None,
        media_type: str | None = None,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
        group_mode: GroupMode = "none",
        expense_id: str | None = None,
        title: str | None = None,
        category: Category = "general",
        reason: str = "",
        role_hint: Role | None = None,
        ocr_image: bytes | None = None,
    ) -> tuple[CaptureReceipt, bool]:
        cid = _CAPTURE_ID.validate_python(capture_id)
        if group_mode not in ("none", "new", "recent", "expense", "auto"):
            raise ValueError("无效的分组模式")
        if role_hint is not None and role_hint not in ("payment", "detail", "invoice", "itinerary", "other"):
            raise ValueError("无效的材料角色")
        digest = verify_capture_integrity(data, expected_sha256, expected_size)
        clean_name = PureWindowsPath(name or "未命名").name or "未命名"
        fmt = source_format(data, clean_name, media_type)

        ocr_copy_hash: str | None = None
        now = _utc_now()
        enqueued = False
        try:
            with self._review_lock(digest), self.db.transaction(write=True) as db:
                # Serialize revocation, replay, grouping and publication of the job's inputs.
                if device_id is not None:
                    self._active_device(db, device_id)
                existing_cap = db.execute("SELECT * FROM captures WHERE capture_id=?", (cid,)).fetchone()
                if existing_cap is not None:
                    decision = decide_capture_idempotency(existing_cap["sha256"], digest)
                    if decision == "conflict":
                        raise StateConflict("同一 capture_id 已绑定不同内容的文件")
                    original = (CaptureReceipt.model_validate_json(existing_cap["receipt_json"]) if existing_cap["receipt_json"]
                                else self._capture_receipt(db, existing_cap))
                    self.store.put(self.store.originals, data)
                    return original.model_copy(update={"deduplicated": True}), False

                if ocr_image is not None and preview_type(ocr_image) != "image/png":
                    raise ValueError("ocr_image 必须是 PNG 图片")

                existing_src_row = db.execute(
                    "SELECT s.role, s.parse_json, e.import_epoch "
                    "FROM sources s LEFT JOIN source_epochs e USING(sha256) WHERE s.sha256=?",
                    (digest,),
                ).fetchone()
                file_reused = existing_src_row is not None
                needs_job = False
                if existing_src_row is None:
                    initial_role: Role = role_hint or "other"
                    placeholder = SourceFile(
                        sha256=digest,
                        original_name=clean_name,
                        format=fmt,
                        role=initial_role,
                        manual_role=role_hint is not None,
                        role_review_required=False,
                        status="unrecognized",
                    )
                    db.execute(
                        "INSERT INTO sources VALUES (?, ?, ?)",
                        (digest, placeholder.role, placeholder.source_json()),
                    )
                    needs_job = True
                elif not self._material_sealed(db, digest):
                    existing_src = source_from_row(existing_src_row)
                    if role_hint is not None and existing_src.role == "other" and not existing_src.manually_verified and not existing_src.manual_role:
                        existing_src = existing_src.model_copy(update={"role": role_hint, "role_review_required": False, "manual_role": True})
                        self._save_source(db, existing_src)
                    if (group_mode == "auto" and "paid_amount_cents" not in existing_src.model_fields_set
                            and not existing_src.manually_verified and not existing_src.manual_role):
                        needs_job = not db.execute("SELECT 1 FROM recognition_jobs WHERE sha256=? AND status IN ('queued','running')",
                                                   (digest,)).fetchone()
                    if existing_src.status == "unrecognized" and not existing_src.manually_verified:
                        if ocr_image is not None or (existing_src.format != fmt and fmt in SUPPORTED):
                            updated = existing_src.model_copy(update={"format": fmt, "original_name": clean_name})
                            self._save_source(db, updated)
                            needs_job = True

                target_expense_id: str | None = None
                clean_reason = (reason or "").strip()
                recent = None
                if group_mode == "recent":
                    recent = db.execute("SELECT id, reason FROM expenses WHERE NOT sealed ORDER BY rowid DESC LIMIT 1").fetchone()
                if group_mode in ("new", "recent") and recent is None:
                    new_item = ExpenseItem(
                        id=uuid4().hex,
                        title=default_draft_title(now, title),
                        category=category,
                        claim_amount_cents=0, manual_amount_cents=0,
                        reason=clean_reason,
                        expense_date=date.today(),
                    )
                    self._insert_expense(db, new_item)
                    target_expense_id = new_item.id
                elif recent is not None:
                    target_expense_id = recent["id"]
                    if clean_reason and not recent["reason"].strip():
                        db.execute("UPDATE expenses SET reason=?,reason_locked=1 WHERE id=?", (clean_reason, target_expense_id))
                elif group_mode == "expense":
                    if not expense_id:
                        raise ValueError("指定事项分组时必须提供 expense_id")
                    expense(db, expense_id)
                    target_expense_id = expense_id

                if target_expense_id is not None:
                    bundles.check_cross_owner(db, target_expense_id, digest)
                    bundles.attach(db, target_expense_id, digest)
                    self._recalculate_all(db)
                elif file_reused and group_mode == "auto":
                    # A duplicate has an immediate receipt even if OCR is still running.
                    owners = db.execute("SELECT expense_id FROM attachments WHERE sha256=? LIMIT 2", (digest,)).fetchall()
                    if len(owners) == 1:
                        target_expense_id = owners[0][0]

                db.execute(
                    """INSERT INTO captures
                       (capture_id, device_id, origin, sha256, size_bytes, original_name, format, group_mode, expense_id, received_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (cid, device_id, 'device' if device_id is not None else 'local', digest, len(data), clean_name, fmt, group_mode, target_expense_id, now),
                )
                if needs_job:
                    if ocr_image is not None:
                        ocr_copy_hash = self.store.put(self.store.ocr_staging, ocr_image)
                    db.execute(
                        """INSERT INTO recognition_jobs
                           (sha256, capture_id, ocr_copy_hash, status, attempts, error, created_at, updated_at)
                           VALUES (?, ?, ?, 'queued', 0, NULL, ?, ?)""",
                        (digest, cid, ocr_copy_hash, now, now),
                    )
                    enqueued = True
                self.store.put(self.store.originals, data)
                if group_mode == "auto" and not db.execute(
                    "SELECT 1 FROM recognition_jobs WHERE sha256=? AND NOT title_only AND status IN ('queued','running')", (digest,)
                ).fetchone():
                    self._finish_auto(db, digest)
                row = db.execute("SELECT * FROM captures WHERE capture_id=?", (cid,)).fetchone()
                receipt = self._capture_receipt(db, row, file_reused=file_reused)
                db.execute("UPDATE captures SET receipt_json=? WHERE capture_id=?", (receipt.model_dump_json(), cid))
        except Exception:
            self._cleanup_ocr_staging(ocr_copy_hash)
            raise

        if enqueued and self._wake is not None:
            self._wake()
        return receipt, True

    def get_capture(self, capture_id: str) -> CaptureReceipt:
        cid = _CAPTURE_ID.validate_python(capture_id)
        with self.db.transaction() as db:
            row = db.execute("SELECT * FROM captures WHERE capture_id=?", (cid,)).fetchone()
            if row is None:
                raise MissingRecord("采集记录不存在")
            return self._capture_receipt(db, row)

    def list_captures(self, limit: int = 50, origin: str | None = None) -> list[CaptureReceipt]:
        bounded = max(1, min(limit, 200))
        with self.db.transaction() as db:
            where = " WHERE origin=?" if origin is not None else ""
            rows = db.execute(
                f"SELECT * FROM captures{where} ORDER BY received_at DESC, rowid DESC LIMIT ?",
                (origin, bounded) if origin is not None else (bounded,),
            ).fetchall()
            if not rows:
                return []
            digests = list({row["sha256"] for row in rows})
            jobs_by_sha = {
                r["sha256"]: r
                for r in db.execute(
                    "SELECT sha256, status, error FROM recognition_jobs WHERE id IN ("
                    "SELECT MAX(id) FROM recognition_jobs WHERE sha256 IN (SELECT value FROM json_each(?)) GROUP BY sha256)",
                    (json.dumps(digests),),
                )
            }
            return [self._capture_receipt(db, row, jobs_by_sha=jobs_by_sha) for row in rows]

    def _enhance_image(self, local, data, companion):
        digest = local.sha256
        with self.db.transaction() as db:
            reviewed = source(db, digest)
            if (self._material_sealed(db, digest) or reviewed.rotation_version != local.rotation_version
                    or reviewed.role_version != local.role_version):
                return local
        config = self.settings.load().llm

        @contextmanager
        def authorize():
            with self._review_lock(digest), self.settings.lock:
                with self.db.transaction() as db:
                    current = source(db, digest)
                    if self._material_sealed(db, digest):
                        raise llm_vision.VisionCancelled()
                latest = self.settings.load().llm
                if (latest != config or current.format != local.format or current.rotation_version != local.rotation_version
                        or current.role_version != reviewed.role_version
                        or (current.role, current.manual_role) != (reviewed.role, reviewed.manual_role)
                        or not vision_allowed(local, current, latest)):
                    raise llm_vision.VisionCancelled()
                yield

        send = llm_vision.guarded_transport(self.llm_transport, authorize, config)
        return enhance_image(local, reviewed, data, companion, config, send, self.upright_png)

    def test_text_llm(self, draft):
        with self.settings.lock:
            saved = self.settings.load()
            config = saved.client_patch({"text_llm": draft}).text_llm
            # A draft may test a smaller budget. Increasing the monthly budget requires saving.
            config = config.model_copy(update={"monthly_max_calls": min(config.monthly_max_calls, saved.text_llm.monthly_max_calls)})

        @contextmanager
        def authorize():
            with self.settings.lock:
                if self.settings.load().text_llm != saved.text_llm:
                    raise llm_vision.VisionCancelled("纯文本设置已变更，请重新测试")
                yield
        return self.text_assistant.test(config, authorize)

    @staticmethod
    def _material_sealed(db, digest):
        return db.execute("""SELECT 1 FROM attachments JOIN expenses ON expenses.id=attachments.expense_id
                          WHERE attachments.sha256=? AND expenses.sealed=1 LIMIT 1""", (digest,)).fetchone() is not None

    def _text_review_open(self, db, previous, is_current=None):
        current = source(db, previous.sha256)
        return (not current.manually_verified and current.rotation_version == previous.rotation_version and current.role == previous.role
                and current.role_version == previous.role_version
                and current.manual_role == previous.manual_role and not self._material_sealed(db, previous.sha256)
                and (is_current is None or is_current(current)))

    def _save_product_name(self, db, previous, parsed):
        current = source(db, previous.sha256)
        if (not self._text_review_open(db, previous) or current.status != "parsed" or parsed.status != "parsed"
                or parsed.role != current.role or not needs_product_name(current.item_title)
                or not parsed.item_title or current.item_title != previous.item_title):
            return
        if current.invoice and (not parsed.invoice or current.invoice.invoice_no != parsed.invoice.invoice_no
                                or current.invoice.amount_cents != parsed.invoice.amount_cents):
            return
        if any(a and b and a != b for a, b in [(current.event_date, parsed.event_date),
                                                (current.order_no, parsed.order_no), (current.payment_no, parsed.payment_no)]):
            return
        old = (current.item_title or "").rstrip("…").removesuffix("...")
        if old and extended_name(old, [parsed.item_title]) != parsed.item_title:
            return
        evidence = [fact for fact in parsed.extracted_facts if fact.get("field") == "item_title"]
        if not any(fact.get("value") == parsed.item_title for fact in evidence):
            return
        facts = [fact for fact in current.extracted_facts if fact.get("field") != "item_title"]
        updated = current.model_copy(update={"item_title": parsed.item_title, "extracted_facts": facts + evidence})
        db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (updated.source_json(), current.sha256))
        owners = db.execute("""SELECT e.id,e.reason FROM expenses e JOIN attachments a ON a.expense_id=e.id
                            WHERE a.sha256=? AND e.auto_created AND NOT e.title_locked AND NOT e.sealed""",
                            (current.sha256,)).fetchall()
        for item_id, reason in owners:
            groups = bundles.transactions(db, item_id)
            if not groups:
                continue
            db.execute("UPDATE expenses SET title=? WHERE id=?", (expense_draft_title(groups, reason), item_id))

    def _enhance_text(self, local, previous, text, config, *, is_current=None):
        @contextmanager
        def authorize():
            with self._review_lock(local.sha256), self.settings.lock:
                with self.db.transaction() as db:
                    allowed = self._text_review_open(db, previous, is_current)
                if not allowed or self.settings.load().text_llm != config:
                    raise llm_vision.VisionCancelled("纯文本字段整理授权已变更")
                yield
        return self.text_assistant.enhance(local, text, config, authorize)

    def _retry_text_fields(self, data, src):
        if src.manually_verified or not src.text_llm_notice:
            raise StateConflict("材料的核定或整理状态已变更")
        config = self.settings.load().text_llm
        if not config.enabled:
            raise ValueError("请先启用纯文本字段整理")
        text = []
        inspect_source(data, src.original_name, src.sha256, self.store, self.ocr, src.format,
                       orientation=src, collect_ocr=text.append)
        if not text or not text[0].strip():
            raise ValueError("未读到可整理的本地文字")
        base = src.model_copy(update={"text_llm_notice": None, "text_llm_notice_code": None})
        try:
            result, notice = self._enhance_text(base, src, text[0], config)
        except Exception:
            result, notice = base, "纯文本字段整理暂不可用"
        # Text retry only fills missing fields. Keep the original evidence if
        # the returned classification or amounts contradict the stored result.
        if any(getattr(base, key) is not None and getattr(result, key) != getattr(base, key)
               for key in ("role", "paid_amount_cents", "list_amount_cents", "amount_cents")):
            result, notice = base, "字段整理与已有结果不一致，请核对"
        return result.model_copy(update={"text_llm_notice": notice}), notice

    @staticmethod
    def _repair_fields(previous, local):
        if (local.status != "parsed" or local.role_review_required
                or previous.role == "invoice" and previous.invoice and local.invoice != previous.invoice):
            return previous
        if local.role != previous.role:
            history = any(f.get("field") == "statement_row" for f in local.extracted_facts)
            if previous.manual_role or previous.manually_verified or (previous.valid_paid_amount is not None and not history):
                return previous
            return local.model_copy(update={"local_repair_version": _LOCAL_REPAIR_VERSION,
                                            "role_version": previous.role_version})
        updates = {name: getattr(local, name) for name in ("invoice", "event_date", "merchant", "item_title",
                   "amount_cents", "paid_amount_cents", "list_amount_cents", "discount_amount_cents")
                   if getattr(previous, name) is None and getattr(local, name) is not None}
        for name in ("item_title", "merchant", "paid_at", "paid_at_precision", "ordered_at", "ordered_at_precision"):
            if getattr(local, name):
                updates[name] = getattr(local, name)
        if local.paid_amount_cents is not None and local.role in ("detail", "payment") and not previous.manually_verified:
            if previous.valid_paid_amount not in (None, local.paid_amount_cents):
                return previous.model_copy(update={"ocr_error": "本地重读的实付金额与原支付证据不一致，请核对"})
            updates.update(amount_cents=local.amount_cents, paid_amount_cents=local.paid_amount_cents)
        if not previous.manually_verified and any(f.get("field") == "statement_row" for f in local.extracted_facts):
            updates.update(amount_cents=None, paid_amount_cents=None, event_date=None, order_no=None, payment_no=None)
        updates.update(status=previous.status if previous.manually_verified else local.status,
                       local_repair_version=_LOCAL_REPAIR_VERSION, ocr_error=None)
        if previous.vision_candidate:
            candidate = previous.vision_candidate
            if (candidate.role == local.role and candidate.amount_cents == local.amount_cents
                    and (not candidate.event_date or candidate.event_date == local.event_date)
                    and set(candidate.conflicts) <= {"role", "amount", "date"}):
                updates.update(vision_candidate=None, llm_error=None, llm_error_code=None)
        elif local.amount_cents is not None:
            updates.update(llm_error=None, llm_error_code=None)
        if previous.role_review_required and not previous.manual_role and not updates.get("vision_candidate", previous.vision_candidate):
            updates.update(role_review_required=False, role_source=local.role_source)
        # Rebuild invoice order evidence as a unit: stale remarks or facts may carry a second order.
        if local.role == "invoice":
            updates.update(order_no=local.order_no, remarks=local.remarks)
        elif not previous.order_no and local.order_no:
            updates["order_no"] = local.order_no
        if local.payment_no:
            updates["payment_no"] = local.payment_no
        replaced = (set(updates) | {"trip_row", "trip_rows_verified", "statement_row", "invoice_order_refs"}
                    | (set() if previous.manually_verified else {"role"}))
        if local.order_no or local.payment_no:
            replaced.add("legacy_identifier")
        if not previous.manually_verified and (local.amount_cents is not None or local.payment_exceptions):
            replaced.add("payment_exception")
        if local.role == "invoice":
            replaced.add("multiple_order_numbers")
        facts = [f for f in previous.extracted_facts if f.get("field") not in replaced]
        facts.extend(f for f in local.extracted_facts if f.get("field") in replaced)
        if previous.manually_verified:
            updates.update(invoice=previous.invoice, amount_cents=previous.amount_cents,
                           paid_amount_cents=previous.paid_amount_cents)
            if previous.role == "invoice":
                updates["event_date"] = previous.event_date
        for f in previous.extracted_facts:
            if f.get("field") == "payment_exception" and f.get("value") in PAYMENT_BLOCKERS and f not in facts:
                facts.append(f)
        return previous.model_copy(update={**updates, "extracted_facts": facts})

    def process_next_job(self) -> bool:
        with self.db.transaction() as db:
            has_candidate = db.execute(
                "SELECT 1 FROM recognition_jobs q WHERE status='queued' AND NOT EXISTS "
                "(SELECT 1 FROM recognition_jobs r WHERE r.sha256=q.sha256 AND r.status='running') LIMIT 1"
            ).fetchone()
        if has_candidate is None:
            return False
        now = _utc_now()
        with self.db.transaction(write=True) as db:
            job = db.execute(
                "SELECT * FROM recognition_jobs q WHERE status='queued' AND NOT EXISTS "
                "(SELECT 1 FROM recognition_jobs r WHERE r.sha256=q.sha256 AND r.status='running') ORDER BY id LIMIT 1"
            ).fetchone()
            if job is None:
                return False
            job_id = job["id"]
            digest = job["sha256"]
            ocr_copy_hash = job["ocr_copy_hash"]
            db.execute(
                "UPDATE recognition_jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id=?",
                (now, job_id),
            )
            src = source(db, digest)

            # Changing a parsed role can also reset status to unrecognized. Only the
            # receipt that created the source identifies its first capture read.
            first_capture = (job["local_repair"] and job["capture_id"] and src.status == "unrecognized"
                             and db.execute("""SELECT 1 FROM captures WHERE capture_id=?
                                            AND json_extract(receipt_json, '$.file_reused')=0""",
                                            (job["capture_id"],)).fetchone() is not None)

        # Run potentially slow PDF/OFD/OCR work strictly outside SQLite write transactions.
        notice = None
        before_text = None
        try:
            if job["title_only"] and src.format.lower() in HEIF_FORMATS and not ocr_copy_hash:
                raise ValueError(_MISSING_TITLE_PNG)
            data = self.store.verified_original(digest)
            if job["orientation_version"] is not None:
                parsed = (inspect_source(data, src.original_name, digest, self.store, self.ocr, src.format, orientation=src)
                          if job["orientation_version"] == src.rotation_version else None)
            elif job["local_repair"]:
                with self.store.pinned_ocr_staging(ocr_copy_hash if first_capture else None) as (ocr_path, companion_bytes):
                    local = inspect_source(
                        data, src.original_name, digest, self.store, self.ocr, src.format,
                        orientation=src, requested_role=src.role if src.manual_role else None,
                        ocr_image_path=ocr_path, ocr_image_bytes=companion_bytes,
                        _ocr_image_pinned=ocr_path is not None,
                    )
                repaired = merge_background_parse(src, local, first_capture=True) if first_capture else self._repair_fields(src, local)
                parsed = repaired if src.manually_verified else self._with_direction(repaired, local, src)
            elif job["text_only"]:
                parsed, notice = self._retry_text_fields(data, src)
            elif job["text_role_check"]:
                # An earlier OCR result may depend on a now-retired sidecar.
                # Update it only when the original text proves the role changed.
                result = parse_pdf(data)
                changed = result.status == "parsed" and {result.role, src.role} == {"invoice", "detail"}
                parsed = SourceFile.model_validate(src.model_dump() | result.model_dump()) if changed else None
            else:
                config = self.settings.load().text_llm
                ocr_text = []
                with self.store.pinned_ocr_staging(ocr_copy_hash) as (ocr_path, companion_bytes):
                    parsed = inspect_source(
                        data, src.original_name, digest, self.store, self.ocr, src.format,
                        orientation=src, ocr_image_path=ocr_path, ocr_image_bytes=companion_bytes,
                        _ocr_image_pinned=ocr_path is not None,
                        collect_ocr=ocr_text.append if config.enabled else None,
                    )
                    parsed = parsed.model_copy(update={"role_version": src.role_version})
                    if not job["title_only"] and src.format not in PARSERS:
                        parsed = self._enhance_image(parsed, data, companion_bytes)
                if not job["title_only"] and ocr_text and needs_assist(parsed) and not src.manually_verified:
                    before_text = parsed
                    try:
                        parsed, notice = self._enhance_text(parsed, src, ocr_text[0], config)
                    except Exception:
                        # Adapter, cache and provider diagnostics may contain private text.
                        notice = "纯文本字段整理暂不可用"
            latest = local if job["local_repair"] else parsed or src
            error = notice if job["text_only"] else latest.llm_error or latest.ocr_error
        except Exception as exc:
            parsed = None
            error = str(exc) or type(exc).__name__

        attempt = job["attempts"] + 1
        try:
            with self.db.transaction(write=True) as db:
                claimed = db.execute(
                    "UPDATE recognition_jobs SET status=?, error=?, updated_at=? "
                    "WHERE id=? AND status='running' AND attempts=?",
                    ("failed" if error else "done", error or notice, _utc_now(), job_id, attempt),
                ).rowcount
                # Complete the job and retire its staging image even when progress changed during OCR.
                current = source(db, digest) if claimed else None
                unsealed = current is not None and not self._material_sealed(db, digest)
                editable = bool(
                    unsealed
                    and current.rotation_version == src.rotation_version
                    and current.role_version == src.role_version
                )
                finish_capture = claimed and job["orientation_version"] is None and not job["title_only"] and not job["local_repair"] and not job["text_only"]
                initial_capture_open = bool(
                    unsealed
                    and finish_capture
                    and job["capture_id"] is not None
                    and src.status == "unrecognized"
                    and current.rotation_version == src.rotation_version
                    and not current.manually_verified
                )
                if job["orientation_version"] is not None:
                    # Jobs queued by older releases also use the non-destructive writeback.
                    if editable and current == src and not current.manually_verified and parsed is not None:
                        message = self._apply_orientation_read(db, current, parsed)
                        if message == _ORIENTATION_RETAINED:
                            db.execute("UPDATE recognition_jobs SET error=? WHERE id=?", (message, job_id))
                elif editable and job["local_repair"]:
                    if parsed is not None and parsed != src and current == src:
                        self._save_source(db, parsed, reconcile=False)
                    finish_capture = db.execute("""SELECT 1 FROM captures WHERE sha256=? AND group_mode='auto'
                                                AND auto_handled=0 LIMIT 1""", (digest,)).fetchone() is not None
                elif job["text_only"]:
                    if editable and current == src and not current.manually_verified and parsed is not None:
                        self._save_source(db, parsed, reconcile=False)
                elif editable and parsed is not None and job["title_only"]:
                    self._save_product_name(db, src, parsed)
                elif (editable or initial_capture_open) and parsed is not None and not current.manually_verified:
                    if before_text is not None and not self._text_review_open(db, src):
                        parsed = before_text
                    if notice:
                        if not ocr_copy_hash:
                            parsed = retain_on_fallback(src, parsed)
                        parsed = parsed.model_copy(update={"text_llm_notice": notice})
                    # An ordinary job can still be queued when the user saves a direction.
                    if src.rotation_version and not job["text_role_check"] and self._loses_direction_evidence(current, parsed):
                        db.execute("UPDATE recognition_jobs SET error=? WHERE id=?", (_ORIENTATION_RETAINED, job_id))
                        # New captures still need their receipt linked to the retained material.
                        finish_capture = db.execute("""SELECT 1 FROM captures WHERE sha256=? AND group_mode='auto'
                                                       AND auto_handled=0 LIMIT 1""", (digest,)).fetchone() is not None
                    else:
                        merged = merge_background_parse(current, parsed, first_capture=initial_capture_open)
                        self._save_source(db, self._with_direction(merged, latest, current), reconcile=False)
                reconciled = False
                if finish_capture and not db.execute("""SELECT 1 FROM recognition_jobs WHERE sha256=? AND status='queued'
                                                     AND NOT title_only AND orientation_version IS NULL""",
                                                     (digest,)).fetchone():
                    reconciled = self._finish_auto(db, digest)
                if not reconciled:
                    self._reconcile(db)
        except Exception as exc:
            raise WritebackError(job_id, attempt, ocr_copy_hash, exc) from exc
        self._cleanup_ocr_staging(ocr_copy_hash)
        return True

    def fail_writeback(self, failure: WritebackError):
        with self.db.transaction(write=True) as db:
            db.execute("""UPDATE recognition_jobs SET status='failed', error=?, updated_at=?
                       WHERE id=? AND attempts=? AND status='running'""",
                       (str(failure), _utc_now(), failure.job_id, failure.attempt))
        self._cleanup_ocr_staging(failure.companion)

    def reprocess(self, digest: str, companion: bytes | None, device_id: str | None, *, title_only=False, local_repair=False, text_only=False):
        if local_repair and (companion is not None or title_only or device_id is not None):
            raise ValueError("本地重解析仅使用工作区原件")
        if companion is not None and preview_type(companion) != "image/png":
            raise ValueError("识别副本必须是 PNG 图片")
        copy_hash = None
        try:
            with self.db.transaction(write=True) as db:
                if device_id:
                    self._active_device(db, device_id)
                record = source(db, digest)
                last = db.execute("SELECT * FROM recognition_jobs WHERE sha256=? ORDER BY id DESC LIMIT 1",
                                  (digest,)).fetchone()
                if (record.manually_verified and not local_repair) or self._material_sealed(db, digest):
                    raise StateConflict("材料已核定或所属事项已封板")
                if local_repair:
                    if last and last["local_repair"] and (last["status"] in ("queued","running")
                            or (last["status"] == "done" and record.local_repair_version == _LOCAL_REPAIR_VERSION)):
                        return {"sha256": digest, "job_id": last["id"], "job_status": last["status"]}
                    if last and last["status"] in ("queued", "running"):
                        raise StateConflict("材料正在识别中")
                if not (title_only or local_repair or companion) and record.status == "parsed" and record.text_llm_notice and not (record.llm_error or record.ocr_error):
                    text_only = True
                if text_only:
                    if title_only or local_repair or companion is not None or record.status != "parsed" or not record.text_llm_notice:
                        raise StateConflict("当前材料没有可重试的字段整理")
                    if last and last["status"] in ("queued", "running") and not last["text_only"]:
                        raise StateConflict("材料正在识别中")
                if title_only and (record.status != "parsed" or not needs_product_name(record.item_title)):
                    raise StateConflict("仅可对缺少品名或品名疑似截断的已解析材料补识别")
                needs_png = title_only and record.format.lower() in HEIF_FORMATS
                if needs_png and companion is None:
                    raise ValueError(_MISSING_TITLE_PNG)
                if not local_repair and not title_only and not text_only and (record.status == "parsed" and record.role != "payment"
                                       and not (last and not last["title_only"] and last["status"] == "failed")):
                    raise StateConflict("材料已有识别或核定结果")
                if title_only and last and last["status"] in ("queued", "running"):
                    if not last["title_only"]:
                        raise StateConflict("材料正在识别中")
                    if not needs_png or last["ocr_copy_hash"]:
                        return {"sha256": digest, "job_id": last["id"], "job_status": last["status"]}
                if companion is not None:
                    copy_hash = self.store.put(self.store.ocr_staging, companion)
                if last and not last["title_only"] and last["status"] in ("queued", "running") and (not copy_hash or copy_hash == last["ocr_copy_hash"]):
                    return {"sha256": digest, "job_id": last["id"], "job_status": last["status"]}
                now = _utc_now()
                job_id = db.execute("""INSERT INTO recognition_jobs(sha256, ocr_copy_hash, title_only, local_repair, text_only,
                                     status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)""",
                                    (digest, copy_hash, title_only, local_repair, text_only, now, now)).lastrowid
        except Exception:
            self._cleanup_ocr_staging(copy_hash)
            raise
        if self._wake:
            self._wake()
        return {"sha256": digest, "job_id": job_id, "job_status": "queued"}

    def recognize_material(self, digest: str, channel: str) -> SourceFile:
        if channel not in ("local", "vision", "text"):
            raise ValueError("不支持的识别通道")
        with self._review_lock(digest), self.db.transaction() as db:
            src = source(db, digest)
            if self._material_sealed(db, digest):
                raise StateConflict("已封板事项包含此材料，请先解封后再识别")
            if src.manually_verified:
                raise StateConflict("此材料已人工核定，如需重新识别请先修改核定内容")
            if db.execute(
                "SELECT 1 FROM recognition_jobs WHERE sha256=? AND status IN ('queued','running') LIMIT 1",
                (digest,),
            ).fetchone():
                raise StateConflict("材料正在识别中，请稍候重试")
            if src.format.lower() in HEIF_FORMATS:
                raise StateConflict("HEIC/HEIF 原件需在手机快传页补传识别 PNG 后再识别")
            src_fp = src.source_json(diagnostics=False)
            sequence = self._recognition_sequences.get(digest, 0) + 1
            self._recognition_sequences[digest] = sequence

        def is_current(record):
            return (self._recognition_sequences[digest] == sequence and record.import_epoch == src.import_epoch
                    and record.last_recognition == src.last_recognition and record.source_json(diagnostics=False) == src_fp)

        if channel == "vision":
            vcfg = self.settings.load().llm
            denial = manual_vision_denial(src, vcfg)
            if denial:
                raise StateConflict(denial)
        elif channel == "text":
            tcfg = self.settings.load().text_llm
            if not tcfg.enabled:
                raise StateConflict("尚未开启「纯文本字段整理」，请先在设置与关于中打开")
            if not tcfg.base_url.strip() or not tcfg.model.strip():
                raise StateConflict("纯文本字段整理尚未填写服务地址或模型名称，请先在设置与关于中完善")

        data = self.store.verified_original(digest)

        if channel == "local":
            observed = inspect_source(
                data,
                src.original_name,
                digest,
                self.store,
                self.ocr,
                src.format,
                orientation=src,
                requested_role="detail" if src.manual_role and src.role == "detail" else None,
            )
            if observed.status == "encrypted":
                raise StateConflict("PDF 文件已加密，无法本地识别")
            if observed.status == "invalid":
                raise StateConflict("文件格式损坏，无法本地识别")
            if observed.ocr_error:
                raise StateConflict(f"本地识别失败：{observed.ocr_error}")
        elif channel == "vision":
            @contextmanager
            def authorize():
                with self._review_lock(digest), self.settings.lock:
                    with self.db.transaction() as db:
                        current = source(db, digest)
                        if self._material_sealed(db, digest) or current.manually_verified:
                            raise llm_vision.VisionCancelled()
                    latest_cfg = self.settings.load().llm
                    if (
                        latest_cfg != vcfg
                        or not is_current(current)
                        or manual_vision_denial(current, latest_cfg) is not None
                    ):
                        raise llm_vision.VisionCancelled()
                    yield

            send = llm_vision.guarded_transport(self.llm_transport, authorize, vcfg)
            try:
                observed = recognize_vision_observation(src, data, None, vcfg, send, self.upright_png)
            except llm_vision.VisionCancelled:
                raise StateConflict("材料状态或模型设置已变更，请重试") from None
            except llm_vision.VisionError as exc:
                if exc.code == "model_endpoint_virtual_ip":
                    raise VirtualEndpointError() from None
                raise StateConflict(str(exc)) from None
            except ValueError as exc:
                raise StateConflict(str(exc)) from None

        else:
            try:
                text = extract_source_text(data, src, self.store, self.ocr)
            except ValueError as exc:
                raise StateConflict(str(exc)) from None
            if not text:
                raise StateConflict("当前材料无可整理的本地文本，请先点本地识别或使用大模型识图")
            # The selected display role guides field selection. Only the original text can prove a payment.
            local_read = parse_screenshot(text)
            facts = [f for f in src.extracted_facts if f.get("field") == "payment_exception"]
            facts.extend(f for f in local_read.extracted_facts if f.get("field") == "payment_exception" and f not in facts)
            if not local_read.payment_exceptions:
                facts.extend(f for f in local_read.extracted_facts if f.get("field") == "role")
            probe = SourceFile(
                sha256=digest, original_name=src.original_name, format=src.format, role=src.role,
                role_source=src.role_source, manual_role=src.manual_role, extracted_facts=facts,
            )
            observed, notice = self._enhance_text(probe, src, text, tcfg, is_current=is_current)
            if notice:
                if observed.text_llm_notice_code == "model_endpoint_virtual_ip":
                    raise VirtualEndpointError()
                raise StateConflict(notice)

        with self._review_lock(digest), self._copy_change() as db:
            current = self._editable_material(db, digest)
            if current.manually_verified:
                raise StateConflict("此材料已人工核定")
            if not is_current(current):
                raise StateConflict("材料内容或识别结果已更新，请重试")
            fb = build_manual_feedback(channel, current, src_fp, observed, _utc_now(timespec="microseconds"))
            self._save_source(db, current.model_copy(update={"last_recognition": fb}), reconcile=False)
            return source(db, digest)

    def resolve_recognition_proposal(
        self,
        digest: str,
        decision: str,
        *,
        proposal_id: str,
        expected_updated_at: str | None = None,
    ) -> SourceFile:
        if decision not in ("adopt", "dismiss"):
            raise ValueError("不支持的识别确认操作")
        with self._review_lock(digest), self._copy_change() as db:
            current = self._editable_material(db, digest)
            if current.manually_verified:
                raise StateConflict("此材料已人工核定")
            rec = current.last_recognition
            if rec is not None and expected_updated_at is not None and rec.updated_at != expected_updated_at:
                raise StateConflict("识别结果已更新，请刷新后重新确认")
            if rec is None:
                if decision == "dismiss" and not proposal_id:
                    return current
                raise StateConflict("当前没有待确认的识别结果")
            if rec.proposal is None:
                if decision == "dismiss" and not proposal_id:
                    if not expected_updated_at:
                        raise StateConflict("识别结果已更新，请刷新后重新确认")
                    self._save_source(db, current.model_copy(update={"last_recognition": None}), reconcile=False)
                    return source(db, digest)
                raise StateConflict("当前没有待确认的识别结果")
            prop = rec.proposal
            if prop.id != proposal_id:
                raise StateConflict("识别结果已更新，请刷新后重新确认")
            if decision == "dismiss":
                self._save_source(db, current.model_copy(update={"last_recognition": None}), reconcile=False)
                return source(db, digest)

            cur_sha = content_hash(current.source_json(diagnostics=False).encode())
            if cur_sha != prop.source_sha:
                raise StateConflict("材料内容已更新，请重新运行识别后再采用")

            confirm_role = any(d.field == "role" for d in prop.diffs)
            role_changed = prop.role != current.role
            exceptions = [f for f in prop.extracted_facts if f.get("field") == "payment_exception"]
            has_blockers = bool(PAYMENT_BLOCKERS.intersection(current.payment_exceptions)) or any(
                f.get("value") in PAYMENT_BLOCKERS for f in exceptions)
            verified_paid = verified_recognition_paid(prop.channel, current, prop.role, confirm_role, prop)
            updates: dict[str, Any] = {
                "role": prop.role,
                "local_repair_version": 0 if role_changed else current.local_repair_version,
                "amount_cents": prop.amount_cents,
                "paid_amount_cents": None if has_blockers else prop.paid_amount_cents,
                "event_date": prop.event_date,
                "invoice": prop.invoice if prop.role == "invoice" else None,
                "item_title": prop.item_title,
                "merchant": prop.merchant,
                "order_no": prop.order_no,
                "payment_no": prop.payment_no,
                "vision_candidate": None,
                "ocr_error": None,
                "llm_error": None,
                "llm_error_code": None,
                "text_llm_notice": None,
                "text_llm_notice_code": None,
                "last_recognition": None,
            }
            if confirm_role:
                updates.update(manual_role=True, role_review_required=current.role_review_required and prop.role == "other",
                               role_source=None)
            if any(d.field == "remarks" for d in prop.diffs):
                updates["remarks"] = prop.remarks
            if prop.role == "payment" and verified_paid is None and prop.paid_amount_cents != current.valid_paid_amount:
                updates["paid_amount_cents"] = None

            replaced = {name for name in ("order_no", "payment_no", "invoice", "item_title", "merchant",
                                          "remarks", "amount_cents", "paid_amount_cents", "event_date")
                        if name in updates and updates[name] != getattr(current, name)}
            if replaced & {"order_no", "payment_no", "remarks"}:
                replaced.add("legacy_identifier")
            if replaced & {"order_no", "remarks"}:
                replaced.update(("order_no", "invoice_order_refs", "multiple_order_numbers"))
            if "invoice" in replaced:
                replaced.update(("invoice_no", "invoice_amount_cents", "invoice_issue_date"))
            if verified_paid is not None:
                replaced.update(("role", "paid_amount_cents"))
                if prop.channel == "local":
                    replaced.add("payment_exception")
            details = recognition_details(prop.extracted_facts)
            replaced.update(details)
            facts = [f for f in current.extracted_facts if f.get("field") not in replaced]
            facts.extend(f for f in prop.extracted_facts if f.get("field") in replaced
                         and not (f.get("field") == "paid_amount_cents" and updates["paid_amount_cents"] is None))
            facts.extend(f for f in exceptions if f not in facts)
            if role_changed and not any(f.get("field") == "role" for f in facts):
                facts.append(dict(field="role", value=current.role, source="initial"))
            for name in ("amount_cents", "event_date"):
                value = updates[name]
                if name in replaced and value is not None and not any(f.get("field") == name for f in facts):
                    facts.append(dict(field=name, value=value.isoformat() if name == "event_date" else value, source=prop.channel))
            updates["extracted_facts"] = facts
            if (
                prop.amount_cents is not None
                or prop.event_date is not None
                or details.get("statement_row")
                or details.get("trip_row")
                or prop.invoice is not None
                or prop.item_title
                or prop.merchant
                or prop.order_no
                or prop.payment_no
                or current.status == "parsed"
            ):
                updates["status"] = "parsed"
            adopted = current.model_copy(update=updates)
            self._save_source(db, adopted)
            if prop.role != "itinerary":
                db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE sha256=?", (digest,))
            return source(db, digest)

    def resolve_vision_candidate(
        self,
        digest: str,
        decision: str,
        *,
        expected_role: Role,
        expected_amount_cents: int | None = None,
        expected_event_date: date | None = None,
        expected_invoice: InvoiceRecord | None = None,
    ) -> SourceFile:
        if decision not in ("adopt", "dismiss"):
            raise ValueError("不支持的模型建议操作")
        with self._review_lock(digest), self._copy_change() as db:
            current = self._editable_material(db, digest)
            if current.manually_verified:
                raise StateConflict("此材料已人工核定")
            cand: VisionCandidate | None = current.vision_candidate
            if cand is None:
                raise StateConflict("当前没有待确认的大模型识图建议")
            if (
                cand.role != expected_role
                or cand.amount_cents != expected_amount_cents
                or cand.event_date != expected_event_date
                or cand.invoice != expected_invoice
            ):
                raise StateConflict("模型建议已更新，请刷新后重新确认")
            if decision == "dismiss":
                updated = current.model_copy(
                    update={"vision_candidate": None, "llm_error": None, "llm_error_code": None}
                )
                # Dismissing a candidate changes the fingerprint of an otherwise still applicable proposal.
                rec = current.last_recognition
                if rec and rec.proposal and rec.proposal.source_sha == content_hash(current.source_json(diagnostics=False).encode()):
                    prop = rec.proposal.model_copy(update={"source_sha": content_hash(updated.source_json(diagnostics=False).encode())})
                    updated = updated.model_copy(update={"last_recognition": rec.model_copy(update={"proposal": prop})})
                self._save_source(db, updated)
                return source(db, digest)

            facts = list(current.extracted_facts)
            if not any(f.get("field") == "role" for f in facts):
                facts.append(dict(field="role", value=current.role, source="initial"))
            if cand.amount_cents is not None and cand.amount_cents != current.amount_cents:
                facts.append(dict(field="amount_cents", value=cand.amount_cents, source="vision"))
            if cand.event_date is not None and cand.event_date != current.event_date:
                facts.append(dict(field="event_date", value=cand.event_date.isoformat(), source="vision"))
            updates: dict[str, Any] = {
                "role": cand.role,
                "manual_role": True,
                "role_review_required": False,
                "role_source": "llm",
                "vision_candidate": None,
                "llm_error": None,
                "llm_error_code": None,
                "extracted_facts": facts,
                "amount_cents": cand.amount_cents if cand.amount_cents is not None else current.amount_cents,
                "event_date": cand.event_date or current.event_date,
                "invoice": cand.invoice if cand.role == "invoice" else None,
            }
            if cand.role != current.role:
                updates["local_repair_version"] = 0
                updates["role_version"] = current.role_version + 1
            if current.paid_amount_cents is not None and (
                cand.role != "payment"
                or (cand.amount_cents is not None and cand.amount_cents != current.paid_amount_cents)
            ):
                updates["paid_amount_cents"] = None
            if cand.amount_cents is not None or cand.invoice is not None or current.status == "parsed":
                updates["status"] = "parsed"
            adopted = current.model_copy(update={**updates, "last_recognition": None})
            self._save_source(db, adopted)
            if cand.role != "itinerary":
                db.execute("UPDATE attachments SET copy_hash=NULL, copy_mode=NULL WHERE sha256=?", (digest,))
            return source(db, digest)

