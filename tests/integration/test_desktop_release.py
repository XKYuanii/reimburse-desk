"""Targeted acceptance for the real Windows desktop distribution."""
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
import tomllib
from zipfile import ZipFile

import pytest

from scripts.artifact_audit import CPYTHON_EXCEPTIONS, GUI, MANIFEST
from scripts.build_desktop import LOCK, PORTABLE, REPORT, ROOT, SETUP, ZIP
from scripts.cargo_licenses import MPL, TZDB, choose
from scripts.nsis_verify import verify_installer
from scripts.release_inputs import sha
from desktop.icon import ICO_SIZES, png_bytes
from backend.infra.themes import Theme, ThemeStore


def ico_frames(raw):
    assert struct.unpack_from("<HHH", raw) == (0, 1, len(ICO_SIZES))
    frames = []
    for i, size in enumerate(ICO_SIZES):
        w, h, _, _, planes, bpp, length, offset = struct.unpack_from("<BBBBHHII", raw, 6 + 16*i)
        assert (w or 256, h or 256, planes, bpp) == (size, size, 1, 32)
        frame = raw[offset:offset + length]
        if size == 256:
            assert frame.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack_from(">II", frame, 16) == (256, 256)
        else:
            assert struct.unpack_from("<IiiHH", frame) == (40, size, size*2, 1, 32)
        frames.append(frame)
    return frames


def exe_icon_frames(exe, group):
    """Read RT_GROUP_ICON and RT_ICON as data, without executing the PE."""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    for name in ("LoadLibraryExW", "FindResourceW", "LoadResource", "LockResource"):
        getattr(kernel, name).restype = wt.HANDLE
    module = wt.HANDLE(kernel.LoadLibraryExW(str(exe), None, 0x22))
    assert module
    def resource(kind, number):
        res = wt.HANDLE(kernel.FindResourceW(module, number, kind))
        assert res, (exe.name, kind, number)
        handle = wt.HANDLE(kernel.LoadResource(module, res))
        return ct.string_at(kernel.LockResource(handle), kernel.SizeofResource(module, res))
    try:
        icon = resource(14, group)
        count = struct.unpack_from("<H", icon, 4)[0]
        entries = [struct.unpack_from("<BBBBHHIH", icon, 6 + 14*i) for i in range(count)]
        return [(e[0] or 256, resource(3, e[-1])) for e in entries]
    finally:
        kernel.FreeLibrary(module)


def test_locked_exception_boundaries():
    for (name, version), digest in MPL.items():
        assert choose(name, version, digest, "MPL-2.0", True) == ("MPL-2.0", True)
        for v, h, grant in [(version, "0"*64, "MPL-2.0"), ("9.9.9", digest, "MPL-2.0"),
                            (version, digest, "MIT AND LGPL-2.1-only"), (version, digest, "AGPL-3.0-only")]:
            for active in (False, True):
                with pytest.raises(ValueError):
                    choose(name, v, h, grant, active)
    report = json.loads(REPORT.read_bytes())
    locked = report["cargo"]
    assert locked["lock_sha256"] == sha(LOCK.read_bytes())
    assert {(c["name"], c["version"], c.get("sha256")) for c in locked["components"]
            if c["name"] != "WebView2LoaderStatic"} == {
                (p["name"], p["version"], p.get("checksum")) for p in tomllib.loads(LOCK.read_text())["package"]}
    assert report["ok"] and not report["strict"]["ok"] and not locked["errors"]
    expected = ({f"{n} {v}" for n, v in MPL} | {"runtime/" + n for n in CPYTHON_EXCEPTIONS}
                | {f"jiff-tzdb {v}/concatenated-zoneinfo.dat" for v in TZDB})
    assert {e["path"] for e in report["acknowledged_exceptions"]} == expected
    efi = [c for c in locked["components"] if c["name"] == "r-efi"]
    assert efi and all("LGPL" in c["license"] and c["selected_license"] == "MIT" for c in efi)


