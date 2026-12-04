import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from io import BytesIO
from zipfile import ZipFile

import pytest
from pypdf import PdfReader

from desktop import autostart
from desktop import paths
from desktop.paths import data_directory
from scripts.build_exe import CSC, GUI, OUT, ROOT, compile_launcher, frontend_notices


def test_workspace_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("REIMBURSE_DATA", raising=False)
    monkeypatch.delenv("REIMBURSE_PACKAGED", raising=False)
    monkeypatch.setattr(paths, "ROOT", tmp_path / "synthetic-repo")
    assert data_directory() == paths.ROOT / "data"
    folder = tmp_path / "artifacts/release"
    folder.mkdir(parents=True)
    exe = folder / GUI
    exe.touch()
    monkeypatch.setenv("REIMBURSE_PACKAGED", "1")
    monkeypatch.setenv("REIMBURSE_EXE", str(exe))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    for value in ("", "  \t"):
        monkeypatch.setenv("REIMBURSE_DATA", value)
        for tauri in ("0", "1"):
            monkeypatch.setenv("REIMBURSE_TAURI", tauri)
            assert data_directory() == folder / "data"
            assert (folder / "data").is_dir()
    monkeypatch.setattr(paths, "writable_directory", lambda _: False)
    assert data_directory() == tmp_path / "user/报销台/data"
    assert (tmp_path / "user/报销台/data").is_dir()
    monkeypatch.setenv("REIMBURSE_DATA", str(tmp_path / "other"))
    assert data_directory() == tmp_path / "other"
    for invalid in (folder, folder.parent, folder / "app", folder / "runtime/sub", folder / "licenses",
                    folder / "data/nested", folder / "fonts"):
        with pytest.raises(ValueError, match="发布目录"):
            data_directory(invalid)


def test_static_overlap_before_initialization(tmp_path, monkeypatch):
    from backend.main import create_app
    monkeypatch.setattr(paths, "ROOT", tmp_path / "repo")
    site = tmp_path / "site/www"
    for public in (site, *(paths.ROOT / "frontend" / name for name in ("public", "src", "dist"))):
        for private in (public, public.parent, public / ".." / public.name / "private"):
            with pytest.raises(ValueError, match="静态资源"):
                monkeypatch.setenv("REIMBURSE_DATA", str(private))
                create_app(static_dir=site)
    assert not site.parent.exists() and not paths.ROOT.exists()


