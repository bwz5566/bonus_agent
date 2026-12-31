# 通用奖金计算 MCP

协议 `bonus-calculator/1`，规划工具使用 `bonus-plan/1`。服务提供版本化计划、证据整理、恢复建议、算式执行和报表。Agent 依据当前材料选择下一步并解释规则。MCP 不持有模型密钥，不自行调用付费模型，不审批或发放。制度变化时由 Agent 重新编写字段绑定和表达式。

## 单独运行

在 Python 3.11 或更新版本的虚拟环境中安装。后台服务的 `BONUS_MCP_TOKEN` 从受保护配置读取，使用至少 32 个无空格的随机 ASCII 字符。每个受信任的 Agent 单独部署或配置不同的隔离数据目录。不要在会话中传令牌。

```bash
python -m pip install -e ".[mcp]"
bonus-mcp --data "$HOME/bonus_calculations" --port 18080
```

可用 `python -m bonus_agent.mcp.server` 代替 `bonus-mcp`。仅监听回环地址。客户端连接 `http://127.0.0.1:18080/mcp`，使用 Streamable HTTP 和 Bearer 认证。无需创建网页账号、导入场景、安装模型或启动 worker。离开同机环境时由管理员提供受保护的代理，精确转发 `/mcp`，不要转发内部案卷路径。跨不可信网络应使用 TLS。

## 与独立网页同时运行

原服务的 `bonus-agent serve --data ... --host 127.0.0.1 --port 18080 --mcp-user ops` 也挂载相同的计算接口。此时独立网页仍需要自身的模型配置和已有核算账号。每次 MCP 请求重新检查账号是否还有 editor 权限。网页未启用 `--mcp-user` 时保持独立。两种启动方式选其一即可。

独立计算服务按数据目录隔离，与网页共用进程时按绑定的核算账号隔离。快照位于数据目录的 `calculator/`，存放原表值、引用、算式和结果。服务不会自动清理。凭据持有者可以访问该账号下已知编号的快照，请按工资数据保护、备份并按本单位保留期限管理。一个令牌只交给一个受信任的主体。

## 调用方法

| 任务 | 工具 | 返回内容 |
|---|---|---|
| 了解语法 | `bonus_capabilities` | 协议、算子、示例计划和分配方法 |
| 规划和续接 | `bonus_plan` | 目标、当前阶段、待答问题、原答复、缺失字段、建议工具、可续接的 plan_id |
| 输入和查证 | `bonus_import`、`bonus_inspect` | 表快照、原件摘要、单元格、组合计数与样例行 |
| 读原件 | `bonus_source` | 按草稿的文件代号读取文档段落、表格、图片位置、字段样本或原行 |
| 分步编制 | `bonus_draft` | 按名称补写或删除指标和核对项，可回读、局部修正、执行并保留旧版本 |
| 分项复算 | `bonus_rollup` | 分组小计、逐笔舍入和汇总后舍入对照、样例来源 |
| 计算 | `bonus_calculate` | 总额、原值、扣项、实际筛选条件、行数、结果编号 |
| 分配 | `bonus_allocate` | 每人归属、待分配、尾差和新的分配版本 |
| 追溯 | `bonus_read`、`bonus_trace` | 明细、排除行、规则来源、公式依赖、匹配行及单元格 |
| 核实审核意见 | `bonus_check_claims` | 只读复算，逐项返回适用数、缺值数、差异数与实例 |
| 对照 | `amount_reconcile`、`bonus_simulate` | 按舍入时点核对差额或试算不同费率 |
| 导出 | `bonus_export` | 计算底稿摘要、字节数和分页下载信息 |

### 不写专用程序，直接使用 Agent

本版增加了[按核算目标推进的用法与验收条件](mcp_outcomes.md)，现有 15 个工具名称保持不变。启用 [Python 模式](python-mcp.md)时额外提供 `bonus_python` 和 `bonus_python_impact`。此时新核算优先使用 Python，下面的工作稿编制步骤适用于传统表达式方案。

在已连接 MCP 的 Agent 中启用仓库的 `bonus-calculation` Skill。宿主上传原件并用 `bonus_draft` 建立版本后，Agent 可以按以下顺序使用 `bonus_plan`。示例中的版本和问题编号都需替换成工具实际返回值。

