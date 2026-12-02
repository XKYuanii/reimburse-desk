import re
from xml.etree import ElementTree as ET

from ..models import InvoiceRecord, ParseResult, parse_cents, read_date

from .pdf_parser import invoice_fields

MAX_XML_BYTES = 4 * 1024 * 1024


class _NoDTD(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DTD is unsupported")


def parse_xml(data: bytes) -> ParseResult:
    if len(data) > MAX_XML_BYTES:
        return ParseResult(status="limited")
    try:
        root = ET.fromstring(data, parser=ET.XMLParser(target=_NoDTD()))
    except (ET.ParseError, ValueError, LookupError):
        return ParseResult(status="invalid")

    def tag(node):
        return node.tag.rsplit("}", 1)[-1].lower()

    number_tags = {"invoicenumber", "einvoicenumber", "invoiceno", "eiid", "发票号码"}
    amount_tags = {"totaltax-includedamount", "taxinclusivetotalamount", "totalamountincludingtax", "价税合计"}
    date_tags = {"issuedate", "issuancedate", "issuanceofinvoicedate", "requesttime", "开票日期"}
    roots = [node for node in root.iter() if tag(node) in {"invoice", "einvoice", "发票"}]
    pending = ParseResult(role="invoice")
    if len(roots) > 1:
        return pending
    markers = {node for node in root.iter() if tag(node) in number_tags | amount_tags}
    if not roots:
        # An alternative schema is usable when all invoice fields are direct
        # children of a single record. Sibling records cannot complete each other.
        if not markers:
            return ParseResult()
        roots = [node for node in root.iter() if markers.issubset(node)]
        if len(roots) != 1:
            return pending
    bill = roots[0]
    # Only traverse the recognized sections of this invoice.
    sections = {"header", "einvoicedata", "invoiceheader", "invoicedata"}
    fields = list(bill)
    seen = set()
    for section in bill:
        key = tag(section)
        if key in sections:
            if key in seen:
                return pending
            seen.add(key)
            fields.extend(section)
            if key in {"einvoicedata", "invoicedata"}:
                basic = [n for n in section if tag(n) == "basicinformation"]
                if len(basic) > 1:
                    return pending
                for block in basic:
                    fields.extend(block)
    if not markers.issubset(fields):
        return pending

    def values(tags):
        return {(n.text or "").strip() for n in fields if tag(n) in tags}

    numbers, totals, dates = values(number_tags), values(amount_tags), values(date_tags)
    try:
        amounts = {parse_cents(total) for total in totals}
        if len(numbers) != 1 or len(amounts) != 1:
            return pending
        issued = read_date(dates.pop()) if len(dates) == 1 else None
        invoice = InvoiceRecord(invoice_no=numbers.pop(), amount_cents=amounts.pop(), issue_date=issued)
    except ValueError:
        return pending
    def first(tags, parent=None):
        for node in bill.iter():
            if parent and tag(node) not in parent:
                continue
            for child in (node if parent else [node]):
                if tag(child) in tags and child.text and child.text.strip():
                    return child.text.strip()
        return None

    name_tags = {"itemname", "goodsname", "projectname", "goodsorservicename", "项目名称", "货物名称"}
    detail_tags = {"items", "item", "itemlist", "itemdetails", "itemdetail", "iteminformation",
                   "issuanceiteminformation", "invoicedetails", "invoicedetail", "invoiceline",
                   "goodsinfos", "goodsinfo", "goodsinformation", "details", "detail", "明细", "明细项"}

    def item_names():
        # Flat invoices put a name directly in the header/data. Descend only
        # through recognized detail containers, never into sellers or remarks.
        pending_nodes = list(reversed(fields))
        while pending_nodes:
            node = pending_nodes.pop()
            if tag(node) in detail_tags:
                pending_nodes.extend(reversed(node))
            elif tag(node) in name_tags:
                value = " ".join("".join(node.itertext()).split())
                yield re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", value)

    seller = first({"sellername", "销方名称", "销售方名称"}) or first({"name"}, {"seller", "sellerinformation"})
    remarks = first({"remark", "remarks", "备注"})
    return ParseResult(role="invoice", status="parsed", invoice=invoice,
                       event_date=issued, amount_cents=invoice.amount_cents,
                       **invoice_fields(item_names(), seller, remarks, "xml"))
