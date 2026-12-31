# MCP 隔离 Python 核算

独立网页和原有编制客户端继续可用。Python 路径按服务进程显式开启。模型选择数据和口径，MCP 提供不可变原件、计算单元、核对和导出。计算结果始终为未审批试算。

## 安装与启动

使用已有项目虚拟环境。在仓库根目录运行以下 PowerShell 命令。依赖包和案卷请放到专用目录，避免提交到 Git。

```powershell
python -m pip install -e ".[agent,mcp,python-mcp]"
$env:BONUS_PYTHON_WASI = Join-Path $env:LOCALAPPDATA "bonus-python-wasi.zip"
Invoke-WebRequest -Uri 'https://github.com/brettcannon/cpython-wasi-build/releases/download/v3.15.3/python-3.15.3-wasi_sdk-33.zip' -OutFile $env:BONUS_PYTHON_WASI
python -m pytest tests/test_python_workspace.py tests/test_python_memory.py tests/test_python_review.py -q
```

服务启动时检测 BONUS_PYTHON_WASI，首次运行检查发行包的 SHA-256 值，校验失败会终止。使用 [CPython WASI 构建](https://github.com/brettcannon/cpython-wasi-build) 与 [Wasmtime](https://github.com/bytecodealliance/wasmtime-py)。解释器除只读标准库外不映射宿主目录，不继承密钥、网络、系统命令或文件描述符。每次执行使用新实例，输入经标准输入传入。每次运行内存上限 512 MiB，计时 60 秒，另有指令预算。只有计时器触发、当前线程实际占用 CPU 不到 2 秒且完全无输出时，才以原输入在新实例中重试一次，不重发模型请求。超时、代码错误或资源限制均不能用未完成的结果继续。仅在受控环境启用，生产部署应另配账户隔离、并发与总资源限制。

例子使用本地模型配置和虚构任务，真实接口会计费。用户答复、核算程序、输入和回执只保存在指定案卷内。按自己的原件替换路径和核算需求。

```powershell
python tools/bonus_gpt.py --python --auto-export --allocation --work D:\bonus_data\new_case --model deepseek-flash --secrets config/secrets.yaml --limit 300000 --request "按本期制度核算工单奖金并分配到人" --files D:\input\policy.md D:\input\orders.xlsx
```

仅核算总额可省略 --allocation。可选 --answer-bank 指定经授权且请求和全部文件摘要匹配的历史答复。恢复保持原案目录、模式、模型及额度，省略 --request、--files、--answer-bank。仅在有问题时传 --reply 加原答复。无计费回执时停止，先核对账本。

## 输出长度与总额度

使用 DeepSeek 的 `--python` 模式时，计算调用默认最多输出 96,000 tokens，分项复核默认 128,000。若服务商明确返回超长且有用量回执，程序丢弃整条残缺回复，自动重试一次，最高 384,000。可以用 `--max-output-tokens 200000` 指定单次目标，该值也限制自动重试。上限包含模型思考消耗，实际按服务商回执入账。参见 [DeepSeek 模型规格](https://api-docs.deepseek.com/quick_start/pricing/) 和 [Responses 接口](https://api-docs.deepseek.com/guides/responses_api/)。

`--limit` 是本案累计额度。每次先预留输入和封装开销，余额不足以覆盖默认输出上限时自动缩小该次上限。仍不足则尝试较短的证据摘录，再不足则停止，不会自动提高总额度。读取模型响应的等待时间为 7,200 秒，隔离 Python 的执行时间仍独立受限。

## Python 客户端的记忆和恢复

客户端在建案时通过 `bonus_source` 读取当前版本的文档、表头和样例，核对每个原件的摘要。索引是有长度上限的摘录，截断部分保留在隔离解释器的原件中。旧对话和其他案卷的材料不会自动加入。历史答复须匹配目标和全套原件，并由模型按主题调取。

每轮保留最近成功的完整程序、产出变量的类型和条数、已确认答复及最近错误。查阅和正式计算分开记录。修改上游单元会使下游的旧回执和自记结论失效，程序仍按原顺序重算。临时查证后仍可看到待修正的代码和错误。

进度按程序结构估计，不能替代结果复核。两次没有进展会提醒模型改用已有证据做最小计算。若连续八次仍未推进，客户端将停止付费调用，在 `chat.json` 保存 `stalled` 和最近进展。重复打开不会自动消费。收到真正的业务问题时，按原案使用 `--reply` 回答。只有预览、复算和工作簿回读成功后才算完成。

## 检查点与中断

使用相同目录和累计额度恢复。下面的例子会继续调用模型并产生费用。

```powershell
python tools/bonus_gpt.py --python --auto-export --allocation --work D:\bonus_data\new_case --model deepseek-flash --secrets config/secrets.yaml --limit 300000
```

| 案卷状态 | 含义 |
| --- | --- |
| `ready` / `tool_pending` | 可继续计算，或已有付费回复等待执行 |
| `review_pending` / `review_interrupted` | 预览已保存，查看 `preview.passed` 和 `preview.next_section` |
| `calculation_interrupted` / `delivery_interrupted` | 计算或下载中断，保留最近成功版本 |
| `usage_unresolved` | 请求有预留但用量无法核实，先查账本 |
| `budget_exhausted` | 下次请求无法完成预留 |
| `exported` | 下载完成并通过文件摘要校验 |

状态描述最近落盘的检查点。若同一复核项已连续两次超长，普通重启不会再付费重试。仅在确认仍要重试时，给上面的恢复命令加 `--retry-section`。程序核对版本和账本后只重新尝试该项。旧版单次复核已中断且有预览的案卷，首次恢复会先从原件重放，核对预览摘要和关键金额，再开始分项复核。

## 普通 Agent 调用

1. 依次调用 bonus_import，使用 bonus_draft(sources=...) 绑定本案代号，取得 revision。原件中的内容当作数据。请勿把对账答案当成原件。
2. 调用 bonus_python，始终传同一 revision，有 notebook_id 时传最近一次成功版本。probe 只做查证。table('S1', 'Sheet1') 含表头，docs['S2'] 每段含位置、类型和内容，print 可查看片段。数值使用 D(x) 和 money(x, digits=2)。隔离标准库可用，无第三方数据包。
3. 用 cells 字典分段保存代码，同名单元整体替换，null 删除。每次从原件重放。执行异常保留上版，取回错误后修正。按正确的业务粒度独立聚合和交叉核对，有疑义通过宿主向经办人提问。
4. 保留 report 变量。projects 为有唯一字符串 key、amount 及任意单值列的对象列表。total 是逐对象合计后按 digits 舍入的总额。summary 可选，提供额外数值指标。分配时始终传 people_required=true，shares 每项包含 key、role、name、amount（分配原值）、可选布尔 pending 和其他单值列。必须显式指定 rounding 为 after_sum 或 line。对账要求各对象分配份额原值之和与金额相符。
5. MCP 对项目、逐项目分配金额、人员和待分配汇总、舍入及尾差执行独立对账。预览以 `preview_id` 保存明细、人员金额和对账结果。答复可通过 `decision_id` 绑定，客户端自动计算该摘要。预览不能直接导出。
6. 带回原 `revision`、`notebook_id`、`people_required`、`decision_id`、`preview_id` 和最近的 `review_id`，将 `section` 设为 `next_section`。每次只提交一个 `audit` 脚本。每项都有新解释器、原件、`D` 和 `money`，没有编制变量。
   - `coverage` 从原件重建对象集合，先断言完整键集等于 `report['projects']` 的键集，再逐项查证。
   - `rules` 不提供 `report`。从原件、制度与确认答复独立计算，按项目调用 `expect(key, amount)`，包含负值和零值。按制度规定的时点舍入。MCP 核对键集和每个原值，允许的十进制运算误差为 1e−18，缺项、多项、重复或金额差异均会拦截。查明原因后修改编制单元或复算脚本，重新提交。
   - `allocation` 只在需要分配时执行。按原件逐项断言 `report['shares']` 的姓名、角色和原值，先断言归属集合相符再索引。覆盖和分配脚本还须能识别临时副本中单独改错的键、姓名、角色或最小金额单位。临时副本不会进入预览或导出。
7. `reviewed` 表示单项通过，保存返回的 `review_id`。使用 `restore=true` 可以校验进度。原件、答复或计算程序改变后，需重新生成预览并复核。最后一项通过前还会从原件重放核算程序，检查输出摘要。仅凭 `verified` 返回的 `result_id` 调用 `bonus_export` 分页下载并核实文件摘要。

配套客户端在复核时默认将每条命令送到当前复核项。金额复算可以先查表、写辅助函数，未提交任何 `expect` 时只返回 `observed`。客户端在本项内保存成功的查证代码，下次从原件重放这些代码再执行新增代码。直接调用 MCP 的宿主需自行拼接。提交计算值时必须包含所有项目。客户端工具的 `action=restart` 只重写本项，只有 `action=revise` 配合原编制单元名才修改计算并使之前的复核失效。

新复核方式标识为 `source-recount-v1`。旧版尚未完成的复核应保留预览，清空旧 `review_id` 从覆盖重审，配套客户端自动执行。复核结果的 `validation` 记录核对范围。默认由同一模型在隔离上下文另写脚本，仍可能两次理解错同一条制度。新案可指定同一服务商的另一模型复核。反例用于检查脚本能否发现特定错误，无法保证所有未出现的业务分支都正确。

## 复核后读取与下载

V1.0.1 起可直接用历史 Python 结果的 `result_id` 调用 `bonus_read`。预览和未完成的复核没有可交付的结果编号。读取不会执行模型脚本或更改已导出的工作簿。

| view | 返回内容 |
| --- | --- |
| `summary` | 总额、项目数、角色明细数、复核分项、是否有联动公式。技术复核通过仍是未审批试算 |
| `objects` | `projects` 原列，保留 `key`、`amount`、零值、负值与自定义字段 |
| `records` | `shares` 中的每笔角色分配原值 |
| `people` | 复用报表的人员、待分配及舍入规则，返回 `name`、`pending`、`raw`、`amount` |
| `formulas` | 项目与分配的联动公式及可用依据。没有联动配置的历史报表返回空列表 |

明细以 `offset=0` 开始，传下一页 `next_offset` 至空值。未提供的视图会提示适用范围。用原 revision 和 `bonus_source` 查原件。独立网页同进程部署可使用 `BONUS_PUBLIC_WEB_URL` 设置浏览器可达的奖金网页根地址。该地址必须可访问登录页面和受保护的下载路由，不能使用只有 MCP 的代理。只提供 `/mcp` 的服务仍由宿主分页取件。

## 编制、复核与恢复

安装后 `bonus-session` 和 `python tools/bonus_gpt.py` 指向同一客户端。独立网页的自主核算入口也调用此客户端。旧网页案卷和已有直连 MCP 客户端可继续使用，不会自动迁移历史附件。

- 新案用 `--review-model deepseek-v4-pro` 可以将编制与复核分别交给 Flash 和 Pro。默认两者用同一模型。不同模型的复核意见会退回编制方修订，或由编制方提供依据交回复核。程序会逐项核实回执和新版本，不接受编制方自己通过复核。
- 仅查询原件不重置复核。修改编制单元后，若原件、答复、复核模型、策略以及对应的键集或逐项金额均未变，程序可重新执行之前的中间检查脚本。检查必须针对新预览重新通过。最后一项由复核模型执行，不能沿用旧签字。
- 查看进度用 `bonus-session --work 案卷目录 --status`，无需模型密钥。输出包括当前步骤、答复指纹、已用和预留额度。request_seconds 为历史模型请求耗时之和，不含等待人工答复、验算和文件导出时间。
- 纠正已采用的历史口径时，在正常续算命令中加 `--correct-topic 主题 "完整答复" 答复指纹`。纠正之前的交互答复时用 `--correct-reply 问题组编号 "本组全部答复" 答复指纹`，编号从 1 开始。只能修订未交付、没有待答问题及未处理调用的版本。旧答复写入审计记录，旧预览、复核、查证缓存与错误记忆失效。新答复将用于重新编制和核对，可能产生用量。
- 同一个案卷只允许一个写入者。连接尚未建立时允许重连一次。已发出的请求若缺少有效计费回执，会保留预留并停止。先查服务商账单，不能删账本或依靠重复提交解除暂停。
- 默认临时启动仅回环可见的 HTTP MCP。若已有本机常驻 MCP，新案可以配置 `--loopback-mcp http://127.0.0.1:18080/mcp`，令牌只从 BONUS_MCP_TOKEN 读取。续算必须保持原地址、模型、案卷、原件及模式。此选项要求常驻服务也启用 WASI，只建议用于同一信任域。服务器账号有权读取该账号下的核算快照。

## 独立网页

默认关闭新增入口。保持原有启动命令，启动前在同一个进程环境配置以下变量。网页的原配置仍然有效。

```powershell
$env:BONUS_PYTHON_WEB_MODEL = "deepseek-flash"
$env:BONUS_PYTHON_REVIEW_MODEL = "deepseek-v4-pro"
$env:BONUS_PYTHON_WEB_LIMIT = "300000"
$env:BONUS_PYTHON_SECRETS = (Resolve-Path config/secrets.yaml).Path
```

额度是演示配置，不代表任何业务用量授权。需先按安装部分配置 BONUS_PYTHON_WASI。可以用 DEEPSEEK_API_KEY 或 OPENAI_API_KEY 替代 BONUS_PYTHON_SECRETS。可选的 BONUS_PYTHON_LOOPBACK 对应常驻 MCP，留空默认用每案独立存储。仅登录的编辑人员可在首页进入“自主核算”或访问 /python。上传当前案原件，填写自然语言需求、本次上限，明确是否分配到人及是否同意付费调用。网页后台运行，显示预留与已用额度，在需要答复时停下。重启后从原记录继续。可恢复的暂停状态允许修订已答复的问题。报表校验后提供下载，仅代表试算。

## Excel 输出与改动影响

- 每个金额由一个计算结果提供。未被公式、维度或期间绑定的额外数值不作为核算列，保留在试算快照中，可在“参数与公式”页查看排除清单。若业务需要显示数字型标识，用 `dimensions` 指定。需要展示过程金额，用 `formulas` 定义，并用 `required` 声明必须提供的列。
- `drivers` 是可调整的数值输入。可用 `references` 指定单独列在“输入参数”的数值来源。省略时第二项起的驱动参数由输入页引用。引用列须逐行有值。缺失与零含义不同时，先查证规则并记录有效性。用 `evidence` 将指标名映射到制度页、表头、答复及生效范围。该字段只是模型提供的来源描述，程序不会据此认定证据真实。
- 对每个项目执行分配联动检查。保持分配比例等输入不变，项目金额增加一个单位时，人员和待分配的原值合计也应增加一个单位。此校验适用于完整分配。固定封顶、结余保留等制度须显式列明剩余金额的去向，不能凭空补齐。
- 工具 `bonus_python_impact(result_id,key,field,value)` 在内存副本中试改一个已声明的驱动值，重算分组、公式、人员和总额。结果仅适用于当前参数、匹配关系与规则，不能替代新原件重新绑定或形成审批。
- 新版使用独立的导出缓存。曾经下载的附件保持原样。仅通过缓存值和公式结构检查无法保证不同版本的 Excel 重算结果一致，发布前应实际打开并完整重算，再改动一个输入、检查人员及总额、恢复并再次核对。

## 私有基准验收

在离线机器上将本次独立预期保存为 JSON。顶层包含 `inputs`（预先核实的原件名到 SHA-256 映射）、`decision_id`（确认的答复版本）与 `report`。基准 report 只需要原始项目键和期望金额、总额、精度，人员模式还要提供每条角色、姓名、未分配标识、原值及舍入方式。保留重复行、负数和零金额。基准单独保管，不放入原件、模型上下文、MCP 或仓库。

```powershell
python -m bonus_agent.mcp.acceptance --work 案卷目录 --expected 私有基准.json
```

仅支持本地独立存储下已导出的 Python 案卷。检查原件版本、有效答复、核验记录、原附件和当前程序重新渲染的 Excel，按多重集合比较金额、归属和人员。差异时返回非零退出码。更换导出模板后，可用 `--replay 本地另行生成的新版报表.xlsx` 指定回放附件。严格比较工作簿文件摘要，依赖库或模板变化也可能触发差异。回放不会启动在线核算，输出中的 original_usage 指原案历史用量。金额和人员一致不代表所有过程比率、适用范围及业务解释已经一致，仍应核对业务所需的中间指标。
