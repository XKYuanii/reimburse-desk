from collections import defaultdict
from collections.abc import Iterable
from hashlib import sha256
from datetime import date
from difflib import SequenceMatcher
import re
import unicodedata

from .models import ExpenseItem, SourceFile


def mixed_itineraries(files):
    return len({f.sha256 for f in files if f.role == "itinerary"}) > 1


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
                 conflicting_numbers: Iterable[str] = (), valid_copies: set[str] | None = None,
                 *, trip_confirmed=False) -> dict:
    sources = list(sources)
    roles = {source.role for source in sources if not source.role_review_required}
    required = {"payment", "detail", "invoice"} if item.category == "general" else {"invoice", "itinerary"}
    missing = sorted(required - roles)
    if mixed_itineraries(sources):
        missing.append("multiple_itineraries")
    invoices = [s for s in sources if s.role == "invoice"]
    if not invoices or pending_invoices(invoices):
        missing.append("invoice_amount")
    elif item.confirmed_amount_cents is not None and item.confirmed_amount_cents > sum(
            bill["amount_cents"] or 0 for bill in invoice_index(invoices).values()):
        missing.append("invoice_coverage")
    trip_status = {}
    if item.category == "transport":
        trips = [s for s in sources if s.role == "itinerary"]
        pays = [(s.sha256, s) for s in sources if s.role == "payment"]
        trip_status["trip_reconciled"] = bool(trip_confirmed and len(trips) == 1 and len(invoice_index(invoices)) == 1
                      and all(trip_invoice(trips[0], bill) for bill in invoices)
                      and pays and set(trip_matches(trips[0], pays)) == {key for key, _ in pays}
                      and item.confirmed_amount_cents == trips[0].amount_cents)
        if any(s.sha256 not in (valid_copies or ()) for s in trips):
            missing.append("itinerary_copy")
        if not item.reason.strip():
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
            "light": "green" if green else "red", "missing": missing, "conflicts": affected, **trip_status}


_GENERIC = re.compile(r"技术服务费|客运服务费?|网约车行程|订单详情|支付明细|充值明细|账单列表|"
                      r"有限公司|有限责任公司|旗舰店|专营店|百货|服务|车费|商品|订单|支付|明细|充值")
_COMPANY = re.compile(r"有限责任公司|股份有限公司|有限公司|旗舰店|专营店|专卖店|官方店")


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value or "").casefold() if c.isalnum())


def merchant_key(value):
    key = normalized(value).removeprefix("全称").removesuffix("全称")
    return key if _COMPANY.sub("", key) else ""


def same_merchant(a, b):
    a, b = sorted((merchant_key(a), merchant_key(b)), key=len)
    return bool(a and (a == b or len(a) >= 6 and b.startswith(a)))


def overlap(a, b, minimum):
    for block in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        if block.size >= minimum and not a[block.a:block.a + block.size].isdigit():
            return True
    return False


def merchant_overlap(a, b):
    a, b = merchant_key(a), merchant_key(b)
    return same_merchant(a, b) or any(overlap(x, y, 3) for x in _COMPANY.split(a) for y in _COMPANY.split(b))


def products(f):
    titles = [f.item_title, *(fact.get("value") for fact in f.extracted_facts if fact.get("field") == "item_title")]
    return {part for title in titles if isinstance(title, str) for part in _GENERIC.split(normalized(title))
            if len(part) >= 2}


def product_overlap(a, b):
    for x in products(a):
        for y in products(b):
            for i, _, size in SequenceMatcher(None, x, y, autojunk=False).get_matching_blocks():
                shared = x[i:i + size]
                if re.search(r"[\u3400-\u9fff]{2}", shared) or (size >= 4 and any(c.isalpha() for c in shared)):
                    return True
    return False


def amount(f):
    if f.role == "payment":
        return f.valid_paid_amount
    if f.role == "invoice":
        return f.invoice.amount_cents if f.invoice else None
    return f.amount_cents


def issue_day(f):
    return (f.invoice.issue_date if f.invoice else None) or f.event_date


def in_invoice_window(day, invoice):
    issued = issue_day(invoice)
    return bool(day and issued and 0 <= (issued - day).days <= 180)


