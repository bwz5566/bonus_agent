# 普通 GPT 调用本机 MCP

用户给出计算目标和原件。GPT 使用 [bonus-calculation](../.agents/skills/bonus-calculation/SKILL.md) 选取数据、解释制度、编制算式、决定查什么及何时提问。MCP 负责保存可追溯的版本、执行封闭算式、核对和导出。网页、模型和计算服务可以分别部署。

## 使用本机参考客户端

在仓库根目录和 Python 3.11 以上的虚拟环境中运行。请提前在本机配置 OPENAI_API_KEY，或用 `--secrets` 指向已有本机配置的路径。密钥只用于官方 OpenAI 接口。请求会把模型选择的原文片段、草稿、计算回执及经办人答复发给模型。事先核实数据授权。工作目录包含原件内容和对话，必须独占、保密并放在版本库之外。

```bash
python -m pip install -e ".[agent,mcp]"
python -m tools.bonus_gpt --work ../private-job --limit 200000 --request "计算本季度总额" --files 规则.docx 出货.xlsx --prepare-only
python -m tools.bonus_gpt --work ../private-job --limit 200000
```

首条客户端命令只在本机导入、核对摘要并建立版本。去掉 `--prepare-only` 可一次启动。第二条会使用模型额度。示例上限为累计 tokens，按本次授权设置，续跑时保持同一目录及上限。遇到真实疑义，阅读终端问题，用 `--reply` 加上本次答复继续。含敏感内容时注意本机命令历史。新材料另建目录。默认只计算奖金包。需要人员核算时从建案起显式加 `--allocation`，这仅使分配工具可见，不等于批准发放。

客户端临时启动仅监听本机的 Streamable HTTP 服务，通过 MCP SDK 发现工具，将工具描述交给普通 GPT，再将模型的函数调用转为 MCP 请求。附件由客户端上传，Excel 由客户端分片接收并校验 SHA-256。模型不接收本机路径、服务令牌或文件分片。输入使用原始文件名。中途退出后继续使用相同目录。没有有效用量回执时保留预留，停止发送。超过可用额度也会停止。日志中的 calculated 表示算式已执行，仍需核对原件和结果。

### 可选的单步操作

以下参数均追加到第二条客户端命令，按需要选择。每次只使用一个。

| 参数 | 用途 |
|---|---|
| `--consult` | 由模型根据最近编制版和已读证据整理问题，不改公式 |
| `--focus` | 让模型局部续编一次，可和本次 `--reply` 同用 |
| `--report` | 核对最后计算版本的分项并取回工作簿。新答复后须先重新计算 |
| `--download 结果编号` | 仅取回本会话明确指定的已有结果，不调用模型 |

## 接入其他宿主

按[通用 MCP 部署说明](bonus_mcp.md)启动服务。将整个技能目录交给支持 Skill 的宿主，保留 references。普通聊天产品若没有二进制附件桥接，须由宿主实现授权文件的上传与下载。提供文本框和 MCP 地址本身不能传递原始文件。

1. 通过 tools/list 和 `bonus_capabilities` 核实 workpaper/1。逐个调用 `bonus_import`，比对原始文件摘要，用 `bonus_draft(sources=...)` 记录文件代号。
2. 按需读取 `bonus_source`，表格选列和制度段落分别查证。图片内容由用户或有权限的宿主核实。将初始版本与原始请求交给模型，答复与原题共同保留。
3. 使用 `bonus_draft` 的 patch 和 execute 提交版本，保存返回的 revision。读取旧版本不应覆盖最后编辑位置。语法问题参考 syntax_errors，业务疑义须等待经办人。按 metric_labels 中的完整名称核对分项。
4. 用 `bonus_check_claims` 和原表独立核对，用 `bonus_rollup` 对照各项及舍入顺序。仅对所选 result_id 调用 `bonus_export`。核对长度和摘要后交付。工作稿、查证和计算均不具备审批或支付功能。

原有独立网页继续用 `bonus-agent serve`，不需要新增聊天函数。网页案卷与本机参考客户端的工作目录分开。
