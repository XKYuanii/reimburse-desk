import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from itertools import permutations
from threading import Event
from zipfile import ZipFile

from openpyxl import load_workbook
from pypdf import PdfReader, PdfWriter
import pytest

from backend.infra.backup import create_backup, restore_backup, verify_backup
from backend.infra.filestore import FileStore
from test_capture_api import capture, long_png, multipart, pair, wait_done


def upload(api, name, data):
    response = multipart(api, "/api/files?group_mode=auto", [("file", name, data)], {}, {})
    assert response.status == 201
    receipt = response.json()
    return wait_done(api, receipt["capture_id"])["expense_id"]


def payment(cents, order=None):
    text = f"付款成功\n支付金额 {cents // 100}.{cents % 100:02d}\n支付时间 2026-11-25"
    return (text + ("\n商户订单号 " + order if order else "")).encode()


def bill(xml, cents, number, order=None):
    data = xml(f"{cents // 100}.{cents % 100:02d}", number)
    return data.replace(b"</EInvoiceData>", ("<Remarks>订单号：" + order + "</Remarks></EInvoiceData>").encode()) if order else data


def get(api, path="/expenses"):
    res = api.request("GET", "/api" + path)
    assert res.status == 200
    return res.json()


def change(api, path, body=None, method="POST", status=200):
    res = api.request(method, "/api" + path, body=body)
    assert res.status == status, res.data
    return res.json()


def decide(api, suggestion, action):
    return change(api, "/bundle/suggestions/" + suggestion["id"] + "/" + action)


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_shuffled_uploads_group_once(api, xml, order):
    files = [("pay.png", payment(6990, "TEST00123")),
             ("detail.png", "订单详情\n商品名称：合成零件\n订单编号 TEST00123\n商品总价 70.00".encode()),
             ("bill.xml", bill(xml, 7000, "0"*19+"1", "TEST00123"))]
    for index in order:
        upload(api, *files[index])
    item, = get(api)
    t, = item["transactions"]
    assert item["title"] == "合成零件"
    assert [a["sha256"] for a in item["attachments"]] == sorted(sha256(data).hexdigest() for _, data in files)
    assert len(t["source_hashes"]) == 3 and t["invoice_cents"] == 7000
    assert item["confirmed_amount_cents"] == 6990 and item["status"]["light"] == "green"
    assert not get(api, "/bundle/suggestions")


def test_one_order_with_installments_and_duplicate_receipt_exports_once(api, xml):
    order = "ORDER0099"
    first = payment(3000, order) + "\n交易单号 FLOW0001".encode()
    second = payment(4000, order) + "\n交易单号 FLOW0002".encode()
    duplicate = second + b"\ncopy"
    detail = ("订单详情\n订单编号 "+order+"\n商品总价 70.00").encode()
    invoice = bill(xml, 7000, "8"*20, order)
    for name, data in [("first.png", first), ("detail.png", detail), ("bill.xml", invoice),
                       ("second.png", second), ("copy.png", duplicate)]:
        upload(api, name, data)
    item, = get(api)
    assert item["confirmed_amount_cents"] == 7000 and item["status"]["light"] == "green"
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        names = [n for n in archive.namelist() if n.endswith((".xml",".png"))]
        assert len({n.split("/")[0] for n in names}) == 1
        assert sorted(archive.read(n) for n in names) == sorted([first, second, duplicate, detail, invoice])
        assert list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)[1:][0][1] == 70


def test_independent_complete_orders_keep_two_folders_and_rows(api, xml):
    for n in (1, 2):
        order = f"ORDER000{n}"
        suffix = ("\n商户名称 合成商户\n商品名称 合成纸盒").encode()
        upload(api, "pay.png", payment(1600, order) + suffix)
        upload(api, "detail.png", ("订单详情\n订单号 "+order+"\n商品总价 16.00").encode() + suffix)
        upload(api, "bill.xml", bill(xml, 1600, str(n)*20, order))
    assert len(get(api)) == 2 and not get(api, "/bundle/suggestions")
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        assert len([n for n in archive.namelist() if n.endswith("/")]) == 2
        assert [r[1] for r in list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)[1:]] == [16,16,32]


@pytest.mark.parametrize("reverse", [False, True])
def test_queue_drains_before_uniqueness_decision(tmp_path, xml, reverse):
    from backend.infra.service import Service
    from conftest import FakeOCR
    service = Service(tmp_path, FakeOCR(), None)
    service.initialize()
    p = payment(7000, "TESTOPEN01") + "\n商户全称：合成商户\n商品名称：合成精密支架".encode()
    def invoice(number, title, seller):
        fields = f"<SellerName>{seller}</SellerName><ItemName>{title}</ItemName></EInvoiceData>"
        return xml("70.00", number).replace(b"</EInvoiceData>", fields.encode())
    blobs = [("pay.png", p), ("a.xml", invoice("5"*20, "合成精密支架", "合成商户")),
             ("b.xml", invoice("6"*20, "百货", "别家商户"))]
    if reverse:
        blobs.reverse()
    for n, (name, data) in enumerate(blobs):
        service.capture_file(data, name, f"batch-{n}", device_id=None, group_mode="auto")
    assert service.process_next_job() and service.process_next_job()
    assert len(service.items()) == 2
    assert service.process_next_job()
    assert len(service.items()) == 3
    choices = service.suggestions()
    assert len(choices) == 2 and all(c["kind"] == "bind" and "存在其他候选" in c["missing"] for c in choices)


def test_multi_order_stale_and_actual_claim(api, xml):
    vendor = "合成实验用品供应"
    pays = [payment(cents, f"SYNTHETIC{n:04d}") + ("\n商户全称：" + vendor).encode()
            for n, cents in enumerate((3000, 3000, 990))]
    for data in pays:
        upload(api, "payment.png", data)
    statement = "充值明细\n2026-11-25 充值 ¥30.00\n2026-11-25 充值 ¥9.90".encode()
    upload(api, "statement.png", statement)
    invoice = xml().replace(b"</EInvoiceData>", ("<SellerName>"+vendor+"有限公司</SellerName></EInvoiceData>").encode())
    upload(api, "invoice.xml", invoice)
    card, = get(api, "/bundle/suggestions")
    assert card["kind"] == "multi_order" and len(card["members"]) == 5
    assert (card["paid_cents"], card["invoice_cents"], card["delta_cents"]) == (6990, 7000, 10)
    owner = card["members"][1]["expense_id"]
    change(api, "/expenses/"+owner, {"title":"已核对的合成订单"}, "PATCH")
    change(api, "/bundle/suggestions/"+card["id"]+"/confirm", status=409)
    fresh, = get(api, "/bundle/suggestions")
    assert fresh["id"] != card["id"]
    item = get(api, "/expenses/"+decide(api, fresh, "confirm")["expense_id"])
    assert item["status"]["light"] == "green" and not item["payment_warning"]
    assert item["claim_amount_cents"] == item["confirmed_amount_cents"] == 6990
    assert sorted(t["paid_cents"] for t in item["transactions"]) == [990, 3000, 3000]
    assert item["invoice_total_cents"] == 7000
    assert not any(t["invoice_cents"] for t in item["transactions"])
    assert {a["sha256"] for a in item["attachments"] if a["transaction_id"] is None} == {
        sha256(statement).hexdigest(), sha256(invoice).hexdigest()}
    with ZipFile(BytesIO(api.request("GET","/api/export").data)) as archive:
        assert list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)[-1][1] == 69.90
        assert {sha256(archive.read(n)).digest() for n in archive.namelist() if n.endswith((".xml", ".png"))} == {
            sha256(data).digest() for data in [*pays, statement, invoice]}


def test_ambiguous_multi_order_shows_one_option_and_remembers_the_declined_members(api, xml):
    for i in range(3):
        upload(api, "payment.png", payment(3500, f"SYNTHA00{i}") + "\n商户全称：合成供应商".encode())
    invoice = xml().replace(b"</EInvoiceData>", "<SellerName>合成供应商</SellerName></EInvoiceData>".encode())
    upload(api, "invoice.xml", invoice)
    declined = set()
    for remaining in (3, 2, 1):
        groups = [c for c in get(api, "/bundle/suggestions") if c["kind"] == "multi_order"]
        card, = groups
        assert ("还有其他订单组合，请核对各笔实付" in card["missing"]) == (remaining > 1)
        assert card["id"] not in declined
        declined.add(card["id"])
        decide(api, card, "reject")
    assert not any(c["kind"] == "multi_order" for c in get(api, "/bundle/suggestions"))


def test_statement_groups_verified_rows_before_the_shared_invoice_arrives(api, xml):
    for n, cents in enumerate([1200, 800]):
        upload(api, "pay.png", payment(cents, f"TEST000{n}") + "\n商户名称 合成商户".encode())
    upload(api, "detail.png", "充值明细\n2026-11-25 充值 ¥12.00\n2026-11-25 充值 ¥8.00".encode())
    first, = get(api, "/bundle/suggestions")
    assert first["kind"] == "multi_order" and first["paid_cents"] == 2000
    decide(api, first, "confirm")
    upload(api, "bill.xml", xml("20.00").replace(b"</EInvoiceData>", "<SellerName>合成商户</SellerName></EInvoiceData>".encode()))
    late, = get(api, "/bundle/suggestions")
    assert late["payment_count"] == 2
    decide(api, late, "confirm")
    item, = get(api)
    assert item["status"]["light"] == "green" and item["confirmed_amount_cents"] == 2000
    assert len(item["transactions"]) == 2 and len(item["attachments"]) == 4


def test_declined_group_stays_declined_after_duplicate_capture(api, xml):
    for i in (0, 1):
        upload(api, "pay.png", payment(3500, f"SYNTH000{i}") + "\n商户全称：合成供应商".encode())
    invoice = xml().replace(b"</EInvoiceData>", "<SellerName>合成供应商</SellerName></EInvoiceData>".encode())
    upload(api, "bill.xml", invoice)
    card, = get(api, "/bundle/suggestions")
    assert card["kind"] == "multi_order"
    decide(api, card, "reject")
    upload(api, "same.xml", invoice)
    assert all(c["kind"] != "multi_order" for c in get(api, "/bundle/suggestions"))
    change(api, "/bundle/suggestions/"+card["id"]+"/confirm", status=409)