1. 传 `{"goal":"算本月配送费","revision":"原件版本"}`，保存返回的 plan_id。根据缺失字段、建议工具和原件编制。每次修订都用最新的 plan_id 和 revision 更新，旧版本仍可查。
2. 若单价缺失，传 `{"plan_id":"当前计划","questions":[{"source":"计价表第3行","question":"夜班每单按哪档？","impact":"有3单，按2元共6元，按3元共9元。"}]}`。把工具返回的 pending 展示给用户。普通 Agent 通过对话等待用户，MCP 不自行发送消息。
3. 使用刚返回的计划编号，传 `{"plan_id":"带问题的计划","answers":{"待答编号":"每单按2元"}}`。只登记对应问题的答复。只传 plan_id 可恢复该版本。计划记录的是调用者报告的文本，不具备身份或审批证明效力。
4. 根据答复修订算式、重新核算。核对分项、舍入、输入范围和目标口径后，再按结果编号导出。试算基数和已审批金额应分别识别。

接入通用模型客户端时，`view=agent` 可返回本轮证据、规划指引与可用工具范围。宿主传 `available` 和自上次同步以来的完整 `events`，核对返回的 `event_count`。只允许用户、助手、工具调用及回执，不可传系统指令、凭据或附件分片。若响应含 `frame_id`，按 `next_offset` 取余下的分片，拼接后验证 SHA-256，再解析 UTF-8 JSON。不同用户使用隔离的存储和凭据。同步的对话、计划和证据也属于敏感业务资料。

### 在聊天中下载 Excel

文件由哪个站点保存，下载地址就用哪个站点。不要把 MCP 令牌放入链接。

* 奖金服务直链使用 `BONUS_PUBLIC_WEB_URL`，例如 `https://bonus.example.org`。只填浏览器可访问的网站根地址，不加 `/mcp`。重启后 `bonus_export` 返回的 `download_link` 与 `download_url` 都是完整网址。用户仍需登录奖金网页。代理若仅开放 MCP，请使用附件方式。
* 只有相对路径时，通用计算器把它放在 `download_path`，供同站程序使用。未设置根地址时不返回 `download_url`，旧客户端应优先取 `download_link`，没有时按下文分页取回文件并验证 SHA-256。
* Open WebUI 独立复核函数会把核对过的字节保存到当前用户的附件中。运行 `python tools/build_openwebui_pipe.py bonus_verified.json --webui-url https://chat.example.org` 生成导入包。替换为实际聊天站点的根地址，含非默认端口。省略参数时使用站点的 `WEBUI_URL`。聊天附件使用该站点的完整 `/api/v1/files/{id}/content?attachment=true` 地址，下载仍需对应账号权限。

连接成功后，用官方 Python SDK 的客户端或项目 `MCPTransport` 做本机验收。示例完全虚构，不产生模型费用。

```python
import asyncio, base64, hashlib
from pathlib import Path
from bonus_agent.agent_transport import MCPTransport

async def demo():
    async with MCPTransport("http://127.0.0.1:18080/mcp") as c:
        spec = await c.call("bonus_capabilities")
        assert spec["protocol"] == "bonus-calculator/1"
        total = await c.call("bonus_calculate", plan=spec["example"])
        assert total["total"] == "28.00"
        check = await c.call("bonus_check_claims", result_id=total["result_id"],
                             claims=[spec["claim_check"]["example"]])
        assert check["status"] == "matched" and not check["reviewed"]
        # 只试算示例，不进行审批。正式工作按用户确认的范围进入人员分配。
        result = await c.call("bonus_allocate", basis_id=total["result_id"],
                              allocation=spec["allocation_example"])
        people = await c.call("bonus_read", result_id=result["result_id"], view="people")
        assert people["items"][0]["amount"] == "28.00"
        data, offset = bytearray(), 0
        while offset is not None:
            part = await c.call("bonus_export", result_id=result["result_id"], offset=offset)
            data.extend(base64.b64decode(part["content_base64"]))
            offset = part["next_offset"]
        assert hashlib.sha256(data).hexdigest() == part["sha256"]
        with Path("demo-bonus.xlsx").open("xb") as output:
            output.write(data)

asyncio.run(demo())
```

### 数据、表达式和边界

