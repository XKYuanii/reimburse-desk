from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date
from io import BytesIO
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pypdf import PdfReader

from .screenshot_parser import parse_screenshot
from ..bundler import labeled_order, labeled_orders
from ..models import MONEY_WIDTHS, InvoiceRecord, ParseResult, parse_cents, read_date
from ..product_names import extended_name

# Capture the whole token so malformed separators and exponents reach validation.
_PRICE = r"[￥¥]?[ \t]*([0-9][^\s元圆¥￥]*(?:[^\S\r\n]+(?=[0-9.,+\-/]|[eE][+\-]?[0-9])[^\s元圆¥￥]+)*)"
_UPPER = r"[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整正人民币]+"
_TOTAL = rf"(?:[（(]\s*小写\s*[）)](?:[ \t]*{_UPPER}(?=[ \t]*[￥¥]))?|价税合计|Total\s+with\s+tax)"
_ORDER_FIELDS = re.compile(r"订单详情|商品详情|订单明细|商品明细|订单编号|订单号|实付金额")
_BILL_HEADING = re.compile(r"^[ \t]*(?:电子发票|数电票|增值税(?:电子)?(?:普通|专用)发票)(?=[（(\s]|$)", re.M)


def _is_order_page(body: str, *, follows_order: bool) -> bool:
    order_fields = _ORDER_FIELDS.search(body)
    if order_fields is None and not follows_order:
        return False
    # A title printed inside the order's billing summary describes the invoice.
    # An independent invoice page can instead establish its own heading or tax table.
    bill_heading = _BILL_HEADING.search(body.partition("开票摘要")[0])
    if bill_heading and (order_fields is None or bill_heading.start() < order_fields.start()):
        return False
    tax_table = all(label in body for label in ("购买方", "销售方", "税额")) and (
        "国家税务总局" in body or "税率" in body
    )
    starts_as_order = body.lstrip().startswith(("订单详情", "商品详情", "订单明细", "商品明细"))
    return starts_as_order or not tax_table


def invoice_fields(items, seller, remarks, source):
    values = {}
    facts = []
    for key, raw in [*(("item_title", item) for item in items), ("merchant", seller), ("remarks", remarks)]:
        if not raw or not raw.strip():
            continue
        value = re.sub(r"^\s*\*[^*\n]{1,80}\*\s*", "", raw).strip() if key == "item_title" else raw.strip()
        if value:
            values.setdefault(key, value[:400])
            facts.append(dict(field=key, value=value[:400], snippet=raw.strip()[:160], source=source))
    return dict(**values, extracted_facts=facts)


_TAX_ITEM = re.compile(r"\*[^*\n]{1,80}\*")
_NAME_LABEL = re.compile(r"(?:货物名称|项目名称)[：:][ \t]*")
_NEXT_FIELD = re.compile(r"规格型号|规格[：:]|型号[：:]|单[位价]|数\s*量|金\s*额|税[率额]|合\s*计|"
                         r"价税合计|备\s*注|开票人|[购销][买售]方|发票号码|开票日期|税收分类|"
                         r"\d+(?:\.\d+)?\s*[%％]|免税|不征税|[¥￥]")
_CONTACT_OR_LABEL = re.compile(
    r"收[件货](?:人|信息)|签收人|联系人|姓名|地址|住址|配送至|寄送至|手机号|电话号码?|(?:手机|电话)(?=[\d\s:：*]|$)|"
    r"联系方式|银行卡|卡号|身份证|证件号|邮箱|电子邮件|@|(?:\d[ -]?){11}|\d{3}[*＊]{4}\d{4}|"
    r"[街路巷]\d+号|^[\u3400-\u9fff]{1,24}\s*[:：]")
_TABLE_VALUE = re.compile(r"(?:个|件|套|台|盒|支|只|张|米|千克|批)(?=\s|$)|[-+]?\d[\d,.]*(?=\s|$)")
_UNIT_CELL = r"(?:个|件|套|台|盒|支|只|张|米|千克|批)"
_COLUMN_GAP = re.compile(rf"\s{{2,}}|\s+(?=(?:[A-Za-z0-9./-]+\s+)?{_UNIT_CELL}(?:\s|$)|"
                         r"[-+]?\d+(?:\.\d+)?(?:\s|$))")


