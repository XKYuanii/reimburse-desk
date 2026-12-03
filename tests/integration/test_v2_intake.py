import ctypes
import os
import sqlite3
import struct
import zlib
from io import BytesIO
from threading import Event
from zipfile import ZipFile
from contextlib import closing
import pytest
from openpyxl import load_workbook

from backend.infra import clipboard
from backend.infra.db import Database, expense
from test_capture_api import REMOTE, capture, multipart, pair, wait_done


def test_auto_queued_receipt_and_duplicate_during_ocr(server):
    started, release = Event(), Event()

    class OCR:
        def recognize(self, path):
            started.set()
            assert release.wait(5)
            return path.read_bytes().decode()

    with server(ocr=OCR()) as api:
        token = pair(api)["token"]
        def send(cid, text):
            return capture(api, cid, text.encode(), token=token, group_mode="auto", headers=REMOTE)
        payment = "微信支付\n账单详情\n-69.90\n商品名称：试验弹簧"
        try:
            first = send("first", payment)
            assert first.status == 201 and first.json()["expense_id"] is None
            assert started.wait(2)
            assert send("second", payment).json()["file_reused"]
            assert api.request("GET", "/api/expenses").json() == []
        finally:
            release.set()
        item = wait_done(api, "first")["expense_id"]
        assert wait_done(api, "second")["expense_id"] == item
        assert send("third", payment).json()["expense_id"] == item
        for cid, text in (("order", "订单详情\n商品总价 70.00"), ("unknown", "账单详情\n余额 999.99")):
            assert send(cid, text).status == 201
            wait_done(api, cid)
        expenses = api.request("GET", "/api/expenses").json()
        assert [(e["claim_amount_cents"], e["amount_source"]) for e in expenses] == [
            (6990, "payment"), (7000, "estimated"), (0, "pending")]
        assert all(e["auto_created"] and len(e["attachments"]) == 1 for e in expenses)
        assert expenses[0]["title"] == "试验弹簧"
        with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
            assert "manifest.json" not in archive.namelist()
            rows = list(load_workbook(BytesIO(archive.read("报销清单.xlsx")))["报销事项"].values)
            assert rows[1] == ("试验弹簧", 69.90) and rows[-1] == ("已核定小计（2 笔待核对）", 69.90)
            assert rows[2:4] == [("报销事项02（待核对）", None), ("报销事项03（待核对）", None)]


@pytest.mark.skipif(os.name != "nt", reason="Windows 文件句柄与剪贴板路径检查")
def test_native_file_and_bitmap_share_intake_without_exposing_paths(api, tmp_path, monkeypatch):
    # Use real Win32-style handles and packed pixels, leaving the user's clipboard alone.
    original = tmp_path / "sample.png"
    blob = struct.pack("<IiiHHIIiiII", 40, 2, -1, 1, 24, 0, 8, 0, 0, 0, 0) + b"\0\0\xff\0\xff\0\0\0"
    bitmap = clipboard.dib_png(blob)
    assert zlib.decompress(bitmap[41:-16]) == b"\0\xff\0\0\0\xff\0"
    original.write_bytes(bitmap)
    adapter = object.__new__(clipboard._Clipboard)
    adapter.open = lambda hwnd: True
    locked = []
    adapter.open = lambda hwnd: locked.append(True) or True
    adapter.close = lambda: locked.pop()
    real_file_item = clipboard._file_item
    def checked_file(*args):
        assert not locked
        return real_file_item(*args)
    monkeypatch.setattr(clipboard, "_file_item", checked_file)
    adapter.sequence = lambda: 1
    fmt = 15
    adapter.png = 0xc000
    adapter.available = lambda f: f == fmt
    memory = ctypes.create_string_buffer(blob)
    adapter.get = lambda f: 1
    adapter.size = lambda h: len(blob)
    adapter.lock = lambda h: ctypes.addressof(memory)
    adapter.unlock = lambda h: True
    def query(handle, index, buf, size):
        if index == 0xffffffff:
            return 1
        if buf is not None:
            buf.value = str(original)
        return len(str(original))
    adapter.query = query
    monkeypatch.setattr(clipboard, "_Clipboard", lambda: adapter)
    endpoint = "/api/clipboard/paste"
    assert api.request("POST", endpoint, headers=REMOTE).status == 403
    assert api.request("POST", endpoint, body={"path": str(original)}).status == 422
    receipt = api.request("POST", endpoint).json()["receipts"][0]
    fmt = 8
    second = api.request("POST", endpoint).json()["receipts"][0]
    assert second["file_reused"] and second["sha256"] == receipt["sha256"]
    assert second["original_name"].startswith("clipboard-")
    assert str(tmp_path) not in str(receipt)
    assert wait_done(api, receipt["capture_id"])["expense_id"] == wait_done(api, second["capture_id"])["expense_id"]
    fmt = 13
    assert api.request("POST", endpoint).json()["message"] == clipboard.EMPTY
    seq = iter([1, 1, 2])
    adapter.sequence = lambda: next(seq)
    assert api.request("POST", endpoint).status == 422


