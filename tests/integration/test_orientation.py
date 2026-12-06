import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
import struct
import subprocess
from threading import Event
from zipfile import ZipFile
import zlib

import pytest
from openpyxl import load_workbook

from backend.core.models import AutoOrientation, InvoiceRecord, ManualOrientation, OrientationRequest
from backend.core.orientation import MULTIFRAME, image_info
from backend.infra.backup import create_backup, restore_backup
from backend.infra.bundles import StateConflict
from backend.infra.db import source
from backend.infra.documents import inspect_source
from backend.infra.filestore import FileStore
from backend.infra.ocr import LocalOCR, llm_vision
from backend.infra.service import Service
from test_capture_api import long_png
from test_progress import expected
from test_v21b_bundling import payment
from test_v22_text_llm import RECEIPT


native = pytest.mark.skipif(os.name != "nt", reason="Windows 图像编解码器")
ROWS = [[10, 20, 30], [40, 50, 60]]
STRONG = payment(7000, "QA123456").decode()
WINRT_ROWS = "付 款 成 功\n支 付 金 额 70.00\n支 付 时 间 2026-11-25\n商 户 订 单 号 QA 123456"


def test_role_change_repairs_locally_and_reconciles_pending_capture(tmp_path, monkeypatch):
    ocr = AngleOCR({0:"账单详情\n-12.35"})
    service = Service(tmp_path, ocr, None)
    service.initialize()
    receipt, _ = service.capture_file(png(), "review.png", "role-repair", device_id=None, group_mode="auto")
    with service.db.transaction() as db:
        intake = source(db, receipt.sha256)
    assert service.process_next_job()
    with service.db.transaction() as db:
        recognized = source(db, receipt.sha256)
    assert recognized.role == "payment" and recognized.role_version == intake.role_version + 1
    assert service.items()[0]["confirmed_amount_cents"] == 1235
    def no_upload(*args):
        pytest.fail("role review attempted external recognition")
    monkeypatch.setattr(service, "_enhance_image", no_upload)
    monkeypatch.setattr(service, "_enhance_text", no_upload)
    ocr.texts[0] = "交易成功\n订单信息\n申请售后\n实付款 ¥16 明细"
    with pytest.raises(StateConflict):
        service.set_role(receipt.sha256, "detail", intake.role_version)
    r = service.set_role(receipt.sha256, "detail", recognized.role_version)
    assert r.role_version == recognized.role_version + 1
    assert r.manual_role and r.paid_amount_cents is None and r.amount_cents == 1235
    assert service.items()[0]["confirmed_amount_cents"] is None
    assert service.items()[0]["claim_amount_cents"] == 1235
    with pytest.raises(StateConflict):
        service.set_role(r.sha256, "payment", recognized.role_version)
    assert not service.process_next_job()
    manual_local = service.recognize_material(r.sha256, "local")
    feedback = manual_local.last_recognition
    assert feedback and feedback.channel == "local" and feedback.outcome == "pending"
    assert feedback.proposal and feedback.proposal.amount_cents == 1600
    assert manual_local.amount_cents == 1235 and service.items()[0]["claim_amount_cents"] == 1235
    service.resolve_recognition_proposal(r.sha256, "adopt", proposal_id=feedback.proposal.id)
    with service.db.transaction() as db:
        saved = source(db,r.sha256)
        assert saved.amount_cents == 1600 and saved.role == "detail" and saved.valid_paid_amount is None
    assert service.items()[0]["claim_amount_cents"] == 1600


