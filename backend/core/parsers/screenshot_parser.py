"""Local Chinese receipt and order fields, with the evidence for each extraction."""
import re

from ..models import ORDER_LABEL, PAYMENT_LABEL, ParseResult, parse_cents, read_date
from ..ocr_text import _CURRENCY_ONLY, _DEBIT, _PAID, _lines
from ..redactor import _PRIVATE, _shipping_values

_PAYMENT = r"账单详情|全部账单|付款成功|支付成功|交易成功|支付凭证|支付记录|付款记录|微信支付|支付宝账单|交易单号|支付单号"
_DETAIL = r"订单详情|订单明细|商品详情|商品明细|订单编号|订单号|实付款|商品总价|订单信息|再次购买|申请售后"
# These additional debit labels participate in conflict detection on every
# read, but need a citation before they can establish a debit on their own.
_PAID_CANDIDATE = rf"{_PAID}|(?P<debit>{_DEBIT})"
_LIST = r"商品总价|商品总额|商品金额|商品合计|订单原价|原价"
_DISCOUNT = r"优惠合计|共优惠|优惠金额|已优惠|合计优惠|红包抵扣|优惠|红包"
_NUM = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,9})(?:\.[0-9]{1,2})?"
_MONEY = rf"[:\s]*[-−]?\s*[¥￥]?\s*[-−]?\s*({_NUM})(?![0-9.,a-zA-Z]|\s+[0-9])"
_ORDER_TOTAL = re.compile(rf"实付款[: ]*(?:共减[: ]*¥{_NUM} *元? *)?合计[: ]*¥([0-9]{{1,9}}[. ][0-9]{{2}}) *元? *[>›〉]?")
_SETTLEMENT = re.compile(rf"实付款[: ]*(?:(?:优惠解析[^\d¥*]{{0,5}})?共减[: ]*¥{_NUM}(?: \d{{1,2}})? *)?"
                         rf"([¥*]) *({_NUM}) *(?:元 *)?明细[ >›〉]*")
_ITEM_PAID = re.compile(rf"实付价[: ]*¥?({_NUM}(?: \d{{2}})?)(?=$|[^\d.])")
_HISTORY = re.compile(r"充值账单|充值明细|账单明细|账单列表|交易记录列表|充值记录")
_WHEN = re.compile(r"(20\d\d[-年/.]\d{1,2}[-月/.]\d{1,2})(?:日\s*|\s+)([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?!\d)")
_ORDER = ORDER_LABEL + "|" + PAYMENT_LABEL
_DATE = r"支付时间|付款时间|交易时间|下单时间|创建时间|订单时间|支付日期|下单日期"
_MERCHANT = r"收款(?:方|商户|单位)|商户(?:全称|名称)|销售方名称|商家名称|店铺(?:名称|名)"
_ITEM = r"商品(?:名称|说明|标题)|产品名称|项目名称|交易商品|商品信息"


_DIRECTION = re.compile(
    r"退款(?:成功|到账|金额|中|完成|已退回|时间|至)|(?:已|全额|部分|原路|商户)退款|"
    r"(?:已(?:全额)?|全额|原路)退回|收款成功|收到(?:转账|款项)|二维码收款|到账成功|"
    r"转入|返现|提现|红包领取|领取红包|收入|待付款|待支付|未支付|已取消|交易关闭|支付失败|付款失败|处理中|"
    r"(?:交易状态|当前状态|交易类型|交易方向)[: \t]*\n?(?:本笔交易|订单|商家|正在|已|为)*"
    r"(?:退款|收款(?!机构|人|账|方|单位|商户|码))|"
    r"^(?:微信|支付宝)?(?:退款|收款|已收款|到账)(?=$|[: \t]*[¥￥+\-\d])", re.M)
_FOREIGN = re.compile(
    r"美元|美金|欧元|港[元币]|日[元币]|英镑|韩元|澳元|加元|(?:新)?台币|澳门币|外币|[$€£₩]|"
    r"(?<![A-Za-z])(?:USD|EUR|HKD|JPY|GBP|AUD|CAD|KRW|CHF|SGD|THB|TWD|MOP)(?![A-Za-z])", re.I)