def test_auto_reuses_legacy_attachment(api):
    token = pair(api)["token"]
    def send(cid, group):
        return capture(api, cid, b"sample", token=token, group_mode=group).json()
    first = send("new", "new")
    wait_done(api, "new")
    assert send("none", "none")["expense_id"] is None
    assert send("recent", "recent")["expense_id"] == first["expense_id"]
    assert send("auto", "auto")["expense_id"] == first["expense_id"]
    item, = api.request("GET", "/api/expenses").json()
    assert item["amount_source"] == "manual" and not item["auto_created"]


def test_desktop_upload_estimate_and_old_database_migration(api, tmp_path):
    location = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(location)) as legacy, legacy:
        legacy.execute("""CREATE TABLE expenses(id TEXT PRIMARY KEY, title TEXT, category TEXT,
                       claim_amount_cents INTEGER, reason TEXT, expense_date TEXT)""")
        legacy.execute("INSERT INTO expenses VALUES ('old','旧事项','general',177,'原事由',NULL)")
        legacy.execute("PRAGMA user_version=5")
    database = Database(location)
    database.initialize()
    with database.transaction() as db:
        old = expense(db, "old")
        assert (old.amount_source, old.auto_created, old.claim_amount_cents, old.reason) == ("manual", False, 177, "原事由")

    order = "拼多多订单详情\n实付款：12.30\n支付方式：微信支付"
    receipt = multipart(api, "/api/files?group_mode=auto", [("file", "order.png", order.encode())], {}, {})
    assert receipt.status == 201
    done = wait_done(api, receipt.json()["capture_id"])
    endpoint = "/api/expenses/" + done["expense_id"]
    assert api.request("GET", endpoint).json()["amount_source"] == "estimated"
    changed = api.request("PATCH", endpoint, body={"claim_amount_cents": 1000}).json()
    assert changed["amount_source"] == "estimated"


@pytest.mark.skipif(os.name != "nt", reason="Windows 剪贴板重试与大小限制")
def test_native_bounds_and_retry(tmp_path, monkeypatch):
    adapter = object.__new__(clipboard._Clipboard)
    adapter.sequence = lambda: 9
    attempts = iter([False, False, True])
    adapter.open = lambda hwnd: next(attempts)
    closed = []
    adapter.close = lambda: closed.append(True)
    adapter.available = lambda fmt: fmt == 15
    adapter.get = lambda fmt: 1
    adapter.query = lambda *args: 21
    monkeypatch.setattr(clipboard, "_Clipboard", lambda: adapter)
    with pytest.raises(ValueError, match="20"):
        clipboard.read_clipboard()
    assert closed
    assert clipboard._file_item(str(tmp_path)).error
    oversize = tmp_path / "large.pdf"
    with oversize.open("wb") as f:
        f.truncate(clipboard.MAX_BYTES + 1)
    assert clipboard._file_item(str(oversize)).error