@pytest.mark.parametrize("cents", [[1330,1280,1130], [1099]])
def test_trip_group_confirmation_and_duplicate_pdf(api, pdf, xml, cents, tmp_path):
    total = sum(cents)
    order = "TRIP0000" if len(cents) == 1 else None
    lines = ["滴滴行程单", "行程期间：2026-11-25 至 2026-11-25", f"共{len(cents)}笔行程 合计{total/100:.2f}元"]
    pos = [(20, 300), (20, 280), (20, 260)]
    if order:
        lines.append("订单号："+order)
        pos.append((20,245))
    for i, row in enumerate([["序号", "上车时间", "金额"],
                             *[[str(i+1), "11-25 06:00", f"{v/100:.2f}"] for i,v in enumerate(cents)]]):
        lines.extend(row)
        pos.extend((x, 230-20*i) for x in (20,110,310))
    trip = pdf(lines, positions=pos)
    upload(api, "trip.pdf", trip)
    upload(api, "duplicate.pdf", trip)
    upload(api, "ride.xml", bill(xml,total,"7"*20,order).replace(
        b"</EInvoiceData>", "<ItemName>客运服务费</ItemName></EInvoiceData>".encode()))
    for n, value in enumerate(reversed(cents)):
        upload(api,"pay.png",payment(value,f"TRIP000{n}") + "\n商品名称：滴滴出行车费".encode())
    card, = get(api,"/bundle/suggestions")
    assert card["kind"] == "trip" and [r["amount_cents"] for r in card["rows"]] == cents
    assert all(item["status"]["light"] == "red" for item in get(api))
    owner = decide(api,card,"confirm")["expense_id"]
    item = get(api, "/expenses/"+owner)
    assert len(item["attachments"]) == len(cents)+2 and len(item["transactions"]) == len(cents)
    assert item["confirmed_amount_cents"] == total and item["status"]["light"] == "red"
    assert set(item["status"]["missing"]) == {"reason", "itinerary_copy"}
    assert not get(api, "/bundle/suggestions")
    change(api, "/bundle/suggestions/"+card["id"]+"/confirm", status=409)
    target = api.expense("合成候选事项", total, expense_date="2026-11-25")
    hashes = {a["sha256"] for a in item["attachments"]}
    assert hashes.isdisjoint(f["sha256"] for f in api.request("GET", target + "/candidates").json())
    assert {
        r["file"]["sha256"]: r["owner_ids"]
        for r in api.request("GET", target + "/material-options").json()
        if r["file"]["sha256"] in hashes
    } == {h: [owner] for h in hashes}
    for h in hashes:
        assert api.request("PUT", target + "/attachments/" + h).status == 409
    late = upload(api, "late.png", "订单详情\n订单编号 TRIP0000\n商品名称：合成补充材料".encode())
    assert late != owner and {a["sha256"] for a in get(api, "/expenses/" + owner)["attachments"]} == hashes
    assert all(owner not in {m["expense_id"] for m in c["members"]} for c in get(api, "/bundle/suggestions"))
    from backend.infra.bundle_assist import Candidates
    from backend.infra.db import Database
    with Database(tmp_path / "data/reimburse.sqlite3").transaction() as db:
        assert all(t.expense_id != owner for t in Candidates.read(db).transactions.values())
    path = "/expenses/" + owner
    change(api, path + "/itineraries/reason", {"reason": "样件验收", "expected_reason": "", "mode": "overlay"})
    assert get(api, path)["status"]["light"] == "green"
    change(api, path, {"reason": "样件复验"}, "PATCH")
    assert get(api, path)["status"]["missing"] == ["itinerary_copy"]
    assert api.request("PUT", target + "/attachments/" + sha256(trip).hexdigest()).status == 409
    from test_progress import progress
    progress(api, "submitted" if len(cents) == 1 else "reimbursed", get(api, path))
    assert hashes.isdisjoint(r["file"]["sha256"] for r in api.request("GET", target + "/material-options").json())
    sealed = get(api, path)
    change(api, path + "/itineraries/reason", {"reason": "新事由", "expected_reason": "样件复验"}, status=409)
    assert get(api, path) == sealed and sealed["submitted_amount_cents"] == total


def test_decision_merge_split_seal_and_export(api, xml):
    upload(api, "receipt.png", payment(6990))
    upload(api, "invoice.xml", bill(xml, 7000, "0"*19+"3"))
    card, = get(api, "/bundle/suggestions")
    assert card["kind"] == "bind"
    owner = decide(api, card, "confirm")["expense_id"]
    path = "/expenses/" + owner
    item = get(api, path)
    assert item["confirmed_amount_cents"] == 6990
    change(api, path, {"title":"手工摘要"}, "PATCH")
    assert get(api, path)["title_locked"]
    change(api, path + "/seal", {"sealed":True}, "PUT")
    second = upload(api, "second.png", payment(2780,"ORDER0002"))
    assert get(api,"/bundle/suggestions") == []
    change(api, "/expenses/merge", {"expense_ids":[owner, second]}, status=409)
    change(api, path + "/seal", {"sealed":False}, "PUT")
    assert get(api,"/bundle/suggestions") == []
    change(api,"/expenses/merge",{"expense_ids":[owner, second]})
    item = get(api,path)
    assert item["confirmed_amount_cents"] == 9770 and item["title"] == "手工摘要"
    assert len(item["transactions"]) == 2
    with ZipFile(BytesIO(api.request("GET","/api/export").data)) as z:
        assert "manifest.json" not in z.namelist()
        wb = load_workbook(BytesIO(z.read("报销清单.xlsx")))
        assert list(wb.active.values)[1:] == [
            ("手工摘要（合报2笔）\n报销事项01\n报销事项02", 97.70), ("申报合计", 97.70)]
        assert sum(t["invoice_cents"] or 0 for t in item["transactions"]) == 7000
        for n, t in enumerate(item["transactions"], 1):
            files = [p for p in z.namelist() if f"/第{n:02d}笔－" in p]
            assert sorted(sha256(z.read(p)).hexdigest() for p in files) == sorted(t["source_hashes"])
    tx = next(t for t in item["transactions"] if t["paid_cents"] == 2780)
    change(api,path + "/transactions/" + tx["id"] + "/split")
    assert get(api,path)["confirmed_amount_cents"] == 6990
    assert get(api,"/bundle/suggestions") == []
    invoice = next(t for t in item["transactions"] if t["invoice_cents"])
    sha = next(s for s in invoice["source_hashes"] if get(api, "/files/" + s)["role"] == "invoice")
    new = change(api,path + "/attachments/" + sha + "/split")["expense_id"]
    assert get(api,"/expenses/"+new)["confirmed_amount_cents"] is None
    assert get(api,"/bundle/suggestions") == []
    change(api,"/expenses/merge",{"expense_ids":[owner,new]})
    assert get(api,path)["confirmed_amount_cents"] is None


def test_cross_platform_batch_annotation(api, pdf, xml):
    for num, (platform, cents) in enumerate([("滴滴",1099), ("曹操",3740)]):
        order = f"RIDE000{num}"
        upload(api,"pay.png",payment(cents,order))
        trip = pdf([platform+"行程单", "2026-11-25", "订单编号 "+order, f"合计 {cents/100:.2f}"])
        upload(api,"ride.pdf",trip)
        upload(api,"bill.xml",bill(xml,cents,str(num+1).zfill(20),order))
    assert not get(api, "/bundle/suggestions")
    items = get(api)
    assert len(items) == 2
    conflict = change(api, "/expenses/merge", {"expense_ids":[i["id"] for i in items]}, status=409)
    assert "不同行程单" in conflict["detail"]
    companions_by_copy = {}
    for item in items:
        path = "/expenses/" + item["id"]
        generated = change(api, path + "/itineraries/reason",
                           {"reason":"合成业务出行", "expected_reason":"", "mode":"appendix"})
        digest, = generated
        assert generated[digest]["mode"] == "appendix"
        companions_by_copy[generated[digest]["sha256"]] = sorted(
            a["sha256"] for a in item["attachments"] if a["sha256"] != digest)
        preview = api.request("GET", "/api"+path+"/attachments/"+digest+"/preview?copy_hash="+generated[digest]["sha256"])
        assert "合成业务出行" in PdfReader(BytesIO(preview.data)).pages[-1].extract_text()
        assert get(api, path)["status"]["light"] == "green"
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        rows = list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)
        assert sorted(r[1] for r in rows[1:-1]) == [10.99, 37.40] and rows[-1][1] == 48.39
        trips = [n for n in archive.namelist() if n.endswith("（含出行事由）.pdf")]
        assert len({n.split("/")[0] for n in trips}) == len(trips) == 2
        for name in trips:
            assert "合成业务出行" not in name.rsplit("/", 1)[-1]
            folder = name.split("/")[0] + "/"
            other_files = [n for n in archive.namelist() if n.startswith(folder) and n not in (folder, name)]
            copy_hash = sha256(archive.read(name)).hexdigest()
            assert sorted(sha256(archive.read(n)).hexdigest() for n in other_files) == companions_by_copy.pop(copy_hash)
        assert not companions_by_copy


def test_late_strong_evidence_respects_seal_edit_and_split(api, xml):
    order = "SYNTH0023"
    owner = upload(api, "receipt.png", payment(7000, order))
    path = "/expenses/" + owner
    change(api, path, {"title": "手工指定名称"}, "PATCH")
    change(api, path + "/seal", {"sealed": True}, "PUT")
    bill_id = upload(api, "bill.xml", bill(xml, 7000, "9"*20, order))
    assert bill_id != owner and get(api, "/bundle/suggestions") == []
    change(api, path + "/seal", {"sealed": False}, "PUT")
    item, = get(api)
    assert item["id"] == owner and item["title"] == "手工指定名称"
    receipt = sha256(payment(7000, order)).hexdigest()
    change(api, path + "/attachments/" + receipt + "/split")
    upload(api, "detail.png", ("订单详情\n商品名称：合成支架\n订单编号 " + order).encode())
    items = get(api)
    assert len(items) == 2 and not get(api, "/bundle/suggestions")
    assert not any(len(i["transactions"][0]["source_hashes"]) == 3 for i in items)
    assert get(api, path)["title"] == "手工指定名称"



def test_two_purchases_split_and_persist_through_hot_restore(api, xml, tmp_path):
    from backend.infra.backup import create_backup, restore_backup
    from backend.infra.service import Service
    ids = []
    for n, cents in enumerate([2780, 3880]):
        order = f"SHOP000{n}"
        upload(api, "pay.png", payment(cents, order))
        ids.append(upload(api, "bill.xml", bill(xml, cents, str(n + 1).zfill(20), order)))
    target = change(api, "/expenses/merge", {"expense_ids": ids})["expense_id"]
    item = get(api, "/expenses/" + target)
    assert item["confirmed_amount_cents"] == 6660
    first, second = item["transactions"]
    change(api, f"/expenses/{target}/transactions/{first['id']}/split")
    assert sorted(i["confirmed_amount_cents"] for i in get(api)) == [2780, 3880]
    assert not get(api, "/bundle/suggestions")
    restored = tmp_path / "restore"
    restore_backup(create_backup(tmp_path / "data", tmp_path / "snapshot.zip"), restored)
    service = Service(restored, None, None)
    service.initialize()
    assert not service.suggestions()
    assert sorted(i["confirmed_amount_cents"] for i in service.items()) == [2780, 3880]


def test_restored_v9_preserves_shared_allocations_and_user_fields(api, tmp_path):
    from contextlib import closing
    import sqlite3
    from backend.infra.backup import create_backup, restore_backup
    from backend.infra.service import Service

    shared = api.add("shared.png", payment(7000))
    for n, cents in enumerate([3000,4000]):
        api.attach(api.expense(f"手工分摊{n}", cents, reason="合成事由"), shared, cents)
    # Strip precisely the additions to the v9 schema before backing up the live WAL database.
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db, db:
        db.execute("DROP INDEX attachments_by_transaction")
        db.execute("ALTER TABLE attachments DROP COLUMN transaction_id")
        for field in ("title_locked","category_locked","reason_locked","sealed"):
            db.execute(f"ALTER TABLE expenses DROP COLUMN {field}")
        db.execute("DROP TABLE transactions")
        db.execute("DROP TABLE bundle_rejections")
        db.execute("PRAGMA user_version=9")
    restored = tmp_path / "restored-v9"
    restore_backup(create_backup(tmp_path / "data", tmp_path / "v9.zip"), restored)
    service = Service(restored, None, None)
    service.initialize()
    service.initialize()
    assert [(i["confirmed_amount_cents"],i["attachments"][0]["allocation_cents"],len(i["transactions"]))
            for i in service.items()] == [(3000,3000,1),(4000,4000,1)]
    assert all(i["title_locked"] and i["reason_locked"] for i in service.items())
    with service.db.transaction() as db:
        from backend.infra.db import SCHEMA_VERSION
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("operation", ["seal", "split"])
def test_duplicate_payment_cannot_be_claimed_in_two_items(api, operation):
    a = payment(7000, "ORDER001") + "\n支付单号 FLOW0001".encode()
    b = payment(7000, "order001") + "\n支付单号 FLOW0001".encode() + "\n合成备注".encode()
    owner = upload(api, "a.png", a)
    path = "/expenses/" + owner
    if operation == "seal":
        change(api, path + "/seal", {"sealed": True}, "PUT")
        other = upload(api, "b.png", b)
    else:
        upload(api, "b.png", b)
        item, = get(api)
        assert item["confirmed_amount_cents"] == 7000
        other = change(api, "/expenses/" + item["id"] + "/attachments/" + sha256(b).hexdigest() + "/split")["expense_id"]
    items = get(api)
    assert len(items) == 2 and get(api, "/bundle/suggestions") == []
    assert all(i["confirmed_amount_cents"] is None and "跨事项重复实付" in i["payment_warning"] for i in items)
    for suffix, expected_ids in [("", {item["id"] for item in items}), ("?item_id=" + other, {other})]:
        with ZipFile(BytesIO(api.request("GET", "/api/export" + suffix).data)) as archive:
            assert "manifest.json" not in archive.namelist()
            rows = list(load_workbook(BytesIO(archive.read("报销清单.xlsx")))["报销事项"].values)
            assert len(rows[1:-1]) == len(expected_ids)
            assert all(title.endswith("（待核对）") and amount is None for title, amount in rows[1:-1])
            assert rows[-1] == ("申报合计", "待核对")
            expected = {h for i in items if i["id"] in expected_ids for t in i["transactions"] for h in t["source_hashes"]}
            assert {sha256(archive.read(n)).hexdigest() for n in archive.namelist() if n.endswith(".png")} == expected
    assert api.request("DELETE", "/api/expenses/" + other).status == 204
    assert get(api)[0]["confirmed_amount_cents"] == 7000