def test_published_payloads():
    report = json.loads(REPORT.read_bytes())
    manifest = json.loads((PORTABLE / MANIFEST).read_bytes())
    hashes = {rel: item["sha256"] for rel, item in manifest["files"].items()}
    hashes[MANIFEST] = sha((PORTABLE / MANIFEST).read_bytes())
    assert not (PORTABLE / "data").exists() and not (PORTABLE / "portable.flag").exists()
    assert set(hashes) == {p.relative_to(PORTABLE).as_posix() for p in PORTABLE.rglob("*") if p.is_file()}
    assert sha(ZIP.read_bytes()) == report["artifacts"][ZIP.name]
    with ZipFile(ZIP) as archive:
        assert sorted(archive.namelist()) == sorted(PORTABLE.name + "/" + name for name in hashes)
        for name, digest in hashes.items():
            assert sha(archive.read(PORTABLE.name + "/" + name)) == sha((PORTABLE / name).read_bytes()) == digest
    installed = report["installer"]["files"]
    assert installed.keys() == hashes.keys()
    assert all(installed[name] == digest for name, digest in hashes.items() if name not in {GUI, MANIFEST})
    assert verify_installer(SETUP, installed) == report["installer"]
    notices = (PORTABLE / "THIRD-PARTY-LICENSES.txt").read_text("utf-8")
    for marker in ("WebView2LoaderStatic", "option-ext 0.2.0 | MPL-2.0", "Mozilla Public License Version 2.0",
                   "@tauri-apps/api", "CPython 3.12.10", "Copyright (C) Microsoft Corporation."):
        assert marker in notices


def test_packaged_icon_resources():
    public = (ROOT / "src-tauri/icons/icon.ico").read_bytes()
    assert public == (ROOT / "desktop/reimburse.ico").read_bytes() == (ROOT / "frontend/public/favicon.ico").read_bytes()
    assert ico_frames(public)[0] == png_bytes(256)
    bundled = (PORTABLE / "app/desktop/reimburse.ico").read_bytes()
    assert bundled == (PORTABLE / "app/frontend/dist/favicon.ico").read_bytes()
    expected = list(zip(ICO_SIZES, ico_frames(bundled)))
    assert exe_icon_frames(PORTABLE / GUI, 32512) == expected
    assert exe_icon_frames(SETUP, 103) == expected


@pytest.mark.parametrize("suffix", ["png", "ico"])
def test_failed_personal_build_restores_all_icons(tmp_path, monkeypatch, suffix):
    from scripts import build_desktop
    native = tmp_path / "src-tauri/icons"
    dist = tmp_path / "frontend/dist"
    shutil.copytree(ROOT / "src-tauri/icons", native)
    dist.mkdir(parents=True)
    for name in ("apple-touch-icon.png", "icon-192.png", "icon-512.png", "favicon.ico"):
        shutil.copyfile(ROOT / "frontend/public" / name, dist / name)
    desktop = tmp_path / "desktop/reimburse.ico"
    desktop.parent.mkdir()
    shutil.copyfile(native / "icon.ico", desktop)
    originals = {p: p.read_bytes() for p in [desktop, *dist.iterdir(), *native.iterdir()]}
    source = ROOT / ("frontend/public/icon-512.png" if suffix == "png" else "desktop/reimburse.ico")
    monkeypatch.setattr(build_desktop, "ROOT", tmp_path)
    monkeypatch.setattr(build_desktop, "TAURI", native.parent)
    with pytest.raises(RuntimeError, match="build failed"):
        with build_desktop.staged_icons(source, tmp_path / "work"):
            assert ico_frames((native / "icon.ico").read_bytes())[0] == (native / "256x256.png").read_bytes()
            raise RuntimeError("build failed")
    assert all(p.read_bytes() == data for p, data in originals.items())


def process_tree(root):
    # Toolhelp provides a fast read-only snapshot, including WebView2 grandchildren.
    class Entry(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD), ("heap", ct.c_size_t),
                    ("module", wt.DWORD), ("threads", wt.DWORD), ("parent", wt.DWORD), ("priority", wt.LONG),
                    ("flags", wt.DWORD), ("name", wt.WCHAR * 260)]
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wt.HANDLE
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle == wt.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    processes = {}
    try:
        e = Entry(size=ct.sizeof(Entry))
        more = kernel.Process32FirstW(wt.HANDLE(handle), ct.byref(e))
        while more:
            processes[e.pid] = e.parent, e.name.lower()
            more = kernel.Process32NextW(wt.HANDLE(handle), ct.byref(e))
    finally:
        kernel.CloseHandle(wt.HANDLE(handle))
    children, pending = {}, [root]
    while pending:
        parent = pending.pop()
        for pid, (ppid, name) in processes.items():
            if ppid == parent and pid not in children:
                children[pid] = name
                pending.append(pid)
    return children


def window_ready(pid):
    user = ct.windll.user32
    visible = []
    @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _):
        owner = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, ct.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd):
            title = ct.create_unicode_buffer(256)
            user.GetWindowTextW(hwnd, title, len(title))
            visible.append((title.value, hwnd))
        return True
    user.EnumWindows(visit, 0)
    return next((hwnd for title, hwnd in visible if title == "报销台"), None)


