from base64 import b64decode
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import sqlite3
from threading import Event
from zipfile import ZipFile

import pytest
from fastapi.encoders import jsonable_encoder

from backend.infra.backup import DATABASE, MANIFEST, restore_backup, verify_backup
from backend.infra.ocr import llm_vision
from test_capture_api import REMOTE, capture, multipart, pair, wait_done

PNG = b"\x89PNG\r\n\x1a\n"
SECRET = "sentinel-private-key-4813"


class Registry:
    def __init__(self):
        self.value = None

    def write(self, value):
        self.value = value

    def read(self):
        return self.value


def rewrite(archive, edit):
    result = BytesIO()
    with ZipFile(BytesIO(archive)) as original, ZipFile(result, "w") as changed:
        members = {name: original.read(name) for name in original.namelist()}
        edit(members)
        for name, value in members.items():
            changed.writestr(name, value)
    return result.getvalue()


def test_personal_favicon_overrides_bundled_icon_and_falls_back(server, tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "favicon.ico").write_bytes(b"default icon")
    with server(start_worker=False, static_dir=site) as api:
        personal = tmp_path / "data/icons/favicon.ico"
        personal.parent.mkdir()
        personal.write_bytes(b"personal icon")
        reply = api.request("GET", "/favicon.ico?v=4")
        assert (reply.status, reply.data) == (200, b"personal icon")
        assert reply.headers["content-type"] == "image/vnd.microsoft.icon"
        assert reply.headers["cache-control"] == "no-cache"
        personal.unlink()
        reply = api.request("GET", "/favicon.ico?v=4")
        assert (reply.status, reply.data) == (200, b"default icon")


def test_stale_desktop_cannot_write_after_restart(server, tmp_path, monkeypatch):
    from desktop.paths import workspace_tag
    workspace = {"X-Reimburse-Workspace": workspace_tag(tmp_path / "data")}
    with server(start_worker=False) as old:
        identity = old.request("GET", "/api/health", headers=workspace).json()
        previous = {"X-Reimburse-Instance": identity["instance_token"]}
        expense = old.expense("原事项", 100)
    monkeypatch.setenv("REIMBURSE_INSTANCE_TOKEN", "second-instance")
    with server(start_worker=False) as api:
        current = {"X-Reimburse-Instance": "second-instance"}
        assert "instance_token" not in api.request("GET", "/api/health").json()
        native = api.request("GET", "/api/health", headers={**workspace, **current}).json()
        assert native["workspace_id"] == workspace["X-Reimburse-Workspace"]
        assert native["instance_token"] == current["X-Reimburse-Instance"]
        for guard in [previous, {**previous, **workspace}, {**current, "X-Reimburse-Workspace": "other"}]:
            rejected = api.request("PATCH", expense, body={"title": "串写"}, headers=guard)
            assert rejected.status == 409 and rejected.json()["code"] == "workspace_instance_changed"
        assert api.request("GET", expense).json()["title"] == "原事项"
        assert api.request("PATCH", expense, body={"title": "当前事项"}, headers={**current, **workspace}).status == 200
        assert capture(api, "phone", PNG, token=pair(api)["token"], headers=REMOTE).status == 201


def test_packaged_origin_and_desktop_preflight(server, tmp_path, monkeypatch):
    exe = tmp_path / "app" / "desk.exe"
    exe.parent.mkdir()
    exe.touch()
    monkeypatch.setenv("REIMBURSE_EXE", str(exe))
    monkeypatch.setenv("REIMBURSE_PACKAGED", "1")
    with server(start_worker=False) as api:
        path = "/api/theme"
        preflight = {"Access-Control-Request-Method": "PUT",
                     "Access-Control-Request-Headers": "x-reimburse-instance,x-reimburse-workspace"}
        for origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
            rejected = api.request("PUT", path, body={}, headers={"Origin": origin})
            assert rejected.status == 403 and "access-control-allow-origin" not in rejected.headers
            assert api.request("OPTIONS", path, headers={"Origin": origin, **preflight}).status == 400
        for origin in ("tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"):
            result = api.request("OPTIONS", path, headers={"Origin": origin, **preflight})
            assert result.status == 200 and result.headers["access-control-allow-origin"] == origin
            assert api.request("GET", path, headers={"Origin": origin}).status == 200
        assert api.request("GET", path, headers={"Origin": f"http://127.0.0.1:{api.port}"}).status == 200


