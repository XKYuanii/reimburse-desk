import pytest

from backend.core.models import SourceFile
from backend.core.parsers.screenshot_parser import parse_screenshot
from backend.core.parsers.pdf_parser import parse_text
from backend.core.parsers.xml_parser import parse_xml


def test_cart_settlement_requires_its_own_total_and_currency_evidence():
    cart = "交易成功\n订单信息\n查看物流\n实付价 ¥ 18 65 价格明细\n"
    def read(total):
        r = parse_screenshot(cart + total)
        assert r.role == "detail"
        return r.paid_amount_cents
    assert read("实付款 优惠解析 共减 ¥ 4 ¥ 32 明细") == 3200
    assert read("实付款 ¥ 32 明细") == 3200
    assert read("实付款 共减 ¥ 4 *18.65 明细") == 1865
    assert read("实付款 共减 ¥ 4 *19.65 明细") is None
    assert read("实付款 ¥ 32 明细\n付款金额 ¥34") is None
    for suffix in ("退款成功", "单位：积分", "币种 USD"):
        assert read("实付款 ¥ 32 明细\n"+suffix) is None
    assert read("") is None


def test_bill_product_card_and_typed_timestamps():
    text = ("账单详情\n-18.65\n支付时间 2025-02-06 08:21:34\n创建时间 2025-02-06 08:21\n"
            "收款商户 全称：合成商店\n交易详情\n3\n便携测试支架\n账单管理\n其他说明")
    r = parse_screenshot(text)
    assert (r.role,r.paid_amount_cents,r.item_title,r.order_no,r.merchant) == ("payment",1865,"便携测试支架",None,"合成商店")
    assert (r.paid_at,r.paid_at_precision) == ("2025-02-06T08:21:34","second")
    assert (r.ordered_at,r.ordered_at_precision,str(r.event_date)) == ("2025-02-06T08:21","minute","2025-02-06")
    assert parse_screenshot(text.replace("便携测试支架","账单管理\n私有栏目")).item_title is None


def test_delivery_cart_uses_only_adjacent_boxes_for_final_price():
    from backend.infra.ocr import LocalOCR
    def read(x):
        boxes = f"0\t0\t45\t20\t实付款\n100\t0\t10\t20\t¥\n115\t0\t21\t20\t24\n{x}\t0\t11\t20\t6"
        return parse_screenshot("订单已完成\n商品费用\n合成超市 (测试店)\n折叠式显示器 实付¥18.6\n"
                                "规格:小号\n打包费¥1\n" + LocalOCR._rows(boxes) + "\n.")
    r = read(141)
    assert (r.role,r.amount_cents,r.event_date,r.item_title) == ("detail",2460,None,"折叠式显示器")
    assert r.merchant.startswith("合成超市")
    assert read(200).amount_cents is None


def test_multi_order_history_is_supporting_evidence_only():
    r = parse_screenshot("充值账单\n支付方式 创建时间\n充值 ¥16 2025-02-04 08:15\n充值 ¥16 2025-02-05 09:18")
    assert r.role == "detail" and r.amount_cents is r.paid_amount_cents is r.event_date is None
    assert [f["value"]["amount_cents"] for f in r.extracted_facts if f["field"]=="statement_row"] == [1600,1600]


@pytest.mark.parametrize("heading, paid, role", [
    ("微信支付\n账单详情", "-69.90", "payment"),
    ("支付宝\n付款成功", "付款金额：￥69.90", "payment"),
    ("淘宝\n订单详情", "实付款 69.90", "detail"),
    ("京东\n订单详情", "实付：69.90", "detail"),
    ("滴滴出行\n支付成功", "支付金额：69.90", "payment"),
])
def test_price_evidence(heading, paid, role):
    text = f"""{heading}
{paid}
余额 9000.01
商品总价 70.00
划线价 99.99
优惠 -0.10
满减广告 满100减30
收款方：样例商店
商品名称：测试螺钉
支付时间：2025年 2 月 03 日
订单编号：00001234567890
联系手机：19900000000"""
    result = parse_screenshot(text)
    assert (result.role, result.amount_cents, result.paid_amount_cents) == (role, 6990, 6990)
    assert (result.list_amount_cents, result.discount_amount_cents) == (7000, 10)
    assert (result.order_no, str(result.event_date)) == ("00001234567890", "2025-02-03")
    assert (result.item_title, result.merchant) == ("测试螺钉", "样例商店")
    assert all(f["snippet"] and f["source"] == "screenshot" for f in result.extracted_facts)
    assert next(f for f in result.extracted_facts if f["field"] == "paid_amount_cents")["value"] == 6990