def _pdf_items(text):
    lines = text.expandtabs().splitlines()
    column_end = None
    for i, line in enumerate(lines):
        if re.search(r"项目名称|货物.*名称", line) and (spec := re.search(r"\s{2,}(规格型号)", line)):
            column_end = spec.start(1)
        anchor = _TAX_ITEM.match(line, len(line)-len(line.lstrip())) or _NAME_LABEL.match(line.lstrip())
        if not anchor:
            continue
        start = anchor.start() if _TAX_ITEM.fullmatch(anchor[0]) else len(line)-len(line.lstrip()) + anchor.end()
        parts = []
        length = 0
        for j in range(i, len(lines)):
            row = lines[j]
            header = re.search(r"项\s*目\s*名\s*称", row)
            if header and (row.strip() == header[0] or re.search(r"规格型号|税率|数\s*量", row[header.end():])):
                row = row[:header.start()]
            if not row.strip():
                break
            left = len(row) - len(row.lstrip())
            if j != i and (abs(left - start) > 2 or _TAX_ITEM.search(row) or _NAME_LABEL.search(row)):
                break
            if j != i:
                label_text = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", row.lstrip())
                if _CONTACT_OR_LABEL.search(label_text):
                    break
            left = start if j == i else left
            cell = row[left:]
            if column_end and start < column_end < len(row) and row[column_end-1].isspace():
                cell = row[left:column_end]
            # Wide gaps separate positioned columns. A plain extraction may
            # instead place the unit, amount or next field after one space.
            cell = _COLUMN_GAP.split(cell, 1)[0]
            cell = _NEXT_FIELD.split(cell, 1)[0].strip()
            if not cell or _TABLE_VALUE.match(cell) or (j != i and re.fullmatch(r"[\d.,+\- ]+", cell)):
                break
            if j != i and re.fullmatch(r"(?=[\w./-]*\d)[A-Za-z][A-Za-z0-9./-]*", cell):
                break  # An isolated model in a linearized table has no title-column evidence.
            if j == i and (next_item := _TAX_ITEM.search(cell, len(anchor[0]))):
                cell = cell[:next_item.start()].strip()
            if parts and parts[-1][-1].isascii() and parts[-1][-1].isalnum() and cell[0].isascii() and cell[0].isalnum():
                parts.append(" ")
            parts.append(cell)
            length += len(cell)
            if length >= 400:
                break
        if parts:
            yield re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", "".join(parts))


def _invoice_orders(result, orders, *, ambiguous=False):
    if len(orders) > 1 or ambiguous:
        references = set(orders)
        for f in result.extracted_facts:
            if f["field"] == "invoice_order_refs":
                references.update(f["value"])
        facts = [f for f in result.extracted_facts if f["field"] not in ("order_no", "multiple_order_numbers", "invoice_order_refs")]
        facts.append(dict(field="multiple_order_numbers", value=True, source="pdf"))
        if references:
            facts.append(dict(field="invoice_order_refs", value=sorted(references), source="pdf"))
        return result.model_copy(update={"order_no": None, "extracted_facts": facts})
    return result.model_copy(update={"order_no": next(iter(orders), None)})


def _page_orders(text):
    text = re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", text)
    orders = labeled_orders(text)
    token = r"[A-Za-z0-9][A-Za-z0-9-]{5,63}"
    for group in re.finditer(r"(?:订单编号|订单号码?)\s*[:：]?\s*(" + token +
                             r"(?:[ \t]*[,，、;；][ \t]*" + token + r")+)(?![A-Za-z0-9-])", text):
        orders.update(re.findall(token, group[1]))
    return orders


def _pdf_fields(text):
    labels = re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", text)

    def first(pattern):
        match = re.search(pattern, labels, re.M)
        return match[1].strip() if match else None

    seller = first(r"(?:销售方(?:信息)?[ \t]*(?:名称)?|销方名称)[ \t]*[：:][ \t]*([^\s]+)")
    if not seller:
        # Standard invoice layout has buyer and seller name cells on the same row.
        seller = first(r"名称[：:].+?名称[：:][ \t]*([^\s]+)")
    remarks = first(r"备注[ \t]*[：:][ \t]*([^\n\r]+)")
    return invoice_fields(_pdf_items(text), seller, remarks, "pdf")


