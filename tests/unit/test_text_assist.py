from contextlib import nullcontext
import json

import pytest

from backend.core.models import SourceFile
from backend.core.parsers.screenshot_parser import parse_screenshot
from backend.core.redactor import redact
from backend.core.text_assist import apply_selection, validate_selection
from backend.infra.db import Database
from backend.infra.ocr.text_llm import TextAssistant
from backend.infra.settings import TextLLMSettings


def local():
    return SourceFile(sha256="0" * 64, original_name="synthetic.png", format="png", role="payment", status="parsed")


def test_private_lines_aliases_and_safe_payload(tmp_path):
    secrets = ("8123.45", "6222 0100 0200 3456", "7890", "138-0012-3456", "11010119900101001X",
               "person@example.test", "合成甲", "合成市示范路88号", "西侧三楼", "QA001B", "87432109876543210987")
    raw = "\n".join(("账单详情", "商品名称:QA001B", "余额", secrets[0], "银行卡 " + secrets[1],
                     "支付方式:银行卡尾号" + secrets[2], secrets[3], secrets[4], secrets[5],
                     "收货人", secrets[6], "详细地址:" + secrets[7], secrets[8],
                     "订单编号:QA001B", "交易单号", "QA001B", "商户单号:QA002C",
                     "发票号码:" + secrets[10], "[ORD_88]", "商品名称:data:image/png;base64,iVBORw0KGgo=",
                     "image_url", "本次扣款:16.20"))
    doc = redact(raw)
    assert doc.placeholders == {"[ORD_1]": "QA001B", "[ORD_2]": "QA002C", "[INV_1]": secrets[10]}
    assert doc.text.count("[ORD_1]") == 2 and "[ORD_88]" not in doc.text
    assert all(s not in doc.text for s in secrets)
    assert all(x in doc.text for x in ("[余额已脱敏]", "[卡号已脱敏]", "[姓名已脱敏]", "[地址已脱敏]"))
    limited = redact(raw, 60)
    assert len(limited.text) <= 60 and doc.text.startswith(limited.text) and not limited.placeholders

    def inspect(request, timeout):
        payload = json.loads(request.data)
        assert payload["response_format"] == {"type": "json_object"}
        assert all(type(m["content"]) is str for m in payload["messages"])
        content = payload["messages"][1]["content"]
        assert content == doc.text and all(s not in content for s in ("image_url", "base64", "iVBOR", *secrets))
        return b'{"choices":[{"message":{"content":"{\\"order_placeholder\\":\\"[ORD_2]\\"}"}}]}'

    db = Database(tmp_path / "synthetic.sqlite")
    db.initialize()
    assistant = TextAssistant(db, inspect)
    config = TextLLMSettings(enabled=True, base_url="https://text.example.com", model="synthetic-text")
    result, error = assistant.enhance(local(), raw, config, nullcontext)
    assert error is None and result.order_no == "QA002C"
    for binary in (b"\x89PNG\r\n", [{"type": "image_url"}]):
        with pytest.raises(TypeError):
            assistant.enhance(local(), binary, config, nullcontext)
    assert assistant.usage()["calls"] == 1


def test_exact_line_evidence_and_invented_fields():
    doc = redact("账单详情\n本次扣款:16.20\n原价:19.00\n支付日期:2026-01-23\n商户单号:QA001B\n品名:试验纸")
    choice = dict(paid_line_id="L2", list_line_id="L3", date_line_id="L4", order_placeholder="[ORD_1]",
                  merchant=None, item_title="试验纸", role="payment", category="general", is_non_expense=False)
    result = apply_selection(local(), doc, validate_selection(choice, doc))
    assert (result.valid_paid_amount, result.list_amount_cents, str(result.event_date), result.order_no,
            result.item_title) == (1620, 1900, "2026-01-23", "QA001B", "试验纸")
    for fake in ({"amount": "9999.00"}, {"paid_amount_cents": 999900}, {"paid_line_id": "L200"},
                 {"order_placeholder": "[ORD_2]"}, {"merchant": "臆造的商户"}, {"is_non_expense": "false"}):
        with pytest.raises(ValueError):
            validate_selection(choice | fake, doc)
    for fake in ({"paid_line_id": "L3"}, {"is_non_expense": True}):
        assert apply_selection(local(), doc, validate_selection(choice | fake, doc)).paid_amount_cents is None