def test_runtime_license_collection(tmp_path):
    package = tmp_path / "node_modules/package"
    package.mkdir(parents=True)
    lock = {"packages": {"": {}, "node_modules/package": {"version": "1"}, "node_modules/dev": {"dev": True}}}
    names = ["LICENSE", "LICENSE_MIT", "LICENSE-MIT", "LICENSE.txt", "LICENSE_APACHE-2.0"]
    (package / "NOTICE.txt").write_text("attribution")
    with pytest.raises(ValueError, match="缺少"):
        list(frontend_notices(tmp_path, lock))
    for name in names:
        (package / name).write_text("upstream " + name)
    collected = list(frontend_notices(tmp_path, lock))
    assert len(collected) == len(names) + 1
    assert all(any(doc.endswith("\nupstream " + name) for doc in collected) for name in names)
    frontend = ROOT / "frontend"
    runtime = list(frontend_notices(frontend, json.loads((frontend / "package-lock.json").read_bytes())))
    mit = (frontend / "node_modules/@tauri-apps/api/LICENSE_MIT").read_text("utf-8").strip()
    public = (frontend / "public/third-party-licenses.txt").read_text("utf-8")
    assert any("@tauri-apps/api" in doc and mit in doc for doc in runtime)
    assert mit in public.split("@tauri-apps/api", 1)[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows volume flags and startup dialog")
def test_volume_failure_precedes_workspace_lock(tmp_path, monkeypatch):
    from backend.main import create_app
    from desktop import app
    from unittest.mock import Mock
    target = tmp_path / "new/workspace"
    monkeypatch.setenv("REIMBURSE_DATA", str(target))
    monkeypatch.setenv("REIMBURSE_PACKAGED", "1")
    exe = tmp_path / "release" / GUI
    exe.parent.mkdir()
    exe.touch()
    monkeypatch.setenv("REIMBURSE_EXE", str(exe))
    popup = Mock()
    monkeypatch.setattr(app.c.windll.user32, "MessageBoxW", popup)
    required = paths.FILE_PERSISTENT_ACLS | paths.FILE_SUPPORTS_HARD_LINKS
    assert paths.volume_flags(target) & required == required
    for flags in (0, paths.FILE_PERSISTENT_ACLS, paths.FILE_SUPPORTS_HARD_LINKS):
        monkeypatch.setattr(paths, "volume_flags", lambda _: flags)
        with pytest.raises(ValueError, match="NTFS"):
            create_app()
        assert app.main() == 78
        assert "NTFS" in popup.call_args.args[1] and not target.parent.exists()


def test_login_command_round_trip(tmp_path, monkeypatch):
    class Registry:
        value = None

        def write(self, value):
            self.value = value

        def read(self):
            return self.value

    reg = Registry()
    exe = tmp_path / "报销 台.exe"
    exe.touch()
    monkeypatch.setenv("REIMBURSE_PACKAGED", "1")
    monkeypatch.setenv("REIMBURSE_EXE", str(exe))
    autostart.set_enabled(True, reg)
    assert reg.value == f'"{exe}"' and autostart.is_enabled(reg)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path.parent / "user"))
    monkeypatch.setenv("REIMBURSE_DATA", str(tmp_path / "data"))
    assert autostart.is_enabled(reg)
    monkeypatch.setenv("REIMBURSE_DATA", str(tmp_path.parent / "another"))
    assert not autostart.is_enabled(reg)
    with pytest.raises(autostart.CustomWorkspaceError, match="默认目录或便携模式"):
        autostart.set_enabled(True, reg)
    autostart.set_enabled(False, reg)
    assert reg.value == f'"{exe}"'
    (tmp_path / "portable.flag").touch()
    monkeypatch.setenv("REIMBURSE_DATA", str(tmp_path / "data"))
    assert autostart.is_enabled(reg)
    monkeypatch.delenv("REIMBURSE_DATA")
    autostart.set_enabled(False, reg)
    assert reg.value is None and not autostart.is_enabled(reg)
    for invalid in (GUI, str(tmp_path / "missing.exe")):
        monkeypatch.setenv("REIMBURSE_EXE", invalid)
        with pytest.raises(ValueError):
            autostart.set_enabled(True, reg)
        assert reg.value is None


@pytest.mark.skipif(os.name != "nt", reason="Windows GUI compiler")
def test_launcher_forwards_exact_argv_without_console(tmp_path):
    folder = tmp_path / "便携 目录"
    runtime = folder / "runtime"
    runtime.mkdir(parents=True)
    exe = folder / GUI
    compile_launcher(exe, ROOT / "desktop/reimburse.ico")
    # A GUI probe stands in for pythonw.exe to inspect the child's actual argv,
    # environment, working directory and console attachment.
    src = tmp_path / "Probe.cs"
    src.write_text('''
using System;
using System.IO;
using System.Collections.Generic;
using System.Runtime.InteropServices;
class Probe {
    [DllImport("kernel32.dll")] static extern IntPtr GetConsoleWindow();
    static void Main(string[] args) {
        var lines = new List<string>(args);
        lines.Add(Environment.GetEnvironmentVariable("REIMBURSE_PACKAGED"));
        lines.Add(Environment.GetEnvironmentVariable("REIMBURSE_EXE"));
        lines.Add(Environment.GetEnvironmentVariable("REIMBURSE_DATA") ?? "unset");
        lines.Add(Environment.CurrentDirectory);
        lines.Add(GetConsoleWindow().ToInt64().ToString());
        File.WriteAllLines("result.txt", lines.ToArray());
    }
}''', encoding="utf-8")
    subprocess.run([str(CSC), "/nologo", "/target:winexe", "/platform:x64",
                    "/out:" + str(runtime / "pythonw.exe"), str(src)], check=True)
    args = ["", "带 空格", 'quote"inside', "tail \\", 'x\\\\"y']
    subprocess.run([str(exe), *args], env={**os.environ, "PATH": "", "REIMBURSE_DATA": " \t "},
                   cwd=tmp_path, timeout=15, check=True)
    assert (folder / "result.txt").read_text("utf-8-sig").splitlines() == [
        "-B", "-I", "-m", "desktop.app", *args, "1", str(exe), "unset", str(folder), "0"]


