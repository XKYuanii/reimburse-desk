"""Machine-local preferences. settings.json contains a secret and must stay user-private."""
import csv
import ipaddress
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Literal
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator

from backend.core.models import Model


class StrictSettings(Model):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class EndpointChanged(ValueError):
    pass


class DesktopSettings(StrictSettings):
    listen_lan: bool = False
    port: int = Field(default=8000, ge=1, le=65535)


VIRTUAL_NETWORK = ipaddress.IPv4Network("198.18.0.0/15")
VIRTUAL_HINT = "端点解析到虚拟地址，请在高级连接设置开启虚拟地址兼容，或改用真实 DNS 解析后直连或使用本机代理"
PROTOCOL_PATH = {"chat_completions": "/chat/completions", "responses": "/responses"}


class VisionError(ValueError):
    """Safe to persist in a receipt. Never include request/response text."""
    code: str | None = None


class VirtualEndpointError(VisionError):
    code = "model_endpoint_virtual_ip"

    def __init__(self):
        super().__init__(VIRTUAL_HINT)


def public_address(host, allow_virtual_ip=False):
    ip = ipaddress.ip_address(host)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip in VIRTUAL_NETWORK:
        return allow_virtual_ip
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class ModelEndpoint(StrictSettings):
    enabled: bool = False
    api_protocol: Literal["chat_completions", "responses"] = "chat_completions"
    allow_virtual_ip: bool = False
    proxy_url: str = ""
    base_url: str = Field(default="", max_length=2048)
    model: str = Field(default="", max_length=256)
    api_key: str = Field(default="", max_length=4096, repr=False)
    timeout_seconds: int = Field(default=30, ge=1, le=120)

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value, info: ValidationInfo):
        if not value:
            return value
        if any(ord(c) < 33 or ord(c) > 126 for c in value) or any(c in value for c in "\\?#%"):
            raise ValueError("端点包含非法字符")
        url = urlsplit(value)
        host = url.hostname
        legacy = cls is LLMSettings and (info.context or {}).get("read_legacy")
        if url.scheme != "https" and not (url.scheme == "http" and legacy):
            raise ValueError("远端服务仅支持 HTTPS，请将端点升级为 https://")
        if (not host or url.username is not None
                or url.password is not None or url.port == 0):
            raise ValueError("端点须为无凭据的 HTTPS URL")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            public = bool(re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host, re.I))
            public &= not host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
        else:
            public = public_address(host, info.data.get("allow_virtual_ip", False))
            if not public and ip in VIRTUAL_NETWORK:
                raise VirtualEndpointError()
        if not public:
            raise ValueError("端点须使用公网域名或地址")
        base = value.rstrip("/")
        context = info.context or {}
        if not url.path.strip("/") and not context.get("load_from_disk") and base != context.get(cls.__name__):
            return base + "/v1"
        return base

    @field_validator("proxy_url")
    @classmethod
    def validate_proxy(cls, value):
        if value and (not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", value)
                      or not 1 <= int(value.rsplit(":", 1)[1]) <= 65535):
            raise ValueError("本机代理须为 http://127.0.0.1:端口 或 http://localhost:端口")
        return value

    @property
    def request_endpoint(self):
        url = urlsplit(self.base_url)
        host = url.hostname or ""
        authority = f"[{host}]" if ":" in host else host
        if url.port and url.port != 443:
            authority += f":{url.port}"
        path = url.path.rstrip("/")
        for suffix in PROTOCOL_PATH.values():
            if path.endswith(suffix):
                path = path[:-len(suffix)]
                break
        return url._replace(netloc=authority, path=path + PROTOCOL_PATH[self.api_protocol]).geturl()

    @field_validator("api_key")
    @classmethod
    def header_safe(cls, value):
        if any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise ValueError("密钥格式无效")
        return value

    @model_validator(mode="after")
    def configured(self):
        if self.enabled and not (self.base_url and self.model.strip()):
            raise ValueError("启用大模型需要端点和模型名")
        return self


class LLMSettings(ModelEndpoint):
    send_payment_images: bool = False
    send_detail_images: bool = True
    send_invoice_images: bool = False


