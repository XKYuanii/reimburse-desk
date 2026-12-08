from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4
import sqlite3
import os
import json
from threading import BoundedSemaphore, Lock

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Path as PathParam, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import Field

from backend.core.capture import DeviceName, GroupMode
from backend.core.bundler import transaction_payment
from backend.core.matcher import invoice_index
from backend.core.models import (AutoOrientation, BatchDelete, Category, Cents, Digest, ExpenseAttachment, ExpenseFields,
                                 ExpectedProgress, InvoiceNo, ManualOrientation, OrientationRequest, Mode, InvoiceRecord, Model, PayoutConfirm, PayoutQuery, ProgressChange, Reason, Role, Title, Version)
from backend.infra.db import source, sources
from backend.infra import clipboard, material_archive
from backend.core.itinerary import check_font_license
from backend.infra.backup import MAX_ARCHIVE, backup_filename, create_backup, verify_backup
from backend.infra.documents import PREVIEW_TYPES, system_font
from backend.infra.ocr import LocalOCR, llm_vision
from backend.infra.filestore import is_safe_real_dir
from backend.infra.service import PairingRateLimited, Service
from desktop import autostart
from backend.infra.themes import MAX_ICON_PNG, MAX_IMAGE, Theme
from .access import MAX_UPLOAD, require_local

router = APIRouter(prefix="/api")
management = APIRouter(dependencies=[Depends(require_local)])


def service(request: Request) -> Service:
    return request.app.state.service


AppService = Annotated[Service, Depends(service)]


@router.get("/health")
def health(request: Request):
    state = request.app.state
    result = {"status": "ok", "app": "reimburse-desk", "service": "reimburse-desk",
              "workspace_id": state.workspace_id, "version": "1.1.0",
              "instance": os.environ.get("REIMBURSE_STOP_EVENT")}
    # Only the native loopback handshake needs the token. WorkspaceAccess has
    # already checked every supplied identity header before reaching this route.
    if ("origin" not in request.headers and "x-reimburse-workspace" in request.headers
            and (state.dev_reuse or "x-reimburse-instance" in request.headers)):
        require_local(request)
        result["instance_token"] = state.instance_token
    return result


@management.get("/theme")
def get_theme(request: Request):
    return request.app.state.themes.load(prepare_icon=True)


@management.put("/theme")
def put_theme(request: Request, body: Theme):
    return request.app.state.themes.save(body)


@management.get("/theme/assets")
def theme_assets(request: Request):
    return request.app.state.themes.list_assets()


@management.post("/theme/assets", status_code=201)
def add_theme_asset(request: Request, file: UploadFile, icon_png: UploadFile | None = None):
    data = file.file.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise HTTPException(413, "单张主题图片上限为 10 MiB")
    raster = icon_png.file.read(MAX_ICON_PNG + 1) if icon_png else None
    return request.app.state.themes.add(data, raster)


@management.get("/theme/assets/{asset_id}")
def theme_image(request: Request, asset_id: Digest):
    try:
        data, mime = request.app.state.themes.read(asset_id)
    except FileNotFoundError:
        raise HTTPException(404, "主题图片不存在") from None
    return Response(data, media_type=mime, headers={"X-Content-Type-Options": "nosniff"})


@management.delete("/theme/assets")
@management.delete("/theme/assets/{asset_id}")
def delete_theme_asset(request: Request, asset_id: Digest):
    try:
        request.app.state.themes.delete(asset_id)
    except FileNotFoundError:
        raise HTTPException(404, "主题图片不存在") from None
    return Response(status_code=204)


@management.get("/settings/runtime")
def workspace_runtime(request: Request, app: AppService):
    return {"data_dir": str(app.store.root), "listen_lan": request.app.state.listen_lan}


@management.get("/sync-state")
def sync_state(request: Request, app: AppService):
    return {**app.sync_state(), "listen_lan": request.app.state.listen_lan}


