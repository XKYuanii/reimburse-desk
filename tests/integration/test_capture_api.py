import json
import sqlite3
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from threading import Event
from uuid import uuid4

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject


REMOTE = {"X-Forwarded-For": "192.0.2.12", "Host": "reimburse.example.test"}


def pair(api):
    reply = api.request("POST", "/api/devices", body={"name": "测试 iPhone"})
    assert reply.status == 201, reply.data
    assert reply.headers["cache-control"] == "no-store"
    return reply.json()


def capture(api, cid, data, *, token=None, name="原件.png", companion=None, headers=None, **fields):
    files = [("file", name, data)]
    if companion is not None:
        files.append(("ocr_image", "ocr.png", companion))
    auth = {"X-Device-Token": token} if token else {}
    return multipart(api, "/api/capture", files, {"capture_id": cid, **fields}, {**auth, **(headers or {})})


def multipart(api, path, files, fields, headers):
    boundary = uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    for key, filename, blob in files:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
                     'Content-Type: application/octet-stream\r\n\r\n'.encode() + blob + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return api.request("POST", path, raw=b"".join(parts),
                       headers={**headers, "Content-Type": f"multipart/form-data; boundary={boundary}"})


def wait_done(api, cid, expected="done"):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        reply = api.request("GET", "/api/captures/" + cid)
        assert reply.status == 200, reply.data
        receipt = reply.json()
        if receipt["job_status"] not in ("queued", "running"):
            assert receipt["job_status"] == expected, receipt
            return receipt
        time.sleep(0.02)
    pytest.fail(f"worker did not finish {cid}")


def test_pairing_and_mobile_workspace_access(server):
    with server(start_worker=False) as api:
        device = pair(api)
        token = device["token"]
        auth = {**REMOTE, "Authorization": "Bearer " + token}
        for method, path in [("GET", "/api/devices"), ("POST", "/api/devices"),
                             ("DELETE", "/api/devices/" + device["device"]["device_id"])]:
            assert api.request(method, path, headers=auth).status == 403
        assert api.request("GET", "/api/devices", headers={"Host": "reimburse.example.test"}).status == 403
        assert capture(api, "a", b"one").status == 401
        assert capture(api, "a", b"one", token="incorrect").status == 401
        accepted = capture(api, "a", b"one", headers=auth, group_mode="new")
        assert accepted.status == 201, accepted.data
        target = "/api/expenses/" + accepted.json()["expense_id"]
        for path in ["/api/captures", "/api/captures/a", "/api/expenses", target, "/api/files", "/api/export"]:
            assert api.request("GET", path, headers=REMOTE).status == 401
            assert api.request("GET", path, headers=auth).status == 200
        assert api.request("PATCH", target, body={"reason": "客户现场"}, headers=dict(auth)).status == 200
        assert api.request("DELETE", "/api/devices/" + device["device"]["device_id"]).status == 200
        assert capture(api, "a", b"one", headers=auth).status == 401
        assert capture(api, "b", b"two", token=token).status == 401
        assert api.request("GET", "/api/expenses", headers=auth).status == 401
        assert len(api.request("GET", "/api/captures").json()) == 1


def test_devices_reports_mdns_and_accepts_preexisting_credentials(server, monkeypatch):
    from backend.infra.mdns import MdnsResponder

    ip = "192.168.1.42"
    host = "reimburse-desktop.local"
    monkeypatch.setattr("backend.infra.mdns.mdns_hostname", lambda: host)
    starts, stops = [], []
    def start(responder):
        responder.ip = ip
        starts.append(responder)
    monkeypatch.setattr(MdnsResponder, "start", start)
    monkeypatch.setattr(MdnsResponder, "stop", lambda responder: stops.append(responder))
    monkeypatch.setattr("backend.infra.service.Service.lan_addresses", staticmethod(lambda: [ip]))
    for config in [dict(listen_lan=False, start_mdns=True), dict(listen_lan=True, start_mdns=False)]:
        with server(start_worker=False, **config) as api:
            state = api.request("GET", "/api/devices").json()
            assert (state["mdns_active"], state["mdns_host"], state["mdns_ip"]) == (False, None, None)
    assert starts == stops == []
    with server(start_worker=False) as api:
        existing = pair(api)
    with server(listen_lan=True, start_worker=False) as api:
        state = api.request("GET", "/api/devices").json()
        assert (state["mdns_active"], state["mdns_host"], state["mdns_ip"]) == (True, host, ip)
        assert state["lan_ips"] == [ip] and state["devices"] == [existing["device"]]
        for address in [ip, host]:
            assert api.request("GET", "/api/session",
                               headers={"Host": address, "X-Device-Token": existing["token"]}).status == 204
    assert len(starts) == 1 and stops == starts


