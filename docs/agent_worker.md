# 让 Agent 在聊天结束后继续编制

外部案卷通过 MCP 在聊天、常驻 Agent 和核算服务之间共享。用户发起一次任务，聊天可以结束。常驻进程继续领取待办、调取原文、提交本节点候选，等待独立复核，按照反馈处理后续节点。网页保留同一案卷的状态、用户决定、审核记录和正式报表。

| 谁负责 | 具体工作 |
| --- | --- |
| Open WebUI | 核对材料，按用户意愿发起或续算，查询状态，显示业务问题和总额，展示正式下载链接 |
| 常驻 Agent | 在授权案卷内用配置的编制模型读证据、提出规则和公式、处理退回意见，保存提交和用量记录 |
| 奖金服务与 MCP | 提供案卷、原件、节点、诊断、试算和报表工具，执行校验、确定性计算和独立复核，保护审批与版本 |
| 经办人 | 在网页或 Open WebUI 实时弹窗中回答业务问题、确认本版总额 |

`controller=internal` 的独立网页案卷继续由原后台编制，常驻 Agent 不接管。开关关闭时，原来的聊天逐节点编制方式仍可用，见 [聊天配置](openwebui_agent.md)。本方案没有向已关闭的聊天主动推送通知的通道。要看进度，可打开案卷或在原对话查状态。

## 已有 Linux 服务的一键部署

已有 `bonus-agent.service`、同机 `127.0.0.1:18080`、`--mcp-user` 和 `.mcp.env` 的用户优先使用此方案。若自己维护了 worker 单元或使用其他端口，请跳到下方手工方案，两个方案只选一种。先确定模型和本批材料的使用授权，常驻进程使用 `deepseek-flash` 编制，独立复核沿用原服务配置。

以现有服务的普通运行账号进入 `systemctl show bonus-agent -p WorkingDirectory` 指向的项目目录。等活跃案卷结束，在维护窗口拉取已经发布的代码。脚本本身不会修改 Git 分支或安装 Python 包。

```bash
cd /home/ai/hy_bwz/bonus_agent
git pull --ff-only origin main
python3 tools/deploy_agent_worker.py
```

默认只检查目录、依赖、服务配置、文件权限和案卷任务状态。若缺少 Python 依赖，按下方手工方案的 pip 命令补齐后重查。检查不要求 sudo，也不会打开密钥文件。确认预算后运行以下一条命令。示例中的 300 万只代表每个案卷的累计编制上限，请按授权额度修改。

```bash
python3 tools/deploy_agent_worker.py --apply --author-limit 3000000
```

- 只在显式应用时请求 sudo。安装 `bonus-agent-worker.service` 以及 `bonus-agent.service.d/` 下的 `99-bonus-agent-worker.conf`、`worker-dispatch.env`。原服务目录、账号、密钥、配置和反向代理均保留。脚本使用现有虚拟环境的 `python -m bonus_agent.agent_worker`，不额外监听端口。
- 应用时会重启奖金服务和常驻 Agent。请暂缓提交新任务。检查脚本会在应用前及重启前复查 `cases/*/task.json`，遇到正在执行或无法判定的任务会退出。历史中断留下的 running 记录也需要核对，勿删除回执。检查和重启之间仍可能有新请求进入。
- 脚本检查两个进程的启动稳定性和原有 MCP 鉴权入口。若启动异常，会在无活跃任务时尝试恢复之前的托管文件，保留当前 Git 代码。实际模型、授权和业务结果仍需按下文验收。代码更新后可重复执行同一应用命令。遇到自定义单元，脚本拒绝覆盖。
- 正常启动后继续完成下文 Open WebUI 配置。原来已暂停的案卷仍需明确发起一次续算。请勿复制或重建同一案卷。

## 外部 Agent 何时使用思考模型

