import base64
import json
import os
import sqlite3
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from threading import Event
from zipfile import ZipFile
from urllib.parse import unquote

from openpyxl import load_workbook
from pypdf import PdfReader
from backend.core.matcher import content_hash


def test_concurrent_import_is_idempotent_and_persistent(server, tmp_path, xml):
    data = xml()
    digest = content_hash(data)
    with server() as api:
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda n: api.upload(f"原件{n}.xml", data), range(8)))
        assert sorted(r.status for r in results) == [200] * 7 + [201]
        assert len({r.json()["original_name"] for r in results}) == 1
        sources = api.request("GET", "/api/files").json()
        assert len(sources) == 1
        assert sources[0]["sha256"] == digest
        assert api.request("PATCH", "/api/files/" + digest + "/role", body={"role": "other"}).status == 200
    with server() as api:
        assert api.upload("又一份.xml", data).json()["role"] == "other"
    blobs = [p for p in (tmp_path / "data/originals").rglob("*") if p.is_file()]
    assert len(blobs) == 1 and blobs[0].name == digest and blobs[0].read_bytes() == data
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_candidates_require_confirmation_and_keep_ties(api):
    items = [api.expense(t, 2780, expense_date="2026-11-25") for t in ("摄像头A", "摄像头B")]
    files = [api.add(f"{i}.jpg", f"支付成功 2026-11-25 实付 27.80 订单{i}".encode()) for i in range(2)]
    assert {s["sha256"] for s in api.request("GET", items[0] + "/candidates").json()} == set(files)
    assert len(api.request("GET", "/api/files/" + files[0] + "/candidates").json()) == 2
    assert all(api.request("GET", item).json()["attachments"] == [] for item in items)
    path = api.attach(items[0], files[0], 2000)
    api.attach(items[0], files[0], 2100)
    assert [a["allocation_cents"] for a in api.request("GET", items[0]).json()["attachments"]] == [2100]
    assert api.request("GET", items[0]).json()["confirmed_amount_cents"] == 2100
    assert api.request("GET", items[0] + "/candidates").json() == []
    assert api.request("DELETE", path).status == 204
    assert api.request("DELETE", path).status == 404


def test_invoice_conflict_visible_even_if_second_source_unlinked(api, xml, number):
    item = api.expense("服务", 6990)
    first = api.add("发票.xml", xml())
    second = api.add("另一份.xml", xml("69.90"))
    for digest in [first, api.add("支付.jpg", "支付成功\n实付69.90".encode()), api.add("详情.jpg", "订单详情".encode())]:
        api.attach(item, digest)
    invoice, = api.request("GET", "/api/invoices").json()
    assert invoice["conflict"] and invoice["observed_amounts"] == [6990, 7000]
    board, = api.request("GET", "/api/expenses").json()
    assert board["confirmed_amount_cents"] is None
    for suffix in ("", "?accounting=false", "?accounting=true"):
        with ZipFile(BytesIO(api.request("GET", "/api/export" + suffix).data)) as archive:
            assert "manifest.json" not in archive.namelist()
            wb = load_workbook(BytesIO(archive.read("报销清单.xlsx")))
            assert wb.sheetnames == ["报销事项"]
            assert list(wb.active.values) == [("项目", "申报金额"), ("服务（待核对）", None), ("申报合计", "待核对")]
    assert api.request("GET", item).json()["status"] == {"light": "red", "missing": [], "conflicts": [number], "materials_complete": False, "payment_confirmed": False}
    api.request("PATCH", f"/api/files/{second}/role", body={"role": "other"})
    assert api.request("GET", item).json()["status"]["light"] == "green"