_FONT_STATUS_LOCK = Lock()
_FONT_STATUS_CACHE: dict[tuple[str, int, int], dict[str, object]] = {}


def _cached_font_status(font_path: Path | None) -> dict[str, object]:
    from fontTools.ttLib import TTFont, TTLibError

    try:
        resolved = system_font(font_path)
        st = resolved.stat()
        cache_key = (str(resolved), st.st_mtime_ns, st.st_size)
        with _FONT_STATUS_LOCK:
            hit = _FONT_STATUS_CACHE.get(cache_key)
        if hit is not None:
            return dict(hit)
        with TTFont(resolved, lazy=True) as font:
            check_font_license(font)
        status: dict[str, object] = {"compliant": True, "detail": "OFL，可嵌入并子集化"}
        with _FONT_STATUS_LOCK:
            if len(_FONT_STATUS_CACHE) >= 8:
                _FONT_STATUS_CACHE.clear()
            _FONT_STATUS_CACHE[cache_key] = status
        return dict(status)
    except (OSError, ValueError, TTLibError, KeyError) as exc:
        return {"compliant": False, "detail": str(exc)}


def _workspace_bytes(root: Path) -> int:
    try:
        root_st = root.lstat()
    except FileNotFoundError:
        return 0
    if not is_safe_real_dir(root_st):
        return 0
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if is_safe_real_dir(st):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += st.st_size
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            pass
    return total


@management.get("/settings")
def get_settings(request: Request, app: AppService, section: Literal["network", "usage"] | None = None):
    if section == "network":
        return {"desktop": app.settings.load().desktop.model_dump()}
    if section == "usage":
        return {"usage": app.text_assistant.usage()}
    font_status = _cached_font_status(app.font_path)
    with app.db.transaction() as db:
        originals = db.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
        expenses = db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0]
    total = _workspace_bytes(app.db.location.parent)
    public = app.settings.load().public()
    public["text_llm"]["usage"] = app.text_assistant.usage()
    return {**public, "autostart": autostart.is_enabled(request.app.state.autostart_registry),
            "storage": {"original_count": originals, "expense_count": expenses, "total_bytes": total,
                        "font": font_status}}


@management.patch("/settings")
def patch_settings(request: Request, app: AppService, body: dict):
    registry = request.app.state.autostart_registry
    changes = dict(body)
    toggle = changes.pop("autostart", None)
    if "autostart" in body and type(toggle) is not bool:
        raise ValueError("自启动开关必须是布尔值")
    with app.settings.lock:
        updated = app.settings.load().client_patch(changes)
        previous = autostart.is_enabled(registry)
        changed = toggle is not None and previous != toggle
        if changed:
            autostart.set_enabled(toggle, registry)
        try:
            if changes:
                app.settings.save(updated)
        except Exception:
            if changed:
                autostart.set_enabled(previous, registry)
            raise
    public = updated.public()
    public["text_llm"]["usage"] = app.text_assistant.usage()
    return {**public, "autostart": autostart.is_enabled(registry)}


@management.post("/settings/llm/test")
def test_llm(app: AppService, body: Annotated[dict | None, Body()] = None):
    with app.settings.lock:
        config = app.settings.load().client_patch({"llm": body or {}}).llm
    return llm_vision.test_connection(config, app.llm_transport)


@management.post("/settings/text-llm/test")
def test_text_llm(app: AppService, body: Annotated[dict | None, Body()] = None):
    return app.test_text_llm(body or {})


@management.post("/backup/export")
def export_backup(app: AppService):
    temp = TemporaryDirectory()
    try:
        name = backup_filename()
        path = create_backup(app.db.location.parent, Path(temp.name) / name)
        return FileResponse(path, media_type="application/zip", filename=name,
                            background=BackgroundTask(temp.cleanup))
    except BaseException:
        temp.cleanup()
        raise


@management.post("/backup/verify")
def verify_uploaded_backup(file: UploadFile):
    if file.size is not None and file.size > MAX_ARCHIVE:
        raise HTTPException(413, "备份 ZIP 超过压缩包大小上限")
    return verify_backup(file.file)