def test_vision_keeps_weak_role_candidate_and_honors_negative_payment(monkeypatch):
    from backend.core.models import SourceFile, ParseResult
    from backend.infra.documents import enhance_image
    from backend.infra.settings import LLMSettings
    local = SourceFile(sha256="b"*64, original_name="example.png", format="png", role="payment",
                       role_source="filename", role_review_required=True)
    config = LLMSettings(enabled=True,base_url="https://example.test",model="example",send_payment_images=True,
                         send_detail_images=True,send_invoice_images=True)
    model = ParseResult(role="detail",status="parsed",amount_cents=1640)
    monkeypatch.setattr(llm_vision,"recognize",lambda *args:model)
    result = enhance_image(local,local,png(),None,config,None)
    assert result.vision_candidate.role == "detail" and result.vision_candidate.amount_cents == 1640
    assert not result.llm_error and result.role_review_required and result.valid_paid_amount is None
    local = local.model_copy(update={"manual_role":True,"extracted_facts":[
        dict(field="payment_exception",value="交易方向或状态不符合已支付支出")]})
    result = enhance_image(local,local,png(),None,config,None)
    assert result.llm_error and result.role=="payment" and result.amount_cents is None
    assert set(result.vision_candidate.conflicts)=={"role","payment"}


def test_role_reread_discards_stale_writeback(tmp_path, monkeypatch):
    ocr = AngleOCR({0: ""})
    service = Service(tmp_path, ocr, None)
    service.initialize()
    record, _ = service.import_file(png(), "sample.png")
    ocr.texts[0] = "订单详情\n实付款 ¥16 明细"
    service.set_role(record.sha256, "detail")
    assert not service.process_next_job()
    started, resume = Event(), Event()
    original = ocr.oriented_layout
    def delayed(*args):
        started.set()
        assert resume.wait(4)
        return original(*args)
    monkeypatch.setattr(ocr, "oriented_layout", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(service.recognize_material, record.sha256, "local")
        try:
            assert started.wait(4)
            service.set_role(record.sha256, "other")
        finally:
            resume.set()
        with pytest.raises(StateConflict):
            job.result()
    assert not service.process_next_job()
    with service.db.transaction() as db:
        current = source(db, record.sha256)
        assert current.role == "other" and current.role_version == 2 and current.amount_cents is None


def test_local_role_read_preserves_verified_invoice(tmp_path, number):
    service = Service(tmp_path, AngleOCR({0:"账单详情\n-15.20"}), None)
    service.initialize()
    record, _ = service.import_file(png(), "sample.png")
    invoice = InvoiceRecord(invoice_no=number, amount_cents=1200)
    service.verify_invoice(record.sha256, invoice)
    service.set_role(record.sha256, "invoice")
    assert not service.process_next_job()
    with pytest.raises(StateConflict):
        service.recognize_material(record.sha256, "local")
    with service.db.transaction() as db:
        saved = source(db,record.sha256)
        assert saved.invoice == invoice and saved.manually_verified and saved.amount_cents == 1200


def ifd(exif=1, next_page=0):
    return b"II*\0" + struct.pack("<IHHHIII", 8, 1, 274, 3, 1, exif, next_page)


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(rows=ROWS, exif=None, animated=False):
    header = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 0, 0, 0, 0)
    pixels = b"".join(b"\0" + bytes(row) for row in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + (chunk(b"eXIf", ifd(exif)) if exif else b"")
            + (chunk(b"acTL", struct.pack(">II", 2, 0)) if animated else b"")
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def tiff():
    # One uncompressed grayscale strip. A second IFD would represent a second document page.
    fields = [(256, 4, 3), (257, 4, 2), (258, 3, 8), (259, 3, 1), (262, 3, 1),
              (273, 4, 8 + 2 + 9 * 12 + 4), (277, 3, 1), (278, 4, 2), (279, 4, 6)]
    return (b"II*\0\x08\0\0\0" + struct.pack("<H", len(fields))
            + b"".join(struct.pack("<HHII", tag, kind, 1, v) for tag, kind, v in fields)
            + bytes(4) + bytes(ROWS[0] + ROWS[1]))


def clockwise(rows):
    return [list(column) for column in zip(*rows[::-1])]


def native_png(data, exif=1, rotation=0):
    return LocalOCR.run_bytes(["-FromStdin", "-EncodePng", "-Exif", str(exif), "-Rotation", str(rotation)], data)


def test_container_metadata_and_multiframe_detection():
    tag = b"Exif\0\0" + ifd(7)
    jpeg = b"\xff\xd8\xff\xe1" + struct.pack(">H", 2 + len(tag)) + tag + b"\xff\xd9"
    webp = b"RIFF" + bytes(4) + b"WEBPEXIF" + struct.pack("<I", len(tag)) + tag
    assert [image_info(b).exif for b in (jpeg, webp, png(exif=7), ifd(7))] == [7] * 4
    assert not image_info(tiff()).reason
    frame = b"," + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02\x44\x01\0"
    gif = b"GIF89a\x01\0\x01\0\0\0\0"
    assert not image_info(gif + frame + b";").reason
    for data in (gif + frame * 2 + b";", ifd(1, 26), png(animated=True),
                 b"RIFF" + bytes(4) + b"WEBPVP8X\x0a\0\0\0\x02" + bytes(9)):
        assert image_info(data).reason == MULTIFRAME


@native
def test_all_exif_transforms_then_manual_clockwise_match_pixels():
    transpose = [list(column) for column in zip(*ROWS)]
    rotated = clockwise(ROWS)
    expected = [ROWS, [r[::-1] for r in ROWS], [r[::-1] for r in ROWS[::-1]], ROWS[::-1],
                transpose, rotated, [r[::-1] for r in transpose[::-1]], transpose[::-1]]
    for tag, rows in enumerate(expected, 1):
        # Encode both sides using the same native encoder so bytes compare every pixel and dimensions.
        actual = native_png(png(exif=tag), image_info(png(exif=tag)).exif, 90)
        assert actual == native_png(png(clockwise(rows))), tag
        assert image_info(actual).exif == 1


@native
def test_probe_and_full_rotated_long_image_use_valid_bounds(tmp_path):
    path = tmp_path / "long.png"
    path.write_bytes(long_png())
    ocr = LocalOCR()
    assert set(ocr.probe_orientations(path, 1)) == {90, 180, 270}
    for angle in (90, 270):
        assert isinstance(ocr.oriented_layout(path, 1, angle), str)


@native
def test_native_chinese_receipt_without_exif_in_all_four_directions(tmp_path):
    path = tmp_path / "sample.png"
    render = """
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $langs = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]::AvailableRecognizerLanguages
    if (!($langs | Where-Object { $_.LanguageTag -like 'zh-*' })) { exit 77 }
    Add-Type -AssemblyName System.Drawing
    $canvas = [Drawing.Bitmap]::new(1000,660)
    $surface = [Drawing.Graphics]::FromImage($canvas)
    $font = [Drawing.Font]::new('Microsoft YaHei',34)
    try {
        $surface.Clear([Drawing.Color]::White)
        $y = 45
        foreach ($line in '付款成功','支付金额 70.00','支付时间 2026-11-25','商户订单号 QA123456') {
            $surface.DrawString($line, $font, [Drawing.Brushes]::Black, 40, $y)
            $y += 118
        }
        $canvas.Save($env:OCR_TEST_IMAGE, [Drawing.Imaging.ImageFormat]::Png)
    } finally { $font.Dispose(); $surface.Dispose(); $canvas.Dispose() }
    """
    created = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", render],
                             env={**os.environ, "OCR_TEST_IMAGE": str(path)}, timeout=15)
    if created.returncode == 77:
        pytest.skip("需要 Windows 中文 OCR 语言包")
    created.check_returncode()
    service = Service(tmp_path, LocalOCR(), None)
    service.initialize()
    data = path.read_bytes()
    for angle in (0, 90, 180, 270):
        raw = native_png(data, rotation=angle) if angle else data
        record, inserted = service.import_file(raw, "sample.png")
        assert inserted and record.valid_paid_amount == 7000
        assert (record.rotation, record.rotation_version) == ((360 - angle) % 360, int(bool(angle)))
        assert service.store.original(record.sha256) == raw