def test_manual_attachment_distinguishes_same_amount_orders(api, xml):
    owner = upload(api, "a.png", payment(7000, "ORDER001"))
    path = "/api/expenses/" + owner
    api.attach(path, api.add("invoice.xml", bill(xml, 7000, "1"*20, "ORDER001")))
    api.attach(path, api.add("detail.png", "订单详情\n订单编号 ORDER001".encode()))
    assert get(api)[0]["status"]["light"] == "green"
    api.attach(path, api.add("b.png", payment(7000, "ORDER002")))
    item, = get(api)
    assert [t["paid_cents"] for t in item["transactions"]] == [7000, 7000]
    assert item["confirmed_amount_cents"] == 14000 and item["status"]["light"] == "red"


def test_allocations_merge_and_transaction_export(api, xml, tmp_path):
    import sqlite3
    from contextlib import closing

    paths = [api.expense("合成分摊", cents) for cents in (3000, 4000)]
    shared = api.add("pay.png", payment(7000))
    for n, path in enumerate(paths):
        api.attach(path, shared)
        api.attach(path, api.add("bill.xml", bill(xml, 3000 + n*1000, str(n+1)*20)))
    assert all("跨事项重复实付" in i["payment_warning"] for i in get(api))
    for path, cents in zip(paths, (3000, 4001)):
        api.attach(path, shared, cents)
    assert all(i["confirmed_amount_cents"] is None for i in get(api))
    api.attach(paths[1], shared, 4000)
    assert [(i["confirmed_amount_cents"], i["transactions"][0]["paid_cents"],
             i["transactions"][0]["original_paid_cents"]) for i in get(api)] == [(3000,3000,7000), (4000,4000,7000)]
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        sheet = load_workbook(BytesIO(archive.read("报销清单.xlsx")))["报销事项"]
        assert list(sheet.values)[1:] == [("合成分摊", 30), ("合成分摊", 40), ("申报合计", 70)]
        assert [sha256(archive.read(n)).hexdigest() for n in archive.namelist() if n.endswith(".png")] == [shared, shared]
    change(api, "/expenses/merge", {"expense_ids": [path.split("/")[-1] for path in paths]})
    merged, = get(api)
    tx, = merged["transactions"]
    assert merged["confirmed_amount_cents"] == tx["paid_cents"] == tx["invoice_cents"] == 7000
    assert len(tx["source_hashes"]) == 3
    with closing(sqlite3.connect(tmp_path / "data/reimburse.sqlite3")) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not db.execute("""SELECT 1 FROM attachments a JOIN transactions t ON t.id=a.transaction_id
                                 WHERE a.expense_id!=t.expense_id""").fetchall()


def test_stale_bind_cannot_absorb_new_transactions(api):
    a = upload(api, "pay.png", payment(1000, "ORDER001"))
    b = upload(api, "detail.png", "订单详情\n商品总价 10.00\n下单时间 2026-11-25".encode())
    old, = get(api, "/bundle/suggestions")
    assert old["kind"] == "bind"
    c = upload(api, "pay.png", payment(3000, "ORDER003"))
    change(api, "/expenses/merge", {"expense_ids": [b,c]})
    change(api, "/bundle/suggestions/" + old["id"] + "/confirm", status=409)
    assert {i["id"] for i in get(api)} == {a, b}


def test_shared_payment_preserves_rejection_scope(api):
    pay = payment(1000, "ORDER001")
    a = upload(api, "a.png", pay)
    supporting = "订单详情\n商品总价 10.00\n下单时间 2026-11-25".encode()
    b = upload(api, "b.png", supporting)
    card, = get(api, "/bundle/suggestions")
    decide(api, card, "reject")
    second = upload(api, "second.png", payment(3000, "ORDER003"))
    change(api, "/expenses/merge", {"expense_ids": [a, second]})
    for path in ("/api/expenses/" + a, api.expense("合成分摊", 500)):
        api.attach(path, sha256(pay).hexdigest(), 500)
    detail = api.add("detail.png", "订单详情\n商户单号 ORDER003".encode())
    api.attach("/api/expenses/" + b, detail)
    items = {i["id"]: i for i in get(api)}
    assert len(items) == 3 and len(items[a]["transactions"]) == 2
    assert items[b]["transactions"][0]["source_hashes"] == sorted((detail, sha256(supporting).hexdigest()))
    assert not get(api, "/bundle/suggestions")


@pytest.mark.parametrize("labels", [("交易单号 TXN00001","商户单号 SHOP0001"), ("商户单号 SHOP0001","交易单号 TXN00001")])
def test_business_order_links_support_regardless_of_label_order(api, labels):
    data = payment(7000) + ("\n" + " ".join(labels)).encode()
    upload(api, "pay.png", data)
    record = get(api, "/files/" + sha256(data).hexdigest())
    assert (record["order_no"], record["payment_no"]) == ("SHOP0001", "TXN00001")
    assert {f["value"] for f in record["extracted_facts"] if f["field"] == "order_no"} == {"SHOP0001"}
    upload(api, "detail.png", "订单详情\n商户单号 SHOP0001".encode())
    item, = get(api)
    tx, = item["transactions"]
    assert len(tx["source_hashes"]) == 2 and not get(api, "/bundle/suggestions")


def test_old_window_dirty_patch_preserves_current_locks(api):
    path = "/expenses/" + upload(api, "pay.png", payment(7000))
    change(api, path, {"title": "已核标题", "title_locked": True, "amount_locked": True}, "PATCH")
    change(api, path, {"reason": "补记事由", "reason_locked": True, "expected_reason": ""}, "PATCH")
    item = get(api, path)
    assert item["title"] == "已核标题" and item["title_locked"] and item["amount_locked"]
    assert item["reason"] == "补记事由" and item["reason_locked"]


def test_delete_unattached_capture_shared_ocr_and_reimport(server, tmp_path):
    root = tmp_path / "data"
    store = FileStore(root)
    png = long_png()
    staged = store.path(store.ocr_staging, sha256(png).hexdigest())
    with server(start_worker=False) as api:
        token = pair(api)["token"]
        for cid in ("one", "two"):
            assert capture(api, cid, cid.encode(), token=token, companion=png).status == 201
        for cid in ("one", "two"):
            digest = sha256(cid.encode()).hexdigest()
            path = "/api/files/" + digest
            assert api.request("DELETE", path).status == 204
            assert api.request("DELETE", path).status == 404
            assert api.request("GET", "/api/captures/" + cid).status == 404
            assert not store.path(store.originals, digest).exists()
            assert staged.exists() == (cid == "one")
        with closing(sqlite3.connect(root / "reimburse.sqlite3")) as db:
            assert not db.execute("SELECT 1 FROM recognition_jobs").fetchall()
        fresh = capture(api, "one", b"one", token=token, name="重传.png")
        assert fresh.status == 201
        receipt = fresh.json()
        assert receipt["job_status"] == "queued" and not receipt["deduplicated"] and not receipt["file_reused"]
    with server() as api:
        assert wait_done(api, "one")["original_name"] == "重传.png"


def test_delete_prunes_only_unedited_auto_draft_and_forgets_rejection(api):
    first = payment(1000, "ORDER001")
    first_id = upload(api, "a.png", first)
    other = "订单详情\n商品总价 10.00\n下单时间 2026-11-25".encode()
    other_id = upload(api, "b.png", other)
    card, = get(api, "/bundle/suggestions")
    decide(api, card, "reject")
    assert api.request("DELETE", "/api/files/" + sha256(first).hexdigest()).status == 204
    assert api.request("GET", "/api/expenses/" + first_id).status == 404
    assert not get(api, "/bundle/suggestions")
    upload(api, "重新识别.png", first)
    assert len(get(api, "/bundle/suggestions")) == 1
    change(api, "/expenses/" + other_id, {"reason": "保留手工事由", "reason_locked": False}, "PATCH")
    assert api.request("DELETE", "/api/files/" + sha256(other).hexdigest()).status == 204
    kept = get(api, "/expenses/" + other_id)
    assert not kept["attachments"] and not kept["transactions"]
    assert kept["reason"] == "保留手工事由" and not kept["reason_locked"]


def test_delete_payment_recalculates_manual_item_and_other_order_claim(api, xml):
    first, other = [api.expense(title, 100) for title in ("手工事项", "另一事项")]
    data = payment(7000, "SAMEORDER01") + "\n支付单号 FLOW0001".encode()
    pay = api.add("pay.png", data)
    for digest in (pay, api.add("invoice.xml", xml()), api.add("detail.png", "订单详情".encode())):
        api.attach(first, digest)
    assert api.request("GET", first).json()["status"]["light"] == "green"
    duplicate = api.add("another.png", data + b"\ncopy")
    api.attach(other, duplicate)
    assert all("跨事项重复实付" in i["payment_warning"] for i in get(api))
    assert api.request("DELETE", "/api/files/" + duplicate).status == 204
    recovered = api.request("GET", first).json()
    assert recovered["confirmed_amount_cents"] == 7000 and recovered["status"]["light"] == "green"
    assert not api.request("GET", other).json()["transactions"]
    assert api.request("DELETE", "/api/files/" + pay).status == 204
    kept = api.request("GET", first).json()
    assert kept["confirmed_amount_cents"] is None and kept["claim_amount_cents"] == 100
    assert kept["payment_state"] == "missing" and kept["status"]["light"] == "red"


def test_material_review_requires_all_linked_expenses_to_be_unsealed(api, number):
    digest = api.add("共享.bin", b"shared")
    path = "/api/files/" + digest
    owners = [api.expense(title, 100) for title in ("一", "二")]
    for owner in owners:
        api.attach(owner, digest)
    edits = [("/role", {"role": "detail"}), ("/invoice", {"invoice_no": number, "amount_cents": 100})]
    before = api.request("GET", path).json()
    assert api.request("PUT", owners[1] + "/seal", body={"sealed": True}).status == 200
    for suffix, body in edits:
        rejected = api.request("PATCH", path + suffix, body=body)
        assert rejected.status == 409 and rejected.json()["detail"] == "已封板事项包含此材料，请先解封后再修改"
        assert api.request("GET", path).json() == before
    assert api.request("PUT", owners[1] + "/seal", body={"sealed": False}).status == 200
    for suffix, body in edits:
        assert api.request("PATCH", path + suffix, body=body).status == 200
    assert api.request("GET", path).json()["invoice"]["invoice_no"] == number


