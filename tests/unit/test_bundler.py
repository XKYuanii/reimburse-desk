from datetime import date, timedelta
from hashlib import sha256
from itertools import permutations
from pathlib import Path

from backend.core.bundler import Transaction, candidate_pairs, draft_title, reconcile_expense, relation, transaction_fingerprint, transaction_payment
from backend.core.models import ExpenseItem, InvoiceRecord, SourceFile


DAY = date(2026, 1, 8)


def test_v18_material_storage_and_transaction_fingerprint():
    # Byte-for-byte round trip of JSON written by the previous strict SourceFile model.
    legacy = (Path(__file__).parent / "fixtures/source-v18.json").read_text(encoding="utf8").strip()
    record = SourceFile.model_validate_json(legacy)
    assert record.source_json() == legacy
    allocation = 100
    fingerprint = sha256(repr(("t", "e", [(legacy, allocation)])).encode()).hexdigest()
    diagnosed = record.model_copy(update={"llm_error_code": "vision", "text_llm_notice_code": "text"})
    assert SourceFile.model_validate_json(diagnosed.source_json()) == diagnosed
    for material in (record, diagnosed):
        assert transaction_fingerprint(Transaction("t", "e", (material,), {material.sha256: allocation})) == fingerprint
    changed = diagnosed.model_copy(update={"amount_cents": 141})
    assert transaction_fingerprint(Transaction("t", "e", (changed,), {record.sha256: allocation})) != fingerprint


def material(role, label, cents=7000, **fields):
    return SourceFile(sha256=sha256(label.encode()).hexdigest(), original_name=label, role=role,
                      status="parsed", event_date=DAY, format="pdf", amount_cents=cents, **fields)


def tx(*files):
    ident = min(f.sha256 for f in files)
    return Transaction(ident, ident, tuple(files))


def test_all_arrival_orders_converge_via_invoice_and_order_bridge():
    invoice = InvoiceRecord(invoice_no="00000000000000000123", amount_cents=7000)
    files = [material("payment", "p", 6990, order_no="ＡＢ 012345", paid_amount_cents=6990),
             material("invoice", "x.xml", invoice=invoice, remarks="订单编号：ab012345"),
             material("invoice", "p.pdf", invoice=invoice)]
    for order in permutations(files):
        groups = []
        for f in order:
            groups.append(tx(f))
            while True:
                pair = next(((a,b) for a,b in candidate_pairs(groups, strong_only=True)
                             if relation(a,b,set()) == "strong"), None)
                if not pair:
                    break
                a,b = pair
                groups = [g for g in groups if g not in pair] + [tx(*a.files,*b.files)]
        group, = groups
        assert group.hashes == {f.sha256 for f in files}
        assert group.summary()["invoice_cents"] == 7000
        assert transaction_payment(group.files, {}) == (6990, [])


def test_ambiguous_equal_amount_discount_window_and_permanent_block():
    p = material("payment", "alpha", paid_amount_cents=7000)
    q = material("payment", "beta", paid_amount_cents=7000)
    invoice = material("invoice", "bill", invoice=InvoiceRecord(invoice_no="0"*20, amount_cents=7000))
    assert relation(tx(p),tx(q),set()) is None
    assert relation(tx(p),tx(invoice),set()) == "bind"
    discounted = p.model_copy(update={"paid_amount_cents":6990, "event_date": DAY-timedelta(days=180)})
    assert relation(tx(discounted),tx(invoice),set()) == "bind"
    for offset in (-181, 1):
        outside = discounted.model_copy(update={"event_date": DAY+timedelta(days=offset)})
        assert relation(tx(outside),tx(invoice),set()) is None
    p = p.model_copy(update={"order_no":"ORD001"})
    detail = material("detail", "detail", order_no="ORD001", item_title="合成配件")
    block = {tuple(sorted((p.sha256, detail.sha256)))}
    assert relation(tx(p),tx(detail),block) is None
    assert relation(tx(p),tx(detail),set(),sealed=True) is None
    assert draft_title([p,detail]) == draft_title([detail,p]) == "合成配件"


def test_generic_titles_and_missing_seller_never_verify_an_amount_only_pair():
    from backend.core.bundler import pair_evidence
    p = material("payment", "sample", paid_amount_cents=7000, merchant="合成商户", item_title="技术服务费")
    inv = material("invoice", "bill", invoice=InvoiceRecord(invoice_no="5"*20, amount_cents=7000),
                   merchant=p.merchant, item_title="技术服务费")
    for title in ("百货", "车费", "充值明细", "技术服务费", "商品", "网约车行程"):
        assert not pair_evidence(tx(p.model_copy(update={"item_title":title})),
                                 tx(inv.model_copy(update={"item_title":title})))["verified"]
    p = p.model_copy(update={"item_title":"合成六角支架"})
    assert not pair_evidence(tx(p), tx(inv.model_copy(update={"merchant":None, "item_title":p.item_title})))["verified"]


def test_ride_reconciliation_uses_each_payment_once_and_checks_the_actual_carrier():
    from backend.core.matcher import trip_matches
    row = {"date":str(DAY), "amount_cents":1500, "provider":"合成承运"}
    facts = [{"field":"trip_row", "row":i, "value":row} for i in (1,2)]
    facts.append({"field":"trip_rows_verified", "value":True})
    trip = material("itinerary", "trip", cents=3000, extracted_facts=facts)
    pay = material("payment", "one", 1500, paid_amount_cents=1500, provider="合成平台", item_title="合成承运车费")
    assert trip_matches(trip, [("a", pay)]) == []
    assert trip_matches(trip, [("a", pay),("b", pay)]) == []
    second = pay.model_copy(update={"sha256":sha256(b"another").hexdigest()})
    assert trip_matches(trip, [("a", pay),("b", second)]) == ["a","b"]
    other = second.model_copy(update={"provider":"合成承运","item_title":"别家承运车费"})
    assert trip_matches(trip, [("a", pay),("b", other)], {"合成承运","别家承运"}) == []
    assert trip_matches(trip, [("a",pay),("b",pay),("c",pay)]) == []