class AngleOCR:
    def __init__(self, texts, probes=None):
        self.texts = texts
        self.probes = probes or {}
        self.calls = []

    def recognize(self, path):
        raise AssertionError("expected oriented recognition")

    def oriented_layout(self, path, exif, angle):
        self.calls.append((exif, angle))
        return self.texts.get(angle, "")

    def probe_orientations(self, path, exif):
        self.calls.append("probe")
        return {angle: self.probes.get(angle, "") for angle in (90, 180, 270)}

    def probe_upside_down(self, path, exif):
        self.calls.append("thumbnail180")
        return self.probes.get(180, "")


UPRIGHT = "付款成功\n支付金额 70.00\n支付时间 2026-11-25\n商户订单号 QA123456"
INVERTED = "\n".join(reversed(UPRIGHT.splitlines()))


@pytest.mark.parametrize("baseline,thumb,full,expected,reads", [
    (INVERTED, UPRIGHT, UPRIGHT, 180, [0, "thumbnail180", 180]),
    (INVERTED, INVERTED, UPRIGHT, 0, [0, "thumbnail180"]),
    (INVERTED, UPRIGHT.replace("70.00", "71.00"), UPRIGHT, 0, [0, "thumbnail180"]),
    (INVERTED, UPRIGHT, UPRIGHT.replace("QA123456", "QA654321"), 0, [0, "thumbnail180", 180]),
    (INVERTED.replace("付款成功", "账单详情"), UPRIGHT, UPRIGHT, 0, [0]),
    (UPRIGHT, UPRIGHT, UPRIGHT, 0, [0]),
])
def test_strong_payment_layout_requires_agreement(tmp_path, baseline, thumb, full, expected, reads):
    data = png()
    ocr = AngleOCR({0: baseline, 180: full}, {180: thumb})
    record = inspect_source(data, "receipt.png", sha256(data).hexdigest(), FileStore(tmp_path), ocr, "png")
    assert record.rotation == expected and record.valid_paid_amount == 7000
    assert ocr.calls == [(1, angle) if isinstance(angle, int) else angle for angle in reads]