_paste_slot = BoundedSemaphore(1)


@management.post("/clipboard/paste")
def paste_clipboard(request: Request, app: AppService, group_mode: Literal["auto", "none"] = "auto"):
    if (request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers
            or set(request.query_params) - {"group_mode"}):
        raise HTTPException(422, "粘贴接口只读取本机剪贴板")
    if not _paste_slot.acquire(blocking=False):
        raise HTTPException(429, "正在导入剪贴板，请稍后重试")
    try:
        return _import_clipboard(app, group_mode)
    finally:
        _paste_slot.release()


def _import_clipboard(app, group_mode):
    items = clipboard.read_clipboard()
    receipts, errors = [], []
    for index, item in enumerate(items, start=1):
        if item.error:
            errors.append(f"第 {index} 份：{item.error}")
            continue
        try:
            receipt, _ = app.capture_file(item.data, item.name, uuid4().hex, device_id=None, group_mode=group_mode)
        except (ValueError, OSError, sqlite3.Error):
            errors.append(f"第 {index} 份入库失败，请检查文件和工作区后重新粘贴")
            continue
        receipts.append(receipt)
    return {"receipts": receipts, "errors": errors, "message": clipboard.EMPTY if not items else ""}


@management.get("/bundle/suggestions/assist-state")
def assist_state(app: AppService):
    return app.assist_state()


@management.post("/bundle/suggestions/llm-analyze")
def analyze_bundles(app: AppService):
    return app.analyze_bundles()


router.include_router(management)


class RoleChange(Model):
    role: Role
    expected_role_version: Version | None = None


class ExpensePatch(Model):
    title_locked: bool | None = None
    category_locked: bool | None = None
    reason_locked: bool | None = None
    expense_date_locked: bool | None = None
    amount_locked: bool | None = None
    expected_reason: Reason | None = None
    title: Title | None = None
    category: Category | None = None
    claim_amount_cents: Cents | None = None
    reason: Reason | None = None
    expense_date: date | None = None


class PaymentReviewUpdate(Model):
    sha256: Digest
    paid_amount_cents: Cents
    expected_role_version: Version | None = None


class InvoiceReviewUpdate(Model):
    sha256: Digest
    invoice_no: InvoiceNo
    amount_cents: Cents
    issue_date: date | None = None
    expected_role_version: Version | None = None


class AllocationReviewUpdate(Model):
    sha256: Digest
    allocation_cents: Cents | None = None


class AmountConfirmation(Model):
    paid_cents: Cents
    expected_amount_version: Version
    expected_attachments: list[Digest] | None = None
    payments: list[PaymentReviewUpdate] = Field(default_factory=list)
    invoices: list[InvoiceReviewUpdate] = Field(default_factory=list)
    allocations: list[AllocationReviewUpdate] = Field(default_factory=list)


class ScopeChange(Model):
    transaction_id: str | None
    expected_transaction_id: str | None


class Allocation(Model):
    target_role: Role | None = None
    expected_role_version: Version | None = None
    allocation_cents: Cents | None = None
    expected_role: Role | None = None
    move_from_others: bool = False
    expected_owner_ids: list[str] | None = None


class RecognizeRequest(Model):
    channel: Literal["local", "vision", "text"]


class RecognitionProposalDecision(Model):
    decision: Literal["adopt", "dismiss"]
    proposal_id: str = Field(default="", max_length=128)
    expected_updated_at: str | None = Field(default=None, max_length=64)


class VisionCandidateDecision(Model):
    decision: Literal["adopt", "dismiss"]
    expected_role: Role
    expected_amount_cents: Cents | None = None
    expected_event_date: date | None = None
    expected_invoice: InvoiceRecord | None = None


class Annotation(Model):
    expected_reason: Reason
    mode: Mode = "overlay"


class ExpenseAnnotation(Annotation):
    reason: Reason | None = None
    expected_itineraries: list[Digest] | None = None


