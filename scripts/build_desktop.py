"""Build the Windows x64 Tauri application, Chinese NSIS setup and portable ZIP."""
import argparse
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop.icon import personal_icons
from scripts.artifact_audit import GUI, MANIFEST, PE, RECEIPTS, TAURI_GUI_TERMS, audit_artifact, inspect_content
from scripts.audit_licenses import ROOT
from scripts.build_exe import Package, check_previous, prepare_inputs, prepare_sidecar
from scripts.cargo_licenses import TAURI, cargo_audit, cargo_env
from scripts.release_inputs import sha

RELEASE = ROOT / "release"
PORTABLE = RELEASE / "reimburse-desk-1.0.0-win-x64-portable"
ZIP = RELEASE / (PORTABLE.name + ".zip")
SETUP = RELEASE / "报销台_1.0.0_x64-setup.exe"
REPORT = ROOT / "build/desktop-artifact-audit.json"
LOCK = TAURI / "Cargo.lock"
CLI = ROOT / "frontend/node_modules/@tauri-apps/cli/tauri.js"


def output_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")


@contextmanager
def staged_icons(source, work):
    if source is None:
        yield
        return
    if source.suffix.lower() not in {".png", ".ico"}:
        raise ValueError("--icon 需要 PNG 或 ICO 文件")
    generated = work / "custom-icons"
    personal_icons(source, generated)
    native = TAURI / "icons"
    dist = ROOT / "frontend/dist"
    targets = {native / name: name for name in ("icon.ico", "256x256.png", "128x128.png", "32x32.png")}
    targets.update({dist / name: name for name in ("apple-touch-icon.png", "icon-192.png", "icon-512.png")})
    targets[dist / "favicon.ico"] = targets[ROOT / "desktop/reimburse.ico"] = "icon.ico"
    originals = {}
    try:
        for dest, name in targets.items():
            if dest.resolve(strict=True) != dest:
                raise ValueError(f"图标路径发生重定向: {dest}")
            originals[dest] = dest.read_bytes()
            shutil.copyfile(generated / name, dest)
        yield
    finally:
        # Restore every touched file even if one of the restoration writes fails.
        with ExitStack() as restore:
            for dest, original in originals.items():
                restore.callback(dest.write_bytes, original)


def make_bundle(stage, work, pins, npm):
    offline = subprocess.run(["cargo", "fetch", "--offline", "--locked"], cwd=TAURI, env=cargo_env(), capture_output=True)
    if offline.returncode != 0:
        subprocess.run(["cargo", "fetch", "--locked"], cwd=TAURI, env=cargo_env(), check=True)
    package = Package(stage)
    prepare_sidecar(package, pins, npm)
    dist = ROOT / "frontend/dist"
    for path in dist.rglob("*"):
        if path.is_file() and ("app/frontend/dist/" + path.relative_to(dist).as_posix() not in package.files
                               or inspect_content(path.name, path.read_bytes())):
            raise ValueError(f"未审核的 Tauri 前端资源: {path.name}")
    cargo = cargo_audit(LOCK, notices=package.notices)
    if cargo["errors"]:
        raise ValueError("\n".join(cargo["errors"]))

    # Generate the native binary before hashing it into the manifest that NSIS embeds.
    # package.application() and Tauri embed the exact same already-built frontend.
    common = {"build": {"beforeBuildCommand": ""}, "bundle": {}}
    config = work / "tauri-override.json"
    output_json(config, {**common, "bundle": {**common["bundle"], "resources": []}})
    tauri = ["node", str(CLI)]
    subprocess.run([*tauri, "build", "--no-bundle", "--config", config, "--", "--offline", "--locked"],
                   cwd=TAURI, env=cargo_env(), check=True)
    binary = TAURI / "target/release" / GUI
    source = f"src-tauri/Cargo.toml; Cargo.lock SHA-256 {cargo['lock_sha256']}"
    package.add(GUI, binary.read_bytes(), source, TAURI_GUI_TERMS)
    inventory = [f"{rel}\n{info['sha256']}\n{info['source']}\n{info['license']}"
                 for rel, info in sorted(package.files.items()) if Path(rel).suffix.lower() in PE]
    # tauri-bundler stamps exactly this marker in its temporary installation copy.
    # Verify this prediction against the actual compressed installer after bundling.
    tag = b"__TAURI_BUNDLE_TYPE_VAR_UNK"
    native = binary.read_bytes()
    if native.count(tag) != 1:
        raise ValueError("无法识别当前 Tauri 原生启动器的打包类型标记")
    installed_gui = sha(native.replace(tag, b"__TAURI_BUNDLE_TYPE_VAR_NSS"))
    inventory.append(f"NSIS installed {GUI}\n{installed_gui}\n{source}")
    package.add("THIRD-PARTY-LICENSES.txt", "\n\n".join(inventory + package.notices).encode(),
                "Verified upstream notices for the desktop build")
    manifest = dict(schema=2, files=package.files, cargo_lock_sha256=cargo["lock_sha256"],
                    frontend_lock_sha256=sha((ROOT / "frontend/package-lock.json").read_bytes()))
    installed_files = {**package.files, GUI: {**package.files[GUI], "sha256": installed_gui}}
    output_json(stage / MANIFEST, {**manifest, "files": installed_files})
    installed = {name: info["sha256"] for name, info in installed_files.items()}
    installed[MANIFEST] = sha((stage / MANIFEST).read_bytes())
    output_json(config, common)
    subprocess.run([*tauri, "bundle", "--bundles", "nsis", "--config", config],
                   cwd=TAURI, env=cargo_env(), check=True)
    output_json(stage / MANIFEST, manifest)
    return package.files, installed