@pytest.mark.parametrize("texts,probes,angle,calls", [
    ({0: STRONG}, {}, 0, [0]),
    ({180: STRONG}, {180: STRONG}, 180, [0, "probe", 180]),
    ({270: WINRT_ROWS}, {270: WINRT_ROWS}, 270, [0, "probe", 270]),
    ({}, {90: STRONG, 270: STRONG}, 0, [0, "probe"]),
    ({}, {90: STRONG}, 0, [0, "probe", 90]),  # field present in thumbnail only
    ({}, {90: "70.00", 180: "invoice", 270: "付款成功\n支付金额 70.00"}, 0, [0, "probe"]),
])
def test_detection_publishes_only_trustworthy_final_text(tmp_path, texts, probes, angle, calls):
    data = png(exif=6)
    ocr = AngleOCR(texts, probes)
    collected = []
    record = inspect_source(data, "支付订单.png", sha256(data).hexdigest(), FileStore(tmp_path),
                            ocr, "png", collect_ocr=collected.append)
    assert record.rotation == angle
    assert collected == [texts.get(angle, "")]
    assert ocr.calls == [(6, a) if isinstance(a, int) else a for a in calls]


@native
def test_standalone_itinerary_exports_original_upright_and_statement_together(server):
    raw = png(exif=6)
    with server(start_worker=False, ocr=AngleOCR({})) as api:
        digest = api.add("扫描行程单.png", raw)
        path = "/api/files/" + digest
        assert api.request("PATCH", path + "/role", body={"role": "itinerary"}).status == 200
        item = api.expense("现场车费", 2000, category="transport")
        api.attach(item, digest)
        statement = api.request("POST", item + "/itineraries/reason", body={
            "reason": "现场验收", "expected_reason": "", "mode": "standalone", "expected_itineraries": [digest]})
        assert statement.status == 200, statement.data
        derived = statement.json()[digest]
        assert derived["mode"] == "standalone"
        preview = api.request("GET", path + "/preview")
        assert preview.data == native_png(png(clockwise(ROWS)))
        with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
            folder, = [info.filename for info in archive.infolist() if info.is_dir()]
            members = [n for n in archive.namelist() if n not in (folder, "报销清单.xlsx")]
            original, = [n for n in members if n.endswith("（原件）.png")]
            assert original.rsplit("/", 1)[0] + "/" == folder
            upright = original.removesuffix("（原件）.png") + "（回正）.png"
            expected = {original: digest, upright: sha256(preview.data).hexdigest(),
                        folder + "出行事由说明.pdf": derived["sha256"]}
            assert len(members) == len(expected)
            assert {n: sha256(archive.read(n)).hexdigest() for n in members} == expected


