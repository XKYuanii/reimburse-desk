import os
import re
import tempfile
from pathlib import Path, PureWindowsPath

from backend.core.capture import is_heif_container
from backend.core.models import PAYMENT_BLOCKERS, ParseResult, SourceFile, VisionCandidate
from backend.core.ocr_text import _lines
from backend.core.orientation import MULTIFRAME, image_info
from backend.core.parsers.ofd_parser import parse_ofd
from backend.core.parsers.pdf_parser import parse_pdf, parse_text
from backend.core.parsers.screenshot_parser import missing_debit, parse_screenshot, reconcile_debit_reads
from backend.core.parsers.xml_parser import parse_xml

from .filestore import FileStore
from .ocr import LocalOCR, OCRProvider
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
RASTER_TYPES = {**{k: v for k, v in PREVIEW_TYPES.items() if k != "pdf"},
                "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff"}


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


def _is_unpatched_local_ocr(ocr) -> bool:
    if type(ocr) is not LocalOCR:
        return False
    inst = getattr(ocr, "__dict__", {})
    return not any(
        k in inst
        for k in (
            "recognize", "recognize_layout", "oriented_layout",
            "probe_orientations", "probe_upside_down", "payment_rereads",
            "recognize_bytes", "oriented_layout_bytes",
        )
    )


def _with_image(data, suffix, store, read):
    with store.acquire_ocr_tempdir() as folder_path:
        image = folder_path / ("input" + suffix)
        if os.name == "nt":
            import _winapi
            from .filestore import _final_path_by_handle, _verify_handle_attrs, _write_all_handle
            from backend.core.matcher import content_hash

            expected_sha = content_hash(data)
            # Open write handle with FILE_SHARE_READ (1), then bridge to a read-only handle BEFORE closing
            # the write handle so there is NEVER an unpinned gap between write close and read open!
            wh = _winapi.CreateFile(str(image), 0x40000000, 1, 0, 1, 0x00200080, 0)
            rh_bridge = None
            rh = None
            try:
                w_id = _verify_handle_attrs(wh, expect_dir=False)[:3]
                if _final_path_by_handle(wh) != image or image.parent != folder_path:
                    raise ValueError("材料存储路径已重定向，已停止访问")
                _write_all_handle(wh, data, flush=False)
                rh_bridge = _winapi.CreateFile(str(image), 0x80000000, 3, 0, 3, 0x00200000, 0)
                if _verify_handle_attrs(rh_bridge, expect_dir=False)[:3] != w_id:
                    raise ValueError("材料存储路径已重定向，已停止访问")
                _winapi.CloseHandle(wh)
                wh = None
                rh = _winapi.CreateFile(str(image), 0x80000000, 1, 0, 3, 0x00200000, 0)
                _winapi.CloseHandle(rh_bridge)
                rh_bridge = None
                if _verify_handle_attrs(rh, expect_dir=False)[:3] != w_id or _final_path_by_handle(rh) != image:
                    raise ValueError("材料存储路径已重定向，已停止访问")
                if content_hash(store._read_bytes_safe(image)) != expected_sha:
                    raise ValueError("识别暂存副本校验失败")
                return read(image)
            finally:
                for h_val in (wh, rh_bridge, rh):
                    if h_val is not None:
                        _winapi.CloseHandle(h_val)
        image.write_bytes(data)
        return read(image)


def _ocr_pdf_pages(reader, indices, store, ocr, companion_bytes: bytes | None, pinned_companion_path: Path | None = None):
    # Only a single-page original establishes which page a companion represents.
    if companion_bytes is not None and len(reader.pages) == 1:
        if _is_unpatched_local_ocr(ocr):
            return {0: ocr.recognize_bytes(companion_bytes)}
        recognize = getattr(ocr, "recognize_layout", ocr.recognize)
        if pinned_companion_path is not None:
            return {0: recognize(pinned_companion_path)}
        return {0: _with_image(companion_bytes, ".png", store, recognize)}
    parts: dict[int, list[str]] = {}
    for page, suffix, image in page_images(reader, indices):
        if _is_unpatched_local_ocr(ocr):
            parts.setdefault(page, []).append(ocr.recognize_bytes(image))
        else:
            parts.setdefault(page, []).append(_with_image(image, suffix, store, getattr(ocr, "recognize_layout", ocr.recognize)))
    if not parts:
        raise ValueError("PDF 页无文字层，也没有可识别的内嵌图片")
    # A blank OCR result for one painted image leaves its page unverified.
    return {page: "\n".join(rows) for page, rows in parts.items() if all(row.strip() for row in rows)}


