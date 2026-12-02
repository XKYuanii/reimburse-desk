"""Offline OCR. The Windows adapter uses the installed OS language packs."""

from collections import defaultdict
import os
import subprocess
from pathlib import Path
from typing import Protocol


class OCRProvider(Protocol):
    def recognize(self, path: Path) -> str: ...


class LocalOCR:
    def recognize(self, path: Path) -> str:
        return self._run([str(path.resolve())])

    def recognize_layout(self, path: Path) -> str:
        return self._rows(self._run(["-ImagePath", str(path.resolve()), "-Layout"]))

    def payment_rereads(self, path: Path):
        for scale in (55, 75, 125):
            yield self._rows(self._run(["-ImagePath", str(path.resolve()), "-Layout",
                                        "-ScalePercent", str(scale)]))

    def recognize_bytes(self, data: bytes) -> str:
        """Use the same layout pipeline without staging an image on disk."""
        return self._rows(self._run(["-FromStdin", "-Layout"], data))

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
        ordered = sorted((y + h / 2, x, h, value) for x, y, _, h, value in words)
        rows = []
        row = []
        center = height = 0
        for mid, x, h, value in ordered:
            if row and abs(mid - center) > max(3, min(height, h) * 0.56):
                rows.append(" ".join(v for _, v in sorted(row)))
                row = []
            if not row:
                center, height = mid, h
            row.append((x, value))
        if row:
            rows.append(" ".join(v for _, v in sorted(row)))
        return "\n".join(rows)

    @staticmethod
    def _run(arguments: list[str], data: bytes | None = None) -> str:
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
        if result.returncode == 2:
            raise RuntimeError("Windows OCR 缺少可用的识别语言包，请在 Windows 语言设置中安装")
        if result.returncode == 4:
            raise RuntimeError("Windows OCR 图片或词框数量超限")
        if result.returncode == 3:
            raise RuntimeError("Windows OCR 图片解码失败，请检查原图或补传 PNG")
        if result.returncode:
            raise RuntimeError(f"Windows OCR 识别失败（退出码 {result.returncode}）")
        return result.stdout.decode("utf-8-sig", errors="replace").strip()
