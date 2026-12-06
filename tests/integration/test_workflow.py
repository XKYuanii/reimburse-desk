from io import BytesIO
from collections import Counter
from zipfile import ZipFile
from threading import Event

import pytest
from openpyxl import load_workbook
from pypdf import PdfReader

from backend.core.matcher import content_hash
from test_capture_api import REMOTE, capture, pair, wait_done
from test_v21b_bundling import change, upload


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 0, 1), (1, 2, 0)])
def test_order_pdf_triplet_groups_in_any_arrival_order(api, pdf, number, order):
    files = [
        ("pay.png", "支付成功\n支付金额 ¥59.59\n商户订单号 ORDER12345".encode()),
        ("detail.png", "订单详情\n订单编号 ORDER12345\n实 付 款 共 减 ¥ 5 合 计 ¥ 59 59 >".encode()),
        ("bill.pdf", pdf(["电子发票", "发票号码：" + number, "（小写）￥59.59", "备", "注", "订单号:ORDER12345"])),
    ]
    for i in order:
        upload(api, *files[i])
    item, = api.request("GET", "/api/expenses").json()
    transaction, = item["transactions"]
    assert len(transaction["source_hashes"]) == 3
    assert item["confirmed_amount_cents"] == 5959 and item["status"]["light"] == "green"


def test_manual_attach_adopts_only_unprotected_draft(api):
    def draft(text):
        owner = upload(api, "订单详情.png", text)
        return "/api/expenses/" + owner, content_hash(text)

    old, digest = draft(b"plain original")
    target = api.expense("保留的事项", 5959)
    path = target + "/attachments/" + digest
    assert api.request("PUT", path, body={"expected_role": "payment"}).status == 409
    assert api.request("PUT", path, body={"expected_role": "detail"}).status == 200
    assert api.request("GET", old).status == 404
    assert api.request("GET", "/api/files/" + digest).json()["manual_role"]
    receipt, = api.request("GET", "/api/captures").json()
    assert target.endswith(receipt["expense_id"])
    assert api.request("PUT", path, body={"allocation_cents": 50}).status == 200
    assert api.request("PUT", path).json()["allocation_cents"] == 50

    locked, digest = draft(b"protected")
    assert api.request("PUT", locked + "/seal", body={"sealed": True}).status == 200
    assert api.request("PUT", target + "/attachments/" + digest, body={"expected_role": "detail"}).status == 409
    assert api.request("GET", "/api/files/" + digest).json()["role_review_required"]
    assert api.request("GET", locked).json()["sealed"]
    assert api.request("PUT", locked + "/seal", body={"sealed": False}).status == 200
    assert api.request("PATCH", locked, body={"reason": "人工事由"}).status == 200
    assert api.request("PUT", target + "/attachments/" + digest, body={"expected_role": "detail"}).status == 200
    assert api.request("GET", locked).json()["reason"] == "人工事由"