def test_hot_backup_restore_and_corruption(server, tmp_path, pdf, font_path, monkeypatch):
    root = tmp_path / "data"
    target = tmp_path / "recovered"
    with server(start_worker=False, font_path=font_path, autostart_registry=Registry()) as api:
        device = pair(api)
        patch = api.request("PATCH", "/api/settings", body={"llm": {"api_key": SECRET, "expected_base_url": ""}})
        assert patch.status == 200 and SECRET.encode() not in patch.data
        with closing(sqlite3.connect(root / DATABASE)) as live:
            assert live.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            item = api.expense("出行", 2100, category="transport", reason="现场核验")
            original = pdf(["滴滴行程单", "合计 21.00"])
            digest = api.add("行程单.pdf", original)
            link = api.attach(item, digest)
            annotated = api.request("POST", link + "/reason", body={"expected_reason": "现场核验", "mode": "appendix"})
            assert annotated.status == 200, annotated.data
            copy = annotated.json()["sha256"]
            expected_item = api.request("GET", item).json()
            # An in-flight HEIF capture needs its PNG input after restore.
            companion = PNG + b"pending"
            heif = b"\x00\x00\x00\x10ftypheic\x00\x00\x00\x00"
            assert capture(api, "pending", heif, token=device["token"], name="sample.heic",
                           companion=companion).status == 201
            digest2 = sha256(heif).hexdigest()
            stats = api.request("GET", "/api/settings").json()["storage"]
            assert stats["expense_count"] == 1 and stats["original_count"] == 2
            assert stats["total_bytes"] > len(original) and stats["font"]["compliant"]
            assert (root / (DATABASE + "-wal")).stat().st_size > 0
            reply = api.request("POST", "/api/backup/export")
        assert reply.status == 200 and "backup-" in reply.headers["content-disposition"]
        stored = tmp_path / "snapshot.zip"
        stored.write_bytes(reply.data)
        verified = verify_backup(stored)
        assert verified["ok"] and verified["counts"] == {"originals": 2, "derived": 1, "ocr_staging": 1}
        member = f"originals/{digest[:2]}/{digest}"
        with ZipFile(stored) as z:
            assert "settings.json" not in z.namelist()
            assert all(SECRET.encode() not in z.read(path) for path in z.namelist())
            manifest = json.loads(z.read(MANIFEST))
            assert manifest["excluded"] == ["settings.json"]
            assert z.read(member) == original
        def corrupt(entries):
            entries[member] += b"damaged"
        bad = rewrite(reply.data, corrupt)
        checked = multipart(api, "/api/backup/verify", [("file", "bad.zip", bad)], {}, {}).json()
        assert not checked["ok"] and member in checked["errors"][0] and "SHA-256" in checked["errors"][0]
        assert multipart(api, "/api/backup/verify", [("file", "ok.zip", reply.data)], {}, {}).json() == verified
        with pytest.raises(ValueError, match="正在使用"):
            restore_backup(stored, root)
        assert restore_backup(stored, target)["ok"]
        before = (target / DATABASE).read_bytes()
        with pytest.raises(ValueError, match="SHA-256"):
            restore_backup(bad, target)
        assert (target / DATABASE).read_bytes() == before
        forbidden = rewrite(reply.data, lambda entries: entries.update({"../outside": b"bad"}))
        assert not verify_backup(forbidden)["ok"] and not (tmp_path / "outside").exists()
        def omit(entries):
            del entries[member]
            m = json.loads(entries[MANIFEST])
            del m["files"][member]
            m["counts"]["originals"] -= 1
            entries[MANIFEST] = json.dumps(m).encode()
        assert "数据库引用" in verify_backup(rewrite(reply.data, omit))["errors"][0]
    for path, expected in manifest["files"].items():
        assert sha256((target / path).read_bytes()).hexdigest() == expected
    assert (target / f"originals/{digest2[:2]}/{digest2}").read_bytes() == heif
    assert not (target / "settings.json").exists()
    with closing(sqlite3.connect(target / DATABASE)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT id,title,claim_amount_cents,reason FROM expenses").fetchall() == [
            (item.split("/")[-1], "出行", 2100, "现场核验")]
        assert db.execute("SELECT sha256,copy_hash FROM attachments").fetchall() == [(digest, copy)]
    from backend.infra.service import Service
    restored = Service(target, None, font_path)
    restored.initialize()
    assert jsonable_encoder(restored.items(item.split("/")[-1])) == [expected_item]
    rename = os.rename
    def fail_publication(src, dst):
        if Path(src).name.startswith("." + target.name + ".stage-"):
            raise PermissionError("simulated busy destination")
        return rename(src, dst)
    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", fail_publication)
        with pytest.raises(PermissionError):
            restore_backup(stored, target)
        assert jsonable_encoder(restored.items(item.split("/")[-1])) == [expected_item]
    previous = Path(restore_backup(stored, target)["previous_dir"])
    assert previous.is_dir() and (previous / DATABASE).exists()


