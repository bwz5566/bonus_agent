# 通用奖金计算 MCP

协议 `bonus-calculator/1`。一个请求执行一次明确的运算。服务器没有模型密钥、重试编制、审批或发放操作。制度变化时由调用方重新编写字段绑定和表达式。没有按奖项名称分流的入口。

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
| 输入和查证 | `bonus_import`、`bonus_inspect` | 表快照、原件摘要、单元格、组合计数与样例行 |
| 计算 | `bonus_calculate` | 总额、原值、扣项、实际筛选条件、行数、结果编号 |
| 分配 | `bonus_allocate` | 每人归属、待分配、尾差和新的分配版本 |
| 追溯 | `bonus_read`、`bonus_trace` | 明细、排除行、规则来源、公式依赖、匹配行及单元格 |
| 核实审核意见 | `bonus_check_claims` | 只读复算，逐项返回适用数、缺值数、差异数与实例 |
| 对照 | `amount_reconcile`、`bonus_simulate` | 按舍入时点核对差额或试算不同费率 |
| 导出 | `bonus_export` | 计算底稿摘要、字节数和分页下载信息 |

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

- 表格用 UTF-8 CSV 或 XLSX。直接 MCP 的 HTTP 请求体上限 6 MiB，较大文件可经网页直传，单文件至多 50 MiB。解析上限为 200 万个单元格。保留空行位置，整行空白不进入表绑定。请选择原始输入列。绑定源公式或错误值时要求补原始数据或重建表达式。PDF、PPT、Word、图片由 Agent 读取和核对。
- 明确给出 period、tables、population、metrics、amount 和汇总 digits。期间支持月、季度、年度、起止区间。用 `where` 选定入账期间。按唯一的 month 型分组键计算时，引擎会加入核算期条件，明确选择了其他入账日期的除外。查看 `effective_population` 核对真实范围。
- `keys` 支持组合键、整批和逐行。用 `query` 聚合、按多个字段跨表关联、过滤、判断存在和检测重复，`ref` 引用上游指标，`op` 表达算术、条件和日期关系。阶梯显式声明整档或累进、端点和负值策略。对精度敏感的数字传十进制文本，表达式常量用 `{"num":"0.125"}`。舍入为四舍五入，半分向远离零的方向进位。正负金额均检查有理数和十进制结果。
- 通过 `tables` 内的 `{"result_id":"上一步编号","view":"objects","fields":{"person":{"kind":"id","column":"key.staff"},"pay":{"kind":"money","column":"alloc"}}}` 将上一步产出当作中间表。可进一步计算累计、封顶、不同口径的奖金包和员工汇总。单步最多 200 个指标，嵌套聚合请拆成中间表。
- 如需扣款，给出总额和扣后净额指标、扣留指标到报表名的映射。引擎验证逐笔资金闭合，净额到可分配额只允许明确舍入。分配重读原计划并确定性复算，发现原值变化拒绝分配。本次仅替换名单时沿用原总额编号，重复计算不会触发模型或改变已存版本。
- 返回 `invalid` 时查看错误类型、对象、来源位置、原始条件和问题字段。先验证反例，再修本阶段。修改计算依据会生成新编号。所有结果均有 `reviewed=false`。业务结论、待确认问题和用户授权在 Agent 侧处理。无相应算子时应明确报告能力缺口，不得给出假定的最终金额。
- 结果分页从 offset=0 开始，到 next_offset 为 null 结束。有源数据引用的方案可用 `bonus_read(view="plan")` 顺序拼接 JSON 分片。单条明细超长时缩减字段，或改用底稿查看。
- Excel 用于复核。对象、人员、分配及表达式按快照写入，汇总含 Excel 求和舍入公式和权威金额文本。超过 Excel 有效精度的数字按文本保留。复杂计算表达式保存在计算方案页，不能在 Excel 中通过改动源表自动重算整套规则。

## 如何核实审核意见

公共 MCP 有 11 个工具。调用同一协议的旧服务时，先检查 `bonus_capabilities.claim_check` 以及实际工具清单。只读核对接收 `plan` 或 `result_id` 其中一个。它复算原计划并返回证据，不存新结果，不调用模型。核对分配明细 `records` 或人员汇总 `people` 需要已有的分配结果。默认核对 `objects` 中的每个计算对象。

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
