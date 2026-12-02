"""Paths shared by the desktop entry point and Windows login registration."""
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE_PERSISTENT_ACLS = 0x00000008
FILE_SUPPORTS_HARD_LINKS = 0x00400000
VOLUME_HINT = "请选择支持持久 ACL 和硬链接的 NTFS 数据卷。"


def canonical(path: Path) -> Path:
    resolved = path.resolve()
    if os.name == "nt" and str(resolved).startswith("\\\\?\\"):
        name = str(resolved)[4:]
        if name.startswith("UNC\\"):
            return Path("\\\\" + name[4:])
        if len(name) >= 3 and name[1:3] == ":\\":
            return Path(name)
        raise ValueError("请选择盘符或网络共享下的数据目录")
    return resolved


def packaged_exe() -> Path:
    exe = Path(os.environ.get("REIMBURSE_EXE", ""))
    if not exe.is_absolute() or exe.suffix.lower() != ".exe" or not exe.is_file():
        raise ValueError("REIMBURSE_EXE 必须指向现有启动器的绝对路径")
    return canonical(exe)


def default_data_directory() -> Path:
    tauri = os.environ.get("REIMBURSE_TAURI") == "1"
    if not tauri and os.environ.get("REIMBURSE_PACKAGED") != "1":
        return ROOT / "data"
    folder = packaged_exe().parent
    sibling = folder / "data"
    if canonical(sibling) != sibling:
        raise ValueError("同级 data 目录发生重定向")
    check_volume(folder)
    if writable_directory(folder) and (not sibling.exists() or writable_directory(sibling)):
        return sibling
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if not local.is_absolute():
        raise ValueError("无法定位用户的 LOCALAPPDATA 目录")
    return local / "报销台" / "data"


def data_override() -> Path | None:
    value = os.environ.get("REIMBURSE_DATA", "")
    return Path(value) if value.strip() else None


def writable_directory(path: Path) -> bool:
    """Ask the filesystem for directory insertion rights under the current token."""
    if os.name != "nt":
        return os.access(path, os.W_OK)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_dir = kernel.CreateFileW
    open_dir.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_dir.restype = wintypes.HANDLE
    # FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY, share all, OPEN_EXISTING, BACKUP_SEMANTICS
    handle = open_dir(str(path), 6, 7, None, 3, 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error in (5, 19):
            return False
        raise ctypes.WinError(error)
    kernel.CloseHandle(wintypes.HANDLE(handle))
    return True


def volume_flags(path: Path) -> int:
    """Query the mounted volume of the closest existing ancestor, without creating files."""
    while not path.exists() and path != path.parent:
        path = path.parent
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_root = kernel.GetVolumePathNameW
    get_root.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_root.restype = wintypes.BOOL
    root = ctypes.create_unicode_buffer(32768)
    if not get_root(str(path), root, len(root)):
        raise ctypes.WinError(ctypes.get_last_error())
    get_info = kernel.GetVolumeInformationW
    dword_ptr = ctypes.POINTER(wintypes.DWORD)
    get_info.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, dword_ptr, dword_ptr,
                         dword_ptr, wintypes.LPWSTR, wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    flags = wintypes.DWORD()
    fs_name = ctypes.create_unicode_buffer(64)
    if not get_info(root.value, None, 0, None, None, ctypes.byref(flags), fs_name, len(fs_name)):
        raise ctypes.WinError(ctypes.get_last_error())
    return flags.value if fs_name.value.upper() == "NTFS" else 0


def data_directory(path: Path | None = None, *, static_dir: Path | None = None) -> Path:
    data = canonical(path or data_override() or default_data_directory())
    for public in {ROOT / "frontend/public", ROOT / "frontend/src", ROOT / "frontend/dist", static_dir} - {None}:
        public = canonical(public)
        if data.is_relative_to(public) or public.is_relative_to(data):
            raise ValueError("数据目录不能与静态资源目录重叠")
    packaged = os.environ.get("REIMBURSE_PACKAGED") == "1" or os.environ.get("REIMBURSE_TAURI") == "1"
    if packaged:
        folder = packaged_exe().parent
        if data != folder / "data" and (data.is_relative_to(folder) or folder.is_relative_to(data)):
            raise ValueError("请选择发布目录之外的独立数据目录，或使用启动器同级的 data 便携目录")
    protected_roots = (folder, folder / "resources", ROOT) if packaged else (ROOT,)
    for base in protected_roots:
        for name in ("app", "runtime", "fonts"):
            protected = canonical(base / name)
            if data.is_relative_to(protected) or protected.is_relative_to(data):
                raise ValueError("数据目录不能与发布目录中的程序资源重叠")
    check_volume(data)
    if packaged:
        data.mkdir(parents=True, exist_ok=True)
    return data


def check_volume(data: Path) -> None:
    if os.name == "nt":
        try:
            flags = volume_flags(data)
        except OSError as exc:
            raise ValueError(f"无法检查数据卷。{VOLUME_HINT}") from exc
        required = FILE_PERSISTENT_ACLS | FILE_SUPPORTS_HARD_LINKS
        if flags & required != required:
            raise ValueError(VOLUME_HINT)


def workspace_tag(data_dir: Path) -> str:
    return hashlib.sha256(str(canonical(data_dir)).lower().encode("utf-8")).hexdigest()[:16]