def test_backup_pins_copy_while_live_writer_retires_it(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from backend.core.models import ExpenseAttachment, ExpenseFields
    from backend.infra import backup
    from backend.infra.service import Service

    root = tmp_path / "live"
    service = Service(root, None, None)
    service.initialize()
    item = service.create(ExpenseFields(title="备份时刻", claim_amount_cents=100, reason="旧事由"))
    source, _ = service.import_file(b"original", "original.bin")
    service.attach(ExpenseAttachment(expense_id=item.id, sha256=source.sha256))
    with service.db.transaction(write=True) as db:
        digest = service.store.put(service.store.derived, b"annotated")
        db.execute("UPDATE attachments SET copy_hash=?, copy_mode='appendix'", (digest,))
    pinned, proceed = Event(), Event()
    check = backup._check_integrity
    def after_snapshot(db):
        pinned.set()
        assert proceed.wait(5)
        check(db)
    monkeypatch.setattr(backup, "_check_integrity", after_snapshot)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(backup.create_backup, root)
        try:
            assert pinned.wait(5)
            service.update(item.id, {"reason": "改后事由"})
            assert not service.store.path(service.store.derived, digest).exists()
        finally:
            proceed.set()
        restored = tmp_path / "as-of-snapshot"
        assert backup.restore_backup(result.result(), restored)["ok"]
    assert (restored / "derived" / digest[:2] / digest).read_bytes() == b"annotated"
    with closing(sqlite3.connect(restored / DATABASE)) as db:
        assert db.execute("SELECT reason FROM expenses").fetchone() == ("旧事由",)


def test_settings_authorization_redaction_and_connection(server):
    seen = []
    def probe(req, timeout):
        seen.append((req.full_url, req.get_header("Authorization"), json.loads(req.data)))
        return b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}'
    reg = Registry()
    with server(start_worker=False, autostart_registry=reg, llm_transport=probe) as api:
        paired = pair(api)
        for method, path in [("GET", "/api/settings"), ("PATCH", "/api/settings"),
                             ("POST", "/api/settings/llm/test"), ("POST", "/api/backup/export"),
                             ("POST", "/api/backup/verify")]:
            assert api.request(method, path, headers={**REMOTE, "X-Device-Token": paired["token"]}).status == 403
        assert api.request("PATCH", "/api/settings", body={}, headers={"Origin": "https://foreign.example"}).status == 403
        config = {"base_url": "https://vision.example.com/v1", "expected_base_url": "",
                  "model": "vision", "api_key": SECRET, "enabled": True}
        result = api.request("PATCH", "/api/settings", body={"llm": config, "desktop": {"port": 9001}, "autostart": True})
        assert result.status == 200 and result.json()["autostart"] and reg.value
        for response in (result, api.request("GET", "/api/settings")):
            assert SECRET.encode() not in response.data and response.json()["llm"]["api_key_mask"] == "****4813"
        invalid = api.request("PATCH", "/api/settings", body={"llm": {"api_key": SECRET, "expected_base_url": config["base_url"], "timeout_seconds": -1}})
        assert invalid.status == 422 and SECRET.encode() not in invalid.data
        assert api.request("POST", "/api/settings/llm/test").json() == {"ok": True}
        assert seen[-1][1] == "Bearer " + SECRET and "image_url" not in json.dumps(seen[-1][2])
        assert api.request("POST", "/api/settings/llm/test", body={"base_url": "https://second.example.com/v1"}).status == 200
        assert seen[-1][1] is None
        cleared = api.request("PATCH", "/api/settings", body={"llm": {"api_key": "", "expected_base_url": config["base_url"]}, "autostart": False})
        assert cleared.status == 200 and not cleared.json()["llm"]["has_api_key"] and reg.value is None
        second = "https://new.example.com/v1"
        assert api.request("PATCH", "/api/settings", body={"llm": {"base_url": second}}).status == 200
        requests_before = len(seen)
        for guard in ({}, {"base_url": config["base_url"]}, {"expected_base_url": config["base_url"]}):
            stale = {**guard, "api_key": SECRET}
            for method, path, payload in [("PATCH", "/api/settings", {"llm": stale}),
                                          ("POST", "/api/settings/llm/test", stale)]:
                reply = api.request(method, path, body=payload)
                assert reply.status == 409 and SECRET.encode() not in reply.data
        assert len(seen) == requests_before
        assert not api.request("GET", "/api/settings").json()["llm"]["has_api_key"]


