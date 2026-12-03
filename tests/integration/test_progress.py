from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event
from zipfile import ZipFile

from openpyxl import load_workbook
import pytest
import sqlite3

from backend.core.models import ExpenseAttachment, ExpenseFields, ProgressChange
from backend.infra import backup
from backend.infra.bundles import StateConflict
from backend.infra.db import SCHEMA_VERSION, source
from backend.infra.ocr import llm_vision
from backend.infra.service import Service
from test_v21b_bundling import bill, payment, upload
from test_v22_text_llm import RECEIPT


def expected(item):
    return {"id": item["id"], "expected_progress": item["progress"],
            "expected_state_version": item["state_version"], "expected_amount_version": item["amount_version"]}


def progress(api, target, *items, status=200):
    reply = api.request("POST", "/api/expenses/progress",
                        body={"target_progress": target, "items": [expected(i) for i in items]})
    assert reply.status == status, reply.data
    return reply.json()


def test_batch_delete_protection_conflict_and_shared_original(api):
    paths = [api.expense(title, 100) for title in ("未提交", "已提交", "已报销", "历史封板", "保留")]
    digest = api.add("payment.png", payment(100))
    for index in (1, 4):
        api.attach(paths[index], digest)
    progress(api, "submitted", get(api, paths[1]))
    progress(api, "reimbursed", get(api, paths[2]))
    assert api.request("PUT", paths[3]+"/seal", body={"sealed": True}).status == 200
    snapshots = [expected(get(api, p)) for p in paths[:4]]
    endpoint = "/api/expenses/batch-delete"
    for row in snapshots[1:]:
        assert api.request("POST", endpoint, body={"items":[snapshots[0], row]}).status == 409
    for key in ("expected_state_version", "expected_amount_version", "expected_progress", "id"):
        stale = snapshots[-1] | {key: {"expected_progress":"submitted", "id":"missing"}.get(key, 9999)}
        assert api.request("POST", endpoint, body={"items":[*snapshots[:-1], stale], "allow_protected":True}).status == 409
        assert snapshots == [expected(get(api, p)) for p in paths[:4]]
    assert api.request("POST", endpoint, body={"items":snapshots, "allow_protected":True}).status == 204
    remaining, = get(api, "/api/expenses")
    assert paths[-1].endswith(remaining["id"]) and remaining["attachments"][0]["sha256"] == digest
    assert get(api, "/api/files/"+digest)["sha256"] == digest
    assert api.request("POST", endpoint, body={"items":[expected(remaining)]}).status == 204


def test_batch_delete_finishes_pending_auto_captures(api, tmp_path):
    owner = api.expense("待归集", 100)
    row = get(api, owner)
    digest = api.add("payment.png", payment(100))
    api.attach(owner, digest)
    with sqlite3.connect(tmp_path/"data/reimburse.sqlite3") as db:
        for cid, parent in [("linked",row["id"]), ("pending",None)]:
            db.execute("""INSERT INTO captures(capture_id,sha256,size_bytes,original_name,format,group_mode,
                          expense_id,received_at) VALUES (?,?,1,'payment.png','png','auto',?,'today')""", (cid,digest,parent))
    assert api.request("POST", "/api/expenses/batch-delete", body={"items":[expected(get(api, owner))]}).status == 204
    with sqlite3.connect(tmp_path/"data/reimburse.sqlite3") as db:
        assert db.execute("SELECT expense_id,auto_handled FROM captures").fetchall() == [(None,1),(None,1)]
        db.row_factory = sqlite3.Row
        Service(tmp_path/"data", None, None)._finish_auto(db, digest)
        assert not db.execute("SELECT id FROM expenses").fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_batch_delete_preserves_payout_receipt_replay(api):
    from test_payout_reconcile import call, confirmation, item
    paid, other = item(api,"一",100), item(api,"二",200)
    query = {"received_amount_cents":300}
    payload = confirmation(query,call(api,"preview",query))
    receipt = call(api,"confirm",payload)
    assert len(receipt["matched_ids"]) == 2
    assert api.request("POST", "/api/expenses/batch-delete", body={"items":[expected(get(api,paid))],
                       "allow_protected":True}).status == 204
    assert call(api,"confirm",payload) == receipt
    assert get(api,other)["progress"] == "reimbursed" and api.request("GET",paid).status == 404


