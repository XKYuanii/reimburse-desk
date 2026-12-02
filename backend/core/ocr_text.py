"""Common OCR line normalization and debit labels for parsing and redaction."""
import re
from unicodedata import normalize


_PAID = r"实付款(?:金额)?|实付(?:款|金额)?|实际支付(?:金额)?|付款金额|支付金额"
_DEBIT = r"(?:本次扣款|实际扣款)(?:金额)?|已付金额|支出金额|扣款金额"
_PUNCT = frozenset(".:年月日/¥-")
_CURRENCY_ONLY = re.compile(r"(?:币种|(?:金额)?单位)?[: (]*(?:(?:人民币|CNY|RMB|¥|元)[() /]*)+", re.I)


def _lines(text):
    def han(c):
        return "\u3400" <= c <= "\u9fff"
    for raw in text.splitlines():
        line = normalize("NFKC", raw)
        chars = []
        space = False
        for c in line:
            if c.isspace():
                space = True
                continue
            if space and chars:
                last = chars[-1]
                if last not in _PUNCT and c not in _PUNCT and not (han(last) and han(c)):
                    chars.append(" ")
            chars.append(c)
            space = False
        if chars:
            yield re.sub(r"(?<!\d)(20\d{2})\s*[一—–−-]\s*(\d{1,2})\s*[一—–−-]\s*(\d{1,2})(?!\d)",
                         r"\1-\2-\3", "".join(chars))
