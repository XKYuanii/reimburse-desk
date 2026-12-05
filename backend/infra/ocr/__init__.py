"""Offline OCR. The Windows adapter uses the installed OS language packs."""

import atexit
from collections import defaultdict
import os
from queue import Empty, Queue
import re
import struct
import subprocess
import time
from pathlib import Path
from threading import BoundedSemaphore, Lock, Thread, Timer, current_thread
from typing import Protocol

_ORIG_SUBPROCESS_RUN = subprocess.run


class OCRProvider(Protocol):
    def recognize(self, path: Path) -> str: ...


def _read_exact(stream, count: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < count:
        part = stream.read(count - len(chunks))
        if not part:
            raise EOFError("WinRT daemon stream closed")
        chunks.extend(part)
    return bytes(chunks)


def _parse_daemon_args(arguments: list[str]) -> dict | None:
    req = {
        "ImagePath": "",
        "FromStdin": False,
        "Layout": False,
        "ScalePercent": 100,
        "Rotation": 0,
        "Exif": 0,
        "Probe": False,
        "Thumbnail": False,
        "EncodePng": False,
        "CheckImage": False,
        "PdfPage": -1,
    }
    i = 0
    n = len(arguments)
    while i < n:
        arg = arguments[i]
        if arg == "-FromStdin":
            req["FromStdin"] = True
        elif arg == "-Layout":
            req["Layout"] = True
        elif arg == "-Probe":
            req["Probe"] = True
        elif arg == "-Thumbnail":
            req["Thumbnail"] = True
        elif arg == "-EncodePng":
            req["EncodePng"] = True
        elif arg == "-CheckImage":
            req["CheckImage"] = True
        elif arg in ("-ImagePath", "-ScalePercent", "-Rotation", "-Exif", "-PdfPage"):
            if i + 1 >= n:
                return None
            val = arguments[i + 1]
            i += 1
            if arg == "-ImagePath":
                req["ImagePath"] = val
            else:
                try:
                    req[arg[1:]] = int(val)
                except ValueError:
                    return None
        elif not arg.startswith("-") and not req["ImagePath"]:
            req["ImagePath"] = arg
        else:
            return None
        i += 1
    if req["Rotation"] not in (0, 90, 180, 270) or not (0 <= req["Exif"] <= 8) or not (-1 <= req["PdfPage"] <= 12):
        return None
    return req


class _WinRTWorker:
    def __init__(self, powershell: Path, script: Path, *, startup_timeout: float = 15.0):
        self._proc = subprocess.Popen(
            [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-NonInteractive", "-File", str(script), "-Daemon"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._responses: Queue[tuple[str, int, bytes | Exception]] = Queue(maxsize=1)
        self.uses = 0
        self._closed = False
        self._timed_out = False
        self._close_lock = Lock()
        self._reader = Thread(target=self._read_loop, name="winrt-ocr-reader", daemon=True)
        self._reader.start()
        try:
            kind, _, payload = self._responses.get(timeout=max(0.05, startup_timeout))
        except Empty as exc:
            self.close(polite=False)
            raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=startup_timeout) from exc
        if kind != "ready":
            self.close(polite=False)
            raise OSError(f"WinRT daemon failed handshake: {payload}")

    def _read_loop(self) -> None:
        out = self._proc.stdout
        assert out is not None
        try:
            magic = _read_exact(out, 4)
            if magic != b"RDY1":
                self._responses.put(("error", -1, OSError(f"Bad ready magic: {magic!r}")))
                return
            self._responses.put(("ready", 0, b""))
            while True:
                header = _read_exact(out, 12)
                tag, code, length = struct.unpack("<4sii", header)
                if tag != b"RSP1" or length < 0 or length > 67_108_864:
                    self._responses.put(("error", -1, OSError(f"Bad response header: {tag!r}/{length}")))
                    return
                body = _read_exact(out, length) if length else b""
                self._responses.put(("resp", code, body))
                body = b""
                header = b""
        except Exception as exc:
            if not self._closed:
                try:
                    self._responses.put_nowait(("error", -1, exc))
                except Exception:
                    pass

    def _kill_on_timeout(self) -> None:
        self._timed_out = True
        self.close(polite=False)

    def call(self, req: dict, data: bytes | None, *, deadline: float) -> tuple[int, bytes]:
        if self._closed or self._proc.poll() is not None or self._proc.stdin is None:
            self.close(polite=False)
            raise OSError("WinRT daemon is not running")
        if "\t" in req["ImagePath"] or "\n" in req["ImagePath"] or "\r" in req["ImagePath"]:
            raise OSError("Invalid ImagePath characters for daemon")
        hdr = "\t".join((
            req["ImagePath"],
            "1" if req["FromStdin"] else "0",
            "1" if req["Layout"] else "0",
            str(req["ScalePercent"]),
            str(req["Rotation"]),
            str(req["Exif"]),
            "1" if req["Probe"] else "0",
            "1" if req["Thumbnail"] else "0",
            "1" if req["EncodePng"] else "0",
            "1" if req["CheckImage"] else "0",
            str(req["PdfPage"]),
        )).encode("utf-8")
        payload = data or b""
        if len(payload) > 67_108_864:
            return 4, b""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self.close(polite=False)
            raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=30.0)
        watchdog = Timer(remaining, self._kill_on_timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                self._proc.stdin.write(struct.pack("<I", len(hdr)))
                self._proc.stdin.write(hdr)
                self._proc.stdin.write(struct.pack("<I", len(payload)))
                if payload:
                    self._proc.stdin.write(payload)
                self._proc.stdin.flush()
            except OSError as exc:
                self.close(polite=False)
                if self._timed_out or time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=30.0) from exc
                raise OSError("WinRT daemon write failed") from exc
            wait_left = deadline - time.monotonic()
            if wait_left <= 0:
                self.close(polite=False)
                raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=30.0)
            try:
                kind, code, out = self._responses.get(timeout=wait_left)
            except Empty as exc:
                self.close(polite=False)
                raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=30.0) from exc
        finally:
            watchdog.cancel()
        if self._timed_out:
            self.close(polite=False)
            raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=30.0)
        if kind != "resp" or isinstance(out, Exception):
            self.close(polite=False)
            raise OSError("WinRT daemon crashed") from (out if isinstance(out, Exception) else None)
        self.uses += 1
        return code, out

    def close(self, *, polite: bool = False) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            if not polite:
                # Fault / timeout path: terminate child FIRST to unblock any pending pipe write/read immediately.
                try:
                    if self._proc.poll() is None:
                        self._proc.kill()
                except Exception:
                    pass
            else:
                try:
                    if self._proc.stdin and self._proc.poll() is None:
                        self._proc.stdin.write(b"\x00\x00\x00\x00")
                        self._proc.stdin.flush()
                except Exception:
                    pass
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            try:
                if self._proc.poll() is None:
                    if polite:
                        try:
                            self._proc.wait(timeout=0.3)
                        except subprocess.TimeoutExpired:
                            self._proc.kill()
                    self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            try:
                if self._proc.stdout:
                    self._proc.stdout.close()
            except Exception:
                pass
            if self._reader.is_alive() and self._reader is not current_thread():
                try:
                    self._reader.join(timeout=0.5)
                except Exception:
                    pass


