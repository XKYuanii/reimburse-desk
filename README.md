# 报销台 · reimburse-desk

[![License: MIT](https://img.shields.io/badge/License-MIT-175C4A)](LICENSE)
[![Platform: Windows 11 x64](https://img.shields.io/badge/Platform-Windows_11_x64-496278)](https://github.com/XKYuanii/reimburse-desk/releases)
[![Stack: Tauri 2 · React 19 · FastAPI](https://img.shields.io/badge/Stack-Tauri_2_·_React_19_·_FastAPI-555B60)](docs/ARCHITECTURE.md)
[![Dependencies: Zero GPL](https://img.shields.io/badge/Dependencies-Zero_GPL-175C4A)](scripts/audit_licenses.py)

**简体中文** · [English](#english)

**报销台（`reimburse-desk`）** 是一款面向 Windows 11 的本地优先报销整理与单据核对桌面应用。支持将电子发票（PDF / OFD / XML）、支付截图、订单详情与出行行程单统一归档，在同一窗口内完成原件比对、实付核对、事由加注与到账核销，并一键导出标准中文 Excel 报销清单及按事项归类的附件包。手机端可通过局域网浏览器或 iOS 快捷指令直接传图入库。

---

## 界面预览

| 浅色工作台 | 黑夜工作台 |
| --- | --- |
| ![浅色模式工作台：事项列表与原件同屏核对](docs/qa/desktop-v1/warm-craft-light.png) | ![黑夜模式工作台](docs/qa/desktop-v1/warm-craft-dark.png) |
| **手机收件** | **外观与主题** |
| ![桌面端手机收件页](docs/qa/desktop-v1/inbox-received.png) | ![外观与主题设置](docs/qa/desktop-v1/theme-settings.png) |

---

## 核心功能

- **多格式单据采集与本地识别**
  支持拖放文件/文件夹、`Ctrl+V` 剪贴板粘贴、ZIP 批量导入及手机端上传；覆盖 PDF、OFD、XML 电子发票与常见图片格式（PNG / JPEG / WebP / HEIC）。原件按 SHA-256 自动去重存储，默认使用本地解析与 Windows 原生 OCR，离线即可完整运行。
- **自动归集与同屏原件核对**
  按发票号码、订单号、金额与时间自动关联同一笔消费的多份材料，生成待确认归集建议。工作台双栏并排展示事项列表与高清原件预览，支持最多 4 份原件同屏平移、缩放与旋转比对；支持在「核对金额」弹窗中逐笔修正识别有误的实付、分摊或票面金额并锁定人工核对结果。
- **出行事由无损加注与到账核对**
  交通行程单支持录入中文出行事由并自动生成独立加注副本（保留原始文件不改动）。提交报销后，可通过「到账核对」按银行实际入账总额自动反推匹配的待核销事项组合。
- **标准报销包一键导出**
  导出包含两列标准中文 `报销清单.xlsx`（「项目」「申报金额」及底部「申报合计」，仅汇总已确认金额）与按事项及单据角色规范命名的附件目录/压缩包。支持 `Ctrl+K` 全局命令搜索与 `Ctrl+E` 快捷导出。
- **手机快传与 iOS 快捷指令直传**
  开启局域网接收后，手机浏览器可通过 6 位一次性配对码授权访问 `/capture` 随时传图与补录事由；iPhone 亦可通过「快捷指令」从系统分享菜单一键静默上传至电脑端「手机收件」。窗口最小化至系统托盘后停止前端轮询，后台持续收件，恢复窗口时立即刷新。
- **可选模型增强与严格隐私边界**
  默认仅监听本机回环地址（`127.0.0.1`），全部账本与原件保存在本地工作区。「视觉多模态识图」与「纯文本字段整理」默认关闭，用户可按需接入自有 HTTPS OpenAI 兼容接口（支持 `Chat Completions` 与 `Responses` 协议），并可按支付截图、商品详情、图片发票分别控制外发权限。详见 [安全策略](SECURITY.md)。
- **9 套双模式主题与无障碍对比度**
  内置 4 套固定通用办公主题（暖纸墨绿、经典钴蓝、雾蓝灰、石墨灰）、5 套扩展角色主题及自定义强调色取色器，全部支持浅色、黑夜、跟随系统与定时切换，并通过 WCAG 2.1 正文/主按钮/强调色 `>= 4.5:1` 自动化对比度校验。

---

## 下载安装与校验

前往 [GitHub Releases](https://github.com/XKYuanii/reimburse-desk/releases) 下载对应 Windows 11 x64 分发包及同版本的 `SHA256SUMS.txt`。两个分发包均已内置嵌入式 Python 3.12 运行时与可嵌入 OFL 中文字体，无需额外部署环境（系统需具备 Windows 11 自带的 Microsoft Edge WebView2 Runtime）。

| 分发包 | 体积 | 说明 |
| --- | ---: | --- |
| `reimburse-desk-1.0.0-win-x64-setup.exe` | 约 29.2 MB | 当前用户安装向导，自动创建开始菜单与桌面快捷方式，支持从 Windows 设置标准卸载 |
| `reimburse-desk-1.0.0-win-x64-portable.zip` | 约 29.5 MB | 免安装便携版，完整解压至任意可写 NTFS 目录后运行 `报销台.exe`，数据默认保存在同级 `data/` 目录 |

> 当程序目录不可写时，数据目录自动回退至 `%LOCALAPPDATA%\报销台\data`；也可通过环境变量 `REIMBURSE_DATA` 指定独立账本路径。

安装或解压前，可在下载目录打开 PowerShell 校验文件完整性：

```powershell
$file = 'reimburse-desk-1.0.0-win-x64-setup.exe'
$lines = Get-Content -LiteralPath SHA256SUMS.txt -Encoding utf8
$entry = @($lines | Where-Object { $_ -match ('^[0-9a-fA-F]{64}  ' + [regex]::Escape($file) + '$') })
if ($entry.Count -ne 1) { throw '校验清单缺少该文件或存在重复记录' }
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLowerInvariant() -ne $entry[0].Substring(0, 64).ToLowerInvariant()) {
  throw 'SHA-256 校验不匹配'
}
'SHA-256 校验通过'
```

---

## 手机快传与 iOS 快捷指令

1. 在电脑端打开 **「设置与关于 → 手机与网络」**，将监听模式切换为 **「局域网」** 并重启应用。
2. **手机网页端上传**：添加设备并生成 **6 位配对码**，用同一可信 Wi-Fi 下的手机浏览器打开页面显示的 `/capture` 地址，输入配对码即可完成长期授权。
3. **iPhone 快捷指令一键分享**：
   - 新建设备后，展开该设备下方的 **「快捷指令设备凭据 · 仅本次创建时可复制」** 复制长期 `Token`。
   - 在 iOS「快捷指令」中开启共享表单接收图片/文件/PDF，对输入项循环执行 **「获取 URL 内容」**：
     - 地址：`http://<电脑局域网IP>:8000/api/files?group_mode=auto`
     - 方法：`POST`，请求体选 **「表单」**，添加文件字段 `file`
     - 请求头部：`X-Device-Token: <复制的设备凭据>`
   - 如需离线队列与断点补传方案，请参考 [iPhone 采集指南](shortcuts/README.md) 与 [接口字段规范](shortcuts/capture_spec.json)。

---

## 技术架构与本地开发

报销台采用 **Tauri 2 原生桌面壳（Rust） + React 19 / TypeScript 前端 + 本地 FastAPI / SQLite 引擎（Python 3.12）** 架构。桌面端通过 Windows Job Object 绑定后端侧车生命周期，校验 `workspace_id` 与实例令牌防止跨账本串写。架构细节见 [系统架构说明](docs/ARCHITECTURE.md)。

### 环境准备（Windows x64 / PowerShell）

需安装 Python 3.12、Node.js 24（最低 22.18）、Rust 1.89+ 及 Visual Studio C++ 构建工具：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
npm --prefix frontend ci

# 准备开发独立工作区与校验固定的 OFL 字体
$env:REIMBURSE_DATA = Join-Path $PWD 'build/dev-workspace'
.\.venv\Scripts\python.exe -c "from scripts.release_inputs import pinned; pinned('NotoSansSC.ttf')"
$env:REIMBURSE_FONT = (Resolve-Path 'build/exe-inputs/NotoSansSC.ttf').Path
```

### 常用开发与构建命令

```powershell
# 启动 Tauri 桌面端联调
npm --prefix frontend run tauri -- dev

# 前端类型检查与生产构建
npm --prefix frontend run typecheck
npm --prefix frontend run build

# 运行 Rust 与常态 Python 回归测试
cargo test --locked --manifest-path src-tauri/Cargo.toml
.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_desktop_release.py

# 构建 Windows 安装包与便携版（可选传入自有授权图标）
.\.venv\Scripts\python.exe scripts/build_desktop.py
# .\.venv\Scripts\python.exe scripts/build_desktop.py --icon path\to\your-icon.png
```

---

## 开源许可与合规审计

本项目源代码采用 [MIT License](LICENSE) 授权。仓库内置三栈自动化许可证审计脚本（[audit_licenses.py](scripts/audit_licenses.py) 与 [cargo_licenses.py](scripts/cargo_licenses.py)），对 Python 运行时及 wheel、前端锁文件、Rust `Cargo.lock`、内置 OFL 字体及最终发布包文件逐项核验，严格排除任何 GPL / AGPL / LGPL 传染性依赖。完整第三方组件声明随附于发布包根目录的 `THIRD-PARTY-LICENSES.txt`。

[贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [桌面设计规范](docs/DESIGN.md) · [系统架构](docs/ARCHITECTURE.md) · [变更记录](CHANGELOG.md) · [iPhone 采集指南](shortcuts/README.md)

---

<a id="english"></a>

# reimburse-desk (报销台)

[简体中文](#报销台--reimburse-desk) · **English**

**reimburse-desk** is a local-first Windows 11 desktop workspace for organizing, verifying, and packaging expense reimbursements. Drop in electronic invoices (PDF / OFD / XML), payment screenshots, order details, and travel itineraries; verify high-resolution originals and paid amounts side by side; annotate travel reasons onto itinerary copies without modifying originals; reconcile bank payouts; and export a clean Chinese Excel summary sheet alongside neatly structured attachment folders.

---

## Key Features

- **Multi-Format Voucher Ingestion & Local OCR**
  Import materials via drag-and-drop, clipboard paste (`Ctrl+V`), ZIP archive import, or mobile upload. Supports PDF, OFD, and XML e-invoices as well as PNG, JPEG, WebP, and HEIC images. Originals are content-addressed and deduplicated by SHA-256, with built-in local parsing and Windows OCR working completely offline out of the box.
- **Automatic Bundling & Side-by-Side Verification**
  Automatically links invoices, payment records, and order details belonging to the same transaction by invoice number, order ID, amount, and timestamp. Inspect up to four originals side by side with synchronized pan, zoom, and rotation, and edit or confirm per-voucher paid, allocated, and invoice amounts inline when OCR needs manual correction.
- **Lossless Itinerary Annotation & Payout Reconciliation**
  Attach travel reasons to transport itineraries by generating annotated PDF copies while preserving raw originals untouched. After submission, use **Payout Reconciliation** to match an incoming bank transfer total against pending submitted expense items.
- **Standardized Reimbursement Package Export**
  One-click export produces a two-column Chinese `报销清单.xlsx` (`项目` / Item and `申报金额` / Claimed Amount, summing only verified amounts) together with attachments renamed and grouped by expense item and voucher role. Includes `Ctrl+K` global command palette and `Ctrl+E` quick export.
- **Mobile LAN Upload & iOS Shortcuts Integration**
  Enable LAN reception to pair a phone browser via a one-time 6-digit pairing code at `/capture`, or push receipts and screenshots straight from the iOS Share Sheet using a long-lived `X-Device-Token`. Frontend polling pauses automatically when the window hides to the system tray and refreshes immediately on restore.
- **Local-First Privacy & Optional AI Enhancement**
  Binds solely to `127.0.0.1` by default, keeping your SQLite ledger and originals strictly on disk. Optional **Multimodal Vision OCR** and **Text Field Structuring / Bundle Assist** are disabled by default and can connect to any user-supplied HTTPS OpenAI-compatible endpoint (`Chat Completions` or `Responses`) with granular per-voucher-type upload permissions. See [SECURITY.md](SECURITY.md).
- **9 Dual-Mode Themes & Verified Contrast**
  Ships with 4 fixed office presets (*Warm Craft*, *Classic Cobalt*, *Slate Mist*, *Graphite Gray*), 5 extended character presets, and a custom accent color picker—each supporting Light, Dark, System, and Scheduled modes and verified against WCAG 2.1 `>= 4.5:1` contrast assertions.

---

## Download & Verification

Download the Windows 11 x64 installer or portable archive along with `SHA256SUMS.txt` from [GitHub Releases](https://github.com/XKYuanii/reimburse-desk/releases). Both packages bundle an embedded CPython 3.12 runtime and an embeddable OFL Chinese font—no external Python installation is required (uses the built-in Windows 11 Microsoft Edge WebView2 Runtime).

| Package | Size | Description |
| --- | ---: | --- |
| `reimburse-desk-1.0.0-win-x64-setup.exe` | ~29.2 MB | Per-user NSIS installer with Start Menu / Desktop shortcuts and standard Windows uninstall support |
| `reimburse-desk-1.0.0-win-x64-portable.zip` | ~29.5 MB | Portable archive; extract to any writable NTFS folder and launch `报销台.exe` (stores workspace data in `./data` by default) |

> If the application directory is read-only, workspace data falls back to `%LOCALAPPDATA%\报销台\data`. Set `REIMBURSE_DATA` to use a custom workspace path.

Verify the SHA-256 checksum in PowerShell before installing or extracting:

```powershell
$file = 'reimburse-desk-1.0.0-win-x64-portable.zip'
$lines = Get-Content -LiteralPath SHA256SUMS.txt -Encoding utf8
$entry = @($lines | Where-Object { $_ -match ('^[0-9a-fA-F]{64}  ' + [regex]::Escape($file) + '$') })
if ($entry.Count -ne 1) { throw 'Missing or duplicate checksum entry' }
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLowerInvariant() -ne $entry[0].Substring(0, 64).ToLowerInvariant()) {
  throw 'SHA-256 mismatch'
}
'SHA-256 verified'
```

---

## Mobile Capture & iOS Shortcuts

1. Open **Settings & About → Phone & Network** on the desktop app, switch listen mode to **LAN (`0.0.0.0`)**, and restart the app.
2. **Mobile Browser**: Add a device to generate a **6-digit pairing code**, open `http://<PC-LAN-IP>:8000/capture` on your phone over the same trusted Wi-Fi, and enter the code once to authorize the browser.
3. **iOS Shortcuts (One-Tap Share Sheet)**:
   - Expand **Shortcut Device Token** right after creating a device and copy the long-lived token.
   - Create an iOS Shortcut accepting Images / Files / PDFs from the Share Sheet and send each item with **Get Contents of URL**:
     - URL: `http://<PC-LAN-IP>:8000/api/files?group_mode=auto`
     - Method: `POST`, Request Body: `Form` with file field `file`
     - Header: `X-Device-Token: <your-device-token>`
   - Extract `original_name` via *Get Dictionary Value* if you want clean filenames in an iOS notification. For offline queuing and retry workflows, see [shortcuts/README.md](shortcuts/README.md) and [shortcuts/capture_spec.json](shortcuts/capture_spec.json).

---

## Architecture & Development

Built with a **Tauri 2 native shell (Rust)**, **React 19 + TypeScript** frontend, and a local **FastAPI + SQLite** sidecar engine running on **Python 3.12**. The Tauri shell manages single-instance focus per workspace directory, binds the Python sidecar to a Windows Job Object for clean teardown, and verifies `workspace_id` and instance tokens on every IPC/HTTP boundary. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for details.

### Prerequisites (Windows x64 / PowerShell)

Requires Python 3.12, Node.js 24 (minimum 22.18), Rust 1.89+, and Visual Studio C++ Build Tools:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
npm --prefix frontend ci

# Set up an isolated dev workspace and fetch the SHA-256-pinned OFL font
$env:REIMBURSE_DATA = Join-Path $PWD 'build/dev-workspace'
.\.venv\Scripts\python.exe -c "from scripts.release_inputs import pinned; pinned('NotoSansSC.ttf')"
$env:REIMBURSE_FONT = (Resolve-Path 'build/exe-inputs/NotoSansSC.ttf').Path
```

### Development, Testing & Packaging

```powershell
# Launch Tauri desktop dev mode
npm --prefix frontend run tauri -- dev

# Frontend typecheck & production bundle
npm --prefix frontend run typecheck
npm --prefix frontend run build

# Rust & Python test suites
cargo test --locked --manifest-path src-tauri/Cargo.toml
.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_desktop_release.py

# Tri-stack permissive license audit
.\.venv\Scripts\python.exe scripts/audit_licenses.py

# Build Windows NSIS installer & portable zip (optional custom icon)
.\.venv\Scripts\python.exe scripts/build_desktop.py
# .\.venv\Scripts\python.exe scripts/build_desktop.py --icon path\to\your-icon.png
```

---

## License & Open-Source Compliance

Released under the [MIT License](LICENSE). Automated license auditing ([scripts/audit_licenses.py](scripts/audit_licenses.py) and [scripts/cargo_licenses.py](scripts/cargo_licenses.py)) verifies Python wheels and embedded runtime files, frontend lockfiles, Rust `Cargo.lock` crates, bundled OFL fonts, and final release artifacts—enforcing a strict **Zero-GPL / AGPL / LGPL** policy across the entire distribution. Full third-party notices are shipped in `THIRD-PARTY-LICENSES.txt` inside every release package.

[Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Design Spec](docs/DESIGN.md) · [Architecture](docs/ARCHITECTURE.md) · [Changelog](CHANGELOG.md) · [iOS Shortcuts Guide](shortcuts/README.md)