def test_seal_protects_shared_original_and_copy_then_delete_and_hot_restore(api, pdf, tmp_path):
    root = tmp_path / "data"
    store = FileStore(root)
    data = pdf(["曹操出行行程单", "2026-11-25", "合计 70.00元"])
    trip = api.add("行程单.pdf", data)
    keep = api.add("保留.bin", b"keep")
    owners = [api.expense(title, 7000, category="transport", reason="现场") for title in ("一", "二")]
    for owner in owners:
        api.attach(owner, trip)
    annotated = api.request("POST", owners[0] + "/attachments/" + trip + "/reason",
                            body={"mode": "appendix", "expected_reason": "现场"})
    assert annotated.status == 200
    derived = store.path(store.derived, annotated.json()["sha256"])
    original = store.path(store.originals, trip)
    assert api.request("PUT", owners[1] + "/seal", body={"sealed": True}).status == 200
    before = get(api)
    rejected = api.request("DELETE", "/api/files/" + trip)
    assert rejected.status == 409 and rejected.json()["detail"] == "已封板事项包含此材料，请先解封后再删除"
    assert get(api) == before and original.read_bytes() == data and derived.is_file()
    assert api.request("PUT", owners[1] + "/seal", body={"sealed": False}).status == 200
    assert api.request("DELETE", "/api/files/" + trip).status == 204
    assert not derived.exists() and not original.exists()
    snapshot = create_backup(root, tmp_path / "after-delete.zip")
    report = verify_backup(snapshot)
    assert report["ok"] and report["counts"] == {"originals": 1, "derived": 0, "ocr_staging": 0}
    restored = tmp_path / "restored"
    assert restore_backup(snapshot, restored)["ok"]
    assert FileStore(restored).original(keep) == b"keep"
    with closing(sqlite3.connect(restored / "reimburse.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM expenses").fetchone() == (2,)
        assert not db.execute("SELECT 1 FROM transactions").fetchall()


def test_delete_while_recognizing_cannot_write_into_reimport(tmp_path):
    from backend.infra.service import Service

    started, finish = Event(), Event()
    class PausedOCR:
        def recognize(self, path):
            started.set()
            assert finish.wait(5)
            return "支付成功\n实付10.00"

    service = Service(tmp_path / "data", PausedOCR(), None)
    service.initialize()
    receipt, _ = service.capture_file(b"same", "旧.png", "old", device_id=None, group_mode="auto")
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(service.process_next_job)
        try:
            assert started.wait(5)
            service.delete_file(receipt.sha256)
            fresh, created = service.capture_file(b"same", "新.png", "new", device_id=None, group_mode="auto")
            assert created and not fresh.file_reused
        finally:
            finish.set()
        assert worker.result()
    assert not service.items() and service.get_capture("new").job_status == "queued"
    assert service.process_next_job()
    assert service.items()[0]["confirmed_amount_cents"] == 1000


def test_delete_refuses_redirected_shard_before_modifying_index(api, tmp_path):
    store = FileStore(tmp_path / "data")
    digest = api.add("材料.bin", b"safe")
    shard = store.path(store.originals, digest).parent
    outside = tmp_path / "outside-workspace"
    shard.rename(outside)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(shard))
    else:
        shard.symlink_to(outside, target_is_directory=True)
    assert api.request("DELETE", "/api/files/" + digest).status == 422
    assert get(api, "/files/" + digest)["sha256"] == digest
    assert (outside / digest).read_bytes() == b"safe"


def test_manual_shared_scope_amount_confirmation_export_and_split(api, xml):
    path = api.expense("合成多笔事项", 0).removeprefix("/api")
    pays = [api.add("pay.png", payment(cents, f"FAKEPAY{i:04}")) for i, cents in enumerate([3000, 3000, 990])]
    invoice = api.add("sample.xml", xml())
    detail = api.add("detail.png", "订单详情\n商品名称：合成充值明细".encode())
    for sha in [*pays, invoice, detail]:
        record = get(api, "/files/" + sha)
        change(api, path + "/attachments/" + sha, {"expected_role": record["role"]}, "PUT")
    item = get(api, path)
    assert len(item["transactions"]) == 3 and len(item["attachments"]) == 5
    assert {a["sha256"] for a in item["attachments"] if a["transaction_id"] is None} == {detail, invoice}
    assert item["confirmed_amount_cents"] == item["review_amount_cents"] == 6990
    assert item["invoice_total_cents"] == 7000 and item["status"]["light"] == "green"
    payload = {"paid_cents": 6990, "expected_amount_version": item["amount_version"]}
    confirm = path + "/confirm-amount"
    change(api, confirm, payload | {"paid_cents": 7000}, "PUT", 409)
    assert not get(api, path)["amount_locked"]
    assert change(api, confirm, payload, "PUT")["confirmed_amount_cents"] == 6990
    change(api, path, {"amount_locked": False}, "PATCH")
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        shared = [n for n in archive.namelist() if "/本事项共用－" in n]
        assert sorted(sha256(archive.read(n)).hexdigest() for n in shared) == sorted([detail, invoice])
        assert len([n for n in archive.namelist() if n.endswith((".xml", ".png"))]) == 5
    tx = next(t["id"] for t in item["transactions"] if t["paid_cents"] == 990)
    adjust = path + "/attachments/" + detail + "/scope"
    move = {"transaction_id": tx, "expected_transaction_id": None}
    before = get(api, path)
    assert change(api, adjust + "?preview=true", move, "PUT")["confirmed_amount_cents"] == 6990
    assert get(api, path) == before
    change(api, adjust, move, "PUT")
    assert get(api, path)["status"]["light"] == "red"
    change(api, adjust, move, "PUT", 409)
    change(api, adjust, {"transaction_id": None, "expected_transaction_id": tx}, "PUT")
    new = change(api, path + "/transactions/" + tx + "/split")["expense_id"]
    assert get(api, "/expenses/" + new)["confirmed_amount_cents"] == 990
    remaining = get(api, path)
    assert remaining["confirmed_amount_cents"] == 6000 and len(remaining["transactions"]) == 2
    assert {a["sha256"] for a in remaining["attachments"] if a["transaction_id"] is None} == {detail, invoice}
    statement = change(api, path + "/attachments/" + detail + "/split")["expense_id"]
    isolated = get(api, "/expenses/" + statement)
    assert isolated["confirmed_amount_cents"] is None and isolated["attachments"][0]["transaction_id"] is not None
    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        rows = list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)
        assert rows[-1] == ("已核定小计（1 笔待核对）", 69.90)


def test_v17_orphan_preview_repair_and_backup_roundtrip(api, tmp_path, xml):
    from backend.infra.service import Service

    path = api.expense("合成旧事项", 0)
    pays = [api.add(f"p{i}.png", payment(v, f"TESTV17{i}")) for i, v in enumerate([3000, 3000, 990])]
    detail = api.add("detail.png", "订单详情\n商品名称：合成明细".encode())
    invoice = api.add("invoice.xml", xml())
    for h in [*pays, detail, invoice]:
        api.attach(path, h)
    owner = path.split("/")[-1]
    root = tmp_path / "data"
    with closing(sqlite3.connect(root / "reimburse.sqlite3")) as db, db:
        first_tx = db.execute("SELECT transaction_id FROM attachments WHERE sha256=?", (pays[0],)).fetchone()[0]
        db.execute("UPDATE attachments SET transaction_id=? WHERE sha256=?", (first_tx, invoice))
        db.execute("INSERT INTO transactions VALUES ('orphan',?,0)", (owner,))
        db.execute("UPDATE attachments SET transaction_id='orphan' WHERE sha256=?", (detail,))
        db.executemany("INSERT INTO bundle_coverage VALUES (?,?)", [(p, invoice) for p in pays])
        db.execute("DROP TABLE ignored_candidates")
        db.execute("PRAGMA user_version=17")
    dest = tmp_path / "restored"
    archive = create_backup(root, tmp_path / "v17.zip")
    assert restore_backup(archive, dest)["schema_version"] == 17
    service = Service(dest, None, None)
    service.initialize()
    before, = service.items()
    assert len(before["transactions"]) == 4 and before["confirmed_amount_cents"] is None
    assert next(a for a in before["attachments"] if a["sha256"] == invoice)["transaction_id"] is None
    assert service.adjust_scope(owner, detail, None, "orphan", preview=True).confirmed_amount_cents == 6990
    assert service.items() == [before]
    service.adjust_scope(owner, detail, None, "orphan", preview=False)
    service.initialize()
    after, = service.items()
    assert len(after["transactions"]) == 3 and after["confirmed_amount_cents"] == 6990
    assert verify_backup(create_backup(dest, tmp_path / "v18.zip"))["schema_version"] == 18


@pytest.mark.parametrize("state", ["green", "submitted", "reimbursed", "sealed"])
def test_protected_materials_unavailable_and_stale_attach_rolls_back(api, xml, state):
    from test_progress import progress

    target = api.expense("合成目标", 3000, expense_date="2026-11-25")
    owner = api.expense("合成来源", 3000)
    pay = api.add("sample.png", payment(3000, "FAKELOCK01"))
    lookup = lambda path: api.request("GET", path).json()
    assert pay in {r["file"]["sha256"] for r in lookup(target + "/material-options")}
    assert pay in {r["sha256"] for r in lookup(target + "/candidates")}
    api.attach(owner, pay)
    if state == "green":
        api.attach(owner, api.add("detail.png", "订单详情\n订单编号 FAKELOCK01".encode()))
        api.attach(owner, api.add("invoice.xml", bill(xml, 3000, "3"*20, "FAKELOCK01")))
        assert lookup(owner)["status"]["light"] == "green"
    elif state == "sealed":
        assert api.request("PUT", owner + "/seal", body={"sealed": True}).status == 200
    else:
        progress(api, state, lookup(owner))
    other = upload(api, "second.png", payment(3100, "FAKELOCK02"))
    before = lookup(owner)
    digests = {a["sha256"] for a in before["attachments"]}
    assert digests.isdisjoint(r["sha256"] for r in lookup(target + "/candidates"))
    if state == "green":
        assert {
            r["file"]["sha256"]: r["owner_ids"]
            for r in lookup(target + "/material-options")
            if r["file"]["sha256"] in digests
        } == {h: [before["id"]] for h in digests}
    else:
        assert digests.isdisjoint(r["file"]["sha256"] for r in lookup(target + "/material-options"))
    assert all(before["id"] not in {m["expense_id"] for m in c["members"]} for c in get(api, "/bundle/suggestions"))
    for h in digests:
        assert api.request("PUT", target + "/attachments/" + h).status == 409
    assert lookup(owner) == before and lookup(target)["attachments"] == []
    assert other != before["id"]


def test_picker_reclassifies_and_absorbs_only_current_singleton(api):
    target = api.expense("合成目标", 0)
    owner = upload(api, "generic.png", "合成文档".encode())
    record, = get(api, "/files")
    digest = record["sha256"]
    free = api.add("free.bin", b"synthetic-free")
    options = api.request("GET", target + "/material-options").json()
    assert [(r["file"]["sha256"], bool(r["draft_title"])) for r in options] == [(free, False), (digest, True)]
    path = target + "/attachments/" + digest
    body = {"expected_role": record["role"], "target_role": "payment", "expected_role_version": record["role_version"]}
    assert api.request("PUT", path, body=body | {"expected_role_version": body["expected_role_version"] + 1}).status == 409
    assert get(api, "/files/" + digest) == record and not api.request("GET", target).json()["attachments"]
    assert api.request("PUT", path, body=body).status == 200
    assert api.request("GET", "/api/expenses/" + owner).status == 404
    result = get(api, "/files/" + digest)
    assert result["role"] == "payment" and result["manual_role"] and result["role_version"] == body["expected_role_version"] + 1
    assert api.request("GET", target).json()["confirmed_amount_cents"] is None
    assert api.request("PUT", path, body=body).status == 409


def test_ignored_candidate_survives_backup_and_is_scoped_to_one_item(api, tmp_path):
    from backend.infra.service import Service

    digest = api.add("pay.png", payment(3000))
    first, second = [api.expense(title, 3000, expense_date="2026-11-25") for title in ("目标甲", "目标乙")]
    def suggested(path):
        return [r["sha256"] for r in api.request("GET", path + "/candidates").json()]
    remove = first + "/ignored-candidates/" + digest
    assert suggested(first) == suggested(second) == [digest]
    assert api.request("PUT", remove).status == 200
    assert suggested(first) == [] and suggested(second) == [digest]
    dest = tmp_path / "restored-ignore"
    restore_backup(create_backup(tmp_path / "data", tmp_path / "ignore.zip"), dest)
    restored = Service(dest, None, None)
    restored.initialize()
    owner = first.split("/")[-1]
    assert not restored.candidates(owner) and [r.sha256 for r in restored.ignored_candidates(owner)] == [digest]
    assert api.request("DELETE", remove).status == 200
    assert suggested(first) == [digest] and not api.request("GET", first + "/ignored-candidates").json()