_POOL_SLOTS = BoundedSemaphore(2)
_POOL_LOCK = Lock()
_IDLE_WORKERS: list[_WinRTWorker] = []
_ALL_WORKERS: set[_WinRTWorker] = set()
_POOL_REFS = 0
_POOL_WAS_RETAINED = False
_POOL_EPOCH = 0
_MAX_USES_PER_WORKER = 256


def _shutdown_workers(*, polite: bool = False) -> None:
    global _POOL_EPOCH
    with _POOL_LOCK:
        _POOL_EPOCH += 1
        workers = list(_ALL_WORKERS)
        _IDLE_WORKERS.clear()
        _ALL_WORKERS.clear()
    for w in workers:
        w.close(polite=polite)


def _shutdown_idle_workers() -> None:
    global _POOL_EPOCH
    with _POOL_LOCK:
        if _POOL_REFS > 0:
            return
        _POOL_EPOCH += 1
        idle = list(_IDLE_WORKERS)
        _IDLE_WORKERS.clear()
        for w in idle:
            _ALL_WORKERS.discard(w)
    for w in idle:
        w.close(polite=True)


atexit.register(_shutdown_workers)


def _raise_for_code(code: int) -> None:
    if code == 6:
        raise IndexError("PDF 页码超出范围")
    if code == 2:
        raise RuntimeError("Windows OCR 缺少可用的识别语言包，请在 Windows 语言设置中安装")
    if code == 4:
        raise RuntimeError("Windows OCR 图片或词框数量超限")
    if code == 3:
        raise RuntimeError("Windows OCR 图片解码失败，请检查原图或补传 PNG")
    if code == 5:
        raise RuntimeError("多页图片或动图仅保留完整原件")
    if code:
        raise RuntimeError(f"Windows OCR 识别失败（退出码 {code}）")


