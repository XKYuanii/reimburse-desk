from io import BytesIO

import pytest
from pypdf import PdfReader, PdfWriter

from backend.core.parsers import ofd_parser
from backend.core.parsers.pdf_parser import parse_pdf, parse_text
from backend.core.parsers.xml_parser import parse_xml
from backend.core.models import parse_cents
from backend.core.bundler import strong_keys
from backend.core.models import SourceFile
from backend.core.parsers.pdf_parser import parse_pdf_pages
from backend.core.parsers.screenshot_parser import parse_screenshot


def test_invoice_title_from_independent_projection_and_multi_order_refs(number):
    # Only the positioned projection establishes the invoice total.
    plain = f"发票号码：{number}\n*配件*折叠式\n桌面支架\n数量 1\n订单号:TEST111,TEST222"
    layout = (f"电子发票\n发票号码：{number}\n*配件*折叠式项目名称  规格型号  数量\n"
              "价税合计 ¥16.40\n订单号:TEST111,TEST222")
    r = parse_pdf_pages([plain],layout_text=lambda _:layout)
    assert r.invoice.amount_cents == 1640 and r.item_title == "折叠式桌面支架"
    assert [f["value"] for f in r.extracted_facts if f["field"]=="item_title"] == [r.item_title]
    assert r.order_no is None
    assert next(f["value"] for f in r.extracted_facts if f["field"]=="invoice_order_refs") == ["TEST111","TEST222"]


def test_cross_page_trip_rows_require_count_total_and_period():
    header = "序号    上车时间          金额"
    a = "合成行程单\n行程起止日期：2024-12-31 至 2025-01-01\n共2笔行程 合计16.50元\n"
    def read(start, last):
        return parse_pdf_pages([start+header+"\n1       12-31 06:00       7.20",
                                header+"\n2       01-01 06:30       "+last+"\n小计"])
    r = read(a,"9.30")
    rows = [f for f in r.extracted_facts if f["field"]=="trip_row"]
    assert [(f["page"],f["row"],f["value"]["date"],f["value"]["amount_cents"]) for f in rows] == [
        (1,1,"2024-12-31",720),(2,2,"2025-01-01",930)]
    assert all(set(f["value"]) == {"date","amount_cents","provider"} for f in rows)
    assert r.extracted_facts[-1]["value"] is True
    assert read(a,"9.31").extracted_facts[-1]["value"] is False
    missing = read(a.replace("行程起止日期","其他日期"),"9.30")
    assert missing.extracted_facts[0]["value"]["date"] is None and missing.extracted_facts[-1]["value"] is False


def test_invoice_order_requires_agreement_across_extractions(number):
    header = f"电子发票（普通发票）\n发票号码：{number}\n价税合计 59.59\n"
    footer = "备\n注\n订单号:ORDER12345"
    for plain, positioned in [(header + footer, header), (header, header + footer)]:
        result = parse_pdf_pages([plain], layout_text=lambda _: positioned)
        assert result.invoice.invoice_no == number and result.order_no == "ORDER12345"
    for second in [header + "备注：订单号:ORDER54321", header + footer + "\n订单号:ORDER54321"]:
        result = parse_pdf_pages([header + footer], layout_text=lambda _: second)
        assert result.order_no is None
        source = SourceFile(**result.model_dump(), sha256="0"*64, format="pdf", original_name="invoice.pdf")
        stale_facts = [*source.extracted_facts, {"field": "order_no", "value": "ORDER12345"}]
        assert strong_keys(source.model_copy(update={"extracted_facts": stale_facts})) == {("invoice", number)}


