from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import socket
import ssl
from threading import Event
from urllib.error import HTTPError
from uuid import uuid4
from zipfile import ZipFile

import pytest

from backend.core.models import ExpenseAttachment, ExpenseFields
from backend.infra import backup
from backend.infra.db import SCHEMA_VERSION, source
from backend.infra.ocr import llm_vision
from backend.infra.service import Service
from backend.infra.settings import LLMSettings, SettingsStore, TextLLMSettings
from test_backup_and_settings import Registry, SECRET
from test_capture_api import REMOTE, scan_pdf


BASE = "https://text.example.com/v1"
TEXT_ENDPOINT = {"base_url": BASE, "model": "synthetic-text"}
RECEIPT = "账单详情\n本次扣款:12.34\n品名:合成纸张\n商户单号:QA001"
CHOICE = dict(role="payment", paid_line_id="L2", item_title="合成纸张", order_placeholder="[ORD_1]")


def envelope(choice):
    return json.dumps({"choices": [{"message": {"content": json.dumps(choice)}}]}).encode()


class OCR:
    def recognize(self, path):
        return path.read_bytes().decode()


def setup_service(tmp_path, send, ocr=None):
    service = Service(tmp_path / "synthetic", ocr or OCR(), None, llm_transport=send)
    service.initialize()
    service.settings.update({"text_llm": TEXT_ENDPOINT})
    return service


def intake(service, text, **options):
    receipt, _ = service.capture_file(text.encode(), "synthetic.png", uuid4().hex, device_id=None,
                                     group_mode=options.pop("group_mode", "auto"), **options)
    assert service.process_next_job()
    receipt = service.get_capture(receipt.capture_id)
    with service.db.transaction() as db:
        return source(db, receipt.sha256), receipt


def test_opt_in_local_gate_cache_budget_and_current_document(tmp_path, pdf, xml):
    sent = []

    def send(request, timeout):
        sent.append(json.loads(request.data))
        return envelope(CHOICE)

    service = setup_service(tmp_path, send)
    local, _ = intake(service, RECEIPT)
    assert not sent and local.paid_amount_cents is None
    service.settings.update({"text_llm": {"enabled": True, "monthly_max_calls": 1}})
    complete, _ = intake(service, "账单详情\n实付款:12.34\n商品名称:纸张")
    assert complete.valid_paid_amount == 1234
    for name, data in (("bill.xml", xml()), ("bill.pdf", pdf(["电子发票", "发票号:12345678901234567890", "价税合计 1.00"]))):
        service.capture_file(data, name, uuid4().hex, device_id=None)
        assert service.process_next_job()
    assert not sent

    for serial in ("QA002", "QA003"):
        result, receipt = intake(service, RECEIPT.replace("QA001", serial))
        assert not receipt.job_error and result.valid_paid_amount == 1234
        assert (result.item_title, result.order_no) == ("合成纸张", serial)
        assert service.items(receipt.expense_id)[0]["confirmed_amount_cents"] == 1234
    assert len(sent) == 1 and "QA002" not in str(sent)
    with service.db.transaction() as db:
        cached = db.execute("SELECT selection_json FROM text_llm_cache").fetchone()[0]
        assert "QA002" not in cached and "[ORD_1]" in cached
    denied, receipt = intake(service, RECEIPT.replace("12.34", "9.01"))
    assert receipt.job_status == "done" and "上限" in receipt.job_error
    assert denied.role == "payment" and denied.paid_amount_cents is None and len(sent) == 1
    usage = service.text_assistant.usage()
    assert (usage["calls"], usage["successes"], usage["failures"], usage["cache_hits"]) == (1, 1, 0, 1)
    assert usage["estimated_tokens"] > 0


@pytest.mark.parametrize("failure", ["500", "timeout", "json", "fields"])
def test_failure_keeps_local_evidence_and_receipt(tmp_path, failure):
    def send(request, timeout):
        if failure == "500":
            raise HTTPError(request.full_url, 500, SECRET, {}, None)
        if failure == "timeout":
            raise TimeoutError(SECRET)
        return SECRET.encode() if failure == "json" else envelope({"paid_amount_cents": 999999})

    service = setup_service(tmp_path, send)
    service.settings.update({"text_llm": {"enabled": True, "api_key": SECRET}})
    result, receipt = intake(service, "账单详情\n支付金额:6.78\n支付日期:2026-01-23\n交易单号:QA0099")
    assert result.valid_paid_amount == 678 and result.payment_no == "QA0099" and result.order_no is None and str(result.event_date) == "2026-01-23"
    assert service.items(receipt.expense_id)[0]["confirmed_amount_cents"] == 678
    assert receipt.job_status == "done" and receipt.job_error and SECRET not in receipt.job_error
    usage = service.text_assistant.usage()
    assert (usage["failures"], usage["calls"], usage["successes"]) == (1, 1, 0)
    with service.db.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM text_llm_cache").fetchone()[0] == 0