class LocalOCR:
    _pdf_slots = BoundedSemaphore(2)

    @staticmethod
    def retain_pool() -> None:
        global _POOL_REFS, _POOL_WAS_RETAINED
        with _POOL_LOCK:
            _POOL_WAS_RETAINED = True
            _POOL_REFS += 1

    @staticmethod
    def release_pool() -> None:
        global _POOL_REFS, _POOL_EPOCH
        idle: list[_WinRTWorker] = []
        with _POOL_LOCK:
            if _POOL_REFS > 0:
                _POOL_REFS -= 1
            if _POOL_REFS == 0:
                _POOL_EPOCH += 1
                idle = list(_IDLE_WORKERS)
                _IDLE_WORKERS.clear()
                for w in idle:
                    _ALL_WORKERS.discard(w)
        for w in idle:
            w.close(polite=True)

    @classmethod
    def pdf_page(cls, data: bytes, page: int) -> bytes:
        deadline = time.monotonic() + 30.0
        with _POOL_LOCK:
            borrow_epoch = _POOL_EPOCH
        wait = deadline - time.monotonic()
        if wait <= 0 or not cls._pdf_slots.acquire(timeout=wait):
            raise ValueError("此 PDF 无法生成高清预览")
        try:
            try:
                args = ["-FromStdin", "-PdfPage", str(page)]
                if getattr(cls.run_bytes, "__func__", cls.run_bytes) is _ORIG_RUN_BYTES:
                    result = cls.run_bytes(args, data, deadline=deadline, borrow_epoch=borrow_epoch)
                else:
                    result = cls.run_bytes(args, data)
            except RuntimeError as exc:
                raise ValueError("此 PDF 无法生成高清预览") from exc
        finally:
            cls._pdf_slots.release()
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

    def oriented_layout_bytes(self, data: bytes, exif: int, rotation: int) -> str:
        return self._rows(self._run(["-FromStdin", "-Layout", "-Exif", str(exif), "-Rotation", str(rotation)], data))

    def probe_orientations_bytes(self, data: bytes, exif: int) -> dict[int, str]:
        output = self._run(["-FromStdin", "-Layout", "-Probe", "-Exif", str(exif)], data)
        blocks: dict[int, list[str]] = {}
        for line in output.splitlines():
            if line.startswith("ANGLE "):
                angle = int(line[6:])
                blocks[angle] = []
            else:
                blocks[angle].append(line)
        return {angle: self._rows("\n".join(lines)) for angle, lines in blocks.items()}

    def probe_upside_down_bytes(self, data: bytes, exif: int) -> str:
        return self._rows(self._run(["-FromStdin", "-Layout", "-Thumbnail", "-Exif", str(exif), "-Rotation", "180"], data))

    def payment_rereads_bytes(self, data: bytes, exif: int = 0, rotation: int = 0):
        for scale in (55, 75, 125):
            yield self._rows(self._run(["-FromStdin", "-Layout", "-ScalePercent", str(scale),
                                        "-Exif", str(exif), "-Rotation", str(rotation)], data))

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
    def _run_oneshot(powershell: Path, script: Path, arguments: list[str], data: bytes | None, timeout: float = 30.0) -> bytes:
        try:
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-NonInteractive", "-File", str(script), *arguments],
                input=data, capture_output=True, timeout=max(0.05, timeout), creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Windows OCR 超时") from exc
        except OSError as exc:
            raise RuntimeError("无法启动 Windows OCR") from exc
        _raise_for_code(result.returncode)
        return result.stdout

    @staticmethod
    def run_bytes(
        arguments: list[str],
        data: bytes | None = None,
        *,
        deadline: float | None = None,
        borrow_epoch: int | None = None,
    ) -> bytes:
        if os.name != "nt":
            raise RuntimeError("当前系统没有配置 OCR 服务")
        script = Path(__file__).with_name("recognize.ps1")
        powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if deadline is None:
            deadline = time.monotonic() + 30.0
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError("Windows OCR 超时")
            return LocalOCR._run_oneshot(powershell, script, arguments, data, timeout=left)
        req = _parse_daemon_args(arguments)
        if req is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError("Windows OCR 超时")
            return LocalOCR._run_oneshot(powershell, script, arguments, data, timeout=left)
        if borrow_epoch is None:
            with _POOL_LOCK:
                borrow_epoch = _POOL_EPOCH
        slot_wait = deadline - time.monotonic()
        if slot_wait <= 0 or not _POOL_SLOTS.acquire(timeout=slot_wait):
            raise RuntimeError("Windows OCR 超时")
        try:
            worker = None
            stale: list[_WinRTWorker] = []
            with _POOL_LOCK:
                if _POOL_EPOCH == borrow_epoch:
                    while _IDLE_WORKERS:
                        candidate = _IDLE_WORKERS.pop()
                        if candidate._proc.poll() is None and not candidate._closed:
                            worker = candidate
                            break
                        _ALL_WORKERS.discard(candidate)
                        stale.append(candidate)
            for dead in stale:
                dead.close(polite=False)
            try:
                if worker is None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(cmd="recognize.ps1 -Daemon", timeout=30.0)
                    worker = _WinRTWorker(powershell, script, startup_timeout=min(15.0, left))
                    with _POOL_LOCK:
                        if _POOL_EPOCH == borrow_epoch and (_POOL_REFS > 0 or not _POOL_WAS_RETAINED):
                            _ALL_WORKERS.add(worker)
                code, out = worker.call(req, data, deadline=deadline)
            except subprocess.TimeoutExpired as exc:
                if worker is not None:
                    with _POOL_LOCK:
                        _ALL_WORKERS.discard(worker)
                    worker.close(polite=False)
                raise RuntimeError("Windows OCR 超时") from exc
            except OSError:
                if worker is not None:
                    with _POOL_LOCK:
                        _ALL_WORKERS.discard(worker)
                    worker.close(polite=False)
                left = deadline - time.monotonic()
                if left <= 0:
                    raise RuntimeError("Windows OCR 超时") from None
                return LocalOCR._run_oneshot(powershell, script, arguments, data, timeout=left)
            else:
                keep = False
                with _POOL_LOCK:
                    if (
                        _POOL_EPOCH == borrow_epoch
                        and (_POOL_REFS > 0 or not _POOL_WAS_RETAINED)
                        and worker.uses < _MAX_USES_PER_WORKER
                        and not worker._closed
                        and worker._proc.poll() is None
                    ):
                        _IDLE_WORKERS.append(worker)
                        keep = True
                    else:
                        _ALL_WORKERS.discard(worker)
                if not keep:
                    worker.close(polite=True)
        finally:
            _POOL_SLOTS.release()
        _raise_for_code(code)
        return out


_ORIG_RUN_BYTES = getattr(LocalOCR.run_bytes, "__func__", LocalOCR.run_bytes)