def _image_parse(text, requested_role=None):
    result = parse_text(text)
    if result.role not in ("invoice", "itinerary") or (requested_role == "detail" and not result.invoice):
        screenshot = parse_screenshot(text, requested_role=requested_role)
        if screenshot.status in ("parsed", "limited"):
            result = screenshot
    return result


def _direction_score(text, result, *, candidate=False):
    if result.status != "parsed" or result.role == "other":
        return 0
    # WinRT often emits a separate bounding box per Han character. Compare the same
    # normalized lines used by the receipt parser, preserving line boundaries.
    text = "\n".join(_lines(text))
    labels = set(re.findall(r"支付|付款|实付|扣款|账单|交易|订单|商品|金额|发票|行程|合计|日期|商户|"
                            r"\b(?:paid|total|invoice|order|date|merchant)\b", text.lower()))
    if not labels:
        return 0
    fields = sum(bool(v) for v in (result.event_date, result.order_no or result.payment_no, result.invoice, result.item_title))
    amount = result.paid_amount_cents if result.role == "payment" else result.amount_cents
    if (amount is None or candidate) and not fields:
        return 0
    if candidate and amount is None and fields < 2:
        return 0
    # Evidence from independent labels and fields outweighs isolated digits or accidental glyphs.
    readable = len(re.findall(r"[\u3400-\u9fffA-Za-z]", text)) / max(1, len(text.strip()))
    return min(4, len(labels)) + 2 * min(fields, 3) + 3 * (amount is not None) + int(readable >= .25)


def _payment_layout(text):
    # LocalOCR rows are sorted by vertical word-box centres. Recognize only the
    # success receipt with a distinct title, amount, time and order reference.
    lines = list(_lines(text))
    positions = []
    for pattern in (r"(?:付款成功|支付成功)$", r"(?:支付金额|付款金额|实付金额)", r"(?:支付时间|付款时间)", r"(?:商户订单号|交易单号)"):
        matches = [i for i, line in enumerate(lines) if re.match(pattern, line)]
        if len(matches) != 1:
            return 0
        positions.append(matches[0])
    title, amount, time, order = positions
    if title < amount < min(time, order):
        return 1
    if title > amount > max(time, order):
        return -1
    return 0


def _inspect_raster_core(full, probe, half_turn, reread, info, state, collect, requested_role=None, *, has_oriented: bool = True):
    rotation = state.rotation
    text = full(rotation)
    result = _image_parse(text)
    baseline = _direction_score(text, result)
    clear_payment = result.role == "payment" and result.status == "parsed" and result.paid_amount_cents is not None
    if (half_turn and has_oriented and clear_payment and result.event_date and (result.order_no or result.payment_no)
            and not any(f.get("field") == "payment_exception" for f in result.extracted_facts)
            and state.rotation_source == "auto" and not rotation
            and not info.reason and _payment_layout(text) == -1):
        def confirmed_upright(candidate, previous):
            parsed = _image_parse(candidate)
            if (_payment_layout(candidate) == 1 and parsed.preserves_evidence(previous)
                    and _direction_score(candidate, parsed, candidate=True) >= max(7, baseline)):
                return parsed
            return None
        try:
            thumbnail_result = confirmed_upright(half_turn(), result)
            if thumbnail_result is not None:
                candidate = full(180)
                final_result = confirmed_upright(candidate, thumbnail_result)
                if final_result is not None:
                    text, result, rotation = candidate, final_result, 180
        except RuntimeError:
            pass
    if (probe and has_oriented and state.rotation_source == "auto" and not rotation and not info.reason
            and baseline < 7 and not clear_payment
            and not any(f.get("field") == "payment_exception" for f in result.extracted_facts)):
        try:
            scores = sorted(((_direction_score(t, _image_parse(t), candidate=True), a)
                             for a, t in probe().items()), reverse=True)
            if len(scores) == 3 and scores[0][0] >= max(7, baseline + 2, scores[1][0] + 2):
                angle = scores[0][1]
                candidate = full(angle)
                parsed = _image_parse(candidate)
                if _direction_score(candidate, parsed, candidate=True) >= max(7, baseline + 2, scores[1][0] + 2):
                    text, result, rotation = candidate, parsed, angle
        except RuntimeError:
            pass  # Keep the original read when optional probes exceed native limits.
    if collect:
        collect(text)
    if requested_role and result.role != requested_role:
        result = _image_parse(text, requested_role)
    if reread and missing_debit(result):
        try:
            reads = reread(rotation)
            result = reconcile_debit_reads(result, (parse_screenshot(t) for t in reads))
        except RuntimeError:
            pass
    return result.model_copy(update={"rotation": rotation})


