# Bonus Agent V1.0.2

本版保留旧案卷、原有网页模式和单次上传接口。升级无需迁移数据或增加 Python 依赖。

## 原件传输

在 [Open WebUI 直传工具](../integrations/openwebui_bonus_uploader.py) 2.1 中选用当前会话的奖金 MCP 后，大文件按 3 MiB 分段上传。服务端上限为每件 50 MiB，宿主或代理仍可另设更小的限制。支持 XLSX、CSV、PPTX、DOCX、TXT 和 MD。导入不负责识别未提取的图片文字。

自建客户端先查 `bonus_capabilities.file_import`。用 `bonus_import` 传原文件名、当前段的 `content_base64` 和 `part`。其中 `size` 是原件总字节数，`offset` 是本段从 0 开始的字节偏移，`sha256` 是完整原件的小写十六进制摘要。依次发送，每次校对 `next_offset` 和摘要。传输中断可从头重传同一份原件。仅最后一段合并校验成功才返回 `source_id`。单账号未合并内容限 200 MiB，下一次分段上传时清理超过 24 小时的临时文件。按现有单进程服务部署，勿让多个进程共享同一暂存目录。

## 统一角色名称

首次用 `bonus_python` 编制分配单元时传 `role_labels`，例如 `{"inspector":"质检员","owner":"责任人"}`。取数列仍可使用原字段名。分配明细可用声明的代号或全称，预览、复核、回读与工作簿按正式名称核对。未声明的角色、重名映射和同一笔记本改名都会被拒绝。旧客户端未传映射时保留其原角色文本，此时服务无法推断用户所指的名称。

## 验证部署

在保留配置且没有运行中任务时执行 `git fetch origin tag v1.0.2`、`git switch --detach v1.0.2` 并重启服务。使用可编辑安装时无需重新安装。按 [配置文档](openwebui_agent.md) 更新绑定工具和助手提示词后新开对话。确认版本为 1.0.2、`bonus_import` 有 `part`、`bonus_python` 有 `role_labels`。先用虚构文件检查分段回执及角色名称，再核对真实原件。