_PROMO = re.compile(r"立减|满减|满.{0,8}减|优惠|抵扣|红包|返现|折扣|预计|预估|广告|余额|原价|划线|商品总价|商品总额")
_UNIT = re.compile(r"\d\s*(?:积分|金币|京豆|淘金币|折|天|件|点|枚|个|%)")
_NONCURRENCY = r"积分|金币|京豆|淘金币|折|天|件|点"
_UNIT_LINE = re.compile(rf"(?:单位[:\s]*)?(?:{_NONCURRENCY})")
_DECLARED_UNIT = re.compile(rf"^单位[ :]*\n?(?:{_NONCURRENCY})$", re.M)
_NAME_LABEL = r"(?:商户名称|商家名称|店铺名称|店铺名|商品名称|商品标题|产品名称)"
_NAME_VALUE = r"[A-Za-z][A-Za-z .&'-]*"
_ENGLISH_NAME = re.compile(_NAME_LABEL + r"[: ]+" + _NAME_VALUE)
_REFUND_ACTION = re.compile("|".join(r"\n?".join(action) for action in
                                     ("申请退款", "退款售后", "退换退款", "极速退款", "无理由退货退款", "退款说明", "退款记录", "投诉退款")))
_STATUS = re.compile(r"交易状态|当前状态|交易类型|交易方向")
_OTHER_FIELD = re.compile(rf"^(?:{_MERCHANT}|{_ITEM}|{_ORDER}|{_DATE}|{_PAID}|{_LIST}|支付方式|币种|单位|交易状态|当前状态|交易类型|交易方向)")

# Item-only layout cues. These must not terminate a debit/status continuation.
_TITLE_LABEL = re.compile(rf"^(?:{_ITEM}|购买项目|服务名称|消费内容|交易说明|订单商品|商品(?=:|$))[: ]*")
_BARE_ITEM = re.compile(r"^\s*商\s*品(?=\s|[:：]|$)")
_ITEM_SUMMARY = re.compile(r"^商品(?:费用|总价|总额|金额|合计|详情|明细|评价)")
_SHOP = re.compile(r"进入店铺|(?:旗舰店|自营店|专卖店|专营店|官方店|企业店|工厂店|小店)(?=\s*[>〉›»]|$)|"
                   r"(?:超市|五金|电子|商行|京东自营|天猫)\s*[>〉›»]$")
_PRICE = rf"(?:单价[: ]*¥?\s*|¥\s*){_NUM}\s*元?"
_COUNT = r"(?:(?<![A-Za-z])[×xX]\s*\d{1,4}|共\s*\d{1,4}\s*件(?:商品)?)"
_ITEM_METRIC = re.compile(rf"(?:{_PRICE}(?:\s*{_COUNT})?|{_COUNT}(?:\s*{_PRICE})?)$")
_BADGES = re.compile(r"^(?:[\[【(]?\s*(?:京东自营|天猫(?!精灵|魔盒)|京东|自营|百亿补贴|"
                     r"品牌(?!管理|设计|营销)|淘宝精选|拼多多精选)\s*[\]】)]?\s*[·|丨]?\s*)+")
_PERK = re.compile(r"(?:7|七)\s*天无理由|退[换货]|换货|运费险|假一赔\s*(?:[四十4]|10)|先用后付|极速退款|"
                   r"价保|价格保护|包邮|正品保障|退货包运费")
_SPEC = re.compile(r"^(?:颜色(?:分类)?|规格|型号[: ]|尺寸|尺码|套餐|默认|已选|净含量|版本[: ]|"
                   r"(?:黑|白|红|蓝|绿|灰|粉|金|银)色(?:$|[ ·;,/【(]))")
_TITLE_FIELD = re.compile(
    rf"{_MERCHANT}|{_PAID}|{_DEBIT}|{_LIST}|{_DISCOUNT}|{_DATE}|{_ORDER}|"
    r"订单|账单|交易(?:成功|说明|时间|类型|状态|详情|关闭|对方)|商品(?:详情|明细|评价)|"
    r"支付(?:方式|时间|信息|成功|失败|凭证|机构|类别|状态)|付款|当前状态|账[户号]|银行卡|银行尾号|"
    r"收货|签收|收件|配送|寄送|物流|发货|快递|运费|售后|发票|退款|客服|店铺|"
    r"加入购物车|再次购买|再次下单|确认|去评价|查看|联系商家|投诉|举报|复制|"
    r"优惠|立减|合计|小计|总计|总价|实收|数量|单价|税额|税率|不含税|下单|备注|更多|收单机构|收款|"
    r"交易分类|支付平台|行程详情|(?:充值|订阅|续费|行程|服务)(?:成功|完成|结束)|"
    r"已(?:支付|完成|取消)|待支付|时间|日期|品名[: ]")