def test_export_only_selected_expenses(api, xml):
    first, second, third = [api.expense(name, amount).rsplit("/", 1)[1]
                            for name, amount in [("第一笔", 7000), ("第二笔", 50), ("第三笔", 100)]]
    included = api.add("已选发票.xml", xml())
    excluded = api.add("未选材料.jpg", b"other")
    api.attach("/api/expenses/" + first, included)
    api.attach("/api/expenses/" + second, excluded)
    response = api.request("GET", f"/api/export?item_id={third}&item_id={first}&item_id={first}")
    assert response.status == 200
    disposition = unquote(response.headers["content-disposition"])
    assert 'filename="reimbursement.zip"' in disposition and "filename*=UTF-8''报销材料.zip" in disposition
    with ZipFile(BytesIO(response.data)) as archive:
        names = archive.namelist()
        assert "manifest.json" not in names
        wb = load_workbook(BytesIO(archive.read("报销清单.xlsx")))
        rows = list(wb["报销事项"].values)
        assert rows[1:] == [("第一笔（待核对）", None), ("第三笔（待核对）", None), ("申报合计", "待核对")]
        assert [content_hash(archive.read(n)) for n in names if "/" in n and not n.endswith("/")] == [included]
    assert api.request("GET", f"/api/export?item_id={first}&item_id=missing").status == 404


def test_validation_missing_and_unsupported_material(api, monkeypatch):
    assert api.upload("empty", b"").status == 422
    digest = api.add("receipt.bin", b"unknown payload")
    item = api.expense("测试", 0)
    assert api.request("GET", "/api/files/" + digest + "/preview").status == 415
    for extension in ["jpg", "jpeg", "png", "webp", "gif"]:
        image_hash = api.add("截图." + extension, ("fake-" + extension).encode())
        assert api.request("GET", "/api/files/" + image_hash + "/preview").status == 415
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOQSowEAAFtANUpwoojAAAAAElFTkSuQmCC")
    digest_png = api.add("错标.jpg", png)
    preview_path = "/api/files/" + digest_png + "/preview"
    assert api.request("GET", preview_path).status == 415
    assert api.upload("原件.png", png).json()["format"] == "png"
    preview = api.request("GET", preview_path)
    assert preview.status == 200 and preview.headers["content-type"] == "image/png"
    assert preview.headers["x-content-type-options"] == "nosniff" and preview.data == png
    assert api.request("PATCH", item, body={"claim_amount_cents": 20.1}).status == 422
    assert api.request("PATCH", item, body={"title": None}).status == 422
    assert api.request("PATCH", item, body={"unknown": 1}).status == 422
    path = api.attach(item, digest)
    assert api.request("POST", path + "/reason").status == 422
    assert api.request("PUT", path, body={"allocation_cents": -1}).status == 422
    assert api.request("GET", "/api/files/" + "0" * 64).status == 404
    assert api.request("PUT", item + "/attachments/" + "0" * 64).status == 404
    assert api.request("DELETE", "/api/expenses/missing").status == 404
    monkeypatch.setattr("backend.api.routes.MAX_UPLOAD", 4)
    assert api.upload("big.png", b"12345").status == 413


