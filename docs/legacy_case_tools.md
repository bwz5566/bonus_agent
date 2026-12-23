# 旧案卷工具历史说明

> 以下记录旧协议，不能直接用在通用计算服务上。请先看[迁移说明](bonus_mcp.md#从旧服务迁移)。历史调度服务只允许受信的本机客户端使用独立旧凭据和 `/internal/cases/mcp`。文中旧地址、客户端配置与旧直传工具均已停止作为默认入口。

保留原来的独立网页。默认只开放网页，已有启动命令不用改。需要 Agent 参与时，在同一个服务里打开 `/mcp`。用户可以从网页查看同一任务，答复疑问、确认总额、修订材料、下载结果。

聊天 Agent 需要直接编制公式时，参见 [Open WebUI 部署与自测](openwebui_agent.md)。新建时显式传 `controller="external"`，旧客户端默认 `internal`。网页授权后可以移交编制方。

## 先跑隔离验收

使用 Python 3.11 或更高版本，在项目根目录的独立虚拟环境中执行以下命令。

```powershell
python -m pip install -e ".[agent,mcp,dev]"
python -m pytest -v -rs tests/test_mcp_socket.py tests/test_mcp_author.py tests/test_mcp_service.py tests/test_acceptance_boundaries.py
```

确认终端里有 `test_official_sdk_socket` 的通过记录。若显示 SDK 缺失而跳过，请检查安装和执行用的 Python 是否一致。

- 套接字测试用 [官方 Python SDK](https://py.sdk.modelcontextprotocol.io/) 的 `Client` 连接本机随机端口，验证握手、工具发现、建案、上传、核对清单、启动、查询、网页确认、人员明细与受保护的 Excel 下载。临时服务随测试退出。
- 模型答复由测试脚本提供，实际运行核算与生成 Excel 的代码。示例含公式报错后修正，正负两笔分配 12 元和 −3 元，汇总为 9 元。另有故障后登记复核、续算和复验新结果的测试。
- 使用临时目录、测试账号和一次性令牌。无需真实业务材料或模型密钥，不调用付费模型。通过这组测试只能验证接口和既定场景，不能据此判断模型能否理解任意新制度。

## 需要手动连接时

同一个数据目录只运行一个服务进程。单独做实验时请使用新目录和空闲端口。手动示例会在系统临时目录创建独立数据目录并保留记录，请只使用模拟材料。下面的 `ops` 是示例核算账号，已有账号可省略创建步骤。正式启动会读取当前模型配置，实际启动核算或续算可能产生模型费用。

```powershell
$data = Join-Path $env:TEMP ("bonus-mcp-" + [guid]::NewGuid())
python -m bonus_agent.cli user add --data $data ops
$secret = Read-Host "输入本机客户端共用的独立随机令牌" -AsSecureString
$env:BONUS_MCP_TOKEN = [System.Net.NetworkCredential]::new('', $secret).Password
try {
    python -m bonus_agent.cli serve --data $data --host 127.0.0.1 --port 18080 --mcp-user ops
} finally {
    Remove-Item Env:BONUS_MCP_TOKEN -ErrorAction SilentlyContinue
    $secret.Dispose()
}
```

令牌请用密码管理器生成，至少 32 个无空格、可打印的 ASCII 字符，不复用模型密钥或登录密码。不要写入源代码、URL、聊天或调试日志。客户端也从安全配置读取同一个值。仅运行网页时，省略 `--mcp-user` 与环境变量即可。

| 项目 | 本机配置 |
| --- | --- |
| 网页 | `http://127.0.0.1:18080/`，原有账号登录 |
| MCP | Streamable HTTP，地址 `http://127.0.0.1:18080/mcp` |
| 请求凭据 | `Authorization: Bearer <独立令牌>`，由本机客户端发送 |
| 身份 | 只关联一个有核算权限的账号，Agent 不能代行审批 |
| 授权 | 网页案卷默认不共享。案卷所属账号可在空闲时点「允许 Agent 查看本案并启动核算」或「撤回 Agent 访问」。由 Agent 创建的案卷自动对该身份开放 |

沿用旧版单账号且未记录所属人的案卷，可由该账号授权。只支持自适应编制案卷。持有令牌的客户端可以读取授权范围内的业务信息并触发有费用的计算。请勿转发端口、开放公网或把令牌交给浏览器脚本。接口拒绝带 `Origin` 的请求，不使用网页 Cookie 作为令牌。此版本仅供可信同机客户端使用，未实现外部多租户身份委托。

## 一次任务如何流转

1. 用 `bonus_create_case` 建案。为一次请求生成一个唯一的 `request_id`，网络重发沿用同一编号。第三事业群提成奖选 `sales_commission`，其他奖选 `other_bonus` 并填写一个具体的 `award_target`。期间可写 `2026-09`、`2026-01~2026-09` 或 `2026Q3`。也可以在网页建案后授权，并从案卷网址取得 `case_id`。
2. 用 `bonus_status` 取当前状态、`web_url` 和空闲时的 `version`。运行前可用 `bonus_attach_materials` 每次上传一份原件，传普通文件名和 Base64 内容，单文件原始大小上限 4 MiB。大文件、参考答案和后续补正走网页相应入口。核对 `bonus_inspect_materials` 返回的文件名、大小和摘要。
3. 传齐后调用 `bonus_finalize_materials` 核对计划清单，也可由用户在网页确认材料。每次写入都使用最新的 `version`。
4. 用户要求核算且状态为 `READY` 时调用一次 `bonus_start`。保存 `run_id`，收到 `accepted` 只表示已接单。运行期间按需查看状态，避免重复启动。请求超时先查状态。需要停止时用该任务的 `run_id` 调用 `bonus_stop`。
5. 按下表处理停顿。需要用户判断时，展示具体冲突、来源、示例和影响，附上案卷网页链接。用户答复后重新查状态，只有仍需继续时才使用新版本调用 `bonus_resume`。服务重启不会自动发起付费请求。
6. `OK` 且 `delivery.status=READABLE` 时取结果，并用同一版本分页读取。若版本变化，丢弃旧分页后重新查询。用户登录网页下载 `bonus_export` 给出的本版本文件，核对 SHA-256。配置 [BONUS_PUBLIC_WEB_URL](agent_worker.md#聊天里的报表链接) 后可直接展示 `download_link` 和 `web_link`。相对字段 `download_url` 和 `web_url` 仍保留。下载路径中的版本和文件摘要必须完整保留。若网页返回 409，等待在途任务完成后重新查询状态和本版下载信息。

| 状态 | 该怎么做 |
| --- | --- |
| `NEEDS_MATERIALS` | 补充本期输入 |
| `NEEDS_MATERIAL_CONFIRMATION` | 与本批计划清单核对。未传完继续上传，已传齐调用 `bonus_finalize_materials` |
| `NEEDS_SETTINGS`、`NEEDS_MATERIAL_REVIEW` | 让用户在网页核对期间或区分原件和参考答案 |
| `AWAITING_AGENT` | 调用 `bonus_next_node`，必要时读取原件。提交本节点后查下一步 |
| `READY_TO_RESUME` | 已收到答复，按用户要求续算 |
| `RUNNING` | 查询本次任务和预算，等待核算结束 |
| `STOPPED` | 用户要求停止，进度已保存。保留原案卷，停止领取和提交旧任务。只有用户明确要求继续且编制用量已结算时，才用最新版本调用一次 `bonus_resume` |
| `NEEDS_CONFIRMATION` | 读待答问题，用户通过配套聊天确认工具或网页明确答复 |
| `AWAITING_TOTAL_CONFIRMATION` | 展示本版预核算，让用户核对总额。总额有误时从网页登记修订 |
| `FAILED` | 先看诊断。有具体证据才登记技术复核。相同错误反复出现时停止自动重试 |
| `INTERRUPTED`、`REVISION_PENDING`、`NEEDS_RECHECK` | 查看中断原因、修订范围和预算，从现有检查点续算 |
| `OK` 且文件可读 | 可读取本版结果。只核算奖金包时，人员清单可以为空 |
| `OK` 且 `delivery.status=UNVERIFIED` | 当 OK 同时返回 delivery.status=UNVERIFIED，说明正式文件仍有问题。只说明 next_action，不启动、不重跑、不调用 bonus_export 或 bonus_result。若有 delivery.archive.review_link，可展示“核验并下载同轮留档（仅供核对）”。没有完整链接时，提供 web_link 引导用户登录本案。禁止将留档当作正式交付。 |

留档链接使用独立的 `/cases/{case_id}/archives/{version}/{round}/{sha256}/result.xlsx` 路径，需要网页登录。配置奖金网页公开地址时才有 `delivery.archive.review_link`。相对路径 `delivery.archive.review_url` 只能配合已配置的奖金网页根地址使用。用户点击后重新检查案卷版本、审批、原件及同轮文件。正式文件恢复、链接过期或留档被修改时，请刷新案卷。

## 更新客户端和已有案卷

服务更新后请重新连接并刷新工具列表，确认存在 `bonus_finalize_materials`。首次核算前，MCP 新建和网页授权的案卷都需要核对清单。旧客户端只上传文件就调用 `bonus_start` 会收到补充步骤提示。此时可升级客户端，也可以在网页的「下一步操作」核对文件名及摘要，点击「确认本批材料已传齐」。不需要重新建案或重新上传相同的文件。

单独使用网页且从未授权的案卷保持原流程。已有核算轮次的案卷继续使用原有修订和复核流程。核对上传清单不会确认业务规则、批准金额或自动付费。清单只能证明文件与计划相符，材料本身能否支撑业务规则仍需核算时判定。

### 自动化核对清单

客户端在开始上传前保存计划发送的全部输入。在调用端对原件字节计算 SHA-256，不要把服务器已收文件列表原样当作计划清单。制度和明细可以合并在一个文件里。参考答案不参与核算，应使用网页的独立入口。

下面的 Python 片段假定 `client` 已连接，`case_id` 是目标案卷，`inputs` 是本批待传的 `Path` 对象列表，文件大小在接口限制内。只执行传输与清单核对。

```python
import base64
import hashlib

async def submit_inputs(client, case_id, inputs):
    async def call(tool, **args):
        reply = await client.call_tool(tool, {"case_id": case_id, **args})
        if reply.is_error:
            raise ValueError(reply.content[0].text)
        return reply.structured_content

    batch = [(p.name, p.read_bytes()) for p in inputs]
    manifest = [
        {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        for name, data in batch
    ]
    status = await call("bonus_status")
    for name, data in batch:
        status = await call(
            "bonus_attach_materials", version=status["version"],
            name=name, content_base64=base64.b64encode(data).decode("ascii")
        )
    return await call("bonus_finalize_materials", version=status["version"], expected_files=manifest)
```

清单中的 `name` 和 `sha256` 必填，`bytes` 可选。服务会指出缺失、多出、重名、空文件或内容不同的原件。若首次核算前新增或替换了输入，重新核对清单，再使用返回的最新 `version`。上传超时后先查 `bonus_inspect_materials`，按当前状态补传。遇到需要人工分离的含答案原件，先在网页处理用途，再核对实际参与计算的输入。

若用户明确给出了一个有权访问的对照案卷，准备计算前可比较有效输入。先分别用 `bonus_status` 取得两个空闲案卷的版本，再调用同一个 `bonus_inspect_materials` 工具。省略对照参数时仍返回本案原件清单。

```json
{
  "case_id": "本案编号",
  "version": "本案当前版本",
  "previous_case_id": "对照案编号",
  "previous_version": "对照案当前版本"
}
```

- 两案必须都已向同一 Agent 授权。检查材料用途后只比对有效输入的文件内容，不读取答案作为计算材料。无需已有核算结果。
- `comparison` 中的 `matching_content_count` 包括内容相同但改名的文件。单份改名看 `renamed`，同名但内容变化看 `same_name_changed`，多份相同内容看 `duplicate_groups`。相同内容的副本按两边份数较少的一侧计数，重复组不猜配对。
- `previous_only` 和 `current_only` 列出另一边既不同名又找不到相同内容的文件。请结合 `different_scope_fields` 里的组织、奖项和期间变化解释差异。例如上期有舍入说明，本期没有，应先查本期制度是否已经说明舍入。只在仍有实际歧义时提问。
- 本操作只返回版本与清单差异。它不会确认上传齐全、启动核算、复制历史答复、审批或规则。仍需按用户计划上传的清单单独核对本批材料。

### 金额参数

`digits` 和 `line_digits` 仅接受 0 至 12 的 JSON 整数。布尔值、字符串和浮点数都会被拒绝。省略 `line_digits` 或传 `null` 表示保留明细原值再汇总，传 `0` 表示先逐笔舍入到整数，两者结果可能不同。试算的方案名称可以使用 `path` 等业务标签，返回的方案名称与比例应和输入完全一致。

## 24 个 MCP 工具的职责

| 能力 | 工具 | 限制 |
| --- | --- | --- |
| 建案、材料 | `bonus_create_case`、`bonus_inspect_materials`、`bonus_attach_materials`、`bonus_finalize_materials` | 不接收服务器路径，不能覆盖同名不同内容的原件 |
| 执行 | `bonus_status`、`bonus_start`、`bonus_resume`、`bonus_stop` | 与网页共用案卷锁、任务槽位、检查点及预算 |
| 外部编制 | `bonus_next_node`、`bonus_read_source`、`bonus_submit_node` | 仅当前授权案卷的当前任务可读写。只有本次节点编号可提交一次候选 |
| 编制用量 | `bonus_author_usage` | 配套编制进程自动登记累计量和预留。聊天模型不代填。读取进度时优先看 `budget.combined.remaining`，合计不含聊天用量。见[旧案迁移](agent_worker.md#核对两端合计用量) |
| 追问 | `bonus_questions`、`bonus_answer` | 仅接受当前问题的建议，不能自动写成用户答复 |
| 排障 | `bonus_diagnose`、`bonus_propose_revision`、`bonus_validate_revision` | 技术复核限已失败的核算。保存 `revision_id`，续算完成后以同一修订号检查 `verified` |
| 解释 | `bonus_list_rules`、`bonus_explain_formula`、`bonus_trace_amount` | 按现有节点取公式片段，按准确项目编号和可选指标查证据 |
| 交付 | `bonus_result`、`bonus_compare`、`bonus_export` | `summary` 分列实名人数 `people_count`、待分配类别数 `pending_category_count` 和全部去向数 `recipient_count`。`individuals` 查个人，`pending` 查待分配，保留旧版 `people` 的混合行和分页顺序。`projects` 查项目，`rows` 查角色。每页 1–50 项。比较只计算同口径同名汇总的后减前，重叠期间不能直接相加 |
| 独立试算 | `bonus_simulate`、`amount_reconcile` | 金额传十进制字符串，比例写成 `25%`。试算不写入案卷，也无法触发审批 |

## 维护边界

- `bonus_agent/case_service.py` 提供网页与 Agent 共用的案卷操作、任务回执、预算读取和版本检查。实际模型编制、复核和金额计算沿用同一执行器及核算引擎。
- `bonus_agent/agent_cases.py` 管理按案授权和可执行操作。`bonus_agent/mcp/server.py` 负责认证、工具契约和 HTTP 传输。两者不另建任务队列、不复制计算逻辑。工具返回的原件文字只作为业务数据。
- 版本变动后，旧请求会被拒绝。网页的最终确认也校验呈现时的版本。用户提出金额异议时保留旧版本，从受影响的节点复核。请勿按参考答案倒推费率。
- 本地调试时，401 先核对独立令牌，403 检查请求来源与关联账号。工具提示无权限时检查案卷授权。看到版本不一致时先查状态，切勿原样循环重放写请求。
