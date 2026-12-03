"""Project local OCR onto receipt evidence. Unclassified free text stays on this device."""
from dataclasses import dataclass, field
import re

from unicodedata import normalize

from .ocr_text import _CURRENCY_ONLY, _DEBIT, _PAID, _lines
from .models import ORDER_LABEL, PAYMENT_LABEL


_ORDER = ORDER_LABEL + "|" + PAYMENT_LABEL
_INVOICE = r"发票号码?|Invoice\s*(?:No\.?|Number)"
_LABEL = re.compile(rf"({_ORDER}|{_INVOICE})\s*[:#]?\s*", re.I)
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{3,95}(?![a-zA-Z0-9_-])")
_PRIVATE = (
    ("余额", r"余额|结余"),
    ("地址", r"地址|住址|收货信息|配送至|寄送至|收件信息|省.{0,18}[市县]|[路街巷].{0,10}\d+号|小区|街道|单元|门牌"),
    ("姓名", r"收[件货]人|签收人|联系人|姓名"),
    ("卡号", r"银行卡|卡号|尾[号数]|末四位|[储蓄信用借记贷]+卡|银行(?:$|\s*[(（*尾\d])|[*•]{2,}\s*\d{4}"),
    ("身份证", r"身份证|证件号|(?<!\d)\d{17}[\dxX](?!\d)"),
    ("邮箱", r"邮箱|电子邮件|@"),
    ("手机号", r"手机(?:号|号码)?|电话|联系方式|(?:\+?86[- ]?)?1[3-9](?:[- *\d]{8,14})\d"),
)
_PRIVATE = [(name, re.compile(pattern)) for name, pattern in _PRIVATE]
_BINARY = re.compile(r"data\s*:|image_url|base64|iVBORw0KGgo|/9j/|R0lGOD|UklGR|[a-zA-Z0-9+/=]{32,}", re.I)
_NUMBER = re.compile(r"(?<!\d)(?:\d[ -]?){12,}\d(?!\d)")
_SEMANTIC = re.compile(r"(?:商户(?:名称|全称)?|收款(?:方|商户|单位)|商家(?:名称)?|店铺(?:名称|名)?|"
                       r"商品(?:名称|标题|说明|信息)?|产品(?:名称)?|项目名称|交易商品|品名|购买项目|服务名称)\s*[: ]")
_BUSINESS = re.compile(r"[\u3400-\u9fffA-Za-z· ]{2,45}(?:有限公司|旗舰店|专营店|专卖店|自营店|书店|文具店)")
_MONEY = rf"(?:{_PAID}|{_DEBIT}|商品总价|商品总额|商品金额|商品合计|订单原价|原价|优惠金额|优惠|立减|退款金额)"
_AMOUNT_LINE = re.compile(rf"(?:{_MONEY}\s*[: ]*)?(?:(?:RMB|CNY|人民币)\s*)?[-−—一+]?\s*[¥$€£]?\s*[-−]?\s*"
                          r"\d{1,9}(?:,\d{3})*(?:\.\d{1,2})?\s*(?:元|人民币|积分|金币|美元|USD|件|折)?", re.I)
_DATE_LINE = re.compile(r"(?:(?:交易|付款|支付|下单|创建|订单)(?:日期|时间)\s*[: ]*)?"
                        r"20\d{2}[-年/.]\d{1,2}[-月/.]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?")
_MARKER = re.compile(rf"{_MONEY}|支付成功|付款成功|交易成功|账单详情|订单详情|订单明细|商品详情|交易状态|交易类型|交易方向|"
                     r"退款|收款成功|到账|待付款|未支付|已取消|交易关闭|支付失败|收入|支出|外币|人民币|积分|优惠|满减|抵扣")