def parse_text(text: str, *, follows_order: bool = False) -> ParseResult:
    # PDF text layers often place a space between adjacent Chinese glyphs.
    columns = text.translate(MONEY_WIDTHS)
    text = re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", text.translate(MONEY_WIDTHS))
    issued = read_date(text)
    numbers = set(re.findall(r"(?:发票号码|发票号|Invoice\s*(?:No\.?|Number))\s*[：:]?\s*([0-9]{20})(?!\d)", text, re.I))
    body = re.sub(r"备注[ \t]*[：:][^\n\r]*", "", text)
    invoice_labels = bool(numbers) or any(label in text for label in ("发票号码", "电子发票", "数电票"))
    order_page = _is_order_page(body, follows_order=follows_order and invoice_labels)
    if not order_page and len(numbers) == 1:
        totals = re.findall(_TOTAL + r"[ \t]*[：:]?[ \t]*" + _PRICE, text, re.I)
        if totals:
            try:
                amounts = {parse_cents(total) for total in totals}
                if len(amounts) == 1:
                    invoice = InvoiceRecord(invoice_no=numbers.pop(), amount_cents=amounts.pop(), issue_date=issued)
                    result = ParseResult(role="invoice", status="parsed", invoice=invoice,
                                         event_date=issued, amount_cents=invoice.amount_cents, **_pdf_fields(columns))
                    return _invoice_orders(result, _page_orders(columns))
            except ValueError:
                pass
    if not order_page and invoice_labels:
        return ParseResult(role="invoice", event_date=issued)
    if order_page and invoice_labels:
        role = "detail"
    elif "行程单" in text:
        role = "itinerary"
    elif any(word in text for word in ("付款成功", "支付成功", "支付记录", "付款记录", "交易成功")):
        role = "payment"
    elif order_page:
        role = "detail"
    else:
        return ParseResult()
    provider = next((p for p in ("滴滴", "曹操", "高德") if p in text), None)
    totals = re.findall(r"(?:(?<!价税)合计|共计|实付(?:金额)?|支付金额|总金额)\s*[：:]?\s*" + _PRICE, text)
    try:
        amounts = {parse_cents(total) for total in totals}
    except ValueError:
        amounts = set()
    return ParseResult(role=role, status="parsed", provider=provider, event_date=issued, order_no=labeled_order(text),
                       amount_cents=amounts.pop() if len(amounts) == 1 else None)


def combine_pdf_pages(results: list[ParseResult]) -> ParseResult:
    payments = [r for r in results if r.role == "payment"]
    if len(payments) > 1:
        identities = {(r.payment_no, r.paid_amount_cents) for r in payments}
        facts = [fact for r in payments for fact in r.extracted_facts]
        if len(identities) != 1 or not payments[0].payment_no:
            facts.append(dict(field="payment_exception", value="多页支付需拆分核对", snippet="多条支付记录", source="pdf"))
            return ParseResult(role="payment", status="parsed", extracted_facts=facts)
        return payments[0].model_copy(update={"extracted_facts": facts})
    bills = [result for result in results if result.role == "invoice"]
    if bills:
        if not any(bill.invoice for bill in bills):
            order = next((r for r in results if r.role in ("detail", "payment")), None)
            if order:
                return order
        if not all(b.invoice == bills[0].invoice for b in bills):
            return ParseResult(role="invoice")
        references = {v for b in bills for f in b.extracted_facts if f["field"] == "invoice_order_refs" for v in f["value"]}
        return _invoice_orders(bills[0], references | {b.order_no for b in bills if b.order_no},
                               ambiguous=any(f["field"] == "multiple_order_numbers" for b in bills for f in b.extracted_facts))
    return payments[0] if payments else next((r for r in results if r.role != "other"), ParseResult())


def _trip_date(stamp, period):
    year, month, day = stamp
    start, end = period
    if year:
        years = [int(year)]
    elif start and end and 0 <= end.year - start.year <= 1:
        years = range(start.year, end.year + 1)
    else:
        return None
    dates = []
    for y in years:
        try:
            candidate = date(y, int(month), int(day))
        except ValueError:
            continue
        if not (start and end) or start <= candidate <= end:
            dates.append(candidate.isoformat())
    return dates[0] if len(dates) == 1 else None