@native
def test_preview_export_backup_and_orientation_api(server, tmp_path):
    raw = png()
    with server(start_worker=False, ocr=AngleOCR({})) as api:
        digest = api.add("原件.png", raw)
        file = "/api/files/" + digest
        def change(body, status=200):
            response = api.request("PUT", file + "/orientation", body=body)
            assert response.status == status, response.data
            return response.json()

        assert api.request("GET", file + "/preview").data == raw
        status = api.request("GET", file + "/orientation").json()
        assert status["supports_rotation"] and not status["has_upright_copy"] and status["rotation_version"] == 0
        changed = change({"rotation": 90, "expected_rotation_version": 0})
        assert changed["has_upright_copy"] and changed["rotation_source"] == "manual" and changed["rotation_version"] == 1
        preview = api.request("GET", file + "/preview?rotation_version=1")
        assert preview.status == 200 and preview.headers["content-type"] == "image/png"
        assert preview.data == native_png(png(clockwise(ROWS)))
        assert preview.headers["x-upright-sha256"] == changed["copy_hash"] == sha256(preview.data).hexdigest()
        head = file + "/upright?rotation_version=1&copy_hash=" + changed["copy_hash"]
        assert api.request("HEAD", head).status == 204
        assert api.request("GET", file + "/original").data == raw
        assert api.upload("再次上传.png", raw).json()["rotation_version"] == 1
        change({"rotation": 180, "expected_rotation_version": 0}, 409)
        change({"rotation": 1, "expected_rotation_version": 1}, 422)
        change({"rotation": False, "expected_rotation_version": 1}, 422)
        assert api.request("GET", file + "/preview?rotation_version=0").status == 409
        owner = api.expense("纸张", 7000)
        api.attach(owner, digest)
        other = png([[90]])
        api.attach(owner, api.add("普通.png", other))
        assert api.request("PUT", owner + "/seal", body={"sealed": True}).status == 200
        change({"mode": "auto", "expected_rotation_version": 1}, 409)
        assert api.request("PUT", owner + "/seal", body={"sealed": False}).status == 200
        item = api.request("GET", owner).json()
        for target in ("submitted", "reimbursed"):
            assert api.request("POST", "/api/expenses/progress", body={
                "target_progress": target, "items": [expected(item)]}).status == 200
            item = api.request("GET", owner).json()
            change({"mode": "auto", "expected_rotation_version": 1}, 409)
        with ZipFile(BytesIO(api.request("GET", "/api/export").data)) as archive:
            entries = {p: archive.read(p) for p in archive.namelist() if not p.endswith("/")}
            assert len(entries) == 4
            assert [v for p,v in entries.items() if p.endswith("（回正）.png")] == [preview.data]
            assert [v for p,v in entries.items() if "/原始文件/" in p] == [raw]
            assert other in entries.values()
            assert load_workbook(BytesIO(entries["报销清单.xlsx"])).active.max_row == 3
        scan = api.add("单页.tif", tiff())
        scan_preview = api.request("GET", f"/api/files/{scan}/preview")
        assert scan_preview.status == 200 and scan_preview.data == native_png(raw)
        for name, data in (("多页.tif", ifd(1, 26)), ("动图.png", png(animated=True))):
            other_file = "/api/files/" + api.add(name, data)
            assert api.request("GET", other_file + "/orientation").json()["rotation_reason"] == MULTIFRAME
            assert api.request("GET", other_file + "/original").data == data
            assert api.request("PUT", other_file + "/orientation", body={
                "rotation": 90, "expected_rotation_version": 0}).status == 422
            reply = api.request("GET", other_file + "/preview")
            assert (reply.status == 415 if name.endswith(".tif") else reply.data == data)

    archive = create_backup(tmp_path / "data", tmp_path / "backup.zip")
    with ZipFile(archive) as z:
        assert not any("upright-cache" in p for p in z.namelist())
    restored = tmp_path / "restored"
    restore_backup(archive, restored)
    service = Service(restored, AngleOCR({}), None)
    service.initialize()
    assert not service.orientation(digest)["has_upright_copy"]
    with ZipFile(BytesIO(service.export())) as z:
        assert z.read(next(p for p in z.namelist() if p.endswith("（回正）.png"))) == preview.data
    assert service.orientation(digest)["copy_hash"] == changed["copy_hash"]
    blobs, _ = service.store._upright_paths(digest, 1, 90)
    service.store.path(blobs, changed["copy_hash"]).write_bytes(b"broken")
    with pytest.raises(ValueError, match="SHA-256"):
        service.export()
    service.store.path(service.store.originals, digest).write_bytes(other)
    with pytest.raises(ValueError, match="原件 SHA-256"):
        service.export()


