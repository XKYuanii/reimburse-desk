"""Bounded, sequential material import from the multipart spool."""
from collections import Counter
from io import BytesIO
from pathlib import PureWindowsPath
import re
import sqlite3
import stat
from xml.parsers import expat
import zipfile
import zlib

from backend.core.capture import is_heif_container
from .backup import DATABASE, MANIFEST
from .documents import PREVIEW_TYPES, SUPPORTED, preview_type

MAX_ARCHIVE = 128 * 1024**2
MAX_MEMBER = 32 * 1024**2
MAX_EXPANDED = 256 * 1024**2
MAX_MEMBERS = 1000
MAX_DIRECTORY = 2 * 1024**2
MAX_DEPTH = 8
CHUNK = 64 * 1024
RAR_HINT = "请先解压 RAR 后拖入文件夹，或改用 ZIP"
BACKUP_HINT = "这是工作区备份包，请前往「设置与关于 → 数据与备份」执行恢复"


class ArchiveLimit(ValueError):
    pass


def _directory(stream):
    # ZipFile eagerly loads the entire central directory in its constructor.
    end = zipfile._EndRecData(stream)
    if not end:
        raise zipfile.BadZipFile()
    if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_MEMBERS or end[zipfile._ECD_SIZE] > MAX_DIRECTORY:
        raise ArchiveLimit("ZIP 条目数或中央目录大小超过上限")
    archive = zipfile.ZipFile(stream)
    if len(archive.infolist()) > MAX_MEMBERS:
        archive.close()
        raise ArchiveLimit("ZIP 条目数超过上限")
    return archive


def _skip_reason(info):
    name = info.orig_filename
    parts = name.rstrip("/").split("/")
    if (name != info.filename or PureWindowsPath(name).anchor or "\\" in name
            or any(p in ("", ".", "..") or ":" in p or any(ord(c) < 32 for c in p) for p in parts)):
        return "不安全路径"
    if info.flag_bits & 1:
        return "加密条目"
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFREG, stat.S_IFDIR) or info.external_attr & 0x400:
        return "链接或特殊文件"
    if len(parts) - 1 > MAX_DEPTH:
        return "目录超过八层"
    suffix = PureWindowsPath(name).suffix.lower()[1:]
    if suffix == "zip":
        return "已跳过内嵌 ZIP"
    if suffix == "rar":
        return RAR_HINT
    if suffix not in SUPPORTED | {"avif"}:
        return "不支持的文件类型"
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return "不支持的压缩方式"
    return ""


def _matches(data, suffix):
    if suffix in PREVIEW_TYPES:
        return preview_type(data) == PREVIEW_TYPES[suffix]
    if suffix == "ofd":
        with _directory(BytesIO(data)) as package:
            return any(name == "OFD.xml" or re.fullmatch(r"Doc_[0-9]+/(?:Document\.xml|Attachs/[^/]+\.xml)", name)
                       for name in package.namelist())
    if suffix == "xml":
        def reject_dtd(*args):
            raise ValueError()
        parser = expat.ParserCreate()
        parser.StartDoctypeDeclHandler = reject_dtd
        parser.Parse(data, True)
        return True
    if suffix in ("heic", "heif"):
        return is_heif_container(data)
    if suffix == "avif":
        size = int.from_bytes(data[:4], "big")
        return (data[4:8] == b"ftyp" and 16 <= size <= len(data)
                and any(data[i:i+4] in (b"avif", b"avis") for i in (8, *range(16, min(size, 256), 4))))
    if suffix == "bmp":
        return data.startswith(b"BM")
    return data.startswith((b"II*\0", b"MM\0*"))  # TIFF


def import_archive(stream, import_one):
    receipts = []
    reasons = Counter()
    imported = reused = skipped = failed = expanded = 0
    file_count = 0
    stopped = ""
    if stream.seek(0, 2) > MAX_ARCHIVE:
        raise ArchiveLimit("材料 ZIP 上限为 128 MiB")
    stream.seek(0)
    if stream.read(7).startswith(b"Rar!\x1a\x07"):
        raise ValueError(RAR_HINT)
    try:
        with _directory(stream) as archive:
            names = set(archive.namelist())
            if {MANIFEST, DATABASE} <= names or {"manifest.json", "reimburse.db"} <= names:
                raise ValueError(BACKUP_HINT)
            file_count = sum(not info.is_dir() for info in archive.infolist())
            if sum(info.file_size for info in archive.infolist()) > MAX_EXPANDED:
                raise ArchiveLimit("ZIP 总展开体积超过 256 MiB")
            for info in archive.infolist():
                if info.is_dir():
                    continue
                reason = _skip_reason(info)
                if reason:
                    skipped += 1
                    reasons[reason] += 1
                    continue
                if info.file_size > MAX_MEMBER:
                    raise ArchiveLimit("单份材料超过 32 MiB，已停止导入")
                name = PureWindowsPath(info.filename).name
                try:
                    with archive.open(info) as member, BytesIO() as original:
                        while chunk := member.read(CHUNK):
                            expanded += len(chunk)
                            if expanded > MAX_EXPANDED or original.tell() + len(chunk) > MAX_MEMBER:
                                raise ArchiveLimit("实际展开体积超过上限，已停止导入")
                            original.write(chunk)
                        data = original.getvalue()
                    if len(data) != info.file_size or not _matches(data, PureWindowsPath(name).suffix.lower()[1:]):
                        raise ValueError()
                    receipt, duplicate = import_one(data, name)
                    receipts.append({"name": name, "receipt": receipt, "reused": duplicate})
                    reused += int(duplicate)
                    imported += int(not duplicate)
                except ArchiveLimit:
                    raise
                except (ValueError, EOFError, OSError, RuntimeError, zipfile.BadZipFile,
                        expat.ExpatError, zlib.error, sqlite3.Error):
                    failed += 1
                    reasons["材料内容无效或入库失败"] += 1
    except ArchiveLimit as exc:
        stopped = str(exc)
        remaining = file_count - imported - reused - skipped - failed
        if remaining > 0:
            skipped += remaining
            reasons["达到上限后未导入"] += remaining
    except (zipfile.BadZipFile, EOFError, UnicodeError):
        raise ValueError("ZIP 目录无效或文件已损坏") from None
    return {"receipts": receipts, "imported": imported, "reused": reused, "skipped": skipped,
            "failed": failed, "reasons": reasons, "stopped": stopped}
