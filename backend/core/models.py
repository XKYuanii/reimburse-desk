"""Domain values. Monetary inputs are integer fen, invoice numbers are identifiers."""

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Role = Literal["payment", "detail", "invoice", "itinerary", "other"]
Category = Literal["general", "transport"]
Mode = Literal["overlay", "appendix"]
Cents = Annotated[int, Field(strict=True, ge=0, le=999_999_999_999)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
InvoiceNo = Annotated[str, StringConstraints(pattern=r"^[0-9]{20}$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InvoiceRecord(Model):
    invoice_no: InvoiceNo
    amount_cents: Cents
    issue_date: date | None = None


# Width folding is deliberately narrower than NFKC, which also folds U+202F.
MONEY_WIDTHS = str.maketrans("０１２３４５６７８９，．", "0123456789,.")


class ParseResult(Model):
    role: Role = "other"
    status: Literal["parsed", "unrecognized", "encrypted", "invalid", "limited"] = "unrecognized"
    manually_verified: bool = False
    role_review_required: bool = False
    role_source: Literal["filename", "llm"] | None = None
    ocr_error: str | None = None
    llm_error: str | None = None
    text_llm_notice: str | None = None
    invoice: InvoiceRecord | None = None
    amount_cents: Cents | None = None
    event_date: date | None = None
    provider: str | None = None
    merchant: str | None = None
    item_title: str | None = None
    remarks: str | None = None
    order_no: str | None = None
    paid_amount_cents: Cents | None = None
    list_amount_cents: Cents | None = None
    discount_amount_cents: Cents | None = None
    extracted_facts: list[dict] = Field(default_factory=list)


class SourceFile(ParseResult):
    sha256: Digest
    original_name: str
    format: str
    manual_role: bool = False

    @property
    def payment_exceptions(self) -> list[str]:
        return sorted({str(f.get("value") or "支付证据异常") for f in self.extracted_facts
                       if f.get("field") == "payment_exception"})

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
    sealed: bool = False
    amount_locked: bool = False
    lock_evidence: str = ""
    manual_amount_cents: Cents | None = None
    confirmed_amount_cents: Cents | None = None
    payment_state: Literal["missing", "review", "confirmed"] = "missing"
    payment_warning: str = ""


class ExpenseAttachment(Model):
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
