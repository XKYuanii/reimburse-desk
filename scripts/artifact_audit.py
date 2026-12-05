"""Verify every release file against the build receipt kept outside the package."""
from collections import Counter
from importlib import metadata, util as importlib_util
from io import BytesIO
import json
import marshal
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import sys
from zipfile import BadZipFile, ZipFile

from scripts.audit_licenses import Audit, COPYLEFT, FONT, GRANT, ROOT, SPDX, select_license
from scripts.release_inputs import EMBED, MS_TERMS, NATIVE_TERMS, PINS, PTH, sha

MANIFEST = "release-manifest.json"
RECEIPTS = ROOT / "build/exe-receipts"
GUI = "报销台.exe"
TAURI_GUI_TERMS = "Reimburse Tauri application; Rust and WebView2LoaderStatic grants in THIRD-PARTY-LICENSES.txt"
PE = {".exe", ".dll", ".pyd"}
# Review policy is independent of the packager's descriptions and receipts.
STRICT_RUNTIME = frozenset({
    "MIT", "Apache-2.0", "BSD", "BSD-2-Clause", "BSD-3-Clause", "0BSD", "BSD-0-Clause",
    "OFL", "OFL-1.0", "OFL-1.1", "PSF-2.0", "Zlib", "Unicode-3.0", "Unicode-DFS-2016",
})
PSF_ARCHIVE = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
CPYTHON_EXCEPTIONS = {
    "sqlite3.dll": ("SQLite Public Domain", "8daa45684bf6688fca28d956b2e8942f2fa98f656675ce68e6d61dd869848a7a"),
    "python312.dll": ("CC0-1.0 (BLAKE2); see incorporated notices", "9a0e3435aaa680d868150f87ab3e388ad2eebc22f87e036155c7b4eda8cd2120"),
    "vcruntime140.dll": ("Microsoft Distributable Code", "052ad6a20d375957e82aa6a3c441ea548d89be0981516ca7eb306e063d5027f4"),
}
CPYTHON_GRANTS = {
    "_asyncio.pyd": ("PSF-2.0", "c77de90cad749087a0c5dc5e19d78d24f6ef44e7e5ac19b8420cfc0cea62395d"),
    "_ctypes.pyd": ("PSF-2.0", "0e56107a891100535f2da79d85a5ae65ff1227b4765bd108f8593ac1a1110d81"),
    "_decimal.pyd": ("PSF-2.0 AND BSD-2-Clause", "aeacfead2befcc0768063a037bb64bd32109ae09cb144e5f571b04dd7965db9d"),
    "_elementtree.pyd": ("PSF-2.0", "5009a9a53c03ef8387443b5cf6ce08e5c3a79727466a0b931c5bbca915bf89ca"),
    "_hashlib.pyd": ("PSF-2.0", "03d233dbace599168eaffec823de6ed7beec8c2a4ebfe9b8a3d8e042a59af3ba"),
    "_multiprocessing.pyd": ("PSF-2.0", "2c636df7059cb0dd7e978dd735c7c5c8ddb09cf94754cf9e232296b96c5c545a"),
    "_overlapped.pyd": ("PSF-2.0", "662126ff80c3a1b4cedf74074029c12ae4743e6d3b37376e39ac70aacb7d4d3c"),
    "_queue.pyd": ("PSF-2.0", "48e76e0ad63f6932b4a77b5819f41c1e7595636ca8d9e824f0943a14b8bb5035"),
    "_socket.pyd": ("PSF-2.0", "3efa4636cf9e350856f6927d67a4c2564bf9bd2758a00bbf17d3aece5b60016d"),
    "_sqlite3.pyd": ("PSF-2.0 AND Zlib", "64b51df2805c58b023a875e8ae3be7ac7f61ef664f32ca6c90f6315da47ef0bc"),
    "_ssl.pyd": ("PSF-2.0", "0bc527d2dbc50009f43b2ed5d5982c4f63f4b647647ffa9eda612dcda80f6040"),
    "_uuid.pyd": ("PSF-2.0", "acce4f281d7ffb2dec0997527faf25b1df62ad7bd3032c568ddcf65c90edc867"),
    "_zoneinfo.pyd": ("PSF-2.0", "76f1439cda82ab6976df6ba505c4079444703f6d44d8b0259ce59c0ff4279fb4"),
    "libcrypto-3.dll": ("Apache-2.0", "ccfffddcd3defb8d899026298af9af43bc186130f8483d77e97c93233d5f27d7"),
    "libffi-8.dll": ("MIT", "eff52743773eb550fcc6ce3efc37c85724502233b6b002a35496d828bd7b280a"),
    "libssl-3.dll": ("Apache-2.0", "007142039f04d04e0ed607bda53de095e5bc6a8a10d26ecedde94ea7d2d7eefe"),
    "pyexpat.pyd": ("PSF-2.0 AND MIT", "d615e193d1affcdbfe504e90d3621cbdcff94bf72b79d899126534507fd6d27a"),
    "python3.dll": ("PSF-2.0", "fb975a606e7fbf74f64260e3f60c3490b4f74a183c0926fd6ed1ac4c52ac7b1c"),
    "pythonw.exe": ("PSF-2.0", "d72294fb338bc2fc8896d25a7395a4db466425427e1559e77185d5135a830681"),
    "select.pyd": ("PSF-2.0 AND BSD", "d4d7181b11db0bd22a6cd5cda6f8583d1f5c77615fd0a6ca33350619d6e0438a"),
    "unicodedata.pyd": ("PSF-2.0 AND Unicode-DFS-2016", "208ee1cd3cbad0828433ca7246b05be2b1ff5569983d27d296c0b38888585488"),
}
CORE_PYD = "pydantic_core/_pydantic_core.cp312-win_amd64.pyd"