def test_save_direction_blocks_inflight_writeback_without_queuing_ocr(tmp_path, monkeypatch):
    ready, resume = Event(), Event()
    ocr = AngleOCR({0: RECEIPT})
    service = Service(tmp_path, ocr, None, llm_transport=lambda *_: pytest.fail("unexpected upload"))
    service.initialize()
    service.settings.update({"llm": {"enabled": True, "base_url": "https://vision.example.com", "model": "test",
                                     "send_payment_images": True}})
    receipt, _ = service.capture_file(png(), "receipt.png", "rotate-inflight", device_id=None)
    digest = receipt.sha256
    monkeypatch.setattr(service, "_check_image_codec", lambda _: None)
    request = llm_vision.Request
    def pause(*args, **kwargs):
        prepared = request(*args, **kwargs)
        ready.set()
        assert resume.wait(8)
        return prepared
    monkeypatch.setattr(llm_vision, "Request", pause)
    with ThreadPoolExecutor() as pool:
        old = pool.submit(service.process_next_job)
        try:
            assert ready.wait(8)
            service.set_orientation(digest, ManualOrientation(rotation=0, expected_rotation_version=0))
        finally:
            resume.set()
        assert old.result(timeout=8)
    with service.db.transaction() as db:
        current = source(db, digest)
        assert (current.role, current.rotation_source, current.rotation_version) == ("other", "manual", 1)
        assert db.execute("SELECT count(*) FROM recognition_jobs WHERE status='queued'").fetchone()[0] == 0
    invoice = InvoiceRecord(invoice_no="12345678901234567890", amount_cents=9876)
    service.verify_invoice(digest, invoice)
    ocr.calls.clear()
    assert not service.process_next_job()
    with pytest.raises(StateConflict, match="核定"):
        service.reprocess_orientation(digest, OrientationRequest(rotation=90, expected_rotation_version=1))
    with service.db.transaction() as db:
        assert source(db, digest).invoice == invoice
        assert source(db, digest).manually_verified and not ocr.calls