def test_pdf_comparison_pages(api, comparison_invoice, tmp_path, monkeypatch):
    from backend.infra.ocr import LocalOCR

    digest = api.add("印制电子发票.pdf", comparison_invoice)
    file_url = "/api/files/" + digest
    pages = file_url + "/pdf-pages"
    assert api.request("GET", pages, headers={"X-Device-Token": "invalid"}).status == 401
    assert api.request("GET", pages + "/1", headers={"X-Device-Token": "invalid"}).status == 401
    other = api.add("说明.txt", b"text")
    assert api.request("GET", f"/api/files/{other}/pdf-pages").status == 415
    assert api.request("GET", f"/api/files/{other}/pdf-pages/1").status == 415
    info = api.request("GET", pages)
    assert info.status == 200 and info.headers["cache-control"] == "no-store"
    if os.name != "nt":
        assert not info.json()["available"] and api.request("GET", pages + "/1").status == 503
        return

    assert info.json()["available"] and info.json()["page_count"] == len(info.json()["pages"]) == 2
    directory = tmp_path / "data/upright-cache" / digest[:2] / digest
    images = []
    for page, size in enumerate(info.json()["pages"], 1):
        res = api.request("GET", f"{pages}/{page}")
        assert res.status == 200 and res.headers["content-type"] == "image/png"
        assert res.headers["cache-control"] == "no-store" and res.headers["x-content-type-options"] == "nosniff"
        assert res.data.startswith(b"\x89PNG\r\n\x1a\n") and res.data.endswith(b"IEND\xaeB`\x82")
        w, h = struct.unpack(">II", res.data[16:24])
        assert 2390 <= max(w, h) <= 2400 and min(w, h) > 0
        assert abs(w - size["width"]) < 5 and abs(h - size["height"]) < 5
        pos, compressed = 8, bytearray()
        while pos < len(res.data):
            length, tag = struct.unpack(">I4s", res.data[pos:pos+8])
            if tag == b"IDAT":
                compressed.extend(res.data[pos+8:pos+8+length])
            pos += length + 12
        assert len(set(zlib.decompress(compressed))) > 16  # Non-blank, antialiased content.
        sha = (directory / f"pdf-page-v1-{page}.sha256").read_text("ascii")
        assert sha == content_hash(res.data) and (directory / "blobs" / sha[:2] / sha).read_bytes() == res.data
        images.append(res.data)
    assert images[0] != images[1]
    assert api.request("GET", pages + "/3").status == 404
    assert api.request("GET", pages + "/13").status == 422
    broken = api.add("损坏.pdf", b"%PDF-1.7\ntruncated")
    assert api.request("GET", f"/api/files/{broken}/pdf-pages").status == 422
    assert api.request("GET", f"/api/files/{broken}/pdf-pages/1").status == 422
    with monkeypatch.context() as cached:
        cached.setattr(LocalOCR, "pdf_page", lambda *_: None)
        assert api.request("GET", pages + "/1").data == images[0]
    assert api.request("DELETE", file_url).status == 204
    assert not any(path.is_file() for path in directory.rglob("*"))
    assert api.request("GET", pages + "/1").status == 404


def test_reason_change_invalidates_itinerary_copy(api, pdf, xml, font_path):
    item = api.expense("车费", 7000, category="transport", reason="客户现场交付")
    invoice = api.add("发票.xml", xml())
    trip = api.add("行程单.pdf", pdf(["曹操出行行程单", "2026-11-25", "合计 70.00元"]))
    api.attach(item, invoice); api.attach(item, trip)
    assert api.request("GET", item).json()["status"]["light"] == "red"
    annotated = api.request("POST", item + "/attachments/" + trip + "/reason", body={"mode": "appendix", "expected_reason": "客户现场交付"})
    assert annotated.status == 200
    assert api.request("GET", item).json()["status"]["materials_complete"]
    api.attach(item, api.add("支付.png", "支付成功\n实付70.00".encode()))
    assert api.request("GET", item).json()["status"]["light"] == "green"
    api.request("PATCH", item, body={"reason": "客户现场安装"})
    status = api.request("GET", item).json()["status"]
    assert status["light"] == "red" and "itinerary_copy" in status["missing"]


