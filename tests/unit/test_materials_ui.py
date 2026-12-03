import subprocess
import os
import shutil
from pathlib import Path


def test_materials_clipboard_and_receipt(tmp_path):
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    bundle = tmp_path / "materials.test.cjs"
    build = (
        "require('esbuild').buildSync({entryPoints:['tests/materials.test.tsx'], bundle:true,"
        "platform:'node', format:'cjs', jsx:'automatic', outfile:process.argv[1]})"
    )
    subprocess.run(["node", "-e", build, str(bundle)], cwd=frontend, check=True)
    subprocess.run(["node", "--test", str(bundle)], cwd=frontend, check=True)


def test_board_export_and_preview_in_one_page(tmp_path):
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    browser = (os.environ.get("UI_AUDIT_BROWSER") or shutil.which("chromium") or shutil.which("google-chrome")
               or next((str(p) for p in (
                   Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
                   Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
               ) if p.is_file()), None))
    assert browser, "请通过 UI_AUDIT_BROWSER 指定 Chromium 浏览器"
    build = ("require('esbuild').buildSync({entryPoints:['tests/board-export.test.ts'],bundle:true,"
             "jsx:'automatic',loader:{'.svg':'dataurl'},outfile:process.argv[1]})")
    subprocess.run(["node", "-e", build, str(tmp_path / "board.js")], cwd=frontend, check=True)
    page = tmp_path / "board.html"
    theme = (frontend / "public/appearance.js").as_uri()
    page.write_text(f'<!doctype html><meta charset="utf-8"><script src="{theme}"></script>'
                    '<link rel="stylesheet" href="board.css"><div id="root"></div><script src="board.js"></script>',
                    encoding="utf-8")
    result = subprocess.run([browser, "--headless=new", "--disable-gpu", "--disable-extensions",
                             "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
                             f"--user-data-dir={tmp_path / 'browser'}", "--virtual-time-budget=20000", "--dump-dom",
                             page.as_uri()], capture_output=True, timeout=30, check=True)
    dom = result.stdout.decode("utf-8")
    assert "<body>board-regression-passed</body>" in dom, dom[-4000:]