def build(icon=None):
    if any(path.resolve() != path for path in (TAURI, RELEASE, REPORT.parent)):
        raise ValueError("发布目录存在重定向")
    RELEASE.mkdir(exist_ok=True)
    REPORT.parent.mkdir(exist_ok=True)
    stage = TAURI / ".desktop-stage"
    # Exclusive ownership: a concurrent build or a leftover directory is preserved.
    stage.mkdir()
    with ExitStack() as stack:
        stack.callback(shutil.rmtree, stage)
        work = Path(stack.enter_context(TemporaryDirectory(dir=RELEASE, prefix=".desktop-publish-")))
        pins, npm = prepare_inputs()
        with staged_icons(icon, work):
            files, installed = make_bundle(stage, work, pins, npm)
        portable = work / PORTABLE.name
        portable.mkdir()
        for name in [*files, MANIFEST]:
            dest = portable / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(stage / name, dest)

        report = audit_artifact(portable, expected=files, allow_desktop_runtime_exceptions=True)
        if not report["ok"]:
            raise ValueError("\n".join(report["errors"]))
        installer = work / SETUP.name
        shutil.copyfile(TAURI / "target/release/bundle/nsis" / SETUP.name, installer)
        from scripts.nsis_verify import verify_installer
        hashes = {rel: info["sha256"] for rel, info in files.items()}
        hashes[MANIFEST] = sha((portable / MANIFEST).read_bytes())
        report["installer"] = verify_installer(installer, installed)
        archive = work / ZIP.name
        with ZipFile(archive, "w", ZIP_DEFLATED) as zipped:
            for rel in sorted(hashes):
                zipped.write(portable / rel, portable.name + "/" + rel)
        report["artifacts"] = {p.name: sha(p.read_bytes()) for p in (installer, archive)}
        RECEIPTS.mkdir(parents=True, exist_ok=True)
        (RECEIPTS / (hashes[MANIFEST] + ".sha256")).write_text(hashes[MANIFEST], "ascii")
        check_previous(PORTABLE)
        previous = json.loads(REPORT.read_bytes()).get("artifacts", {}) if REPORT.is_file() else {}
        for path in (SETUP, ZIP):
            if path.is_symlink() or path.exists() and previous.get(path.name) != sha(path.read_bytes()):
                raise ValueError(f"保留未经验证的原发布文件: {path}")
        # Publish all three together. Restore earlier outputs if ACL reset or report publication fails.
        with ExitStack() as rollback:
            for src, dest in ((portable, PORTABLE), (installer, SETUP), (archive, ZIP)):
                if dest.exists():
                    backup = work / ("previous-" + dest.name)
                    dest.rename(backup)
                    rollback.callback(backup.rename, dest)
                src.rename(dest)
                rollback.callback(dest.rename, src)
            for path in (PORTABLE, SETUP, ZIP):
                subprocess.run(["icacls.exe", path, "/reset", "/T", "/Q"], check=True)
            pending = REPORT.with_suffix(".pending")
            try:
                output_json(pending, report)
                pending.replace(REPORT)
            finally:
                pending.unlink(missing_ok=True)
            rollback.pop_all()
        print(f"{SETUP.name}, {ZIP.name}, {report['files']} portable files, "
              f"{len(report['acknowledged_exceptions'])} acknowledged_exceptions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--icon", type=Path, help="Resample a local PNG or ICO for this build")
    args = parser.parse_args()
    try:
        build(args.icon.resolve(strict=True) if args.icon else None)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))