def test_standalone_switch_image_preview_export_and_restore(api, pdf, xml, tmp_path):
    from backend.infra.backup import create_backup, restore_backup
    from backend.infra.db import Database
    from backend.infra.filestore import FileStore
    from test_capture_api import long_png

    item = api.expense("样件验收交通费", 7000, category="transport", expense_date="2026-11-25")
    source_pdf = pdf(["出行行程单", "2026-11-25", "合计 70.00元"])
    trip = api.add("行程单.pdf", source_pdf)
    trip_path = api.attach(item, trip)
    api.attach(item, api.add("发票.xml", xml()))
    api.attach(item, api.add("支付.png", "支付成功\n实付70.00".encode()))
    save = item + "/itineraries/reason"
    reason = "现场核对合成样件"
    body = {"reason": reason, "expected_reason": "", "mode": "overlay", "expected_itineraries": [trip]}
    initial = api.request("POST", save, body=body)
    assert initial.status == 200 and api.request("GET", item).json()["status"]["light"] == "green"
    old_hash = initial.json()[trip]["sha256"]

    raw = long_png()
    scan = api.add("扫描行程单.png", raw)
    assert api.request("PATCH", "/api/files/" + scan + "/role", body={"role": "itinerary"}).status == 200
    scan_path = api.attach(item, scan)
    before = api.request("GET", item).json()
    assert set(before["status"]["missing"]) == {"multiple_itineraries", "itinerary_copy"}
    body.update(reason="样件复验", expected_reason=reason)
    assert api.request("POST", save, body=body).status == 409
    body["expected_itineraries"].append(scan)
    assert api.request("POST", save, body=body).status == 422
    assert api.request("GET", item).json() == before
    assert api.request("GET", trip_path + "/preview?copy_hash=" + old_hash).status == 200

    db = Database(tmp_path / "data/reimburse.sqlite3")
    def counts():
        with db.transaction() as conn:
            return [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("sources", "transactions", "recognition_jobs")]
    baseline = counts()
    result = api.request("POST", save, body=body | {"mode": "standalone"})
    assert result.status == 200 and counts() == baseline
    copies = result.json()
    assert set(copies) == {trip, scan} and all(c["mode"] == "standalone" for c in copies.values())
    assert api.request("GET", item).json()["status"]["missing"] == ["multiple_itineraries"]
    assert api.request("GET", trip_path + "/preview?copy_hash=" + old_hash).status == 409
    statement = copies[scan]["sha256"]
    url = scan_path + "/preview?copy_hash=" + statement
    assert api.request("HEAD", url).status == 204
    data = api.request("GET", url).data
    text = PdfReader(BytesIO(data)).pages[0].extract_text()
    assert all(value in text for value in ("出行事由说明", "样件验收交通费", "2026-11-25", "样件复验"))
    blocked = api.request("GET", "/api/export")
    assert blocked.status == 422 and "按行程单拆分" in blocked.json()["detail"]
    assert api.request("DELETE", scan_path).status == 204
    assert api.request("GET", item).json()["status"]["light"] == "green"
    other = api.expense("扫描行程样件", 0, category="transport", expense_date="2026-11-25")
    scan_path = api.attach(other, scan)
    separate = api.request("POST", other + "/itineraries/reason", body={
        "reason": "复核扫描行程", "expected_reason": "", "mode": "standalone", "expected_itineraries": [scan]})
    assert separate.status == 200
    statement = separate.json()[scan]["sha256"]
    data = api.request("GET", scan_path + "/preview?copy_hash=" + statement).data
    pdf_statement = api.request("GET", trip_path + "/preview?copy_hash=" + copies[trip]["sha256"]).data
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as z:
        explanations = [name for name in z.namelist() if "出行事由说明" in name.rsplit("/", 1)[-1]]
        assert len(explanations) == 2
        pairs = {}
        for name in explanations:
            folder, filename = name.rsplit("/", 1)
            assert filename == "出行事由说明.pdf"
            original, = [n for n in z.namelist() if n.rsplit("/", 1)[0] == folder and "（原件）" in n]
            pairs[z.read(original)] = z.read(name)
        assert pairs == {raw: data, source_pdf: pdf_statement}
        assert not any("（含出行事由）" in n for n in z.namelist())
    restored = tmp_path / "restored"
    restore_backup(create_backup(tmp_path / "data", tmp_path / "sample.zip"), restored)
    with Database(restored / "reimburse.sqlite3").transaction() as conn:
        assert tuple(conn.execute("SELECT copy_hash,copy_mode FROM attachments WHERE sha256=?", (scan,)).fetchone()) == (statement, "standalone")
    assert FileStore(restored).copy(statement) == data

    assert api.request("DELETE", scan_path).status == 204
    updated = api.request("POST", save, body={"reason": "样件复验", "expected_reason": "样件复验", "mode": "appendix"})
    assert updated.status == 200 and updated.json()[trip]["mode"] == "appendix"
    assert api.request("GET", trip_path + "/preview?copy_hash=" + copies[trip]["sha256"]).status == 409


