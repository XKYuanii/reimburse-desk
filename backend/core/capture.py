"""Pure domain logic for mobile capture idempotency, device tokens, and async parse merging."""

import hashlib
import hmac
import re
from typing import Literal

from pydantic import Field, StringConstraints
from typing_extensions import Annotated

from .models import Digest, Model, SourceFile

CaptureId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9._-]{1,128}$")]
DeviceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
GroupMode = Literal["none", "new", "recent", "expense", "auto"]
JobStatus = Literal["queued", "running", "done", "failed"]

_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})


class DeviceRecord(Model):
    device_id: str
    name: DeviceName
    created_at: str
    last_seen_at: str | None = None
    revoked_at: str | None = None


class CaptureReceipt(Model):
    capture_id: CaptureId
    sha256: Digest
    size_bytes: int = Field(strict=True, gt=0)
    original_name: str
    format: str
    received_at: str
    group_mode: GroupMode = "none"
    expense_id: str | None = None
    job_status: JobStatus = "queued"
    job_error: str | None = None
    deduplicated: bool = False
    file_reused: bool = False


def is_heif_container(data: bytes) -> bool:
    """Detect ISO BMFF HEIC/HEIF container by ftyp major or compatible brands."""
    if len(data) < 16 or data[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(data[:4], "big")
    start = 8
    if box_size == 1:
        box_size = int.from_bytes(data[8:16], "big")
        start = 16
    elif box_size == 0:
        box_size = len(data)
    if not start + 8 <= box_size <= len(data) or (box_size - start) % 4:
        return False
    return data[start:start + 4] in _HEIF_BRANDS or any(
        data[i:i + 4] in _HEIF_BRANDS for i in range(start + 8, box_size, 4)
    )


def verify_capture_integrity(
    data: bytes,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> str:
    """Validate uploaded byte length and SHA-256 checksum before committing receipt."""
    if not data:
        raise ValueError("空文件")
    if expected_size is not None and len(data) != expected_size:
        raise ValueError(f"文件字节长度不一致：期望 {expected_size}，实际 {len(data)}")
    actual = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None:
        normalized = expected_sha256.strip().lower()
        if not re.fullmatch("[0-9a-f]{64}", normalized) or not hmac.compare_digest(actual, normalized):
            raise ValueError("文件 SHA-256 哈希校验失败，请重新上传")
    return actual


def decide_capture_idempotency(
    existing_sha256: str | None,
    incoming_sha256: str,
) -> Literal["new", "replay", "conflict"]:
    """Decide whether a capture_id is new, an idempotent replay, or a conflicting payload."""
    if existing_sha256 is None:
        return "new"
    if hmac.compare_digest(existing_sha256, incoming_sha256):
        return "replay"
    return "conflict"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token(token: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_token(token), expected_hash)


def default_draft_title(received_at_iso: str, hint: str | None = None) -> str:
    if hint and hint.strip():
        return hint.strip()[:400]
    stamp = received_at_iso[:16].replace("T", " ")
    return f"手机采集 {stamp}"


def merge_background_parse(current: SourceFile, parsed: SourceFile, *, first_capture: bool = False) -> SourceFile:
    """Merge async parse results into current SourceFile without clobbering manual review."""
    if current.manually_verified:
        return current
    if (current.manual_role and parsed.role != current.role
            and (parsed.vision_candidate or (current.role_version and not first_capture))):
        return current.model_copy(update={"vision_candidate": parsed.vision_candidate, "llm_error": parsed.llm_error,
                                          "llm_error_code": parsed.llm_error_code, "ocr_error": parsed.ocr_error})
    semantics = {key: getattr(parsed, key) for key in (
        "merchant", "item_title", "order_no", "payment_no", "remarks", "paid_amount_cents",
        "list_amount_cents", "discount_amount_cents", "extracted_facts", "paid_at", "ordered_at",
        "paid_at_precision", "ordered_at_precision",
    ) if getattr(parsed, key) is not None and getattr(parsed, key) != []}
    semantics["paid_amount_cents"] = parsed.paid_amount_cents
    semantics["extracted_facts"] = parsed.extracted_facts
    semantics["text_llm_notice"] = parsed.text_llm_notice
    semantics["text_llm_notice_code"] = parsed.text_llm_notice_code
    semantics["llm_error_code"] = parsed.llm_error_code
    semantics["vision_candidate"] = parsed.vision_candidate
    if parsed.llm_error:
        keep_role = current.manual_role or current.role != "other"
        role = current.role if keep_role else parsed.role
        invoice = (current.invoice or parsed.invoice) if role == "invoice" else None
        return current.model_copy(update={
            **semantics, "role": role, "role_source": current.role_source if keep_role else parsed.role_source,
            "role_review_required": current.role_review_required if keep_role else parsed.role_review_required,
            "status": current.status if current.status == "parsed" else parsed.status,
            "invoice": invoice,
            "amount_cents": (invoice.amount_cents if invoice else current.amount_cents
                             if current.amount_cents is not None else parsed.amount_cents),
            "event_date": current.event_date or parsed.event_date,
            "provider": current.provider or parsed.provider,
            "llm_error": parsed.llm_error, "ocr_error": parsed.ocr_error,
        })
    if current.manual_role:
        updates = {
            **semantics, "manual_role": True,
            "status": parsed.status,
            "ocr_error": parsed.ocr_error,
            "llm_error": parsed.llm_error,
            "amount_cents": parsed.amount_cents,
            "event_date": parsed.event_date,
            "provider": parsed.provider,
            "invoice": parsed.invoice if current.role == "invoice" else None,
        }
        return current.model_copy(update=updates)
    return parsed.model_copy(update={
        "sha256": current.sha256,
        "original_name": current.original_name,
        "format": current.format,
    })