def _trip_table(result, pages, complete):
    period_pattern = r"(20\d\d[-/.年]\d{1,2}[-/.月]\d{1,2})日?"
    periods, counts, totals = set(), set(), set()
    rows = []
    provider = None
    header_columns = None
    for page, text in pages:
        for line in text.splitlines():
            compact = re.sub(r"\s+", "", line)
            if heading := re.search(r"(滴滴|曹操|高德|美团)[\w·—-]{0,10}行程(?:报销)?单", compact):
                provider = heading[1]
            if carrier := re.fullmatch(r"(?:承运方|出行服务商)[:：]([\u4e00-\u9fffA-Za-z]{2,40})", compact):
                provider = carrier[1]
            if period := re.search(r"行程(?:起止日期|期间|日期)[:：]?" + period_pattern + r"(?:至|到|~|—)" + period_pattern, compact):
                periods.add((read_date(period[1]), read_date(period[2])))
            if count := re.search(r"共(\d+)笔行程", compact):
                counts.add(int(count[1]))
            if total := re.search(r"(?:合计|总金额)[:：]?[￥¥]?(\d+(?:\.\d{1,2})?)元", compact):
                totals.add(parse_cents(total[1]))
            if "序号" in compact and "金额" in compact and ("上车时间" in compact or "日期" in compact):
                header_columns = [m.start() for m in re.finditer(r"\S+(?: \S+)*", line)]
                money_column = line.index("金")
                continue
            if re.match(r"小计|合计|备注[:：]|页码[:：]", compact):
                header_columns = None
            if not header_columns or not (seq := re.match(r"\s*(\d{1,4})\s+", line)):
                continue
            stamp = re.search(r"(?<!\d)(?:(20\d\d)[-/])?(\d{1,2})[-/](\d{1,2})(?=\s|$)", line)
            if not stamp:
                continue
            cells = [m[0] for m in re.finditer(r"(?<!\S)[￥¥]?\d+(?:\.\d{1,2})?(?!\S)", line)
                     if min(header_columns, key=lambda column: abs(column-m.start())) == money_column]
            if len(cells) == 1:
                rows.append((page, int(seq[1]), stamp.groups(), parse_cents(cells[0].lstrip("￥¥")), provider))
    if not rows:
        return result
    period = next(iter(periods)) if len(periods) == 1 else (None, None)
    facts = []
    for page, seq, stamp, cents, carrier in rows:
        facts.append(dict(field="trip_row", source="pdf", page=page, row=seq, value=dict(
            date=_trip_date(stamp, period), amount_cents=cents, provider=carrier)))
    total = sum(f["value"]["amount_cents"] for f in facts)
    verified = (complete and counts == {len(rows)} and totals == {total} and result.amount_cents in (None,total)
                and sorted(f["row"] for f in facts) == list(range(1,len(rows)+1))
                and all(f["value"]["date"] for f in facts))
    facts.append(dict(field="trip_rows_verified", value=bool(verified), source="pdf"))
    return result.model_copy(update={"amount_cents": total if verified else result.amount_cents,
                                     "extracted_facts": result.extracted_facts + facts})