def test_delete_revoked_devices_preserves_capture_history(server, tmp_path):
    with server(start_worker=False) as api:
        active, single, batch, extra = (pair(api) for _ in range(4))
        def path(entry):
            return "/api/devices/" + entry["device"]["device_id"]

        receipts = {}
        for label, entry in [("active", active), ("single", single), ("batch", batch)]:
            reply = capture(api, label, label.encode(), token=entry["token"], group_mode="new")
            assert reply.status == 201
            receipts[label] = reply.json()
            assert api.request("POST", path(entry) + "/pairing-code").status == 200
        expenses = api.request("GET", "/api/expenses").json()
        assert api.request("DELETE", path(single) + "/record").status == 409
        for entry in (single, batch, extra):
            assert api.request("DELETE", path(entry)).json()["revoked_at"]

        clear = "/api/devices/revoked"
        remote = {**REMOTE, "X-Device-Token": active["token"]}
        for endpoint in (path(single) + "/record", clear):
            assert api.request("DELETE", endpoint, headers=remote).status == 403
        assert api.request("DELETE", path(single) + "/record").json() == {"deleted": 1}
        assert api.request("DELETE", path(single) + "/record").status == 404
        assert api.request("DELETE", clear).json() == {"deleted": 2}
        assert api.request("DELETE", clear).json() == {"deleted": 0}
        active_id = active["device"]["device_id"]
        assert [d["device_id"] for d in api.request("GET", "/api/devices").json()["devices"]] == [active_id]
        assert api.request("GET", "/api/session", headers=remote).status == 204

        assert api.request("GET", "/api/expenses").json() == expenses
        for label, receipt in receipts.items():
            assert api.request("GET", "/api/captures/" + label).json() == receipt
            digest = receipt["sha256"]
            assert (tmp_path / "data/originals" / digest[:2] / digest).read_bytes() == label.encode()
        with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db:
            assert dict(db.execute("SELECT capture_id, device_id FROM captures")) == {
                "active": active_id, "single": None, "batch": None}
            assert db.execute("SELECT device_id FROM pairing_codes").fetchall() == [(active_id,)]


def test_revoke_during_upload_before_commit(server, monkeypatch):
    from backend.infra import service
    started, release = Event(), Event()
    verify = service.verify_capture_integrity

    def slow_verify(*args):
        started.set()
        assert release.wait(5)
        return verify(*args)

    monkeypatch.setattr(service, "verify_capture_integrity", slow_verify)
    with server(start_worker=False) as api, ThreadPoolExecutor(1) as pool:
        device = pair(api)
        reply = pool.submit(capture, api, "inflight", b"original", token=device["token"], group_mode="new")
        try:
            assert started.wait(3)
            assert api.request("DELETE", "/api/devices/" + device["device"]["device_id"]).status == 200
        finally:
            release.set()
        assert reply.result().status == 401
        assert api.request("GET", "/api/expenses").json() == []


def test_offline_queue_survives_lost_receipt_and_concurrent_replay(server, tmp_path):
    # The phone has saved all three files before the service is started.
    pending = tmp_path / "phone"
    pending.mkdir()
    originals = {"first": b"one\0\xff", "second": b"two\r\n", "third": b"three\0"}
    for cid, blob in originals.items():
        (pending / cid).write_bytes(blob)
    with server(start_worker=False) as api:
        token = pair(api)["token"]

        def send(cid, **group):
            blob = (pending / cid).read_bytes()
            return capture(api, cid, blob, token=token, expected_sha256=sha256(blob).hexdigest(),
                           expected_size=len(blob), **group)

        # The first response is lost to the phone before it can dequeue.
        first = send("first", group_mode="new")
        assert first.status == 201
        with ThreadPoolExecutor(3) as pool:
            replies = list(pool.map(lambda _: send("first", group_mode="new"), range(3)))
        for reply in replies:
            assert reply.status == 200
            assert reply.json() == first.json() | {"deduplicated": True}
        item_id = replies[0].json()["expense_id"]
        (pending / "first").unlink()
        with ThreadPoolExecutor(2) as pool:
            raced = list(pool.map(lambda _: send("second", group_mode="recent"), range(2)))
        assert sorted(r.status for r in raced) == [200, 201]
        assert all(r.json()["expense_id"] == item_id for r in raced)
        (pending / "second").unlink()
        assert send("third", group_mode="expense", expense_id="missing").status == 404
        last = send("third", group_mode="expense", expense_id=item_id)
        assert last.status == 201 and last.json()["expense_id"] == item_id
        (pending / "third").unlink()
        assert capture(api, "first", b"different", token=token, group_mode="new").status == 409
        (expense,) = api.request("GET", "/api/expenses").json()
        assert {link["sha256"] for link in expense["attachments"]} == {sha256(b).hexdigest() for b in originals.values()}
        assert {r["capture_id"] for r in api.request("GET", "/api/captures").json()} == set(originals)
    assert not list(pending.iterdir())
    blobs = (tmp_path / "data" / "originals").glob("*/*")
    assert {p.name: p.read_bytes() for p in blobs} == {sha256(b).hexdigest(): b for b in originals.values()}
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM recognition_jobs").fetchone()[0] == 3


