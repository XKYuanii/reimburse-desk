"""Read structured invoice XML inside an OFD. No extraction to disk."""

from io import BytesIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from ..models import ParseResult
from ..product_names import extended_name
from .xml_parser import MAX_XML_BYTES, parse_xml

MAX_FILES = 256
MAX_TOTAL_BYTES = 32 * 1024 * 1024


def parse_ofd(data: bytes) -> ParseResult:
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES or sum(e.file_size for e in entries) > MAX_TOTAL_BYTES:
                return ParseResult(status="limited")
            results = []
            incomplete = False
            uncertain = False
            failure = None
            # Secondary unrecognized XML may itself be an invoice. Only these
            # standard package parts can be ignored alongside a recognized bill.
            package_parts = {"ofd.xml", "document.xml", "content.xml", "documentres.xml", "publicres.xml",
                             "attachments.xml", "annotations.xml", "annotation.xml", "signatures.xml", "signature.xml"}
            for entry in entries:
                if PurePosixPath(entry.filename).suffix.lower() != ".xml":
                    continue
                if entry.file_size > MAX_XML_BYTES:
                    return ParseResult(status="limited")
                with archive.open(entry) as stream:
                    result = parse_xml(stream.read(MAX_XML_BYTES + 1))
                if result.status in {"limited", "invalid"}:
                    failure = result.status
                elif result.role == "invoice" and result.invoice is None:
                    incomplete = True
                elif result.invoice:
                    results.append(result)
                elif PurePosixPath(entry.filename).name.lower() not in package_parts:
                    uncertain = True
            if failure:
                return ParseResult(role="invoice" if results or incomplete else "other", status=failure)
            if incomplete or (uncertain and results):
                return ParseResult(role="invoice")
            if not results:
                return ParseResult()
            identities = {(r.invoice.invoice_no, r.invoice.amount_cents) for r in results}
            dates = {r.invoice.issue_date for r in results if r.invoice.issue_date}
            if len(identities) != 1 or len(dates) > 1:
                return ParseResult(role="invoice")
            base = next((r for r in results if r.invoice.issue_date), results[0])
            titles = [r.item_title for r in results if r.item_title]
            facts = list(base.extracted_facts)
            for r in results:
                for fact in r.extracted_facts:
                    if fact.get("field") == "item_title" and fact not in facts:
                        facts.append(fact)
            return base.model_copy(update={"item_title": extended_name(titles[0], titles) if titles else None,
                                           "extracted_facts": facts})
    except (BadZipFile, RuntimeError, EOFError, ValueError, OSError, ZlibError):
        return ParseResult(status="invalid")