def test_artifact_cli_rejects_untrusted_missing_and_private(tmp_path):
    (tmp_path / "settings.json").write_text("{}")
    (tmp_path / "document.txt").write_bytes(b"-----BEGIN PRIVATE KEY-----")
    (tmp_path / "notes.js").write_text("/* SPDX-License-Identifier: GPL-3.0-only */")
    (tmp_path / "renamed.dll").write_bytes(b"MZ" + bytes(400))
    (tmp_path / "system.ttf").write_bytes(b"unknown font")
    (tmp_path / "release-manifest.json").write_text('{"files":{}}')
    result = subprocess.run([sys.executable, str(ROOT / "scripts/audit_licenses.py"), "--artifact",
                             str(tmp_path), "--json"], capture_output=True, check=False)
    assert result.returncode == 1
    errors = "\n".join(json.loads(result.stdout)["errors"])
    for marker in ("settings.json: 私有", "document.txt: 私有", "notes.js: 源文件 SPDX",
                   "renamed.dll: 缺少二进制", "system.ttf", "runtime/pythonw.exe: 缺少",
                   "release-manifest.json: 缺少经本构建机确认的清单"):
        assert marker in errors


@pytest.mark.skipif(os.name != "nt", reason="Win32 workspace mutex and window messages")
def test_duplicate_signals_only_its_workspace(tmp_path):
    import ctypes as c
    from ctypes import wintypes as w
    from desktop.app import single_instance
    from desktop.tray import Tray, WM_REOPEN, bind, tray_class
    a, b = (paths.workspace_tag(tmp_path / name) for name in ("Ledger A", "Ledger B"))
    assert paths.workspace_tag(tmp_path / "ledger a") == a != b
    tray = Tray(None, None, tag=a)
    assert tray.class_name == tray_class(a) == "Reimburse.Tray.Window." + a
    assert tray.register(c.byref(tray.wc))
    hwnd = None
    try:
        hwnd = tray.create(0, tray.class_name, "test", 0, 0, 0, 0, 0, None, None, tray.instance, None)
        assert hwnd
        with single_instance(a) as first, single_instance(b) as other, single_instance(a) as duplicate:
            assert first and other and not duplicate
            peek = bind(c.windll.user32, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
            assert peek(c.byref(w.MSG()), hwnd, WM_REOPEN, WM_REOPEN, 1)
    finally:
        if hwnd:
            tray.destroy(hwnd)
            # DestroyWindow posted WM_QUIT on the test thread.
            c.windll.user32.PeekMessageW(c.byref(w.MSG()), None, 0x12, 0x12, 1)
        tray.unregister(tray.class_name, tray.instance)


@pytest.mark.skipif(os.name != "nt" or not (OUT / GUI).is_file(), reason="需要 Windows 发布构建")
def test_published_acl_and_exception_receipt():
    report = json.loads((ROOT / "build/exe-artifact-audit.json").read_bytes())
    assert report["ok"] and not report["strict"]["ok"]
    assert len(report["strict"]["errors"]) == 3
    assert report["whitelist_exceptions"] == report["acknowledged_exceptions"]
    assert {e["path"] for e in report["acknowledged_exceptions"]} == {
        "runtime/python312.dll", "runtime/sqlite3.dll", "runtime/vcruntime140.dll"}
    # Check the DACL on the actual published files, without changing user accounts.
    check_acl = """
    $ErrorActionPreference='Stop'
    foreach ($name in @('.', 'runtime', 'runtime/pythonw.exe', 'release-manifest.json', '报销台.exe',
                        '../../build/exe-artifact-audit.json')) {
        $path = [IO.Path]::Combine($env:PACKAGE_TEST_DIR, $name)
        $acl = if ([IO.Directory]::Exists($path)) { [IO.Directory]::GetAccessControl($path) }
               else { [IO.File]::GetAccessControl($path) }
        $rules = $acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier])
        $rx = [int][System.Security.AccessControl.FileSystemRights]::ReadAndExecute
        if ($acl.AreAccessRulesProtected -or !($rules | Where-Object {
            $_.IsInherited -and $_.IdentityReference.Value -in @('S-1-5-32-545','S-1-5-11','S-1-1-0') -and
            $_.AccessControlType -eq 'Allow' -and ([int]$_.FileSystemRights -band $rx) -eq $rx
        })) { throw ('Missing inherited read/execute ' + $name) }
    }
    """
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check_acl],
                   env={**os.environ, "PACKAGE_TEST_DIR": str(OUT)}, check=True, capture_output=True)