def test_validation_rolls_back_before_receipt_and_grouping(server, tmp_path):
    with server(start_worker=False) as api:
        token = pair(api)["token"]
        for invalid in [{"expected_size": 4}, {"expected_sha256": "0" * 64},
                        {"expected_sha256": "错误"}, {"companion": b"not png"}]:
            assert capture(api, "same", b"abc", token=token, group_mode="new", **invalid).status == 422
        assert api.request("GET", "/api/captures").json() == []
        assert api.request("GET", "/api/files").json() == []
        assert api.request("GET", "/api/expenses").json() == []
        assert not list((tmp_path / "data/originals").glob("*/*"))
        draft = capture(api, "same", b"abc", token=token, group_mode="recent", reason="现场验收")
        assert draft.status == 201
        duplicate = capture(api, "another", b"abc", token=token, group_mode="none")
        assert duplicate.status == 201 and duplicate.json()["file_reused"] and duplicate.json()["expense_id"] is None
        (item,) = api.request("GET", "/api/expenses").json()
        assert item["id"] == draft.json()["expense_id"] and item["reason"] == "现场验收"


def test_slow_worker_allows_receipts_and_manual_writes(server, number):
    started, release = Event(), Event()

    class BlockingOCR:
        def recognize(self, path):
            started.set()
            if not release.wait(5):
                raise RuntimeError("test did not release OCR")
            return "支付成功\n实付金额 70.00"

    with server(ocr=BlockingOCR()) as api:
        token = pair(api)["token"]
        try:
            first = capture(api, "verify", b"a", token=token)
            assert first.status == 201 and first.json()["job_status"] == "queued"
            assert started.wait(3)
            second = capture(api, "role", b"b", token=token)
            assert second.status == 201 and second.json()["job_status"] == "queued"
            f1 = "/api/files/" + first.json()["sha256"]
            f2 = "/api/files/" + second.json()["sha256"]
            manual = api.request("PATCH", f1 + "/invoice", body={"invoice_no": number, "amount_cents": 9021})
            assert manual.status == 200
            assert api.request("PATCH", f2 + "/role", body={"role": "other"}).status == 200
            assert api.request("GET", "/api/captures/verify").json()["job_status"] == "running"
        finally:
            release.set()
        wait_done(api, "verify")
        wait_done(api, "role")
        assert api.request("GET", f1).json() == manual.json()
        reviewed = api.request("GET", f2).json()
        assert reviewed["role"] == "other" and reviewed["amount_cents"] == 7000
        replay = capture(api, "verify", b"a", token=token, group_mode="new")
        assert replay.status == 200 and replay.json() == first.json() | {"deduplicated": True}


def test_role_change_during_first_ocr_retains_capture_companion(server):
    started, release = Event(), Event()
    png = long_png()

    class BlockingOCR:
        def recognize(self, path):
            assert path.read_bytes() == png
            started.set()
            assert release.wait(5)
            return "支付成功\n实付金额 70.00"

    with server(ocr=BlockingOCR()) as api:
        reply = capture(api, "in-flight", b"\0\0\0\x18ftypmif1\0\0\0\0heicmif1",
                        name="原件.heic", companion=png, token=pair(api)["token"])
        assert reply.status == 201
        path = "/api/files/" + reply.json()["sha256"]
        try:
            assert started.wait(3)
            assert api.request("PATCH", path + "/role", body={"role": "other"}).status == 200
        finally:
            release.set()
        wait_done(api, "in-flight")
        saved = api.request("GET", path).json()
        assert saved["manual_role"] and saved["role_version"] == 1
        assert (saved["role"], saved["status"], saved["amount_cents"]) == ("other", "parsed", 7000)