def test_parsed_detail_retries_text_only_and_preserves_local_fields(tmp_path, monkeypatch):
    from backend.core.models import InvoiceRecord
    from backend.infra.bundles import StateConflict

    calls = []
    def send(request, timeout):
        calls.append(request)
        if len(calls) <= 2:
            raise TimeoutError()
        return envelope({"item_title": "合成纸张"})

    service = setup_service(tmp_path, send)
    service.settings.update({"text_llm": {"enabled": True}})
    record, receipt = intake(service, "订单详情\n订单编号:QA000199\n实付款:16.00\n品名:合成纸张")
    assert record.status == "parsed" and record.role == "detail" and record.text_llm_notice
    assert not record.llm_error and not record.ocr_error and receipt.job_status == "done"
    digest = record.sha256
    def read():
        with service.db.transaction() as db:
            return source(db, digest)
    def retry(**options):
        return service.reprocess(digest, None, None, **options)
    monkeypatch.setattr(service, "_enhance_image", lambda *args: pytest.fail("字段整理重试调用了视觉模型"))
    queued = retry()
    assert retry(text_only=True)["job_id"] == queued["job_id"]
    assert service.process_next_job()
    failed = read()
    excluded = {"text_llm_notice", "text_llm_notice_code"}
    assert failed.text_llm_notice and failed.model_dump(exclude=excluded) == record.model_dump(exclude=excluded)
    retry(text_only=True)
    assert service.process_next_job()
    saved = read()
    assert saved.item_title == "合成纸张" and not saved.text_llm_notice and not saved.text_llm_notice_code
    assert saved.order_no == record.order_no and saved.paid_amount_cents == record.paid_amount_cents == 1600
    assert all(f in saved.extracted_facts for f in record.extracted_facts)
    with pytest.raises(StateConflict):
        retry(text_only=True)
    with service.db.transaction(write=True) as db:
        service._save_source(db, failed)
    retry(text_only=True)
    service.seal(receipt.expense_id, True)
    with pytest.raises(StateConflict):
        retry(text_only=True)
    assert service.process_next_job() and read() == failed and len(calls) == 3
    service.seal(receipt.expense_id, False)
    service.verify_invoice(digest, InvoiceRecord(invoice_no="1"*20, amount_cents=1600))
    with pytest.raises(StateConflict):
        retry(text_only=True)


def test_api_draft_secret_binding_and_test_budget(server):
    seen = []
    def send(request, timeout):
        seen.append((request.full_url, request.get_header("Authorization")))
        return envelope({"ok": True})

    with server(start_worker=False, llm_transport=send, autostart_registry=Registry()) as api:
        path = "/api/settings/text-llm/test"
        assert api.request("POST", path, headers=REMOTE).status == 403
        reply = api.request("PATCH", "/api/settings", body={"text_llm": {
            **TEXT_ENDPOINT, "expected_base_url": "", "api_key": SECRET, "monthly_max_calls": 2}})
        assert reply.status == 200 and SECRET[-4:].encode() not in reply.data
        text = reply.json()["text_llm"]
        assert text["has_api_key"] and not text["enabled"] and not reply.json()["llm"]["has_api_key"]
        assert api.request("POST", path).status == 200
        second = "https://synthetic.example.com"
        assert api.request("POST", path, body={"base_url": second, "expected_base_url": BASE}).status == 200
        assert seen == [(BASE + "/chat/completions", "Bearer " + SECRET), (second + "/v1/chat/completions", None)]
        for url in ("http://synthetic.example.com", "https://127.0.0.1", "https://[::1]", "https://test.internal"):
            assert api.request("POST", path, body={"base_url": url}).status == 422
        stale = {"api_key": SECRET, "expected_base_url": second}
        for method, route, body in (("POST", path, stale), ("PATCH", "/api/settings", {"text_llm": stale})):
            res = api.request(method, route, body=body)
            assert res.status == 409 and SECRET.encode() not in res.data
        assert api.request("POST", path, body={"monthly_max_calls": 10}).status == 422
        state = api.request("GET", "/api/settings").json()["text_llm"]
        assert state["base_url"] == BASE and state["usage"]["calls"] == len(seen) == 2
        changed = api.request("PATCH", "/api/settings", body={"text_llm": {"base_url": second}})
        assert not changed.json()["text_llm"]["has_api_key"]


