"""A hidden top-level Win32 window owns the notification icon and message pump."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
from queue import SimpleQueue
from threading import Event, Thread

from . import autostart

def tray_class(tag):
    return "Reimburse.Tray.Window." + tag


WM_TRAY, WM_REOPEN, WM_BACKUP_DONE = 0x8001, 0x8002, 0x8003
WM_DESTROY, WM_CLOSE, WM_LBUTTONDBLCLK, WM_RBUTTONUP = 2, 16, 0x203, 0x205
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 16


def bind(dll, name, result, *types):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, list(types)
    return fn


class NotifyIcon(c.Structure):
    _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
                ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
                ("uTimeout", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                ("guidItem", c.c_byte * 16), ("hBalloonIcon", w.HICON)]


class Tray:
    def __init__(self, open_window, backup, *, tag, icon_path: Path | None = None):
        self.class_name = tray_class(tag)
        self.open_window, self.backup = open_window, backup
        self.icon_path = icon_path
        self.task = None
        self.closing = Event()
        self.messages = SimpleQueue()
        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        shell = c.WinDLL("shell32", use_last_error=True)
        self.notify = bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, c.POINTER(NotifyIcon))
        self.callback_type = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.callback = self.callback_type(self._dispatch)
        class WindowClass(c.Structure):
            _fields_ = [("style", w.UINT), ("proc", self.callback_type), ("clsExtra", c.c_int),
                        ("wndExtra", c.c_int), ("instance", w.HINSTANCE), ("icon", w.HICON),
                        ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR),
                        ("name", w.LPCWSTR)]
        self.instance = bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)(None)
        self.wc = WindowClass(proc=self.callback, instance=self.instance, name=self.class_name)
        self.register = bind(user, "RegisterClassW", w.ATOM, c.POINTER(WindowClass))
        self.unregister = bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
        self.create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                           w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
        self.destroy = bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self.default = bind(user, "DefWindowProcW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.post = bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.quit = bind(user, "PostQuitMessage", None, c.c_int)
        self.menu = bind(user, "CreatePopupMenu", w.HMENU)
        self.append = bind(user, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
        self.free_menu = bind(user, "DestroyMenu", w.BOOL, w.HMENU)
        self.popup = bind(user, "TrackPopupMenu", w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int,
                          c.c_int, w.HWND, w.LPVOID)
        self.cursor = bind(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self.foreground = bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
        self.taskbar_created = bind(user, "RegisterWindowMessageW", w.UINT, w.LPCWSTR)("TaskbarCreated")
        self.load_image = bind(user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT,
                               c.c_int, c.c_int, w.UINT)
        self.free_icon = bind(user, "DestroyIcon", w.BOOL, w.HICON)
        self.get = bind(user, "GetMessageW", c.c_int, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
        self.translate = bind(user, "TranslateMessage", w.BOOL, c.POINTER(w.MSG))
        self.dispatch = bind(user, "DispatchMessageW", c.c_ssize_t, c.POINTER(w.MSG))
        self.hwnd = None

    def balloon(self, message):
        info = NotifyIcon(cbSize=c.sizeof(NotifyIcon), hWnd=self.hwnd, uID=1, uFlags=NIF_INFO,
                          szInfoTitle="报销台", szInfo=message[:250], dwInfoFlags=1)
        self.notify(NIM_MODIFY, c.byref(info))

    def _backup(self):
        try:
            message = "备份已保存至 " + str(self.backup())
        except Exception as exc:
            message = "备份失败：" + str(exc)
        if not self.closing.is_set():
            self.messages.put(message)
            self.post(self.hwnd, WM_BACKUP_DONE, 0, 0)

    def _menu(self):
        menu = self.menu()
        try:
            for i, label in enumerate(("打开报销台", "打开手机快传", "开机自启动", "立即备份数据", "完全退出"), 1):
                flag = 8 if i == 3 and autostart.is_enabled() else 0
                if i == 4 and self.task and self.task.is_alive():
                    flag |= 1
                self.append(menu, flag, i, label)
            point = w.POINT()
            self.cursor(c.byref(point))
            self.foreground(self.hwnd)
            action = self.popup(menu, 0x102, point.x, point.y, 0, self.hwnd, None)
            self.post(self.hwnd, 0, 0, 0)
        finally:
            self.free_menu(menu)
        if action in (1, 2):
            self.open_window(action == 2)
        elif action == 3:
            autostart.set_enabled(not autostart.is_enabled())
        elif action == 4:
            self.task = Thread(target=self._backup, name="reimburse-backup", daemon=True)
            self.task.start()
        elif action == 5:
            self.post(self.hwnd, WM_CLOSE, 0, 0)

    def _dispatch(self, hwnd, msg, wp, lp):
        try:
            if msg == WM_TRAY and lp == WM_RBUTTONUP:
                self._menu()
            elif msg == WM_REOPEN or (msg == WM_TRAY and lp == WM_LBUTTONDBLCLK):
                self.open_window(False)
            elif msg == WM_BACKUP_DONE:
                self.balloon(self.messages.get())
            elif msg == self.taskbar_created and self.hwnd:
                self.notify(NIM_ADD, c.byref(self.info))
            elif msg in (WM_CLOSE, WM_DESTROY):
                self.closing.set()
                self.quit(0)
            else:
                return self.default(hwnd, msg, wp, lp)
        except Exception as exc:
            if self.hwnd:
                self.balloon(str(exc))
        return 0

    def run(self):
        if not self.register(c.byref(self.wc)):
            raise c.WinError(c.get_last_error())
        icon = None
        try:
            self.hwnd = self.create(0, self.class_name, "报销台", 0, 0, 0, 0, 0, None, None, self.instance, None)
            if self.icon_path and self.icon_path.is_file():
                icon = self.load_image(None, str(self.icon_path), 1, 0, 0, 0x50)
            if not icon:
                icon = self.load_image(None, str(Path(__file__).with_name("reimburse.ico")), 1, 0, 0, 0x50)
            if not self.hwnd or not icon:
                raise c.WinError(c.get_last_error())
            self.info = NotifyIcon(cbSize=c.sizeof(NotifyIcon), hWnd=self.hwnd, uID=1,
                                   uFlags=NIF_MESSAGE | NIF_ICON | NIF_TIP, uCallbackMessage=WM_TRAY,
                                   hIcon=icon, szTip="报销台")
            if not self.notify(NIM_ADD, c.byref(self.info)):
                raise OSError("无法创建 Windows 托盘图标")
            self.post(self.hwnd, WM_REOPEN, 0, 0)
            message = w.MSG()
            while (status := self.get(c.byref(message), None, 0, 0)) > 0:
                self.translate(c.byref(message))
                self.dispatch(c.byref(message))
            if status < 0:
                raise c.WinError(c.get_last_error())
        finally:
            self.closing.set()
            if self.task:
                self.task.join(1)
            if hasattr(self, "info"):
                self.notify(NIM_DELETE, c.byref(self.info))
            if self.hwnd:
                self.destroy(self.hwnd)
            if icon:
                self.free_icon(icon)
            self.unregister(self.class_name, self.instance)