@pytest.mark.parametrize("row_field", ["statement_row", "trip_row"])
def test_manual_recognition_adopts_changed_rows(api, monkeypatch, row_field):
    from backend.core.models import ParseResult
    from backend.infra import service

    path = "/files/" + api.add("rows.png", b"pending table")
    rows = [dict(field=row_field, value=dict(date="2026-11-25", amount_cents=cents)) for cents in (800, 800)]
    if row_field == "trip_row":
        for number, row in enumerate(rows, 1):
            row.update(page=1, row=number)
        rows.append(dict(field="trip_rows_verified", value=False))
    monkeypatch.setattr(service, "inspect_source", lambda *a, **kw: ParseResult(extracted_facts=rows))

    def recognize():
        return change(api, path + "/recognize", {"channel": "local"})

    def adopt(proposal):
        return change(api, path + "/recognition-proposal", {"decision": "adopt", "proposal_id": proposal["id"]})

    initial = recognize()
    assert initial["status"] == "unrecognized"
    proposal = initial["last_recognition"]["proposal"]
    assert {d["field"] for d in proposal["diffs"]} == {r["field"] for r in rows}
    saved = adopt(proposal)
    assert saved["status"] == "parsed" and saved["extracted_facts"] == rows

    rows[1]["value"]["amount_cents"] = 850
    reread = recognize()
    assert reread["extracted_facts"][1]["value"]["amount_cents"] == 800
    proposal = reread["last_recognition"]["proposal"]
    diff, = proposal["diffs"]
    assert diff["field"] == row_field and "¥8.00" in diff["before"] and "¥8.50" in diff["after"]
    assert adopt(proposal)["extracted_facts"] == rows
    if row_field == "trip_row":
        rows[-1]["value"] = True
        proposal = recognize()["last_recognition"]["proposal"]
        assert [d["field"] for d in proposal["diffs"]] == ["trip_rows_verified"]
        assert adopt(proposal)["extracted_facts"] == rows
    assert recognize()["last_recognition"]["outcome"] == "unchanged"


def test_sync_state_tracks_mobile_arrival_running_and_completion(server):
    started, finish = Event(), Event()
    class PausedOCR:
        def recognize(self, path):
            started.set()
            assert finish.wait(8)
            return "订单详情\n商品名称：合成材料"

    with server(ocr=PausedOCR(), listen_lan=True) as api:
        token = pair(api)["token"]
        def state():
            return api.request("GET", "/api/sync-state").json()
        assert api.request("GET", "/api/sync-state", headers={**REMOTE, "X-Device-Token": token}).status == 403
        before = state()
        assert before["listen_lan"] and before["active_jobs"] == []
        try:
            first = capture(api, "first", b"first", token=token).json()
            assert started.wait(4)
            second = capture(api, "second", b"second", token=token).json()
            active = state()
            assert active["active_jobs"] == [
                {"sha256": first["sha256"], "status": "running", "title_only": False},
                {"sha256": second["sha256"], "status": "queued", "title_only": False},
            ]
        finally:
            finish.set()
        wait_done(api, "second")
        after = state()
        assert before["revision"] < active["revision"] < after["revision"]
        assert after["active_jobs"] == [] and state() == after


