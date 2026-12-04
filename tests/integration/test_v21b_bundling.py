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
from pypdf import PdfReader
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
    assert hashes.isdisjoint(r["file"]["sha256"] for r in api.request("GET", target + "/material-options").json())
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
        assert db.execute("SELECT count(*) FROM recognition_jobs").fetchone()[0] == 1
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
