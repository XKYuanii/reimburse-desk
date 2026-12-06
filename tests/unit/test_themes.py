import asyncio
import hashlib
import json
import os
import re
import struct
import subprocess
from io import BytesIO
from pathlib import Path
from typing import get_args
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from backend.core.models import ExpenseAttachment, ExpenseFields
from backend.infra.themes import MAX_IMAGE, BackgroundConfig, Preset, Profile, Theme, ThemeStore
from backend.main import create_app
from desktop.icon import ICO_SIZES, png_bytes
from desktop.paths import workspace_tag


@pytest.mark.parametrize("preset", get_args(Preset))
@pytest.mark.parametrize("mode", ["light", "dark"])
def test_theme_text_contrast(preset, mode):
    css = (Path(__file__).resolve().parents[2] / "frontend/src/theme/tokens.css").read_text("utf-8")
    tokens = {}
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css):
        root = selectors.split(",")[0]
        if "[data-mode=dark]" in root and mode == "light":
            continue
        if "[data-preset=" in root and f"[data-preset={preset}]" not in root:
            continue
        tokens.update(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body))
    if preset != "warm-craft":
        assert f":root[data-preset={preset}]" in css

    def color(token, background=None):
        value = tokens[token]
        reference = re.fullmatch(r"var\((--[\w-]+)(?:,(#[\da-fA-F]{6}))?\)", value)
        if reference:
            name, fallback = reference.groups()
            if name in tokens:
                return color(name, background)
            value = fallback
        rgba = re.fullmatch(r"rgba\((\d+),(\d+),(\d+),([\d.]+)\)", value)
        if rgba:
            r, g, b, alpha = map(float, rgba.groups())
            return tuple(a * alpha + base * (1 - alpha) for a, base in zip((r, g, b), color(background)))
        assert re.fullmatch(r"#[\da-fA-F]{6}", value), (token, value)
        return bytes.fromhex(value[1:])

    def luminance(token, background=None):
        channels = [v / 255 for v in color(token, background)]
        linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
        return sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))

    pairs = [
        ("--ink-primary", ["--surface-canvas", "--surface-card", "--surface-sidebar", "--surface-subtle"]),
        ("--ink-secondary", ["--surface-card", "--surface-subtle", "--surface-sidebar"]),
        ("--accent-fg", ["--accent"]),
        ("--accent-ink", ["--surface-canvas", "--surface-card", "--surface-subtle"]),
        ("--ink-muted", ["--surface-card", "--surface-canvas", "--surface-sidebar", "--surface-titlebar",
                         "--surface-subtle", "--accent-soft"]),
        ("--status-warn-fg", ["--surface-card", "--surface-canvas", "--surface-subtle", "--status-warn-bg"]),
        ("--status-danger-fg", ["--surface-card", "--status-danger-bg"]),
    ]
    if preset == "classic-cobalt":
        pairs.extend([("--accent-fg", ["--accent-hover"]), ("--accent-ink", ["--accent-soft"]),
                      ("--ink-secondary", ["--surface-titlebar"])])
    for ink, surfaces in pairs:
        for surface in surfaces:
            low, high = sorted([luminance(ink), luminance(surface, "--surface-card")])
            ratio = (high + .05) / (low + .05)
            assert ratio >= 4.5, (preset, mode, ink, surface, ratio)


def test_cobalt_and_legacy_custom_theme_roundtrip(tmp_path):
    store = ThemeStore(tmp_path)
    assert store.load().custom_accent == "#7AB3A6"
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(json.dumps(dict(preset="custom", custom_accent="#175C4A",
                          saved_profiles=[dict(name="旧组合", preset="custom", custom_accent="#DDAAFF")])), "utf-8")
    old = store.load()
    assert old.preset_backgrounds["classic-cobalt"].source == "none"
    store.save(old.model_copy(update={"preset": "classic-cobalt"}))
    saved = store.load()
    assert (saved.preset, saved.custom_accent) == ("classic-cobalt", "#175C4A")
    assert saved.saved_profiles[0].custom_accent == "#DDAAFF"


def test_workspace_theme_lifecycle_and_financial_export(tmp_path, xml):
    app = create_app(tmp_path, start_worker=False)
    store = app.state.themes
    data = png_bytes(16)
    asset = store.add(data)
    digest = hashlib.sha256(data).hexdigest()
    assert asset["asset_id"] == digest
    assert store.add(data) == asset and store.list_assets() == [asset]
    assert store.read(digest) == (data, "image/png")
    icon = store.add(png_bytes(32))["asset_id"]
    profile = Profile(name="个人", preset="anon-sakura",
                      preset_backgrounds={"anon-sakura": BackgroundConfig(source="asset", asset_id=digest)})
    theme = Theme(saved_profiles=[profile], app_icon_asset_id=icon)
    store.save(theme)
    assert ThemeStore(tmp_path).load() == theme
    frames = tmp_path / "themes" / "icons" / icon
    if os.name == "nt":
        assert {p.name for p in frames.iterdir()} == {f"{size}.png" for size in ICO_SIZES}
        for size in ICO_SIZES:
            assert struct.unpack_from(">II", (frames / f"{size}.png").read_bytes(), 16) == (size, size)
    for referenced in (digest, icon):
        with pytest.raises(ValueError, match="正在"):
            store.delete(referenced)
    service = app.state.service
    service.initialize()
    invoice = xml()
    original, _ = service.import_file(invoice, "发票.xml")
    item = service.create(ExpenseFields(title="材料费", claim_amount_cents=7000))
    service.attach(ExpenseAttachment(expense_id=item.id, sha256=original.sha256))
    with ZipFile(BytesIO(service.export([item.id]))) as financial:
        files = [entry.filename for entry in financial.infolist() if not entry.is_dir()]
        assert len(files) == 2 and "报销清单.xlsx" in files
        assert financial.read(next(path for path in files if path.endswith(".xml"))) == invoice
    store.save(Theme())
    store.delete(digest)
    store.delete(icon)
    assert not frames.exists()
    assert not store.list_assets()
    with pytest.raises(ValueError, match="不存在"):
        store.save(theme)


