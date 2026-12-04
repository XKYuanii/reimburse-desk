import json
import os
import shutil
import subprocess
from pathlib import Path

from test_backup_and_settings import Registry
from backend.infra.settings import VirtualEndpointError, VisionError


def test_saved_settings_survive_tab_switches(server, tmp_path):
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    site = tmp_path / "site"
    site.mkdir()
    bundle = (
        "require('esbuild').buildSync({entryPoints:['tests/settings.test.tsx'], bundle:true,"
        "jsx:'automatic', loader:{'.svg':'dataurl'}, outfile:process.argv[1]})"
    )
    subprocess.run(["node", "-e", bundle, str(site / "settings.js")], cwd=frontend, check=True)
    shutil.copyfile(frontend / "public/appearance.js", site / "appearance.js")
    (site / "index.html").write_text(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><script src="/appearance.js"></script>'
        '<link rel="stylesheet" href="/settings.css"><div id="root"></div><script src="/settings.js"></script>',
        encoding="utf-8",
    )

    browser = os.getenv("UI_AUDIT_BROWSER") or shutil.which("google-chrome") or shutil.which("chromium")
    if not browser and os.name == "nt":
        for variable, executable in (("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
                                     ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe")):
            directory = os.getenv(variable)
            if directory and (candidate := Path(directory) / executable).is_file():
                browser = str(candidate)
                break
    assert browser, "Set UI_AUDIT_BROWSER to a Chrome, Chromium or Edge executable"

    def model_reply(request, timeout):
        assert request.full_url.endswith("/v1/responses")
        model = json.loads(request.data)["model"]
        if model.startswith("virtual-"):
            raise VirtualEndpointError()
        errors = {"dns": "模型域名 DNS 解析失败，请检查服务地址", "auth": "模型服务鉴权失败（HTTP 401），请检查密钥与权限",
                  "private": "大模型端点解析到非公网地址"}
        if model in errors:
            raise VisionError(errors[model])
        return b'{"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"{\\"ok\\":true}"}]}]}'

    with server(static_dir=site, start_worker=False, llm_transport=model_reply, autostart_registry=Registry()) as api:
        profile = tmp_path / "profile"
        with subprocess.Popen(
            [str(browser), "--headless=new", "--disable-gpu", "--disable-extensions",
             "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
             f"--user-data-dir={profile}", "--remote-debugging-port=0", "about:blank"]
        ) as chromium:
            try:
                # ResizeObserver delivers on rendered frames. Wait for the page assertions before capture.
                page = subprocess.run(
                    ["node", frontend / "tests/fixture-snapshot.mjs", profile / "DevToolsActivePort",
                     f"http://127.0.0.1:{api.port}/#settings?tab=models", "1240,1160",
                     os.getenv("SETTINGS_UI_SNAPSHOT") or tmp_path / "settings-cards-aligned.png"],
                    capture_output=True, timeout=30, check=True,
                )
            finally:
                chromium.terminate()
    assert page.stdout.decode("utf-8") == "settings-passed", page.stdout.decode("utf-8")