def test_original_write_failure_can_retry_without_orphaned_job(server, tmp_path, monkeypatch):
    from backend.infra.filestore import FileStore

    original_put = FileStore.put

    def unavailable(store, area, content):
        if area == store.originals:
            raise OSError("simulated disk full")
        return original_put(store, area, content)

    with server(start_worker=False) as api:
        token = pair(api)["token"]
        def send():
            return capture(api, "disk-retry", b"heic", name="材料.heic", token=token,
                           companion=long_png(), group_mode="new")
        with monkeypatch.context() as m:
            m.setattr(FileStore, "put", unavailable)
            assert send().status == 500
        assert not list((tmp_path / "data/ocr_staging").glob("*/*"))
        assert api.request("GET", "/api/expenses").json() == []
        assert api.request("GET", "/api/captures/disk-retry").status == 404
        assert send().status == 201
        assert len(api.request("GET", "/api/expenses").json()) == 1


def long_png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 6000, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(9 * 6000))) + chunk(b"IEND", b""))


def test_recover_running_heic_jobs_and_retire_shared_png(server, tmp_path):
    heic = b"\0\0\0\x18ftypmif1\0\0\0\0heicmif1"
    png = long_png()
    data_root = tmp_path / "data"
    staged = data_root / "ocr_staging" / sha256(png).hexdigest()[:2] / sha256(png).hexdigest()
    observed = []

    class SidecarOCR:
        def recognize(self, path):
            observed.append((path, path.read_bytes()))
            return "订单详情\n实付金额 38.00"

    with server(start_worker=False) as api:
        token = pair(api)["token"]
        originals = [heic + bytes([i]) for i in range(3)]
        for i, original in enumerate(originals):
            reply = capture(api, f"heic-{i}", original, token=token, name="手机截图.bin",
                            companion=png if i < 2 else None)
            assert reply.status == 201 and reply.json()["format"] == "heic"
        assert staged.read_bytes() == png
    with closing(sqlite3.connect(data_root / "reimburse.sqlite3")) as db, db:
        db.execute("UPDATE recognition_jobs SET status='running', attempts=1 WHERE capture_id='heic-0'")
    with server(start_worker=False) as api:
        assert api.request("GET", "/api/captures/heic-0").json()["job_status"] == "queued"
        assert staged.is_file()
    with server(ocr=SidecarOCR()) as api:
        for i, original in enumerate(originals):
            receipt = wait_done(api, f"heic-{i}")
            digest = sha256(original).hexdigest()
            assert receipt["sha256"] == digest
            assert (data_root / "originals" / digest[:2] / digest).read_bytes() == original
            record = api.request("GET", "/api/files/" + digest).json()
            assert (record["role"], record["amount_cents"]) == (("detail", 3800) if i < 2 else ("other", None))
    assert observed == [(staged, png), (staged, png)]
    assert not list((data_root / "ocr_staging").glob("*/*"))


@pytest.mark.parametrize("fmt", ["heic", "heif"])
def test_heif_title_reprocess_requires_png_and_preserves_payment(server, tmp_path, fmt):
    png = long_png()
    reads = iter(["账单详情\n实付金额 38.00", "账单详情\n实付金额 55.00\n商品名称：六角扳手"])

    class SidecarOCR:
        def recognize(self, path):
            assert path.read_bytes() == png
            return next(reads)

    with server(ocr=SidecarOCR()) as api:
        token = pair(api)["token"]
        auth = {**REMOTE, "X-Device-Token": token}
        receipt = capture(api, "old", b"\0\0\0\x10ftypheic\0\0\0\0", token=token, name="旧材料." + fmt, companion=png)
        assert receipt.status == 201 and receipt.json()["format"] == fmt
        digest = wait_done(api, "old")["sha256"]
        path = "/api/files/" + digest
        endpoint = path + "/reprocess?title_only=true"
        rejected = api.request("POST", endpoint, headers=auth)
        assert rejected.status == 422 and "手机采集页补传识别 PNG" in rejected.json()["detail"]
        with closing(sqlite3.connect(tmp_path / "data" / "reimburse.sqlite3")) as db, db:
            assert db.execute("SELECT count(*) FROM recognition_jobs WHERE sha256=?", (digest,)).fetchone() == (1,)
            # A job queued by an older version must also surface the missing sidecar.
            db.execute("""INSERT INTO recognition_jobs (sha256, title_only, status, created_at, updated_at)
                          SELECT sha256, 1, 'queued', created_at, updated_at FROM recognition_jobs WHERE sha256=?""", (digest,))
        assert "补传识别 PNG" in wait_done(api, "old", "failed")["job_error"]
        before = api.request("GET", path).json()
        assert before["item_title"] is None and before["paid_amount_cents"] == 3800
        assert multipart(api, endpoint, [("ocr_image", "补传.png", png)], {}, auth).status == 202
        wait_done(api, "old")
        after = api.request("GET", path).json()
        assert (after["item_title"], after["paid_amount_cents"]) == ("六角扳手", 3800)