def _inspect_raster(ocr, path, info, state, collect, requested_role=None):
    oriented = getattr(ocr, "oriented_layout", None)
    read = getattr(ocr, "recognize_layout", ocr.recognize)
    probe = getattr(ocr, "probe_orientations", None)
    half_turn = getattr(ocr, "probe_upside_down", None)
    reread = getattr(ocr, "payment_rereads", None)
    return _inspect_raster_core(
        lambda angle: oriented(path, info.exif, angle) if oriented else read(path),
        (lambda: probe(path, info.exif)) if probe else None,
        (lambda: half_turn(path, info.exif)) if half_turn else None,
        (lambda rot: reread(path, info.exif, rot) if oriented else reread(path)) if reread else None,
        info, state, collect, requested_role, has_oriented=bool(oriented),
    )


def _inspect_raster_bytes(ocr: LocalOCR, image_bytes: bytes, info, state, collect, requested_role=None):
    return _inspect_raster_core(
        lambda angle: ocr.oriented_layout_bytes(image_bytes, info.exif, angle),
        lambda: ocr.probe_orientations_bytes(image_bytes, info.exif),
        lambda: ocr.probe_upside_down_bytes(image_bytes, info.exif),
        lambda rot: ocr.payment_rereads_bytes(image_bytes, info.exif, rot),
        info, state, collect, requested_role, has_oriented=True,
    )


def inspect_source(
    data: bytes,
    name: str,
    digest: str,
    store: FileStore,
    ocr: OCRProvider,
    fmt: str,
    *,
    ocr_image_path: Path | None = None,
    ocr_image_bytes: bytes | None = None,
    _ocr_image_pinned: bool = False,
    collect_ocr=None,
    orientation=None,
    requested_role=None,
) -> SourceFile:
    name = PureWindowsPath(name).name or "未命名"
    companion_bytes = ocr_image_bytes
    if companion_bytes is None and ocr_image_path is not None:
        companion_bytes = (
            store._read_bytes_safe(ocr_image_path)
            if ocr_image_path.is_relative_to(store.root)
            else ocr_image_path.read_bytes()
        )
    pinned_companion = ocr_image_path if (_ocr_image_pinned and ocr_image_path is not None and companion_bytes is not None) else None
    has_companion = companion_bytes is not None
    if fmt == "pdf":
        def read_pages(reader, indices):
            recovered = _ocr_pdf_pages(reader, indices, store, ocr, companion_bytes, pinned_companion)
            # Only offer text when every page came from OCR. A mixed document's
            # other pages may contain conflicting transaction evidence.
            if collect_ocr and len(recovered) == len(reader.pages):
                collect_ocr("\n".join(recovered[i] for i in sorted(recovered)))
            return recovered
        result = parse_pdf(data, ocr_pages=read_pages, ocr_unrecognized=has_companion,
                           requested_role=requested_role)
    elif fmt in PARSERS:
        result = PARSERS[fmt](data)
    elif has_companion or fmt in OCR_FORMATS:
        state = orientation or ParseResult()
        info = image_info(data)
        def inspect_image_bytes(raw_bytes: bytes, suffix: str, img_info, img_state, *, pinned_path: Path | None = None):
            if _is_unpatched_local_ocr(ocr):
                return _inspect_raster_bytes(ocr, raw_bytes, img_info, img_state, collect_ocr, requested_role)
            if img_info.needs_upright(img_state.rotation) and not hasattr(ocr, "oriented_layout"):
                png = LocalOCR.encode_png(raw_bytes, img_info.exif, img_state.rotation)
                return _with_image(png, ".png", store, lambda p: _inspect_raster(ocr, p, img_info, img_state, collect_ocr, requested_role))
            if pinned_path is not None:
                return _inspect_raster(ocr, pinned_path, img_info, img_state, collect_ocr, requested_role)
            return _with_image(raw_bytes, suffix, store, lambda p: _inspect_raster(ocr, p, img_info, img_state, collect_ocr, requested_role))
        try:
            if info.reason == MULTIFRAME:
                raise RuntimeError(info.reason)
            if companion_bytes is not None and (fmt not in RASTER_TYPES or not info.mime):
                # A companion may supply text for a HEIF; it cannot establish the original's orientation.
                companion_info = image_info(companion_bytes)
                if companion_info.reason == MULTIFRAME:
                    raise RuntimeError(companion_info.reason)
                fixed = state.model_copy(update={"rotation_source": "manual"})
                result = inspect_image_bytes(companion_bytes, ".png", companion_info, fixed, pinned_path=pinned_companion)
            else:
                result = inspect_image_bytes(data, "." + fmt, info, state)
        except (RuntimeError, ValueError) as exc:
            result = ParseResult(ocr_error=str(exc), rotation=state.rotation)
        result = result.model_copy(update={"rotation_source": state.rotation_source,
                                          "rotation_version": state.rotation_version})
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