_EMPTY_TITLE = re.compile(r"商品|商家|商户(?:消费)?|消费|服务|充值|订阅|会员|付款|"
                          r"(?:微信|支付宝|淘宝|天猫|京东|拼多多|美团)(?:支付|平台|订单|商户)?|"
                          r"详情|明细|评价|成功|进行中|处理中|已结束|返回|首页|分享|删除|零钱通?|余额宝|人民币|CNY|RMB|元", re.I)
_NUMERIC_ROW = re.compile(r"(?:(?:CNY|RMB|人民币|[¥+\-−])\s*)*[\d\s.,]+\s*(?:元|人民币|件|个|份|套|PCS)?", re.I)
_SENSITIVE_TOKEN = re.compile(r"[@*＊•…]|https?://|(?:\d[ -]?){7}|(?:19|20)\d{2}[-./年]|"
                              r"\d{1,2}月\d{1,2}日|\d{1,2}:\d{2}|(?:先生|女士)|"
                              r"(?:市|县|区|镇).{1,16}(?:区|镇|街|路|巷|村|园)|\d+\s*[栋幢楼室]|"
                              r"身份证|持卡人|提货人|收方|户名|结余|住址|收件|尾号|门牌|公寓|大厦")
_PHONE_NUMBER = re.compile(r"(?:\+?86[ -]?)?1[3-9](?:[ *\d-]{8,14})\d")
_RIDE = re.compile(r"(?:滴滴|曹操)出行|(?:高德|美团|滴滴|曹操)打车|网约车|快车|专车|"
                   r"行程(?:费|结束|已完成|详情|单)|打车费|车费")
_FULFILMENT = re.compile(r"待收货|已签收|查看物流|确认收货|申请售后|再次购买|订单已完成")
_CARD_END = re.compile(r"^(?:猜你喜欢|为[你您]推荐|商品推荐|你可能还喜欢|相关推荐|售后(?:详情|信息|记录|进度|服务)|申请售后|再次购买)")
_ORDER_HEADER = re.compile(r"订单详情|商品详情|订单明细|商品明细|订单信息|已购商品")


def _receipt_cents(token):
    try:
        return parse_cents(token.replace(" ", "."))
    except ValueError:
        return None


def _service_title(lines, provider):
    """Return a category only when OCR contains evidence of the purchased service."""
    for i, line in enumerate(lines):
        if re.search(r"广告|推荐|优惠|领券|去充值|充值入口|开通即享|地址|收件人|收货人", line):
            continue
        if action := re.search(r"充值|订阅|续费|会员开通|开通会员", line):
            context = " ".join(lines[max(0, i-2):i+3])
            if api := re.search(r"(?<![A-Za-z])API(?![A-Za-z])|开放平台", context, re.I):
                return "API" + action[0], api[0] + " " + action[0]
            for service in ("会员", "软件"):
                if service in context:
                    title = service + ("开通" if "开通" in action[0] else action[0])
                    return title, service + " " + action[0]
        if provider and (ride := _RIDE.search(line)):
            return "网约车行程", ride[0]
    return None