class TextLLMSettings(ModelEndpoint):
    bundle_assist_enabled: bool = False
    monthly_max_calls: int = Field(default=200, ge=0, le=100000)
    max_input_chars: int = Field(default=4000, ge=1, le=32000)


class Settings(StrictSettings):
    desktop: DesktopSettings = DesktopSettings()
    llm: LLMSettings = LLMSettings()
    text_llm: TextLLMSettings = TextLLMSettings()

    def client_patch(self, changes):
        changes = dict(changes)
        for group in ("llm", "text_llm"):
            if isinstance(changes.get(group), dict):
                patch = changes[group] = dict(changes[group])
                if "expected_base_url" in patch or "api_key" in patch:
                    expected = patch.pop("expected_base_url", patch.get("base_url"))
                    if expected != getattr(self, group).base_url:
                        raise EndpointChanged("模型端点已变更或尚未确认，请刷新设置并重新输入密钥")
        return self.patched(changes)

    def public(self):
        view = self.model_dump(exclude={"llm": {"api_key"}, "text_llm": {"api_key"}})
        view["text_llm"]["has_api_key"] = bool(self.text_llm.api_key)
        key = self.llm.api_key
        view["llm"].update(has_api_key=bool(key), api_key_mask=("****" + (key[-4:] if len(key) > 4 else "")) if key else "")
        return view

    def patched(self, changes):
        if not isinstance(changes, dict) or changes.keys() - {"desktop", "llm", "text_llm"}:
            raise ValueError("设置字段无效")
        values = self.model_dump()
        for group, updates in changes.items():
            if not isinstance(updates, dict):
                raise ValueError("设置分组无效")
            values[group].update(updates)
            if group in ("llm", "text_llm"):
                url = values[group]["base_url"]
                moved = isinstance(url, str) and url.rstrip("/") != getattr(self, group).base_url
                if (moved and "api_key" not in updates) or values[group]["api_key"] is None:
                    values[group]["api_key"] = ""
        try:
            # A disabled, untouched vision endpoint can remain on disk until its
            # owner edits it. Editing or testing that group always requires HTTPS.
            preserve_legacy = "llm" not in changes and not self.llm.enabled
            return Settings.model_validate(values, context={"read_legacy": preserve_legacy,
                "LLMSettings": self.llm.base_url, "TextLLMSettings": self.text_llm.base_url})
        except ValidationError as exc:
            # Never echo submitted values (including keys) in API errors.
            failure = exc.errors(include_input=False)[0]
            if isinstance(failure.get("ctx", {}).get("error"), VirtualEndpointError):
                raise VirtualEndpointError() from None
            message = failure["msg"]
            raise ValueError(f"设置无效：{message}") from None


def _restrict_file(path: Path):
    # mkstemp uses mode 0600 on POSIX. Windows chmod cannot set a DACL.
    if os.name == "nt":
        system = Path(os.environ["SystemRoot"]) / "System32"
        options = dict(check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        row = subprocess.run([system / "whoami.exe", "/user", "/fo", "csv", "/nh"], **options).stdout
        sid = next(csv.reader([row.decode("ascii", errors="replace").strip()]))[-1]
        if not re.fullmatch(r"S-1-(?:[0-9]+-)+[0-9]+", sid):
            raise OSError("无法获取当前用户 SID")
        subprocess.run([system / "icacls.exe", path, "/inheritance:r", "/grant:r", f"*{sid}:F"], **options)


class SettingsStore:
    def __init__(self, root: Path):
        self.path = root / "settings.json"
        self.lock = RLock()

    def load(self):
        try:
            # Expose the old address for repair. Writes and the network boundary
            # separately enforce HTTPS, including when given this loaded object.
            return Settings.model_validate_json(self.path.read_bytes(), context={"read_legacy": True, "load_from_disk": True})
        except FileNotFoundError:
            return Settings()
        except ValidationError:
            raise ValueError("settings.json 无效，请检查本地配置") from None

    def save(self, settings):
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
                path = Path(tmp.name)
            try:
                _restrict_file(path)
                with path.open("wb") as stream:
                    stream.write(settings.model_dump_json(indent=2).encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(path, self.path)
            finally:
                path.unlink(missing_ok=True)

    def update(self, changes):
        with self.lock:
            updated = self.load().patched(changes)
            self.save(updated)
            return updated