@pytest.mark.parametrize("tail", [
    "余额\n-69.90\n优惠\n-5.00", "划线价 80.00\n联系手机 19900000000",
    "实付 69.900", "实付 69.90\n实付 68.00",
])
def test_unproved_payment_stays_pending(tail):
    result = parse_screenshot("账单详情\n" + tail)
    assert result.role == "payment" and result.paid_amount_cents is None


def test_invoice_fields_survive_xml_and_pdf_layout(xml, number):
    raw = xml().replace(b"</Header>", "<SellerName>示例销方</SellerName><ItemName>*金属制品*弹簧</ItemName><Remark>见订单详情</Remark></Header>".encode())
    text = f"电子发票\n发票号码：{number}\n销售方名称：示例销方\n*金属制品*弹簧\n价税合计 ￥70.00\n备注：见订单详情"
    for result in (parse_xml(raw), parse_text(text)):
        assert result.invoice.amount_cents == 7000
        assert (result.item_title, result.merchant, result.remarks) == ("弹簧", "示例销方", "见订单详情")


@pytest.mark.parametrize("entry", [
    "退款成功\n88.00", "收款成功\n-8.00", "支付失败\n支付金额8.00", "支付金额 12.00 美元",
    "支付金额 EUR12.00", "支付金额 17.00港币", "支付金额 1200积分", "支付金额 1234金币",
    "支付金额 12件", "立减\n8.00", "支付金额 12.00\n-11.00",
])
def test_unconfirmed_transaction_evidence(entry):
    result = parse_screenshot("付款成功\n" + entry)
    assert result.paid_amount_cents is None
    assert any(f["field"] == "payment_exception" for f in result.extracted_facts)


def test_layout_limit_and_multi_page_debits():
    from backend.core.parsers.pdf_parser import parse_pdf_pages
    assert parse_screenshot(" " * 5000 + "支付成功").status == "limited"
    result = parse_pdf_pages(["账单详情\n-8.00", "账单详情\n-9.00"])
    assert result.paid_amount_cents is None and result.amount_cents is None
    assert {f["page"] for f in result.extracted_facts if f["field"] == "paid_amount_cents"} == {1, 2}


@pytest.mark.parametrize("heading", ["微信支付\n账单详情", "支付宝\n付款成功"])
def test_outgoing_bill_with_recipient_fields_and_refund_actions(heading):
    ui = ("收款机构 收款人 收款账户 收款账号 收款方 收款单位 收款商户 收款码\n"
          "当前状态：对方已收款\n商户收款\n申请退款 退款售后 退换退款 极速退款 无理由退货退款\n"
          "退款说明 退款记录 投诉退款\n商户名称：CAD\n商品名称：audio CADtools")
    result = parse_screenshot(f"{heading}\n-28.60\n{ui}")
    assert (result.role, result.paid_amount_cents) == ("payment", 2860)
    assert not any(f["field"] == "payment_exception" for f in result.extracted_facts)


@pytest.mark.parametrize("layout", [
    "实付款（含运费：¥3.00）\n¥28.60",
    "实付款\n（共 2 件商品）\n28.60元",
    "实付款（优惠后） ¥\n28.60",
    "实付款说明见第2页\n实付款：CNY 28.60",
])
def test_order_qualifiers_bind_only_to_the_paid_value(layout):
    result = parse_screenshot("订单详情\n商品总价 32.00\n" + layout + "\n申请退款")
    assert (result.role, result.paid_amount_cents, result.list_amount_cents) == ("detail", 2860, 3200)


@pytest.mark.parametrize("status", [
    "退款成功88.00", "交易状态：已全额退款", "当前状态\n退款", "退款金额:8.00",
    "收款成功", "二维码收款", "收到转账", "转入", "提现", "收入", "待付款", "支付失败",
    "支付金额 12.00美元", "币种 CAD", "支付金额12USD", "支付金额 eur12.00",
    "实付款\n1200积分", "实付款（共2件）\n1200\n京豆",
])
def test_ui_actions_do_not_mask_negative_evidence(status):
    result = parse_screenshot("付款成功\n-28.60\n申请退款\n" + status)
    assert result.paid_amount_cents is None
    assert any(f["field"] == "payment_exception" for f in result.extracted_facts)


