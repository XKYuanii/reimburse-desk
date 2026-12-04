import re
from collections import Counter
from io import BytesIO
from pathlib import PureWindowsPath
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from backend.core.exporter import Copy, ExportFile, ExportItem, export_zip
from backend.core.matcher import content_hash
from backend.core.models import ExpenseAttachment, ExpenseItem, InvoiceRecord, SourceFile


def test_windows_names_and_shared_invoice_originals(number, pdf):
    data = {}
    items = []
    long_name = "𠀀扳手" * 74
    names = ["CON.jpg", "con.JPG", "LPT1.txt", "../a:b?.jpg", "😀" * 180 + ".pdf", "x.jpg. "]
    originals = [(name, pdf([f"sample {j}"])) for j, name in enumerate(names)]
    for index, title in enumerate(["=报销", long_name, long_name]):
        item = ExpenseItem(id=str(index), title=title, claim_amount_cents=6990,
                           confirmed_amount_cents=6990 if index else None)
        files = []
        for name, content in originals:
            digest = content_hash(content)
            data[digest] = content
            src = SourceFile(sha256=digest, original_name=name, format="pdf", role="invoice", status="parsed",
                             invoice=InvoiceRecord(invoice_no=number, amount_cents=7000))
            link = ExpenseAttachment(expense_id=item.id, sha256=digest, allocation_cents=2780)
            files.append(ExportFile(src, link))
        items.append(ExportItem(item, files))
    with ZipFile(BytesIO(export_zip(items, data.__getitem__, {}.__getitem__))) as archive:
        names = archive.namelist()
        assert len({p.casefold() for p in names}) == len(names)
        folders = [info.filename for info in archive.infolist() if info.is_dir()]
        assert folders[0] == "=报销 待核对/" and folders[2].endswith("（2） 69.9元/")
        for name in names:
            assert len(name.encode("utf-16-le")) // 2 <= 177
            for i, part in enumerate(PureWindowsPath(name).parts):
                assert len(part.encode("utf-16-le")) // 2 <= (80 if i == 0 else 96)
                assert not PureWindowsPath(part).is_reserved()
                assert not any(c in part for c in '<>:"|?*') and part not in ("..", ".")
                assert not part.endswith((" ", "."))
        for folder in folders:
            files = [p for p in names if p.startswith(folder) and p != folder]
            assert all(p.startswith(folder + "发票－") and p.endswith(".pdf") for p in files)
            assert any("（2）" in PureWindowsPath(p).stem for p in files)
            assert Counter(content_hash(archive.read(p)) for p in files) == Counter(data.keys())
        wb = load_workbook(BytesIO(archive.read("报销清单.xlsx")))
        assert wb.sheetnames == ["报销事项"] and wb.active.sheet_state == "visible"
        assert list(wb.active.values) == [("项目", "申报金额"), ("=报销（待核对）", None),
                                          (long_name, 69.9), (long_name, 69.9), ("已核定小计（1 笔待核对）", 139.8)]
        assert wb.active["A2"].data_type == "s"
        assert wb.active["B3"].data_type == "n" and wb.active["B3"].number_format == "0.00"