def window_icons(hwnd):
    class IconInfo(ct.Structure):
        _fields_ = [("icon", wt.BOOL), ("x", wt.DWORD), ("y", wt.DWORD), ("mask", wt.HBITMAP), ("color", wt.HBITMAP)]
    class Bitmap(ct.Structure):
        _fields_ = [("type", wt.LONG), ("width", wt.LONG), ("height", wt.LONG), ("stride", wt.LONG),
                    ("planes", wt.WORD), ("bpp", wt.WORD), ("bits", wt.LPVOID)]
    user, gdi = ct.windll.user32, ct.windll.gdi32
    user.SendMessageW.restype = wt.LPARAM
    result = []
    for kind, metric in [(1, 11), (0, 49)]:  # WM_GETICON, SM_CXICON / SM_CXSMICON
        handle = user.SendMessageW(wt.HWND(hwnd), 0x7F, kind, 0)
        info, bitmap = IconInfo(), Bitmap()
        assert handle and user.GetIconInfo(wt.HICON(handle), ct.byref(info))
        try:
            assert gdi.GetObjectW(wt.HBITMAP(info.color), ct.sizeof(bitmap), ct.byref(bitmap))
            size = user.GetSystemMetricsForDpi(metric, user.GetDpiForWindow(wt.HWND(hwnd)))
            assert (bitmap.width, bitmap.height) == (size, size)
            pixels = ct.create_string_buffer(bitmap.stride * size)
            assert gdi.GetBitmapBits(wt.HBITMAP(info.color), len(pixels), pixels) == len(pixels)
            result.append(sha(pixels.raw))
        finally:
            gdi.DeleteObject(wt.HBITMAP(info.color))
            gdi.DeleteObject(wt.HBITMAP(info.mask))
    return result


def click_theme_action(port, label, asset_id="", snapshot=""):
    # Node's built-in WebSocket drives only this test host's isolated WebView2.
    driver = """
    const [port, label, id, snapshot] = process.argv.slice(1);
    const tabs = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
    const tab = tabs.find(t => t.type === 'page' && new URL(t.url).hostname === 'tauri.localhost');
    const ws = new WebSocket(tab.webSocketDebuggerUrl);
    await new Promise((ok, fail) => { ws.onopen = ok; ws.onerror = fail });
    const expression = '(' + (async (label, id) => {
      location.hash = 'settings?tab=appearance';
      for (let i = 0; i < 100; ++i) {
        const library = document.querySelector('.asset-library');
        if (id && library && !library.open) library.querySelector('summary').click();
        const button = [...document.querySelectorAll('button')].find(b => b.textContent === label && !b.matches(':disabled')
          && (!id || b.closest('.asset-row')?.textContent.includes(id.slice(0, 8))));
        if (button && button.getClientRects().length) { button.scrollIntoView({block:'nearest'}); button.click(); return true }
        await new Promise(ok => setTimeout(ok, 100));
      }
      throw Error('Missing theme action: ' + label);
    }).toString() + ')(' + JSON.stringify(label) + ',' + JSON.stringify(id) + ')';
    const reply = new Promise(ok => {
      ws.onmessage = event => { const r = JSON.parse(event.data); if (r.id === 1) ok(r) }
    });
    ws.send(JSON.stringify({id: 1, method:'Runtime.evaluate', params:{expression, awaitPromise:true, returnByValue:true}}));
    const r = await reply;
    if (r.result?.result?.value !== true) throw Error(JSON.stringify(r));
    if (snapshot) {
      const captured = new Promise(ok => {
        ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id === 2) ok(m.result.data) }
      });
      ws.send(JSON.stringify({id:2, method:'Page.captureScreenshot'}));
      (await import('node:fs')).writeFileSync(snapshot, Buffer.from(await captured, 'base64'));
    }
    ws.close();
    """
    subprocess.run(["node", "--input-type=module", "-e", driver, str(port), label, asset_id, snapshot], check=True, timeout=20)


def verify_live_icons(hwnd, debug_port, data, asset_id, webp_id):
    initial = window_icons(hwnd)
    for label, expected in [("恢复默认图标", None), ("设为图标", asset_id), ("设为图标", webp_id)]:
        click_theme_action(debug_port, label, expected or "",
                           os.getenv("REIMBURSE_THEME_SNAPSHOT", "") if expected == asset_id else "")
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            current = window_icons(hwnd)
            if (ThemeStore(data).load().app_icon_asset_id == expected
                    and all((a == b) == (expected == asset_id) for a, b in zip(initial, current))):
                break
            time.sleep(.1)
        else:
            pytest.fail(f"{label}未同步保存的图标及两个原生窗口图标")