@pytest.mark.parametrize("line,expected", [
    ("实 付 款 共 减 ¥ 5 合 计 ¥ 59 59 >", 5959),
    ("实付款 共减 ¥5 合计 ¥59.59", 5959),
    ("实付款 合计 ¥59.59", 5959),
    ("实付款（含运费） ¥28 60", None),
    ("实付款 共减 ¥5 合计 ¥59 59 积分", None),
    ("实付款 共减 ¥5 合计 ¥59 59\n退款成功", None),
    ("实付款 共减 ¥5 合计 ¥59 59\n币种 USD", None),
    ("实付款 共减 ¥5 合计 ¥59 59\n实付金额 ¥61.00", None),
])
def test_order_summary_requires_an_unambiguous_final_amount(line, expected):
    result = parse_screenshot("订单详情\n" + line)
    assert result.role == "detail" and result.paid_amount_cents == expected
    if expected:
        assert any(f["field"] == "paid_amount_cents" and f["snippet"] == line for f in result.extracted_facts)


def test_xml_namespace_and_tax_inclusive_total(xml, number):
    result = parse_xml(xml("1,010.09"))
    assert result.status == "parsed"
    assert (result.invoice.invoice_no, result.invoice.amount_cents) == (number, 101009)
    assert str(result.invoice.issue_date) == "2026-11-25"


@pytest.mark.parametrize("value", ["NaN", "1.004", "2,34.50", "-0.01", "1e2"])
def test_invalid_xml_amount(xml, value):
    assert parse_xml(xml(value)).invoice is None


def test_xml_ambiguous_unknown_and_untrusted(xml):
    assert not parse_xml(xml().replace(b"</Header>", b"<InvoiceNo>12345678901234567890</InvoiceNo></Header>")).invoice
    assert not parse_xml(xml(invoice_no="123")).invoice
    assert parse_xml(b"<unrelated/>").status == "unrecognized"
    assert parse_xml(b"<invoice").status == "invalid"
    without_tax = xml().replace(b"<TotalTax-includedAmount>70.00</TotalTax-includedAmount>", b"").replace(b"<TotalAmtWithoutTax>61.95</TotalAmtWithoutTax>", b"<TotalAmount>61.95</TotalAmount>")
    assert parse_xml(without_tax).invoice is None
    assert parse_xml('<!DOCTYPE x [<!ENTITY example "ignored">]><x>&example;</x>'.encode("utf-16")).status == "invalid"