def test_exception_switch_cannot_bypass_other_failures(tmp_path):
    from scripts.artifact_audit import PSF_ARCHIVE, audit_artifact
    from scripts.release_inputs import MS_TERMS, NATIVE_TERMS, sha
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (tmp_path / "data").mkdir()
    (runtime / "unlisted").mkdir()
    (tmp_path / "portable.flag").touch()
    expected = {}
    for name in ("sqlite3.dll", "python312.dll", "unknown.pyd"):
        body = b"invalid"
        if name == "python312.dll":
            body = (OUT / "runtime" / name).read_bytes() if (OUT / GUI).is_file() else body
        (runtime / name).write_bytes(body)
        expected["runtime/" + name] = {
            "sha256": sha(body), "source": (PSF_ARCHIVE if name != "python312.dll" else "local") + "#" + name,
            "license": NATIVE_TERMS.get(name, "GPL-3.0-only") + MS_TERMS}
    report = audit_artifact(tmp_path, expected=expected, allow_cpython_runtime_exceptions=True)
    errors = "\n".join(report["errors"])
    assert not report["ok"] and not report["acknowledged_exceptions"]
    for marker in ("data: 禁止", "runtime/unlisted: 禁止", "portable.flag: 私有", "sqlite3.dll: CPython 运行库例外 SHA",
                   "python312.dll: 未匹配", "unknown.pyd: 禁止的二进制许可证"):
        assert marker in errors