这个选项只控制外部编制进程，不修改网页内置编制、Open WebUI 当前聊天模型或服务端独立复核。开启前确认目标模型、费用和案卷授权。按随仓库提供的配置，主模型为 `deepseek-flash`，编制思考模型为同一服务商的 `deepseek-v4-pro`，思考强度为 `high`。有自定义配置时按该模型的 `think_model` 读取。没有另配目标时用主模型自身的思考能力。目标未配置、供应商或接口不同、无法开启思考时会在编制前停止。

| 选项 | 编制行为 |
| --- | --- |
| `--author-thinking off` | 沿用原编制方式。首次安装和手工命令省略参数时采用此模式 |
| `--author-thinking repair` | 常规任务用主模型。遇到引擎给出的有效反例、遗漏绑定、需要重新判定规则归属或重编公式的证据时，用思考模型处理当前节点 |
| `--author-thinking adaptive` | 在 repair 基础上，结构完整的项目、系数、扣减、人员公式组、其他奖项的奖金包公式以及带待绑定答复的跨表关联也可在首次编制时使用思考模型 |

用户刚回答跨表核对问题后，服务会先核对原件、原提问、失败草稿和本次答复。若能重现冲突，并按明确的列、零值范围及别名在原件上逐项核对通过，服务会把本组试算证据带给编制模型。这个步骤不会直接修改取数方案。在 `repair` 和 `adaptive` 模式下，该次编制可使用思考模型。编制仍需交回完整方案，程序重新执行校验，独立复核仅依据新方案、原件和有效答复判断。

例如某个订单关联了两条有效但不同的费率，服务会将真实关联键和冲突记录交给编制模型核对。其他奖项编制时，单独识别该阶段的失败草稿和试算反例。若只是查询语法不受支持，则先用专门的语法反馈。完整材料中出现“请升级模型”等字样不会改变执行路径。模型只可提交编制候选或业务疑问。Pro 编制与 Pro 复核使用独立客户端和上下文，两次仍可能使用相同的基础模型，因此保留程序校验、独立复核和用户总额确认。

建议先用 `repair` 验证单个授权案卷。运行前核对 `--state-dir`、MCP 地址和已有用量，继续使用同一账本。在下方原有 `--case` 或 `--watch` 启动命令中追加参数。对于使用项目部署脚本管理的服务，先运行只检查命令。

```bash
python3 tools/deploy_agent_worker.py --author-thinking repair
```

核对输出后，按上述部署流程在实际应用命令末尾追加 `--author-thinking repair`。已经由此脚本部署的服务再次升级时，省略该选项会保留原模式。需要关闭时显式传 `--author-thinking off`。仅拉取代码或重启网页服务不会切换已经运行的外部编制进程。

- 日志中的 `AUTHOR_PLAN` 说明本次准备使用的 `model`、`thinking`、`route` 和输出上限。计划可能在请求发出前因额度不足被拒绝，不能据此认定已经计费。核算服务日志中的 `mcp-author` 仅表示收到了外部候选。
- 例如 Pro 要求至少 300 秒，但本次待办只剩 210 秒。若主模型支持自身思考且时间够用，发出请求前改用主模型思考并记为 `short_window`。思考模型没有明确最短窗口时，外部编制默认保留至少 60 秒。这是请求前的保护，不会延长远端待办时间。两条路径都来不及时以 `window` 暂停，避免误报为 tokens 不足。
- 补读原件后若超过思考模型的输入限制，只有本机在发出请求前明确拦截，才允许带全部原文转到支持思考的主模型，并标记 `input_window`。主模型也装不下时以 `context` 暂停，不能截去证据。
- 编制和思考共用原有编制账本，按实际目标、输入估计和输出上限预留。已收到截断回执才可扩大输出。传输状态或用量不明时先对账，不因切换模型重发。Pro 可能比 Flash 更耗时、更昂贵，本选项不会提高授权额度。

## 手工同机部署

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

### 只调整一个案卷的累计上限