def test_mixed_dns_answers_never_connect(tmp_path, monkeypatch):
    service = setup_service(tmp_path, llm_vision.transport)
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 443)) for host in ("8.8.8.8", "127.0.0.1")]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: addresses)
    monkeypatch.setattr(socket, "create_connection", lambda *args: pytest.fail("unexpected connect"))
    with pytest.raises(ValueError, match="非公网"):
        service.test_text_llm({})


@pytest.mark.parametrize("job", ["probe", "recognize"])
def test_final_authorization_after_preparation(tmp_path, monkeypatch, job):
    service = setup_service(tmp_path, lambda *args: pytest.fail("authorization was revoked"))
    service.settings.update({"text_llm": {"enabled": True, "api_key": SECRET}})
    prepared, resume = Event(), Event()
    request = llm_vision.Request
    def pause(*args, **kwargs):
        encoded = request(*args, **kwargs)
        prepared.set()
        assert resume.wait(5)
        return encoded
    monkeypatch.setattr(llm_vision, "Request", pause)
    with ThreadPoolExecutor() as pool:
        task = pool.submit(service.test_text_llm, {}) if job == "probe" else pool.submit(intake, service, RECEIPT)
        try:
            assert prepared.wait(5)
            service.settings.update({"text_llm": {"enabled": False, "base_url": "https://other.example.com"}})
        finally:
            resume.set()
        if job == "probe":
            with pytest.raises(ValueError, match="变更"):
                task.result()
        else:
            result, receipt = task.result()
            assert receipt.job_status == "done" and "授权" in receipt.job_error and result.role == "payment"
    assert service.text_assistant.usage()["calls"] == 0


def test_scanned_pdf_direct_import_and_hot_restore(tmp_path):
    class ScanOCR:
        def recognize(self, path):
            return RECEIPT
    service = setup_service(tmp_path, lambda *args: envelope(CHOICE), ScanOCR())
    service.settings.update({"text_llm": {"enabled": True, "api_key": SECRET}})
    result, _ = service.import_file(scan_pdf(), "scan.pdf")
    scan_hash = result.sha256
    assert result.paid_amount_cents is None and service.process_next_job()
    with service.db.transaction() as db:
        assert source(db, result.sha256).valid_paid_amount == 1234
    root = service.db.location.parent
    archive = backup.create_backup(root, tmp_path / "snapshot.zip")
    target = tmp_path / "restored"
    assert backup.restore_backup(archive, target)["schema_version"] == SCHEMA_VERSION
    with ZipFile(archive) as z:
        assert "settings.json" not in z.namelist() and SECRET.encode() not in z.read(backup.DATABASE)
    restored = Service(target, ScanOCR(), None, llm_transport=lambda *a: pytest.fail("cache missed"))
    restored.initialize()
    assert not restored.settings.load().text_llm.enabled
    restored.settings.update({"text_llm": {**TEXT_ENDPOINT, "enabled": True}})
    result, _ = intake(restored, "different original, same OCR")
    assert result.valid_paid_amount == 1234 and restored.text_assistant.usage()["cache_hits"] == 1
    with service.db.transaction(write=True) as db:
        db.execute("DROP TABLE text_llm_cache")
        db.execute("DROP TABLE text_llm_usage")
        db.execute("PRAGMA user_version=10")
    old = backup.create_backup(root, tmp_path / "v10.zip")
    assert backup.restore_backup(old, target)["schema_version"] == 10
    restored.initialize()
    with restored.db.transaction() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert source(db, scan_hash).valid_paid_amount == 1234
    assert restored.text_assistant.usage()["calls"] == 0