def reference_pair(a, b):
    """Return the signed difference for admissible complementary evidence."""
    if a.role == b.role or "other" in (a.role, b.role):
        return None
    if "invoice" in (a.role, b.role):
        ref, base = (a, b) if a.role == "invoice" else (b, a)
        if not in_invoice_window(base.event_date, ref):
            return None
    else:
        base, ref = (a, b) if a.role == "payment" else (b, a)
        if base.role != "payment":
            return None
        if not (ref.event_date and base.event_date):
            if not (ref.role == "detail" and not ref.event_date and base.event_date
                    and amount(base) == amount(ref) and (merchant_overlap(base.merchant, ref.merchant)
                                                         or product_overlap(base, ref))):
                return None
        elif abs((ref.event_date - base.event_date).days) > 3:
            return None
    paid, face = amount(base), amount(ref)
    if paid is None or face is None:
        return None
    delta = face - paid
    return delta if 0 <= delta <= (min(100, face // 20) if base.role == "payment" else 0) else None


def trip_rows(trip):
    facts = trip.extracted_facts
    if not any(f.get("field") == "trip_rows_verified" and f.get("value") is True for f in facts):
        return []
    entries = [f for f in facts if f.get("field") == "trip_row"]
    if not entries or [f.get("row") for f in entries] != list(range(1, len(entries) + 1)):
        return []
    rows = [f.get("value") for f in entries]
    if any(not isinstance(r, dict) or not r.get("date") or type(r.get("amount_cents")) is not int
           or r["amount_cents"] <= 0 for r in rows):
        return []
    return rows if sum(r["amount_cents"] for r in rows) == trip.amount_cents else []


def trip_invoice(trip, invoice):
    rows = trip_rows(trip)
    day = issue_day(invoice)
    if not (rows and invoice.invoice and day and amount(invoice) == trip.amount_cents):
        return False
    try:
        if not all(in_invoice_window(date.fromisoformat(r["date"]), invoice) for r in rows):
            return False
    except (TypeError, ValueError):
        return False
    description = (invoice.item_title or "") + "".join(str(f.get("value", "")) for f in invoice.extracted_facts
                                                       if f.get("field") == "item_title")
    return bool((trip.provider and trip.provider in (invoice.merchant or "")) or
                re.search(r"客运|运输服务|出租车|网约车|乘车|车费", description))


def trip_matches(trip, payments, carriers=()):
    """Resolve identical rows as a multiset. Never choose one debit out of an ambiguous pool."""
    rows = trip_rows(trip)
    if not rows:
        return []
    buckets = defaultdict(list)
    for index, row in enumerate(rows):
        buckets[row["date"], row["amount_cents"], row.get("provider") or trip.provider].append(index)
    matched = {}
    seen = set()
    for (day, cents, carrier), indices in buckets.items():
        options = []
        hashes = set()
        for key, pay in payments:
            if str(pay.event_date) != day or pay.valid_paid_amount != cents:
                continue
            title = pay.item_title or ""
            ride = re.search(r"客运|乘车|打车|出行|车费|网约车", title)
            named = {name for name in carriers if name and name in title}
            if not ride or (carrier and named and carrier not in named):
                continue
            if carrier and carrier not in title and carrier != pay.provider and carrier not in (pay.merchant or ""):
                continue
            if pay.sha256 in hashes:
                return []
            hashes.add(pay.sha256)
            options.append(key)
        if len(set(options)) != len(indices) or len(options) != len(indices) or seen.intersection(options):
            return []
        seen.update(options)
        matched.update(zip(indices, sorted(options)))
    return [matched[index] for index in range(len(rows))]


def matches(item: ExpenseItem, source: SourceFile, attached=()) -> bool:
    if attached:
        payments = [f for f in attached if f.role == "payment"]
        anchors = payments if source.role == "invoice" and payments else attached
        return any(reference_pair(f, source) is not None for f in anchors)
    if item.claim_amount_cents != source.amount_cents:
        return False
    if source.role == "invoice":
        return in_invoice_window(item.expense_date, source)
    return item.expense_date is not None and item.expense_date == source.event_date


def candidates(item: ExpenseItem, sources: Iterable[SourceFile], linked: set[str], attached=()) -> list[SourceFile]:
    return [s for s in sources if s.sha256 not in linked and matches(item, s, attached)]
