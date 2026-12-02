"""Read a local RAR through Windows tar, print aggregate checks only.

Run from the project root with python -m tests.verify_sample <archive>.
"""
import argparse
import logging
import re
import subprocess
import tarfile
import random
from tempfile import TemporaryDirectory
from uuid import uuid4
from collections import Counter
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

from backend.core.parsers.pdf_parser import parse_pdf
from backend.core.parsers.screenshot_parser import parse_screenshot
from backend.infra.ocr import LocalOCR


def verify(path: Path):
    counts = Counter()
    ocr = LocalOCR()
    # Convert the RAR to a tar stream on stdout to preserve member boundaries.
    # No member names, invoice identifiers or amounts leave this process.
    with subprocess.Popen(["tar", "-cf", "-", "@" + str(path.resolve())],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as pipe:
        with tarfile.open(fileobj=pipe.stdout, mode="r|") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                suffix = Path(member.name).suffix.lower()
                if suffix in {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".heic", ".heif"}:
                    counts["screenshots"] += 1
                    try:
                        result = parse_screenshot(ocr.recognize_bytes(archive.extractfile(member).read()))
                    except (RuntimeError, ValueError):
                        counts["ocr_errors"] += 1
                        continue
                    counts["role"] += result.role in ("payment", "detail")
                    for field in ("amount_cents", "paid_amount_cents", "event_date", "order_no", "item_title"):
                        counts[field] += getattr(result, field) is not None
                    continue
                if suffix != ".pdf":
                    continue
                data = archive.extractfile(member).read()
                counts["pdf"] += 1
                result = parse_pdf(data)
                page = PdfReader(BytesIO(data)).pages[0]
                plain = page.extract_text()
                if "行程单" in plain:
                    counts["itineraries"] += 1
                    counts["itinerary_verified"] += result.role == "itinerary" and result.status == "parsed"
                    continue
                counts["invoices"] += 1
                # An independent oracle: the sole standalone 20-digit identifier
                # in original stream order, plus the two separately printed
                # pre-tax and tax subtotals (never the parser's small-total field).
                numbers = set(re.findall(r"(?<!\d)\d{20}(?!\d)", plain))
                layout = page.extract_text(extraction_mode="layout")
                components = re.findall(r"^\s*合\s*计\s*[¥￥]\s*([\d.]+)\s*[¥￥]\s*([\d.]+)\s*$", layout, re.M)
                if result.invoice:
                    counts["number_verified"] += numbers == {result.invoice.invoice_no}
                    if len(components) == 1:
                        cents = sum(Decimal(v) * 100 for v in components[0])
                        counts["amount_verified"] += result.invoice.amount_cents == cents
        if pipe.wait():
            raise SystemExit("无法读取样板归档")
    print(" ".join(f"{key}={counts[key]}" for key in (
        "pdf", "invoices", "number_verified", "amount_verified", "itineraries", "itinerary_verified")))
    print(" ".join(f"{key}={counts[key]}" for key in (
        "screenshots", "role", "amount_cents", "paid_amount_cents", "event_date", "order_no", "item_title", "ocr_errors")))
    return (counts["screenshots"] == 18 and counts["ocr_errors"] == 0 and counts["pdf"] == 10 and counts["itinerary_verified"] == counts["itineraries"] == 2 and
            counts["invoices"] == counts["number_verified"] == counts["amount_verified"] == 8)


def bundle_blind(path, expected_paid_cents, expected_invoice_cents):
    """Discard all archive names before intake. Exercise the same queue as desktop auto-upload."""
    from backend.infra.service import Service
    from backend.infra.documents import SUPPORTED
    from backend.core.matcher import invoice_index
    from backend.infra.db import sources
    scratch = Path(__file__).resolve().parents[1] / ".pytest-tmp"
    scratch.mkdir(exist_ok=True)
    blobs = []
    with subprocess.Popen(["tar", "-cf", "-", "@" + str(path.resolve())], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as pipe:
        with tarfile.open(fileobj=pipe.stdout, mode="r|") as archive:
            for member in archive:
                suffix = Path(member.name).suffix.lower().lstrip(".")
                if member.isfile() and suffix in SUPPORTED:
                    blobs.append((suffix, archive.extractfile(member).read()))
        if pipe.wait():
            raise ValueError("样本归档读取失败")
    random.Random(2102).shuffle(blobs)
    with TemporaryDirectory(dir=scratch) as root:
        service = Service(Path(root) / "workspace", LocalOCR(), None)
        service.initialize()
        for suffix, blob in blobs:
            service.capture_file(blob, "source." + suffix, uuid4().hex, device_id=None, group_mode="auto")
            while service.process_next_job():
                pass
        with service.db.transaction() as db:
            records = sources(db)
            errors = db.execute("SELECT count(*) FROM recognition_jobs WHERE status!='done'").fetchone()[0]
        items = service.items()
        tx_count = sum(len(i["transactions"]) for i in items)
        paid = sum(i["confirmed_amount_cents"] or 0 for i in items)
        bills = invoice_index(records)
        face = sum(v["amount_cents"] or 0 for v in bills.values())
        ok = (len(records) > 0 and errors == 0 and paid == expected_paid_cents and face == expected_invoice_cents
              and not any(v["conflict"] for v in bills.values()))
        return dict(sources=len(records), transactions=tx_count, auto_bound=len(records)-tx_count,
                    suggestions=len(service.suggestions()), confirmed_cents=paid, invoice_cents=face,
                    recognition_errors=errors, verified=int(ok))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    parser.add_argument("--bundle-blind", action="store_true")
    parser.add_argument("--expected-paid-cents", type=int, help="Expected confirmed total in cents for --bundle-blind")
    parser.add_argument("--expected-invoice-cents", type=int, help="Expected invoice total in cents for --bundle-blind")
    args = parser.parse_args()
    if args.bundle_blind:
        if args.expected_paid_cents is None or args.expected_invoice_cents is None:
            parser.error("--bundle-blind requires --expected-paid-cents and --expected-invoice-cents")
        # Third-party PDF/OCR diagnostics may include document text even on successful recognition.
        import os
        import sys
        logging.disable(logging.CRITICAL)
        sys.stdout.flush()
        sys.stderr.flush()
        with open(os.devnull, "w") as sink:
            saved = [os.dup(fd) for fd in (1, 2)]
            try:
                for fd in (1, 2):
                    os.dup2(sink.fileno(), fd)
                stats = bundle_blind(args.archive, args.expected_paid_cents, args.expected_invoice_cents)
            except Exception:
                stats = {"verified": 0, "execution_errors": 1}
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                for fd, copy in enumerate(saved, 1):
                    os.dup2(copy, fd)
                    os.close(copy)
        print(" ".join(f"{key}={value}" for key, value in stats.items()))
        raise SystemExit(0 if stats["verified"] else 1)
    raise SystemExit(0 if verify(args.archive) else 1)
