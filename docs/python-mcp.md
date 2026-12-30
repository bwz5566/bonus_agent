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

服务启动时检测 BONUS_PYTHON_WASI，首次运行检查发行包的 SHA-256 值，校验失败会终止。使用 [CPython WASI 构建](https://github.com/brettcannon/cpython-wasi-build) 与 [Wasmtime](https://github.com/bytecodealliance/wasmtime-py)。解释器除只读标准库外不映射宿主目录，不继承密钥、网络、系统命令或文件描述符。每次执行使用新实例，输入经标准输入传入。单次内存上限 512 MiB，计时 60 秒，另有指令预算。仅在受控环境启用，生产部署应另配账户隔离、并发与总资源限制。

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

新复核方式标识为 `source-recount-v1`。旧版尚未完成的复核应保留预览，清空旧 `review_id` 从覆盖重审，配套客户端自动执行。复核结果的 `validation` 记录核对范围。复算由同一模型另写脚本，仍可能两次理解错同一条制度。反例用于检查脚本能否发现特定错误，无法保证所有未出现的业务分支都正确。
