"""Transaction evidence and reconciliation. All inputs belong to the caller's snapshot."""
from dataclasses import dataclass, field
from hashlib import sha256
from collections import Counter, defaultdict
from itertools import combinations, product
from pathlib import PureWindowsPath
import json
import re
import unicodedata

from bisect import bisect_left, bisect_right
from .matcher import (amount, in_invoice_window, invoice_index, merchant_overlap, product_overlap,
                      reference_pair, same_merchant, trip_matches, trip_invoice, trip_rows)
from .models import ORDER_LABEL, PAYMENT_LABEL, ExpenseItem, SourceFile
from .product_names import extended_name


def normalize_order(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or "")).upper()


def labeled_orders(text):
    matches = re.finditer(rf"({PAYMENT_LABEL}|{ORDER_LABEL})\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9-]{{5,63}})(?![A-Za-z0-9-])",
                          unicodedata.normalize("NFKC", text or ""))
    return {m[2] for m in matches if re.fullmatch(ORDER_LABEL, m[1])}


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
    if file.payment_no:
        keys.add(("payment", normalize_order(file.payment_no)))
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
    groups = defaultdict(dict)
    for f in files:
        if f.role == "payment":
            key = ("payment", normalize_order(f.payment_no)) if f.payment_no else ("file", f.sha256)
            groups[key][f.sha256] = f
    return [list(group.values()) for group in groups.values()]


def ambiguous_payments(files):
    """An order establishes ownership, but cannot distinguish installments from screenshots."""
    by_number = defaultdict(dict)
    for f in files:
        if f.role != "payment":
            continue
        numbers = order_numbers(f) | {normalize_order(fact["value"]) for fact in f.extracted_facts
                                     if fact.get("field") == "legacy_identifier" and fact.get("value")}
        for number in numbers:
            by_number[number][f.sha256] = f
    return [group.values() for group in by_number.values() if len(group) > 1 and any(
        not f.payment_no for f in group.values())]


