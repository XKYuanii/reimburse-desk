import ctypes
from importlib.metadata import PathDistribution
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from backend.infra.ocr import LocalOCR, llm_vision as vision
from backend.infra.settings import LLMSettings, SettingsStore
from desktop import app as desktop_app
from desktop import autostart
from scripts.audit_licenses import Audit


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows OCR")
def test_windows_ocr_reads_bgra_screenshot(tmp_path):
    # Generate a 32-bit phone-sized image using the OS. Only public test
    # digits are rendered, and the fixture lives in the test directory.
    path = tmp_path / "screenshot.png"
    render = """
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Drawing
    $bitmap = [Drawing.Bitmap]::new(828, 1792, [Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $graphics = [Drawing.Graphics]::FromImage($bitmap)
    $font = [Drawing.Font]::new([Drawing.FontFamily]::GenericSansSerif, 42)
    try {
        $graphics.Clear([Drawing.Color]::White)
        $graphics.DrawString('482915', $font, [Drawing.Brushes]::Black, 90, 120)
        $bitmap.Save($env:OCR_TEST_IMAGE, [Drawing.Imaging.ImageFormat]::Png)
    } finally { $font.Dispose(); $graphics.Dispose(); $bitmap.Dispose() }
    """
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", render],
                   env={**os.environ, "OCR_TEST_IMAGE": str(path)}, check=True, timeout=15)
    assert path.read_bytes()[24:26] == bytes([8, 6])  # 8-bit RGBA PNG
    try:
        text = LocalOCR().recognize(path)
    except RuntimeError as exc:
        if "缺少可用的识别语言包" in str(exc):
            pytest.skip(str(exc))
        raise
    assert "482915" in "".join(text.split())
    path.write_bytes(b"invalid image")
    with pytest.raises(RuntimeError, match="图片解码失败"):
        LocalOCR().recognize(path)


def test_atomic_private_settings_and_mask(tmp_path, monkeypatch):
    store = SettingsStore(tmp_path)
    key = "private-value-1234"
    updated = store.update({"desktop": {"port": 9090}, "llm": {"api_key": key}})
    assert store.load() == updated
    view = updated.public()["llm"]
    assert view["has_api_key"] and view["api_key_mask"] == "****1234"
    assert key not in json.dumps(view) and "api_key" not in view
    assert key not in repr(updated)
    assert updated.patched({"llm": {"api_key": "abc"}}).public()["llm"]["api_key_mask"] == "****"
    # A failed publication cannot expose a half-written config or orphan a key file.
    def locked(*args):
        raise PermissionError("locked")
    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(PermissionError):
        store.update({"llm": {"api_key": ""}})
    assert list(tmp_path.iterdir()) == [store.path] and store.load() == updated


@pytest.mark.parametrize("url", ["file:///c:/test", "https://127.0.0.1/api", "http://[::1]/",
                                 "https://name:password@example.com/api", "http://169.254.169.254/",
                                 "https://example.com/path?key=secret", "http://example.com:90000/"])
def test_reject_unsafe_endpoint(tmp_path, url):
    with pytest.raises(ValueError):
        SettingsStore(tmp_path).update({"llm": {"base_url": url}})
    assert not (tmp_path / "settings.json").exists()


def test_dns_validation_precedes_connection(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("127.0.0.1", 443))])
    monkeypatch.setattr(socket, "create_connection", lambda *a: pytest.fail("unexpected connection"))
    with pytest.raises(vision.VisionError, match="非公网"):
        vision._connect_public(("vision.example.com", 443), 2)


def completion(value):
    return json.dumps({"choices": [{"message": {"content": json.dumps(value)}}]}).encode()


VALID = {"role": "invoice", "invoice_no": "00123456789012345678", "amount": "1,025.09", "date": "2026-11-30"}
CONFIG = LLMSettings(enabled=True, base_url="https://vision.example.com/v1", model="vision", api_key="private-key")


@pytest.mark.parametrize("changes", [{"amount": "1e3"}, {"amount": "10000000000.00"}, {"amount": -1},
                                    {"invoice_no": 12345678901234567890}, {"date": "2026-02-30"},
                                    {"role": "guessed"}, {"role": "payment"}, {"confidence": .99}])
def test_invalid_model_fields_discard_whole_result(changes):
    with pytest.raises(vision.VisionError, match="无效"):
        vision.recognize(CONFIG, b"test", "image/png", lambda *_: completion(VALID | changes))