def test_failed_second_publication_preserves_reason_copies_and_storage(api, pdf, tmp_path, monkeypatch):
    from backend.infra.filestore import FileStore

    path = api.expense("合成交通费", 0, category="transport", reason="初次验收")
    for index in range(2):
        api.attach(path, api.add(f"行程{index}.pdf", pdf(["行程单", f"2026-11-{24 + index}"])))
    save = path + "/itineraries/reason"
    assert api.request("POST", save, body={"expected_reason": "初次验收"}).status == 200
    before = api.request("GET", path).json()
    area = tmp_path / "data/derived"
    blobs = set(area.glob("*/*"))
    original_put = FileStore.put
    published = []
    def fail_second(store, folder, data):
        if folder == store.derived and published:
            raise ValueError("模拟存储失败")
        digest = original_put(store, folder, data)
        published.append(digest)
        return digest
    monkeypatch.setattr(FileStore, "put", fail_second)
    result = api.request("POST", save, body={"expected_reason": "初次验收", "reason": "现场复核", "mode": "standalone"})
    assert result.status == 422 and len(published) == 1
    assert api.request("GET", path).json() == before and set(area.glob("*/*")) == blobs


def test_itinerary_replaced_during_render_cannot_publish(api, pdf, monkeypatch):
    from backend.infra import service

    item = api.expense("合成行程", 0, category="transport", reason="现场验收")
    original = api.add("行程单.pdf", pdf(["出行行程单"]))
    link = api.attach(item, original)
    save = item + "/itineraries/reason"
    old = api.request("POST", save, body={"expected_reason": "现场验收"}).json()[original]
    replacement = api.add("新行程单.pdf", pdf(["出行行程单", "合计 12.00元"]))
    render = service.annotate_pdf
    started, resume = Event(), Event()
    def paused(*args, **kwargs):
        started.set()
        assert resume.wait(5)
        return render(*args, **kwargs)
    monkeypatch.setattr(service, "annotate_pdf", paused)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(api.request, "POST", save, body={"reason": "修改事由", "expected_reason": "现场验收"})
        try:
            assert started.wait(5)
            assert api.request("DELETE", link).status == 204
            api.attach(item, replacement)
        finally:
            resume.set()
        assert pending.result().status == 409
    current = api.request("GET", item).json()
    assert current["reason"] == "现场验收" and "itinerary_copy" in current["status"]["missing"]
    assert current["attachments"][0]["derived"] is None
    assert api.request("GET", link + "/preview?copy_hash=" + old["sha256"]).status == 404


def test_optional_static_hosting(server, tmp_path):
    dist = tmp_path / "site"
    dist.mkdir()
    (dist / "index.html").write_text("<title>fixture</title>", encoding="utf-8")
    with server(static_dir=dist) as api:
        assert api.request("GET", "/").data == b"<title>fixture</title>"
        assert api.request("GET", "/api/expenses").json() == []

def test_corrected_extension_reparses_same_original(api, xml):
    data = xml()
    digest = api.add("unknown.bin", data)
    item = api.expense("材料", 7000)
    api.attach(item, digest)
    result = api.upload("票据.xml", data)
    assert result.status == 200 and result.json()["sha256"] == digest
    assert result.json()["status"] == "parsed" and result.json()["format"] == "xml"
    assert api.request("GET", item).json()["attachments"][0]["sha256"] == digest
    assert len(api.request("GET", "/api/files").json()) == 1


