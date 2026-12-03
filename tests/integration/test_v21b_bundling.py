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
    assert sum(t["invoice_cents"] or 0 for t in item["transactions"]) == 7000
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
def test_trip_group_confirmation_and_duplicate_pdf(api, pdf, xml, cents):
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
    assert item["confirmed_amount_cents"] == total and item["status"]["light"] == "green"
    assert not get(api, "/bundle/suggestions")
    change(api, "/bundle/suggestions/"+card["id"]+"/confirm", status=409)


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
    card, = get(api, "/bundle/suggestions")
    assert card["kind"] == "combine"
    decide(api,card,"reject")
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
    originals = {}
    for num, (platform, cents) in enumerate([("滴滴",1099), ("曹操",3740)]):
        order = f"RIDE000{num}"
        upload(api,"pay.png",payment(cents,order))
        trip = pdf([platform+"行程单", "2026-11-25", "订单编号 "+order, f"合计 {cents/100:.2f}"])
        originals[sha256(trip).hexdigest()] = trip
        upload(api,"ride.pdf",trip)
        upload(api,"bill.xml",bill(xml,cents,str(num+1).zfill(20),order))
    card, = get(api,"/bundle/suggestions")
    assert card["kind"] == "combine"
    path = "/expenses/" + decide(api, card, "confirm")["expense_id"]
    change(api,path,{"reason":"合成业务出行"},"PATCH")
    copies = change(api,path+"/itineraries/reason",{"expected_reason":"合成业务出行","mode":"appendix"})
    assert copies.keys() == originals.keys()
    for digest, copy in copies.items():
        preview = api.request("GET","/api"+path+"/attachments/"+digest+"/preview?copy_hash="+copy["sha256"])
        assert "合成业务出行" in PdfReader(BytesIO(preview.data)).pages[-1].extract_text()
        assert sha256(api.request("GET","/api/files/"+digest+"/preview").data).hexdigest() == digest
    assert get(api,path)["confirmed_amount_cents"] == 4839 and get(api,path)["status"]["light"] == "green"
    with ZipFile(BytesIO(api.request("GET","/api/export").data)) as z:
        assert "manifest.json" not in z.namelist()
        wb = load_workbook(BytesIO(z.read("报销清单.xlsx")))
        project, total = list(wb.active.values)[1:]
        assert project[0].count("合成业务出行") == 1 and "（合报2笔）" in project[0]
        assert project[1] == total[1] == 48.39
        exported_copies = {}
        for name in z.namelist():
            if name.endswith("（原件）.pdf"):
                assert "笔－行程单－合成业务出行" in name
                original = z.read(name)
                digest = sha256(original).hexdigest()
                assert original == originals[digest]
                exported_copies[digest] = sha256(z.read(name.replace("（原件）", "（事由副本）"))).hexdigest()
        assert exported_copies == {digest: copy["sha256"] for digest, copy in copies.items()}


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
    a = payment(7000, "ORDER001")
    b = payment(7000, "order001") + "\n合成备注".encode()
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
            assert rows[-1] == ("申报合计", 0)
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


def test_stale_combine_cannot_absorb_new_transactions(api):
    a, b = [upload(api, "pay.png", payment(1000*n, f"ORDER00{n}")) for n in (1,2)]
    old, = get(api, "/bundle/suggestions")
    c = upload(api, "pay.png", payment(3000, "ORDER003"))
    change(api, "/expenses/merge", {"expense_ids": [b,c]})
    change(api, "/bundle/suggestions/" + old["id"] + "/confirm", status=409)
    assert {i["id"]: i["confirmed_amount_cents"] for i in get(api)} == {a:1000, b:5000}
    fresh = get(api, "/bundle/suggestions")[0]
    assert sorted(t["paid_cents"] for t in fresh["left_transactions"] + fresh["right_transactions"]) == [1000,2000,3000]
    decide(api, fresh, "confirm")
    assert get(api)[0]["confirmed_amount_cents"] == 6000


def test_shared_payment_preserves_rejection_scope(api):
    pay = payment(1000, "ORDER001")
    a = upload(api, "a.png", pay)
    b = upload(api, "b.png", payment(2000, "ORDER002"))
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
    assert items[b]["transactions"][0]["source_hashes"] == sorted((detail, sha256(payment(2000, "ORDER002")).hexdigest()))
    assert not get(api, "/bundle/suggestions")


@pytest.mark.parametrize("labels", [("交易单号 TXN00001","商户单号 SHOP0001"), ("商户单号 SHOP0001","交易单号 TXN00001")])
def test_all_order_numbers_strongly_match(api, labels):
    data = payment(7000) + ("\n" + " ".join(labels)).encode()
    upload(api, "pay.png", data)
    record = get(api, "/files/" + sha256(data).hexdigest())
    assert record["order_no"] == labels[0].split()[1]
    assert {f["value"] for f in record["extracted_facts"] if f["field"] == "order_no"} == {"TXN00001","SHOP0001"}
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
    other = payment(2000, "ORDER002")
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
    data = payment(7000, "SAMEORDER01")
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
