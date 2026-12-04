import subprocess
import json
import os
import shutil
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from types import SimpleNamespace

import pytest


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
    run_page(tmp_path, "board-export.test.ts", "board-regression-passed")


def test_material_library_in_one_page(tmp_path):
    run_page(tmp_path, "material-library.test.ts", "material-library-passed",
             snapshot=os.environ.get("MATERIAL_LIBRARY_SNAPSHOT"))


@pytest.mark.parametrize("view", ["panel", "comparison", "compare-fit-stability"])
def test_expense_originals_in_one_page(tmp_path, view, pdf):
    # Serve one real PDF for the deferred thumbnail without opening a workspace.
    (tmp_path / "page").mkdir()
    (tmp_path / "page/payment.pdf").write_bytes(pdf(["付款回单", "金额 38.00"]))
    run_page(tmp_path, "expense-originals.test.ts", view + "-passed",
             snapshot=os.environ.get("ORIGINAL_" + view.upper() + "_SNAPSHOT"),
             view=view, window_size="1024,660")


@pytest.mark.parametrize(("view", "size"), [("board-header-d", "1024,660"), ("bundle-compare", "1240,800"),
                                          ("export-saved-toast", "1240,800")])
def test_board_actions_and_bundle_review(tmp_path, view, size):
    run_page(tmp_path, "expense-originals.test.ts", view + "-passed", view=view,
             window_size=size, snapshot=tmp_path / (view + ".png"))


@pytest.mark.parametrize(("view", "size"), [("compare-multi", "1240,820"), ("board-page-scroll", "1024,660"),
                                          ("page-scroll-wide", "1240,800")])
def test_multi_compare_and_page_scroll(tmp_path, view, size, pdf, comparison_invoice):
    assets = tmp_path / "page"
    assets.mkdir()
    payment = pdf(["付款电子回单", "会议资料印制与装订", "尾款 12.00", "收款方：青禾图文制作中心",
                   "付款日期：2026年11月25日"], size=(250, 365))
    (assets / "payment.pdf").write_bytes(payment)
    if view == "compare-multi":
        from backend.infra.ocr import LocalOCR

        (assets / "invoice.pdf").write_bytes(comparison_invoice)
        for name, data in [("invoice", comparison_invoice), ("payment", payment)]:
            if os.name == "nt":
                info = json.loads(LocalOCR.pdf_page(data, 0))
                for page in range(1, len(info["pages"]) + 1):
                    (assets / f"{name}-{page}.png").write_bytes(LocalOCR.pdf_page(data, page))
                info["available"] = True
            else:
                # Browser interaction fixture on hosts without WinRT.
                size_hint = {"width": 2400, "height": 1450} if name == "invoice" else {"width": 1644, "height": 2400}
                count = 2 if name == "invoice" else 1
                info = {"available": True, "page_count": count, "pages": [size_hint] * count, "synthetic": True}
            (assets / f"{name}.json").write_text(json.dumps(info), encoding="utf-8")
    run_page(tmp_path, "expense-originals.test.ts", view + "-passed", view=view, window_size=size,
             snapshot=tmp_path / (view + ".png"))


@pytest.mark.parametrize(("view", "size"), [("board-empty", "1024,960"), ("board-empty", "960,800"),
                                          ("board-tall-review", "1240,800"), ("materials-empty", "1240,800"),
                                          ("inbox-empty", "1240,800")])
def test_workspace_panel_alignment(tmp_path, view, size):
    run_page(tmp_path, "expense-originals.test.ts", view + "-passed", view=view,
             window_size=size, snapshot=tmp_path / (view + ".png"))


def test_item_preview_defers_only_generated_names():
    from backend.core.exporter import ExportItem, project_expense
    from backend.core.models import ExpenseItem

    item = ExpenseItem(id="example", title="scan", claim_amount_cents=0, auto_created=True)
    entry = ExportItem(item, [])
    assert project_expense(entry, None)[1] == "导出时编号"
    assert project_expense(entry, 9)[1] == "报销事项09"
    manual = item.model_copy(update={"title": "报销事项01", "title_locked": True})
    assert project_expense(ExportItem(manual, []), None)[1] == "报销事项01"


def test_dialog_feedback_in_one_page(tmp_path):
    from backend.core.reconcile import solve

    amounts = {"print": 10000, "delivery": 1500, "postage": 1500, "books": 9000, "zero": 0}
    titles = ["会议资料印制", "样品配送", "资料邮寄", "专业书籍", "免费补寄"]
    candidates = [dict(id=key, title=title, amount_cents=cents, progress="submitted",
                       expense_date="2026-11-25", amount_version=1, state_version=1)
                  for (key, cents), title in zip(amounts.items(), titles, strict=True)]
    data = {str(cents): dict(scope="submitted", fallback=False, total_cents=sum(amounts.values()),
                             candidates=candidates, skipped=[], skipped_count=0, premise="按已提交事项的金额试算。",
                             result=solve(amounts, cents)) for cents in (0, 11500)}
    (tmp_path / "page").mkdir()
    (tmp_path / "page/payout.json").write_text(json.dumps(data), encoding="utf-8")
    run_page(tmp_path, "dialog-feedback.test.ts", "dialogs-passed", view="dialogs",
             window_size="1120,800", snapshot=tmp_path / "payout-reconcile.png")