@pytest.mark.skipif(os.name != "nt", reason="Windows Tauri release")
@pytest.mark.parametrize("nested", [False, True], ids=["published-portable", "resources-subdirectory"])
def test_native_cold_start_and_job_cleanup(capsys, nested):
    with TemporaryDirectory(dir=ROOT / "build", prefix="desktop-smoke-") as temp:
        work = Path(temp)
        exe, resources = PORTABLE / GUI, PORTABLE
        if nested:
            resources = work / "安装布局/resources"
            shutil.copytree(PORTABLE, resources, ignore=shutil.ignore_patterns(GUI))
            exe = Path(shutil.copy2(exe, resources.parent / GUI))
        data = exe.parent / "data" if nested else work / "独立工作区"
        data.mkdir()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        assert port != 8000
        (data / "settings.json").write_text(json.dumps({"desktop": {"port": port, "listen_lan": False}}))
        expected = hashlib.sha256(str(data.resolve()).lower().encode()).hexdigest()[:16]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "REIMBURSE_", "WEBVIEW2_"))}
        env.update(WEBVIEW2_USER_DATA_FOLDER=str(work / "WebView2"), TEMP=temp, TMP=temp,
                   PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
        if nested:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                debug_port = probe.getsockname()[1]
            env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"--remote-debugging-port={debug_port}"
            store = ThemeStore(data)
            asset_id = store.add(png_bytes(128))["asset_id"]
            store.save(Theme(app_icon_asset_id=asset_id))
            # A 16px black test square, encoded as lossy WebP by WebView2.
            webp = b"WEBP" + bytes.fromhex("56503820180000003001009d012a1000100001402625a400037000fefd366800")
            webp_id = store.add(b"RIFF" + struct.pack("<I", len(webp)) + webp)["asset_id"]
        else:
            env["REIMBURSE_DATA"] = str(data)
        host = subprocess.Popen([exe], env=env, cwd=work)
        child_handle = None
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wt.HANDLE
        seen = {}
        try:
            deadline = time.monotonic() + 35
            health = {}
            while time.monotonic() < deadline:
                assert host.poll() is None, f"Host exited: {host.returncode}"
                seen.update(process_tree(host.pid))
                assert "msedge.exe" not in seen.values()
                if not health:
                    conn = HTTPConnection("127.0.0.1", port, timeout=.5)
                    try:
                        conn.request("GET", "/api/health", headers={"X-Reimburse-Workspace": expected})
                        reply = conn.getresponse()
                        assert reply.status == 200
                        health = json.loads(reply.read())
                    except OSError:
                        pass
                    finally:
                        conn.close()
                if health and "msedgewebview2.exe" in seen.values() and window_ready(host.pid):
                    break
                time.sleep(.04)
            assert health.get("app") == "reimburse-desk" and health["workspace_id"] == expected, (health, seen)
            assert "msedgewebview2.exe" in seen.values(), seen
            assert window_ready(host.pid), "未看到报销台主窗口"
            pid, = [p for p, n in seen.items() if n == "pythonw.exe"]
            assert health["instance"].endswith(f".{expected}.{host.pid}")
            child_handle = kernel.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
            assert child_handle
            buf, size = ct.create_unicode_buffer(32768), wt.DWORD(32768)
            assert kernel.QueryFullProcessImageNameW(wt.HANDLE(child_handle), 0, buf, ct.byref(size))
            assert Path(buf.value).samefile(resources / "runtime/pythonw.exe")
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/settings")
                settings = conn.getresponse()
                assert settings.status == 200 and json.loads(settings.read())["storage"]["font"]["compliant"]
            finally:
                conn.close()
            assert "msedge.exe" not in process_tree(host.pid).values()
            if nested:
                verify_live_icons(window_ready(host.pid), debug_port, data, asset_id, webp_id)
        finally:
            # Terminate only the host. An independently-held kernel handle proves actual child exit.
            host.kill()
            host.wait(10)
            if child_handle:
                try:
                    assert kernel.WaitForSingleObject(wt.HANDLE(child_handle), 10000) == 0
                finally:
                    kernel.CloseHandle(wt.HANDLE(child_handle))
        assert "pythonw.exe" not in process_tree(host.pid).values()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0
        # WebView2 may still be releasing its browser cache after host termination.
        deadline = time.monotonic() + 8
        while "msedgewebview2.exe" in process_tree(host.pid).values() and time.monotonic() < deadline:
            time.sleep(.05)
    assert not work.exists()
    with capsys.disabled():
        print(f"\n{resources.name}: Tauri PID {host.pid}, packaged pythonw PID {pid}, port {port}, HTTP 200, "
              f"app={health['app']}, workspace_id={expected}, Edge=0, WebView2 observed, residual pythonw=0")
