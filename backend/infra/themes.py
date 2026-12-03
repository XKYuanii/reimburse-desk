"""Workspace-local appearance settings and content-addressed user images."""
import hashlib
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import RLock
from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field, ValidationInfo, field_validator, model_validator

from backend.core.models import Digest, Model
from desktop.icon import ICO_SIZES, render_frames
from .filestore import FileStore

MAX_IMAGE = 10 * 1024 * 1024
MAX_ICON_PNG = 2 * 1024 * 1024
ASSET_ID = re.compile(r"[a-f0-9]{64}")


Preset = Literal["warm-craft", "classic-cobalt", "custom", "slate-mist", "graphite-gray", "tomori-mist", "anon-sakura", "rana-matcha", "soyo-amber", "taki-indigo"]
DEFAULT_RECENTS = ("warm-craft", "anon-sakura", "tomori-mist", "custom")
Mode = Literal["light", "dark", "system", "schedule"]
ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class BackgroundConfig(Model):
    model_config = ConfigDict(strict=True)
    source: Literal["builtin", "asset", "none"] = "builtin"
    slot: Literal["sidebar", "canvas"] = "sidebar"
    asset_id: Digest | None = None
    opacity: float = Field(default=0.15, ge=0.05, le=0.45)
    blur: float = Field(default=0, ge=0, le=20)

    @model_validator(mode="after")
    def require_asset(self):
        if self.source == "asset" and self.asset_id is None:
            raise ValueError("请选择背景图片")
        return self


def default_backgrounds():
    return {preset: BackgroundConfig(source="none" if preset in ("warm-craft", "classic-cobalt", "custom", "slate-mist", "graphite-gray") else "builtin")
            for preset in get_args(Preset)}


class Appearance(Model):
    model_config = ConfigDict(strict=True)
    preset: Preset = "warm-craft"
    mode: Mode = "system"
    dark_start: ClockTime = "22:00"
    dark_end: ClockTime = "07:00"
    custom_accent: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")] = "#7AB3A6"
    clean_office_mode: bool = False
    preset_backgrounds: dict[Preset, BackgroundConfig] = Field(default_factory=default_backgrounds)

    @model_validator(mode="after")
    def check_dark_period(self):
        if self.dark_start == self.dark_end:
            raise ValueError("开始时间和结束时间须不同")
        return self

    @model_validator(mode="before")
    @classmethod
    def migrate_background(cls, value):
        if not isinstance(value, dict):
            return value
        data = value.copy()
        for field in ("companion_enabled", "companion_asset_id", "companion_label"):
            data.pop(field, None)
        legacy = {key: data.pop("background_" + key) for key in ("slot", "asset_id", "opacity", "blur")
                  if "background_" + key in data}
        preset = data.get("preset", "warm-craft")
        if legacy and "preset_backgrounds" not in data and isinstance(preset, str):
            slot = legacy.get("slot", "none")
            legacy["source"] = "asset" if slot != "none" and legacy.get("asset_id") else "none"
            legacy["slot"] = "sidebar" if slot == "none" else slot
            data["preset_backgrounds"] = {preset: legacy}
        return data

    @field_validator("preset_backgrounds")
    @classmethod
    def complete_backgrounds(cls, backgrounds):
        return default_backgrounds() | backgrounds


class Profile(Appearance):
    name: str = Field(min_length=1, max_length=80)


class Theme(Appearance):
    recent_presets: list[Preset] = Field(default_factory=lambda: list(DEFAULT_RECENTS), validate_default=True)
    app_icon_asset_id: Digest | None = None
    saved_profiles: list[Profile] = Field(default_factory=list, max_length=100)

    @field_validator("recent_presets")
    @classmethod
    def recent_first(cls, recent, info: ValidationInfo):
        return list(dict.fromkeys([info.data.get("preset", "warm-craft"), *recent, *DEFAULT_RECENTS]))[:4]

    def asset_ids(self):
        if self.app_icon_asset_id:
            yield self.app_icon_asset_id
        for appearance in [self, *self.saved_profiles]:
            for background in appearance.preset_backgrounds.values():
                if background.asset_id:
                    yield background.asset_id


def image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("图片文件头必须是 PNG、JPEG 或 WebP")