class DeviceCreate(Model):
    name: DeviceName


class PairingExchange(Model):
    code: str


def _import_material(app, data, name, group_mode, device, media_type=None):
    if group_mode == "auto":
        receipt, _ = app.capture_file(data, name, uuid4().hex, device_id=device,
                                      group_mode="auto", media_type=media_type)
        return receipt, receipt.file_reused
    record, created = app.import_file(data, name, media_type)
    return record, not created


@router.post("/files/import-archive")
def import_archive(file: UploadFile, app: AppService, request: Request,
                   group_mode: Literal["none", "auto"] = "none"):
    if (file.filename or "").lower().endswith(".rar"):
        raise HTTPException(415, material_archive.RAR_HINT)
    if (file.filename or "").lower().endswith(".ofd"):
        raise HTTPException(415, "请将 OFD 作为单份材料导入")
    if file.size is not None and file.size > material_archive.MAX_ARCHIVE:
        raise HTTPException(413, "材料 ZIP 上限为 128 MiB")
    device = getattr(request.state, "device_id", None)
    # Multipart parsing has already streamed this upload into a seekable spool.
    return material_archive.import_archive(file.file, lambda data, name: _import_material(app, data, name, group_mode, device))


@router.post("/files", status_code=201)
def import_file(file: UploadFile, response: Response, app: AppService, request: Request,
                group_mode: Literal["none", "auto"] = "none"):
    name = file.filename or "未命名"
    if name.lower().endswith(".rar"):
        raise HTTPException(415, material_archive.RAR_HINT)
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "单份材料上限为 32 MiB")
    if not data:
        raise HTTPException(422, "空文件")
    if data.startswith(b"Rar!\x1a\x07"):
        raise HTTPException(415, material_archive.RAR_HINT)
    record, reused = _import_material(app, data, name, group_mode, getattr(request.state, "device_id", None), file.content_type)
    response.status_code = 200 if group_mode == "none" and reused else 201
    return record


def _json_revision_response(body: bytes, rev: int, extra_headers: dict[str, str] | None = None) -> Response:
    headers = dict(extra_headers) if extra_headers else {}
    headers["X-Workspace-Revision"] = str(rev)
    return Response(body, media_type="application/json", headers=headers)


@router.get("/files")
def list_files(app: AppService):
    body, rev = app.files_json_with_revision()
    return _json_revision_response(body, rev)


@router.post("/comparison/payment")
def comparison_payment(hashes: list[Digest], app: AppService):
    with app.db.transaction() as db:
        files = [source(db, digest) for digest in dict.fromkeys(hashes)]
    paid, _ = transaction_payment(files, {})
    return {"paid_cents": paid}


@router.get("/files/{digest}")
def get_file(digest: Digest, app: AppService, include_title_job: bool = False):
    with app.db.transaction() as db:
        record = source(db, digest)
        if include_title_job:
            active = db.execute("""SELECT 1 FROM recognition_jobs WHERE sha256=? AND title_only
                                   AND status IN ('queued','running') LIMIT 1""", (digest,)).fetchone()
            return {"file": record, "active": active is not None}
        return record