def strictly_allowed(selected):
    return bool(selected) and all(term in STRICT_RUNTIME for term in selected.split(" AND "))

PRIVATE = re.compile(r"^(settings\.json|.*\.sqlite3?(?:-wal|-shm)?|.*\.(?:rar|db|key|pfx|p12|pem)|"
                     r"\.env(?:\..*)?|id_(?:rsa|ed25519)|credentials\.json)$", re.I)
PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
GPL_BINARY = re.compile(rb"GNU[ \t]+(?:(?:LESSER|LIBRARY|AFFERO)[ \t]+)?GENERAL PUBLIC LICENSE"
                        rb"[\x00\r\n \t]{1,100}Version[ \t]+[123]|SPDX-License-Identifier:[ \t]*"
                        rb"(?:GPL|LGPL|AGPL)-[123](?:\.\d+)?-(?:only|or-later)(?=[\0\r\n])", re.I)
GPL_TEXT = re.compile(r"(?:^|\n)[ \t#*/-]*(?:GNU\s+(?:(?:Lesser|Affero|Library)\s+)?General Public License"
                      r"|(?:A?GPL|LGPL)(?:[-v ]?\d+(?:\.\d+)*)?(?:-only|-or-later)?)[ \t*/\r]*(?:\n|$)"
                      r"|under the terms of the GNU (?:Lesser |Library |Affero )?General Public License", re.I)
LAYERS = ("runtime", "bundled binaries", "fonts", "frontend", "app", "notices")
REQUIRED = {GUI, "runtime/LICENSE.txt", "runtime/python312.zip", "runtime/python312._pth",
            "app/desktop/reimburse.ico", "app/desktop/app.py", "app/backend/main.py",
            "app/backend/infra/ocr/recognize.ps1", "app/shortcuts/capture_spec.json",
            "app/frontend/dist/index.html", "app/frontend/dist/third-party-licenses.txt",
            "THIRD-PARTY-LICENSES.txt", MANIFEST} | {"runtime/" + name for name in NATIVE_TERMS}


def layers(rel):
    if rel.startswith("runtime/"):
        yield "runtime"
    elif rel.startswith("app/frontend/"):
        yield "frontend"
    elif rel.startswith("app/"):
        yield "app"
    elif rel.startswith("fonts/"):
        yield "fonts"
    elif rel != GUI:
        yield "notices"
    if Path(rel).suffix.lower() in PE:
        yield "bundled binaries"


def compile_checked_pyc(source_bytes: bytes, dfile: str) -> bytes:
    return compile_checked_pyc_batch({"_": (dfile, source_bytes)})["_"]