def test_vision_request_and_safe_failure(tmp_path):
    image = tmp_path / "sample.png"
    image.write_bytes(b"sample")
    def send(req, timeout):
        assert timeout == 30 and req.full_url == CONFIG.base_url + "/chat/completions"
        assert req.get_header("Authorization") == "Bearer private-key"
        payload = json.loads(req.data)
        assert payload["messages"][1]["content"][0]["image_url"]["url"] == "data:image/png;base64,c2FtcGxl"
        return completion(VALID)
    result = vision.recognize(CONFIG, image, "image/png", send)
    assert result.invoice.invoice_no.startswith("00") and result.amount_cents == 102509
    assert result.event_date.isoformat() == VALID["date"] and result.role_review_required
    for failure in (TimeoutError(CONFIG.api_key), HTTPError(CONFIG.base_url, 429, CONFIG.api_key, {}, None)):
        def fail(*args):
            raise failure
        with pytest.raises(vision.VisionError) as exc:
            vision.recognize(CONFIG, image, "image/png", fail)
        assert CONFIG.api_key not in str(exc.value)
    with pytest.raises(vision.VisionError, match="JSON"):
        vision.recognize(CONFIG, image, "image/png", lambda *_: b"not-json private-key")


def test_foreground_refusal_falls_back_to_app_window(tmp_path, monkeypatch):
    user32 = Mock()
    user32.EnumWindows.side_effect = lambda visit, param: visit(42, param)
    user32.IsWindowVisible.return_value = True
    user32.GetClassNameW.side_effect = lambda hwnd, buf, size: setattr(buf, "value", "Chrome_WidgetWin_1")
    user32.GetWindowTextW.side_effect = lambda hwnd, buf, size: setattr(buf, "value", "报销看板 · 报销台")
    user32.IsIconic.return_value = False
    user32.SetForegroundWindow.return_value = 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: user32, raising=False)
    if not hasattr(ctypes, "WINFUNCTYPE"):
        monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)

    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
    browser = tmp_path / "Microsoft/Edge/Application/msedge.exe"
    browser.parent.mkdir(parents=True)
    browser.touch()
    launch = Mock()
    monkeypatch.setattr(desktop_app.subprocess, "Popen", launch)

    assert desktop_app._activate_window(False) is False
    user32.SetForegroundWindow.assert_called_once_with(42)
    url = "http://127.0.0.1:8000/"
    desktop_app.open_window(url)
    launch.assert_called_once_with([browser, "--app=" + url])


class MemoryRegistry:
    value = None

    def read(self):
        return self.value

    def write(self, value):
        self.value = value


def test_autostart_roundtrip_in_isolated_registry():
    reg = MemoryRegistry()
    reg.value = "obsolete command"
    assert not autostart.is_enabled(reg)
    autostart.set_enabled(True, reg)
    assert autostart.is_enabled(reg) and str(Path(autostart.__file__).resolve().parents[1]) in reg.value
    assert "wscript.exe" in reg.value and "启动报销台.vbs" in reg.value
    autostart.set_enabled(False, reg)
    autostart.set_enabled(False, reg)
    assert reg.value is None and not autostart.is_enabled(reg)


def test_multisize_ico_offsets_mask_and_native_decoder(tmp_path):
    raw = Path(autostart.__file__).with_name("reimburse.ico").read_bytes()
    public = Path(autostart.__file__).resolve().parents[1] / "frontend/public"
    assert raw == (public / "favicon.ico").read_bytes()
    sizes = (256, 128, 64, 48, 32, 24, 20, 16)
    assert struct.unpack_from("<HHH", raw) == (0, 1, len(sizes))
    end = 6 + 16 * len(sizes)
    for i, size in enumerate(sizes):
        w, h, _, _, planes, bits, length, start = struct.unpack_from("<BBBBHHII", raw, 6 + 16 * i)
        assert (w, h, planes, bits, start) == (size % 256, size % 256, 1, 32, end)
        if size == 256:
            assert raw[start:start + 8] == b"\x89PNG\r\n\x1a\n"
            assert struct.unpack_from(">II", raw, start + 16) == (size, size)
        else:
            assert struct.unpack_from("<Iii", raw, start) == (40, size, 2 * size)
            assert length == 40 + 4 * size * size + 4 * ((size + 31) // 32) * size
        end += length
    assert end == len(raw)
    if os.name == "nt":
        from ctypes import wintypes as wt
        from desktop.tray import bind
        user = ctypes.WinDLL("user32", use_last_error=True)
        load = bind(user, "LoadImageW", wt.HANDLE, wt.HANDLE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT)
        destroy = bind(user, "DestroyIcon", wt.BOOL, wt.HANDLE)
        path = tmp_path / "icon.ico"
        path.write_bytes(raw)
        for size in sizes:
            handle = load(None, str(path), 1, size, size, 0x10)
            assert handle and destroy(handle)


def test_audit_uses_bundled_evidence_even_with_mit_metadata(tmp_path):
    info = tmp_path / "sample-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.4\nName: sample\nVersion: 1\nLicense-Expression: MIT\n")
    notice = info / "LICENSE.external"
    notice.write_text("GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3")
    (info / "RECORD").write_text(f"{info.name}/METADATA,,\n{info.name}/{notice.name},,\n")
    audit = Audit()
    audit.distribution(PathDistribution(info), "runtime")
    assert any("sample" in e and notice.name in e for e in audit.errors)
    audit.sbom("parent", {"bomFormat": "CycloneDX", "components": [
        {"name": "inner", "licenses": [{"expression": "MIT AND GPL-3.0-only"}]},
        {"name": "permissive", "licenses": [{"expression": "(MIT OR Apache-2.0) AND Unicode-3.0"}]}]}, "runtime")
    audit.frontend({"packages": {"node_modules/dev": {"dev": True, "license": "LGPL-2.1-only"},
                                 "node_modules/runtime": {"license": "ISC"}}})
    (tmp_path / "module.py").write_text("from fitz import Document\n")
    audit.sources(tmp_path)
    assert all(any(tag in e for e in audit.errors) for tag in ("inner", "dev:", "runtime:", "fitz"))
    assert all("permissive" not in e for e in audit.errors)