@pytest.mark.parametrize("body,ref", [
    ("退款成功\n本次扣款:11.00", "L3"), ("收款成功\n本次扣款:11.00", "L3"),
    ("本次扣款:11.00\n币种 USD", "L2"), ("本次扣款:11.00\n单位:\n积分", "L2"),
    ("立减\n¥\n11.00", "L4"), ("原价 11.00", "L2"), ("支付金额 12.00\n本次扣款:11.00", "L3"),
    ("本次扣款:11.00\n当前状态:\n已退\n款", "L2"), ("余额\n11.00", "L3"),
    ("本次扣款:11.00\n支付金额 11金币", "L2"),
])
def test_money_checks_include_untransmitted_context(body, ref):
    raw = "付款成功\n" + body
    doc = redact(raw)
    # A matching cache entry for a prefix cannot hide later transaction exceptions.
    prefix = "\n".join(doc.text.splitlines()[:int(ref[1:])])
    doc = redact(raw, len(prefix))
    selection = validate_selection({"paid_line_id": ref}, doc)
    assert apply_selection(local(), doc, selection).paid_amount_cents is None


def test_balance_continuations_and_repeated_shipping_values_in_outbound_lines():
    raw = "\n".join(("付款成功", "品名:林青定制印章", "商品名称:百合苑题字", "品名:北侧长廊题字",
                     "商品名称:合成试验纸", "收货人:林青 手机号:13800001234 收货地址:百合苑",
                     "北侧长廊", "收件人/联系电话:顾舟 13900005678", "商品名称:顾舟定制文具",
                     "地址:百合苑/湖畔小筑 电话:13800001234", "品名:湖畔小筑纪念牌", "订单号:QA0007"))
    for currency in ("人民币", "CNY", "RMB", "¥", "￥", "单位：元"):
        doc = redact(raw + "\n账户余额\n" + currency + "\n87.65\n实付款:9.30")
        assert not any(value in doc.text for value in ("87.65", "林青", "百合苑", "北侧长廊", "顾舟", "湖畔小筑", "13800001234"))
        assert doc.visible["L5"] == "商品名称:合成试验纸" and doc.visible["L16"] == "实付款:9.30"
        assert doc.placeholders == {"[ORD_1]": "QA0007"}
    # Contact labels beyond the outbound limit must still scrub earlier product names.
    prefix = "L1: 付款成功\nL2: [已省略]\nL3: [已省略]\nL4: [已省略]"
    assert redact(raw, len(prefix)).text == prefix
    split = redact("收货人 / 手机号\n苏禾 13800001234\n收货地址 / 联系电话\n松 影 堂\n品名:苏禾定制\n品名:松影堂题字")
    assert all(value not in split.text for value in ("苏禾", "13800001234", "松影堂"))


@pytest.mark.parametrize("first,second", [
    ("本次扣款", "实际扣款"), ("实际扣款", "本次扣款"), ("扣款金额", "已付金额"),
    ("付款金额", "支出金额"), ("实付", "支付金额"),
])
def test_conflicting_full_document_debits_invalidate_a_previously_selected_amount(first, second):
    prefix = f"账单详情\n{first}:12.34"
    raw = prefix + f"\n{second}\n人民币\n56.78"
    doc = redact(raw, len(redact(prefix).text))
    assert doc.text == redact(prefix).text
    assert parse_screenshot(raw).paid_amount_cents is None
    # A previous OCR read may still carry the first value. The selected prefix
    # and an old paid fact cannot overrule competing evidence later on the page.
    old = local().model_copy(update={"amount_cents": 1234, "paid_amount_cents": 1234, "extracted_facts": [
        dict(field="paid_amount_cents", value=1234, source="screenshot")]})
    result = apply_selection(old, doc, validate_selection({"paid_line_id": "L2"}, doc))
    assert result.amount_cents is None and result.paid_amount_cents is None
    assert "支付金额证据冲突" in result.payment_exceptions
    assert not any(f["field"] == "paid_amount_cents" for f in result.extracted_facts)
    same = redact(raw.replace("56.78", "12.34"))
    assert apply_selection(local(), same, validate_selection({"paid_line_id": "L2"}, same)).valid_paid_amount == 1234


@pytest.mark.parametrize("blocking,reason", [
    *((word, "交易方向或状态不符合已支付支出") for word in ("已全额退回", "已退回", "全额退回", "原路退回")),
    *(("币种 " + currency, "非人民币交易") for currency in ("TWD", "新台币", "台币", "MOP", "澳门币")),
    ("单位：点", "金额单位非货币"), ("单位：\n点", "金额单位非货币"),
])
def test_local_and_assisted_reads_reject_refunds_currencies_and_points(blocking, reason):
    prefix = "账单详情\n实付:12.34"
    raw = prefix + "\n商品名称:合成纸张\n" + blocking
    parsed = parse_screenshot(raw)
    assert parsed.paid_amount_cents is None and reason in {f["value"] for f in parsed.extracted_facts}
    doc = redact(raw, len(redact(prefix).text))
    result = apply_selection(local(), doc, validate_selection({"paid_line_id": "L2"}, doc))
    assert result.paid_amount_cents is None and reason in result.payment_exceptions
