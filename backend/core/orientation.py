"""Orientation and frame metadata used by recognition, preview and financial export."""
from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class ImageInfo:
    mime: str = ""
    exif: int = 1
    reason: str = ""

    def needs_upright(self, rotation):
        return not self.reason and (self.exif != 1 or rotation != 0)


MULTIFRAME = "多页图片或动图仅保留完整原件"


def _ifd(data: bytes):
    data = data.removeprefix(b"Exif\0\0")
    order = {b"II*\0": "<", b"MM\0*": ">"}[data[:4]]
    offset, = struct.unpack_from(order + "I", data, 4)
    count, = struct.unpack_from(order + "H", data, offset)
    next_page, = struct.unpack_from(order + "I", data, offset + 2 + count * 12)
    orientation = 1
    for i in range(count):
        entry = offset + 2 + i * 12
        tag, kind, size = struct.unpack_from(order + "HHI", data, entry)
        if (tag, kind, size) == (274, 3, 1):
            orientation, = struct.unpack_from(order + "H", data, entry + 8)
            if not 1 <= orientation <= 8:
                raise ValueError("invalid EXIF orientation")
            break
    return orientation, bool(next_page)


def _jpeg(data):
    pos = 2
    while pos < len(data) and data[pos] == 255:
        while data[pos] == 255:
            pos += 1
        marker = data[pos]
        pos += 1
        if marker in (0xda, 0xd9):
            break
        size, = struct.unpack_from(">H", data, pos)
        if size < 2 or pos + size > len(data):
            raise ValueError("invalid JPEG segment")
        if marker == 0xe1 and data.startswith(b"Exif\0\0", pos + 2):
            return _ifd(data[pos + 8:pos + size])[0]
        pos += size
    return 1


def _chunks(data, png):
    pos = 8 if png else 12
    orientation = 1
    while pos + 8 <= len(data):
        if png:
            size, tag = struct.unpack_from(">I4s", data, pos)
        else:
            tag, size = struct.unpack_from("<4sI", data, pos)
        start = pos + 8
        if start + size > len(data):
            raise ValueError("invalid image chunk")
        if tag in (b"acTL", b"ANIM", b"ANMF") or (tag == b"VP8X" and size and data[start] & 2):
            return orientation, True
        if tag in (b"EXIF", b"eXIf"):
            orientation = _ifd(data[start:start + size])[0]
        pos = start + size + (4 if png else size % 2)
    return orientation, False


def _gif_multiple(data):
    def palette(flags):
        return 3 * (2 << (flags & 7)) if flags & 128 else 0
    pos = 13 + palette(data[10])
    frames = 0
    while pos < len(data):
        marker = data[pos]
        if marker == 0x3b:
            return False
        if marker == 0x2c:
            frames += 1
            if frames > 1:
                return True
            pos += 11 + palette(data[pos + 9])
        elif marker == 0x21:
            pos += 2
        else:
            raise ValueError("invalid GIF block")
        while data[pos]:
            pos += 1 + data[pos]
        pos += 1
    raise ValueError("incomplete GIF")


def image_info(data: bytes) -> ImageInfo:
    mime = ""
    try:
        if data.startswith(b"\xff\xd8\xff"):
            return ImageInfo("image/jpeg", _jpeg(data))
        if data.startswith((b"II*\0", b"MM\0*")):
            mime = "image/tiff"
            exif, multi = _ifd(data)
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
            exif, multi = _chunks(data, True)
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            mime = "image/webp"
            exif, multi = _chunks(data, False)
        elif data.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
            exif, multi = 1, _gif_multiple(data)
        elif data.startswith(b"BM"):
            return ImageInfo("image/bmp")
        else:
            return ImageInfo(reason="此格式不支持旋转")
        return ImageInfo(mime, exif, MULTIFRAME if multi else "")
    except (IndexError, KeyError, ValueError, struct.error):
        return ImageInfo(mime or "image/jpeg", reason="无法读取图片方向或帧信息")