def test_whole_page_order_with_invoice_link(server, pdf, number):
    data = pdf(["订单详情", "订单编号 " + number, "实付金额 27.80", "查看电子发票", "发票号码：" + number], size=(430, 3600))
    with server() as api:
        reply = capture(api, "full-page", data, name="整页.pdf", token=pair(api)["token"])
        assert reply.status == 201
        wait_done(api, "full-page")
        record = api.request("GET", "/api/files/" + reply.json()["sha256"]).json()
        assert (record["format"], record["role"], record["amount_cents"], record["invoice"]) == ("pdf", "detail", 2780, None)
        assert api.request("GET", "/api/invoices").json() == []


def scan_pdf(with_image=True, *, heights=(16,)):
    writer = PdfWriter()
    for height in heights:
        page = writer.add_blank_page(300, 480)
        if not with_image:
            continue
        scan = DecodedStreamObject()
        scan.set_data(bytes(i % 256 for i in range(8 * height)))
        scan = scan.flate_encode()
        for key, value in {"/Type": "/XObject", "/Subtype": "/Image", "/ColorSpace": "/DeviceGray"}.items():
            scan[NameObject(key)] = NameObject(value)
        for key, value in {"/Width": 8, "/Height": height, "/BitsPerComponent": 8}.items():
            scan[NameObject(key)] = NumberObject(value)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject({
            NameObject("/Scan"): writer._add_object(scan)})})
        content = DecodedStreamObject()
        content.set_data(b"q 300 0 0 480 0 0 cm /Scan Do Q")
        page[NameObject("/Contents")] = writer._add_object(content)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def test_paginated_billing_index_for_text_and_scanned_pdfs(server, paginated_billing_case):
    text_pdf, page_texts, expected = paginated_billing_case
    _, expected_amount, expected_number = expected
    # Distinct embedded image sizes let the fake OCR identify each page from its pixels.
    heights = (8, 16)
    text_by_height = dict(zip(heights, page_texts, strict=True))
    recognized = []

    class PageOCR:
        def recognize(self, path):
            height, = struct.unpack(">I", path.read_bytes()[20:24])
            recognized.append(height)
            return text_by_height[height]

    scanned_pdf = scan_pdf(heights=heights)
    assert [page.extract_text() for page in PdfReader(BytesIO(scanned_pdf)).pages] == ["", ""]
    with server(ocr=PageOCR()) as api:
        token = pair(api)["token"]
        digests = []
        for cid, data in (("text", text_pdf), ("scan", scanned_pdf)):
            reply = capture(api, cid, data, name=cid + ".pdf", token=token)
            assert reply.status == 201, reply.data
            receipt = wait_done(api, cid)
            digest = receipt["sha256"]
            digests.append(digest)
            record = api.request("GET", "/api/files/" + digest).json()
            invoice_no = record["invoice"]["invoice_no"] if record["invoice"] else None
            assert (record["role"], record["amount_cents"], invoice_no) == expected
            bills = api.request("GET", "/api/invoices").json()
            if expected_number is None:
                assert bills == []
            else:
                bill, = bills
                assert (bill["invoice_no"], bill["amount_cents"], bill["source_hashes"]) == (
                    expected_number, expected_amount, sorted(digests))
    assert recognized == list(heights)


def test_image_only_pdf_extracts_pixels_for_ocr_and_cleans_up(server, tmp_path):
    paths = []
    class ScanOCR:
        def recognize(self, path):
            paths.append(path)
            image = path.read_bytes()
            assert image.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", image[16:24]) == (8, 16)
            start = image.index(b"IDAT") + 4
            assert zlib.decompress(image[start:]) == b"".join(b"\0" + bytes(range(i, i + 8)) for i in range(0, 128, 8))
            return "订单详情\n实付金额 19.80"

    data = scan_pdf()
    assert PdfReader(BytesIO(data)).pages[0].extract_text() == ""
    with server(ocr=ScanOCR()) as api:
        reply = capture(api, "scan", data, token=pair(api)["token"], name="scan.pdf")
        assert reply.status == 201
        wait_done(api, "scan")
        src = api.request("GET", "/api/files/" + reply.json()["sha256"]).json()
        assert (src["role"], src["amount_cents"]) == ("detail", 1980)
    assert len(paths) == 1 and paths[0].is_relative_to(tmp_path) and not paths[0].exists()


def test_image_budget_stops_before_ocr(server, monkeypatch):
    monkeypatch.setattr("backend.infra.pdf_images.MAX_PIXELS", 127)
    class UnexpectedOCR:
        def recognize(self, path):
            pytest.fail("over-budget scan reached OCR")
    with server(ocr=UnexpectedOCR()) as api:
        reply = capture(api, "limit", scan_pdf(), token=pair(api)["token"], name="large.pdf")
        assert reply.status == 201
        assert "超限" in wait_done(api, "limit", "failed")["job_error"]