def test_ofd_structured_attachments_and_unknown(xml, ofd, number, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    entries = {"OFD.xml": b"<OFD/>", "Doc_0/Attachs/original_invoice.xml": xml()}
    assert ofd_parser.parse_ofd(ofd(entries)).invoice.invoice_no == number
    assert ofd_parser.parse_ofd(ofd({"../outside": b"unknown"})).status == "unrecognized"
    assert list(tmp_path.iterdir()) == []
    assert ofd_parser.parse_ofd(b"broken").status == "invalid"
    assert not ofd_parser.parse_ofd(ofd(entries | {"second.xml": xml("71")})).invoice


@pytest.mark.parametrize(("limit", "value", "entries"), [
    ("MAX_FILES", 1, {"1.xml": b"<r/>", "2.xml": b"<r/>"}),
    ("MAX_TOTAL_BYTES", 5, {"blob": b"A" * 64}),
    ("MAX_XML_BYTES", 5, {"invoice.xml": b"<invoice/>"}),
])
def test_ofd_expansion_limits(monkeypatch, ofd, limit, value, entries):
    monkeypatch.setattr(ofd_parser, limit, value)
    assert ofd_parser.parse_ofd(ofd(entries)).status == "limited"


def test_pdf_invoice(pdf, number):
    data = pdf(["电子发票（普通发票）", f"发票号码：{number}", "开票日期：2026年11月25日",
                "金额 61.95   税额 8.05", "价税合计（大写） 柒拾元整 （小写）￥70.00"])
    result = parse_pdf(data)
    assert result.invoice.invoice_no == number
    assert result.invoice.amount_cents == 7000
    assert str(result.event_date) == "2026-11-25"


@pytest.mark.parametrize("boundary", ["收货人 李明", "收 件 人", "收货地址：松林路", "手机号", "联系电话 010-12345678",
                                      "银行卡", "身份证", "邮箱", "顾客编号：A12", "138****1234", "li@example.test"])
def test_invoice_title_wrap_stops_at_contact_and_field_rows(number, boundary):
    result = parse_text(f"电子发票\n发票号码：{number}\n*配件*可调式\n手机支架\n{boundary}\n下一字段的值\n价税合计 ￥70.00")
    assert result.invoice.amount_cents == 7000
    assert result.item_title == "可调式手机支架"
    fact, = [f for f in result.extracted_facts if f["field"] == "item_title"]
    assert fact["value"] == result.item_title and fact["snippet"] == "*配件*可调式手机支架"


def test_invoice_with_order_detail_in_remarks_counts_once(pdf, number):
    from backend.core.matcher import invoice_index
    from backend.core.models import SourceFile

    data = pdf(["电子发票（普通发票）", "发票号码：" + number, "价税合计（小写）￥128.65", "备注：见订单详情"])
    result = parse_pdf(data)
    assert (result.role, result.invoice.invoice_no, result.invoice.amount_cents) == ("invoice", number, 12865)
    source = SourceFile(**result.model_dump(), sha256="3" * 64, original_name="报销.pdf", format="pdf")
    assert invoice_index([source])[number]["amount_cents"] == 12865


def test_order_with_invoice_application_and_long_order_number(pdf, number):
    result = parse_pdf(pdf(["订单详情", "订单编号：" + number, "实付金额 128.65", "申请电子发票"]))
    assert (result.role, result.amount_cents, result.invoice) == ("detail", 12865, None)


def test_order_with_complete_billing_summary_stays_out_of_invoice_index(pdf, number):
    from backend.core.matcher import invoice_index
    from backend.core.models import SourceFile

    summary = ["开票摘要", "电子发票（普通发票）", "发票号码：" + number, "价税合计 ￥39.60"]
    for order_header in (["订单详情"], ["商品明细", "订单编号：123456"]):
        result = parse_pdf(pdf([*order_header, "实付金额 45.00", *summary]))
        assert (result.role, result.status, result.amount_cents, result.invoice) == ("detail", "parsed", 4500, None)
        source = SourceFile(**result.model_dump(), sha256="4" * 64, original_name="订单.pdf", format="pdf")
        assert invoice_index([source]) == {}


def test_order_followed_by_billing_summary_or_invoice_page(paginated_billing_case):
    text_pdf, _, expected = paginated_billing_case
    result = parse_pdf(text_pdf)
    invoice_no = result.invoice.invoice_no if result.invoice else None
    assert (result.role, result.amount_cents, invoice_no) == expected


@pytest.mark.parametrize("second_amount, second_id, paid", [
    ("9.00", "222222", None), ("8.00", "222222", None), ("9.00", "111111", None), ("8.00", "111111", 800),
])
def test_payment_pdf_retains_amount_and_identity_from_each_page(pdf, second_amount, second_id, paid):
    writer = PdfWriter()
    for heading, amount, order in [("支付成功", "8.00", "交易单号 111111"), ("付款成功", second_amount, "支付单号 " + second_id)]:
        writer.append(BytesIO(pdf([heading, "支付金额 " + amount, order])))
    output = BytesIO()
    writer.write(output)
    result = parse_pdf(output.getvalue())
    assert (result.role, result.paid_amount_cents, result.amount_cents) == ("payment", paid, paid)
    by_page = [(f["page"], f["value"]) for f in result.extracted_facts if f["field"] == "payment_no"]
    assert by_page == [(1, "111111"), (2, second_id)]
    amounts = [(f["page"], f["value"]) for f in result.extracted_facts if f["field"] == "paid_amount_cents"]
    assert amounts == [(1, 800), (2, parse_cents(second_amount))]
    assert any("拆分" in f["value"] for f in result.extracted_facts if f["field"] == "payment_exception") == (paid is None)


@pytest.mark.parametrize("provider", ["曹操", "滴滴", "高德"])
def test_provider_itineraries(pdf, provider):
    result = parse_pdf(pdf([provider + "出行行程单", "2026-11-25", "合计 48.39元"]))
    assert (result.role, result.provider, result.amount_cents) == ("itinerary", provider, 4839)


def test_pdf_encrypted_and_invalid(pdf):
    writer = PdfWriter(clone_from=PdfReader(BytesIO(pdf(["电子发票"]))))
    writer.encrypt("test-password")
    output = BytesIO()
    writer.write(output)
    assert parse_pdf(output.getvalue()).status == "encrypted"
    assert parse_pdf(b"%PDF-broken").status == "invalid"


def test_order_number_and_subtotal_do_not_become_an_invoice(pdf, number):
    assert parse_pdf(pdf(["订单详情", "订单编号 " + number, "实付金额 27.80"])).role == "detail"
    assert not parse_text("电子发票 发票号码：" + number + " 金额 65.2").invoice
    assert not parse_text("电子发票 发票号码：" + number + "0 价税合计 ￥70").invoice


@pytest.mark.parametrize("value", ["1，234.56", "1,234.56", "1 234.56", "1\u00a0234.56"])
def test_grouped_amount_formats(value):
    assert parse_cents(value) == 123456
    result = parse_text("电子发票 发票号码：00123456789012345678 价税合计 ￥" + value)
    assert result.invoice.amount_cents == 123456


def test_ambiguous_grouped_amount_is_not_guessed():
    with pytest.raises(ValueError):
        parse_cents("12 34.56")

@pytest.mark.parametrize("bad", ["1,234.567", "1e2", "1\u202f234.56", "12,34.56", "12 34.56"])
def test_no_partial_numeric_token(bad, number):
    with pytest.raises(ValueError):
        parse_cents(bad)
    bill = parse_text(f"电子发票 发票号码：{number}\n（小写）￥{bad}")
    assert bill.status == "unrecognized" and bill.invoice is None
    assert parse_text("支付成功 实付 " + bad).amount_cents is None


def test_printed_labels_and_values_in_separate_pdf_text_runs(pdf, number):
    data = pdf(["电子发票", "发票号码：", "价税合计（大写）", "（小写）", number, "伍拾元整", "￥５０．００"],
               size=(800, 600), positions=[(20, 540), (330, 540), (20, 140), (320, 140),
                                          (435, 540), (150, 140), (440, 140)])
    bill = parse_pdf(data).invoice
    assert bill is not None and (bill.invoice_no, bill.amount_cents) == (number, 5000)
    assert parse_cents("１，２３４．５６") == 123456


def test_unrelated_xml_contexts_and_partial_ofd(xml, ofd, number):
    number_field = f"<InvoiceNo>{number}</InvoiceNo>"
    total_field = "<TaxInclusiveTotalAmount>40.30</TaxInclusiveTotalAmount>"
    for doc in [f"<batch><Invoice>{number_field}</Invoice><Invoice>{total_field}</Invoice></batch>",
                f"<Invoice><a>{number_field}</a><b>{total_field}</b></Invoice>",
                f"<root><a>{number_field}</a><b>{total_field}</b></root>"]:
        result = parse_xml(doc.encode())
        assert result.role == "invoice" and result.invoice is None
    incomplete = f"<Invoice>{number_field}</Invoice>".encode()
    result = ofd_parser.parse_ofd(ofd({"one.xml": xml(), "two.xml": incomplete, "OFD.xml": b"<OFD/>"}))
    assert result.role == "invoice" and result.status == "unrecognized" and not result.invoice

def test_opaque_secondary_ofd_attachment_keeps_total_pending(xml, ofd):
    entries = {"OFD.xml": b"<OFD/>", "Attachs/first.xml": xml(), "Attachs/second.xml": b"<Opaque/>"}
    result = ofd_parser.parse_ofd(ofd(entries))
    assert result.role == "invoice" and result.status == "unrecognized" and result.invoice is None
