import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from .bundler import draft_title, payment_groups
from .matcher import content_hash, mixed_itineraries
from .models import ExpenseAttachment, ExpenseItem, Mode, SourceFile, yuan
from .orientation import image_info


@dataclass(frozen=True)
class Copy:
    sha256: str
    mode: Mode


@dataclass(frozen=True)
class ExportFile:
    source: SourceFile
    link: ExpenseAttachment
    copy: Copy | None = None


@dataclass(frozen=True)
class ExportItem:
    item: ExpenseItem
    files: Sequence[ExportFile]
    transactions: Sequence[dict] = ()


_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\.|$)", re.I)


_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _clean(name: str) -> str:
    name = unicodedata.normalize("NFC", _INVALID_XML.sub("_", name))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    if _RESERVED.match(name):
        name = "_" + name
    return name or "未命名"


def _truncate(name: str, units: int) -> str:
    return name.encode("utf-16-le")[:2 * units].decode("utf-16-le", errors="ignore").rstrip(". ")


def _take_name(prefix, description, marker, ending, used, limit):
    """Only the description may shrink; keep markers, collision numbers and extensions intact."""
    counter = 1
    while True:
        collision = f"（{counter}）" if counter > 1 else ""
        suffix = marker + collision + ending
        available = limit - len((prefix + suffix).encode("utf-16-le")) // 2
        name = prefix + _truncate(description, available) + suffix
        if name.casefold() not in used:
            used.add(name.casefold())
            return name
        counter += 1


_HAN = r"\u3400-\u9fff\U00020000-\U0002fa1f"
_ROLE_NAMES = {"payment": "支付记录", "invoice": "发票", "detail": "订单详情", "itinerary": "行程单"}
_EXTENSIONS = {"pdf": ".pdf", "png": ".png", "jpg": ".jpg", "jpeg": ".jpg", "xml": ".xml", "ofd": ".ofd",
               "heic": ".heic", "heif": ".heic", "webp": ".webp", "bmp": ".bmp", "gif": ".gif",
               "tif": ".tif", "tiff": ".tif"}


def _verified(data: bytes, expected: str, kind: str) -> bytes:
    if content_hash(data) != expected:
        raise ValueError(f"{kind} SHA-256 校验失败，已中止导出（预期 {expected}）")
    return data


def _chinese(value):
    value = _INVALID_XML.sub("", value or "")
    # Drop entire foreign annotations and identifiers, including their digits.
    value = re.sub(r"[（(][^()（）]*[)）]", lambda m: m[0] if re.search(f"[{_HAN}]", m[0]) else "", value)
    value = re.sub(r"[A-Za-zＡ-Ｚａ-ｚ0-9_-]*[A-Za-zＡ-Ｚａ-ｚ][A-Za-zＡ-Ｚａ-ｚ0-9_-]*|\d{7,}", "", value)
    value = re.sub(f"[^{_HAN}0-9０-９（）()、，。·＝=＋+×％% .-]", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" .·－-、，")
    value = re.sub(rf"(?<=[{_HAN}]) (?=[{_HAN}])", "", value)
    return value if re.search(f"[{_HAN}]", value) else ""


def _transaction_name(files):
    # Keep filename-derived draft titles out of the delivery. An English-only
    # preferred source can still have a Chinese counterpart in this transaction.
    preferred = draft_title(files, filename_fallback=False)
    return (_chinese(preferred) or next((name for f in files if (name := _chinese(f.item_title))), "")
            or next((name for f in files if (name := _chinese(f.merchant))), ""))


def project_expense(entry, index):
    item = entry.item
    sources = {f.source.sha256: f.source for f in entry.files}
    groups = [[sources[h] for h in tx["source_hashes"] if h in sources] for tx in entry.transactions]
    names = [_transaction_name(group) for group in groups or [list(sources.values())]]
    combined = len(names) > 1
    manual = _chinese(item.title) if item.title_locked or not item.auto_created else ""
    title = manual or ("合并报销" if combined else names[0])
    reason = _chinese(item.reason)
    if item.category == "transport":
        title = manual or ("交通费" if combined else title or "交通费")
        if reason and reason not in title:
            if title.endswith("车费") and reason.startswith(title[:-2]):
                title = reason + "（车费）"
            else:
                title += "（" + reason + "）"
    title = title or (f"报销事项{index:02d}" if index is not None else "导出时编号")
    display = title
    if combined:
        title += f"（合报{len(names)}笔）"
        display = "\n".join([title, *(name or (f"报销事项{n:02d}" if index is not None else "导出时编号")
                                      for n, name in enumerate(names, 1))])
    return title, display, names


def _row(sheet, row_idx: int, values):
    for col_idx, raw in enumerate(values, 1):
        val = _INVALID_XML.sub("", raw) if isinstance(raw, str) else raw
        cell = sheet.cell(row=row_idx, column=col_idx, value=val)
        if isinstance(val, str):
            cell.data_type = "s"  # Even a manually confirmed title beginning with '=' is text.
            cell.number_format = "@"
        elif isinstance(val, Decimal):
            cell.number_format = "0.00"


