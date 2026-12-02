# 系统架构

报销台 v1.0.0 由 Tauri 2 原生窗口、React 19 / TypeScript 前端和本地 FastAPI 引擎组成。桌面端通过 WebView2 渲染，通过 Tauri IPC 调用窗口、系统文件对话框和托盘功能，通过回环 HTTP 访问账本。手机通过配对后的 HTTP(S) 请求访问同一引擎。

## 文件与职责

| 位置 | 职责 |
| --- | --- |
| [src-tauri/src/lib.rs](../src-tauri/src/lib.rs)、[main.rs](../src-tauri/src/main.rs) | 桌面入口、单实例、托盘、窗口事件与 IPC 注册 |
| [sidecar.rs](../src-tauri/src/sidecar.rs)、[paths.rs](../src-tauri/src/paths.rs) | 发现并启动 Python、校验工作区身份、管理进程生命周期与数据目录 |
| [icons.rs](../src-tauri/src/icons.rs)、[files.rs](../src-tauri/src/files.rs) | 原生图标与 DPI 适配、文件选择、拖放和导出授权 |
| [frontend/src/main.tsx](../frontend/src/main.tsx)、[desktop/bridge.ts](../frontend/src/desktop/bridge.ts) | 页面路由、输入事件与桌面桥接 |
| [Inbox.tsx](../frontend/src/Inbox.tsx)、[CaptureView.tsx](../frontend/src/CaptureView.tsx) | 桌面收件状态与手机发送、配对 |
| [useWorkspaceLayout.ts](../frontend/src/useWorkspaceLayout.ts)、[ui.tsx](../frontend/src/ui.tsx) | 工作区高度与滚动模式、共用界面组件及空态 |
| [frontend/src/theme](../frontend/src/theme)、[backend/infra/themes.py](../backend/infra/themes.py) | 主题色值、工作区外观、背景和图标资产 |
| [backend/core](../backend/core)、[backend/infra](../backend/infra)、[backend/api](../backend/api) | 解析与归集、SQLite 与文件存储、识别任务及 API 访问控制 |
| [desktop](../desktop)、[shortcuts](../shortcuts) | Windows 路径与旧版桌面入口、iPhone 快捷指令配置 |

## 工作区与进程

桌面壳按规范化的数据目录标识工作区，重复启动时聚焦原窗口。启动侧车后核对 `workspace_id` 与进程实例标识，桌面 API 请求携带两者。引擎由 Windows Job Object 管理，退出桌面程序时回收。关闭窗口进入托盘时，已开启的接收服务继续运行。

发布版携带 CPython 3.12.10 嵌入式运行时。数据目录依次取非空 `REIMBURSE_DATA`、可写的程序同级 `data`、用户目录 `%LOCALAPPDATA%\报销台\data`。卷需要支持持久 ACL 和硬链接。开发时可用 `REIMBURSE_DEV_BACKEND` 指向同工作区的回环服务。

## 原件、交易与收件

原件按 SHA-256 存储。SQLite 记录材料、交易、报销事项以及识别任务。相同上传 ID 重放时检查内容一致性。上传成功回执表示原件已入库，识别状态随后更新。导出时生成两列中文清单与按事项归类的附件；行程单事由写入独立副本。

`captures.origin` 是收件来源的持久判据。写入时由 `capture_file` 根据有效 `device_id` 记录 `device` 或 `local`。旧回执缺少独立来源证据，迁移按仍存在的设备关联回填，其余归为本机。清理已吊销设备只解除关联，保留来源。`GET /api/captures?origin=device` 在排序与限制条数前过滤，较新的本机导入不会挤出手机记录。[数据库迁移](../backend/infra/db.py) · [采集服务](../backend/infra/service.py)

桌面 `#inbox` 组合实际监听状态、保存的网络偏好、设备最近认证时间和收件列表。Tauri 通过 `desktop-window-visible` 发送隐藏与恢复事件，前端结合文档可见性判断。可见时约每 5 秒刷新，出现排队或运行中的识别任务时缩短到约 1.5 秒；不可见时取消定时器和在途请求，恢复或重新聚焦时立即刷新。手机 `/capture` 和显式 `#capture` 继续处理上传与配对。

## 测试与分发

v1.0.0 的测试规模为 **446 项 Python、7 项 Rust**。Python 覆盖解析、归集、导出、权限、迁移及桌面包验收。Rust 覆盖窗口图标、文件选择、路径和侧车身份。桌面截图使用合成账本和独立的 Chromium 配置目录，覆盖宽屏、矮窗及手机视口。[截图验收](qa/desktop-v1/capture.mjs)

普通 CI 运行前端类型检查与构建、Rust 测试、无需桌面发布包的 Python 测试及许可证审计。标签构建和手动构建另生成 NSIS 安装器与便携 ZIP，核对真实载荷，随后验证便携和安装资源目录布局的冷启动与进程清理。通过后生成下载校验清单并上传 Actions 工件。[工作流](../.github/workflows/release.yml) · [构建脚本](../scripts/build_desktop.py) · [许可证审计](../scripts/audit_licenses.py)

发布包附带第三方声明、文件摘要及运行库来源。审计对锁定的 CPython 官方二进制、Rust 传递组件和时区数据分别记录上游授权与精确摘要。源码验证与基于真实发布包的验收命令见[贡献指南](../CONTRIBUTING.md)。
