import os
from pathlib import Path
import shutil
import subprocess
import time

from test_orientation import png


def test_preview_cold_slow_rotate_and_role(server, tmp_path, pdf, number):
    root = Path(__file__).resolve().parents[2]
    browser = os.environ.get("UI_AUDIT_BROWSER") or shutil.which("chromium") or shutil.which("google-chrome")
    if not browser:
        browser = next(str(path) for path in (
            Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        ) if path.is_file())
    class ReceiptOCR:
        def recognize(self, path):
            return "付款成功\n支付金额 15.20"

    with server(ocr=ReceiptOCR()) as api:
        api.add("fixture.png", png())
        digest = api.add("fixture.pdf", pdf(["电子发票", "发票号码："+number, "价税合计 ¥15.20"]))
        owner = api.expense("合成事项", 1520)
        api.attach(owner, digest)
        assert api.request("PUT", owner+"/seal", body={"sealed":True}).status == 200
        profile = tmp_path / "browser"
        chrome = subprocess.Popen([browser, "--headless=new", "--disable-gpu", "--disable-extensions",
            "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
            "--remote-debugging-port=0", "--user-data-dir="+str(profile), "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            port_file = profile / "DevToolsActivePort"
            for _ in range(120):
                if port_file.exists() and port_file.stat().st_size:
                    break
                time.sleep(.05)
            port = port_file.read_text().splitlines()[0]
            subprocess.run(["node", root/"frontend/tests/preview-layout.mjs", port,
                            f"http://127.0.0.1:{api.port}/#materials"],check=True,timeout=40)
        finally:
            chrome.terminate()
            chrome.wait(timeout=10)
