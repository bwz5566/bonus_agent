# 让 Agent 在聊天结束后继续编制

外部案卷通过 MCP 在聊天、常驻 Agent 和核算服务之间共享。用户发起一次任务，聊天可以结束。常驻进程继续领取待办、调取原文、提交本节点候选，等待独立复核，按照反馈处理后续节点。网页保留同一案卷的状态、用户决定、审核记录和正式报表。

| 谁负责 | 具体工作 |
| --- | --- |
| Open WebUI | 核对材料，按用户意愿发起或续算，查询状态，显示业务问题和总额，展示正式下载链接 |
| 常驻 Agent | 在授权案卷内用配置的编制模型读证据、提出规则和公式、处理退回意见，保存提交和用量记录 |
| 奖金服务与 MCP | 提供案卷、原件、节点、诊断、试算和报表工具，执行校验、确定性计算和独立复核，保护审批与版本 |
| 经办人 | 在网页或 Open WebUI 实时弹窗中回答业务问题、确认本版总额 |

`controller=internal` 的独立网页案卷继续由原后台编制，常驻 Agent 不接管。开关关闭时，原来的聊天逐节点编制方式仍可用，见 [聊天配置](openwebui_agent.md)。本方案没有向已关闭的聊天主动推送通知的通道。要看进度，可打开案卷或在原对话查状态。

## 同机部署

以下命令适用于服务账号 `ai` 和现有 `bonus-agent.service`。先核对服务目录，等正在执行的案卷结束后再更新。保留现有资料、模型配置、登录账号和 MCP 代理。请在代码已发布到所用分支后拉取。

```bash
systemctl show bonus-agent -p WorkingDirectory
cd /home/ai/hy_bwz/bonus_agent
git status --short --branch
git pull --ff-only origin main
.venv/bin/python -m pip install -e ".[agent,mcp]" -i https://pypi.tuna.tsinghua.edu.cn/simple
.venv/bin/bonus-agent-worker --help
install -d -m 700 /home/ai/hy_bwz/bonus_data/agent-state
chmod 600 /home/ai/hy_bwz/bonus_data/.mcp.env
vim /home/ai/hy_bwz/bonus_data/.mcp.env
```

保留 `BONUS_MCP_TOKEN` 和已有聊天确认配置。把下列开关加入同一份环境文件，已有该行则只改值。

```dotenv
BONUS_AGENT_DISPATCH=1
```

确认 `config/secrets.yaml` 和模型配置允许本批材料交由指定模型处理。以下示例使用 `deepseek-flash` 编制，服务端继续按原配置独立复核。Open WebUI 当前聊天模型不会自动变成常驻编制模型。模型调用会产生费用。

`--author-limit 3000000` 是每案累计编制用量上限示例，部署前按授权预算调整。服务端复核等用量另有案卷预算，聊天平台也可能单独计费。请分别查看日志中的 `author_used` 和 `server_used`。用量未知时保留预估额度，先对账再处理。

常驻进程只需要 MCP 访问权限。下列单元取消向该进程传递聊天确认凭据。进程默认只连接本机 `http://127.0.0.1:18080/mcp`，无需新增对外端口。跨机时可显式指定 `--url https://<私网IPv4>:<端口>/mcp --allow-lan`，使用有效证书和受控网络。明文 HTTP 会让传输中的材料和访问凭据可读，避免跨机明文传输。

```bash
sudo tee /etc/systemd/system/bonus-agent-worker.service >/dev/null <<'UNIT'
[Unit]
Description=Bonus Agent MCP worker
Wants=bonus-agent.service
After=bonus-agent.service

[Service]
Type=simple
User=ai
WorkingDirectory=/home/ai/hy_bwz/bonus_agent
EnvironmentFile=/home/ai/hy_bwz/bonus_data/.mcp.env
UnsetEnvironment=BONUS_DECISION_TOKEN BONUS_OPENWEBUI_USER_ID
UMask=0077
ExecStart=/home/ai/hy_bwz/bonus_agent/.venv/bin/bonus-agent-worker --watch --model deepseek-flash --author-limit 3000000 --state-dir /home/ai/hy_bwz/bonus_data/agent-state
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl restart bonus-agent
sudo systemctl enable --now bonus-agent-worker
sudo systemctl is-active bonus-agent bonus-agent-worker
sudo journalctl -u bonus-agent-worker -n 20 --no-pager
```

若常驻单元已经运行，更新后执行 `sudo systemctl restart bonus-agent-worker` 才会加载新版代码和配置。一个服务实例只运行一套常驻 Agent，续算保持同一 `--state-dir`。该目录含待提交的业务候选和用量账本，限制访问、保留备份，不要通过清空目录解决超额、重复提交或候选校验问题。

## 配置 Open WebUI

保留原 MCP 连接、已有文件上传工具和 [本人确认工具](../integrations/openwebui_bonus.py)。服务更新后刷新 MCP 工具列表，检查 `bonus_worker_jobs` 是否已列出。用下列说明**替换**专用聊天模型里旧的「领取节点、提交节点」说明。保留与本地文件直传有关的配置。

```text
你负责用户交互。已有案卷先查询 bonus_status，保留同一 case_id。
新建案卷时明确传 controller=external。核对原件和计划清单，确认上传齐全后再开始。
用户明确要运行、状态为 READY 时，按最新 version 调用一次 bonus_start。
已经在运行时不要重复启动。常驻 Agent 负责领取和提交节点，不与它抢任务。
每次查询报告真实状态、最近进展和需要用户做的事。若未启用常驻 Agent，明确说明。
遇到 NEEDS_CONFIRMATION，读取 bonus_questions，说明问题出处、冲突和金额影响。
遇到 AWAITING_TOTAL_CONFIRMATION，展示本版本金额和底稿。两种情况均由用户本人通过 bonus_user_decision 或网页决定。
收到本人答复后重新查状态。已经继续运行时不要再次启动。取消后不重复弹窗。
失败时先调用 bonus_diagnose，说明问题和可选动作。不得擅自改变业务规则、审批或覆盖旧案。
仅在 OK 时，使用当前版本查询 bonus_result 和 bonus_export，提供该版本的正式下载链接。
```

