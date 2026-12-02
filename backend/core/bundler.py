"""Transaction evidence and reconciliation. All inputs belong to the caller's snapshot."""
from dataclasses import dataclass, field
from hashlib import sha256
from collections import defaultdict
from itertools import combinations, product
from pathlib import PureWindowsPath
import json
import re
import unicodedata

from .matcher import invoice_index
from .models import ExpenseItem, SourceFile
from .product_names import extended_name


def normalize_order(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or "")).upper()


def labeled_orders(text):
    return set(re.findall(r"(?:订单编号|商户订单号|订单号码?|行程单号)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9-]{5,63})(?![A-Za-z0-9-])",
                          unicodedata.normalize("NFKC", text or "")))


def labeled_order(text):
    tokens = labeled_orders(text)
    return tokens.pop() if len(tokens) == 1 else None


def strong_keys(file):
    if file.status != "parsed" or file.role_review_required or file.role == "other":
        return set()
    keys = set()
    if file.role == "invoice" and file.invoice:
        keys.add(("invoice", file.invoice.invoice_no))
    keys.update(("order", order) for order in order_numbers(file))
    return keys


def order_numbers(file):
    if file.role == "invoice" and any(f.get("field") == "multiple_order_numbers" for f in file.extracted_facts):
        return set()
    values = [file.order_no, labeled_order(file.remarks)]
    if file.role == "invoice":
        values.extend(labeled_orders(file.remarks))
    values.extend(f.get("value") for f in file.extracted_facts if f.get("field") == "order_no")
    orders = {normalize_order(v) for v in values if isinstance(v, str) and v.strip()}
    return set() if file.role == "invoice" and len(orders) > 1 else orders


def payment_groups(files):
    """Connected components of payment originals linked by any common identifier."""
    by_hash = {f.sha256: f for f in files if f.role == "payment"}
    aliases = defaultdict(list)
    for digest, f in by_hash.items():
        for order in order_numbers(f):
            aliases[order].append(digest)
    while by_hash:
        _, first = by_hash.popitem()
        group = [first]
        for f in group:
            for order in order_numbers(f):
                for digest in aliases.pop(order, []):
                    if digest in by_hash:
                        group.append(by_hash.pop(digest))
        yield group


@dataclass(frozen=True)
class Transaction:
    id: str
    expense_id: str
    files: tuple[SourceFile, ...]
    allocations: dict = field(default_factory=dict)
    legacy: bool = False

    @property
    def hashes(self):
        return {f.sha256 for f in self.files}

    @property
    def keys(self):
        return set().union(*(strong_keys(f) for f in self.files))

    def summary(self, payment_warning=None):
        invoices = invoice_index(self.files)
        payments = [f for f in self.files if f.role == "payment"]
        original, _ = transaction_payment(payments, {}, legacy=self.legacy)
        paid, _ = transaction_payment(self.files, self.allocations, legacy=self.legacy)
        dates = sorted({d for f in self.files if (d := f.event_date)})
        return dict(id=self.id, expense_id=self.expense_id, source_hashes=sorted(self.hashes),
                    title=draft_title(self.files), merchant=next((f.merchant or f.provider for f in self.files
                                                                if f.merchant or f.provider), None),
                    roles=sorted({f.role for f in self.files}), date=dates[0].isoformat() if dates else None,
                    paid_cents=None if payment_warning else paid, original_paid_cents=original,
                    invoice_cents=sum(r["amount_cents"] for r in invoices.values())
                    if invoices and all(not r["conflict"] for r in invoices.values()) else None)


def _title_choice(files, reason, filename_fallback):
    files = tuple(files)
    choices = []
    products = []
    for f in files:
        if f.item_title:
            products.append((0 if f.role == "detail" else 1, f.item_title, f.sha256))
        if f.role == "itinerary":
            choices.append((1, 0, (f.provider or "出行") + "车费" + (" · " + reason if reason else "")))
        if f.merchant:
            choices.append((2, 0, f.merchant))
        stem = re.sub(r"[_\s]+", " ", PureWindowsPath(f.original_name).stem).strip(" .-")
        if filename_fallback and stem:
            choices.append((3, 0, stem))
    if products:
        priority, base, digest = min(products)
        candidates = [title for _, title, sha in products if sha != digest]
        candidates.extend(fact["value"] for f in files if f.sha256 != digest for fact in f.extracted_facts
                          if fact.get("field") == "item_title" and isinstance(fact.get("value"), str))
        return 0, priority, extended_name(base, candidates)
    return min(choices, default=(4, 0, "待核对材料" if filename_fallback else ""))