def test_payment_reconciliation_lock_and_detach(api, xml):
    item = api.expense("合成事项", 10000)
    def state():
        row = api.request("GET", item).json()
        return row["claim_amount_cents"], row["confirmed_amount_cents"], row["manual_amount_cents"]
    assert state() == (10000, None, 10000)
    api.attach(item, api.add("票.xml", xml("100.00")))
    api.attach(item, api.add("详情.png", "订单详情".encode()))
    pay = api.add("凭证.png", "付款成功\n支付金额80.00".encode())
    path = api.attach(item, pay)
    assert state() == (8000, 8000, 10000)
    assert api.request("GET", item).json()["status"]["light"] == "green"
    api.request("PATCH", item, body={"amount_locked": True, "claim_amount_cents": 7900})
    assert state() == (7900, 7900, 7900)
    locked = api.request("GET", item).json()
    assert "锁定金额与支付实付不一致" in locked["payment_warning"] and locked["status"]["light"] == "red"
    assert api.request("DELETE", path).status == 204
    assert state() == (7900, None, 7900)


def test_late_worker_reprices_multi_attachment_expense(server, xml):
    class OCR:
        value = "80.00"
        def recognize(self, path):
            return "付款成功\n支付金额" + self.value
    ocr = OCR()
    with server(ocr=ocr) as api:
        item = api.expense("测试", 10000)
        api.attach(item, api.add("票.xml", xml("100")))
        receipt = capture(api, "late", b"fake", token=pair(api)["token"], group_mode="expense",
                          expense_id=item.rsplit("/", 1)[1]).json()
        wait_done(api, "late")
        assert api.request("GET", item).json()["confirmed_amount_cents"] == 8000
        ocr.value = "70.00"
        assert api.request("POST", "/api/files/" + receipt["sha256"] + "/reprocess").status == 202
        wait_done(api, "late")
        assert api.request("GET", item).json()["confirmed_amount_cents"] == 7000


def assert_locked_reference_only(api, warning):
    board, = api.request("GET", "/api/expenses").json()
    assert board["amount_locked"] and board["manual_amount_cents"] == board["claim_amount_cents"] == 800
    assert board["confirmed_amount_cents"] is None and warning in board["payment_warning"]
    assert not board["status"]["payment_confirmed"] and board["status"]["light"] == "red"
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        assert "manifest.json" not in archive.namelist()
        sheet = load_workbook(BytesIO(archive.read("报销清单.xlsx")))["报销事项"]
        assert sheet["A2"].value.endswith("（待核对）") and sheet["B2"].value is None
        assert list(sheet.values)[-1] == ("申报合计", "待核对")


def test_manual_lock_on_discount_only_receipt(api):
    item = api.expense("合成费用", 800)
    api.attach(item, api.add("promo.png", "付款成功\n立减\n8.00".encode()))
    assert api.request("PATCH", item, body={"amount_locked": True}).status == 200
    assert_locked_reference_only(api, "只有优惠信息")

    api.attach(item, api.add("valid.png", "付款成功\n支付金额 1.00".encode()))
    assert_locked_reference_only(api, "已变更")
    assert api.request("PATCH", item, body={"amount_locked": True}).status == 200
    assert_locked_reference_only(api, "只有优惠信息")


