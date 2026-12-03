from datetime import date

import pytest
from pydantic import ValidationError

from backend.core.matcher import candidates, completeness, content_hash, invoice_index
from backend.core.models import ExpenseItem, InvoiceRecord, SourceFile


def item(category="general", reason=""):
    return ExpenseItem(id="one", title="耗材", category=category, claim_amount_cents=6990,
                       reason=reason, expense_date=date(2026, 11, 25))


def file(name, role="invoice", **kwargs):
    return SourceFile(sha256=content_hash(name.encode()), original_name=name, format="pdf", role=role, **kwargs)


def test_document_identity_and_conflict(number):
    bill = InvoiceRecord(invoice_no=number, amount_cents=7000)
    first = file("invoice.pdf", status="parsed", invoice=bill)
    second = file("invoice.ofd", status="parsed", invoice=bill)
    merged = invoice_index([first, second, first])[number]
    assert merged["amount_cents"] == 7000 and len(merged["source_hashes"]) == 2
    third = file("invoice.xml", status="parsed", invoice=InvoiceRecord(invoice_no=number, amount_cents=6990))
    clash = invoice_index([first, second, third])[number]
    assert clash["conflict"] and clash["amount_cents"] is None
    assert clash["observed_amounts"] == [6990, 7000]
    assert content_hash(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


@pytest.mark.parametrize("amount", ["7000", 70.0, -1, True])
def test_cent_type(amount, number):
    with pytest.raises(ValidationError):
        InvoiceRecord(invoice_no=number, amount_cents=amount)


def test_invoice_number_requires_string(number):
    with pytest.raises(ValidationError):
        InvoiceRecord(invoice_no=int(number), amount_cents=7000)


def test_general_and_transport_completeness():
    bill = InvoiceRecord(invoice_no="00123456789012345678", amount_cents=7000)
    src = [file("pay", "payment"), file("inv", status="parsed", invoice=bill)]
    assert completeness(item(), src)["missing"] == ["detail"]
    assert completeness(item(), [*src, file("shop", "detail")])["materials_complete"] is True
    assert completeness(item("transport", "   "), src)["missing"] == ["itinerary", "reason"]
    trip = file("trip", "itinerary")
    assert completeness(item("transport", "取货"), [trip, src[1]], valid_copies=set())["missing"] == ["itinerary_copy"]
    assert completeness(item("transport", "取货"), [trip, src[1]], valid_copies={trip.sha256})["materials_complete"] is True


def test_invoice_role_without_parsed_amount_never_completes():
    full = [file("pay", "payment"), file("detail", "detail"), file("invoice")]
    result = completeness(item(), full)
    assert result["light"] == "red" and result["missing"] == ["invoice_amount"]


@pytest.mark.parametrize("category", ["general", "transport"])
def test_anomalous_payment_blocks_green_even_with_cached_confirmation(category):
    pay = file("pay", "payment", status="parsed", paid_amount_cents=800)
    bill = InvoiceRecord(invoice_no="00123456789012345678", amount_cents=800)
    linked = [file("inv", status="parsed", invoice=bill), file("detail", "detail"), file("trip", "itinerary")]
    locked = item(category, "事由").model_copy(update={"amount_locked": True, "confirmed_amount_cents": 800})
    copies = {f.sha256 for f in linked if f.role == "itinerary"}
    assert completeness(locked, [*linked, pay], valid_copies=copies)["light"] == "green"
    suspect = pay.model_copy(update={"extracted_facts": [{"field": "payment_exception", "value": "支付金额证据冲突"}]})
    result = completeness(locked, [*linked, suspect], valid_copies=copies)
    assert result["light"] == "red" and not result["payment_confirmed"]


def test_confirmed_trip_rows_still_require_reason_and_current_artifact():
    day = date(2026, 11, 25)
    trip = file("trip", "itinerary", amount_cents=800, extracted_facts=[
        {"field": "trip_rows_verified", "value": True},
        {"field": "trip_row", "row": 1, "value": {"date": day.isoformat(), "amount_cents": 800}},
    ])
    bill = file("bill", status="parsed", item_title="客运服务费",
                invoice=InvoiceRecord(invoice_no="1"*20, amount_cents=800, issue_date=day))
    pay = file("pay", "payment", status="parsed", paid_amount_cents=800, event_date=day, item_title="车费")
    for reason, copies, missing in [("   ", {trip.sha256}, ["reason"]), ("现场验收", None, ["itinerary_copy"]),
                                    ("现场验收", {"obsolete"}, ["itinerary_copy"]), ("现场验收", {trip.sha256}, [])]:
        expense = item("transport", reason).model_copy(update={"confirmed_amount_cents": 800})
        result = completeness(expense, [trip, bill, pay], valid_copies=copies, trip_confirmed=True)
        assert result["trip_reconciled"] and result["payment_confirmed"] and expense.confirmed_amount_cents == 800
        assert result["missing"] == missing and result["light"] == ("red" if missing else "green")


def test_lock_signature_tracks_parse_evidence_independently_of_file_hash():
    from backend.infra.service import Service

    pay = file("pay", "payment", status="parsed", paid_amount_cents=800)
    signature = Service._lock_evidence([pay])
    for change in ({"role": "detail"}, {"status": "limited"}, {"paid_amount_cents": 900},
                   {"extracted_facts": [{"field": "payment_exception", "value": "非人民币交易"}]}):
        assert Service._lock_evidence([pay.model_copy(update=change)]) != signature
    second = file("second", "payment", status="parsed", paid_amount_cents=900)
    assert Service._lock_evidence([pay, second]) == Service._lock_evidence([second, pay])


def test_mixed_parsed_and_unparsed_invoices_need_manual_review():
    bill = InvoiceRecord(invoice_no="00123456789012345678", amount_cents=7000)
    linked = [file("valid-invoice", status="parsed", invoice=bill), file("unparsed-invoice")]
    linked += [file("pay", "payment"), file("detail", "detail")]
    result = completeness(item(), linked)
    assert result["light"] == "red"
    assert result["missing"] == ["invoice_amount"]


def test_directed_late_invoice_and_undated_shopping_detail():
    from datetime import timedelta
    today = item().expense_date
    pay = file("p", "payment", status="parsed", paid_amount_cents=6990, amount_cents=6990,
               event_date=today, merchant="合成仪器店", item_title="桌面支架")
    detail = file("d", "detail", status="parsed", amount_cents=6990, merchant=pay.merchant)
    def issued(days):
        inv = InvoiceRecord(invoice_no="8"*20, amount_cents=6990, issue_date=today+timedelta(days=days))
        return file(str(days), invoice=inv, status="parsed", amount_cents=6990, event_date=inv.issue_date)
    pool = [detail, detail.model_copy(update={"merchant":None}), issued(-1), issued(180), issued(181)]
    assert candidates(item(), pool, set(), [pay]) == [detail, issued(180)]
    assert detail.event_date is None


def test_all_same_day_amount_candidates_retained():
    props = dict(amount_cents=6990, event_date=date(2026, 11, 25))
    a, b = file("a", "payment", **props), file("b", "payment", **props)
    c = file("c", "payment", amount_cents=6990, event_date=date(2026, 11, 26))
    assert candidates(item(), [a, b, c], set()) == [a, b]
    assert candidates(item(), [a, b, c], {a.sha256}) == [b]
    assert not candidates(item().model_copy(update={"expense_date": None}), [a], set())