@router.delete("/files/{digest}", status_code=204)
def delete_file(
    digest: Digest,
    app: AppService,
    op_id: Annotated[str | None, Query(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")] = None,
    expected_import_epoch: Annotated[int | None, Query(ge=1)] = None,
):
    try:
        app.delete_file(digest, op_id=op_id, expected_import_epoch=expected_import_epoch)
    except OSError as exc:
        raise HTTPException(500, "材料文件清理未完成，请关闭占用文件的程序并重启报销台") from exc
    return Response(status_code=204)


@router.patch("/files/{digest}/role")
def change_role(digest: Digest, body: RoleChange, app: AppService):
    return app.set_role(digest, body.role, body.expected_role_version)


@router.patch("/files/{digest}/invoice")
def verify_invoice(digest: Digest, body: InvoiceRecord, app: AppService):
    return app.verify_invoice(digest, body)


@router.get("/invoices")
def invoices(app: AppService):
    with app.db.transaction() as db:
        return list(invoice_index(sources(db)).values())


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.removeprefix("W/")
    for raw in if_none_match.split(","):
        token = raw.strip()
        if token == "*" or token.removeprefix("W/") == target:
            return True
    return False


@router.get("/files/{digest}/preview")
def preview(digest: Digest, request: Request, app: AppService, rotation_version: int | None = None):
    record, data, info, mime, _ = app.file_image(digest, rotation_version)
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
               "X-Rotation-Version": str(record.rotation_version)}
    if mime and (record.rotation or info.needs_upright(0) or mime in ("image/tiff", "image/bmp")):
        if info.reason:
            raise HTTPException(415, info.reason)
        try:
            data, sha = app.upright_png(data, digest, info.exif, record.rotation, verified=True)
        except ValueError as exc:
            raise HTTPException(415, str(exc)) from exc
        headers["X-Upright-SHA256"] = sha
        mime = "image/png"
        with app.db.transaction() as db:
            app.check_direction(source(db, digest), record.rotation_version)
        etag = f'"{sha}-v{record.rotation_version}"'
    elif mime not in PREVIEW_TYPES.values():
        raise HTTPException(415, "不支持预览此文件类型")
    else:
        etag = f'"{digest}-v{record.rotation_version}"'
    headers["ETag"] = etag
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=mime, headers=headers)


_PREVIEW_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def pdf_original(digest: Digest, app: AppService):
    _, data, _, mime, _ = app.file_image(digest)
    if mime != "application/pdf":
        raise HTTPException(415, "此材料不是 PDF")
    return data


@router.get("/files/{digest}/pdf-pages")
def pdf_pages(digest: Digest, app: AppService, data: Annotated[bytes, Depends(pdf_original)]):
    return JSONResponse(app.pdf_pages_info(digest, data), headers=_PREVIEW_HEADERS)


@router.get("/files/{digest}/pdf-pages/{page}")
def pdf_page(digest: Digest, page: Annotated[int, PathParam(ge=1, le=12)], request: Request, app: AppService,
             data: Annotated[bytes, Depends(pdf_original)]):
    if os.name != "nt":
        raise HTTPException(503, "当前系统不支持 PDF 页面渲染")
    try:
        png, sha = app.pdf_page_png_with_hash(data, digest, page)
    except IndexError as exc:
        raise HTTPException(404, str(exc)) from exc
    etag = f'"{sha}"'
    headers = {**_PREVIEW_HEADERS, "ETag": etag}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(png, media_type="image/png", headers=headers)


@router.get("/files/{digest}/original")
def original(digest: Digest, app: AppService):
    record, data, _, mime, _ = app.file_image(digest)
    disposition = "inline" if mime in PREVIEW_TYPES.values() else "attachment"
    return Response(data, media_type=mime or "application/octet-stream",
                    headers={"X-Content-Type-Options": "nosniff", "Content-Disposition":
                             disposition + "; filename*=UTF-8''" + quote(record.original_name, safe="")})


@router.get("/files/{digest}/orientation")
def orientation(digest: Digest, app: AppService):
    return app.orientation(digest)


@router.put("/files/{digest}/orientation")
def set_orientation(digest: Digest, body: ManualOrientation | AutoOrientation, app: AppService):
    return app.set_orientation(digest, body)


@router.post("/files/{digest}/reprocess-orientation")
def reprocess_orientation(digest: Digest, body: OrientationRequest, app: AppService):
    return app.reprocess_orientation(digest, body)


@router.head("/files/{digest}/upright", status_code=204)
def check_upright(digest: Digest, copy_hash: Digest, rotation_version: int, request: Request, app: AppService):
    require_local(request)
    app.check_upright(digest, copy_hash, rotation_version)
    return Response(status_code=204)


