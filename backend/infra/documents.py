import os
import tempfile
from pathlib import Path, PureWindowsPath

from backend.core.capture import is_heif_container
from backend.core.models import ParseResult, SourceFile
from backend.core.parsers.ofd_parser import parse_ofd
from backend.core.parsers.pdf_parser import parse_pdf, parse_text
from backend.core.parsers.screenshot_parser import missing_debit, parse_screenshot, reconcile_debit_reads
from backend.core.parsers.xml_parser import parse_xml

from .filestore import FileStore
from .ocr import OCRProvider
from .ocr import llm_vision
from .pdf_images import page_images


def system_font(explicit: Path | None = None) -> Path:
    if explicit is not None:
        if explicit.is_file():
            return explicit
        raise ValueError("指定的 OFL TrueType 字体不存在")
    if os.environ.get("REIMBURSE_PACKAGED") == "1":
        from desktop.paths import packaged_exe
        bundled = packaged_exe().parent / "fonts" / "NotoSansSC.ttf"
        if bundled.is_file():
            return bundled
    folders = []
    if root := os.environ.get("WINDIR"):
        folders.append(Path(root) / "Fonts")
    if local := os.environ.get("LOCALAPPDATA"):
        folders.append(Path(local) / "Microsoft/Windows/Fonts")
    for folder in folders:
        for name in ("NotoSansSC-VF.ttf", "NotoSerifSC-VF.ttf"):
            if (font := folder / name).is_file():
                return font
    raise ValueError("请通过 REIMBURSE_FONT 指定含中文字形并允许嵌入的 OFL TrueType 字体")