def test_duplicate_debit_and_manual_locks_after_assist(tmp_path):
    service = setup_service(tmp_path, lambda *_: envelope(CHOICE | {"category": "transport"}))
    service.settings.update({"text_llm": {"enabled": True}})
    first, second, sealed = [service.create(ExpenseFields(title=title, claim_amount_cents=0)).id
                             for title in ("甲事项", "乙事项", "已封板")]
    service.update(first, {"claim_amount_cents": 800})
    for owner, label in ((first, "合成甲"), (second, "合成乙")):
        result, _ = intake(service, RECEIPT + "\n收货人:" + label, group_mode="expense", expense_id=owner)
        assert result.valid_paid_amount == 1234 and result.order_no == "QA001"
    for owner in (first, second):
        item = service.items(owner)[0]
        assert "支付流水不明" in item["payment_warning"] and item["confirmed_amount_cents"] is None
    item = service.items(first)[0]
    assert (item["claim_amount_cents"], item["title"], item["category"]) == (800, "甲事项", "general")
    receipt, _ = service.capture_file((RECEIPT + "\n收货人:合成丙").encode(), "sealed.png", uuid4().hex,
                                      device_id=None, group_mode="expense", expense_id=sealed)
    service.seal(sealed, True)
    assert service.process_next_job()
    with service.db.transaction() as db:
        assert source(db, receipt.sha256).valid_paid_amount is None
    usage = service.text_assistant.usage()
    assert (usage["calls"], usage["cache_hits"]) == (1, 1)


def test_complete_refund_and_foreign_transaction_skip_transport(tmp_path):
    calls = []
    def send(request, timeout):
        calls.append(request.full_url)
        return envelope({"role": "payment", "paid_line_id": "L2", "item_title": "试验纸"})

    service = setup_service(tmp_path, send)
    service.settings.update({"text_llm": {"enabled": True}})
    receipt = "账单详情\n支付金额:12.34\n商品名称:试验纸\n商户名称:合成商店\n支付日期:2026-01-23\n商户单号:QA0001\n"
    for negative in ("已全额退回", "币种 TWD"):
        result, delivery = intake(service, receipt + negative)
        assert delivery.job_status == "done" and result.payment_exceptions and result.paid_amount_cents is None
    usage = service.text_assistant.usage()
    assert calls == [] and (usage["calls"], usage["cache_hits"]) == (0, 0)
    partial, _ = intake(service, receipt.replace("商户单号:QA0001\n", "") + "已退回")
    assert len(calls) == 1 and partial.paid_amount_cents is None


@pytest.mark.parametrize("adapter,paused_at", [("text", "prepared"), ("text", "upload"), ("vision", "prepared")])
def test_seal_serializes_with_final_upload(tmp_path, monkeypatch, adapter, paused_at):
    reached, resume, seal_waiting = Event(), Event(), Event()
    sends = []
    def pause():
        reached.set()
        assert resume.wait(5)
    def send(request, timeout):
        if paused_at == "upload":
            pause()
        sends.append(service.items(owner)[0]["sealed"])
        return envelope(CHOICE)

    class ReceiptOCR:
        def recognize(self, path):
            return RECEIPT
    service = setup_service(tmp_path, send, ReceiptOCR())
    if adapter == "vision":
        service.settings.update({"llm": {"enabled": True, "base_url": "https://vision.example.com", "model": "synthetic",
                                         "send_payment_images": True}})
    else:
        service.settings.update({"text_llm": {"enabled": True}})
    owner = service.create(ExpenseFields(title="封板并发", claim_amount_cents=0)).id
    receipt, _ = service.capture_file(b"\x89PNG\r\n\x1a\nsynthetic", "race.png", uuid4().hex, device_id=None,
                                      group_mode="expense", expense_id=owner)
    if paused_at == "prepared":
        make_request = llm_vision.Request
        def prepare(*args, **kwargs):
            request = make_request(*args, **kwargs)
            pause()
            return request
        monkeypatch.setattr(llm_vision, "Request", prepare)

    with ThreadPoolExecutor() as pool:
        job = pool.submit(service.process_next_job)
        try:
            assert reached.wait(5)
            review_lock = service._review_lock
            def observe(digest):
                assert digest == receipt.sha256
                seal_waiting.set()
                return review_lock(digest)
            monkeypatch.setattr(service, "_review_lock", observe)
            seal = pool.submit(service.seal, owner, True)
            assert seal_waiting.wait(5)
            if paused_at == "prepared":
                assert seal.result(timeout=5)["sealed"]
            else:
                assert not seal.done() and not service.items(owner)[0]["sealed"]
        finally:
            resume.set()
        assert job.result(timeout=5) and seal.result(timeout=5)["sealed"]
    assert sends == ([False] if paused_at == "upload" else [])
    assert service.text_assistant.usage()["calls"] == len(sends)