def _screenshot_item(text, lines, role, facts, merchant, provider):
    # Preserve the boundary in '商品 纸张' before Han whitespace folding.
    # Both projections still have exactly one row per non-empty OCR line.
    rows = []
    for raw, line in zip((r for r in text.splitlines() if r.strip()), lines):
        if _BARE_ITEM.match(raw) and not (_ITEM_SUMMARY.match(line) or _TITLE_LABEL.match(line)):
            line = "商品:" + line[2:].lstrip(": ")
        rows.append(line)

    private = _shipping_values(text, ends_contact=lambda row: _SHOP.search(row) or _TITLE_LABEL.match(row))
    private.update(f["value"] for f in facts if f["field"] in ("order_no", "payment_no"))
    # Shipping cards often print a bare recipient beside or just above a phone.
    for i, row in enumerate(rows):
        if phone := _PHONE_NUMBER.search(row):
            name = row[:phone.start()].strip() or (rows[i-1] if i else "")
            if re.fullmatch(r"[\u3400-\u9fff·]{2,5}|[A-Za-z]+(?: [A-Za-z]+){1,3}", name):
                private.add(name)
    # Recommendations below the order have exactly the same price/quantity
    # typography. Only the purchased section can supply an item or service.
    end = next((i for i, row in enumerate(rows) if _CARD_END.match(row)), len(rows))
    has_footer = end < len(rows)
    fulfilment = any(_FULFILMENT.search(row) for row in rows[:end+1])
    rows = rows[:end]

    def candidate(row, *, labeled=False):
        title = _BADGES.sub("", _ITEM_METRIC.sub("", row)).strip(" ·|丨")
        if not 2 <= len(title) <= 400 or (not labeled and title == merchant):
            return None
        if (_TITLE_FIELD.search(title) or _TITLE_LABEL.match(title) or _SHOP.search(title)
                or _SPEC.match(title) or _PERK.search(title) or _EMPTY_TITLE.fullmatch(title) or _NUMERIC_ROW.fullmatch(title)
                or re.search(r"[:¥>〉›»]", title) or _SENSITIVE_TOKEN.search(row)):
            return None
        # A phone as a product (手机支架) is distinct from a phone number.
        privacy_text = re.sub(r"手机(?=[支壳膜充配])", "", title)
        if any(pattern.search(privacy_text) for _, pattern in _PRIVATE) or any(v in title for v in private):
            return None
        if not re.search(r"[\u3400-\u9fff]|[A-Za-z]{2}", title):
            return None
        if (not labeled and len(title) < 4 and not _ITEM_METRIC.search(row)
                and not re.search(r"纸|笔|螺丝|螺母|电池|胶带|数据线|充电器|耳机|键盘|鼠标|墨盒", title)):
            return None
        return title

    def wrapped(value, index):
        while index + 1 < len(rows) and not _ITEM_METRIC.search(rows[index]):
            following = rows[index+1]
            part = candidate(following, labeled=True)
            if not part or _BADGES.match(following) or part == merchant:
                break
            separator = " " if value[-1].isascii() and value[-1].isalnum() and part[0].isascii() and part[0].isalnum() else ""
            joined = value + separator + part
            if not candidate(joined, labeled=True):
                break
            value = joined
            index += 1
        return value, index

    for i, line in enumerate(rows):
        if role == "detail" and line == "商品费用" and i+2 < len(rows):
            card = re.split(r"实付|[¥￥]|规格[: ]|数量[: ]", rows[i+2], maxsplit=1)[0].strip()
            if title := candidate(card, labeled=True):
                return title, title
        if role == "payment" and (section := re.match(r"^(?:交易详情|订单详情)(?:$|[: ]|查看)", line)):
            inline = _TITLE_LABEL.sub("", line[section.end():].strip())
            if line[section.end()-1:section.end()] == ":" and (title := candidate(inline, labeled=True)):
                return title, title
            for card in rows[i+1:i+5]:
                if _OTHER_FIELD.match(card) or re.search(r"账单管理|推荐|地址|常见问题|更多|订单号|物流|收货|银行卡", card):
                    break
                card = re.split(r"共\s*\d+\s*件|/\s*个|实付|[¥￥]", card)[0].strip()
                if title := candidate(card):
                    return title, title
        if label := _TITLE_LABEL.match(line):
            value = line[label.end():]
            if not value and i + 1 < len(rows):
                i += 1
                value = rows[i]
            value = re.split(r"复制|查看详情|进入店铺|" + _ORDER + "|" + _PAID, value, maxsplit=1)[0]
            if title := candidate(value, labeled=True):
                title, _ = wrapped(title, i)
                return title, label[0].strip(": ") + " " + title

    # Some shopping apps lead with a payment-success header. Fulfilment
    # controls plus an order/shop header identify the item area on that page
    # without changing how its payment evidence is classified or validated.
    if role == "detail" or (fulfilment and any(_SHOP.search(r) or _ORDER_HEADER.search(r) for r in rows)):
        shop = False
        order = False
        i = 0
        while i < len(rows):
            row = rows[i]
            if _SHOP.search(row) or re.fullmatch(r".{2,20}(?:优选|集采|旗舰店|专营店)", row):
                shop = True
            elif _ORDER_HEADER.search(row):
                order = True
            elif title := candidate(row):
                title, last = wrapped(title, i)
                following = rows[last+1] if last+1 < len(rows) else ""
                if (shop or _ITEM_METRIC.search(rows[last]) or _ITEM_METRIC.search(following)
                        or _SPEC.match(following) or (order and not following and has_footer)):
                    return title, title
                i = last
                shop = False
            elif not (_PERK.match(row) or _BADGES.fullmatch(row)):
                shop = False
            i += 1
    return _service_title(rows, provider)