def get(api, path):
    reply = api.request("GET", path)
    assert reply.status == 200, reply.data
    return reply.json()


def export_rows(api, item):
    response = api.request("GET", "/api/export?item_id=" + item["id"])
    assert response.status == 200, response.data
    with ZipFile(BytesIO(response.data)) as z:
        workbook = load_workbook(BytesIO(z.read("报销清单.xlsx")), read_only=True)
        try:
            return list(workbook.active.values)[1:]
        finally:
            workbook.close()


def test_export_and_submit_use_same_versions_and_scope(api):
    paths = [api.expense(name, 0) for name in ("导出样本甲", "导出样本乙", "其他事项")]
    items = [get(api, path) for path in paths]
    snapshot = [expected(i) for i in items[:2]]
    result = api.request("POST", "/api/export", body=snapshot)
    assert result.status == 200
    with ZipFile(BytesIO(result.data)) as archive:
        titles = [row[0] for row in list(load_workbook(BytesIO(archive.read("报销清单.xlsx"))).active.values)[1:-1]]
        assert titles == ["导出样本甲（待核对）", "导出样本乙（待核对）"]
    progress(api, "submitted", items[1])
    assert api.request("POST", "/api/export", body=snapshot).status == 409
    conflict = api.request("POST", "/api/expenses/progress", body={"target_progress":"submitted", "items":snapshot})
    assert conflict.status == 409 and items[1]["title"] in conflict.json()["detail"]
    assert [get(api, p)["progress"] for p in paths] == ["unsubmitted","submitted","unsubmitted"]


