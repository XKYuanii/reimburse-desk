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
