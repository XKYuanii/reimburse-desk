from hashlib import sha256

import pytest

from backend.core.capture import (
    decide_capture_idempotency, is_heif_container, merge_background_parse, verify_capture_integrity,
)
from backend.core.models import InvoiceRecord, SourceFile
from backend.api.routes import _import_clipboard
from backend.infra import clipboard
from backend.main import create_app
from backend.infra.db import source
from backend.infra.documents import enhance_image
from backend.infra.settings import LLMSettings
from backend.core.models import ExpenseFields, ExpenseAttachment, ParseResult


@pytest.fixture
def service(tmp_path):
    service = create_app(tmp_path, start_worker=False).state.service
    service.initialize()
    return service


@pytest.mark.parametrize("role", ["detail", "payment"])
def test_vision_only_fills_reference_fields_for_confirmed_role(role, monkeypatch):
    local = SourceFile(role=role, sha256="a"*64, original_name="material.png", format="png",
                       order_no="ORDER12345", status="parsed", item_title="本地品名")
    reply = ParseResult(role=role, status="parsed", role_review_required=True, role_source="llm",
                        item_title="模型品名", amount_cents=5959)
    monkeypatch.setattr("backend.infra.ocr.llm_vision.recognize", lambda *args: reply)
    config = LLMSettings(enabled=True, model="test", base_url="https://example.com",
                         send_payment_images=True, send_detail_images=True, send_invoice_images=True)
    def enhance(record):
        return enhance_image(record, record, b"\x89PNG\r\n\x1a\n", None, config, None)
    result = enhance(local)
    assert (result.role, result.role_source, result.role_review_required) == (role, None, False)
    assert (result.item_title, result.order_no, result.amount_cents, result.valid_paid_amount) == ("本地品名", "ORDER12345", 5959, None)
    assert enhance(local.model_copy(update={"role": "other"})).role_review_required


def test_repair_uses_only_local_invoice_and_is_idempotent(service, pdf, number, monkeypatch):
    raw = pdf(["电子发票", "发票号码：" + number, "（小写）￥59.59", "备", "注", "订单号:ORDER12345"])
    receipt, _ = service.capture_file(raw, "invoice.pdf", "repair", device_id=None)
    assert service.process_next_job()
    with service.db.transaction(write=True) as db:
        old = source(db, receipt.sha256).model_copy(update={"order_no": None, "manual_role": True})
        service._save_source(db, old)
    def unexpected(*args):
        pytest.fail("local repair called an external adapter")
    monkeypatch.setattr(service, "_enhance_image", unexpected)
    monkeypatch.setattr(service, "_enhance_text", unexpected)
    queued = service.reprocess(receipt.sha256, None, None, local_repair=True)
    assert service.reprocess(receipt.sha256, None, None, local_repair=True) == queued
    assert service.process_next_job()
    assert service.reprocess(receipt.sha256, None, None, local_repair=True) == {**queued, "job_status": "done"}
    with service.db.transaction() as db:
        repaired = source(db, receipt.sha256)
        assert repaired.order_no == "ORDER12345" and repaired.manual_role


def test_manual_move_rolls_back_confirmation_receipt_and_revision(service, monkeypatch):
    receipt, _ = service.capture_file(b"test", "订单详情.png", "manual-move", device_id=None, group_mode="auto")
    monkeypatch.setattr(service.ocr, "recognize_layout", lambda path: "", raising=False)
    assert service.process_next_job()
    old_id = service.get_capture(receipt.capture_id).expense_id
    target = service.create(ExpenseFields(title="目标", claim_amount_cents=0))
    revision = service.sync_state()["revision"]
    with service.db.transaction() as db:
        before = source(db, receipt.sha256)
    assert before.role_review_required

    def fail(db):
        assert source(db, receipt.sha256).manual_role
        assert db.execute("SELECT expense_id FROM captures WHERE capture_id=?", (receipt.capture_id,)).fetchone()[0] == target.id
        assert [row[0] for row in db.execute("SELECT expense_id FROM attachments")] == [target.id]
        raise RuntimeError("writeback")

    monkeypatch.setattr(service, "_reconcile", fail)
    with pytest.raises(RuntimeError, match="writeback"):
        service.attach(ExpenseAttachment(expense_id=target.id, sha256=receipt.sha256), expected_role="detail")
    assert service.sync_state()["revision"] == revision
    assert service.get_capture(receipt.capture_id).expense_id == old_id
    with service.db.transaction() as db:
        assert [row[0] for row in db.execute("SELECT expense_id FROM attachments")] == [old_id]
        assert source(db, receipt.sha256) == before