def test_worker_privacy_async_fallback_and_local_documents(server, xml, ofd, pdf, number):
    entered, release = Event(), Event()
    calls = []
    def send(req, timeout):
        calls.append(json.loads(req.data))
        entered.set()
        assert release.wait(5)
        if len(calls) == 2:
            raise TimeoutError(SECRET)
        fields = {"role": "detail", "amount": "21.00", "invoice_no": None, "date": None}
        return json.dumps({"choices": [{"message": {"content": json.dumps(fields)}}]}).encode()
    with server(llm_transport=send, autostart_registry=Registry()) as api:
        token = pair(api)["token"]
        def collect(cid, data, name, **kw):
            accepted = capture(api, cid, data, name=name, token=token, **kw)
            assert accepted.status == 201, accepted.data
            return accepted.json()["sha256"]
        def record(digest):
            return api.request("GET", "/api/files/" + digest).json()
        # Even a user-confirmed detail stays local until enabled.
        collect("off", PNG + b"0", "image.png", role_hint="detail")
        wait_done(api, "off")
        assert not calls
        config = {"enabled": True, "base_url": "https://vision.example.com/v1", "expected_base_url": "",
                  "model": "test", "api_key": SECRET}
        assert api.request("PATCH", "/api/settings", body={"llm": config}).status == 200
        try:
            digest = collect("enhance", PNG + b"1", "image.png", role_hint="detail")
            assert entered.wait(3)
            # A second real receipt is committed while the vision transport is blocked.
            collect("payment", PNG + b"2", "image.png", role_hint="payment")
            assert api.request("GET", "/api/captures/enhance").json()["job_status"] == "running"
        finally:
            release.set()
        wait_done(api, "enhance")
        wait_done(api, "payment")
        assert record(digest)["amount_cents"] == 2100 and len(calls) == 1
        failed = collect("timeout", PNG + "订单详情".encode(), "image.png")
        receipt = wait_done(api, "timeout", expected="failed")
        assert "超时" in receipt["job_error"] and SECRET not in receipt["job_error"]
        assert record(failed)["role"] == "detail" and record(failed)["llm_error"] and record(failed)["amount_cents"] is None
        collect("unknown", PNG + b"unknown", "image.png")
        wait_done(api, "unknown")
        collect("complete", PNG + "\n订单详情\n实付金额 8.20".encode(), "image.png")
        wait_done(api, "complete")
        # Permit every privacy category. File format still rules out these documents.
        assert api.request("PATCH", "/api/settings", body={"llm": {"send_payment_images": True, "send_invoice_images": True}}).status == 200
        for cid, name, data in [("xml", "bill.xml", xml()), ("ofd", "bill.ofd", ofd({"a.xml": xml()})),
                                ("pdf", "bill.pdf", pdf(["电子发票", "发票号码：" + number, "价税合计 70.00"])),
                                ("partial", "bill.pdf", pdf(["电子发票", "发票号码：" + number]))]:
            doc = collect(cid, data, name, companion=PNG + b"companion")
            wait_done(api, cid)
            assert record(doc)["role"] == "invoice"
        assert len(calls) == 2
        # The desktop import also schedules remote enhancement outside the HTTP handler.
        imported = api.upload("order.png", PNG + "\n订单详情\n".encode())
        assert imported.status == 201
        from time import monotonic, sleep
        until = monotonic() + 4
        while record(imported.json()["sha256"])["amount_cents"] is None and monotonic() < until:
            sleep(.02)
        enhanced = record(imported.json()["sha256"])
        assert len(calls) == 3 and enhanced["amount_cents"] == 2100
        assert enhanced["role"] == "detail" and enhanced["role_source"] is None
        assert enhanced["role_review_required"] is False


