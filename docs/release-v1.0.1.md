# Bonus Agent V1.0.1 稳定版

此版本保留 [V1.0.0](release-v1.0.0.md) 已有的计算结果和工作簿。无需迁移案卷。

## 修复内容

- 新版工具清单返回发布版本、首选核算工具和下载根地址。启用 Python 时先绑定原件，再编制、复核，减少旧工作稿的无效重试。表达式模式支持明确的布尔筛选条件，错误提示指出筛选字段。
- `bonus_read` 可读取 Python 项目明细、人员及待分配汇总、角色明细和联动公式。错误使用表达式专用接口时会说明改用哪个工具。
- [Open WebUI 日常助手配置](../integrations/openwebui_python_prompt.md)优先使用隔离计算和原件复算，要求 Excel 公式联动。旧版助手和既有对话需分别管理。
- Excel 下载仍要登录奖金网页。使用与网页同进程的 MCP，在该服务的环境文件设置 `BONUS_PUBLIC_WEB_URL` 为实际网页根地址，不含路径。确认代理可转发 `/login` 和 `/calculations/`。禁止在 URL 中加入令牌。

## 更新检查

保留原配置备份，确认无任务运行。在干净仓库中执行 `git fetch origin tag v1.0.1` 及 `git switch --detach v1.0.1`，沿用 [Python 运行环境](python-mcp.md)。安装 `.[agent,mcp,python-mcp]` 后重启服务。新对话调用 `bonus_capabilities` 应返回版本 `1.0.1`、首选工具 `bonus_python` 以及配置的网页根地址。核对下载权限和表格直传工具各自的账号配置。

本版验证包括离线 MCP 测试、原件复核、历史虚构试算回放和带登录的工作簿下载。未以这些检查代替实际业务验收，未自动批准或发放奖金。
