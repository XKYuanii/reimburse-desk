"""HKCU Run entry. Pass a registry adapter to exercise this without touching HKCU."""
import os
from pathlib import Path
from subprocess import list2cmdline

from .paths import canonical, data_override, default_data_directory, packaged_exe

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "ReimburseDesktop"


class CustomWorkspaceError(ValueError):
    pass


def _custom_workspace():
    override = data_override()
    if override is None:
        return False
    try:
        default = default_data_directory()
    except (OSError, ValueError):
        # An explicit NTFS workspace can be used even if the EXE's disk
        # could not host a login launch without the environment override.
        return True
    return canonical(override) != canonical(default)


def _command():
    if os.environ.get("REIMBURSE_PACKAGED") == "1" or os.environ.get("REIMBURSE_TAURI") == "1":
        return list2cmdline([str(packaged_exe())])
    launcher = Path(__file__).resolve().parents[1] / "启动报销台.vbs"
    return list2cmdline([str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/wscript.exe"), str(launcher)])


class UserRun:
    def read(self):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                return winreg.QueryValueEx(key, NAME)[0]
        except FileNotFoundError:
            return None

    def write(self, value):
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if value is not None:
                winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, value)
            else:
                try:
                    winreg.DeleteValue(key, NAME)
                except FileNotFoundError:
                    pass


def is_enabled(registry=None):
    if _custom_workspace() or (registry is None and os.name != "nt"):
        return False
    return (registry or UserRun()).read() == _command()


def set_enabled(enabled, registry=None):
    if _custom_workspace():
        if enabled:
            raise CustomWorkspaceError("自定义数据目录无法绑定开机自启动，请改用默认目录或便携模式后再开启")
        return
    if registry is None and os.name != "nt":
        raise ValueError("仅 Windows 支持登录时启动")
    (registry or UserRun()).write(_command() if enabled else None)