def test_v15_backup_migrates_legacy_lock_without_inventing_submission(tmp_path):
    root = tmp_path / "old"
    service = Service(root, None, None)
    service.initialize()
    ids = [service.create(ExpenseFields(title=title, claim_amount_cents=1200)).id for title in ("封板", "可编辑")]
    # Recreate the physical v15 expenses table shape before taking a real hot backup.
    with service.db.transaction(write=True) as db:
        db.execute("DROP TABLE payout_reconciliations")
        db.execute("DROP TRIGGER expense_amount_version")
        for column in ("sealed", "progress", "state_version", "amount_version", "submitted_amount_cents",
                       "submitted_at", "reimbursed_at"):
            db.execute(f"ALTER TABLE expenses DROP COLUMN {column}")
        db.execute("ALTER TABLE expenses RENAME COLUMN legacy_sealed TO sealed")
        db.execute("UPDATE expenses SET sealed=1 WHERE id=?", (ids[0],))
        db.execute("PRAGMA user_version=15")
    archive = backup.create_backup(root, tmp_path / "v15.zip")
    restored = tmp_path / "restored"
    assert backup.restore_backup(archive, restored)["schema_version"] == 15
    service = Service(restored, None, None)
    service.initialize()
    service.initialize()
    locked, draft = service.items()
    assert [i["id"] for i in (locked, draft)] == ids
    assert [(i["progress"], i["legacy_sealed"], i["sealed"]) for i in (locked, draft)] == [
        ("unsubmitted", True, True), ("unsubmitted", False, False)]
    assert all(i["submitted_at"] is i["reimbursed_at"] is i["submitted_amount_cents"] is None for i in (locked, draft))
    service.change_progress(ProgressChange(target_progress="reimbursed", items=[expected(locked)]))
    paid = service.items(ids[0])[0]
    assert paid["sealed"] and not paid["legacy_sealed"] and paid["reimbursed_at"] and paid["submitted_at"] is None
    with service.db.transaction(write=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        db.execute("INSERT INTO payout_reconciliations VALUES (?,?,?,?,?)", ("key", 100, "[]", 100, paid["reimbursed_at"]))
    migrated = backup.create_backup(restored, tmp_path / "migrated.zip")
    final = tmp_path / "final"
    assert backup.restore_backup(migrated, final)["schema_version"] == SCHEMA_VERSION
    again = Service(final, None, None)
    again.initialize()
    assert again.items(ids[0])[0] == paid
    with again.db.transaction(write=True) as db:
        assert db.execute("SELECT difference_cents FROM payout_reconciliations WHERE idempotency_key='key'").fetchone()[0] == 100
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(ValueError, match="数据库版本"):
        again.db.initialize()
    with pytest.raises(ValueError, match="schema_version"):
        backup.create_backup(final, tmp_path / "future.zip")


def test_snapshots_survive_shared_payment_recalculation_and_reexport(api, number):
    first = api.expense("第一笔", 7000)
    second = api.expense("第二笔", 7000, expense_date="2026-11-25")
    digest = api.add("支付.png", payment(7000))
    link = api.attach(first, digest)
    assert [s["sha256"] for s in get(api, second + "/candidates")] == [digest]
    progress(api, "submitted", get(api, first))
    submitted = get(api, first)
    assert submitted["sealed"] and submitted["submitted_at"] and submitted["submitted_amount_cents"] == 7000
    assert not get(api, second + "/candidates") and not get(api, "/api/files/" + digest + "/candidates")
    assert api.request("PUT", second + "/attachments/" + digest).status == 409
    # Explicit payment allocation remains available across items.
    api.attach(second, digest, 7000)
    changed = get(api, first)
    assert changed["confirmed_amount_cents"] is None and changed["amount_version"] > submitted["amount_version"]
    assert changed["submitted_amount_cents"] == 7000
    assert export_rows(api, changed) == [("第一笔", 70), ("申报合计", 70)]
    for method, path, body in [
        ("PUT", first + "/seal", {"sealed": False}), ("PATCH", first, {"title": "改名"}),
        ("DELETE", first, None), ("DELETE", link, None), ("PUT", link, {"allocation_cents": 100}),
        ("POST", link + "/split", None), ("POST", "/api/expenses/merge", {"expense_ids": [changed["id"], get(api, second)["id"]]}),
        ("PATCH", "/api/files/" + digest + "/role", {"role": "detail"}),
        ("PATCH", "/api/files/" + digest + "/invoice", {"invoice_no": number, "amount_cents": 1}),
        ("DELETE", "/api/files/" + digest, None),
    ]:
        assert api.request(method, path, body=body).status == 409
    progress(api, "submitted", get(api, second))  # Conflicting payment, explicitly submitted with a NULL snapshot.
    progress(api, "reimbursed", changed)
    paid = get(api, first)
    assert paid["submitted_amount_cents"] == 7000 and paid["submitted_at"] == changed["submitted_at"] and paid["reimbursed_at"]
    assert api.request("PUT", first + "/seal", body={"sealed": False}).status == 409
    progress(api, "unsubmitted", paid, status=409)
    progress(api, "submitted", paid)
    undo = get(api, first)
    assert undo["sealed"] and undo["reimbursed_at"] is None and undo["submitted_at"] == paid["submitted_at"]
    progress(api, "unsubmitted", undo)
    draft = get(api, first)
    assert not draft["sealed"] and draft["submitted_amount_cents"] is draft["submitted_at"] is None
    assert api.request("DELETE", link).status == 204
    assert api.request("PATCH", first, body={"title": "已撤回"}).status == 200
    other = get(api, second)
    assert other["confirmed_amount_cents"] == 7000 and other["submitted_amount_cents"] is None
    assert export_rows(api, other) == [("第二笔（待核对）", None), ("申报合计", "待核对")]


def test_batch_conflict_rolls_back_rows_versions_and_revision(api):
    first = api.expense("甲", 200)
    second = api.expense("乙", 100)
    a, stale = get(api, first), get(api, second)
    api.attach(second, api.add("支付.png", payment(100)))
    b = get(api, second)
    rev = get(api, "/api/sync-state")["revision"]
    for conflict in (stale, {**b, "state_version": b["state_version"] + 1},
                     {**b, "progress": "submitted"}, {**b, "id": "deleted"}):
        progress(api, "submitted", a, conflict, status=409)
        assert get(api, first) == a and get(api, second) == b
        assert get(api, "/api/sync-state")["revision"] == rev
    progress(api, "submitted", a, a, status=422)
    result = progress(api, "submitted", a, b)
    assert result["revision"] == get(api, "/api/sync-state")["revision"] > rev
    assert get(api, second)["submitted_amount_cents"] == 100 and get(api, first)["submitted_amount_cents"] is None
    progress(api, "submitted", a, b, status=409)


def test_withdraw_reenables_auto_grouping_and_legacy_unlock(api, xml):
    order = "SYNTH0023"
    owner = "/api/expenses/" + upload(api, "pay.png", payment(7000, order))
    assert api.request("PUT", owner + "/seal", body={"sealed": True}).status == 200
    progress(api, "unsubmitted", get(api, owner))
    assert not get(api, owner)["legacy_sealed"]
    assert api.request("PUT", owner + "/seal", body={"sealed": True}).status == 200
    progress(api, "submitted", get(api, owner))
    assert not get(api, owner)["legacy_sealed"]
    upload(api, "bill.xml", bill(xml, 7000, "9"*20, order))
    assert len(get(api, "/api/expenses")) == 2 and not get(api, "/api/bundle/suggestions")
    progress(api, "unsubmitted", get(api, owner))
    merged, = get(api, "/api/expenses")
    assert not merged["sealed"] and len(merged["attachments"]) == 2


def test_progress_during_prepared_vision_blocks_upload_and_ocr_writeback(tmp_path, monkeypatch):
    ready, resume = Event(), Event()
    class ReceiptOCR:
        def recognize(self, path):
            return RECEIPT
    def unexpected_send(*args):
        pytest.fail("a submitted material reached the vision transport")
    service = Service(tmp_path, ReceiptOCR(), None, llm_transport=unexpected_send)
    service.initialize()
    service.settings.update({"llm": {"enabled": True, "base_url": "https://vision.example.com",
                                     "model": "synthetic", "send_payment_images": True}})
    owner = service.create(ExpenseFields(title="核对", claim_amount_cents=0)).id
    image = b"\x89PNG\r\n\x1a\nsynthetic"
    receipt, _ = service.capture_file(image, "pay.png", "inflight", device_id=None,
                                      group_mode="expense", expense_id=owner)
    with service.db.transaction() as db:
        before = source(db, receipt.sha256)
    request = llm_vision.Request
    def pause(*args, **kwargs):
        prepared = request(*args, **kwargs)
        ready.set()
        assert resume.wait(5)
        return prepared
    monkeypatch.setattr(llm_vision, "Request", pause)
    with ThreadPoolExecutor() as pool:
        job = pool.submit(service.process_next_job)
        try:
            assert ready.wait(5)
            duplicate, _ = service.capture_file(image, "pay.png", "duplicate", device_id=None, group_mode="auto")
            assert duplicate.file_reused and duplicate.expense_id == owner
            service.change_progress(ProgressChange(target_progress="submitted", items=[expected(service.items(owner)[0])]))
            late, _ = service.capture_file(image, "pay.png", "after-submit", device_id=None,
                                           group_mode="auto", role_hint="detail")
            assert late.file_reused and late.expense_id == owner
        finally:
            resume.set()
        assert job.result(timeout=5)
    with service.db.transaction() as db:
        assert source(db, receipt.sha256) == before
    assert service.get_capture(receipt.capture_id).job_status == "done"
    assert service.get_capture(duplicate.capture_id).expense_id == owner
    assert service.get_capture(late.capture_id).expense_id == owner
    replay, created = service.capture_file(image, "pay.png", "duplicate", device_id=None, group_mode="auto")
    assert replay.deduplicated and not created and replay.expense_id == owner
    assert len(service.items()) == 1


def test_batch_rejects_attachment_change_while_waiting_for_digest_lock(tmp_path, monkeypatch):
    service = Service(tmp_path, None, None)
    service.initialize()
    a, b = [service.create(ExpenseFields(title=t, claim_amount_cents=0)).id for t in ("甲", "乙")]
    files = [service.import_file(raw, "材料.bin")[0].sha256 for raw in (b"a", b"b")]
    service.attach(ExpenseAttachment(expense_id=a, sha256=files[0]))
    request = ProgressChange(target_progress="submitted", items=[expected(i) for i in service.items()])
    lookup = Event()
    lock = service._review_lock(files[0])
    def review(digest):
        assert digest == files[0]
        lookup.set()
        return lock
    monkeypatch.setattr(service, "_review_lock", review)
    with ThreadPoolExecutor() as pool:
        with lock:
            task = pool.submit(service.change_progress, request)
            assert lookup.wait(5)
            service.attach(ExpenseAttachment(expense_id=b, sha256=files[1]))
        with pytest.raises(StateConflict, match="关联材料"):
            task.result(timeout=5)
    assert all(i["progress"] == "unsubmitted" for i in service.items())