@router.get("/files/{digest}/candidates")
def candidate_items(digest: Digest, app: AppService):
    return app.candidate_items(digest)


@router.post("/expenses", status_code=201)
def create_expense(body: ExpenseFields, app: AppService):
    return app.create(body)


@router.get("/expenses")
def list_expenses(app: AppService):
    body, rev = app.items_json_with_revision()
    return _json_revision_response(body, rev)


@router.get("/expenses/{item_id}")
def get_expense(item_id: str, app: AppService, accounting: bool = False):
    return app.items(item_id)[0] if accounting else app.legacy_detail(item_id)


@router.put("/expenses/{item_id}/confirm-amount")
def confirm_amount(item_id: str, body: AmountConfirmation, app: AppService):
    return app.confirm_paid_total(
        item_id, body.paid_cents, body.expected_amount_version,
        expected_attachments=body.expected_attachments,
        payments=body.payments, invoices=body.invoices, allocations=body.allocations,
    )


@router.patch("/expenses/{item_id}")
def update_expense(item_id: str, body: ExpensePatch, app: AppService):
    return app.update(item_id, body.model_dump(exclude_unset=True, exclude={"expected_reason"}), body.expected_reason)


@router.delete("/expenses/{item_id}", status_code=204)
def delete_expense(item_id: str, app: AppService):
    app.delete(item_id)
    return Response(status_code=204)


@router.post("/expenses/batch-delete", status_code=204)
def batch_delete(body: BatchDelete, app: AppService):
    app.batch_delete(body)
    return Response(status_code=204)


@router.put("/expenses/{item_id}/attachments/{digest}")
def attach(item_id: str, digest: Digest, app: AppService, body: Allocation = Allocation()):
    return app.attach(
        ExpenseAttachment(expense_id=item_id, sha256=digest, allocation_cents=body.allocation_cents),
        expected_role=body.expected_role,
        target_role=body.target_role,
        expected_role_version=body.expected_role_version,
        replace_allocation="allocation_cents" in body.model_fields_set,
        move_from_others=body.move_from_others,
        expected_owner_ids=body.expected_owner_ids,
    )


@router.delete("/expenses/{item_id}/attachments/{digest}", status_code=204)
def detach(item_id: str, digest: Digest, app: AppService):
    removed = app.detach(item_id, digest)
    headers = {"X-Expense-Removed": "1"} if item_id in removed else None
    return Response(status_code=204, headers=headers)


@router.get("/expenses/{item_id}/material-options")
def material_options(item_id: str, app: AppService):
    return app.material_options(item_id)


@router.put("/expenses/{item_id}/attachments/{digest}/scope")
def adjust_scope(item_id: str, digest: Digest, body: ScopeChange, app: AppService, preview: bool = False):
    return app.adjust_scope(item_id, digest, body.transaction_id, body.expected_transaction_id, preview=preview)


@router.get("/expenses/{item_id}/ignored-candidates")
def ignored_candidates(item_id: str, app: AppService):
    return app.ignored_candidates(item_id)


@router.put("/expenses/{item_id}/ignored-candidates/{digest}")
def ignore_candidate(item_id: str, digest: Digest, app: AppService):
    app.ignore_candidate(item_id, digest, True)


@router.delete("/expenses/{item_id}/ignored-candidates/{digest}")
def restore_candidate(item_id: str, digest: Digest, app: AppService):
    app.ignore_candidate(item_id, digest, False)


@router.get("/expenses/{item_id}/candidates")
def candidate_files(item_id: str, app: AppService):
    return app.candidates(item_id)


@router.post("/expenses/{item_id}/attachments/{digest}/reason")
def annotate(item_id: str, digest: Digest, app: AppService, body: Annotation):
    return app.annotate(item_id, digest, body.mode, body.expected_reason)


@router.get("/expenses/{item_id}/attachments/{digest}/preview")
def preview_copy(item_id: str, digest: Digest, copy_hash: Digest, app: AppService):
    return Response(app.preview_copy(item_id, digest, copy_hash), media_type="application/pdf",
                    headers={"Cache-Control": "no-store"})