- 表格用 UTF-8 CSV 或 XLSX。直接 MCP 的 HTTP 请求体上限 6 MiB，较大表格可经网页直传，单文件至多 50 MiB。解析上限为 200 万个单元格。保留空行位置，整行空白不进入表绑定。请选择原始输入列。绑定源公式或错误值时要求补原始数据或重建表达式。DOCX、PPTX、UTF-8 TXT 和 Markdown 以文档形式导入，保留正文及支持的表格内容。嵌入图片仅返回位置和摘要，须另行核查。PDF 和独立图片须由宿主处理。参见[普通 GPT 调用](native-mcp.md)。
- 明确给出 period、tables、population、metrics、amount 和汇总 digits。期间支持月、季度、年度、起止区间。用 `where` 选定入账期间。按唯一的 month 型分组键计算时，引擎会加入核算期条件，明确选择了其他入账日期的除外。查看 `effective_population` 核对真实范围。
- `keys` 支持组合键、整批和逐行。用 `query` 聚合、按多个字段跨表关联、过滤、判断存在和检测重复，`ref` 引用上游指标，`op` 表达算术、条件和日期关系。阶梯显式声明整档或累进、端点和负值策略。对精度敏感的数字传十进制文本，表达式常量用 `{"num":"0.125"}`。舍入为四舍五入，半分向远离零的方向进位。正负金额均检查有理数和十进制结果。
- 通过 `tables` 内的 `{"result_id":"上一步编号","view":"objects","fields":{"person":{"kind":"id","column":"key.staff"},"pay":{"kind":"money","column":"alloc"}}}` 将上一步产出当作中间表。可进一步计算累计、封顶、不同口径的奖金包和员工汇总。单步最多 200 个指标，嵌套聚合请拆成中间表。
- 如需扣款，给出总额和扣后净额指标、扣留指标到报表名的映射。引擎验证逐笔资金闭合，净额到可分配额只允许明确舍入。分配重读原计划并确定性复算，发现原值变化拒绝分配。本次仅替换名单时沿用原总额编号，重复计算不会触发模型或改变已存版本。
- 返回 `invalid` 时查看错误类型、对象、来源位置、原始条件和问题字段。先验证反例，再修本阶段。修改计算依据会生成新编号。所有结果均有 `reviewed=false`。业务结论、待确认问题和用户授权在 Agent 侧处理。无相应算子时应明确报告能力缺口，不得给出假定的最终金额。
- 结果分页从 offset=0 开始，到 next_offset 为 null 结束。有源数据引用的方案可用 `bonus_read(view="plan")` 顺序拼接 JSON 分片。单条明细超长时缩减字段，或改用底稿查看。
- Excel 用于复核。对象、人员、分配及表达式按快照写入，汇总含 Excel 求和舍入公式和权威金额文本。超过 Excel 有效精度的数字按文本保留。复杂计算表达式保存在计算方案页，不能在 Excel 中通过改动源表自动重算整套规则。

## 如何核实审核意见

公共 MCP 有 15 个工具。检查 `bonus_capabilities.planning`、`bonus_capabilities.workpaper`、`bonus_capabilities.claim_check` 及实际工具清单。只读核对接收 `plan` 或 `result_id` 其中一个。它复算原计划并返回证据，不存新结果，不调用模型。核对分配明细 `records` 或人员汇总 `people` 需要已有的分配结果。默认核对 `objects` 中的每个计算对象。

`bonus_capabilities.source_columns.view` 为 `bindings` 时，使用 `bonus_read(result_id=当前编号, view="bindings")` 分页查询该版本绑定的原文件列。每行列出阶段、表别名、分表序号、原件、工作表、表头行、行范围、字段、列号、原表头、类型和单位。分配版本同时返回基础计算和分配的文件列。内联数据与中间结果的来源查看 `view="plan"`。该查询不返回业务明细，不改写结果，不审批金额。

例如一份工时表按月份横排。先核对实际读取的列号和月份表头，再检查当期人员和工时范围。原表回读只能证明实际选列。需要证明工时或金额时，应另查明细与独立算式。

每次可给出 1 到 12 项独立关系。以下是“单价是否漏乘”的一项核对，字段来自上面的虚构计划。