def transport_evidence(files):
    return any(f.role == "itinerary" or re.search(r"网约车|打车|车费|客运|出租车|运输服务", f.item_title or "")
               or any(fact.get("field") == "category" and fact.get("value") == "transport"
                      for fact in f.extracted_facts) for f in files)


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

    def summary(self, payment_warning=None, conflicts=frozenset()):
        invoices = invoice_index(self.files)
        payments = [f for f in self.files if f.role == "payment"]
        original, _ = transaction_payment(payments, {}, legacy=self.legacy)
        paid, issues = transaction_payment(self.files, self.allocations, legacy=self.legacy, conflicts=conflicts)
        dates = sorted({d for f in self.files if (d := f.event_date)})
        return dict(id=self.id, expense_id=self.expense_id, source_hashes=sorted(self.hashes),
                    title=draft_title(self.files), merchant=next((f.merchant or f.provider for f in self.files
                                                                if f.merchant or f.provider), None),
                    roles=sorted({f.role for f in self.files}), date=dates[0].isoformat() if dates else None,
                    payment_warning=payment_warning or "；".join(dict.fromkeys(issues)) or ("缺少支付记录" if not payments else ""),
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


def by_role(t, role):
    return [f for f in t.files if f.role == role]


def order_installment_total(tx):
    pays = by_role(tx, "payment")
    if len(pays) < 2 or tx.allocations or not all(p.payment_no for p in pays):
        return None
    if not set.intersection(*(order_numbers(p) for p in pays)) or len(payment_groups(pays)) < 2:
        return None
    return transaction_payment(pays, {})[0]


def pair_evidence(left, right):
    comparable = [(x, y, delta) for x, y in product(left.files, right.files)
                  if (delta := reference_pair(x, y)) is not None]
    for tx, other in ((left, right), (right, left)):
        total = order_installment_total(tx)
        if total is not None:
            for support in other.files:
                if support.role not in ("detail", "invoice"):
                    continue
                matches = [(p, support, reference_pair(p.model_copy(update={"paid_amount_cents": total}), support))
                           for p in by_role(tx, "payment")]
                if all(delta is not None for _, _, delta in matches):
                    comparable.extend(matches)
    if not comparable:
        return None
    if any(by_role(t, "invoice") and by_role(other, "payment") for t, other in ((left, right), (right, left))):
        if not any({x.role, y.role} == {"invoice", "payment"} for x, y, _ in comparable):
            return None
    # A supporting page can corroborate the seller even if the payment has only a product title.
    cross = list(product(left.files, right.files))
    merchant = any(merchant_overlap(x.merchant, y.merchant) for x, y in cross)
    title = any(product_overlap(x, y) for x, y in cross)
    minute = any(x.paid_at and y.paid_at and x.paid_at_precision and y.paid_at_precision
                 and x.paid_at[:16] == y.paid_at[:16] for x, y in cross)
    invoice = any(f.role == "invoice" for f in (*left.files, *right.files))
    delta = min(d for _, _, d in comparable)
    # When a payment is known, its actual debit governs the decision.
    paid_deltas = [d for x, y, d in comparable if "payment" in (x.role, y.role)]
    if paid_deltas:
        delta = min(paid_deltas)
    evidence = ["整数分同额" if not delta else "实付在优惠容差内"]
    evidence += [label for hit, label in ((merchant, "商户相符"), (title, "特征品名重叠"), (minute, "付款时间同一分钟")) if hit]
    missing = []
    if not title:
        missing.append("缺少特征品名交叉佐证")
    if not merchant and (invoice or not minute):
        missing.append("缺少销方或店铺交叉佐证")
    return dict(delta_cents=delta, evidence=evidence, missing=missing,
                verified=not delta and not missing and not any(f.role == "itinerary" for f in (*left.files, *right.files)))


def relation(left, right, rejections, *, sealed=False):
    if sealed or denied(left.hashes, right.hashes, rejections):
        return None
    if len({f.sha256 for t in (left, right) for f in by_role(t, "itinerary")}) > 1:
        return None
    if left.keys & right.keys:
        return "strong"
    if any(f.status != "parsed" or f.role_review_required or f.role == "other" for f in (*left.files, *right.files)):
        return None
    a, b = left.files, right.files
    roles = {f.role for f in a} & {f.role for f in b}
    if roles or all(any(k == "order" for k, _ in t.keys) for t in (left, right)):
        return None
    return "bind" if pair_evidence(left, right) else None


def candidate_pairs(groups, strong_only=False):
    identifiers, amounts = defaultdict(set), defaultdict(set)
    by_id = {t.id: t for t in groups}
    for t in groups:
        for key in t.keys:
            identifiers[key].add(t.id)
        if not strong_only:
            if (total := order_installment_total(t)) is not None:
                amounts[total].add(t.id)
            for f in t.files:
                if (cents := amount(f)) is not None:
                    amounts[cents].add(t.id)
    pairs = {pair for ids in identifiers.values() for pair in combinations(sorted(ids), 2)}
    values = sorted(amounts)
    for face, ids in amounts.items():
        for paid in values[bisect_left(values, face - min(100, face // 20)):bisect_right(values, face)]:
            pairs.update(tuple(sorted((a, b))) for a, b in product(ids, amounts[paid]) if a != b)
    return ((by_id[a], by_id[b]) for a, b in sorted(pairs))


def _payment_parts(t):
    payments = by_role(t, "payment")
    # Multiple screenshots of one debit can have different merchant/order aliases.
    if len(list(payment_groups(payments))) != 1 or t.allocations:
        return None
    paid, warnings = transaction_payment(t.files, {})
    if not paid or warnings:
        return None
    return next((f for f in payments if f.valid_paid_amount == paid), None)


def _subsets(payments, face):
    """Find candidate subsets using the remaining total to prune impossible branches."""
    ordered = sorted(payments, key=lambda pair: (-pair[1].valid_paid_amount, pair[0].id))
    low = face - min(500, face // 20)
    remaining = [0] * (len(ordered) + 1)
    for i in reversed(range(len(ordered))):
        remaining[i] = remaining[i + 1] + ordered[i][1].valid_paid_amount
    if remaining[0] < low:
        return
    # For ordinary invoice amounts a suffix bitset rules out unreachable totals in one lookup.
    # Large denominations fall back to the same exact traversal with remaining-sum pruning.
    reachable = None
    if (face + 1) * len(ordered) <= 64_000_000:
        mask = (1 << (face + 1)) - 1
        reachable = [1] * (len(ordered) + 1)
        for i in reversed(range(len(ordered))):
            tail = reachable[i + 1]
            reachable[i] = tail | ((tail << ordered[i][1].valid_paid_amount) & mask)
    stack = [(0, 0, ())]
    while stack:
        i, total, selected = stack.pop()
        if i == len(ordered):
            if low <= total <= face and len(selected) >= 2:
                yield [ordered[j] for j in selected]
            continue
        if total + remaining[i] < low:
            continue
        if reachable is not None:
            first = max(0, low - total)
            width = face - total - first + 1
            if not (reachable[i] >> first) & ((1 << width) - 1):
                continue
        stack.append((i + 1, total, selected))
        paid = ordered[i][1].valid_paid_amount
        if total + paid <= face:
            stack.append((i + 1, total + paid, (*selected, i)))


def statement_for(detail, selected):
    title = detail.item_title or ""
    rows = [f["value"] for f in detail.extracted_facts
            if f.get("field") == "statement_row" and isinstance(f.get("value"), dict)]
    if not rows and not re.search(r"充值明细|消费明细|账单列表|账单明细|交易明细", title):
        return False
    if any(same_merchant(detail.merchant, p.merchant) for _, p in selected):
        return True
    if detail.merchant:
        return False
    if rows and Counter((r.get("date"), r.get("amount_cents")) for r in rows) == Counter(
            (str(p.event_date), p.valid_paid_amount) for _, p in selected):
        return True
    dates = {str(p.event_date) for _, p in selected}
    if rows:
        return dates <= {r.get("date") for r in rows} and any(
            (r.get("date"), r.get("amount_cents")) == (str(p.event_date), p.valid_paid_amount)
            for r in rows for _, p in selected)
    return str(detail.event_date) in dates and any(product_overlap(detail, p) or
            ("充值" in title and "充值" in (p.item_title or "")) for _, p in selected)


def group_plans(groups, standalone_details=None, include_order_group=None, transport_owners=()):
    """Keep payable transactions separate, including partially bound trip originals."""
    debits = [(t, p) for t in groups if (p := _payment_parts(t))]
    pools = [(t, p) for t, p in debits if not by_role(t, "invoice") and not by_role(t, "itinerary")]
    bills = [(t, by_role(t, "invoice")[0]) for t in groups if len(invoice_index(t.files)) == 1]
    trips = [(t, trip) for t in groups for trip in by_role(t, "itinerary") if trip_rows(trip)]
    carriers = {row.get("provider") or trip.provider for _, trip in trips for row in trip_rows(trip)}
    for trip_tx, trip in trips:
        matching = [(t, f) for t, f in bills if trip_invoice(trip, f) and
                    not any(other.sha256 != trip.sha256 for other in by_role(t, "itinerary"))]
        for invoice_tx, invoice in matching or [(None, None)]:
            sellers = {name for name in carriers if invoice and name and name in (invoice.merchant or "")}
            trip_carriers = {r.get("provider") or trip.provider for r in trip_rows(trip)}
            if sellers and not trip_carriers & sellers:
                continue
            anchors = {t.id: t for t in (trip_tx, invoice_tx) if t}
            evidence = [f for t in anchors.values() for f in t.files]
            if len(invoice_index(evidence)) != int(invoice is not None) or sum(f.role == "itinerary" for f in evidence) != 1:
                continue
            available = [(t, p) for t, p in debits if t.id in anchors or
                         (not by_role(t, "invoice") and not by_role(t, "itinerary"))]
            sequence = trip_matches(trip, [(t.id, p) for t, p in available], carriers)
            if not sequence or any(by_role(t, "payment") and t.id not in sequence for t in anchors.values()):
                continue
            by_id = {t.id: t for t, _ in available}
            parts = {key: by_id[key] for key in sequence}
            parts.update(anchors)
            if not invoice and len({t.expense_id for t in parts.values()}) == 1:
                continue
            yield ("trip", list(parts.values()),
                   dict(rows=[dict(date=r["date"], amount_cents=r["amount_cents"], transaction_id=key)
                              for r, key in zip(trip_rows(trip), sequence)],
                        evidence=["行程日期与逐行实付相符"], missing=[] if invoice else ["待补发票"],
                        paid_cents=trip.amount_cents, **({"invoice_cents":invoice.invoice.amount_cents, "delta_cents":0} if invoice else {})))

    pools = [(t, p) for t, p in pools if t.expense_id not in transport_owners and not transport_evidence(t.files)]
    invoices = [(t, f) for t, f in bills if not by_role(t, "payment") and
                t.expense_id not in transport_owners and not transport_evidence(t.files)]
    details = [t for t in groups if len(t.files) == 1 and t.files[0].role == "detail" and
               (standalone_details is None or t.id in standalone_details)]
    invoiced_details = set()
    for invoice_tx, invoice in invoices:
        face = invoice.invoice.amount_cents
        refs = {normalize_order(v) for v in labeled_orders(invoice.remarks)}
        refs.update(normalize_order(v) for f in invoice.extracted_facts if f.get("field") == "invoice_order_refs"
                    for v in f["value"])
        eligible = [(t, p) for t, p in pools if in_invoice_window(p.event_date, invoice)
                    and (bool(refs & order_numbers(p)) if refs else same_merchant(p.merchant, invoice.merchant))]
        if any(p.valid_paid_amount == face for _, p in eligible):
            continue
        eligible = [(t, p) for t, p in eligible if (order_numbers(p) or p.payment_no) and p.valid_paid_amount < face]
        first_plan = None
        for selected in _subsets(eligible, face):
            if refs and refs != set().union(*(order_numbers(p) for _, p in selected)):
                continue
            if any((not refs and not same_merchant(x.merchant, y.merchant)) or order_numbers(x) & order_numbers(y)
                   for (_, x), (_, y) in combinations(selected, 2)):
                continue
            extra = [t for t in details if any(statement_for(f, selected) for f in t.files)]
            parts = [*(t for t, _ in selected), invoice_tx, *extra]
            if include_order_group and not include_order_group(parts):
                continue
            if first_plan:
                first_plan[2]["missing"].append("还有其他订单组合，请核对各笔实付")
                break
            total = sum(p.valid_paid_amount for _, p in selected)
            first_plan = ("multi_order", parts,
                          dict(evidence=["发票列明订单号" if refs else "同一商户的独立支付", "实付合计与票面核对"],
                               missing=[] if extra or by_role(invoice_tx, "detail") else ["未配套账单明细"],
                               paid_cents=total, invoice_cents=face, delta_cents=face - total))
        if first_plan:
            invoiced_details.update(t.id for t in first_plan[1] if t in details)
            yield first_plan
    for detail_tx in details:
        if detail_tx.id in invoiced_details:
            continue
        detail = detail_tx.files[0]
        rows = [f["value"] for f in detail.extracted_facts if f.get("field") == "statement_row"]
        if len(rows) < 2 or not all(isinstance(r, dict) and r.get("date") and r.get("amount_cents") for r in rows):
            continue
        counts = Counter((r["date"], r["amount_cents"]) for r in rows)
        selected = [(t, p) for t, p in pools if (order_numbers(p) or p.payment_no)
                    and (str(p.event_date), p.valid_paid_amount) in counts
                    and (not detail.merchant or same_merchant(detail.merchant, p.merchant))]
        if Counter((str(p.event_date), p.valid_paid_amount) for _, p in selected) != counts:
            continue
        parts = [t for t, _ in selected] + [detail_tx]
        if len({t.expense_id for t in parts}) > 1 and (not include_order_group or include_order_group(parts)):
            yield "multi_order", parts, dict(evidence=["账单逐行日期与实付相符"], missing=["待补发票"],
                                            paid_cents=sum(p.valid_paid_amount for _, p in selected))


def transaction_fingerprint(t):
    parts = sorted((f.source_json(diagnostics=False), t.allocations.get(f.sha256)) for f in t.files)
    return sha256(repr((t.id, t.expense_id, parts)).encode()).hexdigest()


def duplicate_payment_warnings(transactions):
    links = defaultdict(list)
    for t in transactions:
        for f in t.files:
            if f.role == "payment":
                links[f.sha256].append(t)
    warnings = {}
    for group in ambiguous_payments(f for t in transactions for f in t.files):
        owners = {t.id for f in group for t in links[f.sha256]}
        if len(owners) > 1:
            warnings.update(dict.fromkeys(owners, "同一订单的支付流水不明，请核对各笔实付"))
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
    if ambiguous_payments(files):
        warnings.append("同一订单的支付流水不明，请核对各笔实付")
    for group in groups:
        for f in group:
            warnings.extend(f.payment_exceptions)
            if any(fact.get("field") == "legacy_identifier" for fact in f.extracted_facts):
                warnings.append("旧凭据的单号类型不明，请重读原件并核对实付")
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
            if not group[0].payment_no and not order_numbers(group[0]) and len(groups) > 1:
                warnings.append("多张支付凭证缺少交易号，请核对")
            amounts.append(next(iter(shares), original))
    total = sum(amounts) if amounts else None
    if total is not None and invoices and total > sum(r["amount_cents"] or 0 for r in invoices.values()):
        warnings.append("实付高于票面，请核对")
    return (None if warnings else total), warnings


def lock_evidence(payments):
    evidence = sorted((s.sha256, s.role, s.status, s.paid_amount_cents, s.payment_exceptions,
                       s.order_no, s.valid_paid_amount, *((s.payment_no,) if s.payment_no else ())) for s in payments)
    return sha256(json.dumps(evidence).encode()).hexdigest() if evidence else ""


def reconcile_expense(item: ExpenseItem, groups, conflicts, payment_warnings=None, shared=()):
    files = [f for t in groups for f in t.files] + list(shared)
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
    if shared:
        _, shared_issues = transaction_payment(shared, {}, conflicts=conflicts)
        warnings.extend(shared_issues)
        bills = invoice_index(files)
        if (total is not None and invoice_index(shared)
                and total > sum(r["amount_cents"] or 0 for r in bills.values())):
            warnings.append("实付合计高于票面，请核对")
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
            fields["title"] = expense_draft_title(groups, item.reason) if groups else draft_title(shared, item.reason)
        if not item.category_locked:
            transport = any(f.role == "itinerary" or any(fact.get("field") == "category"
                            and fact.get("value") == "transport" for fact in f.extracted_facts) for f in files)
            fields["category"] = "transport" if transport else "general"
    if item.auto_created and not item.sealed and not item.expense_date_locked:
        fields["expense_date"] = min((f.event_date for f in files if f.event_date), default=None)
    return item.model_copy(update=fields)