def test_seal_rechecks_new_attachments_before_commit(tmp_path, monkeypatch):
    service = setup_service(tmp_path, lambda *_: pytest.fail("unexpected upload"))
    owner = service.create(ExpenseFields(title="并发关联", claim_amount_cents=0)).id
    first, _ = intake(service, "合成甲", group_mode="expense", expense_id=owner)
    second, _ = intake(service, "合成乙", group_mode="none")
    locks = {f.sha256: service._review_lock(f.sha256) for f in (first, second)}
    attempts = []
    first_lookup, added_lookup = Event(), Event()
    def observe(digest):
        attempts.append(digest)
        (first_lookup if digest == first.sha256 else added_lookup).set()
        return locks[digest]
    monkeypatch.setattr(service, "_review_lock", observe)
    with ThreadPoolExecutor() as pool:
        with locks[second.sha256]:
            with locks[first.sha256]:
                seal = pool.submit(service.seal, owner, True)
                assert first_lookup.wait(5)
                service.attach(ExpenseAttachment(expense_id=owner, sha256=second.sha256))
            assert added_lookup.wait(5) and not seal.done()
        assert seal.result(timeout=5)["sealed"]
    assert attempts == [first.sha256, *sorted(locks)]


def test_disabled_historical_http_endpoint_is_isolated_from_text_settings(server, tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    path = root / "settings.json"
    old = {"enabled": False, "base_url": "http://vision.example.com", "model": "vision", "api_key": SECRET}
    path.write_text(json.dumps({"llm": old}))
    sent = []
    def send(request, timeout):
        sent.append((request.full_url, request.get_header("Authorization")))
        return envelope({"ok": True})

    with server(start_worker=False, llm_transport=send, autostart_registry=Registry()) as api:
        patch = {"text_llm": {"enabled": True, **TEXT_ENDPOINT, "api_key": "synthetic-text-key", "expected_base_url": ""}}
        reply = api.request("PATCH", "/api/settings", body=patch)
        assert reply.status == 200 and SECRET.encode() not in reply.data and b"synthetic-text-key" not in reply.data
        saved = json.loads(path.read_text())
        assert saved["llm"].items() >= old.items()
        assert api.request("POST", "/api/settings/text-llm/test").status == 200
        assert api.request("POST", "/api/settings/text-llm/test", body={"base_url": "https://draft.example.com"}).status == 200
        assert api.request("POST", "/api/settings/llm/test").status == 422
        assert api.request("PATCH", "/api/settings", body={"llm": {"enabled": True}}).status == 422
        assert api.request("PATCH", "/api/settings", body={"llm": {"base_url": old["base_url"]}}).status == 422
        assert api.request("POST", "/api/settings/text-llm/test", body={"base_url": old["base_url"]}).status == 422
        patch["text_llm"]["expected_base_url"] = BASE
        saved["llm"]["enabled"] = True
        path.write_text(json.dumps(saved))
        assert api.request("PATCH", "/api/settings", body=patch).status == 422
        assert api.request("POST", "/api/settings/text-llm/test").status == 422
    assert sent == [(BASE + "/chat/completions", "Bearer synthetic-text-key"), ("https://draft.example.com/v1/chat/completions", None)]


def test_provider_cache_namespace_and_restore_of_unattributable_v11_cache(tmp_path):
    sent = []
    def send(request, timeout):
        sent.append(request.full_url)
        return envelope(CHOICE | {"item_title": None if "other" in request.full_url else CHOICE["item_title"]})

    service = setup_service(tmp_path, send)
    configs = [
        ("https://FIRST.example.com:443/v1/", "合成纸张"), ("https://other.example.com/v1", None),
        ("https://first.example.com/v1", "合成纸张"), ("https://first.example.com/V1", "合成纸张"),
        ("https://first.example.com:8443/v1", "合成纸张"),
    ]
    for i, (url, title) in enumerate(configs):
        service.settings.update({"text_llm": {"enabled": True, "base_url": url}})
        result, _ = intake(service, RECEIPT.replace("QA001", f"QA00{i}"))
        assert result.item_title == title
    usage = service.text_assistant.usage()
    assert usage["calls"] == len(sent) == 4 and usage["cache_hits"] == 1
    with service.db.transaction(write=True) as db:
        db.execute("ALTER TABLE text_llm_cache RENAME TO qualified")
        db.execute("""CREATE TABLE text_llm_cache(text_sha256 TEXT, prompt_version TEXT, model TEXT, selection_json TEXT,
                   PRIMARY KEY(text_sha256,prompt_version,model))""")
        db.execute("INSERT INTO text_llm_cache SELECT text_sha256,prompt_version,model,selection_json FROM qualified LIMIT 1")
        db.execute("DROP TABLE qualified")
        db.execute("PRAGMA user_version=11")
    archive = backup.create_backup(service.db.location.parent, tmp_path / "legacy.zip")
    target = tmp_path / "recovered"
    assert backup.restore_backup(archive, target)["schema_version"] == 11
    restored = Service(target, OCR(), None, llm_transport=send)
    restored.initialize()
    assert restored.text_assistant.usage() == usage
    with restored.db.transaction() as db:
        assert db.execute("SELECT count(*) FROM text_llm_cache").fetchone()[0] == 0
        assert source(db, result.sha256).order_no == result.order_no
    restored.settings.update({"text_llm": {**TEXT_ENDPOINT, "enabled": True}})
    fresh, _ = intake(restored, RECEIPT.replace("QA001", "QA008"))
    assert fresh.item_title == "合成纸张" and len(sent) == 5

def responses_reply(value):
    return json.dumps({"output": [{"type": "reasoning", "summary": []}, {"type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": json.dumps(value)}]}]}).encode()