@pytest.mark.parametrize("layout", [
    "实付款（共2件）\n立减8.00", "实付款\n商品总价\n88.00", "实付款（含运费） ¥28 60",
])
def test_order_qualifier_cannot_promote_discount_list_or_broken_digits(layout):
    assert parse_screenshot("订单详情\n" + layout).paid_amount_cents is None


@pytest.mark.parametrize("text, exception", [
    ("付款成功\n立减\n¥\n8.00", "只有优惠信息或缺少实付凭据"),
    ("付款成功\n优惠\n-\n8.00", "只有优惠信息或缺少实付凭据"),
    ("付款成功\n支付金额 100\n单位：积分", "金额单位非货币"),
    ("付款成功\n支付金额 100\n单位：\n积分", "金额单位非货币"),
    ("付款成功\n100.00\n单位 金币", "金额单位非货币"),
    ("账单详情\n-28.60\n当前状态：已退\n款", "交易方向或状态不符合已支付支出"),
    ("账单详情\n-28.60\n当前状态：\n已退\n款", "交易方向或状态不符合已支付支出"),
    ("账单详情\n-28.60\n交易类型：退\n款", "交易方向或状态不符合已支付支出"),
    ("账单详情\n-28.60\n商户名称\n币种 CAD", "非人民币交易"),
    ("账单详情\n商户名称\n支付金额 12 CAD", "非人民币交易"),
])
def test_wrapped_payment_exceptions(text, exception):
    result = parse_screenshot(text)
    assert result.paid_amount_cents is None
    assert exception in [f["value"] for f in result.extracted_facts if f["field"] == "payment_exception"]


def test_order_fields_with_payment_amount_are_detail():
    result = parse_screenshot("订单编号：12345678\n商品名称：弹簧\n下单时间：2026-11-25\n支付金额 8.00")
    assert (result.role, result.amount_cents) == ("detail", 800)


def test_product_detail_with_success_banner_is_not_payment_evidence():
    result = parse_screenshot("商品明细\n交易成功\n实付金额 28.60")
    source = SourceFile(**result.model_dump(), sha256="1" * 64, original_name="订单.png", format="png")
    assert (source.role, source.amount_cents, source.valid_paid_amount) == ("detail", 2860, None)


@pytest.mark.parametrize("label, field", [("商户名称", "merchant"), ("商品名称：", "item_title")])
def test_wrapped_english_name_and_refund_button(label, field):
    result = parse_screenshot(f"账单详情\n-28.60\n{label}\nCAD\n当前状态：已支付\n申请退\n款")
    assert result.paid_amount_cents == 2860 and getattr(result, field) == "CAD"


@pytest.mark.parametrize("field", [
    "商品 不锈钢\n保温杯", "商 品：\n不锈钢保温杯", "商品\n不锈钢\n保温杯",
    *(label + "：不锈钢保温杯" for label in ("购买项目", "服务名称", "消费内容", "交易说明", "订单商品")),
])
def test_bill_product_label_and_single_safe_continuation(field):
    result = parse_screenshot(f"账单详情\n-28.60\n{field}\n支付时间 2026-01-23")
    assert (result.item_title, result.paid_amount_cents) == ("不锈钢保温杯", 2860)


@pytest.mark.parametrize("tail", ["99.00元", "人民币 99.00", "2件", "×1", "支付方式\n零钱", "申请售后",
                                  "税额 2.10", "税率 13%", "不含税金额\n20.00"])
def test_bill_wrap_stops_before_amounts_counts_and_fields(tail):
    assert parse_screenshot("账单详情\n商品：硒鼓\n" + tail).item_title == "硒鼓"


def test_bare_product_label_requires_a_boundary_and_excludes_summary_labels():
    for field in ("总价", "总额", "金额", "合计", "详情", "明细", "评价"):
        assert parse_screenshot(f"微信支付\n商品 {field}\n示例纸张").item_title is None
    assert parse_screenshot("账单详情\n商品展示架").item_title is None


@pytest.mark.parametrize("platform,rows,title", [
    ("淘宝", "云岚优选\n【天猫】棉质文件袋 ￥19.80 ×1", "棉质文件袋"),
    ("京东", "青禾集采\n京东 自营 USB 扩展坞\n规格：四口\n¥49.90", "USB 扩展坞"),
    ("拼多多", "山海集\n百亿补贴 品牌 桌面收纳盒\n颜色分类：白色\n7天无理由\nx2", "桌面收纳盒"),
    ("美团", "菌菇鸡肉饭\n共1件", "菌菇鸡肉饭"),
    ("天猫", "天猫精灵音箱 ¥89.00", "天猫精灵音箱"),
])
def test_order_line_price_or_quantity_independent_of_shop(platform, rows, title):
    result = parse_screenshot(f"{platform}\n订单详情\n{rows}\n申请售后")
    assert (result.role, result.item_title, result.paid_amount_cents) == ("detail", title, None)