@native
def test_direction_save_and_local_reread_never_send_vision(tmp_path):
    raw = png(exif=2)
    captured = []
    def send(request, timeout):
        url = json.loads(request.data)["messages"][1]["content"][0]["image_url"]["url"]
        captured.append(base64.b64decode(url.split(",", 1)[1]))
        fields = {"role": "payment", "amount": "12.34", "invoice_no": None, "date": None}
        return json.dumps({"choices": [{"message": {"content": json.dumps(fields)}}]}).encode()
    ocr = AngleOCR({0: RECEIPT, 270: STRONG})
    service = Service(tmp_path, ocr, None, llm_transport=send)
    service.initialize()
    service.settings.update({"llm": {"enabled": True, "base_url": "https://vision.example.com",
                                     "model": "test", "send_payment_images": True}})
    receipt, _ = service.capture_file(raw, "receipt.png", "vision", device_id=None)
    digest = receipt.sha256
    assert service.process_next_job()
    assert captured == [native_png(png([r[::-1] for r in ROWS]))]
    service.set_orientation(digest, ManualOrientation(rotation=180, expected_rotation_version=0))
    assert not service.process_next_job() and len(captured) == 1
    with service.db.transaction() as db:
        before = source(db, digest)
    assert "已保留" in service.reprocess_orientation(digest, OrientationRequest(rotation=180, expected_rotation_version=1))["notice"]
    with service.db.transaction() as db:
        assert source(db, digest) == before
    manual = service.set_orientation(digest, ManualOrientation(rotation=90, expected_rotation_version=1))
    ocr.probes = {270: STRONG}
    service.set_orientation(digest, AutoOrientation(mode="auto", expected_rotation_version=2))
    with pytest.raises(StateConflict):
        service.check_upright(digest, manual["copy_hash"], manual["rotation_version"])
    assert not service.process_next_job()
    with service.db.transaction() as db:
        saved = source(db, digest)
        assert (saved.rotation, saved.rotation_source, saved.rotation_version) == (0, "auto", 3)
        assert saved.amount_cents == before.amount_cents
    assert len(captured) == 1 and service.store.original(digest) == raw


def test_explicit_unsaved_direction_reread_and_version_guard(server):
    ocr = AngleOCR({90: STRONG})
    with server(start_worker=False, ocr=ocr) as api:
        path = "/api/files/" + api.add("sample.png", png())
        result = api.request("POST", path+"/reprocess-orientation", body={"rotation":90, "expected_rotation_version":0})
        assert result.status == 200 and "已按当前方向" in result.json()["notice"]
        record = api.request("GET", path).json()
        assert record["paid_amount_cents"] == 7000 and (record["rotation"], record["rotation_version"]) == (0, 0)
        for text in ("", STRONG.replace("70.00", "71.00"), "订单详情\n实付金额 70.00"):
            ocr.texts[180] = text
            reply = api.request("POST", path+"/reprocess-orientation", body={"rotation":180, "expected_rotation_version":0})
            assert reply.status == 200 and "已保留" in reply.json()["notice"]
            assert api.request("GET", path).json() == record
        assert api.request("POST", path+"/reprocess-orientation", body={"rotation":90, "expected_rotation_version":1}).status == 409


def test_direction_trial_keeps_ready_expense_and_shared_lock(server, xml):
    ocr = AngleOCR({0: STRONG})
    with server(start_worker=False, ocr=ocr) as api:
        item = api.expense("纸张", 7000)
        api.attach(item, api.add("payment.png", png()))
        ocr.texts[0] = "订单详情\n实付金额 70.00\n商品名称 合成纸张"
        digest = api.add("order.png", png([[15]]))
        api.attach(item, digest)
        shared = api.expense("其他事项", 0)
        api.attach(shared, digest)
        api.attach(item, api.add("invoice.xml", xml()))
        original = api.request("GET", item+"?accounting=true").json()
        assert original["status"]["light"] == "green"
        endpoint = "/api/files/"+digest+"/reprocess-orientation"
        change = {"rotation":90, "expected_rotation_version":0}
        assert "已保留" in api.request("POST", endpoint, body=change).json()["notice"]
        assert api.request("GET", item+"?accounting=true").json() == original
        assert api.request("PUT", shared+"/seal", body={"sealed":True}).status == 200
        assert api.request("POST", endpoint, body=change).status == 409