def export_zip(items: Sequence[ExportItem], read_original: Callable[[str], bytes],
               read_copy: Callable[[str], bytes], *, observations: Sequence[SourceFile] = (),
               read_upright=None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment

    for entry in items:
        if mixed_itineraries(f.source for f in entry.files):
            raise ValueError(f"「{entry.item.title}」含多份行程单，请按行程单拆分事项后导出")
    workbook = Workbook()
    expenses = workbook.active
    expenses.title = "报销事项"
    expenses.freeze_panes = "A2"
    expenses.column_dimensions["A"].width = 64
    expenses.column_dimensions["B"].width = 18
    wrap_align = Alignment(wrap_text=True, vertical="center")
    current_row = 1
    _row(expenses, current_row, ["项目", "申报金额"])
    folders = set()
    pending = 0
    claim_total = 0
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for index, entry in enumerate(items, 1):
            item = entry.item
            title, display, transaction_names = project_expense(entry, index)
            # A pending amount at submission is itself a snapshot, including on re-export.
            cents = item.confirmed_amount_cents if item.progress == "unsubmitted" else item.submitted_amount_cents
            folder_amount = "待核对" if cents is None else yuan(cents).rstrip("0").rstrip(".") + "元"
            folder = _take_name("", _clean(title), "", " " + folder_amount, folders, 80)
            archive.writestr(folder + "/", b"")
            if cents is None:
                pending += 1
                display += "（待核对）"
            else:
                claim_total += cents
            current_row += 1
            _row(expenses, current_row, [display, None if cents is None else Decimal(yuan(cents))])
            expenses.cell(current_row, 1).alignment = wrap_align
            expenses.cell(current_row, 2).number_format = "0.00"

            by_source = {sha: n for n, tx in enumerate(entry.transactions, 1) for sha in tx["source_hashes"]}
            debits = {}
            sources = {f.source.sha256: f.source for f in entry.files}
            for tx in entry.transactions:
                groups = payment_groups(sources[h] for h in tx["source_hashes"] if h in sources)
                if len(groups) > 1 and all(group[0].payment_no for group in groups):
                    for sequence, group in enumerate(groups, 1):
                        debits.update((f.sha256, sequence) for f in group)
            names = set()
            statements = set()
            counts = Counter()
            for f in entry.files:
                src = f.source
                shared = "transaction_id" in f.link.model_fields_set and f.link.transaction_id is None
                n = by_source.get(src.sha256, 1)
                prefix = f"第{n:02d}笔－" if len(transaction_names) > 1 else ""
                if shared:
                    prefix = "本事项共用－"
                role = _ROLE_NAMES.get(src.role, "其他材料")
                if src.sha256 in debits:
                    role += f"{debits[src.sha256]:02d}"
                counts[n, role] += 1
                if src.role == "other" or (src.role == "itinerary" and counts[n, role] > 1):
                    role += f"{counts[n, role]:02d}"
                brief = "" if shared else transaction_names[n-1]
                if not (shared and src.role == "itinerary") and not brief and len(transaction_names) == 1 and (item.title_locked or not item.auto_created):
                    brief = _chinese(item.title)
                description = "－" + _clean(brief) if brief else ""
                review = "（待核对）" if src.role_review_required or (src.role == "invoice" and not src.invoice) else ""
                ext = _EXTENSIONS.get(src.format.lower(), ".bin")
                raw = _verified(read_original(src.sha256), src.sha256, "原件")
                replaces_original = (src.role == "itinerary" and ext == ".pdf" and f.copy is not None
                                     and f.copy.mode in ("overlay", "appendix"))
                if not replaces_original:
                    original = "（原件）" if src.role == "itinerary" else ""
                    filename = _take_name(prefix + role, description, review + original, ext, names, 96)
                    original_dir = folder
                    info = image_info(raw)
                    if src.rotation or info.needs_upright(0):
                        if info.reason or not read_upright:
                            raise ValueError("无法生成回正副本：" + (info.reason or "缺少图像编码器"))
                        png, sha = read_upright(raw, src.sha256, info.exif, src.rotation)
                        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                            raise ValueError("回正副本不是有效的 PNG 图片")
                        upright = _take_name(prefix + role, description, review + "（回正）", ".png", names, 96)
                        archive.writestr(folder + "/" + upright, _verified(png, sha, "回正副本"))
                        if not (f.copy and f.copy.mode == "standalone"):
                            original_dir += "/原始文件"
                    archive.writestr(original_dir + "/" + filename, raw)
                if f.copy and f.copy.mode == "standalone":
                    if f.copy.sha256 not in statements:
                        name = _take_name("", "出行事由说明", "", ".pdf", names, 96)
                        archive.writestr(folder + "/" + name, _verified(read_copy(f.copy.sha256), f.copy.sha256, "出行事由说明"))
                        statements.add(f.copy.sha256)
                elif f.copy:
                    annotated = _verified(read_copy(f.copy.sha256), f.copy.sha256, "行程单副本")
                    copy = _take_name(prefix + role, description, review + "（含出行事由）", ".pdf", names, 96)
                    archive.writestr(folder + "/" + copy, annotated)
        label = f"已核定小计（{pending} 笔待核对）" if 0 < pending < len(items) else "申报合计"
        current_row += 1
        _row(expenses, current_row, [label, "待核对" if pending and pending == len(items) else Decimal(yuan(claim_total))])
        excel = BytesIO()
        workbook.save(excel)
        archive.writestr("报销清单.xlsx", excel.getvalue())
    return output.getvalue()