服务默认使用 `--max-tokens`。在获得单案预算授权后，可向 `bonus-agent serve` 追加 `--case-token-limit abcdef123456=5000000`。使用 systemd 时也可以在原服务的环境文件中设置以下示例并重启核算服务。两种方式选其一，案号和数值均需替换。

```dotenv
BONUS_CASE_TOKEN_LIMITS=abcdef123456=5000000
```

数值是该案累计上限，含历史用量及预留。原先已用 360 万、剩余预留 10 万，改为 500 万时还可用 130 万。多案可用逗号分隔，重复配置、非正整数、同一案卷同时指定不限额会在启动时提示错误。移除单案配置并重启后恢复默认上限，保留账本。其他案卷不受影响。

先核对两端用量。外部编制进程的 `--author-limit` 仍单独生效，服务端的单案设置不会自动提高它。配置不会自动启动案卷、确认总额或发放。

### 核对两端合计用量

请同时更新核算服务和编制进程。新版服务在外部案卷的 `bonus_status` 返回 `author_meter_version=1`。新版编制进程会在每次请求前预留额度，收到用量后回传累计值。服务收到结算后才允许把候选送入复核。编制进程在其他电脑上也能使用。每份案卷只用一个可信的编制进程，沿用原服务地址和账本目录。

| 查看位置 | 如何理解 |
| --- | --- |
| 网页合计、`budget.combined.remaining` | 核算上限扣除服务及编制已报用量、待确认和在途预留后的余额。不含聊天费用 |
| `budget.remaining`、`server_remaining` | 兼容旧客户端，仅扣核算服务用量。没有 `combined` 时编制用量尚未同步 |
| `author_remaining` | 本地编制上限扣除编制已用和预留后的余额 |
| `author_reservable` | 下次编制最多可预留多少。编制和合计额度均需满足。编制用量不明时保持为零 |

例如服务上限 100 万，复核等已用 75 万，外部编制已用 20 万，合计还剩 5 万。即使编制上限 30 万、编制自身还剩 10 万，下一次编制或复核也最多只能预留 5 万。切勿从合计余额再扣一次编制用量。显示的数值来自服务及受信任的编制进程，实际计费以供应商账单为准。估计输入量可能低于供应商最终报告值，超额回执照实登记并阻止继续。

旧案在同一台编制机上升级时，先停止旧跟随进程，确认当前没有在途请求，再在原环境执行一次只同步计数的命令。沿用启动时实际指定的 `--url`、`--state-dir` 和额度，内网连接沿用原 `--allow-lan`。以下示例适用于本机默认服务地址及默认账本目录。

```bash
python -m bonus_agent.agent_worker --case "$CASE_ID" --author-limit 3000000 --sync-usage
```

看到 `USAGE_SYNCED` 后核对 `remaining`。这个命令只使用进度与用量接口，不加载编制模型，不启动案卷。重复同步同一记录不会重复扣减。明确由编制进程发起的 `--resume` 也会先同步。由聊天或网页先发起任务时，应在启动前完成旧案同步，否则此前未上报的编制用量要到下一笔编制预留时才会计入。旧进程、第三方聊天模型直接编制和旧版服务均无法自动补齐历史计数。不要删除账本或换新目录绕过预留。

在途复核结束前，编制进程会重新获取该待办的余额。无法取得回执时，依靠原编制记录和相同序号重连。若确实没有供应商用量，程序保留预留，需先核对账单。完成计费但未保存候选时，不能据此认定候选已交付。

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

## 聊天里的报表链接

聊天和奖金网页使用不同域名或端口时，在奖金服务读取的环境文件（例如数据目录里的 `.mcp.env`）增加一行，填写用户浏览器可以访问的奖金网页根地址。不要复制整个环境文件给聊天助手。

```dotenv
BONUS_PUBLIC_WEB_URL=https://bonus.example.org
```