def compile_checked_pyc_batch(items: dict[str, tuple[str, bytes]]) -> dict[str, bytes]:
    if not items:
        return {}
    worker = (
        "import marshal, struct, sys\n"
        "from importlib import util\n"
        "buf = sys.stdin.buffer\n"
        "out = sys.stdout.buffer\n"
        "n = struct.unpack('<I', buf.read(4))[0]\n"
        "for _ in range(n):\n"
        "    dlen, slen = struct.unpack('<II', buf.read(8))\n"
        "    dfile = sys.intern(buf.read(dlen).decode('utf-8'))\n"
        "    src = buf.read(slen)\n"
        "    norm = src.replace(b'\\r\\n', b'\\n').replace(b'\\r', b'\\n')\n"
        "    code = compile(norm, dfile, 'exec', dont_inherit=True, optimize=0)\n"
        "    pyc = util.MAGIC_NUMBER + b'\\x03\\x00\\x00\\x00' + util.source_hash(src) + marshal.dumps(code)\n"
        "    out.write(struct.pack('<I', len(pyc)))\n"
        "    out.write(pyc)\n"
    )
    keys = sorted(items)
    payload = bytearray(struct.pack("<I", len(keys)))
    for key in keys:
        dfile, src = items[key]
        db = dfile.encode("utf-8")
        payload.extend(struct.pack("<II", len(db), len(src)))
        payload.extend(db)
        payload.extend(src)
    env = {
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
    }
    res = subprocess.run(
        [sys.executable, "-B", "-I", "-c", worker],
        input=bytes(payload),
        capture_output=True,
        env=env,
        check=True,
    ).stdout
    pos = 0
    out_map: dict[str, bytes] = {}
    for key in keys:
        plen = struct.unpack_from("<I", res, pos)[0]
        pos += 4
        out_map[key] = res[pos:pos + plen]
        pos += plen
    return out_map


def _is_approved_pyc_rel(rel: str) -> bool:
    path = PurePosixPath(rel)
    return (
        rel.startswith(("app/", "runtime/site-packages/"))
        and len(path.parts) >= 3
        and path.parent.name == "__pycache__"
        and path.parts.count("__pycache__") == 1
        and bool(re.fullmatch(r"[A-Za-z0-9_]+\.cpython-312\.pyc", path.name))
    )


def inspect_content(rel, data):
    path = PurePosixPath(rel)
    suffix = path.suffix.lower()
    is_pyc = _is_approved_pyc_rel(rel)
    forbidden_dirs = {"data", "backups", "originals", "secrets", ".git", ".venv", "tests", "node_modules"}
    if not is_pyc:
        forbidden_dirs.add("__pycache__")
    if PRIVATE.fullmatch(path.name) or any(s.lower() in forbidden_dirs for s in path.parts) or PRIVATE_KEY.search(data):
        return "私有数据、密钥或开发文件"
    if is_pyc and (len(data) < 16 or data[:4] != importlib_util.MAGIC_NUMBER or data[4:8] != b"\x03\x00\x00\x00"):
        return "未授权或非确定性字节码文件"
    if data.startswith((b"SQLite format 3\x00", b"Rar!\x1a\x07")):
        return "私有数据库或压缩包"
    if (data.startswith((b"OTTO", b"wOFF", b"wOF2", b"ttcf")) or
            data.startswith(b"\x00\x01\x00\x00") and b"cmap" in data[:512]) and suffix not in FONT:
        return "未登记的内嵌字体"
    if suffix in PE or data.startswith(b"MZ"):
        if suffix not in PE or not data.startswith(b"MZ"):
            return "PE 扩展名与内容不符"
        start = struct.unpack_from("<I", data, 60)[0]
        if data[start:start + 4] != b"PE\0\0" or struct.unpack_from("<H", data, start + 4)[0] != 0x8664:
            return "需要 x64 PE 文件"
        if path.name in (GUI, "pythonw.exe") and struct.unpack_from("<H", data, start + 24 + 68)[0] != 2:
            return "启动器必须使用 Windows GUI 子系统"
    # Inspect text independent of filename, including UTF-16 Windows scripts.
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        body = data.decode("utf-16")
    elif b"\0" not in data[:1024]:
        body = data.decode("utf-8-sig", errors="replace")
    else:
        if GPL_BINARY.search(data) or (b"G\0N\0U\0" in data and GPL_BINARY.search(data.replace(b"\0", b""))):
            return "二进制含 GPL/AGPL/LGPL 授权正文"
        return None
    if GPL_TEXT.search(body) or GRANT.search(body):
        return "含 GPL/AGPL/LGPL 授权正文"
    if re.search(r"data:(?:font/[^;,]+|application/(?:x-font-[^;,]+|font-woff));base64,", body, re.I):
        return "无法验证的内嵌字体"
    if any(not select_license(expr.strip()) for expr in SPDX.findall(body)):
        return "源文件 SPDX 未通过白名单"
    return None


