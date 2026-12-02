"""Audit Python, the locked frontend and optionally a desktop Cargo.lock or release."""
import argparse
import ast
from collections import Counter, deque
from importlib import metadata
import json
from pathlib import Path
import re
import sys
import subprocess
import tomllib

# packaging is already installed with pytest. This script is a development tool.
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
PYPDF_DATA = {
    "pypdf/_codecs/core_font_metrics.py": ("Core 14 AFM Files - ReadMe", "Adobe Core 14 AFM"),
    "pypdf/_codecs/symbol.py": ("products supporting the", "Unicode historical mapping"),
    "pypdf/_codecs/zapfding.py": ("products supporting the", "Unicode historical mapping"),
}
ALLOWED = {"MIT", "Apache-2.0", "BSD", "BSD-2-Clause", "BSD-3-Clause", "BSD-0-Clause", "0BSD",
           "OFL", "OFL-1.0", "OFL-1.1", "PSF-2.0", "Zlib", "Unicode-3.0", "Unicode-DFS-2016"}
BANNED = {"pymupdf", "fitz", "easyofd", "pillow-heif", "reportlab"}
COPYLEFT = re.compile(r"\b(?:[AL]?GPL(?:v?\d)?|GNU\s+(?:(?:Affero|Lesser|Library)\s+)?General Public License)\b", re.I)
FONT = {".otf", ".ttf", ".ttc", ".woff", ".woff2", ".pfb"}
NOTICE_NAME = re.compile(r"^(licen[cs]e|copying|notice)(?:$|[._-])", re.I)
NATIVE = {".dll", ".pyd", ".so", ".dylib"}
CLASSIFIERS = {"MIT License": "MIT", "BSD License": "BSD", "Apache Software License": "Apache-2.0",
               "Python Software Foundation License": "PSF-2.0", "SIL Open Font License 1.1 (OFL 1.1)": "OFL-1.1"}
GRANT = re.compile(r"^(?:\s*#\s*)?\s*(?:GNU\s+(?:(?:Affero|Lesser|Library)\s+)?General Public License\b"
                   r"|(?:licensed|distributed|released)\s+under[^\n]{0,100}(?:\b[AL]?GPL\b|General Public License))", re.I | re.M)
SPDX = re.compile(r"^\s*(?:[#/*]+\s*)?SPDX-License-Identifier:\s*([^\r\n*]+)", re.I | re.M)


def select_license(expression, *, allow_other=False):
    """Return a complete permissible selection, consuming even unselected OR branches."""
    tokens = re.findall(r"\(|\)|[^\s()]+", expression)
    index = 0

    def factor():
        nonlocal index
        token = tokens[index]
        index += 1
        if token == "(":
            choice = alternatives()
            if tokens[index] != ")":
                raise ValueError()
            index += 1
            return choice
        if token in {"AND", "OR", "WITH"} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:-]*", token):
            raise ValueError()
        if tokens[index:index + 1] == ["WITH"]:
            exception = tokens[index + 1]
            if exception in {"AND", "OR", "WITH"} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", exception):
                raise ValueError()
            index += 2
            token += " WITH " + exception
        return token if token in ALLOWED or (allow_other and not COPYLEFT.search(token)) else None

    def conjunction():
        nonlocal index
        choice = factor()
        while tokens[index:index + 1] == ["AND"]:
            index += 1
            right = factor()
            choice = f"{choice} AND {right}" if choice and right else None
        return choice

    def alternatives():
        nonlocal index
        choice = conjunction()
        while tokens[index:index + 1] == ["OR"]:
            index += 1
            right = conjunction()
            choice = choice or right
        return choice

    try:
        selected = alternatives()
        return selected if index == len(tokens) else None
    except (IndexError, ValueError):
        return None


def text_licenses(body):
    flat = " ".join(body.lower().split())
    signatures = {"MIT": ("permission is hereby granted, free of charge",),
                  "Apache-2.0": ("apache license version 2.0", "apache license, version 2.0"),
                  "BSD": ("redistribution and use in source and binary forms",),
                  "OFL-1.1": ("sil open font license",),
                  "PSF-2.0": ("python software foundation license version 2",),
                  "Unicode-3.0": ("unicode license v3",),
                  "Zlib": ("the origin of this software must not be misrepresented",)}
    return [name for name, patterns in signatures.items() if any(p in flat for p in patterns)]


