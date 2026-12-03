"""Authorize workspace requests before FastAPI reads multipart bodies."""

import re
from threading import BoundedSemaphore
from fastapi import HTTPException, Request

from fastapi.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse

from backend.infra.service import DeviceAuthError
from backend.infra.backup import MAX_ARCHIVE
from backend.infra import material_archive
from backend.infra.themes import MAX_ICON_PNG, MAX_IMAGE

MAX_UPLOAD = 32 * 1024 * 1024
TAURI_ORIGINS = ("http://tauri.localhost", "https://tauri.localhost", "tauri://localhost")
DEV_ORIGINS = ("http://127.0.0.1:5173", "http://localhost:5173")


def _direct_loopback(scope, headers):
    peer = scope.get("client")
    if not peer or peer[0] not in {"127.0.0.1", "::1"}:
        return False
    if not re.fullmatch(r"(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?", headers.get("host", ""), re.I):
        return False
    return not any(k in {"forwarded", "x-real-ip"} or k.startswith(("x-forwarded-", "tailscale-")) for k in headers)


def require_local(request: Request):
    if not _direct_loopback(request.scope, request.headers):
        raise HTTPException(403, "请在 Windows 本机通过回环地址管理设置和备份")


class WorkspaceAccess:
    def __init__(self, app, origins):
        self.app = app
        self.origins = origins
        self.verify_upload = BoundedSemaphore(1)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/")
        headers = Headers(scope=scope)
        local = _direct_loopback(scope, headers)
        exchange = path == "/api/devices/exchange" and scope["method"] == "POST"
        admin = not exchange and (path.startswith("/api/devices/") or path in {"/api/devices", "/api/captures/process"})
        admin |= path in {"/api/settings", "/api/clipboard/paste", "/api/sync-state"} or path.startswith(("/api/settings/", "/api/backup/"))
        admin |= path == "/api/theme" or path.startswith("/api/theme/")
        admin |= path in {"/api/bundle/suggestions/assist-state", "/api/bundle/suggestions/llm-analyze"}
        capture = path == "/api/capture"
        reprocess = bool(re.fullmatch(r"/api/files/[a-f0-9]{64}/reprocess", path))
        verify = path == "/api/backup/verify" and scope["method"] == "POST"
        theme_upload = path == "/api/theme/assets" and scope["method"] == "POST"
        archive = path == "/api/files/import-archive"
        bounded = capture or reprocess or exchange or verify or theme_upload or archive or path == "/api/files"

        async def reject(status, detail, **fields):
            response = JSONResponse({"detail": detail, **fields}, status_code=status, headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)

        state = scope["app"].state
        for header, expected in (("x-reimburse-instance", state.instance_token),
                                 ("x-reimburse-workspace", state.workspace_id)):
            if any(value != expected for value in headers.getlist(header)):
                return await reject(409, "工作区或服务实例已变更，请重新打开报销台或刷新窗口。",
                                    code="workspace_instance_changed")
        if admin and not local:
            return await reject(403, "请在 Windows 本机通过回环地址管理设备和任务")
        origin = headers.get("origin")
        same_origin = origin == f"{scope['scheme']}://{headers.get('host', '')}"
        if origin and origin not in self.origins and (origin in DEV_ORIGINS or (local and not same_origin)):
            return await reject(403, "请通过同源页面操作")
        token = headers.get("x-device-token")
        if token is None and "authorization" in headers:
            scheme, _, value = headers["authorization"].partition(" ")
            token = value.strip() if scheme.lower() == "bearer" else ""
        if not (admin or exchange) and (capture or not local or token is not None):
            try:
                service = scope["app"].state.service
                device = await run_in_threadpool(service.authenticate_device, token)
                scope.setdefault("state", {})["device_id"] = device.device_id
            except DeviceAuthError as exc:
                return await reject(401, str(exc))

        # Bound the entire multipart stream as well as each file. This also covers
        # chunked uploads and surplus parts that the endpoint would otherwise ignore.
        limit = 4096 if exchange else (2 if capture else 1) * MAX_UPLOAD + 128 * 1024
        if verify:
            limit = MAX_ARCHIVE + 128 * 1024
        if archive:
            limit = material_archive.MAX_ARCHIVE + 128 * 1024
        if theme_upload:
            limit = MAX_IMAGE + MAX_ICON_PNG + 128 * 1024
        length = headers.get("content-length", "")
        if bounded and length.isdecimal() and int(length) > limit:
            return await reject(413, "上传总量超过限制")
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                # Starlette closes partly spooled files on multipart errors.
                raise MultiPartException("上传总量超过限制")
            return message

        async def private_response(message):
            if message["type"] == "http.response.start":
                if received > limit:
                    message["status"] = 413
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        if verify and not self.verify_upload.acquire(blocking=False):
            return await reject(429, "已有备份正在上传或校验，请稍后重试")
        try:
            await self.app(scope, bounded_receive if bounded else receive, private_response)
        finally:
            if verify:
                self.verify_upload.release()