def test_full_reimbursement_package(api, pdf, xml, ofd, number):
    spring = api.expense("金属弹簧", 7000)
    camera = api.expense("摄像头", 6660)
    subscription = api.expense("Subscription", 6990)
    originals = {}

    def link(item, name, content, allocation=None):
        digest = api.add(name, content)
        originals[digest] = content
        return api.attach(item, digest, allocation)

    # Establish the shared attachment while both owners are still incomplete.
    shared = api.add("共享说明.txt", b"note")
    originals[shared] = b"note"
    api.attach(subscription, shared)
    api.attach(spring, shared)
    link(spring, "弹簧发票.xml", xml(invoice_no="10123456789012345678"))
    link(spring, "商品详情.jpg", "弹簧商品详情".encode())
    pay = link(spring, "支付记录.jpg", "弹簧支付成功\n支付金额 70.00".encode()).split("/")[-1]
    for amount in (2780, 3880):
        order = f"CAMERA{amount}"
        link(camera, "支付记录.jpg", f"摄像头支付成功\n支付金额 {amount / 100:.2f}\n商户订单号 {order}".encode(), amount)
        link(camera, "商品详情.jpg", f"摄像头商品详情 {amount}\n订单编号 {order}".encode(), amount)
    link(camera, "摄像头发票.xml", xml("66.60", "20123456789012345678"))
    link(subscription, "数电票.xml", xml())
    link(subscription, "数电票.ofd", ofd({"Doc_0/Attachs/original_invoice.xml": xml()}))
    link(subscription, "数电票.pdf", pdf(["电子发票", "发票号码：" + number, "（小写）￥70.00"]))
    link(subscription, "订单.jpg", "订单详情 实付69.90".encode())
    link(subscription, "订阅支付.png", "支付成功\n支付金额 69.90".encode())
    trips = [
        ("曹操", 2801, "金属加工厂现场验收", "overlay"),
        ("滴滴", 2038, "金属加工厂取样返程", "appendix"),
    ]
    previews = {}
    for idx, (vendor, cents, reason, mode) in enumerate(trips):
        transport = api.expense("金属加工厂车费", cents, category="transport")
        total = f"{cents / 100:.2f}"
        link(transport, vendor + "支付记录.jpg", (vendor + "支付成功\n支付金额 " + total + "\n支付时间 2026-11-25").encode())
        link(transport, vendor + "发票.xml", xml(total, str(3 + idx) + number[1:]))
        # The compact ticket has no free strip for an annotation on its first page.
        page_size = (430, 84) if mode == "appendix" else (430, 320)
        path = link(transport, vendor + "行程单.pdf",
                    pdf([vendor + "出行行程单", "2026-11-25", "合计 " + total], size=page_size))
        assert api.request("GET", transport).json()["status"]["missing"] == ["itinerary_copy", "reason"]
        assert api.request("POST", path + "/reason").status == 422
        assert api.request("PATCH", transport, body={"reason": reason}).status == 200
        digest = path.rsplit("/", 1)[1]
        copy = api.request("POST", path + "/reason", body={"mode": "overlay", "expected_reason": reason}).json()
        assert copy["mode"] == mode
        url = previews[transport] = path + "/preview?copy_hash=" + copy["sha256"]
        original = api.request("GET", f"/api/files/{digest}/preview")
        assert original.data == originals[digest] and original.headers["content-type"] == "application/pdf"
        preview = api.request("GET", url)
        assert api.request("HEAD", url).status == 204
        pages = PdfReader(BytesIO(preview.data)).pages
        assert len(pages) == (1 if mode == "overlay" else 2)
        assert vendor + "出行行程单" in pages[0].extract_text()
        assert "出行事由：" + reason in pages[-1].extract_text()
        ready = api.request("GET", transport).json()
        assert ready["status"]["light"] == "green" and ready["confirmed_amount_cents"] == cents
        with ZipFile(BytesIO(api.request("GET", "/api/export?item_id=" + ready["id"]).data)) as single:
            documents = [p for p in single.namelist() if not p.endswith("/") and p != "报销清单.xlsx"]
            annotated, = [p for p in documents if p.endswith("（含出行事由）.pdf")]
            assert reason not in annotated.rsplit("/", 1)[-1]
            assert single.read(annotated) == preview.data
            assert Counter(content_hash(single.read(p)) for p in documents) == Counter(
                copy["sha256"] if a["sha256"] == digest else a["sha256"] for a in ready["attachments"])
            sheet = load_workbook(BytesIO(single.read("报销清单.xlsx")), data_only=True).active
            assert [r[1] for r in list(sheet.values)[1:]] == [cents / 100, cents / 100]
        assert api.request("GET", f"/api/files/{digest}/original").data == originals[digest]

    items = api.request("GET", "/api/expenses").json()
    assert {i["status"]["light"] for i in items} == {"green"}
    response = api.request("GET", "/api/export")
    assert response.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(response.data)) as archive:
        assert "manifest.json" not in archive.namelist()
        folders = [info.filename for info in archive.infolist() if info.is_dir()]
        assert folders[0] == "金属弹簧 70元/" and folders[2] == "报销事项03 69.9元/"
        assert folders[1].startswith("摄像头") and folders[1].endswith(" 66.6元/")
        for folder, (_, cents, reason, _) in zip(folders[3:], trips, strict=True):
            assert folder.count("金属加工厂") == 1 and reason in folder and folder.endswith(f" {cents / 100:.2f}元/")
        wb = load_workbook(BytesIO(archive.read("报销清单.xlsx")), data_only=True)
        assert wb.sheetnames == ["报销事项"]
        assert [r[1] for r in list(wb.active.values)[1:]] == [70, 66.6, 69.9, 28.01, 20.38, 254.89]
        for item, folder in zip(items, folders, strict=True):
            attachments = item["attachments"]
            paths = [p for p in archive.namelist() if p.startswith(folder) and p != folder]
            assert Counter(content_hash(archive.read(p)) for p in paths if "（含出行事由）" not in p) == Counter(
                a["sha256"] for a in attachments if not a["derived"])
            assert Counter(content_hash(archive.read(p)) for p in paths if "（含出行事由）" in p) == Counter(
                a["derived"]["sha256"] for a in attachments if a["derived"])
        bills = api.request("GET", "/api/invoices").json()
        assert len(bills) == 5 and sum(b["amount_cents"] for b in bills) == 25499
        assert len(next(b for b in bills if b["invoice_no"] == number)["source_hashes"]) == 3

    for transport, url in previews.items():
        assert api.request("HEAD", url).status == 204
        assert api.request("PATCH", transport, body={"reason": "重新核对路线"}).status == 200
        assert api.request("GET", url).status == 404
        assert api.request("HEAD", url).status == 404
    assert api.request("DELETE", spring).status == 204
    assert api.request("GET", spring).status == 404
    assert api.request("GET", "/api/files/" + pay).status == 200
    assert shared in {a["sha256"] for a in api.request("GET", subscription).json()["attachments"]}