def test_protocol_endpoint_and_legacy_root(tmp_path):
    for base, expected in [("https://MODEL.example.com:443", "/v1"), ("https://model.example.com/v1/", "/v1"),
                           ("https://model.example.com/gateway/v1/responses/", "/gateway/v1"),
                           ("https://model.example.com/chat/completions", "")]:
        for protocol, suffix in [("responses", "/responses"), ("chat_completions", "/chat/completions")]:
            config = LLMSettings(base_url=base, api_protocol=protocol)
            assert config.request_endpoint == "https://model.example.com" + expected + suffix
    store = SettingsStore(tmp_path)
    store.path.write_text(json.dumps({"llm": {"base_url": "https://model.example.com"}}))
    saved = store.update({"llm": {"model": "sample"}})
    assert saved.llm.api_protocol == "chat_completions"
    assert store.load().llm.request_endpoint == "https://model.example.com/chat/completions"


def test_protocol_switch_isolates_text_cache_and_reuses_equivalent_endpoint(tmp_path):
    sent = []
    def send(request, timeout):
        body = json.loads(request.data)
        sent.append(request.full_url)
        if "messages" in body:
            assert "input" not in body
            return envelope(CHOICE)
        assert body["store"] is False and body["text"]["format"]["type"] == "json_object"
        assert [m["role"] for m in body["input"]] == ["system", "user"]
        assert body["input"][1]["content"][0]["type"] == "input_text"
        return responses_reply(CHOICE)

    service = setup_service(tmp_path, send)
    for i, (protocol, url) in enumerate([("chat_completions", BASE), ("responses", BASE),
                                         ("responses", BASE + "/responses")]):
        service.settings.update({"text_llm": {"enabled": True, "api_protocol": protocol, "base_url": url}})
        result, _ = intake(service, RECEIPT.replace("QA001", f"QA{i:03d}"))
        assert result.valid_paid_amount == 1234
    assert sent == [BASE + "/chat/completions", BASE + "/responses"]
    assert service.text_assistant.usage()["cache_hits"] == 1


def test_responses_image_and_amountless_review():
    config = LLMSettings(base_url=BASE, model="synthetic", api_protocol="responses")
    detail = {"role": "detail", "amount": None, "invoice_no": None, "date": None}
    def send(request, timeout):
        body = json.loads(request.data)
        image = body["input"][1]["content"][0]
        assert image == {"type": "input_image", "image_url": "data:image/png;base64,YWJj"}
        assert body["input"][1]["content"][1]["type"] == "input_text"
        assert body["store"] is False and "messages" not in body and body["max_output_tokens"] > 0
        return responses_reply(detail)
    result = llm_vision.recognize(config, b"abc", "image/png", send)
    assert result.role == "detail" and result.amount_cents is None and result.role_review_required
    for role in ("payment", "invoice"):
        with pytest.raises(ValueError, match="无效"):
            llm_vision.parse_response({**detail, "role": role})