def test_reclassify_rolls_back_role_job_and_link_on_write_failure(tmp_path, monkeypatch):
    from backend.core.models import ExpenseAttachment, ExpenseFields
    from backend.infra import bundles
    from backend.infra.db import source
    from backend.infra.service import Service

    service = Service(tmp_path, None, None)
    service.initialize()
    item = service.create(ExpenseFields(title="合成事项", claim_amount_cents=0))
    original, _ = service.import_file(b"synthetic original", "sample.bin")
    link = ExpenseAttachment(expense_id=item.id, sha256=original.sha256)
    def fail_after_role(db, *args, **kwargs):
        assert source(db, original.sha256).role == "invoice"
        assert db.execute("SELECT count(*) FROM recognition_jobs").fetchone()[0] == 0
        raise bundles.StateConflict("模拟关联冲突")
    monkeypatch.setattr(bundles, "attach", fail_after_role)
    with pytest.raises(bundles.StateConflict):
        service.attach(link, expected_role_version=original.role_version, target_role="invoice")
    with service.db.transaction() as db:
        assert source(db, original.sha256) == original
        assert not db.execute("SELECT 1 FROM recognition_jobs").fetchone()
        assert not db.execute("SELECT 1 FROM attachments").fetchone()


def test_confirm_amount_inline_voucher_correction_and_repair_protection(api, xml):
    from backend.core.models import SourceFile
    from backend.infra.service import Service

    path = api.expense("转换器采购", 0).removeprefix("/api")
    # Simulate a payment screenshot with conflicting OCR candidates so it starts unverified,
    # and an invoice initially parsed as 52.00 instead of 52.54.
    ambiguous_pay = api.add("pay.png", "账单详情\n付款成功\n实付款 52.84\n实付款 52.54\n支付时间 2026-11-25".encode())
    detail = api.add("detail.png", "订单详情\n商品名称：公牛转换器".encode())
    inv = api.add("invoice.xml", bill(xml, 5200, "2" * 20))
    for sha in (ambiguous_pay, detail, inv):
        rec = get(api, "/files/" + sha)
        change(api, path + "/attachments/" + sha, {"expected_role": rec["role"]}, "PUT")

    before = get(api, path + "?accounting=true")
    assert before["confirmed_amount_cents"] is None and before["status"]["light"] == "red"
    pay_before = get(api, "/files/" + ambiguous_pay)
    inv_before = get(api, "/files/" + inv)
    assert "支付金额证据冲突" in [f.get("value") for f in pay_before["extracted_facts"] if f.get("field") == "payment_exception"]

    # Exceeding invoice face (53.00 > 52.54) must reject and roll back voucher edits atomically.
    bad_payload = {
        "paid_cents": 5300,
        "expected_amount_version": before["amount_version"],
        "expected_attachments": [a["sha256"] for a in before["attachments"]],
        "payments": [{"sha256": ambiguous_pay, "paid_amount_cents": 5300, "expected_role_version": pay_before["role_version"]}],
        "invoices": [{"sha256": inv, "invoice_no": "2" * 20, "amount_cents": 5254, "issue_date": "2026-11-25",
                      "expected_role_version": inv_before["role_version"]}],
    }
    change(api, path + "/confirm-amount", bad_payload, "PUT", 409)
    assert get(api, "/files/" + ambiguous_pay)["paid_amount_cents"] is None
    assert get(api, "/files/" + inv)["invoice"]["amount_cents"] == 5200

    # Correcting payment to 52.54 and invoice to 52.54 in one confirm-amount call turns the item green.
    good_payload = {
        **bad_payload,
        "paid_cents": 5254,
        "payments": [{"sha256": ambiguous_pay, "paid_amount_cents": 5254, "expected_role_version": pay_before["role_version"]}],
    }
    change(api, path + "/confirm-amount", good_payload, "PUT")
    after = get(api, path + "?accounting=true")
    assert after["confirmed_amount_cents"] == 5254 and after["claim_amount_cents"] == 5254
    assert after["invoice_total_cents"] == 5254 and after["status"]["light"] == "green" and after["amount_locked"]

    verified_pay = SourceFile.model_validate(get(api, "/files/" + ambiguous_pay))
    assert verified_pay.manually_verified and verified_pay.valid_paid_amount == 5254

    # Local repair re-reading a wrong OCR number or statement_row must never clobber a manually verified payment.
    wrong_local = verified_pay.model_copy(update={
        "manually_verified": False, "paid_amount_cents": 5284, "amount_cents": 5284,
        "extracted_facts": [
            {"field": "role", "value": "payment"},
            {"field": "statement_row", "value": "52.84"},
            {"field": "payment_exception", "value": "支付金额证据冲突"},
        ],
    })
    repaired = Service._repair_fields(verified_pay, wrong_local)
    assert repaired.manually_verified and repaired.valid_paid_amount == 5254 and repaired.ocr_error is None

    with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
        rows = list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)
        assert ("转换器采购", 52.54) in rows

    # Once sealed, another item sharing the payment via allocation cannot mutate the raw payment amount,
    # nor exceed the remaining unallocated balance, while a valid allocation update succeeds.
    second = api.expense("分摊事项", 0).removeprefix("/api")
    change(api, second + "/attachments/" + ambiguous_pay, {"allocation_cents": 2000}, "PUT")
    first_for_alloc = get(api, path + "?accounting=true")
    change(api, path + "/confirm-amount", {
        "paid_cents": 3254,
        "expected_amount_version": first_for_alloc["amount_version"],
        "allocations": [{"sha256": ambiguous_pay, "allocation_cents": 3254}],
    }, "PUT")
    item_row = get(api, path + "?accounting=true")
    change(api, "/expenses/progress", {
        "target_progress": "submitted",
        "items": [{"id": item_row["id"], "expected_state_version": item_row["state_version"],
                   "expected_amount_version": item_row["amount_version"], "expected_progress": "unsubmitted"}],
    })
    second_row = get(api, second + "?accounting=true")
    change(api, second + "/confirm-amount", {
        "paid_cents": 1500,
        "expected_amount_version": second_row["amount_version"],
        "payments": [{"sha256": ambiguous_pay, "paid_amount_cents": 1500}],
    }, "PUT", 409)
    change(api, second + "/confirm-amount", {
        "paid_cents": 2500,
        "expected_amount_version": second_row["amount_version"],
        "allocations": [{"sha256": ambiguous_pay, "allocation_cents": 2500}],
    }, "PUT", 409)
    change(api, second + "/confirm-amount", {
        "paid_cents": 1500,
        "expected_amount_version": second_row["amount_version"],
        "allocations": [{"sha256": ambiguous_pay, "allocation_cents": 1500}],
    }, "PUT")
    assert get(api, second + "?accounting=true")["confirmed_amount_cents"] == 1500
    assert get(api, "/files/" + ambiguous_pay)["paid_amount_cents"] == 5254