@pytest.mark.skipif(os.name != "nt" or not (OUT / GUI).is_file(), reason="需要 Windows 发布构建")
def test_released_pythonw_http_invoice_and_pdf(tmp_path, pdf, xml):
    from conftest import Client
    from backend.infra.settings import SettingsStore

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    data = tmp_path / "独立数据"
    SettingsStore(data).update({"desktop": {"port": port}})
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME",
                                                            "REIMBURSE_FONT"}}
    env.update(REIMBURSE_DATA=str(data), REIMBURSE_EXE=str(OUT / GUI), REIMBURSE_PACKAGED="1",
               PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
    # Run the packaged service/tray entry without competing for the user's
    # existing instance or changing its Edge window. Close the child's own
    # message loop after the export, then wait for its normal shutdown.
    harness = tmp_path / "check.py"
    harness.write_text('''
import ctypes, json, sys, time, traceback
from ctypes import wintypes
from pathlib import Path
from threading import Thread
try:
    user = ctypes.windll.user32
    if not user.FindWindowW("Shell_TrayWnd", None):
        # Build agents can run on a separate desktop in the same login session.
        user.OpenDesktopW.restype = wintypes.HANDLE
        handle = user.OpenDesktopW("Default", 0, False, 0x00C3)
        if not handle or not user.SetThreadDesktop(wintypes.HANDLE(handle)):
            raise OSError("验收需要能访问 Windows 通知区域的桌面")
    from desktop import app
    from desktop.paths import data_directory
    app._find_window = lambda pairing: None
    def opened(url):
        tid = ctypes.windll.kernel32.GetCurrentThreadId()
        user.GetThreadDesktop.restype = wintypes.HANDLE
        desktop = user.GetThreadDesktop(tid)
        def close_on_request():
            user.SetThreadDesktop(wintypes.HANDLE(desktop))
            deadline = time.monotonic() + 120
            while not Path("stop").exists() and time.monotonic() < deadline:
                time.sleep(.05)
            user.PostThreadMessageW(tid, 0x12, 0, 0)
        Thread(target=close_on_request, daemon=True).start()
        Path("ready.tmp").write_text(json.dumps([ctypes.windll.kernel32.GetConsoleWindow(),
            sys.path, url, sys.flags.isolated]))
        Path("ready.tmp").replace("ready.json")
    app.open_window = opened
    app.run(data_directory())
except BaseException:
    Path("failure.txt").write_text(traceback.format_exc(), encoding="utf-8")
    raise
''', encoding="utf-8")
    child = subprocess.Popen([str(OUT / "runtime/pythonw.exe"), "-B", "-I", str(harness)], env=env, cwd=tmp_path)
    try:
        ready = tmp_path / "ready.json"
        deadline = time.monotonic() + 25
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(.05)
        error = tmp_path / "failure.txt"
        assert ready.exists(), error.read_text("utf-8") if error.exists() else child.poll()
        console, paths, url, isolated = json.loads(ready.read_bytes())
        assert console == 0 and isolated == 1 and all(Path(p).is_relative_to(OUT) for p in paths)
        assert url == f"http://127.0.0.1:{port}/"
        client = Client(port)
        assert client.request("GET", "/").status == 200
        settings = client.request("GET", "/api/settings")
        assert settings.status == 200 and settings.json()["storage"]["font"]["compliant"]
        assert not settings.json()["autostart"]
        rejected = client.request("PATCH", "/api/settings", body={"autostart": True})
        assert rejected.status == 400 and "默认目录或便携模式" in rejected.json()["detail"]
        if snapshot := os.environ.get("REIMBURSE_SETTINGS_SNAPSHOT"):
            edge = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
            subprocess.run([str(edge), "--headless", "--disable-gpu", "--disable-extensions",
                            "--disable-background-networking", "--no-first-run", "--noerrdialogs",
                            "--user-data-dir=" + str(tmp_path / "edge"), "--window-size=1440,2350",
                            "--virtual-time-budget=3000", "--screenshot=" + snapshot, url + "#settings"],
                           check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
            assert Path(snapshot).read_bytes().startswith(b"\x89PNG")
        expense = client.expense("打包验收", 7000, category="transport", reason="现场验收")
        invoice = xml()
        client.attach(expense, client.add("发票.xml", invoice))
        bill, = client.request("GET", "/api/invoices").json()
        assert bill["invoice_no"] == "00123456789012345678" and bill["amount_cents"] == 7000
        original = pdf(["出行行程单", "合计 70.00"])
        attachment = client.attach(expense, client.add("行程单.pdf", original))
        copy = client.request("POST", attachment + "/reason", body={"expected_reason": "现场验收", "mode": "appendix"})
        assert copy.status == 200, copy.data
        response = client.request("GET", "/api/export")
        assert response.status == 200
        with ZipFile(BytesIO(response.data)) as archive:
            assert archive.testzip() is None and "报销清单.xlsx" in archive.namelist()
            files = [archive.read(n) for n in archive.namelist() if not n.endswith("/") and n != "报销清单.xlsx"]
            assert len(files) == 2 and invoice in files and original not in files
            name, = [n for n in archive.namelist() if n.endswith("（含出行事由）.pdf")]
            assert "现场验收" not in name.rsplit("/", 1)[-1]
            annotated = archive.read(name)
            trip_page, reason_page = PdfReader(BytesIO(annotated)).pages
            assert "出行行程单" in trip_page.extract_text() and "现场验收" in reason_page.extract_text()
    finally:
        (tmp_path / "stop").touch()
        try:
            code = child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
    assert code == 0
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0
