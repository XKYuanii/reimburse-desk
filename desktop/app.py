"""Windows desktop entry point."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread
import time
import webbrowser

import uvicorn

from backend.infra.backup import active_workspace, create_backup
from backend.infra.settings import SettingsStore
from backend.main import create_app
from .paths import data_directory, workspace_tag
from .tray import WM_REOPEN, Tray, bind, tray_class


@contextmanager
def single_instance(tag):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = bind(kernel, "CreateMutexW", w.HANDLE, w.LPVOID, w.BOOL, w.LPCWSTR)
    close = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    c.set_last_error(0)
    handle = create(None, False, rf"Local\Reimburse.Desktop.{tag}")
    duplicate = c.get_last_error() == 183
    if not handle:
        raise c.WinError(c.get_last_error())
    try:
        if duplicate:
            user = c.WinDLL("user32", use_last_error=True)
            find = bind(user, "FindWindowW", w.HWND, w.LPCWSTR, w.LPCWSTR)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if hwnd := find(tray_class(tag), None):
                    bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)(hwnd, WM_REOPEN, 0, 0)
                    break
                time.sleep(.08)
        yield not duplicate
    finally:
        close(handle)


WM_GETICON = 0x007F
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040


def _find_window(pairing):
    user = c.WinDLL("user32", use_last_error=True)
    callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    enumerate_windows = bind(user, "EnumWindows", w.BOOL, callback, w.LPARAM)
    visible = bind(user, "IsWindowVisible", w.BOOL, w.HWND)
    get_title = bind(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
    get_class = bind(user, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
    found = None
    @callback
    def visit(hwnd, _):
        nonlocal found
        if visible(hwnd):
            name = c.create_unicode_buffer(256)
            get_class(hwnd, name, len(name))
            if name.value == "Chrome_WidgetWin_1":
                get_title(hwnd, name, len(name))
                title = name.value.split(" - ")[0]
                suffix = " · 报销台" + (f" [{_ACTIVE_TAG}]" if _ACTIVE_TAG else "")
                if title.endswith(suffix) and (not pairing or title == "手机收件" + suffix):
                    found = hwnd
                    return False
        return True
    enumerate_windows(visit, 0)
    return found


# Cache only handles loaded by this process. A timed-out send has an
# indeterminate outcome, so retain both possible handles until replacement.
_owned_icons = {}
_icon_lock = Lock()
_icon_stop = Event()


def _send_icon(user, hwnd, slot, handle):
    result = c.c_size_t()
    send = bind(user, "SendMessageTimeoutW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM,
                w.UINT, w.UINT, c.POINTER(c.c_size_t))
    return bool(send(hwnd, WM_SETICON, slot, handle, 2, 200, c.byref(result)))


def _get_icon(user, hwnd, slot):
    result = c.c_size_t()
    send = bind(user, "SendMessageTimeoutW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM,
                w.UINT, w.UINT, c.POINTER(c.c_size_t))
    return result.value if send(hwnd, WM_GETICON, slot, 0, 2, 200, c.byref(result)) else None


def _release_icons(user, handles):
    destroy = bind(user, "DestroyIcon", w.BOOL, w.HICON)
    retained = {handle for cache in _owned_icons.values() for handle in cache.values()}
    for handle in set(handles) - retained:
        destroy(handle)


def _set_window_icon(hwnd, icon_path: Path | None):
    if not hwnd or not icon_path or not icon_path.is_file():
        return False
    user = c.WinDLL("user32", use_last_error=True)
    key = (icon_path, icon_path.stat().st_mtime_ns)
    load = bind(user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, c.c_int, c.c_int, w.UINT)
    success = False
    with _icon_lock:
        if _icon_stop.is_set():
            return False
        live = bind(user, "IsWindow", w.BOOL, w.HWND)
        for entry in list(_owned_icons):
            if not live(entry[0]):
                _release_icons(user, _owned_icons.pop(entry).values())
        for slot, size in ((ICON_BIG, 64), (ICON_SMALL, 32)):
            cache = _owned_icons.setdefault((hwnd, slot), {})
            handle = cache.get(key)
            if not handle:
                handle = load(None, str(icon_path), IMAGE_ICON, size, size, LR_LOADFROMFILE)
                if not handle:
                    continue
                cache[key] = handle
            if _send_icon(user, hwnd, slot, handle):
                _owned_icons[hwnd, slot] = {key: handle}
                _release_icons(user, cache.values())
                success = True
    return success


def _close_icons():
    _icon_stop.set()
    with _icon_lock:
        if not _owned_icons:
            return
        user = c.WinDLL("user32", use_last_error=True)
        live = bind(user, "IsWindow", w.BOOL, w.HWND)
        handles = set()
        for hwnd, slot in list(_owned_icons):
            if _send_icon(user, hwnd, slot, 0) or not live(hwnd):
                handles.update(_owned_icons.pop((hwnd, slot)).values())
        _release_icons(user, handles)


def _ensure_window_icon(hwnd, icon_path: Path | None):
    if not hwnd or not icon_path or not icon_path.is_file():
        return
    user = c.WinDLL("user32", use_last_error=True)
    current = _get_icon(user, hwnd, ICON_BIG)
    with _icon_lock:
        owned = set(_owned_icons.get((hwnd, ICON_BIG), {}).values())
    if current not in owned:
        _set_window_icon(hwnd, icon_path)


def _start_icon_keeper(icon_path: Path | None):
    if not icon_path or not icon_path.is_file():
        return
    def keep():
        while not _icon_stop.wait(1.5):
            try:
                for pairing in (False, True):
                    hwnd = _find_window(pairing)
                    if hwnd:
                        _ensure_window_icon(hwnd, icon_path)
            except OSError:
                pass
    Thread(target=keep, name="reimburse-icon-keeper", daemon=True).start()


def _apply_icon_later(pairing: bool, icon_path: Path | None):
    if not icon_path or not icon_path.is_file():
        return
    def apply():
        deadline = time.monotonic() + 8
        applied_hwnd = None
        while time.monotonic() < deadline:
            hwnd = _find_window(pairing)
            if hwnd:
                _set_window_icon(hwnd, icon_path)
                if applied_hwnd == hwnd:
                    time.sleep(.6)
                    _set_window_icon(hwnd, icon_path)
                    return
                applied_hwnd = hwnd
                time.sleep(.8)
                continue
            time.sleep(.15)
    Thread(target=apply, name="reimburse-window-icon", daemon=True).start()


def _activate_window(pairing, icon_path: Path | None = None):
    found = _find_window(pairing)
    if found:
        user = c.WinDLL("user32", use_last_error=True)
        _set_window_icon(found, icon_path)
        if bind(user, "IsIconic", w.BOOL, w.HWND)(found):
            bind(user, "ShowWindowAsync", w.BOOL, w.HWND, c.c_int)(found, 9)  # SW_RESTORE
        return bool(bind(user, "SetForegroundWindow", w.BOOL, w.HWND)(found))
    return False


_ACTIVE_ICON: Path | None = None
_ACTIVE_TAG = None


def open_window(url):
    pairing = url.endswith("#inbox")
    icon_path = _ACTIVE_ICON
    if _activate_window(pairing, icon_path):
        return
    if _ACTIVE_TAG:
        base, separator, fragment = url.partition("#")
        url = base + "?workspace=" + _ACTIVE_TAG + separator + fragment
    for product, exe in (("Microsoft/Edge", "msedge.exe"), ("Google/Chrome", "chrome.exe")):
        for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            if location := os.environ.get(var):
                browser = Path(location) / product / "Application" / exe
                if browser.is_file():
                    try:
                        subprocess.Popen([browser, "--app=" + url])
                        _apply_icon_later(pairing, icon_path)
                        return
                    except OSError:
                        continue
    webbrowser.open(url, new=1)


def run(root):
    root = data_directory(root)
    with active_workspace(root):
        _run(root)


def _run(root):
    _icon_stop.clear()
    prefs = SettingsStore(root).load().desktop
    host = "0.0.0.0" if prefs.listen_lan else "127.0.0.1"
    app = create_app(data_dir=root, listen_lan=prefs.listen_lan)
    config = uvicorn.Config(app, host=host, port=prefs.port, proxy_headers=False, ws="none",
                            access_log=False, log_config=None, timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    thread = Thread(target=server.run, name="reimburse-http", daemon=True)
    thread.start()
    try:
        while not server.started:
            if not thread.is_alive():
                raise OSError(f"报销服务启动失败，请检查数据目录和端口 {prefs.port} 是否可用")
            time.sleep(.05)
        base = f"http://127.0.0.1:{prefs.port}/"
        custom_icon = root / "icons" / "reimburse.ico"
        global _ACTIVE_ICON, _ACTIVE_TAG
        _ACTIVE_TAG = workspace_tag(root)
        _ACTIVE_ICON = custom_icon if custom_icon.is_file() else Path(__file__).with_name("reimburse.ico")
        _start_icon_keeper(_ACTIVE_ICON)
        Tray(lambda pairing: open_window(base + ("#inbox" if pairing else "")),
             lambda: create_backup(root), tag=_ACTIVE_TAG, icon_path=custom_icon).run()
    finally:
        _close_icons()
        _ACTIVE_TAG = None
        server.should_exit = True
        thread.join(6)
        if thread.is_alive():
            server.force_exit = True
            thread.join(1)


def main():
    if os.name != "nt":
        raise SystemExit("桌面客户端需在 Windows 运行")
    try:
        root = data_directory()
        with single_instance(workspace_tag(root)) as first:
            if first:
                run(root)
    except Exception as exc:
        c.windll.user32.MessageBoxW(None, str(exc), "报销台启动失败", 0x10)
        return 78 if os.environ.get("REIMBURSE_PACKAGED") == "1" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
