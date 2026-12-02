"""Pinned Windows release inputs and unmodified upstream licensing evidence."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
from tempfile import NamedTemporaryFile

from scripts.audit_licenses import ROOT, select_license

CACHE = ROOT / "build/exe-inputs"
PYTHON = "https://www.python.org/ftp/python/3.12.10/"
EMBED = "python-3.12.10-embed-amd64.zip"
FONT_BASE = "https://raw.githubusercontent.com/google/fonts/a85815a42757630ce188fdad368c2dfc444d4773/ofl/notosanssc/"
RUST_COMMIT = "0ef1bc386059596dada8fb65b50425aab2ea637a"
PINS = {
    "rust-LICENSE-MIT": (f"https://raw.githubusercontent.com/rust-lang/rust/{RUST_COMMIT}/LICENSE-MIT",
                         "b71bd43a069ca0641a9ecfe585ca7b3c53b5cc1608f8b68321168698e28b5ea1"),
    "openssl-LICENSE.txt": ("https://raw.githubusercontent.com/openssl/openssl/openssl-3.0.16/LICENSE.txt",
                            "7d5450cb2d142651b8afa315b5f238efc805dad827d91ba367d8516bc9d49e7a"),
    "sqlite-3.49.1-header.in": ("https://raw.githubusercontent.com/sqlite/sqlite/version-3.49.1/src/sqlite.h.in",
                                "710b230938f50fa787b75489360ec3740207c67a6aa717b03e07c4bcf2bf7a0e"),
    "zlib-LICENSE": ("https://raw.githubusercontent.com/madler/zlib/v1.3.1/LICENSE",
                     "845efc77857d485d91fb3e0b884aaa929368c717ae8186b66fe1ed2495753243"),
    EMBED: (PYTHON + EMBED, "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"),
    "embed.spdx.json": (PYTHON + EMBED + ".spdx.json", "efa53ba4f26e8a06410677ec6d010e97133a7a1ab38e0485f6936da2911879fa"),
    "Python-3.12.10.tar.xz": (PYTHON + "Python-3.12.10.tar.xz", "07ab697474595e06f06647417d3c7fa97ded07afc1a7e4454c5639919b46eaea"),
    "NotoSansSC.ttf": (FONT_BASE + "NotoSansSC%5Bwght%5D.ttf", "a3041811a78c361b1de50f953c805e0244951c21c5bd412f7232ef0d899af0da"),
    "OFL.txt": (FONT_BASE + "OFL.txt", "1c05c68c34f9708415aada51f17e1b0092d2cea709bf4a94cd38114f9e73d7d9"),
    "wit-LICENSE-APACHE": ("https://raw.githubusercontent.com/bytecodealliance/wit-bindgen/"
                           "f2393e6e98fa5f9236cac580db8a3fc9de6a4b70/LICENSE-APACHE",
                           "a60eea817514531668d7e00765731449fe14d059d3249e0bc93b36de45f759f2"),
}

# Record actual incorporated terms as well as the enclosing CPython license.
# Only these binaries of the pinned PSF archive may be shipped.
CPYTHON = "PSF-2.0 with historical BeOpen, CNRI and CWI notices in runtime/LICENSE.txt"
NATIVE_TERMS = dict.fromkeys((
    "pythonw.exe", "python3.dll", "_asyncio.pyd", "_ctypes.pyd", "_elementtree.pyd",
    "_hashlib.pyd", "_multiprocessing.pyd", "_overlapped.pyd", "_queue.pyd",
    "_socket.pyd", "_sqlite3.pyd", "_ssl.pyd", "_uuid.pyd", "_zoneinfo.pyd",
), CPYTHON)
NATIVE_TERMS.update({
    "vcruntime140.dll": "Microsoft Visual C++ Runtime, Microsoft Distributable Code",
    "python312.dll": CPYTHON + "; incorporated notices in Doc/license.rst, including Lucent dtoa, "
                     "BSD Mersenne Twister and sockets, MIT SipHash and HACL*, Zlib, CC0 BLAKE2",
    "select.pyd": CPYTHON + "; socket and kqueue BSD notices",
    "unicodedata.pyd": CPYTHON + "; Unicode Character Database terms",
    "pyexpat.pyd": CPYTHON + "; Expat MIT",
    "_decimal.pyd": CPYTHON + "; libmpdec BSD-2-Clause",
    "_sqlite3.pyd": CPYTHON + "; pysqlite Zlib (Gerhard Häring), linked to sqlite3.dll",
    "libcrypto-3.dll": "OpenSSL 3.0.16, Apache-2.0",
    "libssl-3.dll": "OpenSSL 3.0.16, Apache-2.0",
    "libffi-8.dll": "libffi 3.4.4, MIT",
    "sqlite3.dll": "SQLite 3.49.1, public domain dedication, https://www.sqlite.org/copyright.html",
})
MS_TERMS = ("; Microsoft-linked Windows binary: see Microsoft Distributable Code terms in runtime/LICENSE.txt "
            "and https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files")
PTH = b"python312.zip\n.\n../app\nsite-packages\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fetch(name, url, digest, algorithm="sha256"):
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / name
    if dest.is_file() and hashlib.new(algorithm, dest.read_bytes()).hexdigest() == digest:
        return dest
    with NamedTemporaryFile(dir=CACHE, delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        subprocess.run(["curl.exe", "--fail", "--silent", "--show-error", "--location",
                        "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                        "--retry-all-errors", "--max-time", "90", "-o", str(pending), url], check=True)
        if hashlib.new(algorithm, pending.read_bytes()).hexdigest() != digest:
            raise ValueError(f"上游 {algorithm} 校验失败: {name}")
        pending.replace(dest)
        return dest
    finally:
        pending.unlink(missing_ok=True)


def pinned(name):
    return fetch(name, *PINS[name])


def cpython_notices():
    with tarfile.open(pinned("Python-3.12.10.tar.xz")) as source:
        result = []
        for filename in ("Doc/license.rst", "Modules/expat/COPYING", "Modules/_hacl/Hacl_Hash_SHA2.c",
                         "Modules/_blake2/blake2module.c", "Modules/_blake2/impl/blake2.h",
                         "Modules/_sqlite/connection.c", "Lib/ctypes/macholib/README.ctypes"):
            body = source.extractfile("Python-3.12.10/" + filename).read().decode("utf-8")
            if filename.endswith((".c", ".h")):
                body = body[:body.index("*/") + 2]
            result.append(f"CPython 3.12.10 / {filename}\n{body}")
    for name in ("zlib-LICENSE", "openssl-LICENSE.txt", "sqlite-3.49.1-header.in"):
        body = pinned(name).read_text("utf-8")
        if name.endswith(".in"):
            body = body.split("************", 1)[0]
        result.append(f"{PINS[name][0]}\n{body}")
    return result


def crate_notice(component):
    name, version = component["name"], component["version"]
    filename = f"{name}-{version}.crate"
    url = f"https://static.crates.io/crates/{name}/{filename}"
    digest = next(h["content"] for h in component["hashes"] if h["alg"] == "SHA-256")
    expression, = [lic["expression"] for lic in component["licenses"]]
    selection = select_license(expression)
    if not selection:
        raise ValueError(f"{filename}: 无可分发的许可证 {expression}")
    blocks = []
    with tarfile.open(fetch(filename, url, digest)) as archive:
        if (name, version, selection) == ("wit-bindgen-rt", "0.39.0", "Apache-2.0"):
            blocks.append(pinned("wit-LICENSE-APACHE").read_text("utf-8"))
        if (name, version, selection) == ("r-efi", "5.2.0", "MIT"):
            authors = archive.extractfile("r-efi-5.2.0/AUTHORS").read().decode()
            blocks.append(authors[authors.index("AUTHORS-MIT:"):authors.index("AUTHORS-ASL:")]
                          + authors[authors.index("COPYRIGHT:"):])
        for member in archive.getmembers():
            path = PurePosixPath(member.name)
            if not member.isfile() or len(path.parts) > 3:
                continue
            if not re.match(r"^(licen[sc]e|copyright|notice|copying)(?:$|[-._])", path.name, re.I):
                continue
            # A multi-licensed crate can offer separate license documents.
            # Collect the selected grants and all shared copyright/notice files.
            label = path.name.upper()
            if any(key in label and key not in selection.upper() for key in ("MIT", "APACHE", "BSD", "GPL")):
                continue
            if "LLVM" in label and "LLVM" not in selection:
                continue
            blocks.append(f"{path.name}\n" + archive.extractfile(member).read().decode("utf-8-sig"))
    if not blocks:
        raise ValueError(f"{filename}: 缺少上游许可证正文")
    return f"{name} {version} | {expression} | selected: {selection}\n{url} SHA-256 {digest}\n" + "\n".join(blocks)


def rust_notices(sbom):
    components = [c for c in json.loads(sbom)["components"] if c["scope"] != "excluded"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(crate_notice, components))
