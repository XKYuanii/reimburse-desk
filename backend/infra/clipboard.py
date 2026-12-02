"""Read one bounded snapshot of the local Windows clipboard."""
import ctypes
import os
import stat
import struct
import time
import zlib
from ctypes import wintypes as wt
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MAX_FILES = 20
MAX_BYTES = 32 * 1024 * 1024
EMPTY = "剪贴板中没有可读取的 PDF/图片，若从微信复制请打开文件所在位置后复制或直接拖入"
FORMATS = {".pdf", ".xml", ".ofd", ".png", ".jpg", ".jpeg", ".heic", ".heif", ".bmp", ".tif", ".tiff", ".webp", ".gif"}


@dataclass
class ClipboardItem:
    name: str = ""
    data: bytes = b""
    error: str = ""


def _chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


def dib_png(dib: bytes) -> bytes:
    """Decode packed Windows RGB, bitfield and indexed DIBs within the intake limit."""
    if len(dib) < 40 or len(dib) > MAX_BYTES:
        raise ValueError("剪贴板位图大小异常")
    header, w, h, planes, bits, encoding = struct.unpack_from("<IiiHHI", dib)
    colors = struct.unpack_from("<I", dib, 32)[0]
    if (header not in (40, 52, 56, 108, 124) or header > len(dib) or planes != 1 or
            w <= 0 or h == 0 or w * abs(h) > MAX_BYTES // 4 or bits not in (1, 4, 8, 16, 24, 32)
            or encoding not in (0, 3, 6) or (encoding and bits not in (16, 32))):
        raise ValueError("剪贴板位图格式或尺寸不受支持")
    offset = header
    masks = ()
    if encoding:
        count = 4 if encoding == 6 or header >= 56 else 3
        if (header != 40 and header < 40 + count * 4) or len(dib) < 40 + count * 4:
            raise ValueError("剪贴板位图色彩数据不完整")
        masks = struct.unpack_from("<" + "I" * count, dib, 40)
        if header == 40:
            offset += count * 4
    elif bits == 16:
        masks = (0x7c00, 0x03e0, 0x001f)
    if masks and (not all(masks[:3]) or any(m >> bits or m & sum(masks[:i]) for i, m in enumerate(masks))):
        raise ValueError("剪贴板位图色彩掩码异常")
    channels = [(m, (m & -m).bit_length() - 1) for m in masks if m]
    if any((m >> shift) & ((m >> shift) + 1) for m, shift in channels):
        raise ValueError("剪贴板位图色彩掩码异常")
    if bits <= 8:
        colors = colors or 1 << bits
        if colors > 1 << bits:
            raise ValueError("剪贴板位图调色板异常")
    palette_at = offset
    offset += colors * 4
    if header == 124:
        profile, length = struct.unpack_from("<II", dib, 112)
        if length and profile == offset:
            offset += length
    stride = ((bits * w + 31) // 32) * 4
    if offset + stride * abs(h) > len(dib):
        raise ValueError("剪贴板位图像素不完整")
    alpha = len(channels) == 4
    compressor = zlib.compressobj()
    compressed = bytearray()
    for y in range(abs(h)):
        start = offset + (y if h < 0 else h - 1 - y) * stride
        row = dib[start:start + stride]
        if bits in (24, 32) and (not encoding or masks[:3] == (0xff0000, 0xff00, 0xff) and not alpha):
            step = bits // 8
            rgb = bytearray(w * 3)
            for c in range(3):
                rgb[c::3] = row[2-c:w*step:step]
        elif bits <= 8:
            rgb = bytearray()
            for x in range(w):
                bit = x * bits
                index = (row[bit // 8] >> (8 - bits - bit % 8)) & ((1 << bits) - 1)
                if index >= colors:
                    raise ValueError("剪贴板位图调色板索引异常")
                ptr = palette_at + 4 * index
                rgb.extend(dib[ptr:ptr+3][::-1])
        else:
            rgb = bytearray()
            size = bits // 8
            for x in range(w):
                pixel = int.from_bytes(row[x*size:(x+1)*size], "little")
                rgb.extend(((pixel & m) >> shift) * 255 // (m >> shift) for m, shift in channels)
        compressed.extend(compressor.compress(b"\0" + rgb))
    compressed.extend(compressor.flush())
    ihdr = struct.pack(">IIBBBBB", w, abs(h), 8, 6 if alpha else 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")
    if len(png) > MAX_BYTES:
        raise ValueError("转换后的 PNG 超过 32 MiB")
    return png


MAX_BATCH = 64 * 1024 * 1024


def _file_item(name, remaining=MAX_BATCH):
    path = Path(name)
    if (not path.is_absolute() or len(path.drive) != 2 or ":" in str(path)[2:]
            or ".." in path.parts or path.suffix.lower() not in FORMATS or path.is_reserved()):
        return ClipboardItem(error="仅支持本地普通 PDF、OFD、XML 或图片文件")
    try:
        if any(p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT for p in (path, *path.parents)):
            raise ValueError
        with path.open("rb") as stream:
            import msvcrt
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            final_name = kernel.GetFinalPathNameByHandleW
            final_name.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
            buf = ctypes.create_unicode_buffer(32768)
            size = final_name(msvcrt.get_osfhandle(stream.fileno()), buf, len(buf), 0)
            if not 0 < size < len(buf) or not buf.value.startswith("\\\\?\\") or Path(buf.value[4:]) != path:
                raise ValueError
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
                raise ValueError
            if info.st_size > remaining:
                return ClipboardItem(error="批次超过 64 MiB，请分批粘贴")
            data = stream.read(info.st_size + 1)
            if len(data) != info.st_size:
                raise ValueError
        return ClipboardItem(path.name, data)
    except (OSError, ValueError):
        return ClipboardItem(error="文件不可读取，请确认是本地普通文件且大小在 32 MiB 内")


def _function(dll, name, result, *args):
    func = getattr(dll, name)
    func.restype = result
    func.argtypes = args
    return func


class _Clipboard:
    def __init__(self):
        user, kernel, shell = (ctypes.WinDLL(n, use_last_error=True) for n in ("user32", "kernel32", "shell32"))
        self.open = _function(user, "OpenClipboard", wt.BOOL, wt.HWND)
        self.close = _function(user, "CloseClipboard", wt.BOOL)
        self.sequence = _function(user, "GetClipboardSequenceNumber", wt.DWORD)
        self.available = _function(user, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT)
        self.get = _function(user, "GetClipboardData", wt.HANDLE, wt.UINT)
        self.png = _function(user, "RegisterClipboardFormatW", wt.UINT, wt.LPCWSTR)("PNG")
        self.query = _function(shell, "DragQueryFileW", wt.UINT, wt.HANDLE, wt.UINT, wt.LPWSTR, wt.UINT)
        self.size = _function(kernel, "GlobalSize", ctypes.c_size_t, wt.HANDLE)
        self.lock = _function(kernel, "GlobalLock", ctypes.c_void_p, wt.HANDLE)
        self.unlock = _function(kernel, "GlobalUnlock", wt.BOOL, wt.HANDLE)

    def snapshot(self, check):
        if self.available(15):  # CF_HDROP
            handle = self.get(15)
            if not handle:
                raise ValueError("剪贴板文件列表读取失败")
            count = self.query(handle, 0xffffffff, None, 0)
            if count > MAX_FILES:
                raise ValueError("每次最多粘贴 20 份材料，请分批复制")
            items = []
            for i in range(count):
                check()
                length = self.query(handle, i, None, 0)
                if not 0 < length < 32768:
                    items.append(ClipboardItem(error="剪贴板文件路径异常"))
                    continue
                buf = ctypes.create_unicode_buffer(length + 1)
                if self.query(handle, i, buf, len(buf)) != length:
                    items.append(ClipboardItem(error="剪贴板文件路径读取失败"))
                else:
                    items.append(buf.value)
            return "files", items
        for fmt in (self.png, 17, 8):  # CF_DIBV5 / CF_DIB
            if not fmt or not self.available(fmt):
                continue
            handle = self.get(fmt)
            size = self.size(handle) if handle else 0
            if not 0 < size <= MAX_BYTES:
                raise ValueError("剪贴板图片为空或超过 32 MiB")
            ptr = self.lock(handle)
            if not ptr:
                raise ValueError("剪贴板图片读取失败")
            try:
                data = ctypes.string_at(ptr, size)
            finally:
                self.unlock(handle)
            return ("png" if fmt == self.png else "dib"), data
        return "files", []


def _materialize(kind, raw, check):
    if kind == "files":
        result = []
        remaining = MAX_BATCH
        for entry in raw:
            check()
            item = entry if isinstance(entry, ClipboardItem) else _file_item(entry, remaining)
            remaining -= len(item.data)
            result.append(item)
        return result
    if kind == "dib":
        raw = dib_png(raw)
    else:
        if (len(raw) < 33 or raw[:16] != b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
                or zlib.crc32(raw[12:29]) != int.from_bytes(raw[29:33], "big")):
            raise ValueError("剪贴板 PNG 文件头异常")
        w, h = struct.unpack_from(">II", raw, 16)
        if not w or not h or w*h > 32_000_000 or max(w,h) > 32768:
            raise ValueError("剪贴板 PNG 尺寸超限")
    return [ClipboardItem(datetime.now().strftime("clipboard-%Y%m%d-%H%M%S.png"), raw)]


def read_clipboard():
    if os.name != "nt":
        raise ValueError("原生剪贴板仅在 Windows 本机可用")
    api = _Clipboard()
    sequence = api.sequence()

    def check():
        if api.sequence() != sequence:
            raise ValueError("复制内容已改变，请重新粘贴")

    for attempt in range(3):
        check()
        if api.open(None):
            try:
                check()
                kind, raw = api.snapshot(check)
                check()
            finally:
                api.close()
            items = _materialize(kind, raw, check)
            check()
            return items
        if attempt < 2:
            time.sleep(0.04)
    raise ValueError("剪贴板正被占用，请稍后重试")