实际使用时换成自己的地址，含协议和必要的端口，末尾不加 `/mcp`、路径或令牌。随奖金服务重启生效。此设置不会修改 MCP 接口地址，也不会开放匿名下载。未设置时仍返回相对路径。把相对路径拼在聊天站点地址后会导致点错端口。

用户点击新生成的正式报表链接后，登录奖金网页即可下载对应文件。链接包含案卷版本和文件摘要。若已重算、原件变化或文件被替换，回到原案查询最新结果。旧软件发出的无版本链接请重新向 Agent 索取。

## 配置 Open WebUI

保留原 MCP 连接和已有文件上传工具。若已在 Open WebUI 导入过[本人确认工具](../integrations/openwebui_bonus.py)，请用当前源文件更新该工具至 1.1.0，保留原配置。仅更新奖金服务不会改动已导入的工具副本。新版本在当前问题的弹窗中显示已核对版本的 Agent 建议，用户可选其他答案或取消。服务更新后刷新 MCP 工具列表，检查 `bonus_worker_jobs` 是否已列出。用下列说明**替换**专用聊天模型里旧的「领取节点、提交节点」说明。保留与本地文件直传有关的配置。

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
仅在 OK 时，使用当前版本查询 bonus_result 和 bonus_export。优先展示原样返回的 download_link 与 web_link。只有相对路径时用已配置的奖金网页根地址拼接，保留完整版本和摘要，不能使用聊天站点地址或省略路径。不要输出令牌。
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
  /home/ai/hy_bwz/bonus_agent/.venv/bin/python -m bonus_agent.agent_worker \
  --case "$CASE_ID" --resume --model deepseek-flash \
  --author-limit 3000000 --state-dir /home/ai/hy_bwz/bonus_data/agent-state
