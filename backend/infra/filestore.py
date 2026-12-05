import hashlib
import os
from contextlib import contextmanager, suppress
import re
import secrets
import stat
import struct
import tempfile
import threading
from pathlib import Path

from backend.core.matcher import content_hash
from .ocr import LocalOCR

if os.name == "nt":
    import _winapi
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _KERNEL32.CreateEventW.restype = wintypes.HANDLE
    _KERNEL32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _KERNEL32.OpenEventW.restype = wintypes.HANDLE
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL
    _RENAME_HDR_FMT = "<QQI" if ctypes.sizeof(ctypes.c_void_p) == 8 else "<III"
    _TLS = threading.local()

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]


def is_safe_real_dir(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) and not bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _final_path_by_handle(handle_val: int, *, err_msg: str = "材料存储路径已重定向，已停止访问") -> Path:
    buf = getattr(_TLS, "path_buf", None)
    if buf is None:
        buf = ctypes.create_unicode_buffer(1024)
        _TLS.path_buf = buf
    size = _KERNEL32.GetFinalPathNameByHandleW(wintypes.HANDLE(handle_val), buf, len(buf), 0)
    if size >= len(buf):
        buf = ctypes.create_unicode_buffer(32768)
        size = _KERNEL32.GetFinalPathNameByHandleW(wintypes.HANDLE(handle_val), buf, len(buf), 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    if size >= len(buf):
        raise ValueError(err_msg)
    actual = buf.value.removeprefix("\\\\?\\")
    if actual.startswith("UNC\\"):
        actual = "\\\\" + actual[4:]
    return Path(actual)


def _verify_handle_attrs(
    handle_val: int,
    *,
    expect_dir: bool,
    err_msg: str = "材料存储路径已重定向，已停止访问",
) -> tuple[int, int, int, int]:
    info = _BY_HANDLE_FILE_INFORMATION()
    if not _KERNEL32.GetFileInformationByHandle(wintypes.HANDLE(handle_val), ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    attrs = int(info.dwFileAttributes)
    is_dir = bool(attrs & 0x10)
    is_reparse = bool(attrs & 0x400)
    if is_reparse or is_dir != expect_dir:
        raise ValueError(err_msg)
    return (
        int(info.dwVolumeSerialNumber),
        int(info.nFileIndexHigh),
        int(info.nFileIndexLow),
        int(info.nNumberOfLinks),
    )


def _write_all_handle(handle_val: int, data: bytes, *, flush: bool) -> None:
    view = memoryview(data)
    offset = 0
    total = len(view)
    h = wintypes.HANDLE(handle_val)
    while offset < total:
        chunk = bytes(view[offset : offset + 4 * 1024 * 1024])
        written = wintypes.DWORD(0)
        if not _KERNEL32.WriteFile(h, chunk, len(chunk), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value <= 0:
            raise OSError("写入暂存文件失败")
        offset += int(written.value)
    if flush and not _KERNEL32.FlushFileBuffers(h):
        raise ctypes.WinError(ctypes.get_last_error())


def _unlink_windows(path: Path):
    # Validate the opened file and delete through the same handle. A junction
    # swapped between a path check and an ordinary unlink must not redirect GC.
    handle = wintypes.HANDLE(_winapi.CreateFile(
        str(path), 0x10000, 7, 0, _winapi.OPEN_EXISTING, 0x00200000, 0,
    ))  # DELETE, share read/write/delete, FILE_FLAG_OPEN_REPARSE_POINT
    try:
        _verify_handle_attrs(handle.value, expect_dir=False, err_msg="材料存储路径已重定向，已停止清理")
        if _final_path_by_handle(handle.value, err_msg="材料存储路径已重定向，已停止清理") != path:
            raise ValueError("材料存储路径已重定向，已停止清理")
        delete = ctypes.c_ubyte(1)
        if not _KERNEL32.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle.value)


_GLOBAL_ACTIVE_OCR_DIRS: set[str] = set()
_GLOBAL_OCR_DIRS_LOCK = threading.Lock()


def _norm_dir_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _ocr_dir_event_name(norm_key: str) -> str:
    digest = hashlib.sha256(norm_key.encode("utf-8")).hexdigest()[:32]
    return f"Local\\ReimburseOcrDir_{digest}"


def _create_ocr_dir_pin(norm_key: str) -> int | None:
    if os.name != "nt":
        return 0
    ctypes.set_last_error(0)
    h = _KERNEL32.CreateEventW(None, True, True, _ocr_dir_event_name(norm_key))
    err = ctypes.get_last_error()
    if not h:
        raise ctypes.WinError(err or 8)
    if err == 183:  # ERROR_ALREADY_EXISTS: held by another process
        _KERNEL32.CloseHandle(wintypes.HANDLE(h))
        return None
    return int(h)


def _is_ocr_dir_pinned_anywhere(norm_key: str) -> bool:
    if norm_key in _GLOBAL_ACTIVE_OCR_DIRS:
        return True
    if os.name == "nt":
        ctypes.set_last_error(0)
        probe = _KERNEL32.OpenEventW(0x00100000, False, _ocr_dir_event_name(norm_key))
        if probe:
            _KERNEL32.CloseHandle(wintypes.HANDLE(probe))
            return True
        # Only ERROR_FILE_NOT_FOUND (2) proves the named kernel pin does not exist.
        # On ERROR_ACCESS_DENIED (5) or transient kernel errors, fail-safe assume pinned!
        if ctypes.get_last_error() != 2:
            return True
    return False


class FileStore:
    def __init__(self, root: Path):
        self.root = root = root.resolve()
        self.originals = root / "originals"
        self.derived = root / "derived"
        self.ocr_staging = root / "ocr_staging"
        self.upright = root / "upright-cache"
        self._active_ocr_dirs: set[Path] = set()
        self._active_ocr_dirs_lock = threading.Lock()

    @contextmanager
    def acquire_ocr_tempdir(self):
        with self._pin_safe_dir(self.ocr_staging, create=True):
            folder_path: Path | None = None
            norm_key: str | None = None
            kernel_pin: int = 0
            for _ in range(32):
                candidate = self.ocr_staging / f"ocr-tmp-{secrets.token_hex(8)}"
                cand_key = _norm_dir_key(candidate)
                with _GLOBAL_OCR_DIRS_LOCK, self._active_ocr_dirs_lock:
                    if cand_key in _GLOBAL_ACTIVE_OCR_DIRS:
                        continue
                    pin_h = _create_ocr_dir_pin(cand_key)
                    if pin_h is None:
                        continue
                    _GLOBAL_ACTIVE_OCR_DIRS.add(cand_key)
                    self._active_ocr_dirs.add(candidate)
                try:
                    os.mkdir(candidate, 0o700)
                except FileExistsError:
                    with _GLOBAL_OCR_DIRS_LOCK, self._active_ocr_dirs_lock:
                        _GLOBAL_ACTIVE_OCR_DIRS.discard(cand_key)
                        self._active_ocr_dirs.discard(candidate)
                        if pin_h:
                            _KERNEL32.CloseHandle(wintypes.HANDLE(pin_h))
                    continue
                except BaseException:
                    with _GLOBAL_OCR_DIRS_LOCK, self._active_ocr_dirs_lock:
                        _GLOBAL_ACTIVE_OCR_DIRS.discard(cand_key)
                        self._active_ocr_dirs.discard(candidate)
                        if pin_h:
                            _KERNEL32.CloseHandle(wintypes.HANDLE(pin_h))
                    raise
                folder_path = candidate
                norm_key = cand_key
                kernel_pin = pin_h
                break
            if folder_path is None or norm_key is None:
                raise FileExistsError("无法分配唯一的 OCR 临时目录")
            resolved_key: str | None = None
            resolved_pin: int = 0
            try:
                with suppress(OSError):
                    rk = _norm_dir_key(folder_path.resolve())
                    if rk != norm_key:
                        resolved_key = rk
                        with _GLOBAL_OCR_DIRS_LOCK:
                            _GLOBAL_ACTIVE_OCR_DIRS.add(rk)
                            rp = _create_ocr_dir_pin(rk)
                            if rp:
                                resolved_pin = rp
                with self._pin_safe_dir(folder_path, create=False):
                    yield folder_path
            finally:
                try:
                    with suppress(OSError):
                        with os.scandir(folder_path) as it:
                            for ch in it:
                                with suppress(OSError):
                                    if ch.is_file(follow_symlinks=False):
                                        self.unlink(Path(ch.path))
                    with suppress(OSError):
                        folder_path.rmdir()
                finally:
                    with _GLOBAL_OCR_DIRS_LOCK, self._active_ocr_dirs_lock:
                        _GLOBAL_ACTIVE_OCR_DIRS.discard(norm_key)
                        if resolved_key is not None:
                            _GLOBAL_ACTIVE_OCR_DIRS.discard(resolved_key)
                        self._active_ocr_dirs.discard(folder_path)
                        if resolved_pin:
                            _KERNEL32.CloseHandle(wintypes.HANDLE(resolved_pin))
                        if kernel_pin:
                            _KERNEL32.CloseHandle(wintypes.HANDLE(kernel_pin))

    def _ensure_safe_dir(self, directory: Path, *, create: bool = False) -> Path:
        if not directory.is_relative_to(self.root):
            raise ValueError("材料存储路径已重定向，已停止访问")
        rel_parts = directory.relative_to(self.root).parts
        cur = self.root
        if create:
            cur.mkdir(parents=True, exist_ok=True)
        try:
            st = cur.lstat()
        except FileNotFoundError:
            raise FileNotFoundError(directory) from None
        if not is_safe_real_dir(st):
            raise ValueError("材料存储路径已重定向，已停止访问")
        for part in rel_parts:
            cur = cur / part
            if create:
                cur.mkdir(exist_ok=True)
            try:
                st = cur.lstat()
            except FileNotFoundError:
                raise FileNotFoundError(directory) from None
            if not is_safe_real_dir(st):
                raise ValueError("材料存储路径已重定向，已停止访问")
        return cur

    @contextmanager
    def _pin_safe_dir(self, directory: Path, *, create: bool = False):
        self._ensure_safe_dir(directory, create=create)
        if os.name == "nt":
            # Open directory without FILE_SHARE_DELETE so neither this directory nor any
            # ancestor can be renamed, moved, or swapped to a junction during publication.
            try:
                dh = _winapi.CreateFile(str(directory), 0x80000000, 3, 0, _winapi.OPEN_EXISTING, 0x02200000, 0)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 267:
                    raise ValueError("材料存储路径已重定向，已停止访问") from None
                raise
            try:
                _verify_handle_attrs(dh, expect_dir=True)
                if _final_path_by_handle(dh) != directory:
                    raise ValueError("材料存储路径已重定向，已停止访问")
                yield directory
            finally:
                _winapi.CloseHandle(dh)
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open(self.root, flags)
            try:
                for part in directory.relative_to(self.root).parts:
                    child = os.open(part, flags, dir_fd=parent)
                    os.close(parent)
                    parent = child
                yield directory
            finally:
                os.close(parent)

    def _read_bytes_safe(self, target: Path) -> bytes:
        if not target.is_relative_to(self.root):
            raise ValueError("材料存储路径已重定向，已停止访问")
        if os.name == "nt":
            try:
                handle_val = _winapi.CreateFile(str(target), 0x80000000, 7, 0, _winapi.OPEN_EXISTING, 0x00200000, 0)
            except FileNotFoundError:
                self._ensure_safe_dir(target.parent, create=False)
                raise
            except OSError as exc:
                if getattr(exc, "winerror", None) == 267:
                    raise ValueError("材料存储路径已重定向，已停止访问") from None
                raise
            fd = -1
            try:
                _verify_handle_attrs(handle_val, expect_dir=False)
                if _final_path_by_handle(handle_val) != target:
                    raise ValueError("材料存储路径已重定向，已停止访问")
                fd = msvcrt.open_osfhandle(handle_val, os.O_RDONLY)
            except BaseException:
                if fd < 0:
                    _winapi.CloseHandle(handle_val)
                else:
                    os.close(fd)
                raise
            with os.fdopen(fd, "rb") as stream:
                return stream.read()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(self.root, flags)
        try:
            for part in target.parent.relative_to(self.root).parts:
                child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as stream:
            return stream.read()

    def _write_index_safe(self, index: Path, sha: str) -> None:
        with self._pin_safe_dir(index.parent, create=True):
            if os.name == "nt":
                tmp = index.parent / f"tmp{os.urandom(4).hex()}"
                # Open exclusive (dwShareMode=0) with DELETE right and rename via the open handle itself.
                ih = _winapi.CreateFile(str(tmp), 0xC0010000, 0, 0, 1, 0x00200080, 0)
                renamed = False
                try:
                    _verify_handle_attrs(ih, expect_dir=False)
                    if _final_path_by_handle(ih) != tmp or tmp.parent != index.parent:
                        raise ValueError("材料存储路径已重定向，已停止访问")
                    _write_all_handle(ih, sha.encode("ascii"), flush=False)
                    target_utf16 = str(index).encode("utf-16-le")
                    buf = ctypes.create_string_buffer(
                        struct.pack(_RENAME_HDR_FMT, 1, 0, len(target_utf16)) + target_utf16 + b"\x00\x00"
                    )
                    if not _KERNEL32.SetFileInformationByHandle(wintypes.HANDLE(ih), 3, buf, len(buf)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    renamed = True
                    if _final_path_by_handle(ih) != index:
                        raise ValueError("材料存储路径已重定向，已停止访问")
                finally:
                    _winapi.CloseHandle(ih)
                    if not renamed:
                        self.unlink(tmp)
                return
            with tempfile.NamedTemporaryFile(dir=index.parent, delete=False) as temp:
                tmp = Path(temp.name)
                try:
                    temp.write(sha.encode("ascii"))
                    temp.flush()
                except BaseException:
                    temp.close()
                    self.unlink(tmp)
                    raise
            try:
                os.replace(tmp, index)
            finally:
                self.unlink(tmp)

    def _upright_paths(self, digest, exif, rotation):
        directory = self.path(self.upright, digest)
        return directory / "blobs", directory / f"png-v1-{int(exif)}-{int(rotation)}.sha256"

    def read_verified_upright_blob(self, digest: str, blob_sha: str) -> bytes | None:
        blobs = self.path(self.upright, digest) / "blobs"
        target = self.path(blobs, blob_sha)
        try:
            png = self._read_bytes_safe(target)
        except FileNotFoundError:
            return None
        if content_hash(png) != blob_sha:
            raise ValueError("预览副本 SHA-256 校验失败")
        return png

    def store_upright_blob(self, digest: str, png: bytes, index_name: str | None = None) -> str:
        directory = self.path(self.upright, digest)
        blobs = directory / "blobs"
        sha = self.put(blobs, png)
        if index_name:
            self._write_index_safe(directory / index_name, sha)
        return sha

    def upright_hash(self, digest, exif, rotation):
        blobs, index = self._upright_paths(digest, exif, rotation)
        return self._cached_hash(blobs, index)

    def _cached_hash(self, blobs, index):
        try:
            sha = self._read_bytes_safe(index).decode("ascii").strip()
            if not re.fullmatch("[0-9a-f]{64}", sha):
                return None
            target = self.path(blobs, sha)
            if os.name == "nt":
                dh = _winapi.CreateFile(str(target), 0x80000000, 7, 0, _winapi.OPEN_EXISTING, 0x00200000, 0)
                try:
                    _verify_handle_attrs(dh, expect_dir=False)
                    if _final_path_by_handle(dh) != target:
                        raise ValueError("材料存储路径已重定向，已停止访问")
                finally:
                    _winapi.CloseHandle(dh)
                return sha
            self._read_bytes_safe(target)
            return sha
        except FileNotFoundError:
            return None

    def upright_png(self, data, digest, exif, rotation, *, verified: bool = False):
        if not verified and content_hash(data) != digest:
            raise ValueError("原件 SHA-256 校验失败")
        blobs, index = self._upright_paths(digest, exif, rotation)
        return self._cached_png(blobs, index, lambda: LocalOCR.encode_png(data, exif, rotation))

    def pdf_page_png_with_hash(self, data, digest, page):
        directory = self.path(self.upright, digest)
        return self._cached_png(directory / "blobs", directory / f"pdf-page-v1-{page}.sha256",
                                lambda: LocalOCR.pdf_page(data, page))

    def pdf_page_png(self, data, digest, page):
        return self.pdf_page_png_with_hash(data, digest, page)[0]

    def _cached_png(self, blobs, index, render):
        try:
            sha = self._read_bytes_safe(index).decode("ascii").strip()
            if re.fullmatch("[0-9a-f]{64}", sha):
                png = self._read_bytes_safe(self.path(blobs, sha))
                if content_hash(png) != sha:
                    raise ValueError("预览副本 SHA-256 校验失败")
                return png, sha
        except FileNotFoundError:
            pass
        png = render()
        sha = self.put(blobs, png)
        self._write_index_safe(index, sha)
        return png, sha

    def clear_upright(self, digest):
        directory = self.path(self.upright, digest)
        try:
            self._ensure_safe_dir(directory, create=False)
        except FileNotFoundError:
            return
        for path in directory.glob("blobs/*/*"):
            self.unlink(path)
        for shard in directory.glob("blobs/*"):
            try:
                if is_safe_real_dir(shard.lstat()):
                    shard.rmdir()
            except OSError:
                pass
        blobs_dir = directory / "blobs"
        try:
            if blobs_dir.exists() and is_safe_real_dir(blobs_dir.lstat()):
                blobs_dir.rmdir()
        except OSError:
            pass
        for path in directory.glob("*.sha256"):
            self.unlink(path)
        try:
            directory.rmdir()
        except OSError:
            pass

    def collect_upright(self, indexed: set[str]) -> set[str]:
        deferred: set[str] = set()
        try:
            root_info = self.upright.lstat()
        except FileNotFoundError:
            return deferred
        if not is_safe_real_dir(root_info):
            return deferred
        with os.scandir(self.upright) as shards:
            for shard in shards:
                if len(shard.name) != 2 or not all(c in "0123456789abcdef" for c in shard.name):
                    continue
                try:
                    if not is_safe_real_dir(shard.stat(follow_symlinks=False)):
                        continue
                except FileNotFoundError:
                    continue
                shard_path = Path(shard.path)
                with os.scandir(shard_path) as entries:
                    for entry in entries:
                        name = entry.name
                        if name in indexed:
                            continue
                        if len(name) == 64 and name.startswith(shard.name) and all(c in "0123456789abcdef" for c in name):
                            try:
                                self.clear_upright(name)
                            except OSError as exc:
                                if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32):
                                    deferred.add(name)
                                else:
                                    raise
        return deferred

    @staticmethod
    def path(area: Path, digest: str) -> Path:
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid SHA-256")
        return area / digest[:2] / digest

    def put(self, area: Path, content: bytes) -> str:
        digest = content_hash(content)
        dest = self.path(area, digest)
        def verify_existing():
            data = self._read_bytes_safe(dest)
            if content_hash(data) != digest:
                raise OSError("材料库已有文件 SHA-256 不符，请检查存储设备")

        with self._pin_safe_dir(dest.parent, create=True):
            try:
                verify_existing()
                return digest
            except FileNotFoundError:
                pass
            if os.name == "nt":
                # Keep staged handle open with FILE_SHARE_READ only (blocking concurrent write/rename/delete)
                # across WriteFile, FlushFileBuffers, CreateHardLink, and 96-bit NTFS FileIndex verification!
                tmp = dest.parent / f"tmp{os.urandom(4).hex()}"
                sh = _winapi.CreateFile(str(tmp), 0xC0000000, 1, 0, 1, 0x00200080, 0)
                try:
                    s_vol, s_hi, s_lo, _ = _verify_handle_attrs(sh, expect_dir=False)
                    if _final_path_by_handle(sh) != tmp or tmp.parent != dest.parent:
                        raise ValueError("材料存储路径已重定向，已停止访问")
                    _write_all_handle(sh, content, flush=True)
                    try:
                        os.link(tmp, dest)
                    except FileExistsError:
                        verify_existing()
                    else:
                        dh = _winapi.CreateFile(str(dest), 0x80000000, 7, 0, 3, 0x00200000, 0)
                        try:
                            d_vol, d_hi, d_lo, nlinks = _verify_handle_attrs(dh, expect_dir=False)
                            if (
                                _final_path_by_handle(dh) != dest
                                or (d_vol, d_hi, d_lo) != (s_vol, s_hi, s_lo)
                                or nlinks < 2
                            ):
                                raise ValueError("材料存储路径已重定向，已停止访问")
                        finally:
                            _winapi.CloseHandle(dh)
                finally:
                    _winapi.CloseHandle(sh)
                    self.unlink(tmp)
                return digest
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as staged:
                tmp = Path(staged.name)
                try:
                    staged.write(content)
                    staged.flush()
                    os.fsync(staged.fileno())
                except BaseException:
                    staged.close()
                    self.unlink(tmp)
                    raise
            try:
                os.link(tmp, dest)
            except FileExistsError:
                verify_existing()
            finally:
                self.unlink(tmp)
        return digest

    def original(self, digest: str) -> bytes:
        target = self.path(self.originals, digest)
        return self._read_bytes_safe(target)

    def verified_original(self, digest):
        data = self.original(digest)
        if content_hash(data) != digest:
            raise ValueError("原件 SHA-256 校验失败")
        return data

    def ocr_staging_bytes(self, digest: str) -> bytes:
        target = self.path(self.ocr_staging, digest)
        return self._read_bytes_safe(target)

    def verified_ocr_staging(self, digest: str) -> bytes:
        data = self.ocr_staging_bytes(digest)
        if content_hash(data) != digest:
            raise ValueError("识别伴随图 SHA-256 校验失败")
        return data

    @contextmanager
    def pinned_ocr_staging(self, digest: str | None):
        if not digest:
            yield None, None
            return
        target = self.path(self.ocr_staging, digest)
        if os.name == "nt":
            try:
                # Hold FILE_SHARE_READ only (dwShareMode=1): permits read-only opens while the
                # NT kernel blocks concurrent write, truncate, rename, or delete until exit.
                handle_val = _winapi.CreateFile(str(target), 0x80000000, 1, 0, _winapi.OPEN_EXISTING, 0x00200000, 0)
            except FileNotFoundError:
                self._ensure_safe_dir(target.parent, create=False)
                raise
            except OSError as exc:
                if getattr(exc, "winerror", None) == 267:
                    raise ValueError("材料存储路径已重定向，已停止访问") from None
                raise
            try:
                _verify_handle_attrs(handle_val, expect_dir=False)
                if _final_path_by_handle(handle_val) != target:
                    raise ValueError("材料存储路径已重定向，已停止访问")
                dup_h = _winapi.DuplicateHandle(
                    _winapi.GetCurrentProcess(),
                    handle_val,
                    _winapi.GetCurrentProcess(),
                    0,
                    False,
                    _winapi.DUPLICATE_SAME_ACCESS,
                )
                fd = -1
                try:
                    fd = msvcrt.open_osfhandle(dup_h, os.O_RDONLY)
                except BaseException:
                    if fd < 0:
                        _winapi.CloseHandle(dup_h)
                    else:
                        os.close(fd)
                    raise
                with os.fdopen(fd, "rb") as stream:
                    data = stream.read()
                if content_hash(data) != digest:
                    raise ValueError("识别伴随图 SHA-256 校验失败")
                yield target, data
            finally:
                _winapi.CloseHandle(handle_val)
            return
        data = self.verified_ocr_staging(digest)
        yield target, data

    def check_cleanup_path(self, path: Path):
        if not path.is_relative_to(self.root) or path.resolve() != path:
            raise ValueError("材料存储路径已重定向，已停止清理")

    def unlink(self, path: Path):
        self.check_cleanup_path(path)
        try:
            if os.name == "nt":
                _unlink_windows(path)
            else:
                # Walk from the workspace without following directory links.
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                parent = os.open(self.root, flags)
                try:
                    for part in path.parent.relative_to(self.root).parts:
                        child = os.open(part, flags, dir_fd=parent)
                        os.close(parent)
                        parent = child
                    os.unlink(path.name, dir_fd=parent)
                finally:
                    os.close(parent)
        except FileNotFoundError:
            pass

    def collect_originals(self, indexed: set[str]) -> set[str]:
        deferred: set[str] = set()
        try:
            root_info = self.originals.lstat()
        except FileNotFoundError:
            return deferred
        if not is_safe_real_dir(root_info):
            return deferred
        with os.scandir(self.originals) as shards:
            for shard in shards:
                if len(shard.name) != 2 or not all(c in "0123456789abcdef" for c in shard.name):
                    continue
                try:
                    info = shard.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not is_safe_real_dir(info):
                    continue
                shard_path = Path(shard.path)
                with os.scandir(shard_path) as entries:
                    for entry in entries:
                        name = entry.name
                        if name in indexed:
                            continue
                        published = len(name) == 64 and name.startswith(shard.name) and all(c in "0123456789abcdef" for c in name)
                        staged = bool(re.fullmatch("tmp[a-z0-9_]{8}", name))
                        if (published or staged) and entry.is_file(follow_symlinks=False):
                            try:
                                self.unlink(shard_path / name)
                            except OSError as exc:
                                if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32):
                                    if published:
                                        deferred.add(name)
                                else:
                                    raise
        return deferred

    def copy(self, digest: str) -> bytes:
        target = self.path(self.derived, digest)
        return self._read_bytes_safe(target)

    def collect_ocr_tempdirs(self) -> None:
        try:
            root_info = self.ocr_staging.lstat()
        except FileNotFoundError:
            return
        if not is_safe_real_dir(root_info):
            return
        try:
            dir_iter = os.scandir(self.ocr_staging)
        except FileNotFoundError:
            return
        with dir_iter as entries:
            for entry in entries:
                if not re.fullmatch(r"(?:ocr-tmp-[A-Za-z0-9_]+|tmp[A-Za-z0-9_]{6,16})", entry.name):
                    continue
                entry_key = _norm_dir_key(entry.path)
                with _GLOBAL_OCR_DIRS_LOCK, self._active_ocr_dirs_lock:
                    if _is_ocr_dir_pinned_anywhere(entry_key) or any(_norm_dir_key(p) == entry_key for p in self._active_ocr_dirs):
                        continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not is_safe_real_dir(st):
                    continue
                folder = Path(entry.path)
                try:
                    resolved_folder = folder.resolve()
                except OSError:
                    continue
                resolved_key = _norm_dir_key(resolved_folder)
                with _GLOBAL_OCR_DIRS_LOCK, self._active_ocr_dirs_lock:
                    if (
                        _is_ocr_dir_pinned_anywhere(entry_key)
                        or _is_ocr_dir_pinned_anywhere(resolved_key)
                        or any(_norm_dir_key(p) in (entry_key, resolved_key) for p in self._active_ocr_dirs)
                    ):
                        continue
                dh = None
                try:
                    if os.name == "nt":
                        dh = _winapi.CreateFile(str(folder), 0x10000, 7, 0, _winapi.OPEN_EXISTING, 0x02200000, 0)
                        _verify_handle_attrs(dh, expect_dir=True, err_msg="材料存储路径已重定向，已停止清理")
                        if _final_path_by_handle(dh, err_msg="材料存储路径已重定向，已停止清理") != folder:
                            raise ValueError("材料存储路径已重定向，已停止清理")
                    locked = False
                    try:
                        child_iter = os.scandir(folder)
                    except FileNotFoundError:
                        continue
                    with child_iter as children:
                        for child in children:
                            try:
                                if child.is_file(follow_symlinks=False):
                                    self.unlink(Path(child.path))
                                else:
                                    locked = True
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32):
                                    locked = True
                                else:
                                    raise
                    if not locked:
                        if dh is not None:
                            _winapi.CloseHandle(dh)
                            dh = None
                        try:
                            folder.rmdir()
                        except FileNotFoundError:
                            pass
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 145)):
                        raise
                finally:
                    if dh is not None:
                        _winapi.CloseHandle(dh)
