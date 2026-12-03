"""Validate text-model selections against evidence held by the current local OCR session."""
import re

from pydantic import ConfigDict, Field

from .models import Category, Model, Role, read_date
from .parsers.screenshot_parser import _LIST, _PROMO, _noncurrency_unit, parse_screenshot
from .redactor import RedactedText, _AMOUNT_LINE


class Selection(Model):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    paid_line_id: str | None = Field(default=None, pattern=r"^L[1-9][0-9]{0,5}$")
    list_line_id: str | None = Field(default=None, pattern=r"^L[1-9][0-9]{0,5}$")
    date_line_id: str | None = Field(default=None, pattern=r"^L[1-9][0-9]{0,5}$")
    order_placeholder: str | None = Field(default=None, pattern=r"^\[(ORD|INV)_[1-9][0-9]{0,5}\]$")
    role: Role | None = None
    merchant: str | None = Field(default=None, min_length=1, max_length=100)
    item_title: str | None = Field(default=None, min_length=1, max_length=100)
    category: Category | None = None
    is_non_expense: bool | None = None


def validate_selection(value, document: RedactedText) -> Selection:
    try:
        result = Selection.model_validate(value)
        if not result.model_fields_set:
            raise ValueError()
        for ref in (result.paid_line_id, result.list_line_id, result.date_line_id):
            if ref is not None and ref not in document.visible:
                raise ValueError()
        if result.order_placeholder and result.order_placeholder not in document.placeholders:
            raise ValueError()
        for name in (result.merchant, result.item_title):
            if name and ("[" in name or "]" in name or not any(name in line for line in document.visible.values())):
                raise ValueError()
        return result
    except ValueError:
        raise ValueError("纯文本字段整理返回的字段或证据引用无效") from None


def needs_assist(local):
    if local.manually_verified or local.status in ("invalid", "encrypted"):
        return False
    if local.role in ("invoice", "itinerary") and local.status == "parsed":
        return False
    if local.role == "other" or local.status == "unrecognized" or local.role_review_required or not (local.item_title or local.merchant):
        return True
    if local.paid_amount_cents is not None:
        return False
    blocked = any(f.get("field") == "payment_exception" and f.get("source") != "text_llm" for f in local.extracted_facts)
    return not (blocked and local.event_date and (local.order_no or local.payment_no))


def retain_on_fallback(previous, local):
    """A partial retry of the same original must not erase previously established evidence."""
    if previous.status != "parsed" or local.role not in ("other", previous.role):
        return local
    updates = {}
    fields = ["merchant", "item_title", "order_no", "payment_no", "event_date", "provider", "remarks"]
    conflict = any(getattr(local, name) is not None and getattr(previous, name) is not None
                   and getattr(local, name) != getattr(previous, name)
                   for name in ("order_no", "payment_no", "event_date", "paid_amount_cents", "amount_cents"))
    if (not conflict and not previous.payment_exceptions and not local.payment_exceptions
            and local.status in ("parsed", "unrecognized")):
        fields.extend(("amount_cents", "paid_amount_cents", "list_amount_cents", "discount_amount_cents"))
    for field in fields:
        if getattr(local, field) is None and getattr(previous, field) is not None:
            updates[field] = getattr(previous, field)
    if local.role == "other":
        updates.update(role=previous.role, role_review_required=previous.role_review_required, role_source=previous.role_source)
    if local.status == "unrecognized" and updates:
        updates["status"] = previous.status
    facts = [fact for fact in previous.extracted_facts if fact.get("field") in updates]
    return local.model_copy(update={**updates, "extracted_facts": [*local.extracted_facts, *facts]})


def _cited_amounts(document, selection):
    lines = document.originals
    citations = {}
    for ref, field in ((selection.paid_line_id, "paid_amount_cents"), (selection.list_line_id, "list_amount_cents")):
        if ref is None:
            continue
        index = int(ref[1:]) - 1
        line = lines[index]
        if document.visible[ref] != line or not _AMOUNT_LINE.fullmatch(line) or _noncurrency_unit(lines, index):
            continue
        # Restrict original price to a complete CNY price, with no promo/unit suffix.
        if field == "list_amount_cents" and not re.fullmatch(
                rf"(?:(?:{_LIST})[: ]*)?[¥]?\s*\d+(?:,\d{{3}})*(?:\.\d{{1,2}})?\s*元?", line):
            continue
        if field == "paid_amount_cents":
            if index and not re.search(r"[\u3400-\u9fff]", line.lstrip("人民币").rstrip("元")) and _PROMO.search(lines[index-1]):
                continue
        citations[field] = index
    return parse_screenshot("\n".join(lines), cited_lines=citations)


def apply_selection(local, document, selection):
    if local.manually_verified:
        return local
    updates, facts = {}, []

    def add(field, value, evidence):
        if value is not None and getattr(local, field, None) is None:
            updates[field] = value
            facts.append(dict(field=field, value=value, snippet=evidence, source="text_llm"))

    if (local.role == "other" or local.role_source == "filename") and not local.manual_role and selection.role:
        updates.update(role=selection.role, role_review_required=True, role_source="llm")
    role = updates.get("role", local.role)
    if selection.is_non_expense and local.paid_amount_cents is None:
        facts.append(dict(field="payment_exception", value="疑似非支出，请人工核对", snippet="非支出提示", source="text_llm"))
    if (role in ("detail", "payment") and not selection.is_non_expense and not local.payment_exceptions
            and local.status != "limited" and (selection.paid_line_id or selection.list_line_id)):
        checked = _cited_amounts(document, selection)
        exceptions = [f for f in checked.extracted_facts if f.get("field") == "payment_exception"]
        if exceptions:
            facts.extend(exceptions)
            updates["paid_amount_cents"] = None
            if role == "payment":
                updates["amount_cents"] = None
        else:
            add("paid_amount_cents", checked.paid_amount_cents, selection.paid_line_id)
            add("list_amount_cents", checked.list_amount_cents, selection.list_line_id)
            add("amount_cents", updates.get("paid_amount_cents", updates.get("list_amount_cents") if role == "detail" else None),
                "本地金额复核")
    if ref := selection.date_line_id:
        date = read_date(document.visible[ref])
        if date and date == read_date(document.originals[int(ref[1:])-1]) and not local.event_date:
            updates["event_date"] = date
            facts.append(dict(field="event_date", value=date.isoformat(), snippet=ref, source="text_llm"))
    if ref := selection.order_placeholder:
        if ref.startswith("[ORD_"):
            for field in document.order_fields.get(ref, ()):
                add(field, document.placeholders[ref], ref)
        else:
            facts.append(dict(field="invoice_no", value=document.placeholders[ref], snippet=ref, source="text_llm"))
    for field in ("merchant", "item_title"):
        add(field, getattr(selection, field), "脱敏原文")
    if selection.category:
        facts.append(dict(field="category", value=selection.category, snippet="费用类别建议", source="text_llm"))
    if facts:
        removed = {key for key, value in updates.items() if value is None}
        existing = [f for f in local.extracted_facts if f.get("field") not in removed]
        updates["extracted_facts"] = [*existing, *facts]
    if local.status == "unrecognized" and role in ("detail", "payment") and updates.get("amount_cents") is not None:
        updates["status"] = "parsed"
    return local.model_copy(update=updates)