sudo journalctl -u bonus-agent-one -n 20 --no-pager
sudo systemctl start bonus-agent-worker
```

单案模式下，首次处理已核对材料且明确获准启动的 `READY` 案卷时，将 `--resume` 换为 `--start`。仅接续现有运行编号时省略两个参数。遇到需本人确认的步骤，先恢复常驻服务再在界面操作。其他失败先看 `bonus_diagnose`，避免重复启动。

## 总额确认后暂时中断

正常情况下网页和用户确认工具会在确认通过后继续核算。若服务在总额审批写入成功之后、下一轮真正开始之前停止，上一轮的历史记录仍写着等待总额确认。恢复时以当前案卷里可验证的审批回执为准。

1. 在原案卷调用 `bonus_status`。若已处于运行状态，继续查询进度。若仍是 `AWAITING_TOTAL_CONFIRMATION`，由用户核对并确认当前版本。
2. 若返回 `APPROVED`，说明原件、规则、程序版本、审批回执和独立复核记录已核对。需要继续时，使用刚收到的版本执行一次 `bonus_resume`，不重复确认。明确取消的任务不得擅自重启。
3. 若返回 `NEEDS_RECHECK`，读出原因，核对本次改动影响的规则、版本和原件。不得复用旧审批或沿用确认前的版本标识。恢复不会跳过人员归属、复核和报表校验。

## 验收与排查

```bash
sudo journalctl -u bonus-agent-worker -f
```

- 服务显示 `active` 只能证明进程在运行。启动获准测试案卷后，结束聊天回复，观察相同运行编号下的 `node`、`submitted` 和服务进展是否跨过至少一次独立复核。若卡在 `AWAITING_AGENT`，检查两侧配置、常驻服务日志、案卷授权及是否有第二个编制进程。
- 用户确认前应停在对应问题或本版本总额。本人完成决定后，确认后续运行编号得到处理。只有 `OK`、版本一致、下载链接可用并经核对后，才算完成。不能把预核算金额作为已核验的人员结果。
- 连接失败先核对服务地址和令牌配置，不能把密钥、原始材料或完整日志复制到对话里。断线后的写入先核对当前状态，避免重复计费。
- 回退时等活动任务退出，停止并禁用 `bonus-agent-worker`，一键方案请在 `/etc/systemd/system/bonus-agent.service.d/worker-dispatch.env` 中、手工方案请在 `.mcp.env` 中把 `BONUS_AGENT_DISPATCH` 改回 `0`，重启 `bonus-agent` 并刷新聊天工具。外部案卷若需改回网页编制，由本人在案卷空闲时切换。

## 同名列如何核对

例如订单明细有两列都叫“客户”，项目编号包含客户。在符合本期筛选条件的同一批明细上，程序分别用两列拼出完整项目编号，再比较已声明关联的参考表。若第一列只对上 8 个项目、第二列对上全部 10 个，审核时可以看到命中数和不同的实际行。部分名单只覆盖部分项目，不能用它要求所有项目都在名单里。

- 自动比较仅覆盖单一直接来源的文本或编号键，参考表需要声明完整的唯一关联键。多个来源、未声明的关联、无法追溯的行或复杂转换仍按原流程复核。程序不会根据“客户2”的数字后缀选第二列。
- 有至少两份不同表的完整支持、没有反向证据、项目数相同，并且审核问题明确属于列绑定、引用的物理单元格核对一致时，可将实测结果交还当前审核步骤再看一次。如果复核仍有疑问，由用户明确决定。该比较不修改字段或金额，不产生用户答复。
- 取数和关联简单的小表可在一次独立复核中检查，仍须覆盖原来的字段和关联。输出被截断时重新分片。全局复核、总额确认和人员复核都保留。
- 若案卷在旧服务上已提出问题，升级后仍须在原案答复。等待答复不会调用编制模型。确认后如状态是“待继续”，在原聊天要求继续同一案卷。

## 参考表错误怎样局部修正

参考表编制时，程序先核对重复声明和检查公式。仅在主表刚通过独立审核、当前输入及审核对象完全一致、编制方又原样提交同一份主表时，程序才移除重复副本。只要单位、字段、规则、筛选范围等内容有差异，就保留原有的纠错流程。完整取数方案仍须重新校验和独立复核。

### 用户回答后如何接续

原件和期间未变、原问题有证据、同一轮只收到一项新答复时，系统可以重现当时的查表冲突。只有原文明确给出排除范围、字段位置等条件，且每个对象都核对成功，才会尝试补全本轮草稿。合并或分开记录同一答复的完整句子，仍逐句核实原文、行号、实际列和检查条件。例如工时为 0 的明细不参与排班核对，负工时仍要核对。

- `reference_mapping/answered_binding_candidate` 表示参考表已完成程序核验，正在等独立复核。此前已核实的其他表只贡献读取定义，不继承审批或计算结果。
- `reference_mapping/answered_binding_rejected` 表示局部试算可行，完整方案仍有问题。程序回到编制流程。
- `answered_comparison_changed` 表示复核修改丢失了本次答复已证实的列或执行条件。系统保留原始核对项，要求针对实际差异复查。若用户确实更改了口径，需要按新版本重新取证。
- 没有直接恢复事件时，仍可进入常规编制。多条新答复、原件变动、规则归属改变、复合例外或有多种解释时，程序不能凭历史匹配率决定用户意思。

### 局部修改参考表

外部 Agent 使用 `bonus_next_node` 领取任务。若 `packet.input.reference_edit` 存在，程序给出了本次草稿可单独替换的对象。用 `path` 在 `packet.candidate` 定位它。原稿较大时，直接读取 `reference_edit.current`。例如 `["checks", 0, "expr"]` 表示第一条核对公式。仅修改该公式时，在 `bonus_submit_node` 的 `response` 中提交以下结构。示例中的 ID 和表达式都要换成本次任务的真实内容。

```json
{
  "reference_edit": {
    "id": "本次返回的id",
    "replacement": {
      "op": "eq",
      "args": [
        {"query": {"dataset": "payments", "aggregate": "count", "match": {"order": {"key": "order"}}, "empty": "error", "nulls": "error"}},
        1
      ]
    }
  }
}
```

上例仅适用于制度明确要求每个订单有且只有一笔回款的情形。路径和版本由服务端控制，不能自行指定路径。若目标是某个数据集，需要返回该数据集的完整定义。要换表、删字段或同时修改多处时，仍可提交完整方案。若真实材料缺少依据，按当前节点要求提问。

局部审核仅移除能区分的无关表索引。共享原表、共同引用规则、有外键或同一核对关系的表会保留相关信息。依赖无法判断时保留全部索引。单张表只有月份标题、转换值、字段与来源都经核对，且审核材料大小合适，才会合并结构和字段审核。全局审核始终覆盖所有表和跨表关系。已审内容能否复用仍由完整审核输入及原始回执决定。

## 判断任务是否有人处理

- `agent_dispatch=true` 表示服务开启了常驻模式。`worker_attached=true` 表示本轮已有进程领过任务。是否还在运行，要看进程日志和最后进展时间。
- 同一轮只接受一个编制进程的提交。状态目录保存本案的进程标识、累计用量和等待接收回执的候选。它可能暂存业务数据，应当限制为运行账号可读写。迁移时要保留该目录和连接地址，避免重复领取或丢失用量记录。
- 断线后，进程先查服务端运行编号和节点编号。只有相同节点仍在等待且要求和输入未变时，才重发已有候选。常驻模式会重新发现暂时失联的任务。核算服务自身重启后，已中断的案卷需明确续算。
- 发生额度不足、用量未知、无效输出或重复候选时，常驻 Agent 将向原节点报告原因。核算服务会保留已验收的进度。如果网络已完全断开，服务将等到当前节点超时。请先核对账单与错误信息，避免反复点重试。
- `--author-limit` 限制累计编制用量。配套新版本在编制与复核发出请求前均检查合计额度。旧案迁移见上方“核对两端合计用量”。

## 先看原件，再询问业务含义

遇到规则范围或字段对应问题，Agent 可用 `bonus_read_source` 的 `group_columns` 参数统计原表上 1 至 4 列的实际组合。以行号 2 开始、列号 2 和 4 为例，`{"source":"S1","start":2,"group_columns":[2,4],"limit":30}` 会同时返回各组合次数和首行。它查的是原表显示值，包含未过滤行。必须再结合期间、剔除标志等规则判断业务范围。`complete=false` 时不能把返回的部分组合视为完整清单。旧服务器未声明 `source_profile` 时只提供逐页查证。

文件路径和密钥在生成分页前已被过滤。新服务对分片提供整包 SHA-256，Agent 拼接后核对。连接旧版服务时，若二次脱敏导致分页变短，Agent 只在脱敏标记存在、边界交叉核实通过且能解析完整对象时继续，隐藏的值不会被还原。


## 启动前只读检查

在原编制机上设置好 MCP 凭据，使用原服务地址、案号、账本目录和累计编制额度。以下示例假设已设置 `CASE_ID`、`AUTHOR_LIMIT` 和 `STATE_DIR`，服务地址为默认本机地址。跨机时给每条命令附上原来的 `--url` 和 `--allow-lan`。

```bash
.venv/bin/bonus-agent-worker --case "$CASE_ID" --check --author-limit "$AUTHOR_LIMIT" --state-dir "$STATE_DIR"
```

只读检查调用一次 `bonus_status` 并读取本地记录，不创建账本、不调用模型、不启动案卷。执行成功仅说明取到了状态，请查看 `notes`。核对下列字段。

| 字段 | 应怎样判断 |
| --- | --- |
| `status`、`round`、`controller`、`dispatch` | 当前阶段、轮次、谁负责编制、是否由常驻服务派发。内部编制案卷留在网页处理 |
| `same_code` | 为真时，服务启动时与本次检查读取的程序源码和内置配置一致。换行方式已统一，未比较运行依赖、外部配置、密钥与业务材料，也不等同于 Git 提交号。为空说明缺少一端版本，更新服务并重启后再查。正式审批仍核对完整执行版本 |
| `synchronized` | 为真时，两端累计回执一致。旧案尚未同步时，合计仅为根据原编制账本的估算。若缺原账本、回执冲突或服务端扣减算不平，检查不会给出合计余额 |
| `combined_used`、`combined_reserved`、`combined_remaining` | 分别是服务和编制合计已报用量、预留和余额，不含聊天。余额为零时不能再调用模型。没有设置总上限时该值为空。编制端仍受 `author_remaining` 限制 |

## 单案跟随

### 发起一次后等用户答复

对未启用常驻派发的外部案卷，如果答复已保存、状态为 `READY_TO_RESUME`，并已授权本轮核算，在同一台编制机执行以下命令。尚未开始的新案处于 `READY` 时用 `--start --stay`。

```bash
.venv/bin/bonus-agent-worker --case "$CASE_ID" --resume --stay --author-limit "$AUTHOR_LIMIT" --state-dir "$STATE_DIR"
```

`--stay` 允许这次命令发起一次操作，限首次观察到的版本。即使发送后丢失回执，连接恢复时也只核对当前状态，不会把上一次的启动授权用在新版本上。等待答复期间只查进度。用户在聊天或网页答复并触发下一轮后，原进程按服务返回的新运行编号接续。程序不会代选业务规则或批准总额。若用户只保存了答复，界面仍显示待继续，需要在界面发起一次继续。完成时核对汇总和导出所属的版本，返回下载位置与文件摘要。

### 只接手已经开始的任务

现有服务器尚未启用常驻派发时，可以让一个外部 Agent 跟随同一案卷，跨过业务答复和总额确认。确保没有其他客户端为这份案卷编制，沿用同一服务地址、账本目录和已授权的累计编制额度。在服务主机上使用已有的 MCP 环境变量，下面的命令默认访问本机。

```bash
.venv/bin/bonus-agent-worker --case "$CASE_ID" --follow --author-limit "$AUTHOR_LIMIT" --state-dir "$STATE_DIR"
```

跟随进程只接收已经开始的任务。等待用户决定时只查状态，无模型费用。保存答复后若页面仍显示“待继续”，由用户在聊天或网页发起继续。停止、失败、撤回授权或切回网页编制时，跟随进程退出，不会自动重试、替人答复或批准总额。保持进程运行直到完成。已启用常驻派发的服务使用 `--watch`。

`bonus_status` 和网页按当前步骤显示领取状态。运行中的 `worker_attached` 表示这一轮已绑定编制进程。等待编制时的 `node_claimed` 表示已取过这一步的材料，不能证明进程此刻仍在线。`waiting_seconds` 从服务提出任务开始计算，`remaining_seconds` 是这一步的剩余等待时间，查看状态不会延长时限。

### 查表时断线怎么办

例如模型已经要求读取某张表的第 7 行，网络在返回单元格时断开。编制进程仍在运行且已收到模型用量时，它会保留当前对话，重新核对案号、运行编号、节点和编制方式，仅重试读取。最多重试 5 次。若节点被替换、任务被撤回、用量待核实或等候时间不足，暂停旧节点。提交后未收到回执的情况仍按原提交记录处理。

如果电脑关机，未完成的对话会随进程消失。先查案卷状态和两边用量，再判断是否需要续算。案卷仍在运行时，用原服务地址和原账本目录接回任务。已显示等待 Agent 超时且没有待核实用量时，在原案卷发起一次续算。客户电脑经常休眠时，建议在服务所在机器上部署常驻进程。

账本按服务地址和案号分别保存。从内网地址切到本机回环地址会定位到另一份账本。切换机器或地址前先停止旧进程，并核实在途请求、已用额度和未收到回执的提交。请勿直接以原总额度创建新账本。