```json
{"id":"unit-price","source":"计件规则第 2 条，每件 3.5 元",
 "actual":{"ref":"amount"},
 "expected":{"op":"mul","args":[{"ref":"units"},{"num":"3.5"}]}}
```

`when` 可限定适用条件，省略时检查所有行。先由 Agent 根据本批原文推断待核对关系，再查实际算式。不得用待核对值本身或参考答案作预期值。计算器验证数值关系，原文的真实性、适用期间、条件是否充分由 Agent 与使用者核实。

| 返回值 | Agent 应向用户说明的内容 |
|---|---|
| `matched` | 在哪些记录中没有发现这项差异。审核仍需判断核对关系是否切中疑点 |
| `counterexample` | 差异记录数、示例对象、实际值、预期值及可算出的差额 |
| `not_covered` | 缺哪些值或没有哪些适用对象。不能据此判定审核错误 |
| `invalid` | 工具哪个输入或表达式不可用，本次没有得到有效核实结果 |

调用方收到 `interaction`、协议错误或业务异议时，应立即通知使用者并保留上下文。用 `issue_id` 标记问题，显示来源、影响和例子。仅进行只读核实，请本人确认后再修订、重试或继续。服务本身不会发起聊天，也不记用户同意。接入示例见 [Open WebUI](openwebui_agent.md)。

## 从旧服务迁移

1. 在旧版先结束或明确暂停现有任务，保存原件、审批和结果。不要将未核实余额的费用请求转入新的计算任务。
2. 普通新部署只启用通用 `/mcp`。即使环境里还留着 `BONUS_AGENT_DISPATCH=1`，公共接口也不会变回案卷工具。停止旧 worker 后刷新工具缓存，按 [Open WebUI 接入](openwebui_agent.md) 更换提示词和直传工具。历史案卷留在独立网页。旧案卷编号不能当作新结果编号。
3. 仅还需维护旧案卷时，给服务和旧 worker 单独配置 `BONUS_CASE_BRIDGE_TOKEN`，与公共计算令牌和用户确认令牌分开。只允许本机访问 `/internal/cases/mcp`。不配置该变量就没有这条路由，旧确认接口也不启动。旧的工作进程脚本只服务历史案卷，不能用来安装新版聊天 Agent。
4. 业务审查由宿主 Agent 完成。项目提供 [Agent 技能](../.agents/skills/bonus-calculation/SKILL.md) 和 [可编程参考客户端](../bonus_agent/calculation_agent.py)。宿主注入编制与审核两个调用，自己保管审核记录、确认版本和调用额度。审核回执只存在于客户端实例，重启后需要重新核实，MCP 无法自行代签。

### 验证

```bash
python -m pip install -e ".[agent,mcp,dev]"
python -m pytest -q tests/test_calculator_generic.py tests/test_calculator_agent.py tests/test_calculator_protocol.py tests/test_openwebui_uploader.py
```

覆盖真实本机 HTTP 和 MCP 客户端、虚构表格、试算修订、跨表关联、边界、舍入、按人分配、权限和 Excel 回读。模拟模型输出用于验证调用协议，模型理解能力和真实业务口径需要另外验收。

## 从 Open WebUI 直接提交原件

选择「奖金核算与独立复核 1.1.0」或更新版本，启用奖金核算 MCP。将制度和业务表格附在同一条消息里，直接说明要算什么，例如「按附件算今年第一季度的工单补贴总额」。支持 xlsx、csv、docx、pptx、md 和 txt。也可单独上传一个不含目录的 ZIP。已有带 `input.json` 和文件指纹的核算包仍可使用。只想本地检查格式时，随文件发送「检查附件」，不会调用模型。

直接上传时，站点按本人本条消息登记原件、原话和逐文件摘要。Agent 根据材料核对请求、期间和奖项。无法确定时会指出具体原文并提问。用当前问题的「补充 问题编号 你的答复」回应，无需重传。发送「进度」查询状态。续算时检查原件和答复版本。更换文件请另开对话。只核算总额时，独立复核通过后即可下载 Excel。人员试算仍须明确确认对应总额版本。

站点管理员若需给已有对话单独授权一次测试，可在构建时同时指定 `--case-chat` 和 `--case-tokens`。使用独立的累计账本，按用户与对话隔离，升级保留历史记录。请勿和旧的 `--budget-grant` 混用。普通构建默认沿用站点原有账本。请求使用量未知时先核实，不能靠重装重置。

