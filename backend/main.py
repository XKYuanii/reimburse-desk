import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from desktop.paths import data_directory, workspace_tag
from desktop.autostart import CustomWorkspaceError

from .api.routes import router
from .api.access import DEV_ORIGINS, TAURI_ORIGINS, WorkspaceAccess
from .infra.themes import ThemeStore
from .infra.db import MissingRecord
from .infra.mdns import MdnsResponder
from .infra.backup import active_workspace, workspace_lease
from .infra.ocr.llm_vision import transport
from .infra.settings import EndpointChanged, VirtualEndpointError
from .infra.ocr import LocalOCR, OCRProvider
from .infra.service import DeviceAuthError, Service, StateConflict
from .infra.worker import RecognitionWorker


def create_app(data_dir: Path | None = None, *, ocr: OCRProvider | None = None,
               font_path: Path | None = None, static_dir: Path | None = None,
               instance_token: str | None = None,
               listen_lan: bool | None = None, start_mdns: bool | None = None,
               start_worker: bool = True, llm_transport=transport, autostart_registry=None) -> FastAPI:
    root = Path(__file__).resolve().parents[1]
    static_dir = (static_dir or root / "frontend" / "dist").resolve()
    data_dir = data_directory(data_dir, static_dir=static_dir)
    if font_path is None and (configured := os.getenv("REIMBURSE_FONT")):
        font_path = Path(configured)
    service = Service(data_dir, LocalOCR() if ocr is None else ocr, font_path, llm_transport=llm_transport)
    worker = RecognitionWorker(service, lease=lambda: workspace_lease(data_dir))
    mdns = MdnsResponder() if listen_lan and start_mdns is not False else None
    if start_worker:
        service.set_wake(worker.wake)

    def _signal_ready():
        ready_name = os.environ.get("REIMBURSE_READY_EVENT")
        if not ready_name or os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.OpenEventW.restype = wintypes.HANDLE
        kernel.SetEvent.argtypes = [wintypes.HANDLE]
        kernel.SetEvent.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenEventW(0x0002, False, ready_name)  # EVENT_MODIFY_STATE
        if handle:
            try:
                kernel.SetEvent(handle)
            finally:
                kernel.CloseHandle(handle)

    @asynccontextmanager
    async def lifespan(app):
        with active_workspace(data_dir):
            service.initialize()
            service.db.set_pool_size(8)
            LocalOCR.retain_pool()
            if start_worker:
                worker.start()
            try:
                if mdns:
                    mdns.start()
                _signal_ready()
                yield
            finally:
                if mdns:
                    mdns.stop()
                if start_worker:
                    worker.stop()
                LocalOCR.release_pool()
                service.db.set_pool_size(0)

    app = FastAPI(title="个人报销", lifespan=lifespan)
    packaged = os.environ.get("REIMBURSE_PACKAGED") == "1"
    origins = TAURI_ORIGINS if packaged else TAURI_ORIGINS + DEV_ORIGINS
    app.state.workspace_id = workspace_tag(data_dir)
    app.state.instance_token = instance_token or os.getenv("REIMBURSE_INSTANCE_TOKEN") or secrets.token_hex(16)
    app.state.dev_reuse = not packaged and instance_token is None
    app.state.service = service
    app.state.themes = ThemeStore(data_dir)
    app.state.listen_lan = listen_lan
    app.state.mdns = mdns
    app.state.worker = worker
    app.state.autostart_registry = autostart_registry
    app.add_middleware(WorkspaceAccess, origins=origins)
    app.add_middleware(CORSMiddleware, allow_origins=origins,
                       allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                       allow_headers=["Content-Type", "X-Device-Token", "Authorization",
                                      "X-Reimburse-Instance", "X-Reimburse-Workspace", "If-None-Match"],
                       expose_headers=["Content-Disposition", "X-Rotation-Version", "X-Upright-SHA256",
                                       "ETag", "X-Workspace-Revision", "X-Expense-Removed"])
    app.include_router(router)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if request.url.path.startswith("/api/settings"):
            return JSONResponse({"detail": "设置请求格式无效"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(DeviceAuthError)
    async def unauthorized(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=401)

    @app.exception_handler(MissingRecord)
    async def missing(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(StateConflict)
    @app.exception_handler(EndpointChanged)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(VirtualEndpointError)
    async def virtual_endpoint(request, exc):
        return JSONResponse({"code": exc.code, "detail": str(exc)}, status_code=422)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(CustomWorkspaceError)
    async def custom_workspace(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def app_icon(request: Request):
        name = request.url.path.rsplit("/", 1)[-1]
        path = data_dir / "icons" / name
        if not path.is_file():
            path = static_dir / name
        try:
            body = path.read_bytes()
        except OSError:
            raise HTTPException(status_code=404) from None
        media_type = "image/vnd.microsoft.icon" if name.endswith(".ico") else "image/png"
        headers = {"Cache-Control": "no-cache", "Content-Length": str(len(body))}
        return Response(b"" if request.method == "HEAD" else body, media_type=media_type, headers=headers)

    for name in ("favicon.ico", "apple-touch-icon.png", "icon-192.png", "icon-512.png"):
        app.add_api_route("/" + name, app_icon, methods=["GET", "HEAD"], include_in_schema=False)
    if static_dir.is_dir():
        @app.get("/capture", include_in_schema=False)
        def capture_page():
            return FileResponse(static_dir / "index.html")

        app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
    return app


def __getattr__(name):
    # Keep the ASGI entry point, without initializing the default workspace
    # when a desktop launcher or a caller imports only the factory.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