def test_old_settings_and_profiles_migrate_independently_on_save(tmp_path):
    store = ThemeStore(tmp_path)
    digest = store.add(png_bytes(8))["asset_id"]
    old = dict(preset="tomori-mist", mode="dark", background_slot="canvas", background_asset_id=digest,
               background_opacity=0.35, background_blur=12, companion_enabled=True, companion_asset_id="0" * 64)
    old["saved_profiles"] = [dict(name="浅色", preset="anon-sakura", background_asset_id=digest,
                                  background_slot="none", companion_label="旧版")]
    store.path.write_text(json.dumps(old), encoding="utf-8")
    theme = store.load()
    for appearance in [theme, *theme.saved_profiles]:
        assert (appearance.dark_start, appearance.dark_end) == ("22:00", "07:00")
    expected = BackgroundConfig(source="asset", slot="canvas", asset_id=digest, opacity=0.35, blur=12)
    assert theme.preset_backgrounds["tomori-mist"] == expected and theme.mode == "dark"
    assert theme.preset_backgrounds["rana-matcha"].source == "builtin"
    hidden = theme.saved_profiles[0].preset_backgrounds["anon-sakura"]
    assert hidden.source == "none" and hidden.asset_id == digest
    store.save(theme)
    assert "companion_" not in store.path.read_text("utf-8") and ThemeStore(tmp_path).load() == theme


def test_schedule_and_profile_roundtrip(tmp_path):
    store = ThemeStore(tmp_path)
    profile = Profile(name="晚间", mode="schedule", dark_start="18:00", dark_end="23:00")
    theme = Theme(mode="schedule", saved_profiles=[profile])
    store.save(theme)
    assert ThemeStore(tmp_path).load() == theme
    for value in ["7:00", "２２:００", "24:00", "23:60", "", " 09:00", "09:00:00", "09:00\n"]:
        with pytest.raises(ValidationError):
            Theme(mode="schedule", dark_start=value)
        with pytest.raises(ValidationError):
            Profile(name="晚间", dark_end=value)
    with pytest.raises(ValidationError, match="开始时间和结束时间须不同"):
        Theme(saved_profiles=[{"name": "晚间", "dark_start": "07:00"}])
    with pytest.raises(ValidationError, match="开始时间和结束时间须不同"):
        Theme(mode="schedule", dark_end="22:00")


def test_scheduled_first_paint():
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    subprocess.run(["node", "--test", "tests/appearance.test.mjs"], cwd=frontend, check=True)


def test_switching_members_retains_backgrounds_and_four_recent_presets(tmp_path):
    store = ThemeStore(tmp_path)
    theme = store.load()
    assert theme.recent_presets == ["warm-craft", "anon-sakura", "tomori-mist", "custom"]
    digest = store.add(png_bytes(8))["asset_id"]
    paper = BackgroundConfig(source="asset", slot="canvas", asset_id=digest, opacity=0.45, blur=20)
    for preset in ["soyo-amber", "rana-matcha", "taki-indigo", "rana-matcha"]:
        payload = theme.model_dump()
        payload["preset"] = preset
        if preset == "soyo-amber":
            payload["preset_backgrounds"][preset] = paper
        theme = store.save(Theme.model_validate(payload))
    assert store.load().recent_presets == ["rana-matcha", "taki-indigo", "soyo-amber", "warm-craft"]
    assert theme.preset_backgrounds["soyo-amber"] == paper
    assert theme.preset_backgrounds["rana-matcha"] == BackgroundConfig()
    with pytest.raises(ValueError, match="正在"):
        store.delete(digest)


def test_asset_boundaries(tmp_path):
    store = ThemeStore(tmp_path)
    for bad in [b"GIF89a", b"RIFF1234AVI ", b"\xff\xd8", bytes(MAX_IMAGE + 1)]:
        with pytest.raises(ValueError):
            store.add(bad)
    for bad in ["../settings.json", "a" * 63, "A" * 64]:
        with pytest.raises(ValueError):
            store.read(bad)
    for invalid in [{"background_opacity": 0.46}, {"background_blur": -1}, {"app_icon_asset_id": "../icon"},
                    {"preset_backgrounds": {"soyo-amber": {"source": "asset"}}},
                    {"preset_backgrounds": {"taki-indigo": {"blur": 21}}},
                    {"preset_backgrounds": {"tomori-mist": {"opacity": 0.04}}},
                    {"saved_profiles": [{"name": "个人", "background_asset_id": "../icons"}]}]:
        with pytest.raises(ValidationError):
            Theme(**invalid)