def test_paired_browser_silent_refresh(tmp_path):
    run_page(tmp_path, "paired-refresh.test.ts", "paired-refresh-passed", paired=True)


def test_mobile_navigation_and_pairing(tmp_path):
    run_page(tmp_path, "mobile-navigation.test.ts", "mobile-navigation-passed", paired=True,
             view="mobile-navigation", window_size="390,844", snapshot=tmp_path / "capture.png")


def test_device_pairing_controls(tmp_path):
    run_page(tmp_path, "device-manager.test.tsx", "device-manager-passed",
             view="device-manager", window_size="1024,800", snapshot=tmp_path / "device-manager.png")


def run_page(tmp_path, entry, expected, snapshot=None, view="", window_size=None, *, paired=False):
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    browser = (os.environ.get("UI_AUDIT_BROWSER") or shutil.which("chromium") or shutil.which("google-chrome")
               or next((str(p) for p in (
                   Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
                   Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
               ) if p.is_file()), None))
    assert browser, "请通过 UI_AUDIT_BROWSER 指定 Chromium 浏览器"
    build = ("require('esbuild').buildSync({entryPoints:[process.argv[1]],bundle:true,"
             "jsx:'automatic',loader:{'.svg':'dataurl'},outfile:process.argv[2]})")
    assets = tmp_path / "page"
    assets.mkdir(exist_ok=True)
    subprocess.run(["node", "-e", build, "tests/" + entry, str(assets / "page.js")], cwd=frontend, check=True)
    page = assets / "page.html"
    shutil.copyfile(frontend / "public/appearance.js", assets / "appearance.js")
    page.write_text('<!doctype html><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
                    '<script src="appearance.js"></script>'
                    '<link rel="stylesheet" href="page.css"><div id="root"></div><script src="page.js"></script>',
                    encoding="utf-8")
    # A loopback origin exercises the desktop management session. API responses stay in memory.
    completed = Queue()
    if view == "compare-multi":
        from backend.api.routes import comparison_payment
        from backend.core.models import SourceFile
        from backend.infra.db import Database

        comparison_db = Database(tmp_path / "comparison.sqlite")
        comparison_db.initialize()

    class PageHandler(SimpleHTTPRequestHandler):
        def do_POST(self):
            if view == "compare-multi" and self.path in ("/test-sources", "/api/comparison/payment"):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/test-sources":
                    records = [SourceFile.model_validate(row) for row in body]
                    with comparison_db.transaction(write=True) as db:
                        db.executemany("INSERT INTO sources VALUES (?,?,?)",
                                       [(r.sha256, r.role, r.source_json()) for r in records])
                    result = {}
                else:
                    result = comparison_payment(body, SimpleNamespace(db=comparison_db))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())
                return
            if self.path != "/test-result":
                self.send_error(404)
                return
            result = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8")
            self.send_response(204)
            self.end_headers()
            completed.put(result)

    with ThreadingHTTPServer(("127.0.0.1", 0), partial(PageHandler, directory=str(assets))) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = "paired.test" if paired else "127.0.0.1"
            url = f"http://{host}:{server.server_port}/page.html?view={view}"
            capture_args = (["--remote-debugging-port=0", "about:blank"] if view else
                            [*(["--window-size=1240,900", "--virtual-time-budget=10000", f"--screenshot={snapshot}"]
                                if snapshot else []), url])
            with subprocess.Popen([browser, "--headless=new", "--disable-gpu", "--disable-extensions",
                                   "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
                                   *(["--host-resolver-rules=MAP paired.test 127.0.0.1", "--no-proxy-server"] if paired else []),
                                   f"--user-data-dir={tmp_path / 'browser'}",
                                   *capture_args]) as chromium:
                try:
                    if view:
                        subprocess.run(["node", frontend / "tests/fixture-snapshot.mjs",
                                        tmp_path / "browser/DevToolsActivePort", url, window_size, snapshot or ""],
                                       check=True, timeout=30)
                    result = completed.get(timeout=30)
                    if snapshot and not view:
                        assert chromium.wait(timeout=30) == 0
                except Empty:
                    raise AssertionError("单页回归未在 30 秒内完成") from None
                finally:
                    chromium.terminate()
        finally:
            server.shutdown()
            thread.join()
    assert result == expected, result