## Open WebUI 的只读查证

当编制或复核准备提问时，Agent 可回查原件里的填写说明、原题、原答复和相关段落。原模型须逐字引用对应答复、解释适用范围、重新提交完整任务结果并通过该步校验。题意不明、原件冲突、无有效答复时保留问题。聊天中的口径补充与原件查证分开记录。

如果找到填写内容后仍需确认，模型要引用本题答复，解释尚存的疑点并写清需要本人决定的事项。例如原答复写了“按实际签收月份”，同一工单跨月分批签收时，还要确认按哪次签收归属。程序按原件编号和全文检查引文，核对通过后才展示这条解释，原问题和已有例子一起保留。复查记录中只有确认请求的旧案不会补造理由，也不会仅因提示词升级而再调用付费模型。

委托查证时，查证助手若询问原件中已有文字答复的问题，系统将询问和已查证的事实一并交还发起方。原模型需要核实填写方式、引用原答复并重新完成原任务。独立复核的异议、尚未解决的工具错误及相互冲突的意见仍需单独处理。旧案恢复时，还要核对原请求、查证过程和待答问题是否一致。

已读的材料页可以和未读页一起请求。系统按本案目录核对页号和原文编号，同一页只提供一份。若有编号找不到，会提示具体编号，不能将缺页当成没有这条规则。没有新证据时，反复读取相同内容会停止。旧版因重复读页而中断的案卷，先校验原提问及查证历史，再按本版原件补读请求中的全部页。

Open WebUI 在发送前为请求正文、完整回复上限和额外开销预留用量。如果独立复核的请求超过余额，会尝试将结构相同的样本按列排列，重复的字段名只传一次。所有原始值、顺序、字段来源与回复上限保持不变，按实际发送内容重新预留。余额仍不足就停止。已经发出的请求和用量不明的请求不会触发此处理。

若旧版尚未生成计算方案，且原问题仍待本人答复，可在原对话输入 `复查原件 问题编号`。模型只对同一份原件和同一个请求进行复查，复用已有数据查证记录。该操作不会新增财务口径、改写原文件或确认总额。

Word 原件可以按编号查结构。例如 `result=word('R5')` 返回对应独立段落的原文、段内控件及复选框状态、加粗片段数和文档的复选框总数。读取前核对文件指纹和段落位置。表格、跨行段落等未能逐字对照的内容不报告结构。格式只作为核对依据，不能仅凭加粗或缺少勾选推断答案，也不能用读过规则段落来证明全表零命中。

旧版只记录了待确认、没有具体理由且未核查过结构时，经办人可用 `复查结构 问题编号` 单独发起一次结构核实。原模型必须逐字引用原答复，说明适用范围并通过原任务校验。若仍需确认则沿用原问题。普通续算或查看进度不会启动这次复查，不会写入经办人答复或审批金额。

编制和独立审核都能请求重新查阅原文、检查原表、编写 Python 数据查询或按页读取结果。调查在 Agent 进程内进行，MCP 仍提供导入、确定性计算、核对和导出工具。调查脚本不能写入正式计划、替人答复或审批金额。