@router.head("/expenses/{item_id}/attachments/{digest}/preview")
def check_preview_copy(item_id: str, digest: Digest, copy_hash: Digest, request: Request, app: AppService):
    require_local(request)
    app.preview_copy(item_id, digest, copy_hash, metadata_only=True)
    return Response(status_code=204)


class MergeRequest(Model):
    expense_ids: list[str]


class SealRequest(Model):
    sealed: bool


@router.get("/bundle/suggestions")
def suggestions(app: AppService):
    body, rev = app.suggestions_json_with_revision()
    return _json_revision_response(body, rev, {"Cache-Control": "no-store"})


@router.post("/bundle/suggestions/{key}/{decision}")
def decide(key: Digest, decision: Literal["confirm", "reject"], app: AppService):
    return app.decide(key, decision == "confirm")


@router.post("/expenses/merge")
def merge(body: MergeRequest, app: AppService):
    return app.merge_expenses(body.expense_ids)


@router.post("/reconcile/payout/preview")
def payout_preview(body: PayoutQuery, app: AppService):
    return app.payout_preview(body)


@router.post("/reconcile/payout/confirm")
def payout_confirm(body: PayoutConfirm, app: AppService):
    return app.payout_confirm(body)


@router.post("/expenses/progress")
def change_progress(body: ProgressChange, app: AppService):
    return app.change_progress(body)


@router.post("/expenses/{item_id}/transactions/{tx}/split")
def split_transaction(item_id: str, tx: str, app: AppService):
    return app.split(item_id, tx=tx)


@router.post("/expenses/{item_id}/attachments/{digest}/split")
def split_source(item_id: str, digest: Digest, app: AppService):
    return app.split(item_id, digest=digest)


@router.put("/expenses/{item_id}/seal")
def seal(item_id: str, body: SealRequest, app: AppService):
    return app.seal(item_id, body.sealed)


@router.post("/expenses/{item_id}/itineraries/reason")
def annotate_all(item_id: str, body: ExpenseAnnotation, app: AppService):
    return app.annotate_all(item_id, body.mode, body.expected_reason, reason=body.reason,
                            expected_itineraries=body.expected_itineraries)


def export_response(data):
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="reimbursement.zip"; '
                             + "filename*=UTF-8''" + quote("报销材料.zip")})


@router.get("/export")
def export(app: AppService, item_id: Annotated[list[str] | None, Query()] = None):
    return export_response(app.export(item_id))


@router.post("/export")
def export_snapshot(items: list[ExpectedProgress], app: AppService):
    if not items:
        raise ValueError("请选择导出事项")
    return export_response(app.export([item.id for item in items], expected=items))


@router.get("/devices")
def list_devices(request: Request, app: AppService):
    responder = request.app.state.mdns
    ip = responder.ip if responder else None
    return {"devices": app.list_devices(), "lan_ips": app.lan_addresses(),
            "mdns_host": responder.host if responder else None, "mdns_active": ip is not None, "mdns_ip": ip}


@router.post("/devices", status_code=201)
def register_device(body: DeviceCreate, app: AppService):
    device, token = app.register_device(body.name)
    return {"device": device, "token": token}


@router.delete("/devices/revoked", dependencies=[Depends(require_local)])
def clear_revoked_devices(app: AppService):
    return {"deleted": app.delete_revoked_devices()}


@router.delete("/devices/{device_id}/record", dependencies=[Depends(require_local)])
def delete_device_record(device_id: str, app: AppService):
    return {"deleted": app.delete_revoked_devices(device_id)}


@router.delete("/devices/{device_id}", dependencies=[Depends(require_local)])
def revoke_device(device_id: str, app: AppService):
    return app.revoke_device(device_id)


@router.post("/devices/{device_id}/pairing-code", dependencies=[Depends(require_local)])
def pairing_code(device_id: str, app: AppService, numeric: bool = False):
    return app.pairing_code(device_id, numeric=numeric)