class ThemeStore:
    def __init__(self, workspace: Path):
        self.store = FileStore(workspace)
        self.root = self.store.root / "themes"
        self.assets = self.root / "assets"
        self.path = self.root / "theme.json"
        self.lock = RLock()

    def checked(self, path):
        if path.resolve() != path:
            raise ValueError("主题存储路径发生重定向")
        return path

    def asset(self, digest):
        if not ASSET_ID.fullmatch(digest):
            raise ValueError("主题图片编号无效")
        return self.checked(self.assets / digest)

    def load(self, *, prepare_icon=False):
        try:
            theme = Theme.model_validate_json(self.checked(self.path).read_bytes())
        except FileNotFoundError:
            return Theme()
        # Older workspaces only have the original upload. Build once on the
        # desktop's first GET. Keep a damaged preference editable for reset.
        if prepare_icon and theme.app_icon_asset_id and os.name == "nt":
            with self.lock:
                try:
                    self.prepare_icon(theme.app_icon_asset_id)
                except (OSError, ValueError):
                    pass
        return theme

    def prepare_icon(self, digest, decoded_webp=None):
        source = self.asset(digest)
        target = self.checked(self.root / "icons" / digest)
        frames = [self.checked(target / f"{size}.png") for size in ICO_SIZES]
        if all(frame.is_file() for frame in frames):
            return
        self.read(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as work:
            stage = Path(work) / "frames"
            stage.mkdir()
            if decoded_webp is not None:
                source = Path(work) / "decoded.png"
                source.write_bytes(decoded_webp)
            render_frames(source, stage)
            if target.exists():
                for frame in frames:
                    (stage / frame.name).replace(frame)
            else:
                stage.rename(target)

    @staticmethod
    def publish(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            staging = Path(tmp.name)
        try:
            staging.write_bytes(content)
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)

    def save(self, theme):
        with self.lock:
            if any(not self.asset(digest).is_file() for digest in theme.asset_ids()):
                raise ValueError("所选主题图片不存在")
            if theme.app_icon_asset_id:
                if theme.app_icon_asset_id != self.load().app_icon_asset_id:
                    self.read(theme.app_icon_asset_id)
                if os.name == "nt":
                    self.prepare_icon(theme.app_icon_asset_id)
            self.publish(self.checked(self.path), theme.model_dump_json(indent=2).encode())
            return theme

    def add(self, data, decoded_webp=None):
        if len(data) > MAX_IMAGE:
            raise ValueError("单张主题图片上限为 10 MiB")
        mime = image_type(data)
        if decoded_webp is not None and (
            mime != "image/webp" or len(decoded_webp) > MAX_ICON_PNG or
            image_type(decoded_webp) != "image/png" or decoded_webp[16:24] != (512).to_bytes(4, "big") * 2
        ):
            raise ValueError("WebP 图标预览必须为 512 像素的 PNG")
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            self.publish(self.asset(digest), data)
            if decoded_webp is not None and os.name == "nt":
                self.prepare_icon(digest, decoded_webp)
        return {"asset_id": digest, "media_type": mime, "size": len(data)}

    def list_assets(self):
        with self.lock:
            if not self.checked(self.assets).exists():
                return []
            result = []
            for path in sorted(self.assets.iterdir()):
                if ASSET_ID.fullmatch(path.name) and self.asset(path.name).is_file():
                    with path.open("rb") as f:
                        result.append({"asset_id": path.name, "media_type": image_type(f.read(12)),
                                       "size": os.fstat(f.fileno()).st_size})
            return result

    def read(self, digest):
        with self.lock, self.asset(digest).open("rb") as f:
            data = f.read(MAX_IMAGE + 1)
        if len(data) > MAX_IMAGE or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("主题图片校验失败")
        return data, image_type(data)

    def delete(self, digest):
        with self.lock:
            path = self.asset(digest)
            if digest in self.load().asset_ids():
                raise ValueError("图片正在被主题或已保存组合使用")
            if not path.is_file():
                raise FileNotFoundError
            cache = self.checked(self.root / "icons" / digest)
            if cache.is_dir():
                for size in ICO_SIZES:
                    self.checked(cache / f"{size}.png").unlink(missing_ok=True)
                cache.rmdir()
            self.store.unlink(path)