def draft_title(files, reason="", *, filename_fallback=True):
    return _title_choice(files, reason, filename_fallback)[2][:400]


def expense_draft_title(groups, reason):
    # An extension observed in another purchase cannot complete this product.
    return min(_title_choice(t.files, reason, True) for t in groups)[2][:400]


def denied(left, right, rejections):
    return bool(rejections) and any(tuple(sorted(pair)) in rejections for pair in product(left, right))


def relation(left, right, rejections, *, sealed=False):
    """Only 'strong' permits an unattended bind. 'combine' keeps both transactions."""
    if sealed or denied(left.hashes, right.hashes, rejections):
        return None
    if left.keys & right.keys:
        return "strong"
    a, b = left.files, right.files
    comparable = [(x, y, abs((x.event_date - y.event_date).days)) for x, y in product(a, b)
                  if x.event_date and y.event_date and x.status == y.status == "parsed"
                  and not x.role_review_required and not y.role_review_required]
    independent = any(all(any(f.role == role for f in group) for group in (a, b))
                      for role in ("payment", "invoice", "itinerary"))
    distinct_orders = all(any(k == "order" for k, _ in tx.keys) for tx in (left, right))
    if independent or distinct_orders:
        return "combine" if left.expense_id != right.expense_id and any(d == 0 for _, _, d in comparable) else None
    for x, y, days in comparable:
        if days > 3 or x.role == y.role:
            continue
        p, ref = (x, y) if x.role == "payment" else (y, x)
        if p.role == "payment":
            if p.valid_paid_amount is None or ref.amount_cents is None:
                continue
            delta = ref.amount_cents - p.valid_paid_amount
            if 0 <= delta <= min(100, ref.amount_cents // 20):
                return "bind"
        elif x.amount_cents is not None and x.amount_cents == y.amount_cents:
            return "bind"
    return None


def candidate_pairs(groups, strong_only=False):
    """Index shared identifiers and nearby dates. Unrelated histories need no pairwise scan."""
    identifiers, days = defaultdict(set), defaultdict(set)
    by_id = {t.id: t for t in groups}
    for t in groups:
        for key in t.keys:
            identifiers[key].add(t.id)
        if not strong_only:
            for f in t.files:
                if f.event_date:
                    days[f.event_date.toordinal()].add(t.id)
    pairs = {pair for ids in identifiers.values() for pair in combinations(sorted(ids), 2)}
    for day, ids in days.items():
        near = set().union(*(days.get(day + delta, set()) for delta in range(4)))
        for a, b in product(ids, near):
            if a != b:
                pairs.add(tuple(sorted((a, b))))
    return ((by_id[a], by_id[b]) for a, b in sorted(pairs))


def transaction_fingerprint(t):
    parts = sorted((f.model_dump_json(), t.allocations.get(f.sha256)) for f in t.files)
    return sha256(repr((t.id, t.expense_id, parts)).encode()).hexdigest()


def duplicate_payment_warnings(transactions):
    links = defaultdict(list)
    for t in transactions:
        for f in t.files:
            if f.role == "payment":
                links[f.sha256].append(t)
    warnings = {}
    for group in payment_groups(f for t in transactions for f in t.files):
        claims = [(t, t.allocations.get(f.sha256)) for f in group for t in links[f.sha256]]
        if len({t.id for t, _ in claims}) < 2:
            continue
        amounts = {f.valid_paid_amount for f in group}
        if (len(amounts) == 1 and None not in amounts and all(v is not None for _, v in claims)
                and sum(v for _, v in claims) <= amounts.pop()):
            continue
        scope = "跨事项" if len({t.expense_id for t, _ in claims}) > 1 else "事项内"
        for t, _ in claims:
            warnings[t.id] = scope + "重复实付，请核对支付凭证分摊"
    return warnings


def transaction_payment(files, allocated, *, legacy=False, conflicts=frozenset()):
    """A transaction contributes either its complete verified net payment or nothing."""
    amounts = []
    warnings = []
    invoices = invoice_index(files)
    if any(r["conflict"] or n in conflicts for n, r in invoices.items()):
        warnings.append("票面金额冲突")
    for f in files:
        if f.role == "detail":
            # A shopping page can establish a refund or a non-cash settlement.
            # Its lack of a paid number alone is normal for supporting evidence.
            warnings.extend(w for w in f.payment_exceptions if w in {
                "交易方向或状态不符合已支付支出", "非人民币交易", "金额单位非货币", "支付金额证据冲突"})
    groups = list(payment_groups(files))
    unidentified = set()
    for group in groups:
        for f in group:
            warnings.extend(f.payment_exceptions)
        originals = {f.valid_paid_amount for f in group}
        shares = {allocated[f.sha256] for f in group if f.sha256 in allocated}
        if None in originals:
            warnings.append("支付证据待人工核对")
        elif len(originals) != 1:
            warnings.append("同一交易的支付凭证金额冲突")
        else:
            original = originals.pop()
            if shares and (len(shares) != 1 or None in shares or max(shares) > original):
                warnings.append("支付凭证分摊待核对")
                continue
            if not order_numbers(group[0]):
                if original in unidentified or (not legacy and len(groups) > 1):
                    warnings.append("多张支付凭证缺少交易号，请核对")
                unidentified.add(original)
            amounts.append(next(iter(shares), original))
    total = sum(amounts) if amounts else None
    if total is not None and invoices and total > sum(r["amount_cents"] or 0 for r in invoices.values()):
        warnings.append("实付高于票面，请核对")
    return (None if warnings else total), warnings


def lock_evidence(payments):
    evidence = sorted((s.sha256, s.role, s.status, s.paid_amount_cents, s.payment_exceptions,
                       s.order_no, s.valid_paid_amount) for s in payments)
    return sha256(json.dumps(evidence).encode()).hexdigest() if evidence else ""


def reconcile_expense(item: ExpenseItem, groups, conflicts, payment_warnings=None):
    files = [f for t in groups for f in t.files]
    payments = [f for f in files if f.role == "payment"]
    warnings, amounts = [], []
    for t in groups:
        if payment_warnings and t.id in payment_warnings:
            warnings.append(payment_warnings[t.id])
        value, issues = transaction_payment(t.files, t.allocations, legacy=t.legacy, conflicts=conflicts)
        warnings.extend(issues)
        if value is not None:
            amounts.append(value)
    total = sum(amounts) if groups and len(amounts) == len(groups) else None
    if len(groups) > 1 and total is None:
        warnings.append("部分交易缺少有效支付依据")
    confirmed = None
    reference = item.manual_amount_cents
    origin = "manual" if reference is not None and not item.auto_created else "estimated"
    if reference is None:
        bills = invoice_index(files)
        if bills and all(r["amount_cents"] is not None for r in bills.values()):
            reference = sum(r["amount_cents"] for r in bills.values())
        else:
            reference = next((s.amount_cents for s in files if s.role in ("detail", "itinerary")
                              and s.amount_cents is not None), None)
    if any(v is not None and v > 999_999_999_999 for v in (total, reference)):
        reference = total = None
        warnings.append("合计金额超出范围")
    if reference is None:
        origin = "pending"
    if item.amount_locked:
        reference = item.manual_amount_cents
        origin = "manual" if payments or not item.auto_created else "estimated"
        if item.lock_evidence != lock_evidence(payments):
            warnings.append("关联支付凭证已变更，请重新核对锁定")
        if total is not None and total != reference:
            warnings.append("锁定金额与支付实付不一致")
        if not warnings:
            confirmed = total
    elif total is not None and not warnings:
        reference = confirmed = total
        origin = "payment"
    state = "confirmed" if confirmed is not None else "review" if payments else "missing"
    fields = dict(claim_amount_cents=reference or 0, amount_source=origin, confirmed_amount_cents=confirmed,
                  payment_state=state, payment_warning="；".join(dict.fromkeys(warnings)))
    if item.auto_created and files and not item.sealed:
        if not item.title_locked:
            fields["title"] = expense_draft_title(groups, item.reason)
        if not item.category_locked:
            transport = any(f.role == "itinerary" or any(fact.get("field") == "category"
                            and fact.get("value") == "transport" for fact in f.extracted_facts) for f in files)
            fields["category"] = "transport" if transport else "general"
        fields["expense_date"] = min((f.event_date for f in files if f.event_date), default=item.expense_date)
    return item.model_copy(update=fields)

