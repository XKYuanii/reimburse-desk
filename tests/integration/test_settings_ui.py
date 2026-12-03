import os
import shutil
import subprocess
from pathlib import Path

from test_backup_and_settings import Registry


def test_saved_settings_survive_tab_switches(server, tmp_path):
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    site = tmp_path / "site"
    site.mkdir()
    bundle = (
        "require('esbuild').buildSync({entryPoints:['tests/settings.test.tsx'], bundle:true,"
        "jsx:'automatic', outfile:process.argv[1]})"
    )
    subprocess.run(["node", "-e", bundle, str(site / "settings.js")], cwd=frontend, check=True)
    (site / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><div id="root"></div><script src="/settings.js"></script>',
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
        return b'{"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"{\\"ok\\":true}"}]}]}'

    with server(static_dir=site, start_worker=False, llm_transport=model_reply, autostart_registry=Registry()) as api:
        page = subprocess.run(
            [str(browser), "--headless=new", "--disable-gpu", "--disable-extensions",
             "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
             f"--user-data-dir={tmp_path / 'profile'}", "--dump-dom", "--virtual-time-budget=30000",
             f"http://127.0.0.1:{api.port}/#settings?tab=models"],
            capture_output=True, timeout=30, check=True,
        )
    dom = page.stdout.decode("utf-8")
    assert "<body>settings-regression-passed</body>" in dom, dom
