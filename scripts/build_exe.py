"""Build and audit the Windows x64 directory, then publish it on the same volume."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import tomllib
import tarfile
from urllib.parse import urlsplit
from zipfile import ZipFile

from packaging.utils import canonicalize_name
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.artifact_audit import (GUI, MANIFEST, PE, RECEIPTS, audit_artifact, compile_checked_pyc_batch,
                                    inspect_content, recorded_files, redirected)
from scripts.audit_licenses import Audit, NOTICE_NAME, PYPDF_DATA, ROOT
from scripts.release_inputs import (CACHE, CPYTHON, EMBED, MS_TERMS, NATIVE_TERMS, PINS, PTH, RUST_COMMIT,
                                    cpython_notices, fetch, pinned, rust_notices, sha)

CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
OUT = ROOT / "release/报销台"
PUBLIC = {"index.html", "manifest.webmanifest", "third-party-licenses.txt", "favicon.ico", "appearance.js",
          "apple-touch-icon.png", "icon-192.png", "icon-512.png"}
LAZY_WHEELS = frozenset({"et-xmlfile", "fonttools", "openpyxl", "pypdf"})
COLD_WHEEL_PREFIXES = (
    "pydantic/v1/",
    "pydantic/deprecated/",
    "uvicorn/supervisors/",
    "uvicorn/protocols/websockets/",
    "uvicorn/middleware/wsgi.py",
    "starlette/testclient.py",
    "fastapi/testclient.py",
    "click/testing.py",
    "anyio/pytest_plugin.py",
)
STATIC_NOTO_WGHT400_SHA256 = "4c21abe355a8174ef6370e979357c081f4f09714de6cd13b0cd10443517d732a"


def compile_launcher(output, icon):
    subprocess.run([str(CSC), "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
                    "/codepage:65001", "/reference:System.Windows.Forms.dll", "/win32icon:" + str(icon),
                    "/out:" + str(output), str(ROOT / "desktop/launcher/Launcher.cs")], check=True)


def verify_npm_inputs(lock):
    for location, info in lock["packages"].items():
        if not location:
            continue
        folder = ROOT / "frontend" / location
        if info.get("optional") and not folder.exists():
            continue
        if json.loads((folder / "package.json").read_bytes())["version"] != info["version"]:
            raise ValueError(f"前端安装版本与锁文件不符: {location}")
        if info.get("dev") and location not in ("node_modules/esbuild", "node_modules/@esbuild/win32-x64"):
            continue
        # Validate the code and notices actually used by the bundler, including
        # the Windows build binary. The registry mirror shares npm's SRI digest.
        url = "https://registry.npmjs.org" + urlsplit(info["resolved"]).path
        algorithm, encoded = info["integrity"].split("-", 1)
        if algorithm != "sha512":
            raise ValueError(f"缺少 npm SHA-512: {location}")
        tgz = fetch(folder.name + "-" + info["version"] + ".tgz", url, base64.b64decode(encoded).hex(), algorithm)
        with tarfile.open(tgz) as archive:
            approved = set()
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                rel = PurePosixPath(member.name).relative_to("package")
                local = folder / rel
                if local.read_bytes() != archive.extractfile(member).read():
                    raise ValueError(f"npm 源文件与上游不一致: {location}/{rel}")
                approved.add(local)
            if any(f.is_file() and f not in approved for f in folder.rglob("*")):
                raise ValueError(f"npm 包含额外文件: {location}")


def frontend_notices(frontend, lock):
    for location, info in lock["packages"].items():
        if not location or info.get("dev"):
            continue
        folder = frontend / location
        if info.get("optional") and not folder.exists():
            continue
        documents = [p for p in sorted(folder.iterdir()) if p.is_file() and NOTICE_NAME.match(p.name)]
        if not any(not p.name.lower().startswith("notice") for p in documents):
            raise ValueError(f"{location}: 缺少前端运行时依赖的许可证正文")
        for path in documents:
            yield f"{location} {info['version']} / {path.name}\n" + path.read_text("utf-8-sig")


class Package:
    def __init__(self, folder):
        self.folder = folder
        self.files = {}
        self.notices = []

    def add(self, name, data, source, terms=None):
        target = self.folder / name
        if (not target.resolve().is_relative_to(self.folder) or target.is_file()
                or "\\" in name or ".." in PurePosixPath(name).parts):
            raise ValueError(f"重复或无效的发布路径: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.files[name] = {"sha256": sha(data), "source": source}
        if terms:
            self.files[name]["license"] = terms

    def runtime(self):
        source, digest = PINS[EMBED]
        sbom = json.loads(pinned("embed.spdx.json").read_bytes())
        python = next(p for p in sbom["packages"] if p["name"] == "CPython")
        if {"algorithm": "SHA256", "checksumValue": digest} not in python["checksums"]:
            raise ValueError("PSF SPDX 与嵌入包固定摘要不一致")
        self.notices.append(f"CPython 3.12.10 (Windows x64)\n{source}\nSHA-256 {digest}\n"
                            + PINS["embed.spdx.json"][0])
        with ZipFile(pinned(EMBED)) as archive:
            for name, terms in NATIVE_TERMS.items():
                self.add("runtime/" + name, archive.read(name), source + "#" + name, terms + MS_TERMS)
            for name in ("python312.zip", "LICENSE.txt"):
                self.add("runtime/" + name, archive.read(name), source + "#" + name, CPYTHON)
            self.notices.append(archive.read("LICENSE.txt").decode("utf-8"))
        self.notices.extend(cpython_notices())
        self.add("runtime/python312._pth", PTH, "scripts/release_inputs.py")

    def wheel(self, name, pin, wheel):
        site = "runtime/site-packages/"
        record = None
        rows = []
        license_files = []
        pending_pycs: list[tuple[str, str, str, bytes]] = []
        with ZipFile(wheel) as archive:
            for entry in archive.infolist():
                path = PurePosixPath(entry.filename)
                if entry.is_dir():
                    continue
                if path.name == "RECORD" and path.parent.name.endswith(".dist-info"):
                    record = entry.filename
                    continue
                is_notice = NOTICE_NAME.match(path.name)
                if not is_notice and (path.parts[0].endswith(".data") or
                                      set(path.parts) & {"tests", "test", "__pycache__"} or
                                      path.name.startswith("test_") or path.suffix in {".pyc", ".c"}):
                    continue
                data = archive.read(entry)
                source = pin["url"] + "#" + entry.filename
                terms = None
                if path.suffix in PE:
                    if name != "pydantic-core" or path.name != "_pydantic_core.cp312-win_amd64.pyd":
                        raise ValueError(f"未经审核的 wheel 原生扩展: {entry.filename}")
                    if f"/rustc/{RUST_COMMIT}/library/".encode() not in data:
                        raise ValueError("Rust 标准库编译版本与许可依据不符")
                    terms = "pydantic-core MIT; Rust standard library MIT; crate grants in THIRD-PARTY-LICENSES.txt"
                    self.notices.append("Rust standard library, selected MIT\n" + PINS["rust-LICENSE-MIT"][0]
                                        + "\n" + pinned("rust-LICENSE-MIT").read_text("utf-8"))
                self.add(site + entry.filename, data, source, terms)
                hashed = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                rows.append((entry.filename, "sha256=" + hashed, len(data)))
                if (
                    path.suffix == ".py"
                    and name not in LAZY_WHEELS
                    and not entry.filename.startswith(COLD_WHEEL_PREFIXES)
                    and re.fullmatch(r"[A-Za-z0-9_]+\.py", path.name)
                ):
                    pyc_rel = (path.parent / "__pycache__" / (path.stem + ".cpython-312.pyc")).as_posix()
                    pending_pycs.append((pyc_rel, entry.filename, source, data))
                if is_notice:
                    license_files.append(entry.filename + "\n" + data.decode("utf-8-sig"))
                if entry.filename in PYPDF_DATA:
                    license_files.append(entry.filename + "\n" + data.decode().split("\n\n", 1)[0])
                if name == "pydantic-core" and "/sboms/" in entry.filename:
                    self.notices.extend(rust_notices(data))
        if pending_pycs:
            compiled = compile_checked_pyc_batch({
                pyc_rel: (dfile, src_bytes) for pyc_rel, dfile, _, src_bytes in pending_pycs
            })
            for pyc_rel, _, source, _ in pending_pycs:
                pyc_data = compiled[pyc_rel]
                self.add(site + pyc_rel, pyc_data, source + " (PEP 552 CHECKED_HASH pyc)")
                pyc_hash = base64.urlsafe_b64encode(hashlib.sha256(pyc_data).digest()).rstrip(b"=").decode()
                rows.append((pyc_rel, "sha256=" + pyc_hash, len(pyc_data)))
        if not record or not license_files:
            raise ValueError(f"{wheel.name}: 缺少 RECORD 或许可证")
        output = StringIO(newline="")
        csv.writer(output).writerows([*rows, (record, "", "")])
        self.add(site + record, output.getvalue().encode(), "RECORD of installed files from " + pin["url"])
        self.notices.append(f"{name} {pin['version']}\n{pin['url']} SHA-256 {pin['sha256']}\n" + "\n".join(license_files))

    def application(self):
        resources = [Path("desktop/reimburse.ico"), Path("backend/infra/ocr/recognize.ps1"),
                     Path("shortcuts/capture_spec.json"), Path("shortcuts/README.md")]
        for directory in ("backend", "desktop"):
            for path in sorted((ROOT / directory).rglob("*.py")):
                rel = path.relative_to(ROOT)
                if not (set(rel.parts) & {"tests", "test", "__pycache__"} or path.name.startswith("test_")):
                    resources.append(rel)
        app_pycs: dict[str, tuple[str, bytes]] = {}
        for rel in resources:
            raw = (ROOT / rel).read_bytes()
            posix = rel.as_posix()
            self.add("app/" + posix, raw, posix)
            if rel.suffix == ".py" and re.fullmatch(r"[A-Za-z0-9_]+\.py", rel.name):
                pyc_rel = "app/" + (PurePosixPath(posix).parent / "__pycache__" / (rel.stem + ".cpython-312.pyc")).as_posix()
                app_pycs[pyc_rel] = (posix, raw)
        for pyc_rel, pyc_data in compile_checked_pyc_batch(app_pycs).items():
            posix, _ = app_pycs[pyc_rel]
            self.add(pyc_rel, pyc_data, posix + " (PEP 552 CHECKED_HASH pyc)")
        dist = ROOT / "frontend/dist"
        index = (dist / "index.html").read_text("utf-8")
        assets = re.findall(r'(?:href|src)="/(assets/main-[A-Z0-9]+\.(?:css|js))"', index)
        if sorted(Path(a).suffix for a in assets) != [".css", ".js"]:
            raise ValueError("前端入口或静态资源不完整")
        meta_path = ROOT / "build/frontend-assets.json"
        if not meta_path.is_file():
            raise ValueError("缺少前端构建闭包清单 build/frontend-assets.json")
        asset_meta = json.loads(meta_path.read_bytes())
        if set(assets) != {asset_meta.get("entry_js"), asset_meta.get("entry_css")}:
            raise ValueError("index.html 入口与 esbuild metafile 入口不一致")
        expected_assets = set(asset_meta.get("assets", ()))
        actual_assets = {"assets/" + p.name for p in (dist / "assets").iterdir() if p.is_file()}
        if not expected_assets or actual_assets != expected_assets:
            raise ValueError("frontend/dist/assets 与 esbuild metafile 导入闭包不一致")
        if any(not re.fullmatch(r"assets/(?:main-[A-Z0-9]+\.(?:css|js)|chunk-[A-Z0-9]+\.js)", a) for a in expected_assets):
            raise ValueError("前端构建闭包包含非法资源路径")
        for name in sorted(PUBLIC | expected_assets):
            source = "frontend/dist/" + name
            self.add("app/" + source, (dist / name).read_bytes(), source)
        self.notices.append((dist / "third-party-licenses.txt").read_text("utf-8"))

    def font(self):
        import fontTools
        from fontTools.ttLib import TTFont
        from fontTools.varLib.instancer import instantiateVariableFont
        from backend.core.itinerary import check_font_license

        font = pinned("NotoSansSC.ttf")
        upstream_url, upstream_sha = PINS["NotoSansSC.ttf"]
        cached_static = CACHE / f"NotoSansSC-wght400-ft{fontTools.__version__}-{upstream_sha}.ttf"
        with TTFont(font, lazy=True) as upstream_face:
            check_font_license(upstream_face)
            expected_cmap = dict(upstream_face.getBestCmap())
            if not all(ord(c) in expected_cmap for c in "报销出行事由"):
                raise ValueError("OFL 字体缺少中文覆盖")
        static_bytes = None
        if cached_static.is_file():
            candidate = cached_static.read_bytes()
            if sha(candidate) == STATIC_NOTO_WGHT400_SHA256:
                static_bytes = candidate
        if static_bytes is None:
            with TTFont(font, recalcTimestamp=False) as face:
                if "fvar" in face:
                    defaults = {
                        a.axisTag: max(a.minValue, min(400, a.maxValue)) if a.axisTag == "wght" else a.defaultValue
                        for a in face["fvar"].axes
                    }
                    instantiateVariableFont(face, defaults, inplace=True)
                buf = BytesIO()
                face.save(buf)
                static_bytes = buf.getvalue()
            if sha(static_bytes) != STATIC_NOTO_WGHT400_SHA256:
                raise ValueError(f"静态实例化后的 OFL 字体摘要与受审基线不符: {sha(static_bytes)}")
            cached_static.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=cached_static.parent, prefix="noto-static-", suffix=".tmp", delete=False) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(static_bytes)
            try:
                os.replace(tmp_path, cached_static)
            finally:
                tmp_path.unlink(missing_ok=True)
        with TTFont(BytesIO(static_bytes), lazy=True) as verified_face:
            check_font_license(verified_face)
            if "fvar" in verified_face or dict(verified_face.getBestCmap()) != expected_cmap:
                raise ValueError("静态实例化后的 OFL 字体校验失败")
        self.add("fonts/NotoSansSC.ttf", static_bytes,
                 f"{upstream_url} (wght=400 static instance SHA-256 {STATIC_NOTO_WGHT400_SHA256} from {upstream_sha})",
                 "OFL-1.1")
        self.add("fonts/OFL.txt", pinned("OFL.txt").read_bytes(), PINS["OFL.txt"][0], "OFL-1.1")
        self.notices.append(upstream_url + "\n" + pinned("OFL.txt").read_text("utf-8"))


def check_previous(folder):
    # A legitimate upgrade may remove a formerly approved DLL. Authenticate the
    # previous build against its own receipt before replacing any of its files.
    if folder.resolve() != folder:
        raise ValueError("发布目录存在重定向")
    if not folder.exists():
        return
    expected = recorded_files(folder)
    if expected is None:
        raise ValueError("现有发布目录缺少可信构建回执，已保留")
    directories = {parent for name in expected for parent in (folder / name).parents}
    for child in folder.rglob("*"):
        rel = child.relative_to(folder).as_posix()
        if redirected(child) or (child.is_dir() and child not in directories):
            raise ValueError(f"现有发布目录含额外目录或链接，已保留: {rel}")
        if child.is_file() and rel != MANIFEST and (
                rel not in expected or sha(child.read_bytes()) != expected[rel]["sha256"]):
            raise ValueError(f"现有发布目录含用户文件或改动，已保留: {rel}")


def prepare_inputs():
    if sys.version_info[:2] != (3, 12) or Path(sys.prefix).resolve() != ROOT / ".venv":
        raise ValueError("请使用项目的 Windows x64 Python 3.12 虚拟环境")
    pins = json.loads((ROOT / "scripts/exe-wheels.json").read_bytes())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    lock = json.loads((ROOT / "frontend/package-lock.json").read_bytes())
    audit = Audit()
    audit.python(project)
    runtime = {canonicalize_name(c["name"]): c["version"] for c in audit.components
               if c["scope"] == "runtime" and c["evidence"] == "METADATA"}
    if runtime != {name: pin["version"] for name, pin in pins.items()}:
        raise ValueError("已安装运行时依赖闭包与 scripts/exe-wheels.json 不符")
    audit.frontend(lock)
    if audit.errors:
        raise ValueError("\n".join(audit.errors))
    sources = [
        ROOT / "desktop/launcher/Launcher.cs",
        ROOT / "frontend/build.mjs",
        ROOT / "frontend/vite.config.ts",
        ROOT / "backend/infra/ocr/recognize.ps1",
        *(ROOT / "frontend/src").rglob("*"),
        *(p for p in (ROOT / "backend").rglob("*.py") if "__pycache__" not in p.parts),
        *(p for p in (ROOT / "desktop").rglob("*.py") if "__pycache__" not in p.parts),
    ]
    for source in sources:
        if source.is_file() and (problem := inspect_content(source.name, source.read_bytes())):
            raise ValueError(f"{source}: {problem}")
    verify_npm_inputs(lock)
    subprocess.run(["node", "build.mjs"], cwd=ROOT / "frontend", check=True)
    return pins, lock


def prepare_sidecar(package, pins, lock):
    package.runtime()
    def download(pin):
        return fetch(pin["url"].rsplit("/", 1)[-1], pin["url"], pin["sha256"])
    with ThreadPoolExecutor(max_workers=5) as pool:
        wheels = list(pool.map(download, pins.values()))
    for (name, pin), wheel in zip(pins.items(), wheels, strict=True):
        package.wheel(name, pin, wheel)
    package.application()
    package.font()
    package.notices.extend(frontend_notices(ROOT / "frontend", lock))


def build(icon):
    pins, lock = prepare_inputs()
    check_previous(OUT)
    work = ROOT / "build"
    work.mkdir(exist_ok=True)
    OUT.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=OUT.parent, prefix=".exe-staging-") as tmp:
        staging = Path(tmp) / "next"
        staging.mkdir()
        package = Package(staging)
        prepare_sidecar(package, pins, lock)
        launcher = Path(tmp) / GUI
        compile_launcher(launcher, icon)
        package.add(GUI, launcher.read_bytes(), "desktop/launcher/Launcher.cs + Framework64 csc.exe; icon SHA-256 "
                    + sha(icon.read_bytes()), "Reimburse application; system .NET Framework")
        inventory = [f"{name}\n{item['sha256']}\n{item['source']}\n{item['license']}"
                     for name, item in sorted(package.files.items()) if Path(name).suffix.lower() in PE]
        package.add("THIRD-PARTY-LICENSES.txt", "\n\n".join(inventory + package.notices).encode("utf-8"),
                    "Upstream notices and binary provenance")
        raw = json.dumps({"schema": 1, "files": package.files}, ensure_ascii=False, sort_keys=True,
                         indent=2).encode("utf-8")
        (staging / MANIFEST).write_bytes(raw)
        report = audit_artifact(staging, expected=package.files, allow_cpython_runtime_exceptions=True)
        if not report["ok"]:
            raise ValueError("\n".join(report["errors"]))
        RECEIPTS.mkdir(parents=True, exist_ok=True)
        (RECEIPTS / (sha(raw) + ".sha256")).write_text(sha(raw), "ascii")
        previous = Path(tmp) / "previous"
        if OUT.exists():
            # Recheck immediately before replacing a previously verified tree.
            check_previous(OUT)
            OUT.rename(previous)
        published = False
        try:
            staging.rename(OUT)
            published = True
            if os.name == "nt":
                icacls = Path(os.environ["SystemRoot"]) / "System32/icacls.exe"
                subprocess.run([str(icacls), str(OUT), "/reset", "/T", "/Q"], check=True)
            # Create this receipt under build/ so read-only reviewers inherit
            # build/'s ACL rather than the private staging directory's DACL.
            audit_file = work / (Path(tmp).name + ".json")
            try:
                audit_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
                audit_file.replace(work / "exe-artifact-audit.json")
            finally:
                audit_file.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError):
            if published:
                OUT.rename(staging)
            if previous.exists():
                previous.rename(OUT)
            raise
        print(f"{OUT / GUI} | {report['files']} files | {len(inventory)} binaries | "
              f"strict violations: {len(report['strict']['errors'])} | "
              f"acknowledged_exceptions: {len(report['acknowledged_exceptions'])}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--icon", type=Path, default=ROOT / "desktop/reimburse.ico")
    try:
        build(parser.parse_args().icon.resolve(strict=True))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