@router.post("/devices/exchange")
def exchange(body: PairingExchange, app: AppService, request: Request):
    try:
        return app.exchange_code(body.code, request.client.host if request.client else "unknown")
    except PairingRateLimited as exc:
        raise HTTPException(429, str(exc)) from exc


@router.get("/session", status_code=204)
def check_session():
    """WorkspaceAccess validates the credential before this lightweight probe."""
    return Response(status_code=204)


def _read_companion(ocr_image):
    if ocr_image is None:
        return None
    raw = ocr_image.file.read(MAX_UPLOAD + 1)
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(413, "识别副本上限为 32 MiB")
    return raw


@router.post("/files/{digest}/recognize")
def recognize_material(digest: Digest, body: RecognizeRequest, app: AppService):
    return app.recognize_material(digest, body.channel)


@router.post("/files/{digest}/recognition-proposal")
def decide_recognition_proposal(digest: Digest, body: RecognitionProposalDecision, app: AppService):
    return app.resolve_recognition_proposal(
        digest,
        body.decision,
        proposal_id=body.proposal_id,
        expected_updated_at=body.expected_updated_at,
    )


@router.post("/files/{digest}/vision-candidate")
def decide_vision_candidate(digest: Digest, body: VisionCandidateDecision, app: AppService):
    return app.resolve_vision_candidate(
        digest,
        body.decision,
        expected_role=body.expected_role,
        expected_amount_cents=body.expected_amount_cents,
        expected_event_date=body.expected_event_date,
        expected_invoice=body.expected_invoice,
    )


@router.post("/files/{digest}/reprocess", status_code=202)
def reprocess(digest: Digest, app: AppService, request: Request, ocr_image: UploadFile | None = None,
              title_only: bool = False, local_repair: bool = False, text_only: bool = False):
    if local_repair:
        require_local(request)
    return app.reprocess(digest, _read_companion(ocr_image), getattr(request.state, "device_id", None),
                         title_only=title_only, local_repair=local_repair, text_only=text_only)


@router.post("/capture", status_code=201)
def capture_file(
    request: Request,
    file: UploadFile,
    response: Response,
    app: AppService,
    capture_id: Annotated[str, Form()],
    group_mode: Annotated[GroupMode, Form()] = "none",
    expense_id: Annotated[str | None, Form()] = None,
    title: Annotated[str | None, Form()] = None,
    category: Annotated[Category, Form()] = "general",
    reason: Annotated[Reason, Form()] = "",
    role_hint: Annotated[Role | None, Form()] = None,
    expected_sha256: Annotated[str | None, Form()] = None,
    expected_size: Annotated[int | None, Form(gt=0)] = None,
    ocr_image: UploadFile | None = None,
):
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "单份材料上限为 32 MiB")
    if not data:
        raise HTTPException(422, "空文件")
    clean_title = title.strip() if title and title.strip() else None
    clean_expense = expense_id.strip() if expense_id and expense_id.strip() else None
    receipt, created = app.capture_file(
        data,
        file.filename or "未命名",
        capture_id,
        device_id=request.state.device_id,
        media_type=file.content_type,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
        group_mode=group_mode,
        expense_id=clean_expense,
        title=clean_title,
        category=category,
        reason=reason,
        role_hint=role_hint,
        ocr_image=_read_companion(ocr_image),
    )
    response.status_code = 201 if created else 200
    return receipt


@router.get("/captures")
def list_captures(
    app: AppService,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    origin: Literal['device', 'local'] | None = None,
):
    return app.list_captures(limit=limit, origin=origin)


@router.get("/captures/{capture_id}")
def get_capture(
    capture_id: str,
    app: AppService,
):
    return app.get_capture(capture_id)


@router.post("/captures/process", status_code=202)
def process_captures(request: Request):
    request.app.state.worker.wake()
    return {"scheduled": True}