def test_parsed_and_pending_through_board_export_and_manual_verification(api, xml, number):
    item = api.expense("测试费用", 8300)
    for name, data in [("支付.jpg", "支付成功\n支付金额 83.00".encode()), ("详情.jpg", "订单详情".encode()), ("票.xml", xml())]:
        api.attach(item, api.add(name, data))
    scan = api.add("扫描票.xml", xml(total="1,234.567", invoice_no="0"*20))
    api.attach(item, scan)

    def snapshot(expected_pending):
        with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as z:
            assert "manifest.json" not in z.namelist()
            wb = load_workbook(BytesIO(z.read("报销清单.xlsx")))
            pending = [content_hash(z.read(p)) for p in z.namelist() if p.endswith("（待核对）.xml")]
            assert pending == expected_pending
            assert wb.sheetnames == ["报销事项"]
            return list(wb.active.values)[1:]

    board, = api.request("GET", "/api/expenses").json()
    assert board["status"]["light"] == "red" and board["status"]["missing"] == ["invoice_amount"]
    assert snapshot([scan]) == [("测试费用（待核对）", None), ("申报合计", "待核对")]

    path = f"/api/files/{scan}/invoice"
    fields = {"invoice_no": "00000000000000000002", "amount_cents": 1300, "issue_date": "2026-05-20"}
    for invalid in [{"invoice_no": "123"}, {"amount_cents": -1}, {"issue_date": "2026-02-30"}]:
        assert api.request("PATCH", path, body=fields | invalid).status == 422
    verified = api.request("PATCH", path, body=fields).json()
    assert verified["manually_verified"] and verified["invoice"] == fields and verified["event_date"] == fields["issue_date"]
    assert api.request("GET", item).json()["status"]["light"] == "green"
    assert snapshot([]) == [("测试费用", 83), ("申报合计", 83)]
    bills = api.request("GET", "/api/invoices").json()
    assert all(not b["conflict"] for b in bills) and sum(b["amount_cents"] for b in bills) == 8300
    corrected = api.request("PATCH", path, body=fields | {"invoice_no": number, "amount_cents": 7000}).json()
    assert corrected["invoice"]["invoice_no"] == number
    assert snapshot([]) == [("测试费用（待核对）", None), ("申报合计", "待核对")]
    bill, = api.request("GET", "/api/invoices").json()
    assert (bill["invoice_no"], bill["observed_amounts"], bill["conflict"]) == (number, [7000], False)