_REFERENCE = re.compile(r"\[(?:ORD|INV)_\d+\]", re.I)
_HIDDEN = "[已省略]"
_CONTACT = re.compile(
    r"(?P<name>收[件货]人(?:姓名)?|签收人|联系人|姓名)|"
    r"(?P<address>(?:收货|收件|寄送|配送|所在)?(?:详细)?(?:地址|住址)|配送至|寄送至|收[货件]信息)|"
    r"(?P<phone>联系(?:手机|电话)|手机(?:号码?)?|电话号码?|电话|联系方式)")
_CONTACT_WORDS = {"先生", "女士", "本人", "默认", "未知", "保密", "复制", "电话", "手机", "号码", "信息", "姓名", "地址"}
_ADDRESS_PART = re.compile(r"[\u3400-\u9fffA-Za-z0-9-]+?(?:特别行政区|街道|园区|小区|公寓|花园|大厦|"
                           r"省|市|县|区|镇|乡|村|街|路|巷|弄|号|苑|庭|馆|座|栋|幢|单元|楼|室|门|$)")


def _remember_contact(values, kind, value):
    if kind == "name":
        parts = re.findall(r"[\u3400-\u9fff·]+|[A-Za-z][A-Za-z .'-]*", next(_lines(value), ""))
        for part in parts:
            name = re.sub(r"(?:先生|女士|复制)$", "", part.strip())
            if len(name) >= 2 and name not in _CONTACT_WORDS:
                values.add(name)
    elif kind == "address":
        # Keep both the OCR fragments and the joined Han spelling used on the wire.
        parts = re.findall(r"[\u3400-\u9fffA-Za-z0-9-]+", value + "\n" + next(_lines(value), ""))
        for part in parts:
            for fragment in [part, *_ADDRESS_PART.findall(part)]:
                if len(fragment) >= 2 and fragment not in _CONTACT_WORDS:
                    values.add(fragment)


def _shipping_values(text, *, ends_contact=None):
    """Keep field boundaries even when OCR places several contact labels in one row."""
    values = set()
    continuation = None
    for raw in text.splitlines():
        line = normalize("NFKC", raw).strip()
        if not line:
            continue
        fields = list(_CONTACT.finditer(line))
        if not fields:
            compact = next(_lines(line))
            fields = list(_CONTACT.finditer(compact))
            if fields:
                line = compact
            elif (_SEMANTIC.match(compact) or _LABEL.search(compact) or _MARKER.match(compact)
                  or _DATE_LINE.fullmatch(compact) or (ends_contact and ends_contact(compact))):
                continuation = None
        if fields:
            has_name = any(label.lastgroup == "name" for label in fields)
            for i, label in enumerate(fields):
                value = line[label.end():fields[i+1].start() if i+1 < len(fields) else len(line)]
                kind = label.lastgroup
                # A shared "收货人 / 手机" heading can put the name after the phone label.
                _remember_contact(values, "name" if kind == "phone" and has_name else kind, value)
            if any(label.lastgroup == "address" for label in fields):
                continuation = "address"
            elif has_name:
                continuation = "name"
        elif continuation in ("address", "name"):
            _remember_contact(values, continuation, line)
            if continuation == "name":
                continuation = None
    return values


@dataclass(repr=False)
class RedactedText:
    text: str
    originals: tuple[str, ...] = field(repr=False)
    visible: dict[str, str] = field(repr=False)
    placeholders: dict[str, str] = field(repr=False)
    order_fields: dict[str, set[str]] = field(default_factory=dict, repr=False)