def _short_continuations(lines, start, max_chars):
    """Read short OCR fragments without crossing into the next labeled field."""
    for i in range(start, len(lines)):
        part = lines[i]
        if not part or len(part) > max_chars or (i > start and _OTHER_FIELD.match(part)):
            break
        yield part
        max_chars -= len(part)


def _noncurrency_unit(lines, amount_index):
    value = ""
    for part in _short_continuations(lines, amount_index + 1, 8):
        value += part
        if _UNIT_LINE.fullmatch(value):
            return True
    return False

# Strip only known order-summary qualifiers. Numbers inside these phrases
# describe freight or quantity and cannot themselves establish a paid amount.
_QUALIFIER = re.compile(
    r"^(?:\(\s*(?:共?\s*\d{1,4}\s*件(?:商品)?|(?:含|包含|已含|不含)(?:运费|配送费)"
    r"(?:\s*:?\s*¥?\s*\d{1,5}(?:\.\d{1,2})?\s*元?)?|优惠后|含税|实际扣款金额|人民币|元)\s*\)"
    r"|共\s*\d{1,4}\s*件(?:商品)?|查看明细|金额明细)[: \t]*")


def _paid_tail(lines, i, tail):
    """Follow at most two layout breaks through a label, qualifier or currency sign."""
    prefix = ""
    for index in range(i, min(i + 3, len(lines))):
        if index > i:
            tail = lines[index]
        tail = _QUALIFIER.sub("", tail, count=1).strip(": ")
        if tail and tail.upper() not in ("¥", "RMB", "CNY", "人民币"):
            return prefix + tail, index
        if tail:
            prefix = tail
    return "", i


def missing_debit(result):
    return (result.role == "payment" and result.status == "parsed" and result.paid_amount_cents is None
            and not any(f.get("field") == "payment_exception" for f in result.extracted_facts))


def reconcile_debit_reads(original, rereads):
    """Keep the original fields. Only fill a missing debit supported by independent layout reads."""
    if not missing_debit(original):
        return original
    observations = []
    for r in rereads:
        if (r.role == "detail" or any(f.get("field") == "payment_exception" for f in r.extracted_facts)
                or (original.event_date and r.event_date and original.event_date != r.event_date)):
            return original
        if r.role == "payment" and r.paid_amount_cents is not None:
            observations.append(r)
    if len(observations) < 2 or len({r.paid_amount_cents for r in observations}) != 1:
        return original
    amount = observations[0].paid_amount_cents
    evidence = [dict(f, source="local_ocr_reread") for r in observations for f in r.extracted_facts
                if f.get("field") == "paid_amount_cents"]
    return original.model_copy(update={"paid_amount_cents": amount, "amount_cents": amount,
                                       "extracted_facts": [*original.extracted_facts, *evidence]})