def _vision_fields(base, updates):
    facts = list(base.extracted_facts)
    for key in ("amount_cents", "event_date"):
        value = updates.get(key)
        if value is not None and value != getattr(base, key):
            facts.append(dict(field=key, value=value.isoformat() if key == "event_date" else value, source="vision"))
    return base.model_copy(update={**updates, "extracted_facts": facts})


def enhance_image(local, previous, data, companion, config, send, read_upright=None):
    if not vision_allowed(local, previous, config):
        return local
    if not (is_heif_container(data) or (preview_type(data) or "").startswith("image/")
            or data.startswith((b"BM", b"II*\x00", b"MM\x00*"))):
        return local
    info = image_info(data)
    if info.reason == MULTIFRAME:
        return local
    if local.rotation or info.needs_upright(0) or info.mime in ("image/bmp", "image/tiff"):
        if info.reason or read_upright is None:
            return local
        try:
            image, _ = read_upright(data, local.sha256, info.exif, local.rotation)
        except (OSError, ValueError) as exc:
            return local.model_copy(update={"llm_error": str(exc)})
    else:
        image = data
        if companion is not None and is_heif_container(data):
            image = companion if isinstance(companion, (bytes, bytearray)) else companion.read_bytes()
            companion_info = image_info(image)
            if companion_info.reason:
                return local
            if companion_info.needs_upright(0):
                try:
                    image = LocalOCR.encode_png(image, companion_info.exif, 0)
                except ValueError as exc:
                    return local.model_copy(update={"llm_error": str(exc)})
    mime = preview_type(image)
    if not mime or not mime.startswith("image/"):
        return local
    try:
        result = llm_vision.recognize(config, image, mime, send)
        conflicts = []
        authoritative = previous.manual_role or previous.valid_paid_amount is not None or previous.invoice is not None
        role = previous.role if authoritative else local.role
        if role not in ("other", result.role) or (previous.manual_role and role != result.role):
            conflicts.append("role")
        known_amount = previous.valid_paid_amount if previous.valid_paid_amount is not None else local.amount_cents
        if known_amount is not None and result.amount_cents is not None and known_amount != result.amount_cents:
            conflicts.append("amount")
        known_invoice = previous.invoice or local.invoice
        if known_invoice and (not result.invoice or result.invoice.invoice_no != known_invoice.invoice_no
                              or result.invoice.amount_cents != known_invoice.amount_cents):
            conflicts.append("invoice")
        if local.event_date and result.event_date and result.event_date != local.event_date:
            conflicts.append("date")
        if PAYMENT_BLOCKERS.intersection(previous.payment_exceptions + local.payment_exceptions):
            conflicts.append("payment")
        if conflicts:
            evidence = next((f.get("snippet") for f in local.extracted_facts if f.get("field") == "role"), "")
            weak_role = (conflicts == ["role"] and not authoritative and not known_invoice
                         and known_amount is None and evidence not in ("账单详情", "支付凭证", "付款记录", "订单详情"))
            candidate = VisionCandidate(role=result.role, amount_cents=result.amount_cents,
                                        event_date=result.event_date, invoice=result.invoice, conflicts=conflicts, weak_role=weak_role)
            updates = {"vision_candidate": candidate, "role_review_required": local.role_review_required or weak_role,
                       "llm_error": None, "llm_error_code": None}
            if role == result.role and "payment" not in conflicts and "invoice" not in conflicts:
                if local.event_date is None:
                    updates["event_date"] = result.event_date
                if known_amount is None:
                    updates["amount_cents"] = result.amount_cents
            if not weak_role:
                updates["llm_error"] = "识别依据存在冲突，请核对原件"
            base = previous if previous.valid_paid_amount is not None or previous.invoice else local
            return _vision_fields(base, updates)
        # Keep nested InvoiceRecord typed when copying into the stored model.
        updates = {name: getattr(result, name) for name in result.model_fields_set
                   if name not in {"provider", "rotation", "rotation_source", "rotation_version"}}
        if result.amount_cents is None:
            updates.pop("amount_cents", None)
        if local.role != "other" and not local.role_review_required:
            updates = {name: value for name, value in updates.items()
                       if name in ("amount_cents", "event_date", "invoice", "item_title")
                       and getattr(local, name) is None and value is not None}
            if result.status == "parsed":
                updates["status"] = "parsed"
        updates["event_date"] = local.event_date or result.event_date
        return _vision_fields(local, updates)
    except llm_vision.VisionCancelled:
        return local
    except llm_vision.VisionError as exc:
        return local.model_copy(update={"llm_error": str(exc), "llm_error_code": exc.code})
