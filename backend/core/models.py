"""Domain values. Monetary inputs are integer fen, invoice numbers are identifiers."""

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Role = Literal["payment", "detail", "invoice", "itinerary", "other"]
Category = Literal["general", "transport"]
Progress = Literal["unsubmitted", "submitted", "reimbursed"]
Version = Annotated[int, Field(strict=True, ge=0)]
Rotation = Annotated[int, Field(strict=True, ge=0, le=270, multiple_of=90)]
Mode = Literal["overlay", "appendix", "standalone"]
Cents = Annotated[int, Field(strict=True, ge=0, le=999_999_999_999)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
InvoiceNo = Annotated[str, StringConstraints(pattern=r"^[0-9]{20}$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OrientationRequest(Model):
    rotation: Rotation
    expected_rotation_version: Version


class ManualOrientation(OrientationRequest):
    mode: Literal["manual"] = "manual"


class AutoOrientation(Model):
    mode: Literal["auto"]
    expected_rotation_version: Version


class InvoiceRecord(Model):
    invoice_no: InvoiceNo
    amount_cents: Cents
    issue_date: date | None = None


# Width folding is deliberately narrower than NFKC, which also folds U+202F.
MONEY_WIDTHS = str.maketrans("０１２３４５６７８９，．", "0123456789,.")
PAYMENT_BLOCKERS = frozenset({"交易方向或状态不符合已支付支出", "非人民币交易", "金额单位非货币", "支付金额证据冲突"})
ORDER_LABEL = r"商户单号|商家订单号|商户订单号|交易订单号|订单编号|订单号码?|行程单号"
PAYMENT_LABEL = r"(?:支付宝|微信)?交易单号|(?:支付宝|微信)?交易号|支付订单号|支付单号|(?:支付|交易|银行)?流水号"


class VisionCandidate(Model):
    role: Role
    amount_cents: Cents | None
    event_date: date | None
    invoice: InvoiceRecord | None = None
    conflicts: list[str]
    weak_role: bool = False


class RecognitionDiffItem(Model):
    field: Literal[
        "role",
        "amount_cents",
        "paid_invalidate",
        "event_date",
        "invoice_no",
        "invoice_amount_cents",
        "invoice_issue_date",
        "item_title",
        "merchant",
        "order_no",
        "payment_no",
        "remarks",
        "payment_exceptions",
        "statement_row",
        "trip_row",
        "trip_rows_verified",
        "category",
    ]
    label: str
    before: str
    after: str


class ManualRecognitionProposal(Model):
    id: str
    source_sha: str
    channel: Literal["local", "vision", "text"]
    role: Role
    amount_cents: Cents | None = None
    paid_amount_cents: Cents | None = None
    invalidate_paid: bool = False
    event_date: date | None = None
    invoice: InvoiceRecord | None = None
    item_title: str | None = None
    merchant: str | None = None
    remarks: str | None = None
    order_no: str | None = None
    payment_no: str | None = None
    extracted_facts: list[dict] = Field(default_factory=list)
    diffs: list[RecognitionDiffItem]


class ManualRecognitionFeedback(Model):
    channel: Literal["local", "vision", "text"]
    outcome: Literal["pending", "unchanged", "empty"] = "empty"
    summary: str
    updated_at: str
    proposal: ManualRecognitionProposal | None = None
    error: bool = False


class ParseResult(Model):
    rotation: Rotation = 0
    rotation_source: Literal["auto", "manual"] = "auto"
    rotation_version: Version = 0
    role: Role = "other"
    status: Literal["parsed", "unrecognized", "encrypted", "invalid", "limited"] = "unrecognized"
    manually_verified: bool = False
    role_review_required: bool = False
    role_source: Literal["filename", "llm"] | None = None
    ocr_error: str | None = None
    llm_error: str | None = None
    llm_error_code: str | None = None
    vision_candidate: VisionCandidate | None = None
    text_llm_notice: str | None = None
    text_llm_notice_code: str | None = None
    last_recognition: ManualRecognitionFeedback | None = None
    invoice: InvoiceRecord | None = None
    amount_cents: Cents | None = None
    event_date: date | None = None
    paid_at: str | None = None
    ordered_at: str | None = None
    paid_at_precision: Literal["minute", "second"] | None = None
    ordered_at_precision: Literal["minute", "second"] | None = None
    provider: str | None = None
    merchant: str | None = None
    item_title: str | None = None
    remarks: str | None = None
    order_no: str | None = None
    payment_no: str | None = None
    paid_amount_cents: Cents | None = None
    list_amount_cents: Cents | None = None
    discount_amount_cents: Cents | None = None
    extracted_facts: list[dict] = Field(default_factory=list)

    @property
    def payment_exceptions(self) -> list[str]:
        return sorted({str(f.get("value") or "支付证据异常") for f in self.extracted_facts
                       if f.get("field") == "payment_exception"})

    def preserves_evidence(self, previous: "ParseResult") -> bool:
        """Require an independent read to substantiate the existing financial evidence."""
        if self.status != "parsed" or self.role != previous.role or self.role_review_required:
            return False
        for key in ("amount_cents", "paid_amount_cents", "list_amount_cents", "discount_amount_cents",
                    "order_no", "payment_no", "event_date", "provider", "merchant", "item_title",
                    "paid_at", "paid_at_precision", "ordered_at", "ordered_at_precision"):
            value = getattr(previous, key)
            if value is not None and getattr(self, key) != value:
                return False
        if previous.invoice and (not self.invoice or any(getattr(self.invoice, key) != value
                for key, value in previous.invoice if value is not None)):
            return False
        # Order numbers and payment exceptions can also be carried solely by facts.
        def facts(record, field):
            return {str(f.get("value")) for f in record.extracted_facts if f.get("field") == field}
        return (facts(self, "payment_exception") == facts(previous, "payment_exception")
                and facts(self, "multiple_order_numbers") == facts(previous, "multiple_order_numbers")
                and all(facts(previous, key) <= facts(self, key) for key in
                        ("order_no", "payment_no", "category", "trip_row", "trip_rows_verified", "statement_row", "invoice_order_refs")))


class SourceFile(ParseResult):
    role_version: Version = 0
    local_repair_version: Version = 0
    auto_rotation: Rotation = 0
    sha256: Digest
    original_name: str
    format: str
    manual_role: bool = False
    import_epoch: int | None = None

    def source_json(self, *, diagnostics=True) -> str:
        # Keep the v18 field order and nulls for existing fields. Diagnostic codes
        # are optional storage metadata and never part of a transaction fingerprint.
        codes = ("llm_error_code", "text_llm_notice_code", "last_recognition")
        excluded = {"import_epoch", *(key for key in codes if not diagnostics or getattr(self, key) is None)}
        return self.model_dump_json(exclude=excluded)

    @property
    def valid_paid_amount(self) -> int | None:
        detected = next((f.get("value") for f in self.extracted_facts if f.get("field") == "role"), self.role)
        if (self.role == detected == "payment" and self.status == "parsed"
                and not self.role_review_required and not self.payment_exceptions):
            return self.paid_amount_cents
        return None


class ExpenseFields(Model):
    title: Title
    category: Category = "general"
    claim_amount_cents: Cents
    reason: Reason = ""
    expense_date: date | None = None


class ExpenseItem(ExpenseFields):
    id: str
    amount_source: Literal["manual", "payment", "estimated", "pending"] = "manual"
    auto_created: bool = False
    title_locked: bool = False
    category_locked: bool = False
    reason_locked: bool = False
    expense_date_locked: bool = False
    sealed: bool = False
    legacy_sealed: bool = False
    progress: Progress = "unsubmitted"
    submitted_amount_cents: Cents | None = None
    submitted_at: str | None = None
    reimbursed_at: str | None = None
    state_version: Version = 0
    amount_version: Version = 0
    amount_locked: bool = False
    lock_evidence: str = ""
    manual_amount_cents: Cents | None = None
    confirmed_amount_cents: Cents | None = None
    payment_state: Literal["missing", "review", "confirmed"] = "missing"
    payment_warning: str = ""


class ExpectedProgress(Model):
    id: str
    expected_progress: Progress
    expected_state_version: Version
    expected_amount_version: Version


class ProgressChange(Model):
    target_progress: Progress
    items: Annotated[list[ExpectedProgress], Field(min_length=1)]


class BatchDelete(Model):
    items: Annotated[list[ExpectedProgress], Field(min_length=1)]
    allow_protected: Annotated[bool, Field(strict=True)] = False


class PayoutQuery(Model):
    received_amount_cents: Cents
    scope: Literal["submitted", "unreimbursed", "selected"] | None = None
    selected_ids: list[str] = Field(default_factory=list)
    required_ids: list[str] = Field(default_factory=list)
    excluded_ids: list[str] = Field(default_factory=list)


class PayoutExpected(Model):
    id: str
    progress: Progress
    state_version: Version
    amount_version: Version
    amount_cents: Cents | None


class PayoutConfirm(PayoutQuery):
    idempotency_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,128}$")]
    snapshot: list[PayoutExpected]
    matched_ids: Annotated[list[str], Field(min_length=1)]
    return_ids: list[str] = Field(default_factory=list)
    confirm_difference: Annotated[bool, Field(strict=True)] = False


class ExpenseAttachment(Model):
    transaction_id: str | None = None
    expense_id: str
    sha256: Digest
    allocation_cents: Cents | None = None


def parse_cents(value: str) -> int:
    value = value.translate(MONEY_WIDTHS).strip()
    if value.startswith(("¥", "￥")):
        value = value[1:].strip()
    value = value.replace("\u00a0", " ")
    if " " in value:
        if not re.fullmatch(r"[0-9]{1,3}(?: [0-9]{3})+(?:\.[0-9]{1,2})?", value):
            raise ValueError("Ambiguous currency amount")
        value = value.replace(" ", ",")
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?", value):
        raise ValueError("Invalid currency amount")
    if len(value) > 18:
        raise ValueError("Currency amount is too large")
    cents = int(Decimal(value.replace(",", "")) * 100)
    if cents > 999_999_999_999:
        raise ValueError("Currency amount is too large")
    return cents


def yuan(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def read_date(value: str) -> date | None:
    match = re.search(r"(?<!\d)(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})(?!\d)", value)
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            pass
    return None