def parse_screenshot(text: str, *, cited_lines: dict[str, int] | None = None, requested_role=None) -> ParseResult:
    if len(text) > 128_000 or any(len(line) > 4096 for line in text.splitlines()):
        return ParseResult(status="limited")
    raw_lines = [line for line in text.splitlines() if line.strip()]
    lines = list(_lines(text))
    body = "\n".join(lines)
    payment = re.search(_PAYMENT, body)
    detail = re.search(_DETAIL, body)
    order_heading = re.search(r"订单详情|商品详情|订单明细|商品明细|订单信息|申请售后", body)
    bill_heading = re.search(r"账单详情|付款成功|支付成功|交易成功|支付凭证|支付记录|付款记录", body)
    provider = next((p for p in ("滴滴", "曹操", "高德", "美团") if p in body), None)
    history = _HISTORY.search(body)
    history_rows = [line for line in lines if history and re.search(rf"¥{_NUM}", line)
                    and (_WHEN.search(line) or read_date(line) or re.search(r"充值|消费|支出", line))]
    dated_rows = sum(bool(read_date(line)) for line in lines) if history else 0
    if history and (len(history_rows) >= 2 or dated_rows >= 2) and not re.search(
            r"^(?:账单详情|支付成功|付款成功|支付凭证)$", body[:history.start()], re.M):
        facts = [dict(field="role", value="detail", snippet=history[0], source="screenshot")]
        for line in history_rows:
            amount = re.search(rf"¥({_NUM})(?![\d.])", line)
            if amount and (cents := _receipt_cents(amount[1])) is not None:
                facts.append(dict(field="statement_row", value={"amount_cents": cents,
                                  "date": day.isoformat() if (day := read_date(line)) else None}, source="screenshot"))
        return ParseResult(role="detail", status="parsed", extracted_facts=facts,
                           item_title="充值明细" if "充值" in history[0] else "消费明细")
    # A completed purchase header in a shopping app also says 交易成功. The order
    # summary and fulfilment controls below it identify an order, not a second debit.
    shop_order = (re.search(r"订单信息|订单详情|商品详情", body)
                  and re.search(r"实付款|实付价|" + _LIST, body)
                  and re.search(r"申请售后|确认收货|收货信息|查看物流|再次购买", body))
    if shop_order and not re.search(r"账单详情|支付凭证|付款记录", body):
        role = "detail"
    elif "账单" in body and re.search(r"(?:支付|付款|交易)(?:时间|方式|信息|状态|类别)", body) and not order_heading:
        role = "payment"
    elif bill_heading and (not order_heading or bill_heading.start() < order_heading.start()):
        role = "payment"
    elif payment and not order_heading and re.search(r"支付金额|付款金额", body) and not re.search(r"商品明细|商品总价|再次购买", body):
        role = "payment"
    elif detail:
        role = "detail"
    elif payment or _DIRECTION.search(body) or _FOREIGN.search(body) or re.search(_PAID_CANDIDATE, body, re.M):
        role = "payment"
    elif ((detail := _FULFILMENT.search(body))
          and re.search(r"淘宝|天猫|京东|拼多多|美团", body) and any(_ITEM_METRIC.search(row) for row in lines)):
        role = "detail"
    elif ((detail := re.search(r"行程已完成|行程结束|充值成功|订阅成功|续费成功", body))
          and _service_title(lines, provider)):
        role = "detail"
    else:
        return ParseResult()
    if requested_role == "detail" and (detail or _FULFILMENT.search(body) or _HISTORY.search(body)):
        role = "detail"
    elif (requested_role == "payment" and bill_heading and not shop_order
          and re.search(r"(?:账单详情|支付凭证|付款记录)|^[-−]\s*¥?\d+\.\d{1,2}$", body, re.M)):
        role = "payment"
    fields = {}
    facts = []

    def record(field, value, snippet):
        fields[field] = value
        facts.append(dict(field=field, value=value, snippet=snippet[:160], source="screenshot"))

    anomalies = []
    direction_body = _REFUND_ACTION.sub("", body)
    status_lines = direction_body.splitlines()
    statuses = "\n".join("".join(_short_continuations(status_lines, i, 40)) or line
                         for i, line in enumerate(status_lines) if _STATUS.search(line))
    if _DIRECTION.search(direction_body) or _DIRECTION.search(statuses) or re.search(r"(?:交易状态|当前状态|交易类型)[^\n]*退款", statuses):
        anomalies.append("交易方向或状态不符合已支付支出")
    if any(_FOREIGN.search(line) and not _ENGLISH_NAME.fullmatch(line)
           and not (i and re.fullmatch(_NAME_LABEL + ":?", lines[i - 1]) and re.fullmatch(_NAME_VALUE, line))
           for i, line in enumerate(lines)):
        anomalies.append("非人民币交易")
    if _DECLARED_UNIT.search(body):
        anomalies.append("金额单位非货币")

    delivery_cart = role == "detail" and "商品费用" in lines
    unit_prices = {_receipt_cents(match[1]) for row in lines for match in _ITEM_PAID.finditer(row)}

    def money(field, pattern, *, heading=False):
        candidates = {}
        supported = set()
        for i, line in enumerate(lines):
            if field == "paid_amount_cents" and delivery_cart:
                # Text adapters may already have projected adjacent word boxes onto one row.
                delivery = re.fullmatch(r"实付款[: ]*¥(\d{1,8}) (\d) *[>〉]?", line)
                if delivery and re.search(r"\d \d(?:\s*[>〉])?\s*$", raw_lines[i]):
                    line = "实付款¥" + delivery[1] + "." + delivery[2]
            if field == "paid_amount_cents" and role == "detail" and (settled := _SETTLEMENT.fullmatch(line)):
                amount = _receipt_cents(settled[2])
                if _noncurrency_unit(lines, i):
                    anomalies.append("金额单位非货币")
                elif amount is None or (settled[1] == "*" and amount not in unit_prices):
                    anomalies.append("实付数字格式不完整")
                else:
                    candidates[amount] = raw_lines[i]
                    if cited_lines is None or cited_lines.get(field) == i:
                        supported.add(amount)
                continue
            if field == "paid_amount_cents" and role == "detail" and (total := _ORDER_TOTAL.fullmatch(line)):
                if _noncurrency_unit(lines, i):
                    anomalies.append("金额单位非货币")
                    continue
                amount = parse_cents(total[1].replace(" ", "."))
                candidates[amount] = raw_lines[i]
                if cited_lines is None or cited_lines.get(field) == i:
                    supported.add(amount)
                continue
            if field == "paid_amount_cents" and _PROMO.search(
                    re.sub(r"(?:优惠后|折后)实付|实付款?\(优惠后\)", "实付", line)):
                continue
            for label in re.finditer(pattern, line):
                if field == "paid_amount_cents" and role == "detail" and (
                    line[label.end():].startswith("价") or (delivery_cart and label.start() > 0)
                ):
                    continue
                tail = line[label.end():].strip(": ")
                value_index = i
                if field == "paid_amount_cents":
                    tail, value_index = _paid_tail(lines, i, tail)
                elif not tail and i + 1 < len(lines):
                    tail = lines[i + 1]
                    value_index = i + 1
                tail = re.sub(r"^\s*(?:\((?:共?[0-9]+件|含运费)\)|[（(]?元[）)]?)\s*", "", tail)
                if field == "paid_amount_cents" and (_UNIT.search(tail) or _noncurrency_unit(lines, value_index)):
                    anomalies.append("金额单位非货币")
                    continue
                tail = re.sub(r"^(?:RMB|CNY|人民币)\s*", "", tail, flags=re.I)
                match = re.match(_MONEY, tail)
                if not match and field == "paid_amount_cents" and re.match(r"[:\s¥￥+\-−一—–.,\d]", tail):
                    anomalies.append("实付数字格式不完整")
                if match and field == "paid_amount_cents":
                    suffix = tail[match.end():].strip()
                    if suffix and not re.fullmatch(r"(?:元|人民币|CNY|RMB)|(?:订单|交易|支付时间).*", suffix, re.I):
                        anomalies.append("金额单位或数字边界异常")
                        continue
                if match:
                    try:
                        amount = parse_cents(match[1])
                        candidates[amount] = label[0] + " " + match[0]
                        eligible = label.lastgroup != "debit" if cited_lines is None else cited_lines.get(field) == value_index
                        if eligible:
                            supported.add(amount)
                    except ValueError:
                        pass
        if heading:
            # A standalone outgoing debit near the bill header. Discounts and
            # account balances lower in the details can use the same typography.
            for i, line in enumerate(lines[:9]):
                context = next((row for row in reversed(lines[max(0, i-2):i])
                                if not _CURRENCY_ONLY.fullmatch(row) and not re.fullmatch(r"[¥￥\-−一—–: ]+", row)), "")
                if _PROMO.search(context) or re.search(_LIST + "|" + _DISCOUNT, context):
                    continue
                match = re.fullmatch(r"[-−一—–]\s*[¥￥]?\s*([0-9]{1,8}\.[0-9]{1,2})\s*元?", line)
                if not match and re.search(r"支付成功|付款成功", body):
                    match = re.fullmatch(r"[-−]?\s*[¥￥]?\s*([0-9]{1,8}\.[0-9]{2})\s*元?", line)
                if match and _noncurrency_unit(lines, i):
                    anomalies.append("金额单位非货币")
                elif match:
                    amount = parse_cents(match[1])
                    candidates[amount] = line
                    if cited_lines is None or cited_lines.get(field) == i:
                        supported.add(amount)
        if field == "paid_amount_cents":
            if len(candidates) > 1:
                anomalies.append("支付金额证据冲突")
            if not candidates and any(re.search(r"立减|满减|抵扣|红包|优惠", line) for line in lines):
                anomalies.append("只有优惠信息或缺少实付凭据")
            if anomalies:
                facts.extend(dict(field="payment_exception", value=a, snippet=a, source="screenshot")
                             for a in dict.fromkeys(anomalies))
                return
        if len(candidates) == 1:
            value, snippet = candidates.popitem()
            if value in supported:
                record(field, value, snippet)

    heading = (bill_heading or payment) if role == "payment" else (order_heading or detail)
    record("role", role, heading[0] if heading else "账单")
    money("paid_amount_cents", _PAID_CANDIDATE, heading=role == "payment")
    money("list_amount_cents", _LIST)
    money("discount_amount_cents", _DISCOUNT)

    def labeled(pattern):
        for i, line in enumerate(lines):
            for match in re.finditer(pattern, line):
                tail = line[match.end():].strip(": ·|")
                yield tail or (lines[i + 1] if i + 1 < len(lines) else ""), match[0]

    for candidate, label in labeled(_DATE):
        if day := read_date(candidate):
            record("event_date", day.isoformat(), label + " " + day.isoformat())
            break
    if "event_date" not in fields and (day := read_date(body)):
        record("event_date", day.isoformat(), day.isoformat())
    for key, pattern in (("paid_at", r"支付时间|付款时间"), ("ordered_at", r"下单时间|订单时间|创建时间")):
        for candidate, label in labeled(pattern):
            stamp = _WHEN.match(candidate)
            if stamp and (day := read_date(stamp[1])):
                clock = f"{int(stamp[2]):02}:{stamp[3]}" + (":" + stamp[4] if stamp[4] else "")
                record(key, day.isoformat() + "T" + clock, label + " " + clock)
                fields[key + "_precision"] = "second" if stamp[4] else "minute"
                break
    for candidate, label in labeled(_ORDER):
        candidate = re.sub(r"(?<=\d)\s+(?=\d)", "", candidate.partition("复制")[0])
        token = re.match(r"([A-Za-z0-9][A-Za-z0-9-]{5,63})(?![A-Za-z0-9-])", candidate)
        if token and any(c.isdigit() for c in token[1]):
            field = "payment_no" if re.fullmatch(PAYMENT_LABEL, label) else "order_no"
            if field == "payment_no" and field in fields and fields[field].upper() != token[1].upper():
                facts.append(dict(field="payment_exception", value="支付流水号冲突，请核对原件", source="screenshot"))
            fields.setdefault(field, token[1])
            facts.append(dict(field=field, value=token[1], snippet=label + " " + token[1], source="screenshot"))
    for candidate, label in labeled(_MERCHANT):
        value = re.sub(r"^(?:全称|名称)[: ]*", "", re.split(r"复制|查看详情|进入店铺|[¥￥]|" + _PAID + "|" + _ORDER, candidate)[0].strip())
        if value and re.search(r"[\u3400-\u9fffA-Za-z]", value) and not re.search(_DATE + "|" + _LIST, value):
            record("merchant", value[:100], label + " " + value)
            break
    if "merchant" not in fields:
        if role == "detail" and "商品费用" in lines:
            i = lines.index("商品费用") + 1
        elif role == "payment" and bill_heading:
            i = next((n+1 for n, row in enumerate(lines) if "账单详情" in row), len(lines))
        else:
            i = len(lines)
        if i < len(lines) and (shop := re.match(r"(.{2,50}?(?:超市|商店|专营店|旗舰店)(?:\s*\([^()\n]{1,16}\))?)", lines[i])):
            if not any(pattern.search(shop[1]) for _, pattern in _PRIVATE):
                record("merchant", shop[1], shop[1])
    if "merchant" not in fields:
        for line in lines:
            if match := re.fullmatch(r"(.{2,48}?(?:有限公司|旗舰店|专营店|专卖店|自营店))(?:\s*[>〉›].*)?", line):
                record("merchant", match[1], line)
                break
    if item := _screenshot_item(text, lines, role, facts, fields.get("merchant"), provider):
        record("item_title", *item)
    amount = fields.get("paid_amount_cents")
    if role == "detail" and amount is None:
        amount = fields.get("list_amount_cents")
    return ParseResult(status="parsed", provider=provider, amount_cents=amount,
                       extracted_facts=facts, **fields)
