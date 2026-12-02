# 贡献指南

问题反馈请注明版本、操作系统与复现步骤，使用合成数据展示问题。涉及凭据、越权或数据泄漏时请使用[私密报告渠道](SECURITY.md)。

## 开发环境

使用 Windows x64、Python 3.12、Node.js 24（最低 22.18）、Rust 1.89 或更高版本、Visual Studio C++ 构建工具与 Windows SDK。运行桌面窗口需要 Microsoft Edge WebView2 Runtime。以下命令使用 PowerShell，从仓库根目录执行。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
npm --prefix frontend ci
```

开发和测试使用独立的工作区。行程单中文加注需要允许嵌入的 OFL TrueType 字体。以下命令取构建清单中按 SHA-256 固定的 Noto Sans SC，保存在忽略的构建目录中。

```powershell
$env:REIMBURSE_DATA = Join-Path $PWD 'build/dev-workspace'
.\.venv\Scripts\python.exe -c "from scripts.release_inputs import pinned; pinned('NotoSansSC.ttf')"
$env:REIMBURSE_FONT = (Resolve-Path 'build/exe-inputs/NotoSansSC.ttf').Path
```

- **桌面联调**。运行 `npm --prefix frontend run tauri -- dev`。桌面壳启动前端开发服务器和本地侧车。
- **浏览器联调**。在上面设置过环境变量的终端运行 `.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers`。在另一终端运行 `npm --prefix frontend run dev`，打开 `http://127.0.0.1:5173`。
- **前端构建**。运行 `npm --prefix frontend run typecheck` 与 `npm --prefix frontend run build`。静态文件输出至 `frontend/dist`。

## 分层验证

按变更范围选用命令。CI 在普通分支上执行常态检查，只有标签或手动触发的工作流构建桌面分发包。

| 范围 | 命令与前提 |
| --- | --- |
| 主题与收件 | `.\.venv\Scripts\python.exe -m pytest -q tests/unit/test_themes.py tests/unit/test_capture.py`；其他模块选择对应测试文件 |
| 常态 Python 回归 | 前端构建及测试字体就绪后运行 `.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_desktop_release.py` |
| Rust | `cargo test --locked --manifest-path src-tauri/Cargo.toml` |
| 桌面截图 | 完成前端构建后运行 `node docs/qa/desktop-v1/capture.mjs`。脚本创建合成账本并清理临时目录，需要本机 Chrome 或通过 `UI_AUDIT_BROWSER` 指定 Chromium |
| 常态许可证审计 | `.\.venv\Scripts\python.exe scripts/audit_licenses.py`，审计项目虚拟环境、前端锁文件、源码与静态资源 |
| 桌面产物验收 | 使用与 [wheel 清单](scripts/exe-wheels.json) 一致的 Python 运行时依赖。按[发布工作流](.github/workflows/release.yml)执行构建与 `--artifact` 审计，双包及审计报告就绪后运行 `.\.venv\Scripts\python.exe -m pytest -q tests/integration/test_desktop_release.py` |

## 依赖与素材

直接及传递依赖、构建工具、字体和内嵌资源均须核对授权。禁止引入以 GPL、AGPL 或 LGPL 授权使用的组件。多许可证组件须有可独立选择的许可分支并记录实际采用的许可。已有的上游历史映射数据、运行库及桌面依赖例外按版本、文件与摘要审计，不能扩展到同名组件的其他版本。[审计规则](scripts/audit_licenses.py) · [桌面依赖审计](scripts/cargo_licenses.py)

提交图片与图标前确认再分发权。预览使用合成票据和原创或获授权素材，保留第三方许可。系统字体仅供本机显示，分发字体须有明确的嵌入和再分发许可。

## 界面与拉取请求

按钮用语应描述实际动作，例如「新建事项」「导出所选」。设置项按能力命名，例如「视觉多模态识图」和「纯文本字段整理」。保持现有导航、键盘操作、空态及中文字体回退一致。[设计规范](docs/DESIGN.md)

提交 PR 前请核对：

- [ ] 说明用户可观察到的变化、适用范围与验证命令。
- [ ] 按影响范围运行测试；UI 改动附相关页面截图，数据迁移覆盖旧记录。
- [ ] 仓库只包含可公开的源码、文档和合成样本；截图与日志已移除可识别细节。
- [ ] 依赖或素材变化附许可与来源，用户可见的变化同步到文档。