@pytest.mark.skipif(os.name != "nt", reason="Win32 消息泵")
def test_desktop_native_window_lifetime_and_service_shutdown(tmp_path, monkeypatch):
    from http.client import HTTPConnection
    from desktop import app as desktop
    from desktop.tray import NIM_ADD, NIM_DELETE, WM_CLOSE, WM_REOPEN
    from backend.infra.settings import SettingsStore

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    SettingsStore(tmp_path).update({"desktop": {"port": port}})
    operations, opens, errors = [], [], []
    original_run = desktop.Tray.run

    def pump(tray):
        # Run the real hidden HWND and message pump. Stub only Explorer and the
        # interactive browser, so this test never flashes a window or tray icon.
        tray.notify = lambda operation, _: operations.append(operation) or True
        def browser_returned(url):
            opens.append(url)
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                    conn.request("GET", "/api/expenses")
                    assert conn.getresponse().status == 200
                tray.post(tray.hwnd, WM_REOPEN if len(opens) == 1 else WM_CLOSE, 0, 0)
            except BaseException as exc:
                errors.append(exc)
                tray.post(tray.hwnd, WM_CLOSE, 0, 0)
        monkeypatch.setattr(desktop, "open_window", browser_returned)
        original_run(tray)
    monkeypatch.setattr(desktop.Tray, "run", pump)
    desktop.run(tmp_path)
    assert not errors and opens == [f"http://127.0.0.1:{port}/"] * 2
    assert operations == [NIM_ADD, NIM_DELETE]
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize("break_staging", [False, True])
def test_initialize_recovers_after_restore_process_dies(tmp_path, break_staging):
    import subprocess
    import sys
    from backend.core.models import ExpenseFields
    from backend.infra.backup import create_backup
    from backend.infra.service import Service

    live = tmp_path / "live"
    incoming = tmp_path / "incoming"
    for root in (live, incoming):
        app = Service(root, None, None)
        app.initialize()
        app.create(ExpenseFields(title=root.name, claim_amount_cents=2600))
        app.import_file(root.name.encode(), root.name + ".bin")
    archive = create_backup(incoming)
    child = """
import os, sys
from pathlib import Path
from backend.infra.backup import restore_backup
target = Path(sys.argv[2])
rename = os.rename
def interrupt(src, dest):
    rename(src, dest)
    if src == target:
        os._exit(73)
os.rename = interrupt
restore_backup(sys.argv[1], target)
"""
    stopped = subprocess.run([sys.executable, "-c", child, str(archive), str(live)], timeout=15)
    assert stopped.returncode == 73 and not live.exists()
    marker = live.with_name(".live.restore.json")
    stage = tmp_path / json.loads(marker.read_bytes())["staging"]
    if break_staging:
        next((stage / "originals").glob("*/*")).write_bytes(b"incomplete")
    restarted = Service(live, None, None)
    restarted.initialize()
    expected = "live" if break_staging else "incoming"
    assert [item["title"] for item in restarted.items()] == [expected]
    assert restarted.store.original(sha256(expected.encode()).hexdigest()) == expected.encode()
    assert not marker.exists()
    with closing(sqlite3.connect(live / DATABASE)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_legacy_http_can_be_repaired_but_never_sends(server, tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    old = "http://vision.example.com/v1"
    settings = {"llm": {"enabled": True, "base_url": old, "model": "vision", "api_key": SECRET}}
    (root / "settings.json").write_text(json.dumps(settings))
    seen = []
    with server(llm_transport=lambda *args: seen.append("sent"), autostart_registry=Registry()) as api:
        response = api.request("GET", "/api/settings")
        assert response.status == 200 and SECRET.encode() not in response.data
        assert response.json()["llm"]["base_url"] == old
        for method, path, body in [("PATCH", "/api/settings", {"llm": {"base_url": old}}),
                                   ("POST", "/api/settings/llm/test", {"base_url": old}),
                                   ("POST", "/api/settings/llm/test", {})]:
            reply = api.request(method, path, body=body)
            assert reply.status == 422 and "HTTPS" in reply.json()["detail"]
        token = pair(api)["token"]
        assert capture(api, "http-denied", PNG + b"proof", token=token, name="order.png", role_hint="detail").status == 201
        receipt = wait_done(api, "http-denied", expected="failed")
        assert "HTTPS" in receipt["job_error"] and not seen
        repaired = api.request("PATCH", "/api/settings", body={"llm": {"base_url": old.replace("http:", "https:")}})
        assert repaired.status == 200 and not repaired.json()["llm"]["has_api_key"]


@pytest.mark.parametrize("review", ["payment", "verified"])
def test_manual_review_during_ocr_prevents_disclosure(server, review):
    entered, release = Event(), Event()
    calls = []
    class PausedOCR:
        def recognize(self, path):
            entered.set()
            assert release.wait(5)
            return "订单详情"
    with server(ocr=PausedOCR(), llm_transport=lambda *args: calls.append(True), autostart_registry=Registry()) as api:
        config = {"base_url": "https://vision.example.com/v1", "model": "vision", "enabled": True}
        assert api.request("PATCH", "/api/settings", body={"llm": config}).status == 200
        token = pair(api)["token"]
        try:
            receipt = capture(api, "race", PNG + b"race", name="order.png", token=token, role_hint="detail")
            assert receipt.status == 201 and entered.wait(3)
            file = "/api/files/" + receipt.json()["sha256"]
            if review == "verified":
                assert api.request("PATCH", file + "/invoice", body={"invoice_no": "0" * 20, "amount_cents": 100}).status == 200
            else:
                assert api.request("PATCH", file + "/role", body={"role": "payment"}).status == 200
        finally:
            release.set()
        wait_done(api, "race")
        assert not calls
        saved = api.request("GET", file).json()
        assert saved["role"] == ("invoice" if review == "verified" else "payment")


@pytest.mark.parametrize("change", ["payment", "verified", "privacy", "endpoint"])
def test_final_vision_authorization_after_encoding(server, monkeypatch, change):
    ready, resume = Event(), Event()
    prepared, sent = [], []
    make_request = llm_vision.Request

    def pause_after_encoding(*args, **kwargs):
        request = make_request(*args, **kwargs)
        prepared.append(request)
        ready.set()
        if not resume.wait(5):
            raise TimeoutError("request preparation timed out")
        return request

    def unexpected_send(*args, **kwargs):
        sent.append(True)
        raise OSError("unexpected send")

    monkeypatch.setattr(llm_vision, "Request", pause_after_encoding)
    # Exercise both the injected transport boundary and the native HTTPS connect path.
    monkeypatch.setattr(llm_vision, "_connect_public", unexpected_send)
    options = {} if change in {"verified", "privacy"} else {"llm_transport": unexpected_send}
    with server(autostart_registry=Registry(), **options) as api:
        config = {"enabled": True, "base_url": "https://vision.example.com/v1", "model": "vision"}
        assert api.request("PATCH", "/api/settings", body={"llm": config}).status == 200
        token = pair(api)["token"]
        image = PNG + b"before-dispatch"
        try:
            receipt = capture(api, "final-check", image, name="order.png", token=token, role_hint="detail")
            assert receipt.status == 201 and ready.wait(3)
            file = "/api/files/" + receipt.json()["sha256"]
            payload = json.loads(prepared[0].data)
            url = payload["messages"][1]["content"][0]["image_url"]["url"]
            header, encoded = url.split(",", 1)
            assert header == "data:image/png;base64" and b64decode(encoded, validate=True) == image
            if change == "payment":
                edited = api.request("PATCH", file + "/role", body={"role": "payment"})
            elif change == "verified":
                edited = api.request("PATCH", file + "/invoice", body={"invoice_no": "0" * 20, "amount_cents": 100})
            else:
                update = {"send_detail_images": False} if change == "privacy" else {"base_url": "https://new.example.com/v1"}
                edited = api.request("PATCH", "/api/settings", body={"llm": update})
            assert edited.status == 200, edited.data
        finally:
            resume.set()
        wait_done(api, "final-check")
        saved = api.request("GET", file).json()
        assert sent == [] and not saved["llm_error"]
        if change == "payment":
            assert saved["manual_role"] and saved["role"] == "payment"
        elif change == "verified":
            assert saved["manually_verified"] and saved["invoice"]["amount_cents"] == 100
        else:
            settings = api.request("GET", "/api/settings").json()["llm"]
            assert settings.items() >= update.items()


def test_zip_budgets_and_future_schema(server, tmp_path, monkeypatch):
    from backend.infra import backup
    from backend.api import access
    with server(autostart_registry=Registry()) as api:
        api.add("sample.bin", b"receipt")
        response = api.request("POST", "/api/backup/export")
        assert response.status == 200
        archive = response.data
        for limit in ("MAX_ARCHIVE", "MAX_MEMBER", "MAX_EXPANDED", "MAX_MEMBERS", "MAX_DIRECTORY", "MAX_MANIFEST"):
            with monkeypatch.context() as patch:
                patch.setattr(backup, limit, 1)
                assert not verify_backup(archive)["ok"], limit
        with monkeypatch.context() as patch:
            patch.setattr(access, "MAX_ARCHIVE", 64)
            oversized = multipart(api, "/api/backup/verify", [("file", "budget.zip", bytes(130 * 1024))], {}, {})
            assert oversized.status == 413
        def future_manifest(entries):
            manifest = json.loads(entries[MANIFEST])
            manifest["schema_version"] = backup.SCHEMA_VERSION + 1
            entries[MANIFEST] = json.dumps(manifest).encode()
        def future_db(entries):
            location = tmp_path / "future.sqlite3"
            location.write_bytes(entries[DATABASE])
            with closing(sqlite3.connect(location)) as db:
                db.execute(f"PRAGMA user_version={backup.SCHEMA_VERSION + 1}")
            entries[DATABASE] = location.read_bytes()
            manifest = json.loads(entries[MANIFEST])
            manifest["sqlite_sha256"] = sha256(entries[DATABASE]).hexdigest()
            entries[MANIFEST] = json.dumps(manifest).encode()
        for edit in (future_manifest, future_db):
            report = verify_backup(rewrite(archive, edit))
            assert not report["ok"] and "最高支持" in report["errors"][0]

        from concurrent.futures import ThreadPoolExecutor
        from backend.api import routes
        entered, release = Event(), Event()
        check = routes.verify_backup
        def paused(stream):
            entered.set()
            assert release.wait(4)
            return check(stream)
        monkeypatch.setattr(routes, "verify_backup", paused)
        def upload():
            return multipart(api, "/api/backup/verify", [("file", "backup.zip", archive)], {}, {})
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(upload)
            try:
                assert entered.wait(3)
                assert upload().status == 429
            finally:
                release.set()
            assert first.result().json()["ok"]


@pytest.mark.skipif(os.name != "nt", reason="Win32 图标所有权")
def test_window_icon_timeout_and_replacement(tmp_path, monkeypatch):
    from desktop import app as desktop
    handles = iter([11, 12, 13, 14])
    destroyed = []
    sends = []
    def bind(dll, name, *_):
        if name == "LoadImageW":
            return lambda *args: next(handles)
        if name == "DestroyIcon":
            return destroyed.append
        if name == "IsWindow":
            return lambda hwnd: True
        assert name == "SendMessageTimeoutW"
        def send(hwnd, msg, slot, handle, flags, timeout, result):
            assert timeout <= 250
            sends.append(handle)
            return handle != 13 or sends.count(13) > 1
        return send
    monkeypatch.setattr(desktop, "bind", bind)
    monkeypatch.setattr(desktop, "_owned_icons", {})
    from threading import Event
    monkeypatch.setattr(desktop, "_icon_stop", Event())
    a, b = tmp_path/"a.ico", tmp_path/"b.ico"
    a.touch()
    b.touch()
    desktop._set_window_icon(1, a)
    desktop._set_window_icon(1, b)
    assert destroyed == [12]
    desktop._set_window_icon(1, b)
    desktop._close_icons()
    assert sorted(destroyed) == [11, 12, 13, 14]


@pytest.mark.skipif(os.name != "nt", reason="Win32 图标所有权")
def test_close_icons_retains_every_handle_possibly_used_by_a_live_slot(monkeypatch):
    from threading import Event
    from desktop import app as desktop

    destroyed = []
    live = {1}
    monkeypatch.setattr(desktop, "_icon_stop", Event())
    monkeypatch.setattr(desktop, "_owned_icons", {
        (1, desktop.ICON_BIG): {"old": 11, "replacement": 12},
        (1, desktop.ICON_SMALL): {"shared": 11, "small": 13},
        (2, desktop.ICON_BIG): {"gone": 14},
    })
    monkeypatch.setattr(desktop, "bind", lambda dll, name, *_: {
        "IsWindow": live.__contains__, "DestroyIcon": destroyed.append}[name])
    monkeypatch.setattr(desktop, "_send_icon", lambda user, hwnd, slot, handle: slot == desktop.ICON_SMALL)
    desktop._close_icons()
    assert sorted(destroyed) == [13, 14]
    assert desktop._owned_icons == {(1, desktop.ICON_BIG): {"old": 11, "replacement": 12}}
    live.clear()
    desktop._close_icons()
    desktop._close_icons()
    assert sorted(destroyed) == [11, 12, 13, 14]
