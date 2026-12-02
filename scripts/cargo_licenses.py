"""Audit Cargo.lock using the authenticated crates.io archives, including inactive targets."""
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tomllib
from zipfile import ZipFile

from scripts.audit_licenses import ROOT, select_license
from scripts.release_inputs import fetch, sha

TAURI = ROOT / "src-tauri"
TARGET = "x86_64-pc-windows-msvc"
INDEX = "registry+https://github.com/rust-lang/crates.io-index"
MPL = {
    ("option-ext", "0.2.0"): "04744f49eae99ab78e0d5c0b603ab218f515ea8cfe5a456d7629ad883a3b6e7d",
    ("cssparser", "0.36.0"): "dae61cf9c0abb83bd659dab65b7e4e38d8236824c85f0f804f173567bda257d2",
    ("cssparser-macros", "0.6.1"): "13b588ba4ac1a99f7f2964d24b3d896ddc6bf847ee3855dbd4366f058cfcd331",
    ("dtoa-short", "0.3.5"): "cd1511a7b6a56299bd043a9c167a6d2bfb37bf84a6dfceaba651168adfb43c87",
    ("selectors", "0.36.1"): "c5d9c0c92a92d33f08817311cf3f2c29a3538a8240e94a6a3c622ce652d7e00c",
}
TZDB = {
    "0.1.10": "0980fca2cc272465bd60e82397607ba9f33add9e48defd77923301bbd03808f2",
    "1.0.0": "12e71a1b68a875a44a33bb7a1dd84392cb77145a3367a552a3cfe6a4f5cf3afc",
}
ZONEINFO = "f18ce0898d6f44ff21e354da0a100ff3bb4eadd2376727be57fc495879fd30be"
LOADER = "0659b741bde6348d4c4a6ec4ceb9af50e3d0048ed9cd3c8659bccbb61fde55ee"
SDK = "microsoft.web.webview2.1.0.3650.58.nupkg"
RAW = "https://raw.githubusercontent.com/"
NOTICE_PINS = {
    "webview2-MIT": (RAW + "wravery/webview2-rs/b74dc5e2b394044bea5191052868ce7a106c202c/LICENSE",
                    "0dcf41516e608bbcb6cdc5229feb7b86fe4a643b85e7df251133c93408fdac73"),
    "unic-MIT": (RAW + "open-i18n/rust-unic/5878605364af97a3358368a6eaef02104af2e016/LICENSE-MIT",
                 "23f18e03dc49df91622fe2a76176497404e46ced8a715d9d2b67a7446571cca3"),
    "iana-LICENSE-2026f": (RAW + "eggert/tz/2026f/LICENSE",
                          "0613408568889f5739e5ae252b722a2659c02002839ad970a63dc5e9174b27cf"),
    SDK: ("https://pkgs.dev.azure.com/dnceng/public/_packaging/dotnet-public/nuget/v3/flat2/"
          "microsoft.web.webview2/1.0.3650.58/" + SDK,
          "911a472128c82ac8baa0c486c23342cc9dd6e7dc50d754e676726642ca065c60"),
}


def cargo_env():
    return {**os.environ, "CARGO_HOME": str(TAURI / "target/cargo-home"),
            "CARGO_TARGET_DIR": str(TAURI / "target")}


def windows_crates(manifest):
    output = subprocess.check_output(["cargo", "tree", "--manifest-path", manifest, "--offline",
                                      "--locked", "--target", TARGET, "-e", "normal,build",
                                      "--features", "custom-protocol", "--prefix", "none", "--format", "{p}"],
                                     env=cargo_env(), encoding="utf-8")
    return set(re.findall(r"^(\S+) v([^\s]+)", output, re.M))


def choose(name, version, digest, expression, active):
    # Cargo also accepts the historical slash spelling for alternative grants.
    normalized = re.sub(r"\s*/\s*", " OR ", expression)
    selected = select_license(normalized)
    if selected:
        return selected, False
    if expression == "MPL-2.0" and MPL.get((name, version)) == digest:
        return expression, True
    # These are locked for non-Windows targets only. If they enter the Windows
    # graph they must pass the same strict policy as every shipped dependency.
    if not active and (name, version, expression, digest) in {
        ("libloading", "0.7.4", "ISC", "b67380fd3b2fbe7527a606e18729d21c6f3951633d0500574c4dc22d2d638b9f"),
        ("target-lexicon", "0.12.16", "Apache-2.0 WITH LLVM-exception",
         "61c41af27dd6d1e27b1b16b489db798443478cef1f06a660c96db617ba5de3b1"),
    }:
        return expression, False
    raise ValueError(f"{name} {version}: 无可接受的授权分支 ({expression})")


def archive_notices(archive, prefix, selected):
    blocks = []
    for member in archive.getmembers():
        rel = member.name.removeprefix(prefix)
        if not member.isfile() or "/" in rel or not re.match(
                r"^(licen[cs]e|copying|notice|copyright)(?:$|[_.-])", rel, re.I):
            continue
        if any(tag in rel.upper() and tag not in selected.upper()
               for tag in ("MIT", "APACHE", "BSD", "GPL", "LLVM", "UNICODE", "UNLICENSE")):
            continue
        blocks.append(archive.extractfile(member).read().decode("utf-8-sig"))
    return blocks