def redirected(path):
    attrs = path.lstat()
    return stat.S_ISLNK(attrs.st_mode) or bool(getattr(attrs, "st_file_attributes", 0)
                                               & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def recorded_files(folder):
    manifest = folder / MANIFEST
    if not manifest.is_file() or redirected(manifest):
        return None
    raw = manifest.read_bytes()
    digest = sha(raw)
    receipt = RECEIPTS / (digest + ".sha256")
    if receipt.is_file() and receipt.read_text("ascii").strip() == digest:
        return json.loads(raw)["files"]
    return None


def cpython_input_exceptions():
    from scripts.release_inputs import CACHE
    archive = CACHE / EMBED
    if sha(archive.read_bytes()) != PINS[EMBED][1]:
        raise ValueError("CPython 3.12.10 嵌入包摘要不匹配")
    result = []
    with ZipFile(archive) as upstream:
        for name, (reason, digest) in CPYTHON_EXCEPTIONS.items():
            if sha(upstream.read(name)) != digest:
                raise ValueError(f"{name}: CPython 例外摘要不匹配")
            result.append(dict(path="runtime/" + name, version="3.12.10", sha256=digest, exception=reason))
    return result


def check_exceptions(report, exceptions, acknowledged):
    for item in exceptions:
        problem = f"{item['path']}: 超出严格白名单 ({item['exception']})"
        report["strict"]["errors"].append(problem)
        report["whitelist_exceptions"].append(item)
        if acknowledged:
            report["acknowledged_exceptions"].append(item)
        else:
            report["errors"].append(problem)
    report["ok"] = not report["errors"]
    report["strict"]["ok"] = not report["strict"]["errors"]


def audit_artifact(folder, *, expected=None, allow_cpython_runtime_exceptions=False,
                   allow_desktop_runtime_exceptions=False, cargo_lock=None):
    counts = Counter()
    errors, bad_layers, binaries, seen = [], set(), [], set()
    members = 0
    exceptions = []
    pins = json.loads((ROOT / "scripts/exe-wheels.json").read_bytes())
    audit = Audit()
    cargo = None
    pyc_to_verify: dict[str, tuple[str, bytes, bytes]] = {}

    def fail(rel, why):
        errors.append(f"{rel}: {why}")
        bad_layers.update(layers(rel))

    folder = Path(folder).absolute()
    try:
        if not folder.is_dir() or redirected(folder):
            raise ValueError("需要普通发布目录")
        if expected is None:
            expected = recorded_files(folder)
            if expected is None:
                fail(MANIFEST, "缺少经本构建机确认的清单或清单已变更")
                expected = {}
        desktop = expected.get(GUI, {}).get("license") == TAURI_GUI_TERMS
        if desktop or cargo_lock is not None:
            from scripts.cargo_licenses import cargo_audit, TAURI
            cargo = cargo_audit(cargo_lock or TAURI / "Cargo.lock")
            manifest = json.loads((folder / MANIFEST).read_bytes())
            if desktop and (manifest.get("cargo_lock_sha256") != cargo["lock_sha256"]
                            or manifest.get("frontend_lock_sha256") != sha((ROOT / "frontend/package-lock.json").read_bytes())):
                fail(MANIFEST, "桌面依赖锁文件与构建回执不匹配")
            for problem in cargo["errors"]:
                fail(GUI, problem)
        dirs_expected = {p.as_posix() for rel in expected for p in PurePosixPath(rel).parents}
        for base, dirs, names in os.walk(folder, onerror=lambda exc: fail(str(exc.filename), str(exc))):
            directory = Path(base)
            for name in dirs[:]:
                child = directory / name
                rel = child.relative_to(folder).as_posix()
                if name.lower() in {"data", "portable.flag"} or rel not in dirs_expected or redirected(child):
                    fail(rel, "禁止私有目录、重定向目录或清单外目录")
                    dirs.remove(name)
            for name in names:
                path = directory / name
                rel = path.relative_to(folder).as_posix()
                seen.add(rel)
                counts.update(layers(rel))
                if name.lower() == "portable.flag" or PRIVATE.fullmatch(name):
                    fail(rel, "私有文件或便携标记禁止分发")
                    continue
                if redirected(path) or not path.is_file():
                    fail(rel, "禁止链接或特殊文件")
                    continue
                data = path.read_bytes()
                digest = sha(data)
                info = expected.get(rel, {})
                if rel != MANIFEST and info.get("sha256") != digest:
                    fail(rel, "文件未登记或 SHA-256 不符")
                try:
                    if why := inspect_content(rel, data):
                        fail(rel, why)
                except (ValueError, struct.error):
                    fail(rel, "无效文件格式")
                if path.suffix.lower() == ".pyc":
                    if not _is_approved_pyc_rel(rel):
                        fail(rel, "禁止分发未归档到标准缓存目录的字节码文件")
                    else:
                        stem = path.name.removesuffix(".cpython-312.pyc")
                        sibling_rel = (PurePosixPath(rel).parent.parent / (stem + ".py")).as_posix()
                        sibling_path = folder / sibling_rel
                        dfile = (
                            sibling_rel.removeprefix("app/")
                            if sibling_rel.startswith("app/")
                            else sibling_rel.removeprefix("runtime/site-packages/")
                        )
                        if sibling_rel not in expected or not sibling_path.is_file():
                            fail(rel, "字节码缺少已审同源 .py")
                        else:
                            pyc_to_verify[rel] = (dfile, sibling_path.read_bytes(), data)
                if path.suffix.lower() in PE:
                    binary = dict(path=rel, sha256=digest, source=info.get("source"), license=info.get("license"))
                    binaries.append(binary)
                    if not (info.get("source") and info.get("license")):
                        fail(rel, "缺少二进制来源与实际授权")
                    elif COPYLEFT.search(info["license"]):
                        fail(rel, "禁止的二进制许可证")
                    if path.parent == folder / "runtime":
                        if (name not in NATIVE_TERMS or info.get("license") != NATIVE_TERMS[name] + MS_TERMS
                                or info.get("source") != PSF_ARCHIVE + "#" + name):
                            fail(rel, "未匹配本版本 CPython 二进制白名单及上游条款")
                        elif name in CPYTHON_EXCEPTIONS:
                            reason, pin = CPYTHON_EXCEPTIONS[name]
                            if digest != pin or info.get("sha256") != pin:
                                fail(rel, "CPython 运行库例外 SHA-256 未匹配")
                            else:
                                exceptions.append({**binary, "version": "3.12.10", "exception": reason})
                        else:
                            selected, pin = CPYTHON_GRANTS.get(name, (None, None))
                            if digest != pin or not strictly_allowed(selected):
                                fail(rel, "未知、未锁定或白名单外的 CPython 原生组件")
                            binary["selected_license"] = selected
                    elif rel == "runtime/site-packages/" + CORE_PYD:
                        if (digest != "4e5d4f530f6b453112b1d27186c94710c275d19cf765c1f212d9285d032ed2a4" or
                                info.get("source") != pins["pydantic-core"]["url"] + "#" + CORE_PYD):
                            fail(rel, "pydantic-core 扩展与已审核 wheel 不符")
                    elif rel == GUI and desktop:
                        pe = int.from_bytes(data[60:64], "little")
                        optional = pe + 24
                        if (not info["source"].startswith("src-tauri/Cargo.toml; ") or
                                data[optional:optional+2] != b"\x0b\x02" or
                                any(data[optional+224:optional+232])):
                            fail(rel, "需要原生 x64 Tauri 启动器")
                    elif (rel != GUI or info.get("license") != "Reimburse application; system .NET Framework"
                          or not (info.get("source") or "").startswith("desktop/launcher/Launcher.cs + Framework64 csc.exe;")):
                        fail(rel, "未知原生组件")
                if path.suffix.lower() in FONT:
                    audit.asset(rel, path, path, "runtime")
                    if not rel.startswith("fonts/") or not (path.parent / "OFL.txt").is_file():
                        fail(rel, "缺少随字体分发的 OFL 授权")
                if rel == "runtime/python312._pth" and data != PTH:
                    fail(rel, "隔离搜索路径不匹配")
                if rel == "runtime/python312.zip":
                    # Only decompress the previously authenticated PSF archive.
                    if digest != "fb131c0ef7e35cc5250a74c8cd18744bf4115fb8163710711f3758d7df3d1f88":
                        fail(rel, "标准库与已审核的官方 PSF 存档不符")
                    elif info.get("sha256") == digest:
                        with ZipFile(BytesIO(data)) as stdlib:
                            for item in stdlib.infolist():
                                members += 1
                                if why := inspect_content(item.filename, stdlib.read(item)):
                                    fail(rel + "!" + item.filename, why)
                elif data.startswith(b"PK\x03\x04") and rel != GUI:
                    fail(rel, "未批准的嵌套存档")
        if pyc_to_verify:
            expected_pycs = compile_checked_pyc_batch({
                rel: (dfile, src_bytes) for rel, (dfile, src_bytes, _) in pyc_to_verify.items()
            })
            for rel, (_, _, actual_pyc) in pyc_to_verify.items():
                if actual_pyc != expected_pycs.get(rel):
                    fail(rel, "字节码正文与已审同源 .py 确定性重编结果不一致")
        required = REQUIRED | ({"fonts/NotoSansSC.ttf", "fonts/OFL.txt", "app/backend/sidecar.py",
                                "app/frontend/dist/appearance.js"} if desktop else set())
        for missing in sorted((set(expected) | required) - seen):
            fail(missing, "缺少发布文件")
        # Parse wheel grants, historical data notices and nested CycloneDX
        # directly from the release only after its RECORDs are authenticated.
        if not errors:
            dists = list(metadata.distributions(path=[str(folder / "runtime/site-packages")]))
            from packaging.utils import canonicalize_name
            if {canonicalize_name(d.metadata["Name"]): d.version for d in dists} != {
                    name: pin["version"] for name, pin in pins.items()}:
                fail("runtime/site-packages", "wheel 闭包与发布锁不符")
            for dist in dists:
                audit.distribution(dist, "runtime")
            audit.frontend(json.loads((ROOT / "frontend/package-lock.json").read_bytes()))
            for item in audit.components:
                if item["scope"] == "runtime" and not strictly_allowed(item["selected_license"]):
                    fail(item["evidence"], f"{item['name']} 未通过严格运行时白名单")
        for problem in audit.errors:
            fail("fonts/" if problem.startswith("fonts/") else "runtime/site-packages", problem)
    except (OSError, ValueError, KeyError, TypeError, BadZipFile, subprocess.SubprocessError) as exc:
        errors.append(f"artifact: {exc}")
        bad_layers.update(LAYERS)
    exceptions.sort(key=lambda item: item["path"])
    allow_python = allow_cpython_runtime_exceptions or allow_desktop_runtime_exceptions
    if exceptions and not allow_python:
        bad_layers.update(("runtime", "bundled binaries"))
    report = {"ok": not errors, "files": len(seen), "stdlib_members": members,
            "strict": {"errors": list(errors)}, "whitelist_exceptions": [], "acknowledged_exceptions": [],
            "layers": {layer: {"files": counts[layer], "ok": layer not in bad_layers} for layer in LAYERS},
            "binaries": sorted(binaries, key=lambda x: x["path"]), "components": audit.components,
            "allowed_data": audit.allowed_data, "errors": errors}
    check_exceptions(report, exceptions, allow_python)
    if cargo:
        report["cargo"] = cargo
        check_exceptions(report, cargo["exceptions"], allow_desktop_runtime_exceptions)
        report["layers"]["Cargo.lock"] = dict(files=cargo["packages"], ok=not cargo["errors"] and
                                              (not cargo["exceptions"] or allow_desktop_runtime_exceptions))
    return report
