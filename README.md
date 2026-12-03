# 报销台 · reimburse-desk

[![MIT License](https://img.shields.io/badge/License-MIT-175C4A)](LICENSE)
[![Windows 11 · Tauri 2](https://img.shields.io/badge/Windows_11-Tauri_2-496278)](docs/ARCHITECTURE.md)
[![v1.0.0](https://img.shields.io/badge/version-v1.0.0-555B60)](https://github.com/XKYuanii/reimburse-desk/releases/tag/v1.0.0)
[![Zero GPL](https://img.shields.io/badge/dependencies-Zero_GPL-175C4A)](scripts/audit_licenses.py)

报销台是 Windows 11 上的本地报销整理工具。把支付记录、订单和发票拖入工作台，在同一窗口核对原件与实付金额，最后导出中文 Excel 清单和按事项整理的附件。手机可通过浏览器或 iOS 快捷指令发送材料。[项目仓库](https://github.com/XKYuanii/reimburse-desk)

## 下载与校验

从 [v1.0.0 Release](https://github.com/XKYuanii/reimburse-desk/releases/tag/v1.0.0) 的 Assets 中选取一个 Windows x64 分发包，并下载同一版本的 `SHA256SUMS.txt`。两个版本均随附 Python 运行时，界面使用 Windows WebView2。

| 分发包 | 大小¹ | 使用方式 |
| --- | ---: | --- |
| `reimburse-desk-1.0.0-win-x64-setup.exe` | 约 29.0 MB | 运行当前用户安装向导，可从 Windows 设置卸载 |
| `reimburse-desk-1.0.0-win-x64-portable.zip` | 约 29.4 MB | 完整解压至可写的 NTFS 目录，运行其中的 `报销台.exe` |

¹ 按 1,048,576 字节折算。桌面应用默认使用程序旁的 `data` 目录，无写权限时使用 `%LOCALAPPDATA%\报销台\data`。可通过 `REIMBURSE_DATA` 指定独立工作区。

在下载目录打开 PowerShell，按实际下载的文件名设置第一行。校验成功后再安装或解压。

```powershell
$file = 'reimburse-desk-1.0.0-win-x64-setup.exe'
$lines = Get-Content -LiteralPath SHA256SUMS.txt -Encoding utf8
$entry = @($lines | Where-Object { $_ -match ('^[0-9a-fA-F]{64}  ' + [regex]::Escape($file) + '$') })
if ($entry.Count -ne 1) { throw '校验清单缺少文件或存在重复记录' }
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash -ne $entry[0].Substring(0,64)) { throw 'SHA-256 不匹配' }
'SHA-256 校验通过'
```

## 整理与核对

- **收集材料。** 支持 PDF、OFD、XML 电子发票和支付、订单截图。原件按 SHA-256 去重，中文事由写入行程单副本。本地 OCR 可独立使用。视觉识图和纯文本字段整理可在「识别与模型」中分别启用。[数据与网络边界](SECURITY.md)
- **核对与导出。** 工作台并排显示报销事项与原件。按票号、订单号归集，待确认的关联可人工核对。导出的 `报销清单.xlsx` 包含「项目」和「申报金额」两列，合计只计已确认金额。`Ctrl+K` 打开搜索，`Ctrl+E` 导出工作台所选事项或当前详情。
- **手机快传。** 在「设置与关于 → 手机与网络」开启接收并配对。桌面侧栏的「手机收件」打开收件页 `#inbox`，手机打开「手机快传」页 `/capture` 上传。收件列表按 `captures.origin` 筛选设备来件。窗口隐藏到托盘后列表停止轮询，后台继续接收。恢复窗口时立即刷新。[iPhone 采集指南](shortcuts/README.md)

| 浅色工作台 | 黑夜工作台 |
| --- | --- |
| ![浅色工作台中的事项与原件核对](docs/qa/desktop-v1/warm-craft-light.png) | ![黑夜模式中的同一工作台](docs/qa/desktop-v1/warm-craft-dark.png) |
| **手机收件** | **外观与主题** |
| ![配对就绪的桌面收件页](docs/qa/desktop-v1/inbox-ready.png) | ![四个固定的通用主题入口](docs/qa/desktop-v1/theme-settings.png) |

## 桌面外观

9 套主题均支持浅色与黑夜模式。主栏固定为「暖纸墨绿」「自定义强调色」「雾蓝灰」「石墨灰」。MyGO!!!!! 五位成员主题集中在「更多主题」，各自保留背景配置。自动化测试按 WCAG 2.1 检查正文、主按钮文字和文字强调色，内置配色的最低对比度要求为 4.5:1。

标题栏固定使用 20px 票据 SVG。设置页可另选系统应用图标，用于原生窗口、任务栏与托盘。工作台、材料库和手机收件共享居中空态与满高布局，可用高度低于 360px 时转为整页滚动，恢复到 400px 后再启用列表独立滚动。

## 开发与许可

本项目源码采用 [MIT License](LICENSE)。依赖审计覆盖 Python、前端锁文件、Rust 锁文件和发布产物，禁止选择 GPL、AGPL 或 LGPL 授权。发布包内的 `THIRD-PARTY-LICENSES.txt` 列出上游组件、字体及随包运行库的授权。

开发环境及分层测试见贡献指南。个人构建可用自有授权的 PNG 或 ICO 替换系统应用图标。

```powershell
.\.venv\Scripts\python.exe scripts/build_desktop.py --icon path\to\your-icon.png
```

[贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [设计规范](docs/DESIGN.md) · [系统架构](docs/ARCHITECTURE.md) · [变更记录](CHANGELOG.md) · [项目里程碑](docs/milestones.md)