@pytest.mark.skipif(os.name != "nt", reason="Windows native icon cache")
def test_icon_decode_failure_preserves_previous_selection(tmp_path):
    store = ThemeStore(tmp_path)
    good = store.add(png_bytes(64))["asset_id"]
    store.save(Theme(app_icon_asset_id=good))
    bad = store.add(b"\x89PNG\r\n\x1a\ninvalid")["asset_id"]
    with pytest.raises(ValueError, match="解码"):
        store.save(Theme(app_icon_asset_id=bad))
    assert store.load().app_icon_asset_id == good
    assert not (store.root / "icons" / bad).exists()


@pytest.fixture
def request_api(tmp_path):
    app = create_app(tmp_path, start_worker=False)

    async def request(path, origin="http://tauri.localhost", peer="127.0.0.1", method="GET",
                      body=b"", mime="application/json", extra_headers=()):
        messages = []
        async def send(message):
            messages.append(message)
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}
        headers = [(b"host", b"127.0.0.1:8000"), (b"origin", origin.encode()),
                   (b"access-control-request-method", b"PUT"), (b"content-type", mime.encode()),
                   (b"content-length", str(len(body)).encode()), *extra_headers]
        await app({"type": "http", "http_version": "1.1", "scheme": "http", "method": method,
                   "path": path, "query_string": b"", "client": (peer, 1234), "headers": headers},
                  receive, send)
        return messages[0]["status"], dict(messages[0]["headers"]), messages[-1]["body"]
    return lambda *args, **kwargs: asyncio.run(request(*args, **kwargs))


def test_theme_routes_detect_mime_and_reject_missing_profile_assets(request_api, tmp_path):
    endpoint = "/api/theme/assets"
    data = png_bytes(8)
    form = (b'--test\r\nContent-Disposition: form-data; name="file"; filename="fake.jpg"\r\n'
            b'Content-Type: image/jpeg\r\n\r\n' + data + b'\r\n--test--\r\n')
    status, _, receipt = request_api(endpoint, method="POST", body=form, mime="multipart/form-data; boundary=test")
    assert status == 201
    path = endpoint + "/" + json.loads(receipt)["asset_id"]
    status, headers, image = request_api(path)
    assert (status, headers[b"content-type"], image) == (200, b"image/png", data)
    workspace = (b"x-reimburse-workspace", workspace_tag(tmp_path).encode())
    for guard in ([(b"x-reimburse-instance", b"old"), workspace], [(b"x-reimburse-workspace", b"")],
                  [workspace, (b"x-reimburse-workspace", b"another")]):
        status, _, body = request_api(path, extra_headers=guard)
        assert status == 409 and json.loads(body)["code"] == "workspace_instance_changed"
    assert json.loads(request_api(endpoint)[2]) == [json.loads(receipt)]
    for invalid in ({"app_icon_asset_id": "0" * 64},
                    {"saved_profiles": [{"name": "custom", "background_asset_id": "0" * 64}]}):
        assert request_api("/api/theme", method="PUT", body=json.dumps(invalid).encode())[0] == 422
    icon = json.loads(receipt)["asset_id"]
    assert request_api("/api/theme", method="PUT", body=json.dumps({"app_icon_asset_id": icon}).encode())[0] == 200
    assert json.loads(request_api("/api/theme")[2])["app_icon_asset_id"] == icon
    assert request_api(path, peer="192.168.1.2")[0] == 403
    assert request_api(path, method="DELETE")[0] == 422
    assert request_api("/api/theme", method="PUT", body=b'{"app_icon_asset_id":null}')[0] == 200
    (tmp_path / "themes" / "assets" / icon).write_bytes(png_bytes(16))
    assert request_api("/api/theme", method="PUT", body=json.dumps({"app_icon_asset_id": icon}).encode())[0] == 422
    assert request_api(path, method="DELETE")[0] == 204
    assert request_api(path)[0] == 404


def test_health_identity_cors_and_remote_privacy(tmp_path, request_api):

    for origin in ("tauri://localhost", "https://tauri.localhost", "http://tauri.localhost",
                   "http://localhost:5173", "http://127.0.0.1:5173"):
        status, headers, body = request_api("/api/health", origin)
        assert status == 200 and headers[b"access-control-allow-origin"].decode() == origin
        assert json.loads(body).items() >= {"app": "reimburse-desk", "version": "1.1.0",
                                           "workspace_id": workspace_tag(tmp_path)}.items()
        assert request_api("/api/theme", origin, method="OPTIONS")[0] == 200
    assert request_api("/api/theme", "https://foreign.example")[0] == 403
    assert request_api("/api/theme/assets", "http://tauri.localhost", "192.168.1.2")[0] == 403

