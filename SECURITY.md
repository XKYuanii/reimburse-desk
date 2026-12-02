# 安全策略

## 私密报告

如发现认证绕过、凭据泄露、工作区越界访问或票据数据泄露，请通过 GitHub Security Advisories 的 **Report a vulnerability** 私下联系维护者。报告可包含版本、安装形式、受影响的功能、复现所需配置和使用合成数据观察到的结果。[提交私密报告](https://github.com/XKYuanii/reimburse-desk/security/advisories/new)

若入口尚未启用，可在公开 Issue 中仅请求维护者提供私密联系方式。漏洞细节请通过私密渠道交流。报告中请使用合成材料，移除真实票据、工作区备份、配对链接、令牌和模型密钥。[GitHub 私密报告说明](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)

## 数据与网络边界

- **本地工作区。** 原件、SQLite 账本、识别结果和外观资产保存在 Windows 工作区。默认仅监听回环地址。导出包与备份可能包含完整财务资料，应按原件的敏感程度保管。备份排除含模型密钥的 `settings.json`。
- **模型增强。** 视觉识图和纯文本字段整理默认关闭，分别授权。启用前核对 HTTPS 端点、允许的材料类型和服务方的数据处理政策。视觉识图可发送获准的截图；纯文本整理发送经过本地脱敏的识别文本，仍可能包含交易描述。
- **可信局域网。** 局域网 HTTP 会明文传输材料、设备令牌和配对信息。仅在可信专用网络开启接收，限制 Windows 防火墙的入站范围。设备或链接遗失时到「设置与关于 → 手机与网络」吊销设备。
- **跨网络使用。** 保持应用仅监听回环，可用 Tailscale Serve 向同一 tailnet 提供 HTTPS，并通过 tailnet 访问规则限制设备。手机仍须完成应用配对。避免公网端口转发或启用 Tailscale Funnel。[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)
- **本机凭据。** 模型密钥存于本机配置文件，Windows 通过当前用户的文件 ACL 保护；同一 Windows 账户下运行的程序仍可能读取。设备与浏览器令牌在服务端以摘要保存，手机端持有的令牌本身可以授权访问账本。请使用独立系统账户、限制共享目录访问，分享快捷指令前清空令牌。