@pytest.mark.parametrize("category", ["general", "transport"])
def test_locked_payment_reprocessed_to_conflict(server, xml, pdf, category):
    class OCR:
        text = "付款成功\n支付金额 8.00"
        def recognize(self, path):
            return self.text if path.read_bytes() == b"payment" else "订单详情"

    ocr = OCR()
    with server(ocr=ocr) as api:
        item = api.expense("合成费用", 800, category=category, reason="测试")
        api.attach(item, api.add("bill.xml", xml("8.00")))
        if category == "transport":
            trip = api.attach(item, api.add("trip.pdf", pdf(["行程单", "合计 8.00"])))
            assert api.request("POST", trip + "/reason", body={"mode": "appendix", "expected_reason": "测试"}).status == 200
        else:
            api.attach(item, api.add("detail.png", b"detail"))
        receipt = capture(api, "locked", b"payment", token=pair(api)["token"], group_mode="expense",
                          expense_id=item.rsplit("/", 1)[1]).json()
        wait_done(api, "locked")
        assert api.request("PATCH", item, body={"amount_locked": True}).status == 200
        assert api.request("GET", item).json()["status"]["light"] == "green"
        ocr.text += "\n支付金额 9.00"
        assert api.request("POST", "/api/files/" + receipt["sha256"] + "/reprocess").status == 202
        wait_done(api, "locked")
        board = api.request("GET", item).json()
        assert board["status"]["materials_complete"] and "已变更" in board["payment_warning"]
        assert_locked_reference_only(api, "支付金额证据冲突")
        assert api.request("PATCH", item, body={"amount_locked": True}).status == 200
        assert_locked_reference_only(api, "支付金额证据冲突")


def test_saved_v7_lock_requires_review_on_upgrade(server, tmp_path):
    from backend.core.matcher import content_hash

    with server() as api:
        item = api.expense("旧锁", 800)
        digest = api.add("pay.png", "付款成功\n支付金额 8.00".encode())
        api.attach(item, digest)
        assert api.request("PATCH", item, body={"amount_locked": True}).status == 200
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
        db.execute("UPDATE expenses SET lock_evidence=?", (content_hash(digest.encode()),))
        db.execute("PRAGMA user_version=7")
    with server() as api:
        assert_locked_reference_only(api, "已变更")
        assert api.request("PATCH", item, body={"amount_locked": True}).status == 200
        assert api.request("GET", item).json()["confirmed_amount_cents"] == 800


def test_upgrade_invalidates_v7_false_payment_before_reprocessing(tmp_path):
    from backend.core.models import ExpenseAttachment, ExpenseFields
    from backend.infra.db import source
    from backend.infra.service import Service

    class ReceiptOCR:
        text = "付款成功\n支付金额 8.00"

        def recognize(self, path):
            return self.text

    ocr = ReceiptOCR()
    service = Service(tmp_path, ocr, None)
    service.initialize()
    raw = "付款成功\n立减\n8.00".encode()
    record, _ = service.import_file(raw, "promo.png")
    assert record.valid_paid_amount == 800
    item = service.create(ExpenseFields(title="旧事项", claim_amount_cents=800))
    service.attach(ExpenseAttachment(expense_id=item.id, sha256=record.sha256))
    with service.db.transaction(write=True) as db:
        assert expense(db, item.id).confirmed_amount_cents == 800
        db.execute("PRAGMA user_version=7")

    ocr.text = raw.decode()
    service.initialize()
    with service.db.transaction() as db:
        assert expense(db, item.id).confirmed_amount_cents is None
        assert source(db, record.sha256).paid_amount_cents is None
    assert service.process_next_job()
    with service.db.transaction() as db:
        assert "只有优惠信息或缺少实付凭据" in source(db, record.sha256).payment_exceptions
        assert expense(db, item.id).confirmed_amount_cents is None


def test_clipboard_budget_after_unlock(tmp_path, monkeypatch):
    first = tmp_path / "first.pdf"
    second = tmp_path / "second.pdf"
    first.write_bytes(b"1234")
    second.write_bytes(b"5678")
    monkeypatch.setattr(clipboard, "MAX_BATCH", 6)
    if os.name == "nt":
        a, b = clipboard._materialize("files", [str(first), str(second)], lambda: None)
        assert a.data == b"1234" and "分批" in b.error
    header = struct.pack(">IIBBBBB", 32000, 32000, 8, 2, 0, 0, 0)
    png = bytes.fromhex("89504e470d0a1a0a") + clipboard._chunk(b"IHDR", header)
    with pytest.raises(ValueError, match="尺寸"):
        clipboard._materialize("png", png, lambda: None)