def parse_pdf_pages(page_texts: Iterable[str], *, layout_text: Callable[[int], str] | None = None,
                    ocr_indices: set[int] | None = None, ocr_error: str = "", requested_role=None) -> ParseResult | None:
    """Classify pages in document order. Return None if every page lacks text."""
    results = []
    has_text = False
    missing = []
    page_count = 0
    trip_pages = []
    for index, text in enumerate(page_texts):
        page_count = index + 1
        if not text.strip():
            missing.append(page_count)
            continue
        has_text = True
        follows_order = bool(results and results[0].role == "detail")
        result = parse_text(text, follows_order=follows_order)
        from_ocr = ocr_indices is not None and index in ocr_indices
        if result.role == "itinerary" or trip_pages:
            trip_pages.append((index+1, layout_text(index) if layout_text and not from_ocr else text))
        invoice_projection = result.role == "invoice" or ("发票" in text and
            (re.search(_TOTAL, text, re.I) or re.search(r"发票号码\s*[:：]?\s*\d{20}(?!\d)", text)))
        if layout_text is not None and not from_ocr and invoice_projection:
            # Layout can reunite labels with values and put an order title above its billing footer.
            positioned = layout_text(index)
            layout = parse_text(positioned, follows_order=follows_order)
            if layout.invoice and result.invoice and layout.invoice != result.invoice:
                results.append(ParseResult(role="invoice"))
                continue
            if layout.invoice and result.invoice:
                supplemental = {key: getattr(result, key) for key in ("merchant", "remarks")
                           if not getattr(layout, key) and getattr(result, key)}
                layout = layout.model_copy(update={**supplemental, "extracted_facts": layout.extracted_facts + [
                    fact for fact in result.extracted_facts if fact["field"] in supplemental]})
            if layout.invoice or layout.role == "detail":
                result = layout
            if result.invoice:
                natural = _pdf_fields(text)["extracted_facts"]
                plain_titles = [f for f in natural if f["field"] == "item_title"]
                titles = [f for f in result.extracted_facts if f["field"] == "item_title"]
                by_title = {f["value"]: f for f in plain_titles}
                clean = []
                for fact in titles:
                    longer = extended_name(fact["value"], by_title)
                    clean.append(by_title.get(longer, fact))
                represented = {f["value"] for f in clean}
                clean.extend(f for f in plain_titles if f["value"] not in represented and
                             extended_name(f["value"], represented) == f["value"])
                if clean:
                    result = result.model_copy(update={"item_title": clean[0]["value"], "extracted_facts":
                        [f for f in result.extracted_facts if f["field"] != "item_title"] + clean})
                result = _invoice_orders(result, _page_orders(text) | _page_orders(positioned))
        semantic = parse_screenshot(text, requested_role=requested_role)
        if (result.role not in ("invoice", "itinerary") and semantic.status == "parsed"
                and (semantic.role in ("payment", result.role) or result.role == "other")):
            amount = semantic.amount_cents
            if amount is None and semantic.role != "payment":
                amount = result.amount_cents
            result = semantic.model_copy(update={"amount_cents": amount, "event_date": semantic.event_date or result.event_date})
        if from_ocr and result.status != "parsed":
            missing.append(page_count)
        if result.role != "other":
            if result.role == "payment":
                result = result.model_copy(update={"extracted_facts": [dict(f, page=index+1) for f in result.extracted_facts]})
            results.append(result)
    if not has_text and not ocr_indices:
        return None
    result = combine_pdf_pages(results)
    if result.role == "itinerary":
        result = _trip_table(result, trip_pages, not missing)
    if missing:
        pages = "、".join(map(str, missing))
        warning = f"原 PDF 共 {page_count} 页，第 {pages} 页识别未完整覆盖，请人工核对"
        fact = dict(field="payment_exception", value=warning, snippet=warning, source="pdf")
        return result.model_copy(update={"status": "limited", "amount_cents": None, "paid_amount_cents": None,
                                         "extracted_facts": [*result.extracted_facts, fact],
                                         "ocr_error": warning + ("：" + ocr_error if ocr_error else "")})
    return result


def parse_pdf(data: bytes, *, image_only: Callable[[PdfReader], ParseResult] | None = None,
              ocr_pages: Callable[[PdfReader, set[int]], dict[int, str]] | None = None,
              ocr_unrecognized: bool = False, requested_role=None) -> ParseResult:
    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            return ParseResult(status="encrypted")
        pages = reader.pages
        if len(pages) > 100:
            return ParseResult(status="limited")
        texts = [page.extract_text() or "" for page in pages]
        def layout(index):
            return pages[index].extract_text(extraction_mode="layout") or ""

        missing = {i for i, text in enumerate(texts) if not text.strip()}
        if not missing or not ocr_pages:
            result = parse_pdf_pages(texts, layout_text=layout, requested_role=requested_role)
            if result is not None and not (ocr_unrecognized and result.role == "other" and result.status == "unrecognized"):
                return result
            if not ocr_pages:
                return image_only(reader) if image_only else result or ParseResult()
            missing = set(range(len(texts)))

        error = ""
        try:
            recovered = ocr_pages(reader, missing)
        except Exception as exc:
            recovered = {}
            error = f"PDF 图像识别失败：{exc}"
        for i in missing:
            texts[i] = recovered.get(i, "")
        return parse_pdf_pages(texts, layout_text=layout, ocr_indices=missing, ocr_error=error,
                               requested_role=requested_role) or ParseResult()
    except Exception:
        return ParseResult(status="invalid")
