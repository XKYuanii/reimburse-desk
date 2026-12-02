from hashlib import sha256

import pytest

from backend.core.capture import (
    decide_capture_idempotency, is_heif_container, merge_background_parse, verify_capture_integrity,
)
from backend.core.models import InvoiceRecord, SourceFile
from backend.api.routes import _import_clipboard
from backend.infra import clipboard
from backend.main import create_app


@pytest.fixture
def service(tmp_path):
    service = create_app(tmp_path, start_worker=False).state.service
    service.initialize()
    return service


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
