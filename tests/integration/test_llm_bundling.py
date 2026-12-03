from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from threading import Event, Thread

import pytest

from backend.infra.ocr import llm_vision
from test_v21b_bundling import bill, change, decide, get, payment, upload
from test_v22_text_llm import TEXT_ENDPOINT, envelope, responses_reply


ANALYZE = "/bundle/suggestions/llm-analyze"
STATE = "/bundle/suggestions/assist-state"
VENDOR = "合成隐私设备供应有限公司"
PRIVATE = ("张小明", "13900002222", "示例街道十八号", "合同内部备注", VENDOR)


def opt_in(api, **options):
    return change(api, "/settings", {"text_llm": {**TEXT_ENDPOINT, "enabled": True,
                  "bundle_assist_enabled": True, **options}}, method="PATCH")["text_llm"]


def multi(rows):
    return {"groups": [{"kind": "multi_invoice", "ids": [r["id"] for r in rows], "reason": "invoice_total"}]}


@pytest.fixture
def endpoint(server):
    # Inspect the serialized HTTP entity at the receiving socket. Only the test
    # transport is loopback, so no real credential, DNS query or model is needed.
    state = {"requests": [], "reply": multi}

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append(body)
            if self.path == "/v1/responses":
                assert body["store"] is False
                rows = json.loads(body["input"][1]["content"][0]["text"])
                data = responses_reply(state["reply"](rows))
            else:
                assert self.path == "/v1/chat/completions"
                rows = json.loads(body["messages"][1]["content"])
                data = envelope(state["reply"](rows))
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()

        def transport(request, timeout):
            assert request.full_url in {TEXT_ENDPOINT["base_url"] + path for path in ("/responses", "/chat/completions")}
            if state.get("offline"):
                raise TimeoutError()
            with closing(HTTPConnection("127.0.0.1", http.server_port, timeout=timeout)) as conn:
                conn.request("POST", request.selector, request.data, dict(request.header_items()))
                return conn.getresponse().read()

        try:
            with server(llm_transport=transport) as api:
                yield api, state
        finally:
            http.shutdown()
            thread.join()


def seed_multi(api, xml, *, with_seller=False):
    for n, cents in enumerate((3000, 3000, 990)):
        data = payment(cents, f"SECRETORDER{n:04d}") + (
            f"\n商户全称：{VENDOR}\n商品名称：微信打印纸 A4 {PRIVATE[0]}\n收货地址：{PRIVATE[2]}\n"
            f"电话：{PRIVATE[1]}\n备注：{PRIVATE[3]}").encode()
        upload(api, f"PRIVATE-付款-{n}.png", data)
    upload(api, "PRIVATE-账单.png", "充值明细\n2026-11-25 充值 ¥30.00\n2026-11-25 充值 ¥9.90".encode())
    invoice = xml("70.00", "8"*20)
    if with_seller:
        invoice = invoice.replace(b"</EInvoiceData>", ("<SellerName>"+VENDOR+"</SellerName></EInvoiceData>").encode())
    upload(api, "PRIVATE-发票.xml", invoice)


def test_bundle_protocol_change_requires_a_new_call(endpoint, xml):
    api, mock = endpoint
    seed_multi(api, xml)
    opt_in(api)
    cards = change(api, ANALYZE)["suggestions"]
    assert cards
    opt_in(api, api_protocol="responses")
    assert not get(api, STATE)["suggestions"]
    assert change(api, ANALYZE)["suggestions"] == cards
    assert change(api, ANALYZE)["suggestions"] == cards
    assert len(mock["requests"]) == 2
    assert get(api, "/settings")["text_llm"]["usage"]["cache_hits"] == 1


