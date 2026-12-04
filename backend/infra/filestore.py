import os
from hashlib import file_digest
import re
import stat
import tempfile
from pathlib import Path

from backend.core.matcher import content_hash
from .ocr import LocalOCR


def _unlink_windows(path: Path):
    # Validate the opened file and delete through the same handle. A junction
    # swapped between a path check and an ordinary unlink must not redirect GC.
    import _winapi
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE(_winapi.CreateFile(
        str(path), 0x10000, 7, 0, _winapi.OPEN_EXISTING, 0x00200000, 0,
    ))  # DELETE, share read/write/delete, FILE_FLAG_OPEN_REPARSE_POINT
    try:
        name = ctypes.create_unicode_buffer(32768)
        size = kernel.GetFinalPathNameByHandleW(handle, name, len(name), 0)
        if not size:
            raise ctypes.WinError(ctypes.get_last_error())
        actual = name.value.removeprefix("\\\\?\\")
        if actual.startswith("UNC\\"):
            actual = "\\\\" + actual[4:]
        if size >= len(name) or Path(actual) != path:
            raise ValueError("材料存储路径已重定向，已停止清理")
        delete = ctypes.c_ubyte(1)
        if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle.value)


class FileStore:
    def __init__(self, root: Path):
        self.root = root = root.resolve()
        self.originals = root / "originals"
        self.derived = root / "derived"
        self.ocr_staging = root / "ocr_staging"
        self.upright = root / "upright-cache"

    def _upright_paths(self, digest, exif, rotation):
        directory = self.path(self.upright, digest)
        return directory / "blobs", directory / f"png-v1-{int(exif)}-{int(rotation)}.sha256"

    def upright_hash(self, digest, exif, rotation):
        blobs, index = self._upright_paths(digest, exif, rotation)
        return self._cached_hash(blobs, index)

    def _cached_hash(self, blobs, index):
        try:
            sha = index.read_text("ascii").strip()
            return sha if self.path(blobs, sha).is_file() else None
        except FileNotFoundError:
            return None

    def upright_png(self, data, digest, exif, rotation):
        if content_hash(data) != digest:
            raise ValueError("原件 SHA-256 校验失败")
        blobs, index = self._upright_paths(digest, exif, rotation)
        return self._cached_png(blobs, index, lambda: LocalOCR.encode_png(data, exif, rotation))

    def pdf_page_png(self, data, digest, page):
        directory = self.path(self.upright, digest)
        return self._cached_png(directory / "blobs", directory / f"pdf-page-v1-{page}.sha256",
                                lambda: LocalOCR.pdf_page(data, page))[0]

    def _cached_png(self, blobs, index, render):
        sha = self._cached_hash(blobs, index)
        if sha is not None:
            png = self.path(blobs, sha).read_bytes()
            if content_hash(png) != sha:
                raise ValueError("预览副本 SHA-256 校验失败")
            return png, sha
        png = render()
        sha = self.put(blobs, png)
        with tempfile.NamedTemporaryFile(dir=index.parent, delete=False) as temp:
            temp.write(sha.encode("ascii"))
        try:
            os.replace(temp.name, index)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return png, sha

    def clear_upright(self, digest):
        directory = self.path(self.upright, digest)
        for path in directory.glob("blobs/*/*"):
            self.unlink(path)
        for path in directory.glob("*.sha256"):
            self.unlink(path)

    @staticmethod
    def path(area: Path, digest: str) -> Path:
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid SHA-256")
        return area / digest[:2] / digest

    def put(self, area: Path, content: bytes) -> str:
        digest = content_hash(content)
        dest = self.path(area, digest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        def verify_existing():
            with dest.open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() != digest:
                    raise OSError("材料库已有文件 SHA-256 不符，请检查存储设备")

        if dest.exists():
            verify_existing()
            return digest
        # Publish only complete files. A concurrent publisher never overwrites
        # bytes already visible to readers, even after a database rollback.
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as staged:
            tmp = Path(staged.name)
            try:
                staged.write(content)
                staged.flush()
                os.fsync(staged.fileno())
            except BaseException:
                staged.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.link(tmp, dest)
        except FileExistsError:
            verify_existing()
        finally:
            tmp.unlink()
        return digest

    def original(self, digest: str) -> bytes:
        return self.path(self.originals, digest).read_bytes()

    def verified_original(self, digest):
        data = self.original(digest)
        if content_hash(data) != digest:
            raise ValueError("原件 SHA-256 校验失败")
        return data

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

    def collect_originals(self, indexed: set[str]) -> None:
        for shard in self.originals.glob("[0-9a-f][0-9a-f]"):
            info = shard.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            for path in shard.iterdir():
                published = re.fullmatch("[0-9a-f]{64}", path.name) and path.name.startswith(shard.name)
                staged = re.fullmatch("tmp[a-z0-9_]{8}", path.name)
                if (published or staged) and path.name not in indexed and path.is_file():
                    self.unlink(path)

    def copy(self, digest: str) -> bytes:
        return self.path(self.derived, digest).read_bytes()
