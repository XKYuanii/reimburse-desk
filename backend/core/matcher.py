from collections import defaultdict
from collections.abc import Iterable
from hashlib import sha256

from .models import ExpenseItem, SourceFile


def content_hash(content: bytes) -> str:
    return sha256(content).hexdigest()


def invoice_index(sources: Iterable[SourceFile]) -> dict[str, dict]:
    """One invoice per number. Retain every observation when amounts disagree."""
    groups = defaultdict(dict)
    for source in sources:
        if source.role == "invoice" and source.status == "parsed" and source.invoice:
            groups[source.invoice.invoice_no][source.sha256] = source.invoice.amount_cents
    index = {}
    for number, observations in sorted(groups.items()):
        amounts = sorted(set(observations.values()))
        index[number] = dict(invoice_no=number, amount_cents=amounts[0] if len(amounts) == 1 else None,
                             conflict=len(amounts) > 1, observed_amounts=amounts,
                             source_hashes=sorted(observations))
    return index


def pending_invoices(sources: Iterable[SourceFile]) -> dict[str, SourceFile]:
    return {s.sha256: s for s in sources if s.role == "invoice" and
            (s.status != "parsed" or s.invoice is None)}


def completeness(item: ExpenseItem, sources: Iterable[SourceFile],
                 conflicting_numbers: Iterable[str] = (), valid_copies: set[str] | None = None) -> dict:
    sources = list(sources)
    roles = {source.role for source in sources if not source.role_review_required}
    required = {"payment", "detail", "invoice"} if item.category == "general" else {"invoice", "itinerary"}
    missing = sorted(required - roles)
    invoices = [s for s in sources if s.role == "invoice"]
    if not invoices or pending_invoices(invoices):
        missing.append("invoice_amount")
    elif item.confirmed_amount_cents is not None and item.confirmed_amount_cents > sum(
            bill["amount_cents"] or 0 for bill in invoice_index(invoices).values()):
        missing.append("invoice_coverage")
    if item.category == "transport" and valid_copies is not None:
        trips = [s for s in sources if s.role == "itinerary"]
        if trips and any(s.sha256 not in valid_copies for s in trips):
            missing.append("itinerary_copy")
    if item.category == "transport" and not item.reason.strip():
        missing.append("reason")
    conflicts = set(conflicting_numbers)
    for number, record in invoice_index(sources).items():
        if record["conflict"]:
            conflicts.add(number)
    affected = sorted({s.invoice.invoice_no for s in sources if s.role == "invoice" and s.invoice
                       and s.invoice.invoice_no in conflicts})
    complete = not missing and not affected
    payments = [s for s in sources if s.role == "payment"]
    confirmed = item.confirmed_amount_cents is not None and any(s.valid_paid_amount is not None for s in payments)
    green = complete and confirmed and not item.payment_warning and not any(s.payment_exceptions for s in payments)
    return {"materials_complete": complete, "payment_confirmed": confirmed,
            "light": "green" if green else "red", "missing": missing, "conflicts": affected}


def matches(item: ExpenseItem, source: SourceFile) -> bool:
    return (item.expense_date is not None and item.expense_date == source.event_date
            and item.claim_amount_cents == source.amount_cents)


def candidates(item: ExpenseItem, sources: Iterable[SourceFile], linked: set[str]) -> list[SourceFile]:
    return [s for s in sources if s.sha256 not in linked and matches(item, s)]