def test_blank_pdf_reports_failure_and_accepts_replacement_png(server):
    good = long_png()
    class RepairOCR:
        def recognize(self, path):
            if path.read_bytes() != good:
                raise RuntimeError("识别副本损坏")
            return "支付成功\n实付金额 9.50"

    with server(ocr=RepairOCR()) as api:
        token = pair(api)["token"]
        reply = capture(api, "repair", scan_pdf(False), token=token, name="blank.pdf")
        digest = reply.json()["sha256"]
        assert "无文字层" in wait_done(api, "repair", "failed")["job_error"]
        endpoint = "/api/files/" + digest + "/reprocess"
        assert api.request("POST", endpoint, headers=REMOTE).status == 401
        auth = {**REMOTE, "X-Device-Token": token}
        for png, expected in [(good[:10], "failed"), (good, "done")]:
            job = multipart(api, endpoint, [("ocr_image", "ocr.png", png)], {}, auth)
            assert job.status == 202 and job.json()["job_status"] == "queued"
            done = wait_done(api, "repair", expected)
            assert done["sha256"] == digest
            if expected == "failed":
                assert "识别副本损坏" in done["job_error"]
        assert api.request("GET", "/api/files/" + digest).json()["paid_amount_cents"] == 950
        assert len(api.request("GET", "/api/captures").json()) == 1


@pytest.mark.parametrize("unusable_text", [False, True])
def test_single_companion_cannot_confirm_multiple_pdf_pages(server, pdf, unusable_text):
    writer = PdfWriter()
    writer.append(BytesIO(scan_pdf()))
    writer.append(BytesIO(pdf(["unrelated text"]) if unusable_text else scan_pdf()))
    out = BytesIO()
    writer.write(out)

    companion = long_png()

    class CompanionOCR:
        def recognize(self, path):
            return "付款成功\n支付金额 8.00" if path.read_bytes() == companion else ""

    with server(ocr=CompanionOCR()) as api:
        receipt = capture(api, "partial", out.getvalue(), name="scan.pdf", token=pair(api)["token"], companion=companion)
        assert receipt.status == 201
        job = wait_done(api, "partial", "failed")
        record = api.request("GET", "/api/files/" + job["sha256"]).json()
        assert (record["status"], record["paid_amount_cents"], record["amount_cents"]) == ("limited", None, None)
        assert "2 页" in job["job_error"]
        assert any(f["field"] == "payment_exception" and "2 页" in f["value"] for f in record["extracted_facts"])


@pytest.mark.parametrize("with_companion", [False, True])
def test_mixed_payment_pdf_requires_scanned_page(pdf, tmp_path, with_companion):
    from backend.core.matcher import content_hash
    from backend.core.parsers.pdf_parser import parse_pdf
    from backend.infra.documents import inspect_source
    from backend.infra.filestore import FileStore

    writer = PdfWriter()
    writer.append(BytesIO(pdf(["付款成功", "支付金额 8.00"])))
    writer.append(BytesIO(scan_pdf()))
    out = BytesIO()
    writer.write(out)
    data = out.getvalue()
    partial = parse_pdf(data)
    assert (partial.status, partial.amount_cents, partial.paid_amount_cents) == ("limited", None, None)
    assert "第 2 页识别未完整覆盖" in partial.ocr_error

    companion = None
    if with_companion:
        companion = tmp_path / "companion.png"
        companion.write_bytes(long_png())

    class ScanOCR:
        def recognize(self, path):
            assert struct.unpack(">II", path.read_bytes()[16:24]) == (8, 16)
            return "付款成功\n支付金额 9.00"

    record = inspect_source(data, "mixed.pdf", content_hash(data), FileStore(tmp_path), ScanOCR(), "pdf",
                            ocr_image_path=companion)
    amounts = [(f["page"], f["value"]) for f in record.extracted_facts if f["field"] == "paid_amount_cents"]
    assert amounts == [(1, 800), (2, 900)]
    assert record.paid_amount_cents is None and record.valid_paid_amount is None
    assert "多页支付需拆分核对" in record.payment_exceptions