class Audit:
    def __init__(self):
        self.components = []
        self.errors = []
        self.allowed_data = []

    def problem(self, name, reason):
        self.errors.append(f"{name}: {reason}")

    def component(self, name, version, scope, expression, evidence):
        selected = select_license(expression)
        if not selected and scope != "runtime":
            selected = select_license(expression, allow_other=True)
        self.components.append(dict(name=name, version=version, scope=scope, license=expression,
                                    selected_license=selected, evidence=evidence))
        if canonicalize_name(name.rsplit("/", 1)[-1]) in BANNED:
            self.problem(name, "禁止的组件")
        if not selected and COPYLEFT.search(expression):
            self.problem(name, f"未找到可选的合规授权分支 ({expression}) [{evidence}]")
        elif not selected:
            self.problem(name, f"缺少可接受的许可证 ({expression or 'unknown'}) [{evidence}]")

    def asset(self, owner, entry, path, scope):
        if entry.name.lower() == "darkgardenmk.pfb":
            self.problem(owner, f"禁止的字体 {entry}")
        elif entry.suffix.lower() in FONT:
            from fontTools.ttLib import TTFont
            try:
                with TTFont(path, lazy=True) as font:
                    notice = " ".join(r.toUnicode() for r in font["name"].names if r.nameID in (13, 14))
                    licenses = text_licenses(notice)
                    if not licenses or font["OS/2"].fsType & (2 | 256 | 512):
                        self.problem(owner, f"字体授权或嵌入权限未通过 {entry}")
                    self.component(str(entry), "", scope, " AND ".join(licenses), owner)
            except Exception:
                self.problem(owner, f"无法验证字体 {entry}")

    def sbom(self, owner, data, scope):
        if data.get("bomFormat") != "CycloneDX":
            self.problem(owner, "无法识别 SBOM")
            return
        pending = list(data["components"])
        while pending:
            item = pending.pop()
            pending.extend(item.get("components", []))
            licenses = [lic.get("expression") or lic.get("license", {}).get("id") or
                        lic.get("license", {}).get("name", "") for lic in item.get("licenses", [])]
            expression = " AND ".join(f"({x})" for x in licenses) if len(licenses) > 1 else "".join(licenses)
            self.component(owner + "/" + item["name"], item.get("version"), "build" if item.get("scope") == "excluded"
                           else scope, expression, "CycloneDX")

    def distribution(self, dist, scope):
        m = dist.metadata
        name = m["Name"]
        info = m.get("License-Expression") or m.get("License") or ""
        classifiers = [c.split(" :: ")[-1] for c in m.get_all("Classifier", []) if c.startswith("License :: ")]
        # A classifier has no AND/OR semantics. Only the explicit SPDX expression
        # can establish that a listed copyleft license is an alternative.
        explicit = m.get("License-Expression", "")
        alternative = bool(select_license(explicit) and COPYLEFT.search(explicit))
        for classifier in classifiers:
            if COPYLEFT.search(classifier):
                if not alternative:
                    self.problem(name, f"METADATA 包含禁止的许可证分类：{classifier}")
                continue
            if scope == "runtime" and classifier not in CLASSIFIERS and classifier != "OSI Approved":
                self.problem(name, f"许可证分类未匹配白名单：{classifier}")
        found = []
        evidence = []
        native = []
        if dist.files is None:
            self.problem(name, "缺少安装文件清单 RECORD")
        for entry in dist.files or ():
            path = Path(dist.locate_file(entry))
            label = str(entry).lower()
            if "sbom" in label and path.suffix == ".json":
                self.sbom(name, json.loads(path.read_bytes()), scope)
            if path.suffix.lower() in NATIVE:
                native.append(str(entry))
            self.asset(name, entry, path, scope)
            is_notice = NOTICE_NAME.match(entry.name)
            if is_notice and path.suffix.lower() not in {".py", ".pyc"}:
                body = path.read_text("utf-8", errors="replace")
                declared = SPDX.findall(body)
                if re.fullmatch(r"[A-Za-z0-9().+ -]{2,180}", body.strip()):
                    declared.append(body.strip())
                recognized = text_licenses(body)
                evidence.append(str(entry))
                if GRANT.search(body) or COPYLEFT.search(entry.name) or COPYLEFT.fullmatch(body.strip()):
                    self.problem(name, f"随包文件含禁止的授权 {entry}")
                if scope == "runtime" and re.search(r"^\s*(?:Mozilla Public License|Eclipse Public License|"
                                                    r"Common Development and Distribution License)\b", body, re.I | re.M):
                    self.problem(name, f"随包文件含白名单外的授权 {entry}")
                found.extend(recognized)
                for expression in declared:
                    self.component(name + "/" + entry.name, "", scope, expression.strip(), str(entry))
                if not (recognized or declared or select_license(body.strip())) and scope == "runtime":
                    self.problem(name, f"无法验证随包授权 {entry}")
            elif scope == "runtime" and path.suffix == ".py":
                body = path.read_text("utf-8", errors="replace")
                for expression in SPDX.findall(body):
                    self.component(name + "/" + str(entry), "", scope, expression.strip(), "source SPDX")
                if GRANT.search(body):
                    self.problem(name, f"内嵌代码含禁止的授权 {entry}")
                if name.lower() == "pypdf" and "/_codecs/" in entry.as_posix():
                    grants = text_licenses(body[:20000])
                    if grants:
                        self.component(str(entry), dist.version, scope, " AND ".join(grants), "embedded notice")
                approved = PYPDF_DATA.get(entry.as_posix()) if name.lower() == "pypdf" else None
                if approved:
                    marker, license_name = approved
                    if marker not in body or "gpl" in body.lower() or COPYLEFT.search(body):
                        self.problem(name, f"{entry}: 历史数据授权声明变更或含 GPL/AGPL/LGPL")
                    else:
                        self.allowed_data.append({"path": entry.as_posix(), "license": license_name})
                elif "Core 14 AFM Files - ReadMe" in body:
                    self.problem(name, f"{entry}: Adobe Core 14 AFM 自定义授权未列入白名单")
                elif "products supporting the" in body and "Unicode Standard" in body:
                    self.problem(name, f"{entry}: Unicode 旧映射表单独授权，未匹配白名单条款")
        if not info:
            info = " AND ".join(CLASSIFIERS.get(c, c) for c in classifiers)
        if "\n" in info:
            if GRANT.search(info):
                self.problem(name, "METADATA 许可证正文含禁止的授权")
            info = " AND ".join(text_licenses(info))
        self.component(name, dist.version, scope, info or " AND ".join(sorted(set(found))), "METADATA")
        self.components[-1].update(license_files=evidence, binaries=native)

    def python(self, project):
        installed = {canonicalize_name(d.metadata["Name"]): d for d in metadata.distributions()}
        pending = deque((Requirement(text), "") for text in project["dependencies"])
        runtime, walked = set(), set()
        while pending:
            req, parent_extra = pending.popleft()
            if req.marker and not req.marker.evaluate({"extra": parent_extra}):
                continue
            name = canonicalize_name(req.name)
            dist = installed.get(name)
            if dist is None or not req.specifier.contains(dist.version, prereleases=True):
                self.problem(name, f"缺少满足 {req} 的已安装运行时组件")
                continue
            runtime.add(name)
            for extra in {""} | req.extras:
                if (name, extra) not in walked:
                    walked.add((name, extra))
                    pending.extend((Requirement(s), extra) for s in dist.requires or ())
        for name, dist in sorted(installed.items()):
            if name != canonicalize_name(project["name"]):
                self.distribution(dist, "runtime" if name in runtime else "development")

    def frontend(self, lock):
        for location, package in lock["packages"].items():
            if location:
                name = package.get("name") or location.rsplit("node_modules/", 1)[-1]
                self.component(name, package.get("version"), "build" if package.get("dev") else "runtime",
                               package.get("license", ""), location)
                if name == "@tauri-apps/api" and package.get("license") == "Apache-2.0 OR MIT":
                    self.components[-1]["selected_license"] = "MIT"

    def sources(self, directory):
        for path in directory.rglob("*"):
            self.asset(directory.name, path, path, "runtime")
            if path.suffix != ".py":
                continue
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    names = [x.name for x in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                elif (isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))
                      and getattr(node.func, "id", getattr(node.func, "attr", "")) in {"__import__", "import_module"}
                      and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                    names = [node.args[0].value]
                else:
                    continue
                for name in names:
                    if canonicalize_name(name.split(".")[0]) in BANNED:
                        self.problem(str(path.relative_to(directory.parent)), f"禁止导入 {name} (line {node.lineno})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--artifact", type=Path, help="核验已构建的 Windows 发布目录")
    parser.add_argument("--cargo-lock", type=Path, help="核验 Cargo.lock 全部 crate 及桌面运行时输入")
    parser.add_argument("--allow-desktop-runtime-exceptions", action="store_true",
                        help="确认精确锁定的桌面上游例外")
    parser.add_argument("--allow-cpython-runtime-exceptions", action="store_true",
                        help="仅确认三个固定 SHA-256 的官方 CPython Windows 运行库例外")
    args = parser.parse_args()
    if __package__ in (None, ""):
        sys.path.insert(0, str(ROOT))
    if (args.allow_cpython_runtime_exceptions or args.allow_desktop_runtime_exceptions) and not (args.artifact or args.cargo_lock):
        parser.error("例外开关需要 --artifact 或 --cargo-lock")
    if args.artifact is not None:
        from scripts.artifact_audit import audit_artifact
        report = audit_artifact(args.artifact, cargo_lock=args.cargo_lock,
                                allow_cpython_runtime_exceptions=args.allow_cpython_runtime_exceptions,
                                allow_desktop_runtime_exceptions=args.allow_desktop_runtime_exceptions)
        if args.json:
            print(json.dumps(report, ensure_ascii=True, indent=2))
        else:
            for layer, status in report["layers"].items():
                print(layer, status["files"], "OK" if status["ok"] else "FAIL")
            print("Files:", report["files"], "stdlib members:", report["stdlib_members"])
            for item in report["binaries"]:
                print(item["path"], item["sha256"], item["license"], item["source"])
            for field in ("whitelist_exceptions", "acknowledged_exceptions"):
                print(field, len(report[field]))
                for item in report[field]:
                    print(" ", item["path"], item["exception"], item["sha256"])
            for problem in report["errors"]:
                print("FAIL", problem)
            print(f"{len(report['errors'])} violation(s)")
        return int(not report["ok"])
    audit = Audit()
    try:
        if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
            audit.problem("Python", "请使用本项目 .venv 的解释器")
        project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
        audit.python(project)
        audit.frontend(json.loads((ROOT / "frontend/package-lock.json").read_bytes()))
        for folder in ("src", "public", "dist"):
            for asset in (ROOT / "frontend" / folder).rglob("*"):
                audit.asset("frontend", asset.relative_to(ROOT), asset, "runtime")
        for src in ["backend", "desktop"]:
            audit.sources(ROOT / src)
    except (OSError, ValueError, KeyError, SyntaxError, TypeError) as exc:
        audit.problem("audit", str(exc))
    report = {"ok": not audit.errors, "counts": dict(Counter(c["scope"] for c in audit.components)),
              "components": audit.components, "allowed_data": audit.allowed_data, "errors": audit.errors}
    if args.cargo_lock:
        from scripts.artifact_audit import check_exceptions, cpython_input_exceptions
        from scripts.cargo_licenses import cargo_audit
        try:
            cargo = cargo_audit(args.cargo_lock.resolve())
            report["cargo"] = cargo
            report["counts"]["Cargo.lock"] = cargo["packages"]
            audit.errors.extend(cargo["errors"])
            python_exceptions = cpython_input_exceptions()
            report.update(strict={"errors": list(audit.errors)}, whitelist_exceptions=[], acknowledged_exceptions=[])
            check_exceptions(report, python_exceptions, args.allow_desktop_runtime_exceptions or args.allow_cpython_runtime_exceptions)
            check_exceptions(report, cargo["exceptions"], args.allow_desktop_runtime_exceptions)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            audit.problem("desktop", str(exc))
            report["ok"] = False
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        print("Audited:", report["counts"])
        for item in audit.allowed_data:
            print("ALLOW", item["path"], f"({item['license']})")
        for item in audit.components + report.get("cargo", {}).get("components", []):
            if " OR " in item["license"] and COPYLEFT.search(item["license"]) and item["selected_license"]:
                print("SELECT", item["name"], item["selected_license"], f"({item['license']})")
        if args.cargo_lock:
            print("acknowledged_exceptions", len(report.get("acknowledged_exceptions", [])))
            for item in report.get("acknowledged_exceptions", []):
                print(" ", item["path"], item["version"], item["exception"], item["sha256"])
        for problem in audit.errors:
            print("FAIL", problem)
        print(f"{len(audit.errors)} violation(s)")
    return int(bool(audit.errors))


if __name__ == "__main__":
    raise SystemExit(main())