@pytest.mark.parametrize("shared_itinerary", [False, True], ids=["transaction", "shared"])
def test_transaction_names_roles_and_annotated_itinerary(shared_itinerary):
    raw = {}
    files = []
    transactions = []
    reason = "现场验收𠀀" * 42
    item = ExpenseItem(id="internal", title="实验耗材", reason=reason, claim_amount_cents=1000,
                       confirmed_amount_cents=0, title_locked=True)
    for tx, (product, roles) in enumerate([("德力西（DELIXI）精密扳手", ["detail", "payment", "itinerary"]),
                                           ("金属弹簧", ["invoice", "other"])], 1):
        hashes = []
        for i, role in enumerate(roles):
            data = f"original {tx}/{i}".encode()
            digest = content_hash(data)
            raw[digest] = data
            shared = role == "itinerary" and shared_itinerary
            if not shared:
                hashes.append(digest)
            ext = "pdf" if role == "itinerary" else "xml" if role == "invoice" else "png"
            src = SourceFile(role=role, original_name="IMG_123." + ext, format=ext, sha256=digest,
                             item_title=product if not i else None, role_review_required=role == "payment",
                             invoice=InvoiceRecord(invoice_no="0"*20, amount_cents=1000) if role == "invoice" else None)
            copy = Copy(content_hash(b"copy"), "appendix") if role == "itinerary" else None
            link = ExpenseAttachment(expense_id=item.id, sha256=digest, transaction_id=None if shared else str(tx))
            files.append(ExportFile(src, link, copy))
        transactions.append(dict(id=str(tx), source_hashes=hashes))
    with ZipFile(BytesIO(export_zip([ExportItem(item, files, transactions)], raw.__getitem__, lambda _: b"copy"))) as z:
        folder = "实验耗材（合报2笔） 0元/"
        paths = [p.removeprefix(folder) for p in z.namelist() if p.startswith(folder) and p != folder]
        assert "第01笔－订单详情－德力西精密扳手.png" in paths
        assert "第01笔－支付记录－德力西精密扳手（待核对）.png" in paths
        assert "第02笔－发票－金属弹簧.xml" in paths and "第02笔－其他材料01－金属弹簧.png" in paths
        trip, = [p for p in paths if "行程单" in p]
        assert trip == ("本事项共用－行程单" if shared_itinerary else "第01笔－行程单－德力西精密扳手") + "（含出行事由）.pdf"
        assert all("现场验收" not in name for name in paths)
        assert content_hash(z.read(folder + trip)) == files[2].copy.sha256
        assert len(paths) == len(files)
        ws = load_workbook(BytesIO(z.read("报销清单.xlsx"))).active
        assert list(ws.values)[1:] == [("实验耗材（合报2笔）\n德力西精密扳手\n金属弹簧", 0), ("申报合计", 0)]
        assert ws["A2"].alignment.wrap_text
        assert all(not re.search("[A-Za-z]", value) for row in ws.values for value in row if isinstance(value, str))


def test_long_transaction_title_truncates_at_utf16_limit_with_reason_marker():
    data = b"original"
    digest = content_hash(data)
    src = SourceFile(sha256=digest, format="pdf", original_name="行程.pdf", role="itinerary",
                     item_title="网约车行程𠀀" * 40)
    item = ExpenseItem(id="long", title="现场出差", reason="参加验收", claim_amount_cents=0)
    link = ExpenseAttachment(expense_id=item.id, sha256=digest)
    entry = ExportItem(item, [ExportFile(src, link, Copy(content_hash(b"copy"), "overlay"))])
    with ZipFile(BytesIO(export_zip([entry], lambda _: data, lambda _: b"copy"))) as archive:
        name, = [p.rsplit("/", 1)[-1] for p in archive.namelist() if p.endswith(".pdf")]
        assert name.startswith("行程单－网约车行程") and name.endswith("（含出行事由）.pdf")
        assert "参加验收" not in name
        assert 95 <= len(name.encode("utf-16-le")) // 2 <= 96


def test_legacy_mixed_itineraries_require_separate_folders_with_their_own_statement(pdf):
    item = ExpenseItem(id="trip", title="合成交通费", category="transport", claim_amount_cents=0)
    blobs, files = {}, []
    statements = {day: pdf(["出行事由说明", day]) for day in ("2026-11-25", "2026-11-26")}
    for index, day in enumerate(["2026-11-25", "2026-11-25", "2026-11-26"]):
        original = pdf(["行程单", str(index)])
        statement = statements[day]
        sha, copy_hash = content_hash(original), content_hash(statement)
        blobs.update({sha: original, copy_hash: statement})
        src = SourceFile(role="itinerary", original_name="行程单.pdf", format="pdf", sha256=sha)
        files.append(ExportFile(src, ExpenseAttachment(expense_id=item.id, sha256=sha), Copy(copy_hash, "standalone")))
    with pytest.raises(ValueError, match="含多份行程单"):
        export_zip([ExportItem(item, files)], blobs.__getitem__, blobs.__getitem__)
    entries = [ExportItem(item.model_copy(update={"id":str(i)}), [f]) for i, f in enumerate(files)]
    # Repeated references to one statement share a member only within their own item.
    entries[0] = ExportItem(entries[0].item, [files[0], files[0]])
    assert files[0].copy.sha256 == files[1].copy.sha256 != files[2].copy.sha256
    with ZipFile(BytesIO(export_zip(entries, blobs.__getitem__, blobs.__getitem__))) as z:
        names = [n for n in z.namelist() if n.endswith("出行事由说明.pdf")]
        assert len(names) == 3
        assert [content_hash(z.read(n)) for n in names] == [f.copy.sha256 for f in files]