def test_pairing_code_is_local_to_issue_expires_and_exchanges_atomically(server, tmp_path):
    with server(start_worker=False) as api:
        entry = pair(api)
        device = "/api/devices/" + entry["device"]["device_id"]
        issue = device + "/pairing-code"
        assert api.request("POST", issue, headers=REMOTE).status == 403
        def redeem(code):
            return api.request("POST", "/api/devices/exchange", body={"code": code}, headers=dict(REMOTE))
        expired = api.request("POST", issue).json()["code"]
        with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
            db.execute("UPDATE pairing_codes SET expires_at=0")
        assert redeem(expired).status == 401
        active = api.request("POST", issue).json()
        assert time.time() < active["expires_at"] <= time.time() + 301
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(redeem, [active["code"]] * 2))
        assert sorted(r.status for r in results) == [200, 401]
        token = next(r.json()["token"] for r in results if r.status == 200)
        for credential in [token, entry["token"]]:
            assert api.request("GET", "/api/captures", headers={**REMOTE, "X-Device-Token": credential}).status == 200
        last = api.request("POST", issue).json()["code"]
        assert api.request("DELETE", device).status == 200
        assert redeem(last).status == 401
        assert api.request("GET", "/api/captures", headers={**REMOTE, "X-Device-Token": token}).status == 401


def test_numeric_pairing_and_permanent_credentials(server, tmp_path, monkeypatch):
    monkeypatch.setattr("backend.infra.service.secrets.randbelow", lambda _: 4217)
    with server(start_worker=False) as api:
        entry = pair(api)
        device = "/api/devices/" + entry["device"]["device_id"]
        issue = device + "/pairing-code"
        assert api.request("POST", issue + "?numeric=true", headers=REMOTE).status == 403
        short = api.request("POST", issue + "?numeric=true").json()
        assert short["code"] == "004217" and time.time() < short["expires_at"] <= time.time() + 600
        link = api.request("POST", issue).json()["code"]

        def redeem(code):
            return api.request("POST", "/api/devices/exchange", body={"code": code}, headers=dict(REMOTE))

        assert api.request("GET", "/api/session", headers=REMOTE).status == 401
        browser = redeem(" 004 217 ").json()["token"]
        assert redeem(short["code"]).status == 401
        another = redeem(link).json()["token"]
        expired = api.request("POST", issue + "?numeric=true").json()["code"]
        with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
            db.execute("UPDATE pairing_codes SET expires_at=0")
        assert redeem(expired).status == 401

    with server(start_worker=False) as api:
        # Opening an old link probes the saved credential first. Neither
        # expiry nor another browser's exchange changes this authorization.
        for token in [browser, another, entry["token"]]:
            assert api.request("GET", "/api/session", headers={**REMOTE, "X-Device-Token": token}).status == 204
        assert api.request("DELETE", device).status == 200
        for token in [browser, another, entry["token"]]:
            assert api.request("GET", "/api/session", headers={**REMOTE, "X-Device-Token": token}).status == 401


def test_numeric_pairing_throttles_concurrent_wrong_guesses(server, tmp_path):
    with server(start_worker=False) as api:
        issue = "/api/devices/" + pair(api)["device"]["device_id"] + "/pairing-code?numeric=true"
        valid = api.request("POST", issue).json()["code"]
        wrong = "000000" if valid != "000000" else "111111"
        def redeem(code):
            return api.request("POST", "/api/devices/exchange", body={"code": code}, headers=dict(REMOTE)).status
        with ThreadPoolExecutor(6) as pool:
            assert sorted(pool.map(redeem, [wrong] * 6)) == [401] * 5 + [429]
        assert redeem(valid) == 429
        with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
            db.execute("UPDATE pairing_failures SET expires_at=0")
        assert redeem(valid) == 200


def test_upgrade_preserves_existing_browser_token_and_unspent_link(server, tmp_path):
    from backend.core.capture import hash_token

    with server(start_worker=False) as api:
        device_id = pair(api)["device"]["device_id"]
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
        db.execute("CREATE TABLE device_pairing(device_id TEXT PRIMARY KEY, code_hash TEXT, expires_at INTEGER, browser_hash TEXT)")
        db.execute("INSERT INTO device_pairing VALUES (?, ?, ?, ?)",
                   (device_id, hash_token("old-link"), int(time.time()) + 120, hash_token("old-browser")))
        db.execute("PRAGMA user_version=4")
    with server(start_worker=False) as api:
        response = api.request("POST", "/api/devices/exchange", body={"code": "old-link"}, headers=dict(REMOTE))
        assert response.status == 200
        for token in ["old-browser", response.json()["token"]]:
            assert api.request("GET", "/api/session", headers={**REMOTE, "X-Device-Token": token}).status == 204