def test_filename_guess_needs_confirmation_and_ocr_failure_visible(server, xml):
    class FailedOCR:
        def recognize(self, path):
            raise RuntimeError("Windows OCR 超时")

    with server(ocr=FailedOCR()) as api:
        guessed = api.upload("支付截图.png", b"image")
        assert guessed.json()["role_review_required"] and guessed.json()["ocr_error"] == "Windows OCR 超时"
        item = api.expense("测试", 7000)
        digest = guessed.json()["sha256"]
        api.attach(item, digest)
        api.attach(item, api.add("票据.xml", xml()))
        assert "payment" in api.request("GET", item).json()["status"]["missing"]
        verified = api.request("PATCH", f"/api/files/{digest}/role", body={"role": "payment"})
        assert not verified.json()["role_review_required"]
        assert "payment" not in api.request("GET", item).json()["status"]["missing"]


def test_copy_version_guards_and_shared_blob_lifecycle(api, pdf, tmp_path):
    trip = api.add("行程单.pdf", pdf(["行程单"]))
    items = [api.expense(t, 0, category="transport", reason="测试") for t in ("甲", "乙")]
    links = [api.attach(item, trip) for item in items]

    def generate(link, text):
        return api.request("POST", link + "/reason", body={"mode": "appendix", "expected_reason": text})
    digest = generate(links[0], "测试").json()["sha256"]
    assert generate(links[1], "测试").json()["sha256"] == digest
    blob = tmp_path / "data/derived" / digest[:2] / digest
    assert blob.is_file()
    assert api.request("PATCH", items[0], body={"reason": "修改", "expected_reason": "测试"}).status == 200
    assert generate(links[0], "测试").status == 409
    assert api.request("PATCH", items[0], body={"reason": "过期", "expected_reason": "测试"}).status == 409
    updated = generate(links[0], "修改").json()["sha256"]
    assert updated != digest
    assert api.request("GET", links[0] + "/preview?copy_hash=" + digest).status == 409
    assert content_hash(api.request("GET", links[1] + "/preview?copy_hash=" + digest).data) == digest
    assert api.request("DELETE", links[1]).status == 204 and not blob.exists()
    assert api.request("DELETE", items[0]).status == 204
    assert not list(p for p in (tmp_path / "data/derived").rglob("*") if p.is_file())

def test_upgrade_discards_legacy_false_total_and_keeps_manual_role(server, tmp_path, xml):
    data = xml("1e2")
    with server() as api:
        digest = api.add("legacy.xml", data)
        item = api.expense("升级测试", 100)
        api.attach(item, digest)
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db:
        record = json.loads(db.execute("SELECT parse_json FROM sources WHERE sha256=?", (digest,)).fetchone()[0])
        for key in ("manually_verified", "role_review_required", "ocr_error"):
            record.pop(key)
        record.update(status="parsed", amount_cents=100, invoice={"invoice_no": "0"*20, "amount_cents": 100})
        db.execute("UPDATE sources SET role='detail', parse_json=?", (json.dumps(record),))
        db.execute("PRAGMA user_version=0")
        db.commit()
    with server() as api:
        upgraded = api.request("GET", "/api/files/" + digest).json()
        assert upgraded["role"] == "detail" and upgraded["invoice"] is None and upgraded["amount_cents"] is None
        api.request("PATCH", "/api/files/" + digest + "/role", body={"role": "invoice"})
        assert "invoice_amount" in api.request("GET", item).json()["status"]["missing"]

def test_retry_with_correct_mime_type(api, xml):
    data = xml()
    digest = api.add("scan.bin", data)
    retry = api.upload("scan.bin", data, media_type="application/xml; charset=utf-8")
    assert retry.status == 200 and retry.json()["sha256"] == digest
    assert retry.json()["format"] == "xml" and retry.json()["status"] == "parsed"