def test_capture_origin_survives_device_removal_and_local_imports(service, monkeypatch):
    device, _ = service.register_device("手机")
    service.capture_file(b"receipt", "phone.pdf", "phone", device_id=device.device_id)
    monkeypatch.setattr(clipboard, "read_clipboard", lambda: [clipboard.ClipboardItem("local.pdf", b"receipt")])
    for _ in range(4):
        result = _import_clipboard(service, "none")
        assert len(result["receipts"]) == 1 and not result["errors"]
    assert service.list_captures(limit=1)[0].capture_id != "phone"
    assert [row.capture_id for row in service.list_captures(limit=1, origin="device")] == ["phone"]
    assert len(service.list_captures(origin="local")) == 4
    service.revoke_device(device.device_id)
    assert service.delete_revoked_devices(device.device_id) == 1
    service.initialize()
    with service.db.transaction() as db:
        assert tuple(db.execute("SELECT device_id,origin FROM captures WHERE capture_id='phone'").fetchone()) == (None, "device")
    assert service.list_captures(limit=1, origin="device")[0].capture_id == "phone"


def test_migrate_capture_origin_only_from_surviving_device_id(service):
    device, _ = service.register_device("手机")
    for cid, owner in [("known", device.device_id), ("unlinked", device.device_id), ("local", None)]:
        service.capture_file(b"shared original", "same.pdf", cid, device_id=owner)
    with service.db.transaction(write=True) as db:
        db.execute("UPDATE captures SET device_id=NULL WHERE capture_id='unlinked'")
        db.execute("DROP INDEX captures_by_origin")
        db.execute("ALTER TABLE captures DROP COLUMN origin")
        db.execute("PRAGMA user_version=13")
    service.initialize()
    assert [row.capture_id for row in service.list_captures(origin="device")] == ["known"]
    assert {row.capture_id for row in service.list_captures(origin="local")} == {"unlinked", "local"}


def test_ftyp_respects_declared_box_and_brand_positions():
    def box(major, compatible=b"", minor=b"\0" * 4):
        payload = major + minor + compatible
        return (8 + len(payload)).to_bytes(4, "big") + b"ftyp" + payload

    assert is_heif_container(box(b"heic"))
    assert is_heif_container(box(b"isom", b"avc1" * 14 + b"mif1"))
    assert is_heif_container(b"\0\0\0\1ftyp" + (24).to_bytes(8, "big") + b"heix" + bytes(4))
    assert not is_heif_container(box(b"isom", minor=b"heic") + b"heic")
    assert not is_heif_container(box(b"heic", b"mif1")[:-3])
    assert not is_heif_container(b"\0\0\0\x0cftypheic" + bytes(4))


def test_integrity_and_retry_decisions():
    original = b"receipt\x00\xff\r\n"
    digest = sha256(original).hexdigest()
    assert verify_capture_integrity(original, digest.upper(), len(original)) == digest
    assert decide_capture_idempotency(None, digest) == "new"
    assert decide_capture_idempotency(digest, verify_capture_integrity(original)) == "replay"
    assert decide_capture_idempotency(digest, verify_capture_integrity(original[::-1])) == "conflict"
    for data, expected, size in [(b"", None, None), (original[:-1], None, len(original)),
                                 (original[::-1], digest, len(original)), (original, "哈" * 64, None)]:
        with pytest.raises(ValueError):
            verify_capture_integrity(data, expected, size)


def test_worker_merges_observations_without_changing_human_decisions():
    identity = dict(sha256="a" * 64, original_name="收件.heic", format="heic")
    invoice = InvoiceRecord(invoice_no="0" * 20, amount_cents=715)
    parsed = SourceFile(**(identity | {"original_name": "识别副本.png", "format": "png"}),
                        role="invoice", status="parsed", invoice=invoice, amount_cents=715)
    manual = SourceFile(**identity, role="invoice", invoice=invoice.model_copy(update={"amount_cents": 800}),
                        amount_cents=800, status="parsed", manually_verified=True)
    assert merge_background_parse(manual, parsed) == manual
    for role in ("other", "detail"):
        current = SourceFile(**identity, role=role, manual_role=True)
        merged = merge_background_parse(current, parsed)
        assert (merged.role, merged.manual_role, merged.invoice, merged.amount_cents) == (role, True, None, 715)
    guess = SourceFile(**identity, role="payment", role_review_required=True)
    merged = merge_background_parse(guess, parsed)
    assert (merged.role, merged.invoice, merged.original_name, merged.format) == ("invoice", invoice, "收件.heic", "heic")
    legacy = SourceFile(**identity, role="itinerary")
    assert merge_background_parse(legacy, parsed).role == "invoice"


def test_legacy_sql_role_other_overrides_detected_detail():
    from backend.infra.db import source_from_row

    detected = SourceFile(sha256="b" * 64, original_name="订单.pdf", format="pdf",
                          role="detail", status="parsed", role_review_required=True)
    current = source_from_row({"role": "other", "parse_json": detected.model_dump_json(exclude={"manual_role"})})
    merged = merge_background_parse(current, detected)
    assert merged.role == "other" and merged.manual_role and not merged.role_review_required