def test_payment_exceptions_and_conflicts_apply_per_transaction():
    po = material("payment","one", paid_amount_cents=2780)
    other = material("payment","two", paid_amount_cents=3880)
    assert sum(transaction_payment([p], {})[0] for p in [po,other]) == 6660
    assert transaction_payment([po,other], {})[0] is None
    refund = other.model_copy(update={"extracted_facts":[{"field":"payment_exception","value":"退款"}]})
    assert transaction_payment([refund], {})[0] is None
    assert transaction_payment([po], {po.sha256: None})[0] is None
    assert transaction_payment([material("detail","only")], {})[0] is None
    item = ExpenseItem(id="item", title="合成事项", claim_amount_cents=0)
    groups = [tx(po), tx(other)]
    assert reconcile_expense(item, groups, set()).confirmed_amount_cents == 6660
    assert reconcile_expense(item, groups[:1], set()).confirmed_amount_cents == 2780
    assert reconcile_expense(item, [tx(po), tx(refund)], set()).confirmed_amount_cents is None


def test_rereads_need_agreement_and_cannot_override_an_exception_or_shop_role():
    from backend.core.parsers.screenshot_parser import parse_screenshot, reconcile_debit_reads
    initial = parse_screenshot("账单详情\n支付时间 2026-01-08")
    debit = parse_screenshot("账单详情\n-23.71")
    refund = parse_screenshot("账单详情\n退款成功\n-23.71")
    shop = parse_screenshot("交易成功\n订单信息\n商品总价 23.71\n申请售后\n实付款 23.71")
    assert shop.role == "detail"
    assert reconcile_debit_reads(initial, [debit, debit]).paid_amount_cents == 2371
    for other in (refund, shop, parse_screenshot("账单详情\n-24.71")):
        assert reconcile_debit_reads(initial, [debit, debit, other]).paid_amount_cents is None
    assert reconcile_debit_reads(refund, [debit, debit]).paid_amount_cents is None
    assert reconcile_debit_reads(initial, [debit]).paid_amount_cents is None


def test_one_order_counts_each_channel_debit_once_in_every_arrival_order():
    p = material("payment", "first", order_no="SHOP01", payment_no="TXN001", paid_amount_cents=7000)
    q = material("payment", "second", order_no="SHOP01", payment_no="TXN002", paid_amount_cents=7000)
    copy = material("payment", "copy", payment_no="ｔｘｎ 001", paid_amount_cents=7000)
    for order in permutations([p, q, copy]):
        assert transaction_payment(order, {}) == (14000, [])
    assert transaction_payment([p, q.model_copy(update={"payment_no":None})], {})[0] is None
    assert transaction_payment([p, copy.model_copy(update={"paid_amount_cents":7010})], {})[0] is None


def test_cross_itinerary_strong_order_is_not_a_match():
    a, b = [material("itinerary", label, order_no="RIDE0001") for label in ("first", "second")]
    assert relation(tx(a), tx(b), set()) is None


def test_legacy_identifier_needs_original_label():
    from backend.infra.db import source_from_row
    import json
    p = material("payment", "archive", order_no="TEST0001", paid_amount_cents=900)
    old = p.model_dump(mode="json", exclude={"payment_no"})
    def restore(facts):
        return source_from_row({"role":"payment", "parse_json":json.dumps(old | {"extracted_facts":facts})})
    uncertain = restore([])
    assert uncertain.order_no is None and transaction_payment([uncertain], {})[0] is None
    labeled = restore([dict(field="order_no", value="TEST0001", snippet="交易单号 TEST0001")])
    assert labeled.order_no is None and labeled.payment_no == "TEST0001"
    assert transaction_payment([labeled], {}) == (900, [])



def test_shared_evidence_preserves_payment_blockers_and_cannot_fund_a_missing_debit():
    item = ExpenseItem(id="test", title="合成事项", claim_amount_cents=0)
    debits = [tx(material("payment", str(i), cents, paid_amount_cents=cents, order_no=f"TEST{i:04d}"))
              for i, cents in enumerate([3000, 3000, 990])]
    detail = material("detail", "statement", None)
    invoice = material("invoice", "invoice", invoice=InvoiceRecord(invoice_no="0"*20, amount_cents=7000))
    def result(groups, extra=(), conflicts=()):
        return reconcile_expense(item, groups, set(conflicts), shared=[detail, invoice, *extra])
    assert result(debits).confirmed_amount_cents == 6990
    assert result(debits + [tx(material("detail", "separate purchase"))]).confirmed_amount_cents is None
    refund = detail.model_copy(update={"extracted_facts": [
        {"field": "payment_exception", "value": "交易方向或状态不符合已支付支出"}]})
    assert result(debits, [refund]).confirmed_amount_cents is None
    assert result(debits, conflicts=[invoice.invoice.invoice_no]).confirmed_amount_cents is None
    assert result([*debits, tx(material("payment", "over", 11, paid_amount_cents=11))]).confirmed_amount_cents is None