def test_cross_expense_move_auto_draft_cleanup_and_manual_recognition_channels(api, tmp_path, monkeypatch, xml, pdf):
    from backend.core.models import SourceFile, VisionCandidate
    from backend.infra.db import Database, source
    from backend.infra.ocr import llm_vision, text_llm

    # 1. Auto-created singleton (even when dated!) is exposed in unified material-options and auto-deleted when moved.
    target = api.expense("主报销事项", 0)
    target_id = target.split("/")[-1]
    dated_auto = upload(api, "voucher.png", payment(4200, "MOVE0001"))
    supp_auto = upload(api, "supplement.png", "补充权益页面截图".encode())

    opts = api.request("GET", target + "/material-options").json()
    by_owner = {tuple(r["owner_ids"]): r for r in opts if r["owner_ids"]}
    assert (dated_auto,) in by_owner and (supp_auto,) in by_owner
    supp_sha = by_owner[(supp_auto,)]["file"]["sha256"]
    pay_sha = by_owner[(dated_auto,)]["file"]["sha256"]
    stale = change(api, target.removeprefix("/api") + "/attachments/" + pay_sha,
                   {"expected_role": "payment", "expected_owner_ids": []}, "PUT", 409)
    assert stale["detail"] == "材料归属已变更，请刷新材料列表"
    assert get(api, "/expenses/" + dated_auto)["attachments"][0]["sha256"] == pay_sha

    # Stale expected_owner_ids must reject with 409 without mutating owners.
    assert api.request(
        "PUT",
        f"{target}/attachments/{supp_sha}",
        body={
            "expected_role": "other",
            "expected_role_version": 0,
            "target_role": "detail",
            "move_from_others": True,
            "expected_owner_ids": ["wrong-owner"],
        },
    ).status == 409
    assert api.request("GET", "/api/expenses/" + supp_auto).status == 200

    # Moving both materials into target deletes both empty auto-created expenses (including dated_auto) and queues 0 jobs!
    with Database(tmp_path / "data/reimburse.sqlite3").transaction() as db:
        jobs_before = db.execute("SELECT count(*) FROM recognition_jobs").fetchone()[0]

    assert api.request(
        "PUT",
        f"{target}/attachments/{supp_sha}",
        body={
            "expected_role": "other",
            "expected_role_version": 0,
            "target_role": "detail",
            "move_from_others": True,
            "expected_owner_ids": [supp_auto],
        },
    ).status == 200
    assert api.request("GET", "/api/expenses/" + supp_auto).status == 404

    pay_file = get(api, "/files/" + pay_sha)
    assert api.request(
        "PUT",
        f"{target}/attachments/{pay_sha}",
        body={
            "expected_role": pay_file["role"],
            "expected_role_version": pay_file["role_version"],
            "target_role": "payment",
            "move_from_others": True,
            "expected_owner_ids": [dated_auto],
        },
    ).status == 200
    assert api.request("GET", "/api/expenses/" + dated_auto).status == 404

    with Database(tmp_path / "data/reimburse.sqlite3").transaction() as db:
        assert db.execute("SELECT count(*) FROM recognition_jobs").fetchone()[0] == jobs_before

    # 2. Manual detach deletes an unedited auto_created expense (X-Expense-Removed: 1),
    #    but preserves an auto_created expense that has manual edits (reason) and preserves manual expenses.
    detach_auto = upload(api, "dated_detach.png", payment(4100, "DETACH01"))
    dated_sha = get(api, "/expenses/" + detach_auto)["attachments"][0]["sha256"]
    detach_sha = api.add("temp_detach.png", "待解绑截图".encode())
    api.attach("/api/expenses/" + detach_auto, detach_sha)
    assert get(api, "/expenses/" + detach_auto)["expense_date"] == "2026-11-25"
    assert api.request("DELETE", f"/api/expenses/{detach_auto}/attachments/{dated_sha}").status == 204
    remaining = get(api, "/expenses/" + detach_auto)
    assert remaining["expense_date"] is None and [a["sha256"] for a in remaining["attachments"]] == [detach_sha]
    resp_removed = api.request("DELETE", f"/api/expenses/{detach_auto}/attachments/{detach_sha}")
    assert resp_removed.status == 204 and resp_removed.headers.get("x-expense-removed") == "1"
    assert api.request("GET", "/api/expenses/" + detach_auto).status == 404

    edited_auto = upload(api, "edited_auto.png", "带手工备注截图".encode())
    edited_sha = get(api, "/expenses/" + edited_auto)["attachments"][0]["sha256"]
    change(api, "/expenses/" + edited_auto, {"reason": "手工补充说明"}, "PATCH")
    resp_kept = api.request("DELETE", f"/api/expenses/{edited_auto}/attachments/{edited_sha}")
    assert resp_kept.status == 204 and resp_kept.headers.get("x-expense-removed") is None
    assert api.request("GET", "/api/expenses/" + edited_auto).status == 200

    for i, (saved_date, move) in enumerate([("2026-12-01", True), (None, False), ("2026-11-25", True)]):
        owner = upload(api, "dated.png", payment(4300 + i, f"DATED00{i}"))
        path = "/expenses/" + owner
        material = get(api, path)["attachments"][0]["sha256"]
        assert change(api, path, {"expense_date": saved_date}, "PATCH")["expense_date"] == saved_date
        if move:
            change(api, target.removeprefix("/api") + "/attachments/" + material,
                   {"move_from_others": True, "expected_owner_ids": [owner]}, "PUT")
            assert api.request("DELETE", f"{target}/attachments/{material}").status == 204
        else:
            assert api.request("DELETE", f"/api{path}/attachments/{material}").status == 204
        kept_draft = get(api, path)
        assert kept_draft["attachments"] == [] and kept_draft["expense_date"] == saved_date

    # 3. Role change preserves extracted fields, queues 0 jobs, and never fabricates valid_paid_amount on detail -> payment.
    detail_sha = api.add("order_detail.png", "订单详情\n商品名称：通用扩展坞\n实付款 ¥88.00\n下单时间 2026-11-25".encode())
    detail_before = SourceFile.model_validate(get(api, "/files/" + detail_sha))
    assert detail_before.role == "detail" and detail_before.amount_cents == 8800
    switched = change(
        api,
        f"/files/{detail_sha}/role",
        {"role": "payment", "expected_role_version": detail_before.role_version},
        "PATCH",
    )
    switched_model = SourceFile.model_validate(switched)
    assert switched_model.role == "payment" and switched_model.amount_cents == 8800
    assert switched_model.item_title == detail_before.item_title
    assert switched_model.valid_paid_amount is None
    order_sha = api.add("order.png", "订单详情\n实付款 ¥88.00".encode())
    change(api, f"/files/{order_sha}/role", {"role": "payment"}, "PATCH")

    # 4. Explicit 3-channel recognition + all 7 review invariants through real parsers:
    from test_orientation import png

    # Finding #1 check: target_role without move_from_others cannot steal from target, and move_from_others requires expected_owner_ids
    steal_target = api.expense("另一事项", 0)
    assert api.request(
        "PUT",
        f"{steal_target}/attachments/{pay_sha}",
        body={"expected_role": "payment", "expected_role_version": get(api, "/files/" + pay_sha)["role_version"], "target_role": "payment"},
    ).status == 409
    assert api.request(
        "PUT",
        f"{steal_target}/attachments/{pay_sha}",
        body={"expected_role": "payment", "target_role": "payment", "move_from_others": True},
    ).status == 409

    # Finding #6 check: reclassifying a manually verified payment clears manually_verified while preserving amount
    target_acc = get(api, target.removeprefix("/api") + "?accounting=true")
    change(
        api,
        target.removeprefix("/api") + "/confirm-amount",
        {
            "paid_cents": 4200,
            "expected_amount_version": target_acc["amount_version"],
            "payments": [{"sha256": pay_sha, "paid_amount_cents": 4200}],
        },
        "PUT",
    )
    assert get(api, "/files/" + pay_sha)["manually_verified"] is True
    reclassed_pay = change(
        api,
        f"/files/{pay_sha}/role",
        {"role": "invoice", "expected_role_version": get(api, "/files/" + pay_sha)["role_version"]},
        "PATCH",
    )
    assert reclassed_pay["manually_verified"] is False and reclassed_pay["amount_cents"] == 4200
    change(
        api,
        f"/files/{pay_sha}/role",
        {"role": "payment", "expected_role_version": reclassed_pay["role_version"]},
        "PATCH",
    )

    # Finding #3 check: HEIC/HEIF without replacement PNG rejects manual recognition without wiping fields
    heic_resp = api.upload("phone_photo.heic", b"\0\0\0\x18ftypheic\0\0\0\0mif1heic")
    assert heic_resp.status == 201
    heic_sha = heic_resp.json()["sha256"]
    for ch in ("local", "vision", "text"):
        h_denial = api.request("POST", f"/api/files/{heic_sha}/recognize", body={"channel": ch})
        assert h_denial.status == 409 and "补传识别 PNG" in h_denial.json()["detail"]

    real_other_sha = api.add("supplement_real.png", png())
    real_detail_sha = api.add("detail_real.png", png([[11, 22, 33], [44, 55, 66]]))
    real_detail_before = get(api, "/files/" + real_detail_sha)
    change(
        api,
        f"/files/{real_detail_sha}/role",
        {"role": "detail", "expected_role_version": real_detail_before["role_version"]},
        "PATCH",
    )

    # Vision off -> clear Settings refusal (409 StateConflict)
    denial = api.request("POST", f"/api/files/{real_detail_sha}/recognize", body={"channel": "vision"})
    assert denial.status == 409 and "视觉识图" in denial.json()["detail"]

    # Text LLM off -> clear Settings refusal
    text_denial = api.request("POST", f"/api/files/{detail_sha}/recognize", body={"channel": "text"})
    assert text_denial.status == 409 and "纯文本字段整理" in text_denial.json()["detail"]

    # Enable Vision LLM, keep detail disclosure off -> role-specific Settings refusal
    assert api.request(
        "PATCH",
        "/api/settings",
        body={
            "llm": {
                "enabled": True,
                "api_protocol": "chat_completions",
                "base_url": "https://api.example.com/v1",
                "expected_base_url": "",
                "model": "vision-model",
                "api_key": "sk-test-vision",
                "timeout_seconds": 15,
                "send_payment_images": False,
                "send_detail_images": False,
                "send_invoice_images": False,
            },
        },
    ).status == 200
    detail_denial = api.request("POST", f"/api/files/{real_detail_sha}/recognize", body={"channel": "vision"})
    assert detail_denial.status == 409 and "商品详情截图" in detail_denial.json()["detail"]

    # Unrecognized role ('other') requires selecting a role or enabling all 3 image disclosure switches
    other_denial = api.request("POST", f"/api/files/{real_other_sha}/recognize", body={"channel": "vision"})
    assert other_denial.status == 409 and "开启全部图片外发权限" in other_denial.json()["detail"]

    assert api.request(
        "PATCH",
        "/api/settings",
        body={
            "llm": {
                "enabled": True,
                "send_payment_images": True,
                "send_detail_images": True,
                "send_invoice_images": True,
            },
        },
    ).status == 200

    # Finding #7 check: exercise real llm_vision.parse_response via _completion with empty role="other" JSON
    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "other", "amount": None, "invoice_no": None, "date": None},
    )
    empty_vision = api.request("POST", f"/api/files/{real_detail_sha}/recognize", body={"channel": "vision"})
    assert empty_vision.status == 200
    empty_data = empty_vision.json()
    assert empty_data["last_recognition"]["outcome"] == "empty"
    assert empty_data["last_recognition"]["proposal"] is None and empty_data["amount_cents"] is None
    sf_with_rec = SourceFile.model_validate(empty_data)
    sf_without_rec = sf_with_rec.model_copy(update={"last_recognition": None})
    assert sf_with_rec.source_json(diagnostics=False) == sf_without_rec.source_json(diagnostics=False)

    def recognize(digest, channel):
        return change(api, f"/files/{digest}/recognize", {"channel": channel})

    def resolve(digest, decision, proposal_id, status=200, **extra):
        return change(api, f"/files/{digest}/recognition-proposal",
                      {"decision": decision, "proposal_id": proposal_id, **extra}, status=status)

    def pending(record, channel):
        feedback = record["last_recognition"]
        assert feedback["channel"] == channel and feedback["outcome"] == "pending"
        proposal = feedback["proposal"]
        assert proposal["channel"] == channel and proposal["diffs"]
        return proposal

    # The same neutral result can be closed, but a timer cannot close a later result.
    stamp = empty_data["last_recognition"]["updated_at"]
    resolve(real_detail_sha, "dismiss", "", 409)
    resolve(real_detail_sha, "dismiss", "", 409, expected_updated_at="old")
    assert get(api, "/files/" + real_detail_sha)["last_recognition"]["updated_at"] == stamp
    assert resolve(real_detail_sha, "dismiss", "", expected_updated_at=stamp)["last_recognition"] is None

    # A conflicting vision result leaves the confirmed detail untouched until adoption.
    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "invoice", "amount": "20.00", "invoice_no": "8" * 20, "date": "2026-11-25"},
    )
    conflict = recognize(real_detail_sha, "vision")
    assert conflict["role"] == "detail" and conflict["amount_cents"] is None and conflict["invoice"] is None
    prop = pending(conflict, "vision")
    assert prop["role"] == "invoice" and prop["invoice"]["amount_cents"] == 2000
    for decision in ("adopt", "dismiss"):
        resolve(real_detail_sha, decision, "wrong-id", 409)
    kept = resolve(real_detail_sha, "dismiss", prop["id"])
    assert kept["last_recognition"] is None and kept["role"] == "detail" and kept["amount_cents"] is None
    conflict = recognize(real_detail_sha, "vision")
    change(api, f"/files/{real_detail_sha}/role", {"role": "payment", "expected_role_version": conflict["role_version"]}, "PATCH")
    resolve(real_detail_sha, "adopt", pending(conflict, "vision")["id"], 409)
    assert get(api, "/files/" + real_detail_sha)["invoice"] is None

    # A proposal cannot grant image disclosure permission on a manually selected 'other'.
    change(
        api,
        f"/files/{real_other_sha}/role",
        {"role": "other", "expected_role_version": get(api, "/files/" + real_other_sha)["role_version"]},
        "PATCH",
    )
    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "detail", "amount": "36.00", "invoice_no": None, "date": "2026-11-25"},
    )
    first_vision = recognize(real_other_sha, "vision")
    assert first_vision["role"] == "other" and first_vision["manual_role"] and first_vision["amount_cents"] is None
    first_prop = pending(first_vision, "vision")
    assert first_prop["role"] == "detail" and first_prop["amount_cents"] == 3600

    # Turning off payment/invoice switches denies re-sending unconfirmed AI-classified detail image!
    assert api.request(
        "PATCH",
        "/api/settings",
        body={"llm": {"enabled": True, "send_payment_images": False, "send_detail_images": True, "send_invoice_images": False}},
    ).status == 200
    unconfirmed_denial = api.request("POST", f"/api/files/{real_other_sha}/recognize", body={"channel": "vision"})
    assert unconfirmed_denial.status == 409 and "开启全部图片外发权限" in unconfirmed_denial.json()["detail"]

    confirmed_detail = resolve(real_other_sha, "adopt", first_prop["id"])
    assert confirmed_detail["role"] == "detail" and confirmed_detail["amount_cents"] == 3600
    assert confirmed_detail["manual_role"] and not confirmed_detail["role_review_required"]
    assert recognize(real_other_sha, "vision")["last_recognition"]["outcome"] == "unchanged"

    # Historical candidates stored before manual recognition proposals retain their original decision API.
    assert api.request(
        "PATCH",
        "/api/settings",
        body={"llm": {"enabled": True, "send_payment_images": True, "send_detail_images": True, "send_invoice_images": True}},
    ).status == 200
    database = Database(tmp_path / "data/reimburse.sqlite3")
    with database.transaction(write=True) as db:
        previous = source(db, real_other_sha)
        candidate = VisionCandidate(role="payment", amount_cents=4200, event_date="2026-11-25", conflicts=["role"])
        legacy = previous.model_copy(update={"vision_candidate": candidate, "last_recognition": None})
        db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (legacy.source_json(), real_other_sha))

    # Mismatched expected_event_date rejects with 409
    assert api.request(
        "POST",
        f"/api/files/{real_other_sha}/vision-candidate",
        body={"decision": "adopt", "expected_role": "payment", "expected_amount_cents": 4200, "expected_event_date": "2026-11-24"},
    ).status == 409

    adopted = api.request(
        "POST",
        f"/api/files/{real_other_sha}/vision-candidate",
        body={"decision": "adopt", "expected_role": "payment", "expected_amount_cents": 4200, "expected_event_date": "2026-11-25"},
    )
    assert adopted.status == 200
    adopted_json = adopted.json()
    assert adopted_json["vision_candidate"] is None
    assert adopted_json["role"] == "payment" and adopted_json["amount_cents"] == 4200

    with database.transaction(write=True) as db:
        with_candidate = source(db, real_other_sha).model_copy(update={"vision_candidate": candidate})
        db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (with_candidate.source_json(), real_other_sha))
    latest = pending(recognize(real_other_sha, "vision"), "vision")
    dismissed = change(api, f"/files/{real_other_sha}/vision-candidate", {
        "decision": "dismiss", "expected_role": "payment", "expected_amount_cents": 4200, "expected_event_date": "2026-11-25",
    })
    assert dismissed["vision_candidate"] is None and dismissed["last_recognition"]["proposal"]["id"] == latest["id"]
    assert resolve(real_other_sha, "adopt", latest["id"])["role"] == latest["role"]

    # Round-2 check: agreeing vision on a locally parsed payment preserves valid_paid_amount;
    # conflicting 'other' amount keeps existing amount pending candidate review;
    # adopting conflicting payment amount clears superseded paid_amount_cents!
    import conftest
    orig_fake_rec = conftest.FakeOCR.recognize
    local_pay_png = png([[77, 88, 99], [12, 34, 56]])
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: payment(1000, "PAY1000").decode())
    parsed_pay_sha = api.add("parsed_pay.png", local_pay_png)
    monkeypatch.setattr(conftest.FakeOCR, "recognize", orig_fake_rec)
    parsed_pay_before = get(api, "/files/" + parsed_pay_sha)
    assert parsed_pay_before["paid_amount_cents"] == 1000

    # Vision agrees (payment ¥10.00) -> preserves valid_paid_amount == 1000!
    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "payment", "amount": "10.00", "invoice_no": None, "date": "2026-11-25"},
    )
    agree_pay = SourceFile.model_validate(
        api.request("POST", f"/api/files/{parsed_pay_sha}/recognize", body={"channel": "vision"}).json()
    )
    assert agree_pay.valid_paid_amount == 1000 and not agree_pay.role_review_required

    assert agree_pay.last_recognition.outcome == "unchanged"

    # Vision can propose an amount without changing or verifying the paid amount.
    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "other", "amount": "12.00", "invoice_no": None, "date": None},
    )
    other_conflict = recognize(parsed_pay_sha, "vision")
    other_prop = pending(other_conflict, "vision")
    assert other_conflict["amount_cents"] == 1000 and other_prop["amount_cents"] == 1200
    assert other_prop["invalidate_paid"] and other_prop["paid_amount_cents"] is None

    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "payment", "amount": "12.00", "invoice_no": None, "date": "2026-11-25"},
    )
    pay_prop = pending(recognize(parsed_pay_sha, "vision"), "vision")
    assert pay_prop["amount_cents"] == 1200 and pay_prop["id"] != other_prop["id"]
    resolve(parsed_pay_sha, "adopt", other_prop["id"], 409)
    pay_adopted = resolve(parsed_pay_sha, "adopt", pay_prop["id"])
    assert pay_adopted["amount_cents"] == 1200 and pay_adopted["paid_amount_cents"] is None
    assert pay_adopted["last_recognition"] is None

    # Round-3 check #3: empty role='other' Vision response on stored ¥12 material keeps ¥12 but reports what Vision actually found
    monkeypatch.setattr(
        llm_vision,
        "_completion",
        lambda *a, **kw: {"role": "other", "amount": None, "invoice_no": None, "date": None},
    )
    empty_on_valued = api.request("POST", f"/api/files/{parsed_pay_sha}/recognize", body={"channel": "vision"}).json()
    assert empty_on_valued["amount_cents"] == 1200
    assert empty_on_valued["last_recognition"]["outcome"] == "empty"
    assert empty_on_valued["last_recognition"]["proposal"] is None

    # Round-3 check #1 & #5: refund payment_exception survives detail -> other -> detail, and role change resets local_repair_version
    refund_sha = api.add("refund_order.png", "订单详情\n已全额退款\n实付款 ¥10.00".encode())
    refund_before = SourceFile.model_validate(get(api, "/files/" + refund_sha))
    assert refund_before.payment_exceptions
    r_other = change(api, f"/files/{refund_sha}/role", {"role": "other", "expected_role_version": refund_before.role_version}, "PATCH")
    r_back = change(api, f"/files/{refund_sha}/role", {"role": "detail", "expected_role_version": r_other["role_version"]}, "PATCH")
    assert SourceFile.model_validate(r_back).payment_exceptions == refund_before.payment_exceptions
    assert r_back.get("local_repair_version", 0) == 0

    # A filename can suggest a type for 'other'. Only adoption confirms the change.
    assert api.request("PATCH", "/api/settings", body={"llm": {"enabled": False}}).status == 200
    guess_png = png([[21, 31, 41], [51, 61, 71]])
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "")
    guess_sha = api.add("订单详情截图.png", guess_png)
    monkeypatch.setattr(conftest.FakeOCR, "recognize", orig_fake_rec)
    g_other = change(api, f"/files/{guess_sha}/role", {"role": "other", "expected_role_version": get(api, "/files/" + guess_sha)["role_version"]}, "PATCH")
    assert g_other["manual_role"] is True
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "")
    g_local = api.request("POST", f"/api/files/{guess_sha}/recognize", body={"channel": "local"}).json()
    monkeypatch.setattr(conftest.FakeOCR, "recognize", orig_fake_rec)
    guess_prop = pending(g_local, "local")
    assert g_local["role"] == "other" and g_local["manual_role"]
    assert guess_prop["diffs"] == [dict(field="role", label="类型", before="其他材料", after="订单详情")]
    g_detail = resolve(guess_sha, "adopt", guess_prop["id"])
    assert g_detail["role"] == "detail" and g_detail["manual_role"] and not g_detail["role_review_required"]
    assert g_detail["role_version"] == g_other["role_version"] + 1
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "")
    change(api, f"/files/{guess_sha}/role", {"role": "payment", "expected_role_version": g_detail["role_version"]}, "PATCH")
    ignored_guess = recognize(guess_sha, "local")
    assert ignored_guess["role"] == "payment" and ignored_guess["last_recognition"]["outcome"] == "empty"
    weak_pay_sha = api.add("支付凭据.png", png([[22, 32, 42]]))
    weak_title_sha = api.add("支付凭据.png", png([[13, 14, 15]]))
    assert recognize(weak_pay_sha, "local")["last_recognition"]["outcome"] == "empty"
    weak_detail_sha = api.add("订单详情.png", png([[23, 33, 43]]))
    change(api, "/settings", {"llm": {"enabled": True, "send_detail_images": True, "send_payment_images": False}}, "PATCH")
    weak_denial = change(api, f"/files/{weak_detail_sha}/recognize", {"channel": "vision"}, status=409)
    assert "开启全部图片外发权限" in weak_denial["detail"]
    change(api, "/settings", {"llm": {"enabled": False}}, "PATCH")
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "订单详情")
    same_role = pending(recognize(weak_detail_sha, "local"), "local")
    assert same_role["diffs"] == [dict(field="role", label="类型", before="订单详情（待核对）", after="订单详情")]

    # Confirming the role during attachment changes the source fingerprint, even with the same proposal ID.
    change(api, target.removeprefix("/api") + "/attachments/" + weak_detail_sha, {"expected_role": "detail"}, "PUT")
    stale = resolve(weak_detail_sha, "adopt", same_role["id"], 409)
    assert "材料内容已更新" in stale["detail"]

    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: payment(1600).decode())
    weak = recognize(weak_pay_sha, "local")
    assert weak["role_review_required"] and not weak["manual_role"] and weak["paid_amount_cents"] is None
    resolved_pay = SourceFile.model_validate(resolve(weak_pay_sha, "adopt", pending(weak, "local")["id"]))
    assert resolved_pay.manual_role and not resolved_pay.role_review_required and resolved_pay.valid_paid_amount == 1600
    assert resolved_pay.role_version == weak["role_version"] + 1

    for warning, should_verify in [("只有优惠信息或缺少实付凭据", True), ("非人民币交易", False)]:
        with database.transaction(write=True) as db:
            prior = source(db, weak_pay_sha)
            warning_fact = dict(field="payment_exception", value=warning)
            prior = prior.model_copy(update={"extracted_facts": [*prior.extracted_facts, warning_fact]})
            db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (prior.source_json(), weak_pay_sha))
        monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: payment(1700 if should_verify else 1800).decode())
        reread = pending(recognize(weak_pay_sha, "local"), "local")
        repaired = SourceFile.model_validate(resolve(weak_pay_sha, "adopt", reread["id"]))
        assert repaired.valid_paid_amount == (1700 if should_verify else None)
        assert repaired.payment_exceptions == ([] if should_verify else [warning])
        assert recognize(weak_pay_sha, "local")["last_recognition"]["outcome"] == "unchanged"

    # Older records can have a correct material amount and date but different invoice fields.
    bill_sha = api.add("发票.xml", xml("20.00", "6" * 20))
    with database.transaction(write=True) as db:
        original_bill = source(db, bill_sha)
        prior_invoice = original_bill.invoice.model_copy(update={"issue_date": None, "amount_cents": 1900})
        prior_bill = original_bill.model_copy(update={"invoice": prior_invoice})
        db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (prior_bill.source_json(), bill_sha))
    bill_prop = pending(recognize(bill_sha, "local"), "local")
    assert {d["field"] for d in bill_prop["diffs"]} == {"invoice_amount_cents", "invoice_issue_date"}
    assert SourceFile.model_validate(resolve(bill_sha, "adopt", bill_prop["id"])).invoice == original_bill.invoice

    # Enable Text LLM and run manual text extraction + organization without sending image bytes
    assert api.request(
        "PATCH",
        "/api/settings",
        body={
            "text_llm": {
                "enabled": True,
                "bundle_assist_enabled": False,
                "api_protocol": "chat_completions",
                "base_url": "https://api.example.com/v1",
                "expected_base_url": "",
                "model": "text-model",
                "api_key": "sk-test-text",
                "timeout_seconds": 15,
                "max_input_chars": 4000,
                "monthly_max_calls": 100,
            },
        },
    ).status == 200

    # Round-3 check #4: truncated/corrupt PDF raises handled 409 instead of unhandled 500 on manual text recognition
    corrupt_pdf_sha = api.add("broken.pdf", b"%PDF-1.4\ntruncated")
    bad_pdf_res = api.request("POST", f"/api/files/{corrupt_pdf_sha}/recognize", body={"channel": "text"})
    assert bad_pdf_res.status == 409 and "PDF" in bad_pdf_res.json()["detail"]
    encrypted_pdf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("locked")
    writer.write(encrypted_pdf)
    for digest, message in [(corrupt_pdf_sha, "格式损坏"), (api.add("locked.pdf", encrypted_pdf.getvalue()), "已加密")]:
        assert message in change(api, f"/files/{digest}/recognize", {"channel": "local"}, status=409)["detail"]
        assert get(api, "/files/" + digest)["last_recognition"] is None

    # A manually relabeled order may supply an amount and title, but cannot establish a debit.
    order_text = "订单详情\n实付款 ¥88.00\n商品名称：办公收纳盒"
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: order_text)
    monkeypatch.setattr(text_llm, "_completion", lambda *args: {"paid_line_id": "L2", "item_title": "办公收纳盒"})
    for channel in ("text", "local"):
        proposal = pending(recognize(order_sha, channel), channel)
        assert not any("已核实" in d["after"] for d in proposal["diffs"])
        saved = SourceFile.model_validate(resolve(order_sha, "adopt", proposal["id"]))
        assert saved.valid_paid_amount is None
        assert next(f["value"] for f in saved.extracted_facts if f["field"] == "role") == "detail"

    # A filename-only role remains unconfirmed after adopting text fields, including a cited amount.
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "账单详情\n实付款 ¥18.00\n商品名称：办公收纳盒")
    fields = pending(recognize(weak_title_sha, "text"), "text")
    assert fields["paid_amount_cents"] is None and all(d["field"] != "role" for d in fields["diffs"])
    saved = SourceFile.model_validate(resolve(weak_title_sha, "adopt", fields["id"]))
    assert saved.role_review_required and saved.role_source == "filename" and not saved.manual_role and saved.valid_paid_amount is None
    change(api, "/settings", {"llm": {"enabled": True, "send_payment_images": True, "send_invoice_images": False}}, "PATCH")
    assert "开启全部图片外发权限" in change(api, f"/files/{weak_title_sha}/recognize", {"channel": "vision"}, status=409)["detail"]
    receipt_text = "账单详情\n本次扣款:12.34\n品名:办公收纳盒\n商户名称:综合百货店"
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: receipt_text)

    def selection(config, messages, send):
        assert isinstance(messages[1]["content"], str) and "L2" in messages[1]["content"]
        return dict(role="other", paid_line_id="L2", item_title="办公收纳盒", merchant="综合百货店")

    monkeypatch.setattr(text_llm, "_completion", selection)
    with database.transaction(write=True) as db:
        prior_text = source(db, detail_sha).model_copy(update={
            "text_llm_notice": "纯文本字段整理暂不可用",
            "text_llm_notice_code": "model_endpoint_virtual_ip",
        })
        db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (prior_text.source_json(), detail_sha))

    text_record = recognize(detail_sha, "text")
    assert text_record["item_title"] == detail_before.item_title and text_record["amount_cents"] == 8800
    text_prop = pending(text_record, "text")
    assert text_record["text_llm_notice"] == prior_text.text_llm_notice
    assert text_record["text_llm_notice_code"] == prior_text.text_llm_notice_code
    assert text_prop["role"] == "payment" and text_prop["paid_amount_cents"] == 1234
    organized = SourceFile.model_validate(resolve(detail_sha, "adopt", text_prop["id"]))
    assert organized.valid_paid_amount == 1234 and organized.role_version == switched_model.role_version
    assert (organized.item_title, organized.merchant) == ("办公收纳盒", "综合百货店")
    assert organized.text_llm_notice is None and organized.text_llm_notice_code is None
    assert recognize(detail_sha, "text")["last_recognition"]["outcome"] == "unchanged"

    receipt_text = "交易单号 FLOW0012"
    monkeypatch.setattr(text_llm, "_completion", lambda *a: {"order_placeholder": "[ORD_1]"})
    number_prop = pending(recognize(detail_sha, "text"), "text")
    assert number_prop["diffs"] == [dict(field="payment_no", label="交易单号", before="未填写", after="FLOW0012")]
    assert resolve(detail_sha, "adopt", number_prop["id"])["payment_no"] == "FLOW0012"

    receipt_text = "账单详情\n费用性质待核对"
    monkeypatch.setattr(text_llm, "_completion", lambda *a: {"is_non_expense": True})
    refund_result = recognize(detail_sha, "text")
    assert SourceFile.model_validate(refund_result).valid_paid_amount == 1234
    refund_prop = pending(refund_result, "text")
    assert [d["field"] for d in refund_prop["diffs"]] == ["payment_exceptions"]
    blocked = SourceFile.model_validate(resolve(detail_sha, "adopt", refund_prop["id"]))
    assert blocked.valid_paid_amount is None and blocked.payment_exceptions == [refund_prop["diffs"][0]["after"]]

    receipt_text = "账单详情\n退款金额 12.34"
    monkeypatch.setattr(text_llm, "_completion", lambda *a: {"role": "other", "paid_line_id": "L2"})
    refund = pending(recognize(detail_sha, "text"), "text")
    refund_warning = "交易方向或状态不符合已支付支出"
    expected = {*blocked.payment_exceptions, refund_warning}
    assert {f["value"] for f in refund["extracted_facts"] if f["field"] == "payment_exception"} == expected
    assert set(SourceFile.model_validate(resolve(detail_sha, "adopt", refund["id"])).payment_exceptions) == expected

    # The PDF import selects the payment page. Text recognition also reads the refund on the order page.
    writer = PdfWriter()
    for lines in (["付款成功", "支付金额 12.34"], ["订单详情", "已全额退款"]):
        writer.add_page(PdfReader(BytesIO(pdf(lines))).pages[0])
    document = BytesIO()
    writer.write(document)
    pdf_sha = api.add("交易记录.pdf", document.getvalue())
    monkeypatch.setattr(text_llm, "_completion", lambda *a: {"is_non_expense": False})
    reread = recognize(pdf_sha, "text")
    assert SourceFile.model_validate(reread).valid_paid_amount == 1234
    refund = pending(reread, "text")
    assert {d["field"] for d in refund["diffs"]} == {"payment_exceptions", "paid_invalidate"}
    adopted = SourceFile.model_validate(resolve(pdf_sha, "adopt", refund["id"]))
    assert adopted.payment_exceptions == [refund_warning] and adopted.paid_amount_cents is None

    change(api, "/settings", {"llm": {"enabled": False}, "text_llm": {"enabled": False}}, "PATCH")
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "")
    date_sha = api.add("note.png", png([[24, 34, 44]]))
    change(api, "/settings", {"text_llm": {"enabled": True}}, "PATCH")
    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "交易日期 2026-12-01")
    monkeypatch.setattr(text_llm, "_completion", lambda *a: {"date_line_id": "L1"})
    record = recognize(date_sha, "text")
    assert record["status"] == "unrecognized" and record["event_date"] is None
    date_prop = pending(record, "text")
    assert [d["field"] for d in date_prop["diffs"]] == ["event_date"]
    dated = resolve(date_sha, "adopt", date_prop["id"])
    assert dated["status"] == "parsed" and dated["event_date"] == "2026-12-01"

    monkeypatch.setattr(conftest.FakeOCR, "recognize", lambda self, p: "商品名称：地铁车票")
    monkeypatch.setattr(text_llm, "_completion", lambda *a: {"category": "transport"})
    category = pending(recognize(date_sha, "text"), "text")
    assert [d["field"] for d in category["diffs"]] == ["category"]
    categorized = resolve(date_sha, "adopt", category["id"])
    assert [f["value"] for f in categorized["extracted_facts"] if f["field"] == "category"] == ["transport"]
    assert recognize(date_sha, "text")["last_recognition"]["outcome"] == "unchanged"
    assert target_id in {row["id"] for row in get(api)}


