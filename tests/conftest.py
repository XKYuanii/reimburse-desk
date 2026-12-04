import os
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject, read_object

from backend.infra.documents import system_font


@pytest.fixture
def number():
    return "00123456789012345678"


@pytest.fixture
def xml(number):
    def make(total="70.00", invoice_no=number):
        return f"""<EInvoice xmlns="urn:invoice"><Header><InvoiceNumber>{invoice_no}</InvoiceNumber></Header>
            <EInvoiceData><TotalAmtWithoutTax>61.95</TotalAmtWithoutTax><TotalTaxAmt>8.05</TotalTaxAmt>
            <TotalTax-includedAmount>{total}</TotalTax-includedAmount>
            <IssueDate>2026-11-25</IssueDate></EInvoiceData></EInvoice>""".encode()
    return make


@pytest.fixture
def ofd():
    def make(entries):
        buf = BytesIO()
        with ZipFile(buf, "w", ZIP_DEFLATED) as archive:
            for name, content in entries.items():
                archive.writestr(name, content)
        return buf.getvalue()
    return make


@pytest.fixture(scope="session")
def font_path():
    explicit = os.getenv("REIMBURSE_FONT")
    return system_font(Path(explicit) if explicit else None)


@pytest.fixture
def pdf():
    """An independent standard CJK font and UTF-16 CMap, with literal text positions."""
    def make(lines, *, size=(430, 320), positions=None):
        writer = PdfWriter()
        page = writer.add_blank_page(*size)
        resources = b"""<< /Font << /F0 << /Type /Font /Subtype /Type0 /BaseFont /STSong-Light
          /Encoding /UniGB-UTF16-H /DescendantFonts [<< /Type /Font /Subtype /CIDFontType0
          /BaseFont /STSong-Light /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 5 >>
          /FontDescriptor << /Type /FontDescriptor /FontName /STSong-Light /Flags 6
          /FontBBox [-250 -250 1200 1100] /Ascent 900 /Descent -200 /ItalicAngle 0 /CapHeight 850 /StemV 80 >>
          /DW 1000 >>] >> >> >>"""
        page[NameObject("/Resources")] = read_object(BytesIO(resources), None)
        stream = DecodedStreamObject()
        commands = []
        for i, line in enumerate(lines):
            x, y = positions[i] if positions else (24, size[1] - 28 - i*20)
            commands.append(f"BT /F0 12 Tf 1 0 0 1 {x} {y} Tm <{line.encode('utf-16-be').hex()}> Tj ET")
        stream.set_data("\n".join(commands).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        output = BytesIO()
        writer.write(output)
        return output.getvalue()
    return make


@pytest.fixture
def comparison_invoice(pdf):
    """Two vector pages with a 7-point invoice number and independent CJK text."""
    writer = PdfWriter()
    size = (480, 290)
    for _ in range(2):
        writer.append(BytesIO(pdf([], size=size)))

    def page_content(page, fields, lines):
        page["/Resources"]["/Font"][NameObject("/F1")] = read_object(BytesIO(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"), None)
        parts = ["0.59 0.28 0.23 RG 0.5 w"]
        parts.extend(f"{x} {y} m {end_x} {end_y} l S" for x, y, end_x, end_y in lines)
        for text, x, y, points, red in fields:
            color = "0.56 0.22 0.17" if red else "0.1 0.1 0.1"
            font, encoded = ("F1", text.encode()) if text.isascii() else ("F0", text.encode("utf-16-be"))
            parts.append(f"{color} rg BT /{font} {points} Tf {x} {y} Td <{encoded.hex()}> Tj ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(parts).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)

    page_content(writer.pages[0], [
        ("电子发票（普通发票）", 149, 258, 17, True),
        ("发票号码：", 16, 234, 8, False), ("00000000261125000018", 57, 234, 7, False),
        ("开票日期：2026年11月25日", 320, 234, 7, False),
        ("购买方信息", 19, 204, 9, True), ("名称：青禾技术服务中心", 90, 204, 9, False),
        ("销售方信息", 19, 183, 9, True), ("名称：青禾图文制作中心", 90, 183, 9, False),
        ("项目名称", 22, 155, 9, True), ("数量", 260, 155, 9, True), ("金额", 360, 155, 9, True),
        ("印刷服务＊会议资料印制与装订", 22, 131, 9, False),
        ("1", 268, 131, 9, False), ("128.00", 360, 131, 9, False),
        ("价税合计（大写）", 22, 78, 9, True), ("壹佰贰拾捌元整", 136, 78, 10, False),
        ("（小写）￥128.00", 333, 78, 9, False),
        ("备注", 22, 49, 9, True), ("会议资料印制与装订", 90, 49, 8, False),
    ], [(16,y,464,y) for y in (222,172,148,96,68,36)] +
       [(16,36,16,222), (464,36,464,222), (244,96,244,172), (335,96,335,172)])
    page_content(writer.pages[1], [
        ("印制费用明细", 20, 244, 16, True), ("资料印制", 20, 190, 11, False),
        ("90.00", 380, 190, 10, False), ("装订费用", 20, 150, 11, False),
        ("38.00", 380, 150, 10, False),
    ], [(16,220,464,220), (16,130,464,130)])
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture(params=[
    pytest.param((["开票摘要", "查看电子发票"], ("detail", 4500, None)), id="invoice-link"),
    pytest.param((["开票摘要", "电子发票（普通发票）"], ("detail", 4500, None)), id="title-in-summary"),
    pytest.param((["电子发票（普通发票）"], ("invoice", 3960, "12345678901234567890")), id="independent-invoice"),
])
def paginated_billing_case(request, pdf):
    headings, expected = request.param
    pages = [["订单详情", "实付金额 45.00"], [*headings, "发票号码：12345678901234567890", "价税合计 39.60"]]
    writer = PdfWriter()
    for lines in pages:
        writer.append(BytesIO(pdf(lines)))
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), ["\n".join(lines) for lines in pages], expected