@pytest.mark.parametrize(("expression", "selected"), [
    ("MIT OR LGPL-2.1", "MIT"),
    ("MIT AND LGPL-2.1", None),
    ("LGPL-2.1-only", None),
    ("(GPL-3.0-only OR Apache-2.0) AND (LGPL-2.1-only OR BSD-3-Clause)", "Apache-2.0 AND BSD-3-Clause"),
    ("GPL-3.0-only AND MIT OR BSD-2-Clause", "BSD-2-Clause"),
    ("MIT OR LGPL-2.1 WITH", None),
])
def test_spdx_selection_through_metadata(tmp_path, expression, selected):
    info = tmp_path / "example-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Name: example\nVersion: 1\nLicense-Expression: {expression}\n")
    (info / "RECORD").write_text(f"{info.name}/METADATA,,\n")
    audit = Audit()
    audit.distribution(PathDistribution(info), "runtime")
    assert audit.components[-1]["license"] == expression
    assert audit.components[-1]["selected_license"] == selected
    assert bool(audit.errors) == (selected is None)


@pytest.mark.parametrize("manual", [True, False])
def test_failed_enhancement_keeps_known_invoice_and_zero_amount(manual):
    from datetime import date
    from backend.core.capture import merge_background_parse
    from backend.core.models import InvoiceRecord, SourceFile

    bill = InvoiceRecord(invoice_no="0" * 20, amount_cents=0, issue_date=date(2026, 11, 30))
    current = SourceFile(role="invoice", status="parsed", manual_role=manual, invoice=bill, amount_cents=0,
                         event_date=bill.issue_date, sha256="a" * 64, format="png", original_name="bill.png")
    local = SourceFile(sha256=current.sha256, format="png", original_name="bill.png", llm_error="远端超时")
    merged = merge_background_parse(current, local)
    assert merged.role == "invoice" and merged.invoice == bill and merged.status == "parsed"
    assert merged.amount_cents == 0 and merged.event_date == bill.issue_date and merged.llm_error == "远端超时"


def test_audit_historical_mapping_exception_requires_owner_path_and_clean_notice(tmp_path):
    info = tmp_path / "pypdf-1.dist-info"
    info.mkdir()
    codec = tmp_path / "pypdf/_codecs"
    codec.mkdir(parents=True)
    for name in ("symbol.py", "unlisted.py"):
        (codec / name).write_text("# products supporting the Unicode Standard\n")
    (info / "RECORD").write_text("pypdf/_codecs/symbol.py,,\npypdf/_codecs/unlisted.py,,\n")
    for owner in ("pypdf", "other"):
        (info / "METADATA").write_text(f"Name: {owner}\nVersion: 1\nLicense-Expression: MIT\n")
        audit = Audit()
        audit.distribution(PathDistribution(info), "runtime")
        assert len(audit.allowed_data) == int(owner == "pypdf")
        assert any("unlisted.py" in msg for msg in audit.errors)
    (info / "METADATA").write_text("Name: pypdf\nVersion: 1\nLicense-Expression: MIT\n")
    (codec / "symbol.py").write_text("# products supporting the Unicode Standard\n# LGPL-3.0-only\n")
    audit = Audit()
    audit.distribution(PathDistribution(info), "runtime")
    assert not audit.allowed_data and any("symbol.py" in msg and "GPL" in msg for msg in audit.errors)


def test_worker_shutdown_has_a_deadline_and_cannot_start_duplicate():
    from threading import Event
    from time import monotonic
    from backend.infra.worker import RecognitionWorker
    entered, release = Event(), Event()
    class SlowRunner:
        def process_next_job(self):
            entered.set()
            release.wait(2)
            return False
    worker = RecognitionWorker(SlowRunner())
    worker.start()
    try:
        assert entered.wait(1)
        started = monotonic()
        worker.stop(timeout=.02)
        thread = worker._thread
        assert monotonic() - started < .5 and thread.is_alive()
        worker.start()
        assert worker._thread is thread
    finally:
        release.set()
        worker.stop()
    assert worker._thread is None