@pytest.mark.parametrize("wire", [
    envelope({"ok": True}), b'{"output_text":"{}"}', b"x" * 65537,
    b'{"output":[],"output":[]}', responses_reply({"ok": True}).replace(b'assistant', b'user'),
    responses_reply({"ok": True}).replace(b'output_text', b'refusal'),
    responses_reply({"ok": True}).replace(b'true}', br'true, \"ok\": true}'),
], ids=["chat-envelope", "top-level-text", "over-64-kib", "duplicate-envelope-field", "user-output", "refusal", "duplicate-json-field"])
def test_responses_rejects_ambiguous_or_wrong_envelope(wire):
    config = TextLLMSettings(base_url=BASE, model="synthetic", api_protocol="responses")
    with pytest.raises(llm_vision.VisionError):
        llm_vision.test_connection(config, lambda *_: wire)


@pytest.mark.parametrize("code,hint", [(401, "鉴权"), (403, "鉴权"), (404, "端点路径")])
def test_probe_classifies_http_errors(code, hint):
    def fail(*_):
        raise HTTPError(BASE, code, SECRET, {}, None)
    with pytest.raises(llm_vision.VisionError, match=hint) as exc:
        llm_vision.test_connection(TextLLMSettings(**TEXT_ENDPOINT), fail)
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                                 "100.64.0.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1"])
def test_proxy_and_virtual_mode_never_allow_private_target(monkeypatch, host):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", host)])
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("unexpected connection"))
    for allow in (False, True):
        for proxy in ("", "http://localhost:8888"):
            with pytest.raises(llm_vision.VisionError, match="非公网"):
                llm_vision._connect_public(("model.example.com", 443), 1, allow_virtual_ip=allow, proxy_url=proxy)


def test_virtual_opt_in_and_dns_error(monkeypatch):
    def unresolved(*args, **kwargs):
        raise socket.gaierror()
    monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    with pytest.raises(llm_vision.VisionError, match="DNS") as dns:
        llm_vision._connect_public(("model.example.com", 443), 1)
    assert dns.value.code is None
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.1", 443))])
    monkeypatch.setattr(socket, "create_connection", lambda address, *_: address)
    with pytest.raises(llm_vision.VisionError, match="高级连接设置") as virtual:
        llm_vision._connect_public(("model.example.com", 443), 1)
    assert virtual.value.code == "model_endpoint_virtual_ip"
    assert llm_vision._connect_public(("model.example.com", 443), 1, allow_virtual_ip=True) == ("198.18.0.1", 443)


def test_local_proxy_connect_pins_target_and_preserves_tls_name(monkeypatch):
    for proxy in ("https://localhost:8000", "http://10.0.0.1:8000", "http://name@localhost:80",
                  "http://localhost:0", "http://localhost:65536", "http://localhost:80/path"):
        with pytest.raises(ValueError):
            LLMSettings(proxy_url=proxy)
    client, proxy = socket.socketpair()
    def via_loopback(address, *_):
        assert address == ("127.0.0.1", 8000)
        return client
    monkeypatch.setattr(socket, "create_connection", via_loopback)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("8.8.8.8", 443))])
    config = LLMSettings(proxy_url="http://localhost:8000")
    conn = llm_vision._PublicHTTPS("model.example.com", timeout=2, authorize=nullcontext, config=config)
    assert conn._context.check_hostname and conn._context.verify_mode == ssl.CERT_REQUIRED
    tls_names = []
    def handshake(sock, *, server_hostname):
        tls_names.append(server_hostname)
        return sock
    monkeypatch.setattr(conn._context, "wrap_socket", handshake)
    with proxy, client:
        proxy.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        conn.connect()
        assert proxy.recv(1024) == b"CONNECT 8.8.8.8:443 HTTP/1.1\r\nHost: 8.8.8.8:443\r\n\r\n"
        assert tls_names == ["model.example.com"]
        conn.close()