def test_wire_projection_cache_budget_stale_confirm_and_actual_claim(endpoint, xml):
    api, mock = endpoint
    seed_multi(api, xml)
    protected = upload(api, "sealed.png", payment(8765, "PROTECTED-54321"))
    change(api, "/expenses/"+protected+"/seal", {"sealed": True}, "PUT")
    assert not get(api, "/settings")["text_llm"]["bundle_assist_enabled"]
    for switches in ({"enabled": False}, {"bundle_assist_enabled": False}):
        opt_in(api, **switches)
        assert get(api, STATE) == {"available": False, "suggestions": []}
        assert "启用" in change(api, ANALYZE, status=422)["detail"]
    assert not mock["requests"]
    opt_in(api, monthly_max_calls=1)
    before = get(api)
    card, = change(api, ANALYZE)["suggestions"]
    assert (card["source"], card["kind"], card["paid_cents"], card["invoice_cents"], card["delta_cents"]) == (
        "llm", "multi_invoice", 6990, 7000, 10)
    assert before == get(api) and len(card["members"]) == 5
    body, = mock["requests"]
    decoded = json.dumps(body, ensure_ascii=False)
    files = get(api, "/files")
    for forbidden in (*PRIVATE, "PRIVATE-", "SECRETORDER", "8"*20, "8765", "image_url",
                      *(f["sha256"] for f in files), *(f["original_name"] for f in files),
                      *(i["id"] for i in before)):
        assert forbidden not in decoded
    rows = json.loads(body["messages"][1]["content"])
    assert {r["id"] for r in rows} == {"T1", "T2", "T3", "T4", "T5"}
    for row in rows:
        assert row.keys() == {"id","roles","paid_cents","invoice_cents","detail_cents","dates","merchants","platforms","products"}
        assert all(re.fullmatch(r"M[1-9]\d*", m) for m in row["merchants"])
    pay = [r for r in rows if "payment" in r["roles"]]
    assert len(pay) == 3 and all(r["merchants"] == pay[0]["merchants"] != [] for r in pay)
    assert change(api, ANALYZE)["suggestions"] == [card]
    owner = card["members"][0]["expense_id"]
    change(api, "/expenses/"+owner, {"title":"人工核对"}, "PATCH")
    assert not get(api, STATE)["suggestions"]
    assert "变更" in change(api, "/bundle/suggestions/"+card["id"]+"/confirm", status=409)["detail"]
    local = get(api, "/bundle/suggestions")
    assert "上限" in change(api, ANALYZE, status=422)["detail"]
    assert get(api, "/bundle/suggestions") == local and len(mock["requests"]) == 1
    usage = opt_in(api, monthly_max_calls=2)["usage"]
    assert (usage["calls"], usage["successes"], usage["cache_hits"]) == (1, 1, 1)
    fresh, = change(api, ANALYZE)["suggestions"]
    result = get(api, "/expenses/"+decide(api, fresh, "confirm")["expense_id"])
    assert result["status"]["light"] == "green" and result["confirmed_amount_cents"] == result["claim_amount_cents"] == 6990
    assert sorted(t["paid_cents"] for t in result["transactions"]) == [990, 3000, 3000]
    assert not get(api, STATE)["available"]


def test_hallucinations_duplicates_and_failures_preserve_local_suggestions(endpoint, xml):
    api, mock = endpoint
    seed_multi(api, xml, with_seller=True)
    opt_in(api)
    before = get(api)
    local = get(api, "/bundle/suggestions")
    assert [card["kind"] for card in local] == ["multi_order"]
    real_id = before[0]["transactions"][0]["id"]
    for patch in ({"ids":[real_id, "T1"]}, {"ids":["T1","T999"]}, {"ids":["T1","T1"]},
                  {"reason":PRIVATE[0]}, {"kind":"delete"}, {"paid_cents":7000}):
        mock["reply"] = lambda rows: {"groups":[multi(rows)["groups"][0] | patch]}
        assert "校验" in change(api, ANALYZE, status=422)["detail"]
    mock["offline"] = True
    assert "超时" in change(api, ANALYZE, status=422)["detail"]
    assert get(api, "/settings")["text_llm"]["usage"]["failures"] == 7
    assert before == get(api) and local == get(api, "/bundle/suggestions")
    mock["offline"] = False
    mock["reply"] = multi
    card, = change(api, ANALYZE)["suggestions"]
    decide(api, card, "reject")
    assert not get(api, STATE)["available"]
    assert not change(api, ANALYZE)["suggestions"] and len(mock["requests"]) == 7


def test_exclude_actual_duplicate_debit_and_completed_item(endpoint, xml):
    api, mock = endpoint
    upload(api, "p.png", payment(1200, "ALREADY0001"))
    upload(api, "d.png", "订单详情\n订单编号 ALREADY0001\n商品总价 12.00".encode())
    upload(api, "i.xml", bill(xml, 1200, "7"*20, "ALREADY0001"))
    complete, = get(api)
    assert complete["status"]["light"] == "green"
    owner = upload(api, "p2.png", payment(2800, "DUPLICATE01"))
    digest = get(api, "/expenses/"+owner)["attachments"][0]["sha256"]
    api.attach(api.expense("重复付款", 2800), digest)
    for n in (1, 2):
        upload(api, f"ok{n}.png", payment(1000+n, f"FRESH0000{n}"))
    opt_in(api)
    mock["reply"] = lambda rows: {"groups":[{"kind":"combine","ids":[r["id"] for r in rows],"reason":"date"}]}
    assert "校验" in change(api, ANALYZE, status=422)["detail"]
    assert not get(api, STATE)["suggestions"]
    assert len(json.loads(mock["requests"][0]["messages"][1]["content"])) == 2


@pytest.mark.parametrize("change_at_send", ["settings", "seal"])
def test_queued_analysis_rechecks_authorization_at_upload(endpoint, xml, monkeypatch, change_at_send):
    api, mock = endpoint
    seed_multi(api, xml)
    opt_in(api)
    item = get(api)[0]["id"]
    prepared, resume = Event(), Event()
    build = llm_vision.Request

    def pause(*args, **kwargs):
        request = build(*args, **kwargs)
        prepared.set()
        assert resume.wait(5)
        return request

    monkeypatch.setattr(llm_vision, "Request", pause)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(api.request, "POST", "/api"+ANALYZE)
        try:
            assert prepared.wait(5)
            if change_at_send == "settings":
                opt_in(api, bundle_assist_enabled=False)
            else:
                change(api, "/expenses/"+item+"/seal", {"sealed":True}, "PUT")
        finally:
            resume.set()
        assert pending.result().status in (409, 422)
    assert not mock["requests"] and get(api, "/settings")["text_llm"]["usage"]["calls"] == 0