def test_save_retains_existing_queue_and_restores_last_detected_angle(tmp_path, monkeypatch):
    ocr = AngleOCR({180: STRONG}, {180: STRONG})
    service = Service(tmp_path, ocr, None)
    service.initialize()
    record, _ = service.import_file(png(), "sample.png")
    assert record.rotation == 180
    with service.db.transaction(write=True) as db:
        db.execute("""INSERT INTO recognition_jobs(sha256,status,created_at,updated_at)
                      VALUES (?,'queued','before','before')""", (record.sha256,))
        pending = tuple(db.execute("SELECT * FROM recognition_jobs").fetchone())
    monkeypatch.setattr(service, "_wake", lambda: pytest.fail("saving woke the OCR worker"))
    monkeypatch.setattr(service, "_check_image_codec", lambda _: None)
    monkeypatch.setattr(service.store, "upright_png", lambda *_: None)
    ocr.calls.clear()
    service.set_orientation(record.sha256, ManualOrientation(rotation=90, expected_rotation_version=1))
    reset = service.set_orientation(record.sha256, AutoOrientation(mode="auto", expected_rotation_version=2))
    assert reset["rotation"] == 180 and not ocr.calls
    with service.db.transaction() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM recognition_jobs")] == [pending]
        before_read = source(db, record.sha256)
    ocr.texts.clear()
    assert service.process_next_job()
    with service.db.transaction() as db:
        assert source(db, record.sha256) == before_read
        assert "已保留" in db.execute("SELECT error FROM recognition_jobs").fetchone()[0]


def test_old_direction_job_preserves_parsed_order_and_skips_reconciliation(tmp_path, monkeypatch):
    ocr = AngleOCR({0: "订单详情\n商品名称 合成纸张\n实付金额 70.00\n订单编号 QA123456"})
    service = Service(tmp_path, ocr, None)
    service.initialize()
    before, _ = service.import_file(png(), "order.png")
    assert before.role == "detail" and before.status == "parsed"
    ocr.texts.clear()
    with service.db.transaction(write=True) as db:
        db.execute("""INSERT INTO recognition_jobs(sha256,orientation_version,status,created_at,updated_at)
                      VALUES (?,0,'queued','old','old')""", (before.sha256,))
    monkeypatch.setattr(service, "_save_source", lambda *_: pytest.fail("unexpected financial writeback"))
    monkeypatch.setattr(service, "_finish_auto", lambda *_: pytest.fail("unexpected regrouping"))
    assert service.process_next_job()
    with service.db.transaction() as db:
        assert source(db, before.sha256) == before
        assert "已保留" in db.execute("SELECT error FROM recognition_jobs").fetchone()[0]


def test_missing_codec_preserves_original_and_aborts_corrected_export(server, monkeypatch):
    def missing(*args):
        raise RuntimeError("图片解码失败")
    monkeypatch.setattr(LocalOCR, "run_bytes", missing)
    raw = png(exif=8)
    with server(start_worker=False, ocr=AngleOCR({})) as api:
        digest = api.add("收据.png", raw)
        path = "/api/files/" + digest
        owner = api.expense("收据", 100)
        api.attach(owner, digest)
        status = api.request("GET", path + "/orientation").json()
        assert not status["supports_rotation"] and "解码失败" in status["rotation_reason"]
        assert api.request("GET", path + "/preview").status == 415
        assert api.request("GET", path + "/original").data == raw
        result = api.request("GET", "/api/export")
        assert result.status == 422 and "回正副本" in result.json()["detail"]
        reply = api.request("PUT", path + "/orientation", body={"rotation": 90, "expected_rotation_version": 0})
        assert reply.status == 422 and api.request("GET", path).json()["rotation_version"] == 0