## 续接已经暂停的案卷

`--watch` 发现的是当前仍在运行且已授权的外部任务。已经退出的超时任务需要明确续算。可选以下任意一种操作，避免在两处同时重试。

1. 保持常驻服务运行。在案卷页面核对失败原因为「未及时收到外部 Agent 的节点答复」，选择「保留已完成的检查，从停点继续」。也可在聊天中要求按最新版本调用一次 `bonus_resume`。查看新的运行编号，等待常驻 Agent 接手。
2. 若要仅处理一个案卷，先确保没有其他案卷依赖常驻服务，停止常驻进程后用下列命令。该命令沿用系统服务配置，不在命令行传密钥。

```bash
sudo systemctl stop bonus-agent-worker
read -r -p '请输入待续算的外部案卷编号 ' CASE_ID
sudo systemd-run --wait --collect --unit=bonus-agent-one \
  --uid=ai --working-directory=/home/ai/hy_bwz/bonus_agent \
  --property=EnvironmentFile=/home/ai/hy_bwz/bonus_data/.mcp.env \
  --property='UnsetEnvironment=BONUS_DECISION_TOKEN BONUS_OPENWEBUI_USER_ID' \
  --property=UMask=0077 \
  /home/ai/hy_bwz/bonus_agent/.venv/bin/bonus-agent-worker \
  --case "$CASE_ID" --resume --model deepseek-flash \
  --author-limit 3000000 --state-dir /home/ai/hy_bwz/bonus_data/agent-state
sudo journalctl -u bonus-agent-one -n 20 --no-pager
sudo systemctl start bonus-agent-worker
```

单案模式下，首次处理已核对材料且明确获准启动的 `READY` 案卷时，将 `--resume` 换为 `--start`。仅接续现有运行编号时省略两个参数。遇到需本人确认的步骤，先恢复常驻服务再在界面操作。其他失败先看 `bonus_diagnose`，避免重复启动。

## 验收与排查

```bash
sudo journalctl -u bonus-agent-worker -f
```

- 服务显示 `active` 只能证明进程在运行。启动获准测试案卷后，结束聊天回复，观察相同运行编号下的 `node`、`submitted` 和服务进展是否跨过至少一次独立复核。若卡在 `AWAITING_AGENT`，检查两侧配置、常驻服务日志、案卷授权及是否有第二个编制进程。
- 用户确认前应停在对应问题或本版本总额。本人完成决定后，确认后续运行编号得到处理。只有 `OK`、版本一致、下载链接可用并经核对后，才算完成。不能把预核算金额作为已核验的人员结果。
- 连接失败先核对服务地址和令牌配置，不能把密钥、原始材料或完整日志复制到对话里。断线后的写入先核对当前状态，避免重复计费。
- 回退时等活动任务退出，停止并禁用 `bonus-agent-worker`，把 `BONUS_AGENT_DISPATCH` 改回 `0`，重启 `bonus-agent` 并刷新聊天工具。外部案卷若需改回网页编制，由本人在案卷空闲时切换。

## 判断任务是否有人处理

- `agent_dispatch=true` 表示服务开启了常驻模式。`worker_attached=true` 表示本轮已有进程领过任务。是否还在运行，要看进程日志和最后进展时间。
- 同一轮只接受一个编制进程的提交。状态目录保存本案的进程标识、累计用量和等待接收回执的候选。它可能暂存业务数据，应当限制为运行账号可读写。迁移时要保留该目录和连接地址，避免重复领取或丢失用量记录。
- 断线后，进程先查服务端运行编号和节点编号。只有相同节点仍在等待且要求和输入未变时，才重发已有候选。常驻模式会重新发现暂时失联的任务。核算服务自身重启后，已中断的案卷需明确续算。
- 发生额度不足、用量未知、无效输出或重复候选时，常驻 Agent 将向原节点报告原因。核算服务会保留已验收的进度。如果网络已完全断开，服务将等到当前节点超时。请先核对账单与错误信息，避免反复点重试。
- `--author-limit` 限制本地累计编制用量，每次请求前按输入估计与输出上限预留，收到回执后按实际值记录。还会参照最近一次可见的服务端剩余额度。两个进程的用量不共享原子账本，另有 Open WebUI 自身的对话费用。不可将其中一项当作所有模型的合计硬上限。

## 先看原件，再询问业务含义

遇到规则范围或字段对应问题，Agent 可用 `bonus_read_source` 的 `group_columns` 参数统计原表上 1 至 4 列的实际组合。以行号 2 开始、列号 2 和 4 为例，`{"source":"S1","start":2,"group_columns":[2,4],"limit":30}` 会同时返回各组合次数和首行。它查的是原表显示值，包含未过滤行。必须再结合期间、剔除标志等规则判断业务范围。`complete=false` 时不能把返回的部分组合视为完整清单。旧服务器未声明 `source_profile` 时只提供逐页查证。

文件路径和密钥在生成分页前已被过滤。新服务对分片提供整包 SHA-256，Agent 拼接后核对。连接旧版服务时，若二次脱敏导致分页变短，Agent 只在脱敏标记存在、边界交叉核实通过且能解析完整对象时继续，隐藏的值不会被还原。