def redact(text: str, max_input_chars: int = 4000) -> RedactedText:
    if type(text) is not str:
        raise TypeError("只接受本地 OCR 文本")
    if len(text) > 128000 or any(len(row) > 4096 for row in text.splitlines()):
        return RedactedText("", (), {}, {})
    lines = tuple(_lines(text))
    aliases, originals, visible = {}, {}, {}
    counters = {"ORD": 0, "INV": 0}
    pending = None
    private_continuation = None
    projected = []
    private_values = _shipping_values(text)

    order_fields = {}
    def alias(kind, value, label):
        key = (kind, value)
        if key not in aliases:
            counters[kind] += 1
            aliases[key] = f"[{kind}_{counters[kind]}]"
            originals[aliases[key]] = value
        if kind == "ORD":
            name = "payment_no" if re.fullmatch(PAYMENT_LABEL, label) else "order_no"
            order_fields.setdefault(aliases[key], set()).add(name)
        return aliases[key]

    for index, line in enumerate(lines, 1):
        labels = list(_LABEL.finditer(line))
        kind, id_label = pending or (None, "")
        pending = None
        # Never trust placeholders already printed on a receipt. Only this pass can mint one.
        if labels:
            parts = []
            for i, label in enumerate(labels):
                kind = "INV" if re.fullmatch(_INVOICE, label[1], re.I) else "ORD"
                tail = line[label.end():labels[i+1].start() if i+1 < len(labels) else len(line)].strip()
                parts.append(label[1])
                token = _ID.match(re.sub(r"(?<=\d) +(?=\d)", "", tail))
                if token and (kind == "ORD" or re.fullmatch(r"\d{20}", token[0])):
                    parts.append(alias(kind, token[0], label[1]))
                elif not tail and i == len(labels)-1:
                    pending = kind, label[1]
            safe = " ".join(parts)
            private_continuation = None
        elif (kind and _ID.fullmatch(line.replace(" ", "")) and (kind == "ORD" or re.fullmatch(r"\d{20}", line.replace(" ", "")))) or re.fullmatch(r"\d{20}", line):
            safe = alias(kind or "INV", line.replace(" ", ""), id_label)
            private_continuation = None
        else:
            private = next((name for name, pattern in _PRIVATE if pattern.search(line)), None)
            if private:
                private_continuation = private
                safe = f"[{private}已脱敏]"
            elif private_continuation and _CURRENCY_ONLY.fullmatch(line):
                safe = f"[{private_continuation}已脱敏]"
            elif _BINARY.search(line) or _REFERENCE.search(line) or _NUMBER.search(line):
                safe = _HIDDEN
            elif _SEMANTIC.match(line) or (not private_continuation and _BUSINESS.fullmatch(line)):
                # Only a short labeled product/business value may pass as free text.
                safe = line if (len(line) <= 100 and not re.search(r"[\\/@\[\]{}=]|\d{4,}|[A-Za-z0-9_-]{16,}", line)) else _HIDDEN
                private_continuation = None
            elif _AMOUNT_LINE.fullmatch(line) or _DATE_LINE.fullmatch(line):
                if private_continuation and not (re.match(_MONEY, line) or _DATE_LINE.fullmatch(line)):
                    safe = f"[{private_continuation}已脱敏]"
                elif not (_MARKER.match(line) or _DATE_LINE.fullmatch(line)) and not any(
                    _MARKER.search(context) for context in lines[max(0, index-4):index-1]
                ):
                    safe = _HIDDEN
                else:
                    safe = line
                    private_continuation = None
            else:
                markers = _MARKER.findall(line)
                safe = " ".join(markers) if markers else _HIDDEN
                if markers:
                    private_continuation = None
        projected.append(safe)
    # Identifiers can recur before their labeled occurrence (e.g. in a product
    # description). Strip repeats before enforcing the outbound character limit.
    private_values.update(originals.values())
    hidden = re.compile("|".join(map(re.escape, sorted(private_values, key=len, reverse=True))), re.I) if private_values else None
    numbered = []
    size = 0
    for index, safe in enumerate(projected, 1):
        if hidden and hidden.search(safe):
            safe = _HIDDEN
        row = f"L{index}: {safe}"
        if size + len(row) + bool(numbered) > max_input_chars:
            break
        size += len(row) + bool(numbered)
        numbered.append(row)
        visible[f"L{index}"] = safe
    outbound = "\n".join(numbered)
    referenced = set(_REFERENCE.findall(outbound))
    return RedactedText(outbound, lines, visible, {k: v for k, v in originals.items() if k in referenced},
                        {k: v for k, v in order_fields.items() if k in referenced})