def test_itinerary_without_copy_exports_reviewed_original_and_frozen_amount(pdf):
    raw = pdf(["行程单"])
    digest = content_hash(raw)
    item = ExpenseItem(id="trip", title="现场车费", category="transport", claim_amount_cents=2199,
                       confirmed_amount_cents=2199, progress="submitted", submitted_amount_cents=1234)
    src = SourceFile(sha256=digest, original_name="扫描.pdf", format="pdf", role="itinerary", role_review_required=True)
    link = ExpenseAttachment(expense_id=item.id, sha256=digest)
    folder = "现场车费 12.34元/"
    name = folder + "行程单－出行车费（待核对）（原件）.pdf"
    with ZipFile(BytesIO(export_zip([ExportItem(item, [ExportFile(src, link)])], {digest: raw}.__getitem__,
                                    {}.__getitem__))) as archive:
        assert sorted(archive.namelist()) == sorted([folder, name, "报销清单.xlsx"])
        assert content_hash(archive.read(name)) == digest
        sheet = load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active
        assert list(sheet.values) == [("项目", "申报金额"), ("现场车费", 12.34), ("申报合计", 12.34)]


def test_empty_export():
    with ZipFile(BytesIO(export_zip([], {}.__getitem__, {}.__getitem__))) as archive:
        assert archive.namelist() == ["报销清单.xlsx"]
        wb = load_workbook(BytesIO(archive.read("报销清单.xlsx")))
        assert wb.sheetnames == ["报销事项"]
        assert list(wb.active.values) == [("项目", "申报金额"), ("申报合计", 0)]


@pytest.mark.parametrize("mode", ["overlay", "appendix"])
@pytest.mark.parametrize("damaged,kind", [(b"original", "原件"), (b"copy", "行程单副本")])
def test_damaged_bytes_abort_before_zip_entry_is_written(mode, damaged, kind, monkeypatch):
    original_hash, copy_hash = content_hash(b"original"), content_hash(b"copy")
    item = ExpenseItem(id="trip", title="行程", claim_amount_cents=0)
    src = SourceFile(sha256=original_hash, role="itinerary", original_name="行程.pdf", format="pdf")
    entry = ExportFile(src, ExpenseAttachment(expense_id=item.id, sha256=original_hash), Copy(copy_hash, mode))
    blobs = {original_hash: b"original", copy_hash: b"copy"}
    blobs[content_hash(damaged)] = damaged.upper()
    write = ZipFile.writestr
    reads = []

    def read(digest):
        reads.append(digest)
        return blobs[digest]

    def check_write(archive, name, data):
        assert name.endswith("/"), "校验完成前已写入附件"
        return write(archive, name, data)

    monkeypatch.setattr(ZipFile, "writestr", check_write)
    with pytest.raises(ValueError, match=kind + " SHA-256"):
        export_zip([ExportItem(item, [entry])], read, read)
    assert reads == ([original_hash] if damaged == b"original" else [original_hash, copy_hash])


def test_display_cleans_invalid_xml_and_falls_back_without_exposing_filename():
    bad = "测\ufffe试\uffff\x01"
    item = ExpenseItem(id="x", title=bad, claim_amount_cents=0)
    raw = b"raw"
    src = SourceFile(sha256=content_hash(raw), original_name="digital_中文原件.jpg", format="unknown")
    file = ExportFile(src, ExpenseAttachment(expense_id="x", sha256=src.sha256))
    english = item.model_copy(update={"title": "digital 中文原件", "auto_created": True})
    entries = [ExportItem(item, [file]), ExportItem(english, [file])]
    with ZipFile(BytesIO(export_zip(entries, lambda _: raw, lambda _: b""))) as archive:
        sheet = load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active
        assert list(sheet.values)[1:3] == [("测试（待核对）", None), ("报销事项02（待核对）", None)]
        assert not any("digital" in path or "中文原件" in path for path in archive.namelist())
        assert len([p for p in archive.namelist() if p.endswith(".bin")]) == 2