def test_strong_keys_after_adopting_corrected_orders_and_invoice_remarks(api, xml, tmp_path):
    from backend.core.bundler import strong_keys
    from backend.core.models import SourceFile
    from backend.infra.db import Database, source

    pay = api.add("pay.png", payment(2000, "NEW12345") + "\n交易单号 FLOW2345".encode())
    inv = api.add("bill.xml", bill(xml, 2000, "3" * 20, "NEW12345"))
    item = api.expense("核对单号", 0)
    for digest in (pay, inv):
        api.attach(item, digest)
    database = Database(tmp_path / "data/reimburse.sqlite3")

    def propose_corrections(digest):
        with database.transaction(write=True) as db:
            record = source(db, digest)
            fields = {"order_no": "OLD12345"}
            evidence = [dict(field="order_no", value="OLD12345"), dict(field="legacy_identifier", value="OLD12345")]
            if record.role == "invoice":
                fields["remarks"] = "订单号：OLD12345"
                evidence += [dict(field="invoice_order_refs", value=["OLD12345"]), dict(field="multiple_order_numbers", value=True)]
            else:
                fields["payment_no"] = "OLD23456"
                evidence.append(dict(field="payment_no", value="OLD23456"))
            old = record.model_copy(update={**fields, "extracted_facts": evidence})
            db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (old.source_json(), digest))
        feedback = change(api, f"/files/{digest}/recognize", {"channel": "local"})["last_recognition"]
        assert feedback["outcome"] == "pending"
        return feedback["proposal"]

    for digest, expected in [(pay, {("payment", "FLOW2345")}), (inv, {("invoice", "3" * 20)})]:
        proposal = propose_corrections(digest)
        if digest == inv:
            assert proposal["remarks"] == "订单号：NEW12345" and any(d["field"] == "remarks" for d in proposal["diffs"])
        adopted = change(api, f"/files/{digest}/recognition-proposal", {"decision": "adopt", "proposal_id": proposal["id"]})
        material = SourceFile.model_validate(adopted)
        assert strong_keys(material) == expected | {("order", "NEW12345")}
        assert all("OLD" not in str(f["value"]) for f in material.extracted_facts)
        assert change(api, f"/files/{digest}/recognize", {"channel": "local"})["last_recognition"]["outcome"] == "unchanged"

    for digest in (pay, inv):
        with database.transaction(write=True) as db:
            undated = source(db, digest).model_copy(update={"event_date": None})
            db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (undated.source_json(), digest))
        assert change(api, f"/files/{digest}/recognize", {"channel": "local"})["last_recognition"]["outcome"] == "pending"
    path = item.removeprefix("/api")
    change(api, path + "/confirm-amount", {
        "paid_cents": 2000, "expected_amount_version": get(api, path)["amount_version"],
        "payments": [{"sha256": pay, "paid_amount_cents": 2000}],
        "invoices": [{"sha256": inv, "invoice_no": "3" * 20, "amount_cents": 2000}],
    }, "PUT")
    for digest in (pay, inv):
        verified = get(api, "/files/" + digest)
        assert verified["manually_verified"] and verified["last_recognition"] is None

    standalone = api.add("standalone.xml", bill(xml, 1200, "4" * 20, "NEW12345"))
    propose_corrections(standalone)
    verified = change(api, f"/files/{standalone}/invoice", {"invoice_no": "4" * 20, "amount_cents": 1200}, "PATCH")
    assert verified["manually_verified"] and get(api, "/files/" + standalone)["last_recognition"] is None