def test_worker_recovers_online_after_writeback_lock(server, monkeypatch):
    from backend.infra.service import Service
    save = Service._save_source
    recover = Service.fail_writeback
    failures = []
    def fail_first_write(*args, **kwargs):
        if not failures:
            failures.append("write")
            raise sqlite3.OperationalError("write locked")
        return save(*args, **kwargs)
    def fail_first_recovery(service, failure):
        if failures == ["write"]:
            failures.append("recovery")
            raise sqlite3.OperationalError("still locked")
        return recover(service, failure)
    monkeypatch.setattr(Service, "_save_source", staticmethod(fail_first_write))
    monkeypatch.setattr(Service, "fail_writeback", fail_first_recovery)
    with server() as api:
        result = capture(api, "locked", "订单详情".encode(), token=pair(api)["token"])
        assert "write locked" in wait_done(api, "locked", "failed")["job_error"]
        assert failures == ["write", "recovery"]
        assert api.request("POST", "/api/files/" + result.json()["sha256"] + "/reprocess").status == 202
        wait_done(api, "locked")


def test_restart_collects_unindexed_original_and_detects_same_length_corruption(server, tmp_path):
    from backend.infra.filestore import FileStore

    with server(start_worker=False) as api:
        token = pair(api)["token"]
        first = capture(api, "stored", b"original", token=token)
    store = FileStore(tmp_path / "data")
    orphan = store.put(store.originals, b"index was not committed")
    indexed = store.path(store.originals, first.json()["sha256"])
    with server(start_worker=False) as api:
        assert not store.path(store.originals, orphan).exists()
        assert indexed.read_bytes() == b"original"
        indexed.write_bytes(b"damaged!")
        assert capture(api, "stored", b"original", token=token).status == 500
        assert capture(api, "new-id", b"original", token=token).status == 500
        assert api.request("GET", "/api/captures/new-id").status == 404


def test_upgrade_revisits_indexed_pdf_without_changing_manual_other(server, tmp_path, pdf, number):
    with server(start_worker=False) as api:
        token = pair(api)["token"]
        for cid in ("detected", "manual"):
            data = pdf(["电子发票", "发票号码：" + number, "价税合计 ￥12.80", "备注：见订单详情", cid])
            assert capture(api, cid, data, token=token, name="old.pdf").status == 201
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
        rows = db.execute("SELECT capture_id, s.sha256, parse_json FROM captures JOIN sources s USING(sha256)").fetchall()
        for cid, digest, raw in rows:
            record = json.loads(raw)
            record.update(role="detail", status="parsed")
            if cid == "manual":
                del record["manual_role"]
            db.execute("UPDATE sources SET role=?, parse_json=? WHERE sha256=?",
                       ("other" if cid == "manual" else "detail", json.dumps(record), digest))
        db.execute("UPDATE recognition_jobs SET status='done'")
        db.execute("PRAGMA user_version=2")
    with server() as api:
        wait_done(api, "detected")
        (bill,) = api.request("GET", "/api/invoices").json()
        assert bill["amount_cents"] == 1280 and len(bill["source_hashes"]) == 1
        manual = api.request("GET", "/api/captures/manual").json()
        assert api.request("GET", "/api/files/" + manual["sha256"]).json()["role"] == "other"


def test_upgrade_reclassifies_matching_legacy_detail_unless_explicitly_locked(server, tmp_path, pdf, number):
    with server(start_worker=False) as api:
        token = pair(api)["token"]
        digests = {}
        for cid in ("automatic", "locked"):
            data = pdf(["电子发票（普通发票）", "发票号码：" + number, "价税合计 ￥39.60", "备注：见订单详情 " + cid])
            response = capture(api, cid, data, token=token, name="历史材料.pdf")
            assert response.status == 201
            digests[cid] = response.json()["sha256"]

    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
        for cid, digest in digests.items():
            raw, = db.execute("SELECT parse_json FROM sources WHERE sha256=?", (digest,)).fetchone()
            legacy = json.loads(raw)
            legacy.update(role="detail", status="parsed")
            del legacy["manual_role"]
            if cid == "locked":
                legacy["manual_role"] = True
            db.execute("UPDATE sources SET role='detail', parse_json=? WHERE sha256=?", (json.dumps(legacy), digest))
        db.execute("UPDATE recognition_jobs SET status='done'")
        db.execute("ALTER TABLE recognition_jobs DROP COLUMN text_role_check")
        db.execute("PRAGMA user_version=3")

    with server() as api:
        wait_done(api, "automatic")
        bill, = api.request("GET", "/api/invoices").json()
        assert (bill["invoice_no"], bill["amount_cents"], bill["source_hashes"]) == (number, 3960, [digests["automatic"]])
        corrected = api.request("GET", "/api/files/" + digests["automatic"]).json()
        assert corrected["role"] == "invoice" and not corrected["manual_role"]
        locked = api.request("GET", "/api/files/" + digests["locked"]).json()
        assert locked["role"] == "detail" and locked["manual_role"]