@pytest.mark.parametrize("shop", ["云岚官方店", "云岚工厂店", "云岚五金 >", "云岚商行〉", "云岚电子›"])
def test_shop_anchor_with_no_price_and_safe_item_evidence(shop):
    result = parse_screenshot(f"订单详情\n{shop}\n运费险\n精密螺丝套装\n收货人：合成甲")
    fact, = (f for f in result.extracted_facts if f["field"] == "item_title")
    assert result.item_title == fact["snippet"] == fact["value"] == "精密螺丝套装"


@pytest.mark.parametrize("noise", [
    "7天无理由退换货", "7 天无理由", "假一赔四 先用后付", "极速退款", "加入购物车", "再次购买",
    "申请售后 开发票", "已签收 待收货 查看物流", "套餐：标准", "尺码：默认", "2026年1月23日",
    "银行卡尾号 5678", "余额 31.80", "收货地址：示例市示范路8号", "刘某 138****2468",
    "收件人\n欧阳合成", "欧阳合成\n139-0000-2468", "订单编号\nTEST012345",
])
def test_private_and_ui_rows_never_supply_order_title_or_bill_continuation(noise):
    order = parse_screenshot(f"订单详情\n云岚官方店\n{noise}\n¥28.60 ×1")
    bill = parse_screenshot(f"付款成功\n商品：纸张\n{noise}\n¥28.60")
    assert order.item_title is None
    assert bill.item_title == "纸张"


def test_repeated_private_values_are_rejected_even_under_an_explicit_label():
    for value, private_field in (("欧阳合成", "收货人"), ("合成苑", "收货地址"), ("TEST012345", "商户单号")):
        result = parse_screenshot(f"交易成功\n购买项目：{value}定制\n{private_field}：{value}")
        assert result.item_title is None
        assert all(f["field"] != "item_title" for f in result.extracted_facts)


@pytest.mark.parametrize("rows,title", [
    ("API 开放平台\n账户充值成功", "API充值"),
    ("软件订阅成功", "软件订阅"), ("会员续费成功", "会员续费"),
    *((provider + "\n行程已完成", "网约车行程") for provider in ("滴滴", "曹操", "高德", "美团")),
    ("美团外卖\n已完成", None), ("美团打车\n消费内容：机场接送服务", "机场接送服务"),
])
def test_service_fallback_requires_evidence_and_yields_to_specific_title(rows, title):
    assert parse_screenshot("支付成功\n" + rows).item_title == title


@pytest.mark.parametrize("rows,title", [
    ("淘宝\n待收货\n中性笔\n×1", "中性笔"), ("高德打车\n行程已完成", "网约车行程"),
    ("API充值成功", "API充值"), ("美团\n商品推荐\n菌菇鸡肉饭\n¥18.00", None),
])
def test_transaction_headers_without_bill_detail_heading(rows, title):
    result = parse_screenshot(rows)
    assert (result.item_title, result.paid_amount_cents) == (title, None)


def test_order_section_below_payment_header_and_above_recommendations():
    header = "交易成功\n-18.00\n订单信息\n查看物流\n"
    ads = "猜你喜欢\n美团打车\n推荐收纳架 ¥10.00 ×1"
    bought = parse_screenshot(header + "金属笔筒 ¥18.00 ×1\n" + ads)
    assert (bought.role, bought.paid_amount_cents, bought.item_title) == ("payment", 1800, "金属笔筒")
    assert parse_screenshot(header + ads).item_title is None


@pytest.mark.parametrize("label", ["支付宝交易号", "微信交易单号", "支付单号", "支付流水号"])
def test_business_order_and_channel_payment_are_separate(label):
    result = parse_screenshot(f"账单详情\n实付 8.00\n{label}：PAY0001\n商户订单号：ORD0001")
    assert (result.order_no, result.payment_no) == ("ORD0001", "PAY0001")
    assert {(f["field"], f["value"]) for f in result.extracted_facts if f["field"].endswith("_no")} == {
        ("order_no", "ORD0001"), ("payment_no", "PAY0001")}