def preview_type(data: bytes) -> str | None:
    for header, mime in ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"),
                         (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif")):
        if data.startswith(header):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


PREVIEW_TYPES = {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                 "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
OCR_FORMATS = {"png", "jpg", "jpeg", "bmp", "tif", "tiff", "webp", "gif"}
HEIF_FORMATS = {"heic", "heif"}
PARSERS = {"xml": parse_xml, "ofd": parse_ofd, "pdf": parse_pdf}
MEDIA_FORMATS = {"application/xml": "xml", "text/xml": "xml", "application/ofd": "ofd",
                 "application/pdf": "pdf", "image/heic": "heic", "image/heif": "heif",
                 **{"image/" + fmt: fmt for fmt in OCR_FORMATS}}
SUPPORTED = OCR_FORMATS | HEIF_FORMATS | PARSERS.keys()


def source_format(data, name, media_type):
    extension = PureWindowsPath(name).suffix.lower().lstrip(".")
    if data.startswith(b"%PDF-"):
        return "pdf"
    if is_heif_container(data):
        return "heif" if extension == "heif" else "heic"
    if extension in SUPPORTED:
        return extension
    return MEDIA_FORMATS.get((media_type or "").partition(";")[0].strip().lower(), extension or "unknown")


def _apply_filename_role_hint(result: ParseResult, name: str) -> ParseResult:
    if result.role == "other":
        for word, role in (("支付", "payment"), ("付款", "payment"), ("详情", "detail"), ("明细", "detail")):
            if word in name:
                return result.model_copy(update={"role": role, "role_review_required": True, "role_source": "filename"})
    return result


def _with_image(data, suffix, store, read):
    store.ocr_staging.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store.ocr_staging) as folder:
        image = Path(folder) / ("input" + suffix)
        image.write_bytes(data)
        return read(image)


def _ocr_pdf_pages(reader, indices, store, ocr, companion):
    # Only a single-page original establishes which page a companion represents.
    if companion is not None and len(reader.pages) == 1:
        recognize = getattr(ocr, "recognize_layout", ocr.recognize)
        return {0: recognize(companion)}
    parts: dict[int, list[str]] = {}
    for page, suffix, image in page_images(reader, indices):
        parts.setdefault(page, []).append(_with_image(image, suffix, store, getattr(ocr, "recognize_layout", ocr.recognize)))
    if not parts:
        raise ValueError("PDF 页无文字层，也没有可识别的内嵌图片")
    # A blank OCR result for one painted image leaves its page unverified.
    return {page: "\n".join(rows) for page, rows in parts.items() if all(row.strip() for row in rows)}


def inspect_source(
    data: bytes,
    name: str,
    digest: str,
    store: FileStore,
    ocr: OCRProvider,
    fmt: str,
    *,
    ocr_image_path: Path | None = None,
    collect_ocr=None,
) -> SourceFile:
    name = PureWindowsPath(name).name or "未命名"
    if fmt == "pdf":
        def read_pages(reader, indices):
            recovered = _ocr_pdf_pages(reader, indices, store, ocr, ocr_image_path)
            # Only offer text when every page came from OCR. A mixed document's
            # other pages may contain conflicting transaction evidence.
            if collect_ocr and len(recovered) == len(reader.pages):
                collect_ocr("\n".join(recovered[i] for i in sorted(recovered)))
            return recovered
        result = parse_pdf(data, ocr_pages=read_pages, ocr_unrecognized=ocr_image_path is not None)
    elif fmt in PARSERS:
        result = PARSERS[fmt](data)
    elif ocr_image_path is not None or fmt in OCR_FORMATS:
        def inspect_image(path):
            recognize = getattr(ocr, "recognize_layout", ocr.recognize)
            text = recognize(path)
            if collect_ocr:
                collect_ocr(text)
            result = parse_text(text)
            if result.role not in ("invoice", "itinerary"):
                screenshot = parse_screenshot(text)
                if screenshot.status in ("parsed", "limited"):
                    result = screenshot
            reread = getattr(ocr, "payment_rereads", None)
            if reread and missing_debit(result):
                try:
                    result = reconcile_debit_reads(result, (parse_screenshot(t) for t in reread(path)))
                except RuntimeError:
                    pass  # Native-size evidence is still available when a resized read is unsupported.
            return result
        try:
            target = ocr_image_path or store.path(store.originals, digest)
            result = (inspect_image(target) if ocr_image_path or target.exists()
                      else _with_image(data, "." + fmt, store, inspect_image))
        except RuntimeError as exc:
            result = ParseResult(ocr_error=str(exc))
        result = _apply_filename_role_hint(result, name)
    elif fmt in HEIF_FORMATS:
        result = _apply_filename_role_hint(ParseResult(), name)
    else:
        result = ParseResult()
    return SourceFile(**result.model_dump(), sha256=digest, original_name=name, format=fmt)


def vision_allowed(local, previous, config):
    if (not config.enabled or previous.manually_verified or local.format not in OCR_FORMATS | HEIF_FORMATS
            or (local.status == "parsed" and local.role != "other" and local.amount_cents is not None)):
        return False
    allowed = {"payment": config.send_payment_images, "detail": config.send_detail_images,
               "invoice": config.send_invoice_images}
    if previous.role != "other" and not allowed.get(previous.role, False):
        return False
    roles = {local.role} - {"other"}
    if previous.manual_role:
        roles.add(previous.role)
    # Filename-only guesses cannot authorize a disclosure. Unknown images
    # require consent for every image category, or a user-confirmed role.
    if local.role_review_required and not previous.manual_role:
        return all(allowed.values())
    return all(allowed.get(role, False) for role in roles) if roles else all(allowed.values())


def enhance_image(local, previous, data, companion, config, send):
    if not vision_allowed(local, previous, config):
        return local
    if not (is_heif_container(data) or (preview_type(data) or "").startswith("image/")
            or data.startswith((b"BM", b"II*\x00", b"MM\x00*"))):
        return local
    image = companion.read_bytes() if companion else data
    mime = preview_type(image)
    if not mime or not mime.startswith("image/"):
        return local
    try:
        result = llm_vision.recognize(config, image, mime, send)
        known_roles = {local.role} - {"other"}
        if previous.manual_role:
            known_roles.add(previous.role)
        if ((known_roles and known_roles != {result.role})
                or (local.amount_cents is not None and result.amount_cents != local.amount_cents)
                or (local.event_date and result.event_date and result.event_date != local.event_date)):
            raise llm_vision.VisionError("大模型结果与本地材料不一致，请人工核对")
        # Keep nested InvoiceRecord typed when copying into the stored model.
        updates = {name: getattr(result, name) for name in result.model_fields_set if name != "provider"}
        if local.role != "other" and not local.role_review_required:
            updates = {name: value for name, value in updates.items()
                       if name in ("amount_cents", "event_date", "invoice", "item_title")
                       and getattr(local, name) is None and value is not None}
            if result.status == "parsed":
                updates["status"] = "parsed"
        updates["event_date"] = local.event_date or result.event_date
        return local.model_copy(update=updates)
    except llm_vision.VisionCancelled:
        return local
    except llm_vision.VisionError as exc:
        return local.model_copy(update={"llm_error": str(exc)})