@pytest.mark.parametrize("intervening", ["new_result", "denied_request", "dismiss"])
def test_overlapping_manual_recognition_keeps_latest_feedback(api, monkeypatch, intervening):
    from backend.infra import service

    digest = api.add("receipt.png", payment(1500))
    path = f"/files/{digest}/recognize"
    initial = change(api, path, {"channel": "local"})["last_recognition"]
    started, resume = Event(), Event()
    inspect = service.inspect_source

    def delay_first(*args, **kwargs):
        if not started.is_set():
            started.set()
            assert resume.wait(5)
        return inspect(*args, **kwargs)

    monkeypatch.setattr(service, "inspect_source", delay_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        slow = pool.submit(change, api, path, {"channel": "local"}, status=409)
        try:
            assert started.wait(5)
            if intervening == "new_result":
                expected = change(api, path, {"channel": "local"})["last_recognition"]
                assert expected["updated_at"] != initial["updated_at"]
            elif intervening == "denied_request":
                change(api, path, {"channel": "vision"}, status=409)
                expected = initial
            else:
                change(api, f"/files/{digest}/recognition-proposal",
                       {"decision": "dismiss", "proposal_id": "", "expected_updated_at": initial["updated_at"]})
                expected = None
        finally:
            resume.set()
        assert "已更新" in slow.result()["detail"]
    assert get(api, "/files/" + digest)["last_recognition"] == expected


def test_v10_upgrade_preserves_manual_expense_date_on_auto_draft(tmp_path):
    from datetime import date
    import sqlite3
    from backend.infra.service import Service
    from conftest import FakeOCR

    svc = Service(tmp_path, FakeOCR(), None)
    svc.initialize()
    rec1, _ = svc.capture_file("补充无日期截图".encode(), "undated.png", "cap-undated", device_id=None, group_mode="auto")
    rec2, _ = svc.capture_file(payment(2800, "UPG0001"), "dated.png", "cap-dated", device_id=None, group_mode="auto")
    assert svc.process_next_job() and svc.process_next_job()
    items_by_sha = {i["attachments"][0]["sha256"]: i["id"] for i in svc.items()}
    manual_dated_id = items_by_sha[rec1.sha256]
    derived_dated_id = items_by_sha[rec2.sha256]
    db_file = svc.db.location
    svc.db.close()

    # Simulate a v1.0.0 database prior to expense_date_locked where the user set 2026-12-03 on manual_dated_id.
    with sqlite3.connect(db_file) as raw:
        raw.execute("UPDATE expenses SET expense_date='2026-12-03' WHERE id=?", (manual_dated_id,))
        raw.execute("ALTER TABLE expenses DROP COLUMN expense_date_locked")
        raw.execute("DELETE FROM runtime_meta WHERE key IN ('schema_fp', 'projection_version')")

    upgraded = Service(tmp_path, FakeOCR(), None)
    upgraded.initialize()
    try:
        by_id = {i["id"]: i for i in upgraded.items()}
        assert by_id[manual_dated_id]["expense_date"] == date(2026, 12, 3)
        assert by_id[derived_dated_id]["expense_date"] == date(2026, 11, 25)
        assert upgraded.detach(manual_dated_id, rec1.sha256) == []
        assert upgraded.items(manual_dated_id)[0]["expense_date"] == date(2026, 12, 3)
        assert upgraded.detach(derived_dated_id, rec2.sha256) == [derived_dated_id]
    finally:
        upgraded.db.close()
