"""Offline OCR. The Windows adapter uses the installed OS language packs."""

from collections import defaultdict
import os
import re
import struct
import subprocess
from pathlib import Path
from threading import BoundedSemaphore
from typing import Protocol


class OCRProvider(Protocol):
    def recognize(self, path: Path) -> str: ...


class LocalOCR:
    _pdf_slots = BoundedSemaphore(2)

    @classmethod
    def pdf_page(cls, data: bytes, page: int) -> bytes:
        with cls._pdf_slots:
            try:
                result = cls.run_bytes(["-FromStdin", "-PdfPage", str(page)], data)
            except RuntimeError as exc:
                raise ValueError("此 PDF 无法生成高清预览") from exc
        if page:
            if len(result) < 24 or not result.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("无法生成 PDF 页面 PNG")
            width, height = struct.unpack_from(">II", result, 16)
            if not (0 < width <= 2400 and 0 < height <= 2400):
                raise ValueError("PDF 页面尺寸超限")
        return result

    def recognize(self, path: Path) -> str:
        return self._run([str(path.resolve())])

    def recognize_layout(self, path: Path) -> str:
        return self._rows(self._run(["-ImagePath", str(path.resolve()), "-Layout"]))

    def oriented_layout(self, path, exif, rotation):
        return self._rows(self._run(["-ImagePath", str(path.resolve()), "-Layout",
                                     "-Exif", str(exif), "-Rotation", str(rotation)]))

    def probe_orientations(self, path, exif):
        output = self._run(["-ImagePath", str(path.resolve()), "-Layout", "-Probe", "-Exif", str(exif)])
        blocks = {}
        for line in output.splitlines():
            if line.startswith("ANGLE "):
                angle = int(line[6:])
                blocks[angle] = []
            else:
                blocks[angle].append(line)
        return {angle: self._rows("\n".join(lines)) for angle, lines in blocks.items()}

    def probe_upside_down(self, path, exif):
        return self._rows(self._run(["-ImagePath", str(path.resolve()), "-Layout", "-Thumbnail",
                                     "-Exif", str(exif), "-Rotation", "180"]))

    def payment_rereads(self, path: Path, exif=0, rotation=0):
        for scale in (55, 75, 125):
            yield self._rows(self._run(["-ImagePath", str(path.resolve()), "-Layout",
                                        "-ScalePercent", str(scale), "-Exif", str(exif), "-Rotation", str(rotation)]))

    def recognize_bytes(self, data: bytes) -> str:
        """Use the same layout pipeline without staging an image on disk."""
        return self._rows(self._run(["-FromStdin", "-Layout"], data))

    @staticmethod
    def encode_png(data: bytes, exif: int, rotation: int) -> bytes:
        try:
            png = LocalOCR.run_bytes(["-FromStdin", "-EncodePng", "-Exif", str(exif), "-Rotation", str(rotation)], data)
        except RuntimeError as exc:
            raise ValueError(f"无法生成回正副本：{exc}") from exc
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("无法生成回正 PNG")
        return png

    @staticmethod
    def _rows(output: str) -> str:
        words, numeric = set(), set()
        for line in output.splitlines():
            x, y, width, height, value = line.split("\t", 4)
            dest = numeric if x.startswith("@") else words
            dest.add((int(x.lstrip("@")), int(y), int(width), int(height), value))
        buckets = defaultdict(list)
        for word in words:
            x, y, w, h, _ = word
            buckets[(int(x+w/2)//64, int(y+h/2)//64)].append(word)
        work = 0
        for x, y, w, h, value in sorted(numeric):
            if value.startswith(("Y", "y")):
                value = "¥" + value[1:]
            nearby = []
            for bx in range((x-1)//64, (x+w+1)//64+1):
                for by in range((y-1)//64, (y+h+1)//64+1):
                    bucket = buckets.get((bx, by), ())
                    work += 1 + len(bucket)
                    if work > 500_000:
                        raise RuntimeError("OCR 词框布局超限")
                    nearby.extend(bucket)
            covered = {word for word in nearby if word in words and x - 1 <= word[0] + word[2] / 2 <= x + w + 1
                       and y - 1 <= word[1] + word[3] / 2 <= y + h + 1}
            # Substitute only a numeric region. Preserve Chinese field labels.
            if covered and all(not any("\u4e00" <= c <= "\u9fff" and c != "一" for c in word[4]) for word in covered):
                words.difference_update(covered)
                words.add((x, y, w, h, value))
        def receipt_row(row):
            cells = sorted(row)
            text = " ".join(v for _, _, _, v in cells)
            # A Chinese recognizer may miss the decimal glyph between adjacent
            # price boxes. Only repair the value in an explicit settlement cell.
            if not re.search(r"实付[款价]", "".join(text.split())):
                return text
            for i in range(2, len(cells)):
                x, _, h, fraction = cells[i]
                left, width, height, whole = cells[i-1]
                if (cells[i-2][3] in ("¥", "￥") and re.fullmatch(r"\d{1,8}", whole)
                        and re.fullmatch(r"\d{1,2}", fraction)):
                    if min(h,height)*0.15 <= x-left-width <= min(h,height)*0.55:
                        cells[i-1] = (left, width, height, whole + "." + fraction)
                        cells[i] = (x, 0, h, "")
                    else:
                        # Preserve the uncertain boundary for text-only parsers.
                        cells[i] = (x, 0, h, "| " + fraction)
            return " ".join(v for _, _, _, v in cells if v)

        ordered = sorted((y + h / 2, x, w, h, value) for x, y, w, h, value in words)
        rows = []
        row = []
        center = height = 0
        for mid, x, w, h, value in ordered:
            if row and abs(mid - center) > max(3, min(height, h) * 0.56):
                rows.append(receipt_row(row))
                row = []
            if not row:
                center, height = mid, h
            row.append((x, w, h, value))
        if row:
            rows.append(receipt_row(row))
        return "\n".join(rows)

    @staticmethod
    def _run(arguments: list[str], data: bytes | None = None) -> str:
        return LocalOCR.run_bytes(arguments, data).decode("utf-8-sig", errors="replace").strip()

    @staticmethod
    def run_bytes(arguments: list[str], data: bytes | None = None) -> bytes:
        if os.name != "nt":
            raise RuntimeError("当前系统没有配置 OCR 服务")
        script = Path(__file__).with_name("recognize.ps1")
        powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        try:
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-NonInteractive", "-File", str(script), *arguments],
                input=data, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Windows OCR 超时") from exc
        except OSError as exc:
            raise RuntimeError("无法启动 Windows OCR") from exc
        if result.returncode == 6:
            raise IndexError("PDF 页码超出范围")
        if result.returncode == 2:
            raise RuntimeError("Windows OCR 缺少可用的识别语言包，请在 Windows 语言设置中安装")
        if result.returncode == 4:
            raise RuntimeError("Windows OCR 图片或词框数量超限")
        if result.returncode == 3:
            raise RuntimeError("Windows OCR 图片解码失败，请检查原图或补传 PNG")
        if result.returncode == 5:
            raise RuntimeError("多页图片或动图仅保留完整原件")
        if result.returncode:
            raise RuntimeError(f"Windows OCR 识别失败（退出码 {result.returncode}）")
        return result.stdout