- `calculation_python.Inspector` 解析受限 Python 语法树，逐节点解释允许的运算。只读 `rows` 通过本次绑定的别名和列读取原件，校验文件指纹。可在内存中创建索引和分组。缺少来源、字段未绑定、类型无效、修改原行、导入模块、任意属性访问及超出资源范围都会返回查证反馈。
- `calculation_research.research` 保存问题、查询代码、实际读取列与行数、完整结果、模型判断和反馈。大结果首屏带有 `payload_id` 和页数，后续用 `page` 请求读取。超过单次可保存容量时拒绝结果，不能把不完整内容当作查证成功。
- 编制人和审核人也能在当前任务用 `evidence_request` 的 `reason` 和 `code` 自行查证。结果回到同一个模型和步骤。只填 `reason` 仍可发起协作调查。查证操作和同意结论不能混在同一条回复里。
- 后续阶段收到的 `case_checks` 和 `allocation_checks` 若有分页，可凭其中的 `payload_id` 和 `page` 继续读取。程序只接受本步已附带的记录，向对应阶段的原始存档核对首屏、页数和完整数据指纹。缺页或内容变动时暂停，禁止用其他案卷或其他版本的结果补齐。
- Agent 模式按原顺序逐条查证选表疑点和审核异议。单次查询仍有字段和资源上限，查证次数和疑点总数不设固定上限。每次查证消耗本案原有预算，重放时复用相同输入下已经保存的结果。
- 当前任务已提供标量表达式时，可用 `trial('指标代号', M依赖字典, K键字典)` 逐个试算。代号和表达式取自当前步骤，模型只能提供模拟输入。例如对公式 `M.cost / M.units` 分别输入正常数量和 0，返回计算值和明确的零分母错误。试算单独记录条件、输入、计算值或错误，不检验跨表查询或阶梯表，不代表原件实际命中、口径批准或金额放行。
- 新的证据可以继续查。重复相同方案且没有新证据时会暂停。模型用量上限、单次程序资源限制、原件和授权校验仍然生效。编制和审核可以用不同形状的结果交叉核对，显式报告的非零命中不得按未命中放行。
- 主表跨行分组的预查可能包含最终被剔除的行。正式交付前重读原件，按本次结果的剔除行号复查，将保留行数、剔除范围和冲突结果与回执一并校验。逐行互斥或参考表冲突仍在取数时处理。
- 在原对话使用 `补充 问题编号 具体内容` 记录新业务依据并建版。技术重放使用 `复查原件 问题编号`，只适用于有可验证检查点的未答复问题。两个操作都不会确认总额。模型无权从对话历史或参考结果自动取得审批。

### 范围复查与报表核验（Open WebUI 1.0.16）

先更新 MCP，再从同一提交构建并导入网页函数。服务端的 `bonus_capabilities` 需要返回 `membership.protocol = population/1`。连接的工具数不变。首次切换可用 `检查连接` 验证虚构样例和附件，无需调用编制或审核模型。协议不匹配时，请刷新连接的工具定义并核对服务进程版本。

```bash
python tools/build_openwebui_pipe.py bonus_verified_1016.json
```

直接上传的 Word 或 PPT 含图片时，系统按相同图片合并位置，给出本人可查看的原图或原件位置。核实后按页面提示说明是否影响核算，或逐字补充影响核算的内容。图片答复只适用于这批原件，不会确认总金额。

构建时可用 `--webui-url` 指定浏览器使用的站点根地址。导入后仅管理员账号可在非临时会话中使用。新版本沿用同一账号的用量账本、原件和对话进度。旧版可保留用于查阅。切换版本前先结束本次正在运行的请求。

1. `bonus_check_claims` 选 `view="population"`、`claims=[]` 并只传一个 `plan` 或 `result_id`。返回只读观察记录，覆盖方案、实际筛选条件、物理行、取值、入选或排除、分组和行数。它不能替代审核。Agent 在已绑定原件上复演，核对服务端返回值。正式结果还要核对保存的项目与排除行。
2. 两个模型都可通过 `population("included", "字段代号")`、`excluded` 或 `all` 取行，按 `_loc`、`_group` 和 `_included` 追查。具名表保留绑定原行，`$project` 和 `$population` 只取已入选行。审核人须引证原文，独立提出可执行条件，逐行核验漏计、多计，再复判。核对范围通过不能证明金额正确。
3. 在原会话发送 `复查范围 问题编号` 只重开未答复、未确认、保有原异议的计算前检查点。原问题保留，必须逐项处理。业务口径变动仍走新答复。比对失败、凭证变化或缺失时暂停，不自动改变口径。
4. 导出需核对结果号、每段长度及连续性、整份文件大小和 SHA-256。分月人员矩阵按自身表头和项目月份读取，逐人逐月核对分配原值以及全期金额。按制度额外列出的零余额去向只用于展示。发送 `进度` 可区分活动请求、暂停和上次运行中断。

### 回归

```bash
python -m pytest -q tests/test_calculation_inquiry.py tests/test_calculation_director.py tests/test_review_sources.py tests/test_webui_host.py tests/test_webui_receipts.py
```

验收时分别记录编制和独立审核的实际查证次数、是否复用原件及答复、是否有人工干预、服务端用量和对应工作簿指纹。保留旧结果与真实运行的区别。