def cargo_audit(lockfile, *, notices=None):
    packages = tomllib.loads(lockfile.read_text("utf-8"))["package"]
    manifest = lockfile.with_name("Cargo.toml")
    local = tomllib.loads(manifest.read_text("utf-8"))["package"]
    active = windows_crates(manifest)
    caches = list((Path(cargo_env()["CARGO_HOME"]) / "registry/cache").glob("*"))
    components, exceptions, errors = [], [], []
    documents = {}  # Group identical upstream texts without losing their list of owners.
    mpl_text = None
    for pkg in packages:
        name, version = pkg["name"], pkg["version"]
        label = f"{name} {version}"
        if "source" not in pkg and (name, version) == (local["name"], local["version"]):
            components.append(dict(name=name, version=version, scope="project", license=local["license"],
                                   selected_license=select_license(local["license"]), evidence="Cargo.toml"))
            continue
        try:
            if pkg.get("source") != INDEX:
                raise ValueError("未核实的 Cargo 来源")
            digest = pkg["checksum"]
            prefix = f"{name}-{version}/"
            filename = prefix[:-1] + ".crate"
            archive_path = next((c / filename for c in caches if (c / filename).is_file()), None)
            if archive_path is None:
                raise ValueError("缺少锁定的 .crate，请先使用项目 Cargo 缓存运行 cargo fetch --locked")
            with archive_path.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                    raise ValueError("Cargo.lock SHA-256 不匹配")
            with tarfile.open(archive_path) as archive:
                def read(rel):
                    return archive.extractfile(prefix + rel).read()

                meta = tomllib.loads(read("Cargo.toml").decode("utf-8"))["package"]
                if (meta["name"], meta["version"]) != (name, version):
                    raise ValueError("crate 身份与 Cargo.lock 不符")
                expression = meta["license"]
                in_build = (name, version) in active
                selected, exception = choose(name, version, digest, expression, in_build)
                item = dict(name=name, version=version, license=expression, selected_license=selected,
                            scope="windows-build" if in_build else "other-target", sha256=digest,
                            evidence=f"https://static.crates.io/crates/{name}/{filename}")
                components.append(item)
                if exception:
                    exceptions.append(dict(path=label, version=version, sha256=digest, exception=expression))
                if name == "jiff-tzdb":
                    zone = sha(read("concatenated-zoneinfo.dat"))
                    if (TZDB.get(version) != digest or zone != ZONEINFO
                            or b'"2026f"' not in read("tzname.rs").splitlines()[0]):
                        raise ValueError("未审核的 IANA 时区数据")
                    exceptions.append(dict(path=label + "/concatenated-zoneinfo.dat", version="2026f",
                                           sha256=zone, crate_sha256=digest, exception="IANA public domain"))
                if name == "webview2-com-sys" and in_build:
                    if version != "0.38.2" or sha(read("x64/WebView2LoaderStatic.lib")) != LOADER:
                        raise ValueError("WebView2LoaderStatic.lib 版本或摘要不匹配")
                    components.append(dict(name="WebView2LoaderStatic", version="1.0.3650.58", license="BSD-3-Clause",
                                           selected_license="BSD-3-Clause", sha256=LOADER, scope="runtime",
                                           evidence=item["evidence"] + "#x64/WebView2LoaderStatic.lib"))
                if notices is None or not in_build:
                    continue
                header = f"{label} | {expression} | selected: {selected}\n{item['evidence']} SHA-256 {digest}"
                texts = archive_notices(archive, prefix, selected)
                if name == "cssparser":
                    mpl_text = read("LICENSE").decode()
                if not texts:
                    if name == "selectors" and mpl_text and exception:
                        texts = [read("lib.rs").decode().split("*/", 1)[0] + "*/\n" + mpl_text]
                    elif name.startswith("unic-"):
                        texts = [read("src/lib.rs").decode().splitlines()[0] + "\n" +
                                 fetch("unic-MIT", *NOTICE_PINS["unic-MIT"]).read_text("utf-8")]
                    elif name in {"webview2-com", "webview2-com-sys", "webview2-com-macros"}:
                        texts = [fetch("webview2-MIT", *NOTICE_PINS["webview2-MIT"]).read_text("utf-8")]
                    else:
                        raise ValueError("缺少实际使用的 crate 的许可证正文")
                for body in texts:
                    documents.setdefault(body, []).append(header)
        except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
            errors.append(f"{label}: {exc}")
    if notices is not None and not errors:
        notices.extend("\n".join(owners) + "\n" + body for body, owners in documents.items())
        with ZipFile(fetch(SDK, *NOTICE_PINS[SDK])) as sdk:
            if sha(sdk.read("build/native/x64/WebView2LoaderStatic.lib")) != LOADER:
                raise ValueError("SDK 与 crate 的 WebView2 静态库不一致")
            notices.append(f"WebView2LoaderStatic 1.0.3650.58 (x64), BSD-3-Clause, SHA-256 {LOADER}\n" +
                           "\n".join(sdk.read(n).decode() for n in ("LICENSE.txt", "NOTICE.txt")))
        notices.append("IANA time zone database 2026f\n" +
                       fetch("iana-LICENSE-2026f", *NOTICE_PINS["iana-LICENSE-2026f"]).read_text("utf-8"))
        toolchain = subprocess.check_output(["rustc", "-vV"], encoding="utf-8")
        commit = re.search(r"^commit-hash: ([0-9a-f]{40})$", toolchain, re.M)[1]
        rust_mit = fetch("tauri-std-MIT", RAW + f"rust-lang/rust/{commit}/LICENSE-MIT",
                         "b71bd43a069ca0641a9ecfe585ca7b3c53b5cc1608f8b68321168698e28b5ea1")
        notices.append("Rust standard library, selected MIT\n" + toolchain + rust_mit.read_text("utf-8"))
    return dict(lock_sha256=sha(lockfile.read_bytes()), packages=len(packages), components=components,
                scopes=dict(Counter(c["scope"] for c in components)), exceptions=exceptions, errors=errors)
