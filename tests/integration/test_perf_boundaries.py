"""Boundary tests for lock-free preview vs delete, domain revision cache, WinRT pool recovery, and junction guards."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import threading
import time
import zlib

import pytest

from backend.api.routes import _etag_matches, _workspace_bytes
from backend.core.models import ExpenseFields
from backend.infra.backup import create_backup, restore_backup
from backend.infra.db import _EXPECTED_TRIGGER_SQL, _normalize_sql
from backend.infra.filestore import FileStore
from backend.infra.ocr import LocalOCR, _ALL_WORKERS, _IDLE_WORKERS, _POOL_LOCK, _WinRTWorker, _shutdown_workers
from backend.infra.service import Service, _ORIG_LOCAL_PDF_PAGE, _fast_pdf_pages_info, _scan_two_level_files


def _tiny_png(seed: int = 1) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + bytes([(seed + x + y) & 0xFF, 120, 200]) * 4 for y in range(4) for x in (1,))
    compressed = zlib.compress(raw_rows)

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


def test_etag_conditional_revalidation_and_tamper_rejection(api, tmp_path):
    png = _tiny_png(7)
    digest = api.add("receipt.png", png)

    # Register & authenticate a paired device, then verify 304 and revocation -> 401.
    reg = api.request("POST", "/api/devices", body={"name": "测试手机"}).json()
    dev_id = reg["device"]["device_id"]
    token = reg["token"]

    r1 = api.request("GET", f"/api/files/{digest}/preview?rotation_version=0", headers={"X-Device-Token": token})
    assert r1.status == 200
    etag = r1.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')

    # Strong, weak, and wildcard If-None-Match all hit 304 with 0-byte body while valid.
    for inm in (etag, f"W/{etag}", "*"):
        r304 = api.request(
            "GET",
            f"/api/files/{digest}/preview?rotation_version=0",
            headers={"X-Device-Token": token, "If-None-Match": inm},
        )
        assert r304.status == 304
        assert r304.data == b""

    # Same-length on-disk tamper must be caught BEFORE returning 304!
    orig_path = tmp_path / "data/originals" / digest[:2] / digest
    orig_bytes = orig_path.read_bytes()
    tampered = bytearray(orig_bytes)
    tampered[-5] ^= 0xFF
    orig_path.write_bytes(bytes(tampered))
    try:
        rtamper = api.request(
            "GET",
            f"/api/files/{digest}/preview?rotation_version=0",
            headers={"X-Device-Token": token, "If-None-Match": etag},
        )
        assert rtamper.status == 422
    finally:
        orig_path.write_bytes(orig_bytes)

    # Revoking the device immediately turns conditional 304 into 401!
    assert api.request("DELETE", f"/api/devices/{dev_id}").status == 200
    r401 = api.request(
        "GET",
        f"/api/files/{digest}/preview?rotation_version=0",
        headers={"X-Device-Token": token, "If-None-Match": etag},
    )
    assert r401.status == 401
    assert _etag_matches('W/"abc", "def"', '"abc"')


def test_concurrent_lockfree_preview_and_delete_share_retry(api, tmp_path, monkeypatch):
    png = _tiny_png(19)
    digest = api.add("busy.png", png)

    # Simulate transient Windows sharing violation (WinError 32) on the first 2 unlink attempts
    # while 4 concurrent HTTP clients stream the same original without holding DB write lock.
    real_unlink = FileStore.unlink
    calls = {"n": 0}

    def flaky_unlink(self, path: Path):
        if path.name == digest:
            calls["n"] += 1
            if calls["n"] <= 2:
                err = PermissionError("sharing violation")
                err.winerror = 32
                raise err
        return real_unlink(self, path)

    monkeypatch.setattr(FileStore, "unlink", flaky_unlink)
    stop = threading.Event()

    def reader_loop():
        while not stop.is_set():
            res = api.request("GET", f"/api/files/{digest}/preview?rotation_version=0")
            assert res.status in (200, 404)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(reader_loop) for _ in range(4)]
        time.sleep(0.02)
        del_res = api.request("DELETE", f"/api/files/{digest}")
        stop.set()
        for f in futs:
            f.result(timeout=5)

    assert del_res.status == 204
    assert calls["n"] == 3
    assert not (tmp_path / "data/originals" / digest[:2] / digest).exists()
    assert api.request("GET", f"/api/files/{digest}/preview?rotation_version=0").status == 404

    # Persistent lock exhausting all 8 retries leaves retired_originals pending (500),
    # and a subsequent retry once unlocked completes physical + upright cleanup and returns 204!
    digest2 = api.add("locked_longer.png", _tiny_png(23))
    digest_decoy = api.add("decoy.png", _tiny_png(29))
    assert api.request("PUT", f"/api/files/{digest2}/orientation", body={"mode": "manual", "rotation": 90, "expected_rotation_version": 0}).status == 200
    assert api.request("PUT", f"/api/files/{digest_decoy}/orientation", body={"mode": "manual", "rotation": 90, "expected_rotation_version": 0}).status == 200
    true_preview = api.request("GET", f"/api/files/{digest2}/preview?rotation_version=1").data
    decoy_preview = api.request("GET", f"/api/files/{digest_decoy}/preview?rotation_version=1").data
    assert true_preview != decoy_preview
    # Tamper the on-disk .sha256 index of digest2 to point to decoy's valid PNG blob:
    # Service must serve the SQLite-bound preview_bindings blob, NOT the tampered .sha256 index!
    decoy_idx = next((tmp_path / "data/upright-cache" / digest_decoy[:2] / digest_decoy).glob("png-v1-*.sha256"))
    decoy_sha = decoy_idx.read_text("ascii").strip()
    decoy_blob = (tmp_path / "data/upright-cache" / digest_decoy[:2] / digest_decoy / "blobs" / decoy_sha[:2] / decoy_sha).read_bytes()
    target_idx = next((tmp_path / "data/upright-cache" / digest2[:2] / digest2).glob("png-v1-*.sha256"))
    planted = tmp_path / "data/upright-cache" / digest2[:2] / digest2 / "blobs" / decoy_sha[:2] / decoy_sha
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_bytes(decoy_blob)
    target_idx.write_text(decoy_sha, encoding="ascii")
    assert api.request("GET", f"/api/files/{digest2}/preview?rotation_version=1").data == true_preview
    hold = {"locked": True}

    def stubborn_unlink(self, path: Path):
        if path.name == digest2 and hold["locked"]:
            err = PermissionError("still locked")
            err.winerror = 32
            raise err
        return real_unlink(self, path)

    monkeypatch.setattr(FileStore, "unlink", stubborn_unlink)
    r500 = api.request("DELETE", f"/api/files/{digest2}")
    assert r500.status == 500
    # Restarting Service while the unindexed file & upright-cache are STILL locked must NOT crash initialize()!
    Service(tmp_path / "data", LocalOCR(), None).initialize()
    hold["locked"] = False
    r204 = api.request("DELETE", f"/api/files/{digest2}")
    assert r204.status == 204
    assert not (tmp_path / "data/originals" / digest2[:2] / digest2).exists()
    assert not any((tmp_path / "data/upright-cache").rglob(f"*{digest2}*"))
    assert api.request("DELETE", f"/api/files/{digest2}").status == 404


def test_domain_snapshot_isolation_schema_self_heal_and_restore_epoch(tmp_path):
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    svc = Service(ws, LocalOCR(), None)
    svc.initialize()
    svc.create(ExpenseFields(title="差旅住宿", claim_amount_cents=35000))
    svc.import_file(_tiny_png(3), "hotel.png")

    b_files_1, rev1 = svc.files_json_with_revision()
    b_items_1, rev1b = svc.items_json_with_revision()
    assert rev1 == rev1b and rev1 is not None

    # Insert into payout_reconciliations: workspace_revision advances, but sources_rev & expenses_rev stay unchanged!
    with svc.db.transaction(write=True) as db:
        db.execute(
            "INSERT INTO payout_reconciliations VALUES ('idem_key_1234', 35000, '{}', 0, '2026-12-05T00:00:00Z')"
        )
    b_files_2, rev2 = svc.files_json_with_revision()
    b_items_2, rev2b = svc.items_json_with_revision()
    assert rev2 == rev2b == rev1 + 1
    assert b_files_2 is b_files_1  # Exact cached bytes object reused without recomputation!
    assert b_items_2 is b_items_1  # Exact cached bytes object reused without recomputation!

    # Drifting SQL definitions (keeping trigger names!) on BOTH core & dynamic triggers must be replaced & verified!
    with closing(sqlite3.connect(svc.db.location)) as raw_db:
        with raw_db:
            raw_db.execute("DROP TRIGGER expense_amount_version")
            raw_db.execute(
                "CREATE TRIGGER expense_amount_version AFTER UPDATE OF claim_amount_cents ON expenses "
                "BEGIN SELECT 1; END"
            )
            raw_db.execute("DROP TRIGGER domain_sources_UPDATE")
            raw_db.execute(
                "CREATE TRIGGER domain_sources_UPDATE AFTER UPDATE ON sources "
                "BEGIN SELECT 1; END"
            )
    svc.initialize()
    assert svc.db.has_revision_triggers is True
    with closing(sqlite3.connect(svc.db.location)) as raw_db:
        actual_trigs = {
            name: _normalize_sql(sql)
            for name, sql in raw_db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
        }
    assert actual_trigs["expense_amount_version"] == _EXPECTED_TRIGGER_SQL["expense_amount_version"]
    assert actual_trigs["domain_sources_UPDATE"] == _EXPECTED_TRIGGER_SQL["domain_sources_UPDATE"]

    # Restoring another backup with identical revision number (even with active DB pool) must close
    # pooled handles via close_databases_under(), advance init_epoch, and never return stale cache!
    svc.db.set_pool_size(4)
    _ = svc.items_json()
    svc2 = Service(other, LocalOCR(), None)
    svc2.initialize()
    svc2.create(ExpenseFields(title="完全不同的报销事项", claim_amount_cents=8800))
    archive = create_backup(other)
    restore_backup(archive, ws)
    svc.initialize()
    refreshed = json.loads(svc.items_json())
    assert len(refreshed) == 1 and refreshed[0]["title"] == "完全不同的报销事项"
    svc.db.set_pool_size(0)


def test_pdf_fast_path_bounds_and_plain_function_monkeypatch(tmp_path, pdf, monkeypatch):
    sample = pdf(["测试电子发票", "金额 128.00"])
    fast = _fast_pdf_pages_info(sample)
    assert fast is not None and fast["page_count"] == 1 and len(fast["pages"]) == 1

    ws = tmp_path / "ws"
    svc = Service(ws, LocalOCR(), None)
    svc.initialize()
    rec, _ = svc.import_file(sample, "bill.pdf")

    # Monkeypatching LocalOCR.pdf_page with a plain Python lambda (no __func__) must not raise AttributeError!
    monkeypatch.setattr(
        LocalOCR,
        "pdf_page",
        lambda data, page: json.dumps({"page_count": 7, "pages": [{"width": 1200, "height": 2400}]}).encode("utf-8"),
    )
    info = svc.pdf_pages_info(rec.sha256, sample)
    assert info["available"] is True and info["page_count"] == 7
    monkeypatch.undo()

    # Half-pixel rounding boundary PDFs (600 x 400.12501 and 600 x 400.37499) must match WinRT to 0 px!
    if os.name == "nt":
        from io import BytesIO
        from pypdf import PdfWriter

        LocalOCR.retain_pool()
        try:
            for pt_h in (400.12501, 400.37499):
                w = PdfWriter()
                w.add_blank_page(600, pt_h)
                buf = BytesIO()
                w.write(buf)
                raw_pdf = buf.getvalue()
                r_pdf, _ = svc.import_file(raw_pdf, f"tie_{pt_h}.pdf")
                svc_pages = svc.pdf_pages_info(r_pdf.sha256, raw_pdf)["pages"]
                winrt_pages = json.loads(LocalOCR.pdf_page(raw_pdf, 0))["pages"]
                assert svc_pages == winrt_pages
        finally:
            LocalOCR.release_pool()


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions and WinRT daemon pool")
def test_junction_ignored_and_winrt_pool_fault_and_recycle(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ("a" * 64)).write_bytes(b"x" * 4096)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "real.bin").write_bytes(b"12345")
    junction = ws / "aa"
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True)
    try:
        # Both _workspace_bytes, _scan_two_level_files, AND FileStore.put/original must reject NTFS junctions!
        assert _workspace_bytes(ws) == 5
        assert list(_scan_two_level_files(ws)) == []
        fs_j = FileStore(tmp_path / "fs_root")
        (fs_j.originals).mkdir(parents=True, exist_ok=True)
        j_shard = fs_j.originals / ("a" * 2)
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(j_shard), str(outside)], check=True, capture_output=True)
        try:
            with pytest.raises(ValueError, match="重定向"):
                fs_j.original("a" * 64)
        finally:
            os.rmdir(j_shard)
    finally:
        os.rmdir(junction)

    # Verify BOTH in-flight workers AND a 3rd queued caller blocked on _POOL_SLOTS close after release_pool()!
    _shutdown_workers(polite=False)
    LocalOCR.retain_pool()
    png = _tiny_png(11)
    with ThreadPoolExecutor(max_workers=2) as warm_pool:
        list(warm_pool.map(lambda _: LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], png), range(2)))
    with _POOL_LOCK:
        assert len(_IDLE_WORKERS) == 2
        w1, w2 = _IDLE_WORKERS[0], _IDLE_WORKERS[1]
    both_entered = threading.Barrier(3)
    allow_finish = threading.Event()
    r1_call, r2_call = w1.call, w2.call

    def make_gated(orig):
        def _gated(req, data, *, deadline):
            both_entered.wait(timeout=5.0)
            allow_finish.wait(timeout=5.0)
            return orig(req, data, deadline=deadline)
        return _gated

    w1.call = make_gated(r1_call)  # type: ignore[method-assign]
    w2.call = make_gated(r2_call)  # type: ignore[method-assign]
    bg_err: list[Exception] = []

    def bg_runner():
        try:
            LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], png)
        except Exception as exc:
            bg_err.append(exc)

    t1 = threading.Thread(target=bg_runner)
    t2 = threading.Thread(target=bg_runner)
    t1.start()
    t2.start()
    both_entered.wait(timeout=5.0)
    # Start a 3rd caller while both slots are occupied so t3 queues inside _POOL_SLOTS.acquire()!
    t3 = threading.Thread(target=bg_runner)
    t3.start()
    time.sleep(0.05)
    LocalOCR.release_pool()  # Pool released while t1 & t2 are in-flight AND t3 is queued!
    allow_finish.set()
    for t in (t1, t2, t3):
        t.join(timeout=10.0)
    assert not bg_err
    with _POOL_LOCK:
        assert len(_IDLE_WORKERS) == 0 and len(_ALL_WORKERS) == 0
    assert w1._proc.poll() is not None and w2._proc.poll() is not None

    # Verify WinRT daemon worker recycle at 256 uses and pool release leaving 0 idle workers.
    _shutdown_workers(polite=False)
    LocalOCR.retain_pool()
    try:
        png = _tiny_png(11)
        assert LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], png) == b""
        with _POOL_LOCK:
            assert len(_IDLE_WORKERS) == 1
            worker: _WinRTWorker = _IDLE_WORKERS[0]
            worker.uses = 255
            old_pid = worker._proc.pid
        assert LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], png) == b""
        with _POOL_LOCK:
            assert len(_IDLE_WORKERS) == 0
        assert LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], png) == b""
        with _POOL_LOCK:
            assert len(_IDLE_WORKERS) == 1 and _IDLE_WORKERS[0]._proc.pid != old_pid
    finally:
        LocalOCR.release_pool()
    with _POOL_LOCK:
        assert len(_IDLE_WORKERS) == 0 and len(_ALL_WORKERS) == 0

    # Hung daemon never reading stdin while caller writes 2MB (> Windows pipe buffer) must time out cleanly via kill-first!
    hung_ps1 = tmp_path / "hung_daemon.ps1"
    hung_ps1.write_text(
        "$out = [Console]::OpenStandardOutput(); "
        "$out.Write([Text.Encoding]::ASCII.GetBytes('RDY1'), 0, 4); "
        "$out.Flush(); "
        "Start-Sleep -Seconds 30\n",
        encoding="utf-8",
    )
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    hung_worker = _WinRTWorker(powershell, hung_ps1, startup_timeout=10.0)
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        hung_worker.call(
            {
                "ImagePath": "", "FromStdin": True, "Layout": False, "ScalePercent": 100,
                "Rotation": 0, "Exif": 0, "Probe": False, "Thumbnail": False,
                "EncodePng": False, "CheckImage": True, "PdfPage": -1,
            },
            b"Z" * (2 * 1024 * 1024),
            deadline=t0 + 0.35,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.5
    assert hung_worker._proc.poll() is not None


def test_r4_delete_epoch_derived_startup_pdf_ordering_and_winrt_epoch(tmp_path, pdf, monkeypatch):
    from backend.core.models import BatchDelete, ExpectedProgress, ExpenseAttachment
    import backend.infra.ocr as ocr_mod
    import backend.infra.service as svc_mod

    ws = tmp_path / "ws_r4"
    svc = Service(ws, LocalOCR(), None)
    svc.initialize()
    orig_svc_sleep = svc_mod.time.sleep
    monkeypatch.setattr(svc_mod.time, "sleep", lambda _s: None)

    # 1. Duplicate import returns exact import_epoch, and op_id requires expected_import_epoch!
    raw_png = _tiny_png(77)
    rec1, changed1 = svc.import_file(raw_png, "first.png")
    dup1, changed_dup = svc.import_file(raw_png, "first.png")
    assert changed1 is True and changed_dup is False
    assert rec1.import_epoch is not None and dup1.import_epoch == rec1.import_epoch
    with pytest.raises(ValueError, match="入库代次"):
        svc.delete_file(rec1.sha256, op_id="missing-epoch", expected_import_epoch=None)

    exp1 = svc.create(ExpenseFields(title="旧报销单", claim_amount_cents=1000))
    svc.attach(ExpenseAttachment(expense_id=exp1.id, sha256=rec1.sha256))
    comp_sha = svc.store.put(svc.store.ocr_staging, b"ocr-companion-bytes")
    with svc.db.transaction(write=True) as db:
        db.execute(
            "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
            "VALUES (?, ?, 'failed', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
            (rec1.sha256, comp_sha),
        )

    orig_unlink = svc.store.unlink
    block_paths = {
        svc.store.path(svc.store.originals, rec1.sha256),
        svc.store.path(svc.store.ocr_staging, comp_sha),
    }
    unlink_calls: list[Path] = []

    def gated_unlink(p: Path):
        unlink_calls.append(p)
        if p in block_paths:
            raise PermissionError(13, "locked", str(p))
        return orig_unlink(p)

    monkeypatch.setattr(svc.store, "unlink", gated_unlink)
    with pytest.raises(PermissionError):
        svc.delete_file(rec1.sha256, op_id="del-op-1", expected_import_epoch=rec1.import_epoch)

    # Re-import identical SHA and attach to a brand-new expense!
    rec2, _ = svc.import_file(raw_png, "reimported.png")
    assert rec2.import_epoch is not None and rec2.import_epoch > rec1.import_epoch
    exp2 = svc.create(ExpenseFields(title="新报销单", claim_amount_cents=2000))
    svc.attach(ExpenseAttachment(expense_id=exp2.id, sha256=rec2.sha256))

    # Release file locks and retry BOTH by op_id+epoch and by old expected_import_epoch!
    block_paths.clear()
    unlink_calls.clear()
    svc.delete_file(rec1.sha256, op_id="del-op-1", expected_import_epoch=rec1.import_epoch)
    svc.delete_file(rec1.sha256, expected_import_epoch=rec1.import_epoch)

    with svc.db.transaction() as db:
        src_cnt = db.execute("SELECT COUNT(*) FROM sources WHERE sha256=?", (rec2.sha256,)).fetchone()[0]
        att_cnt = db.execute(
            "SELECT COUNT(*) FROM attachments WHERE expense_id=? AND sha256=?",
            (exp2.id, rec2.sha256),
        ).fetchone()[0]
        ocr_ret_cnt = db.execute("SELECT COUNT(*) FROM retired_ocr_staging").fetchone()[0]
    assert src_cnt == 1 and att_cnt == 1 and ocr_ret_cnt == 0
    assert svc.store.path(svc.store.originals, rec2.sha256).exists()
    assert not svc.store.path(svc.store.ocr_staging, comp_sha).exists()
    assert svc.store.path(svc.store.ocr_staging, comp_sha) in unlink_calls

    # Now delete epoch 2 while file is locked (epoch=2, completed=0), and retry ALREADY-COMPLETED epoch 1!
    # Epoch 1 retry MUST return immediately with 0 unlink calls instead of failing with 500!
    svc.batch_delete(BatchDelete(items=[ExpectedProgress(
        id=exp2.id, expected_progress="unsubmitted", expected_state_version=0, expected_amount_version=0,
    )]))
    block_paths.add(svc.store.path(svc.store.originals, rec2.sha256))
    with pytest.raises(PermissionError):
        svc.delete_file(rec2.sha256, op_id="del-op-2", expected_import_epoch=rec2.import_epoch)
    unlink_calls.clear()
    svc.delete_file(rec1.sha256, op_id="del-op-1", expected_import_epoch=rec1.import_epoch)
    svc.delete_file(rec1.sha256, expected_import_epoch=rec1.import_epoch)
    assert unlink_calls == []
    block_paths.clear()
    svc.delete_file(rec2.sha256, op_id="del-op-2", expected_import_epoch=rec2.import_epoch)

    # Also verify: when NOT re-imported, first delete fails on original -> second retry still unlinks OCR companion!
    raw_png2 = _tiny_png(88)
    rec3, _ = svc.import_file(raw_png2, "second.png")
    comp_sha2 = svc.store.put(svc.store.ocr_staging, b"ocr-companion-bytes-2")
    with svc.db.transaction(write=True) as db:
        db.execute(
            "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
            "VALUES (?, ?, 'failed', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
            (rec3.sha256, comp_sha2),
        )
    block_paths.update({
        svc.store.path(svc.store.originals, rec3.sha256),
        svc.store.path(svc.store.ocr_staging, comp_sha2),
    })
    with pytest.raises(PermissionError):
        svc.delete_file(rec3.sha256)
    block_paths.clear()
    unlink_calls.clear()
    svc.delete_file(rec3.sha256)
    assert svc.store.path(svc.store.ocr_staging, comp_sha2) in unlink_calls
    assert not svc.store.path(svc.store.ocr_staging, comp_sha2).exists()

    # 2. Locked retired_copies + 20 retired_originals + non-hex clutter in derived scan all succeed in bounded tx!
    derived_shas = [svc.store.put(svc.store.derived, f"derived-{i}".encode()) for i in range(20)]
    orig_ret_shas = [svc.store.put(svc.store.originals, _tiny_png(200 + i)) for i in range(20)]
    with svc.db.transaction(write=True) as db:
        db.executemany("INSERT OR IGNORE INTO retired_copies VALUES (?)", [(s,) for s in derived_shas])
        db.execute("INSERT OR IGNORE INTO retired_copies VALUES (?)", ("z" * 64,))
        db.executemany("INSERT OR IGNORE INTO retired_originals(sha256, import_epoch) VALUES (?, 0)", [(s,) for s in orig_ret_shas])
    # Place a 64-char non-hex clutter file inside a valid 2-hex shard under derived!
    clutter_dir = svc.store.derived / "ab"
    clutter_dir.mkdir(parents=True, exist_ok=True)
    clutter_file = clutter_dir / ("g" * 64)
    clutter_file.write_bytes(b"clutter")
    block_paths.add(svc.store.path(svc.store.derived, derived_shas[0]))
    block_paths.add(svc.store.path(svc.store.originals, orig_ret_shas[0]))
    write_tx_count = 0
    orig_tx = svc.db.transaction

    from contextlib import contextmanager as _cm
    @_cm
    def counting_tx(write: bool = False):
        nonlocal write_tx_count
        if write:
            write_tx_count += 1
        with orig_tx(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.db, "transaction", counting_tx)
    svc.initialize()  # Must not raise ValueError on clutter, and must batch both derived & originals in <= 3 write tx!
    monkeypatch.setattr(svc.db, "transaction", orig_tx)
    assert write_tx_count <= 3
    assert clutter_file.exists()
    with svc.db.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM retired_copies").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM retired_originals").fetchone()[0] == 1
    block_paths.clear()
    svc.initialize()
    with svc.db.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM retired_copies").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM retired_originals").fetchone()[0] == 0

    # 2a-bis. R4 -> R7 schema migration (retired_originals without import_epoch + 2 incomplete ops + unrelated running OCR job)
    # AND R6 -> R7 recovery when R6 prematurely marked completed=1!
    r4_ws = tmp_path / "ws_r4_mig"
    r4_svc = Service(r4_ws, LocalOCR(), None)
    r4_svc.initialize()
    mig_png = _tiny_png(151)
    mrec, _ = r4_svc.import_file(mig_png, "mig.png")
    mig_sha = mrec.sha256
    other_rec, _ = r4_svc.import_file(_tiny_png(152), "other_running.png")
    running_comp = r4_svc.store.put(r4_svc.store.ocr_staging, _tiny_png(153))
    r4_svc.db.close()
    with closing(sqlite3.connect(r4_ws / "reimburse.sqlite3")) as raw_db, raw_db:
        raw_db.execute("PRAGMA foreign_keys=ON")
        for tname in (
            "clear_reimported_retired_original",
            "claim_active_copy_insert",
            "claim_active_copy_update",
            "claim_active_ocr_insert",
            "claim_active_ocr_update",
        ):
            raw_db.execute(f"DROP TRIGGER IF EXISTS {tname}")
        raw_db.execute("DELETE FROM sources WHERE sha256=?", (mig_sha,))
        raw_db.execute("DROP TABLE cleanup_obligations")
        raw_db.execute("DROP TABLE retired_originals")
        raw_db.execute("CREATE TABLE retired_originals (sha256 TEXT PRIMARY KEY)")
        raw_db.execute("INSERT INTO retired_originals VALUES (?)", (mig_sha,))
        raw_db.execute("DELETE FROM runtime_meta WHERE key IN ('schema_fp', 'obligations_seeded')")
        raw_db.execute(
            "INSERT INTO source_cleanups(sha256, import_epoch, op_id, copies_json, ocr_json, completed) "
            "VALUES (?, 1, 'r4-op-1', '[]', '[]', 0), (?, 2, 'r4-op-2', '[]', '[]', 0)",
            (mig_sha, mig_sha),
        )
        raw_db.execute(
            "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
            "VALUES (?, ?, 'running', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
            (other_rec.sha256, running_comp),
        )
    r6_svc = Service(r4_ws, LocalOCR(), None)
    r4_orig_path = r6_svc.store.path(r6_svc.store.originals, mig_sha)
    r4_unlinks: list[Path] = []
    r6_orig_unlink = r6_svc.store.unlink

    def r4_gated_unlink(p: Path):
        r4_unlinks.append(p)
        if p == r4_orig_path:
            raise PermissionError(13, "locked", str(p))
        return r6_orig_unlink(p)

    monkeypatch.setattr(r6_svc.store, "unlink", r4_gated_unlink)
    r6_svc.initialize()
    with r6_svc.db.transaction() as db:
        ep2_state = db.execute(
            "SELECT completed, (SELECT COUNT(*) FROM cleanup_obligations WHERE cleanup_id=source_cleanups.cleanup_id), "
            "(SELECT COUNT(*) FROM retired_originals WHERE sha256=?) "
            "FROM source_cleanups WHERE op_id='r4-op-2'",
            (mig_sha,),
        ).fetchone()
    assert tuple(ep2_state) == (0, 1, 1)
    r4_unlinks.clear()
    # Retrying epoch 1 after upgrade while epoch 2 original is locked MUST succeed with 0 unlinks!
    r6_svc.delete_file(mig_sha, op_id="r4-op-1", expected_import_epoch=1)
    assert r4_unlinks == []
    # Retrying epoch 2 MUST still see its pending obligation and raise PermissionError!
    with pytest.raises(PermissionError):
        r6_svc.delete_file(mig_sha, op_id="r4-op-2", expected_import_epoch=2)
    assert len(r4_unlinks) == 8

    # Also simulate an already-upgraded R6 ledger where completed=1 was prematurely set while retired_originals remained!
    r6_svc.db.close()
    with closing(sqlite3.connect(r4_ws / "reimburse.sqlite3")) as raw_db, raw_db:
        raw_db.execute("DELETE FROM cleanup_obligations")
        raw_db.execute("UPDATE source_cleanups SET completed=1 WHERE op_id='r4-op-2'")
        raw_db.execute("UPDATE runtime_meta SET int_value=1 WHERE key='obligations_seeded'")
        raw_db.execute("DELETE FROM runtime_meta WHERE key='schema_fp'")
    r6_svc.initialize()
    with pytest.raises(PermissionError):
        r6_svc.delete_file(mig_sha, op_id="r4-op-2", expected_import_epoch=2)
    monkeypatch.setattr(r6_svc.store, "unlink", r6_orig_unlink)
    r6_svc.delete_file(mig_sha, op_id="r4-op-2", expected_import_epoch=2)

    # Verify NULL and BLOB corrupt rows in all 3 retired tables + stale tmp12345678/ocr-tmp-* dirs under ocr_staging!
    with svc.db.transaction(write=True) as db:
        for tbl_sql in (
            "INSERT INTO retired_copies VALUES (NULL)",
            "INSERT INTO retired_copies VALUES (?)",
            "INSERT INTO retired_ocr_staging VALUES (NULL)",
            "INSERT INTO retired_ocr_staging VALUES (?)",
            "INSERT INTO retired_originals(sha256, import_epoch) VALUES (NULL, 0)",
            "INSERT INTO retired_originals(sha256, import_epoch) VALUES (?, 0)",
        ):
            db.execute(tbl_sql, (b"junk",) if "?" in tbl_sql else ())
    stale_tmp1 = svc.store.ocr_staging / "tmp12345678"
    stale_tmp2 = svc.store.ocr_staging / "ocr-tmp-abcd9876"
    stale_tmp1.mkdir(parents=True, exist_ok=True)
    stale_tmp2.mkdir(parents=True, exist_ok=True)
    (stale_tmp1 / "input.png").write_bytes(_tiny_png(191))
    (stale_tmp2 / "input.png").write_bytes(_tiny_png(192))
    svc.initialize()
    assert not stale_tmp1.exists() and not stale_tmp2.exists()
    with svc.db.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM retired_copies").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM retired_ocr_staging").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM retired_originals").fetchone()[0] == 0

    # Verify embedded-NUL ('a'*64 + '\x00extra') & fast-path BLOB in cleanup_obligations settle cleanly!
    nul_bad = "a" * 64 + "\x00extra"
    with svc.db.transaction(write=True) as db:
        db.execute("INSERT INTO retired_copies VALUES (?)", (nul_bad,))
        db.execute("INSERT INTO retired_ocr_staging VALUES (?)", (nul_bad,))
        db.execute("INSERT INTO retired_originals(sha256, import_epoch) VALUES (?, 0)", (nul_bad,))
        cur_sc = db.execute(
            "INSERT INTO source_cleanups(sha256, import_epoch, op_id, copies_json, ocr_json, completed) "
            "VALUES (?, 99, 'fast-blob-op', '[]', '[]', 0)",
            ("f" * 64,),
        )
        db.execute("INSERT INTO cleanup_obligations VALUES (?, 'ocr', ?)", (cur_sc.lastrowid, b"blob-junk"))
    svc.initialize()  # Exercises fast-path _CORRUPT_RETIRED_PROBE_SQL + settle_completed_cleanups!
    with svc.db.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM retired_copies").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM cleanup_obligations").fetchone()[0] == 0
        assert db.execute("SELECT completed FROM source_cleanups WHERE op_id='fast-blob-op'").fetchone()[0] == 1

    # Verify completed DELETE A is NOT re-opened when Material B later retires the same OCR companion H!
    reused_h = "e" * 64
    with svc.db.transaction(write=True) as db:
        db.execute(
            "INSERT INTO source_cleanups(sha256, import_epoch, op_id, copies_json, ocr_json, completed) "
            "VALUES (?, 1, 'done-op-A', '[]', ?, 1)",
            ("d" * 64, json.dumps([reused_h])),
        )
        db.execute("INSERT OR IGNORE INTO retired_ocr_staging VALUES (?)", (reused_h,))
        db.execute("UPDATE runtime_meta SET int_value=1 WHERE key='obligations_seeded'")
        db.execute("DELETE FROM runtime_meta WHERE key='schema_fp'")
    h_path = svc.store.path(svc.store.ocr_staging, reused_h)
    block_paths.add(h_path)
    svc.initialize()
    unlink_calls.clear()
    svc.delete_file("d" * 64, op_id="done-op-A", expected_import_epoch=1)
    assert unlink_calls == []
    with svc.db.transaction() as db:
        assert db.execute("SELECT completed FROM source_cleanups WHERE op_id='done-op-A'").fetchone()[0] == 1
        db.execute("DELETE FROM retired_ocr_staging WHERE digest=?", (reused_h,))
    block_paths.clear()

    # Verify _with_image AND acquire_ocr_tempdir protect newborn dirs even if collect_ocr_tempdirs()
    # runs immediately after os.mkdir (before _pin_safe_dir opens the directory handle)!
    from backend.infra.documents import _with_image
    import sys
    seen_active_bytes: list[bytes] = []
    real_os_mkdir = os.mkdir

    def _interleaved_mkdir(p, *args, **kwargs):
        res = real_os_mkdir(p, *args, **kwargs)
        svc.store.collect_ocr_tempdirs()
        # Also verify a separate OS process running collect_ocr_tempdirs() before _pin_safe_dir cannot remove p!
        subprocess.run(
            [
                sys.executable, "-B", "-c",
                "import pathlib, sys; from backend.infra.filestore import FileStore; FileStore(pathlib.Path(sys.argv[1])).collect_ocr_tempdirs()",
                str(svc.store.root),
            ],
            check=True,
        )
        return res

    def _read_while_collecting(img_p: Path) -> str:
        svc.store.collect_ocr_tempdirs()
        seen_active_bytes.append(img_p.read_bytes())
        return "ok"

    monkeypatch.setattr(os, "mkdir", _interleaved_mkdir)
    try:
        assert _with_image(_tiny_png(199), ".png", svc.store, _read_while_collecting) == "ok"
    finally:
        monkeypatch.setattr(os, "mkdir", real_os_mkdir)
    assert seen_active_bytes == [_tiny_png(199)]

    # Paired ownership & legacy-ambiguity regression:
    # (1) Live current-schema ledgers preserve exact DELETE-time ownership across both import orders & initialize():
    #     - When B finished BEFORE A was deleted (even if B was imported AFTER A!), A owns ('ocr', H) -> 8 unlinks + PermissionError!
    #     - When B finished AFTER A was deleted (even if B was imported BEFORE A!), A only owns ('original', A) -> 0 unlinks on H!
    for b_imported_after_a in (False, True):
        for b_done_before_delete in (True, False):
            live_ws = tmp_path / f"ws_live_exact_{int(b_imported_after_a)}_{int(b_done_before_delete)}"
            live_svc = Service(live_ws, LocalOCR(), None)
            live_svc.initialize()
            live_h = live_svc.store.put(live_svc.store.ocr_staging, _tiny_png(193))
            if b_imported_after_a:
                la, _ = live_svc.import_file(_tiny_png(194), "a.png")
                lb, _ = live_svc.import_file(_tiny_png(195), "b.png")
            else:
                lb, _ = live_svc.import_file(_tiny_png(195), "b.png")
                la, _ = live_svc.import_file(_tiny_png(194), "a.png")
            with live_svc.db.transaction(write=True) as db:
                db.execute(
                    "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
                    "VALUES (?, ?, 'queued', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z'), "
                    "(?, ?, ?, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
                    (la.sha256, live_h, lb.sha256, live_h, "done" if b_done_before_delete else "queued"),
                )
            la_path = live_svc.store.path(live_svc.store.originals, la.sha256)
            lh_path = live_svc.store.path(live_svc.store.ocr_staging, live_h)
            live_locked = {lh_path} if b_done_before_delete else {la_path}
            live_calls: list[Path] = []
            live_real_unlink = live_svc.store.unlink
            monkeypatch.setattr(
                live_svc.store,
                "unlink",
                lambda p, _c=live_calls, _lk=live_locked, _ru=live_real_unlink: (_c.append(p), (_ for _ in ()).throw(PermissionError("held")) if p in _lk else _ru(p))[1],
            )
            with pytest.raises(PermissionError):
                live_svc.delete_file(la.sha256, op_id="live-op", expected_import_epoch=la.import_epoch)
            if not b_done_before_delete:
                live_locked.add(lh_path)
                with live_svc.db.transaction(write=True) as db:
                    db.execute("UPDATE recognition_jobs SET status='done' WHERE sha256=?", (lb.sha256,))
                live_svc._cleanup_ocr_staging(live_h)
            live_svc.initialize()  # Current-schema restart preserves exact per-DELETE ownership!
            live_locked.discard(la_path)
            live_calls.clear()
            if b_done_before_delete:
                with pytest.raises(PermissionError):
                    live_svc.delete_file(la.sha256, op_id="live-op", expected_import_epoch=la.import_epoch)
                assert live_calls.count(lh_path) == 8
                live_locked.clear()
                live_svc.delete_file(la.sha256, op_id="live-op", expected_import_epoch=la.import_epoch)
            else:
                live_svc.delete_file(la.sha256, op_id="live-op", expected_import_epoch=la.import_epoch)
                assert live_calls.count(lh_path) == 0
                live_locked.clear()
                live_svc.initialize()
                assert not lh_path.exists()
            live_svc.db.close()

    # (2) Pre-R11 legacy ledgers (seed in None, 2, 3, 4, 5): sole-owner OCR obligations stay bound to DELETE,
    #     whereas ambiguous shared H is detached from DELETE obligations and finalized independently via retired_ocr_staging!
    for legacy_seed in (None, 3, 4):
        sh_h = svc.store.put(svc.store.ocr_staging, _tiny_png(195))
        rec_a, _ = svc.import_file(_tiny_png(196), "mat_a.png")
        rec_b, _ = svc.import_file(_tiny_png(197), "mat_b.png")
        with svc.db.transaction(write=True) as db:
            db.execute(
                "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
                "VALUES (?, ?, 'done', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z'), "
                "(?, ?, 'queued', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
                (rec_a.sha256, sh_h, rec_b.sha256, sh_h),
            )
        a_orig_path = svc.store.path(svc.store.originals, rec_a.sha256)
        sh_h_path = svc.store.path(svc.store.ocr_staging, sh_h)
        block_paths.add(a_orig_path)
        op_tag = f"legacy-ambig-{legacy_seed}"
        with pytest.raises(PermissionError):
            svc.delete_file(rec_a.sha256, op_id=op_tag, expected_import_epoch=rec_a.import_epoch)
        block_paths.add(sh_h_path)
        with svc.db.transaction(write=True) as db:
            db.execute("UPDATE recognition_jobs SET status='done' WHERE sha256=?", (rec_b.sha256,))
        svc._cleanup_ocr_staging(sh_h)
        with svc.db.transaction(write=True) as db:
            db.execute("UPDATE source_cleanups SET ocr_json=? WHERE op_id=?", (json.dumps([sh_h]), op_tag))
            db.execute("DELETE FROM runtime_meta WHERE key='schema_fp'")
            if legacy_seed is None:
                db.execute("DROP TABLE cleanup_obligations")
                db.execute("DELETE FROM runtime_meta WHERE key='obligations_seeded'")
            else:
                db.execute("UPDATE runtime_meta SET int_value=? WHERE key='obligations_seeded'", (legacy_seed,))
                db.execute(
                    "INSERT OR IGNORE INTO cleanup_obligations SELECT cleanup_id, 'ocr', ? FROM source_cleanups WHERE op_id=?",
                    (sh_h, op_tag),
                )
        svc.initialize()
        block_paths.discard(a_orig_path)
        unlink_calls.clear()
        svc.delete_file(rec_a.sha256, op_id=op_tag, expected_import_epoch=rec_a.import_epoch)
        assert sh_h_path not in unlink_calls
        block_paths.clear()
        svc.initialize()  # Independent finalization sweeps sh_h once unlocked!
        assert not sh_h_path.exists()
        svc.delete_file(rec_b.sha256)

    # Verify UTF-16LE SQLite ledger preserves valid 64-hex obligations & retired rows while purging embedded-NUL rows!
    utf16_path = tmp_path / "utf16_ledger.sqlite3"
    valid_u16_sha = "b" * 64
    with closing(sqlite3.connect(utf16_path)) as udb, udb:
        udb.execute("PRAGMA encoding = 'UTF-16le'")
        udb.execute("CREATE TABLE probe_enc (x TEXT)")
    u16_db = svc_mod.Database(utf16_path)
    u16_db.initialize()
    with u16_db.transaction(write=True) as db:
        assert db.execute("PRAGMA encoding").fetchone()[0].lower() == "utf-16le"
        cid_u16 = db.execute(
            "INSERT INTO source_cleanups(sha256, import_epoch, op_id, copies_json, ocr_json, completed) "
            "VALUES (?, 1, 'u16-op', '[]', '[]', 0)",
            (valid_u16_sha,),
        ).lastrowid
        db.execute("INSERT INTO retired_originals VALUES (?, 1)", (valid_u16_sha,))
        db.execute("INSERT INTO cleanup_obligations VALUES (?, 'original', ?)", (cid_u16, valid_u16_sha))
        db.execute("INSERT INTO retired_copies VALUES (?)", ("a" * 64 + "\x00extra",))
    u16_db.initialize()  # Fast-path probe on UTF-16LE!
    with u16_db.transaction(write=True) as db:
        db.execute("DELETE FROM runtime_meta WHERE key='schema_fp'")
    u16_db.initialize()  # Full migration path on UTF-16LE!
    with u16_db.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM retired_originals WHERE sha256=?", (valid_u16_sha,)).fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM cleanup_obligations WHERE digest=?", (valid_u16_sha,)).fetchone()[0] == 1
        assert db.execute("SELECT completed FROM source_cleanups WHERE op_id='u16-op'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM retired_copies").fetchone()[0] == 0
    u16_db.close()

    # Also verify fresh R6 shared companion across epoch 1 -> _initialize() -> epoch 2 locked retry!
    shared_comp = svc.store.put(svc.store.ocr_staging, _tiny_png(161))
    ep1_rec, _ = svc.import_file(_tiny_png(162), "ep1.png")
    with svc.db.transaction(write=True) as db:
        db.execute(
            "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
            "VALUES (?, ?, 'failed', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
            (ep1_rec.sha256, shared_comp),
        )
    block_paths.add(svc.store.path(svc.store.ocr_staging, shared_comp))
    with pytest.raises(PermissionError):
        svc.delete_file(ep1_rec.sha256, op_id="comp-op-1", expected_import_epoch=ep1_rec.import_epoch)
    block_paths.clear()
    svc.initialize()  # Settles comp-op-1!
    shared_comp_2 = svc.store.put(svc.store.ocr_staging, _tiny_png(161))
    assert shared_comp_2 == shared_comp
    ep2_rec, _ = svc.import_file(_tiny_png(162), "ep2.png")
    with svc.db.transaction(write=True) as db:
        db.execute(
            "INSERT INTO recognition_jobs(sha256, ocr_copy_hash, status, created_at, updated_at) "
            "VALUES (?, ?, 'failed', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')",
            (ep2_rec.sha256, shared_comp),
        )
    block_paths.add(svc.store.path(svc.store.ocr_staging, shared_comp))
    with pytest.raises(PermissionError):
        svc.delete_file(ep2_rec.sha256, op_id="comp-op-2", expected_import_epoch=ep2_rec.import_epoch)
    unlink_calls.clear()
    svc.delete_file(ep1_rec.sha256, op_id="comp-op-1", expected_import_epoch=ep1_rec.import_epoch)
    assert unlink_calls == []
    block_paths.clear()
    svc.delete_file(ep2_rec.sha256, op_id="comp-op-2", expected_import_epoch=ep2_rec.import_epoch)

    # Also verify _upgrade_legacy_parses() rejects tampered original bytes on disk instead of writing OCR fields!
    leg_ws = tmp_path / "ws_legacy_u1"
    leg_svc = Service(leg_ws, LocalOCR(), None)
    leg_svc.initialize()
    leg_png = _tiny_png(171)
    leg_sha = leg_svc.store.put(leg_svc.store.originals, leg_png)
    leg_svc.store.path(leg_svc.store.originals, leg_sha).write_bytes(_tiny_png(172))  # Tamper!
    with leg_svc.db.transaction(write=True) as db:
        raw_legacy_json = json.dumps({
            "role": "invoice", "status": "parsed", "amount_cents": 8800,
            "sha256": leg_sha, "original_name": "legacy_inv.png", "format": "png",
        })
        db.execute("INSERT INTO sources(sha256, role, parse_json) VALUES (?, 'invoice', ?)", (leg_sha, raw_legacy_json))
        db.execute("PRAGMA user_version=1")
    leg_svc._upgrade_legacy_parses()
    with leg_svc.db.transaction() as db:
        upgraded = json.loads(db.execute("SELECT parse_json FROM sources WHERE sha256=?", (leg_sha,)).fetchone()[0])
    assert upgraded["status"] == "invalid" and upgraded.get("amount_cents") is None

    monkeypatch.setattr(svc.store, "unlink", orig_unlink)
    monkeypatch.setattr(svc_mod.time, "sleep", orig_svc_sleep)

    # 2b. Background OCR job verifies ocr_staging SHA-256 against tampered disk bytes!
    heic_hdr = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1" + b"\x00" * 64
    cap_res, _ = svc.capture_file(
        heic_hdr, "photo.heic", "cap-tamper-1", device_id=None, ocr_image=_tiny_png(91),
    )
    with svc.db.transaction() as db:
        job_ocr_sha = db.execute(
            "SELECT ocr_copy_hash FROM recognition_jobs WHERE sha256=? ORDER BY id DESC LIMIT 1",
            (cap_res.sha256,),
        ).fetchone()[0]
    ocr_disk_file = svc.store.path(svc.store.ocr_staging, job_ocr_sha)
    ocr_disk_file.write_bytes(_tiny_png(92))  # Tamper companion on disk!
    assert svc.process_next_job() is True
    with svc.db.transaction() as db:
        st, err = db.execute(
            "SELECT status, error FROM recognition_jobs WHERE sha256=? ORDER BY id DESC LIMIT 1",
            (cap_res.sha256,),
        ).fetchone()
    assert st == "failed" and "校验失败" in (err or "")
    # Also verify pinned_ocr_staging blocks concurrent disk overwrite while open, and LocalOCR
    # consumes verified original bytes from memory via -FromStdin without reopening originals on disk!
    valid_comp_sha = svc.store.put(svc.store.ocr_staging, _tiny_png(93))
    with svc.store.pinned_ocr_staging(valid_comp_sha) as (pinned_p, pinned_b):
        assert pinned_b == _tiny_png(93)
        if os.name == "nt":
            with pytest.raises(PermissionError):
                pinned_p.write_bytes(_tiny_png(94))
    seen_stdin: list[bytes] = []
    orig_run_bytes = LocalOCR.run_bytes
    monkeypatch.setattr(LocalOCR, "run_bytes", staticmethod(lambda args, data: (seen_stdin.append(data), b"[]")[1]))
    try:
        from backend.infra.documents import inspect_source
        mem_png = _tiny_png(95)
        mem_sha = svc.store.put(svc.store.originals, mem_png)
        svc.store.path(svc.store.originals, mem_sha).write_bytes(_tiny_png(96))
        inspect_source(mem_png, "mem.png", mem_sha, svc.store, LocalOCR(), "png")
        assert seen_stdin and all(b == mem_png for b in seen_stdin)
    finally:
        monkeypatch.setattr(LocalOCR, "run_bytes", staticmethod(orig_run_bytes))

    # 3. PDF dimension backfill integrity & deterministic concurrent cache publish order (explicit Event latch)!
    sample_pdf = pdf(["测试页"])
    pdf_rec, _ = svc.import_file(sample_pdf, "race.pdf")
    import struct as _st
    import zlib as _zl

    def _custom_size_png(w: int, h: int) -> bytes:
        def ck(tag: bytes, body: bytes) -> bytes:
            return _st.pack(">I", len(body)) + tag + body + _st.pack(">I", _zl.crc32(tag + body) & 0xFFFFFFFF)
        ihdr = _st.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        raw = b"".join(b"\x00" + b"\xff\xff\xff" * w for _ in range(h))
        return b"\x89PNG\r\n\x1a\n" + ck(b"IHDR", ihdr) + ck(b"IDAT", _zl.compress(raw)) + ck(b"IEND", b"")

    png_101 = _custom_size_png(80, 101)
    entered_overlay = threading.Event()
    allow_publish = threading.Event()
    render_db_committed = threading.Event()
    orig_overlay = svc._overlay_rendered_pdf_sizes

    def hooked_overlay(d: str, pages: list[dict]) -> list[dict]:
        res = orig_overlay(d, [{"width": 80, "height": 100}])
        entered_overlay.set()
        assert allow_publish.wait(timeout=5.0)
        return res

    orig_sync_sz = svc._sync_rendered_pdf_page_size

    def hooked_sync_sz(d: str, page: int, size):
        render_db_committed.set()
        return orig_sync_sz(d, page, size)

    monkeypatch.setattr(svc, "_overlay_rendered_pdf_sizes", hooked_overlay)
    monkeypatch.setattr(svc, "_sync_rendered_pdf_page_size", hooked_sync_sz)
    monkeypatch.setattr(LocalOCR, "pdf_page", classmethod(_ORIG_LOCAL_PDF_PAGE))
    meta_out: list[dict] = []
    t_meta = threading.Thread(target=lambda: meta_out.append(svc.pdf_pages_info(pdf_rec.sha256, sample_pdf)))
    t_meta.start()
    assert entered_overlay.wait(timeout=5.0)

    def render_101():
        LocalOCR.pdf_page = staticmethod(lambda _d, _p: png_101)  # type: ignore[method-assign]
        try:
            svc.pdf_page_png_with_hash(sample_pdf, pdf_rec.sha256, 1)
        finally:
            LocalOCR.pdf_page = classmethod(_ORIG_LOCAL_PDF_PAGE)  # type: ignore[method-assign]

    t_render = threading.Thread(target=render_101)
    t_render.start()
    assert render_db_committed.wait(timeout=5.0)
    allow_publish.set()
    t_meta.join(timeout=5.0)
    t_render.join(timeout=5.0)
    monkeypatch.setattr(svc, "_overlay_rendered_pdf_sizes", orig_overlay)
    monkeypatch.setattr(svc, "_sync_rendered_pdf_page_size", orig_sync_sz)
    assert meta_out[0]["pages"][0]["height"] == 100
    warm_meta = svc.pdf_pages_info(pdf_rec.sha256, sample_pdf)
    assert warm_meta["pages"][0]["height"] == 101

    # Tampered blob on disk when width/height are NULL in preview_bindings must NOT be trusted!
    with svc._meta_lock:
        svc._pdf_meta.clear()
    with svc.db.transaction(write=True) as db:
        bsha = db.execute(
            "SELECT blob_sha FROM preview_bindings WHERE source_sha=? AND variant='pdf:v1:1'",
            (pdf_rec.sha256,),
        ).fetchone()[0]
        db.execute(
            "UPDATE preview_bindings SET width=NULL, height=NULL WHERE source_sha=? AND variant='pdf:v1:1'",
            (pdf_rec.sha256,),
        )
    blob_file = svc.store.path(svc.store.path(svc.store.upright, pdf_rec.sha256) / "blobs", bsha)
    blob_file.write_bytes(_custom_size_png(999, 999))
    cold_after_tamper = svc.pdf_pages_info(pdf_rec.sha256, sample_pdf)
    assert cold_after_tamper["pages"][0]["height"] != 999

    # 4. WinRT pool cross-lifespan queued request (explicit semaphore proxy Event proving 3rd caller queued BEFORE release_pool)!
    if os.name == "nt":
        _shutdown_workers(polite=False)
        LocalOCR.retain_pool()
        with ThreadPoolExecutor(max_workers=2) as warm_p:
            list(warm_p.map(lambda _: LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], raw_png), range(2)))
        with _POOL_LOCK:
            w_a, w_b = _IDLE_WORKERS[0], _IDLE_WORKERS[1]
        entered_bar = threading.Barrier(3)
        finish_ev = threading.Event()
        third_entering_slot = threading.Event()
        ca, cb = w_a.call, w_b.call

        def gate_call(orig_c):
            def _wrapped(req, data, *, deadline):
                entered_bar.wait(timeout=5.0)
                assert finish_ev.wait(timeout=5.0)
                return orig_c(req, data, deadline=deadline)
            return _wrapped

        w_a.call = gate_call(ca)  # type: ignore[method-assign]
        w_b.call = gate_call(cb)  # type: ignore[method-assign]
        real_slots = ocr_mod._POOL_SLOTS
        acquire_count = 0
        acq_lock = threading.Lock()

        class _NotifyingSlots:
            def acquire(self, timeout=None):
                nonlocal acquire_count
                with acq_lock:
                    acquire_count += 1
                    idx = acquire_count
                if idx == 3:
                    third_entering_slot.set()
                return real_slots.acquire(timeout=timeout)

            def release(self):
                return real_slots.release()

        monkeypatch.setattr(ocr_mod, "_POOL_SLOTS", _NotifyingSlots())
        errs: list[Exception] = []

        def run_one():
            try:
                LocalOCR.run_bytes(["-FromStdin", "-CheckImage"], raw_png)
            except Exception as e:
                errs.append(e)

        ta, tb = threading.Thread(target=run_one), threading.Thread(target=run_one)
        ta.start()
        tb.start()
        entered_bar.wait(timeout=5.0)
        tc = threading.Thread(target=run_one)
        tc.start()
        assert third_entering_slot.wait(timeout=5.0)
        time.sleep(0.02)
        LocalOCR.release_pool()
        LocalOCR.retain_pool()
        finish_ev.set()
        for t in (ta, tb, tc):
            t.join(timeout=10.0)
        monkeypatch.setattr(ocr_mod, "_POOL_SLOTS", real_slots)
        assert not errs
        with _POOL_LOCK:
            assert len(_IDLE_WORKERS) == 0 and len(_ALL_WORKERS) == 0 and ocr_mod._POOL_REFS == 1
        LocalOCR.release_pool()

        # Also verify LocalOCR.pdf_page captures borrow_epoch BEFORE waiting on outer _pdf_slots!
        _shutdown_workers(polite=False)
        LocalOCR.retain_pool()
        with ThreadPoolExecutor(max_workers=2) as warm_p2:
            list(warm_p2.map(lambda _: LocalOCR.pdf_page(sample_pdf, 0), range(2)))
        with _POOL_LOCK:
            wp_a, wp_b = _IDLE_WORKERS[0], _IDLE_WORKERS[1]
        pdf_bar = threading.Barrier(3)
        pdf_finish = threading.Event()
        pdf_third_queued = threading.Event()
        pca, pcb = wp_a.call, wp_b.call

        def gate_pdf(orig_c):
            def _wrapped(req, data, *, deadline):
                pdf_bar.wait(timeout=5.0)
                assert pdf_finish.wait(timeout=5.0)
                return orig_c(req, data, deadline=deadline)
            return _wrapped

        wp_a.call = gate_pdf(pca)  # type: ignore[method-assign]
        wp_b.call = gate_pdf(pcb)  # type: ignore[method-assign]
        real_pdf_slots = LocalOCR._pdf_slots
        pdf_acq = 0

        class _NotifyingPdfSlots:
            def acquire(self, timeout=None):
                nonlocal pdf_acq
                with acq_lock:
                    pdf_acq += 1
                    idx = pdf_acq
                if idx == 3:
                    pdf_third_queued.set()
                return real_pdf_slots.acquire(timeout=timeout)

            def release(self):
                return real_pdf_slots.release()

        monkeypatch.setattr(LocalOCR, "_pdf_slots", _NotifyingPdfSlots())
        pdf_errs: list[Exception] = []

        def run_pdf_one():
            try:
                LocalOCR.pdf_page(sample_pdf, 0)
            except Exception as e:
                pdf_errs.append(e)

        pa, pb = threading.Thread(target=run_pdf_one), threading.Thread(target=run_pdf_one)
        pa.start()
        pb.start()
        pdf_bar.wait(timeout=5.0)
        pc = threading.Thread(target=run_pdf_one)
        pc.start()
        assert pdf_third_queued.wait(timeout=5.0)
        time.sleep(0.02)
        LocalOCR.release_pool()
        LocalOCR.retain_pool()
        pdf_finish.set()
        for t in (pa, pb, pc):
            t.join(timeout=10.0)
        monkeypatch.setattr(LocalOCR, "_pdf_slots", real_pdf_slots)
        assert not pdf_errs
        with _POOL_LOCK:
            assert len(_IDLE_WORKERS) == 0 and len(_ALL_WORKERS) == 0 and ocr_mod._POOL_REFS == 1
        LocalOCR.release_pool()
