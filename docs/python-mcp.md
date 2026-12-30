# MCP 隔离 Python 核算

独立网页和原有编制客户端继续可用。Python 路径按服务进程显式开启。模型选择数据和口径，MCP 提供不可变原件、计算单元、核对和导出。计算结果始终为未审批试算。

## 安装与启动

使用已有项目虚拟环境。在仓库根目录运行以下 PowerShell 命令。依赖包和案卷请放到专用目录，避免提交到 Git。

```powershell
python -m pip install -e ".[agent,mcp,python-mcp]"
$env:BONUS_PYTHON_WASI = Join-Path $env:LOCALAPPDATA "bonus-python-wasi.zip"
Invoke-WebRequest -Uri 'https://github.com/brettcannon/cpython-wasi-build/releases/download/v3.15.3/python-3.15.3-wasi_sdk-33.zip' -OutFile $env:BONUS_PYTHON_WASI
python -m pytest tests/test_python_workspace.py tests/test_python_memory.py -q
```

服务启动时检测 BONUS_PYTHON_WASI，首次运行检查发行包的 SHA-256 值，校验失败会终止。使用 [CPython WASI 构建](https://github.com/brettcannon/cpython-wasi-build) 与 [Wasmtime](https://github.com/bytecodealliance/wasmtime-py)。解释器除只读标准库外不映射宿主目录，不继承密钥、网络、系统命令或文件描述符。每次执行使用新实例，输入经标准输入传入。单次内存上限 512 MiB，计时 60 秒，另有指令预算。仅在受控环境启用，生产部署应另配账户隔离、并发与总资源限制。

例子使用本地模型配置和虚构任务，真实接口会计费。用户答复、核算程序、输入和回执只保存在指定案卷内。按自己的原件替换路径和核算需求。

```powershell
python tools/bonus_gpt.py --python --auto-export --allocation --work D:\bonus_data\new_case --model deepseek-flash --secrets config/secrets.yaml --limit 300000 --request "按本期制度核算工单奖金并分配到人" --files D:\input\policy.md D:\input\orders.xlsx
```

仅核算总额可省略 --allocation。可选 --answer-bank 指定经授权且请求和全部文件摘要匹配的历史答复。恢复保持原案目录、模式、模型及额度，省略 --request、--files、--answer-bank。仅在有问题时传 --reply 加原答复。无计费回执时停止，先核对账本。

## Python 客户端的记忆和恢复

客户端在建案时通过 `bonus_source` 读取当前版本的文档、表头和样例，核对每个原件的摘要。索引是有长度上限的摘录，截断部分保留在隔离解释器的原件中。旧对话和其他案卷的材料不会自动加入。历史答复须匹配目标和全套原件，并由模型按主题调取。

每轮保留最近成功的完整程序、产出变量的类型和条数、已确认答复及最近错误。查阅和正式计算分开记录。修改上游单元会使下游的旧回执和自记结论失效，程序仍按原顺序重算。临时查证后仍可看到待修正的代码和错误。

进度按程序结构估计，不能替代结果复核。两次没有进展会提醒模型改用已有证据做最小计算。若连续八次仍未推进，客户端将停止付费调用，在 `chat.json` 保存 `stalled` 和最近进展。重复打开不会自动消费。收到真正的业务问题时，按原案使用 `--reply` 回答。只有预览、复算和工作簿回读成功后才算完成。

## 普通 Agent 调用

1. 依次调用 bonus_import，使用 bonus_draft(sources=...) 绑定本案代号，取得 revision。原件中的内容当作数据。请勿把对账答案当成原件。
2. 调用 bonus_python，始终传同一 revision，有 notebook_id 时传最近一次成功版本。probe 只做查证。table('S1', 'Sheet1') 含表头，docs['S2'] 每段含位置、类型和内容，print 可查看片段。数值使用 D(x) 和 money(x, digits=2)。隔离标准库可用，无第三方数据包。
3. 用 cells 字典分段保存代码，同名单元整体替换，null 删除。每次从原件重放。执行异常保留上版，取回错误后修正。按正确的业务粒度独立聚合和交叉核对，有疑义通过宿主向经办人提问。
4. 保留 report 变量。projects 为有唯一字符串 key、amount 及任意单值列的对象列表。total 是逐对象合计后按 digits 舍入的总额。summary 可选，提供额外数值指标。分配时始终传 people_required=true，shares 每项包含 key、role、name、amount（分配原值）、可选布尔 pending 和其他单值列。必须显式指定 rounding 为 after_sum 或 line。对账要求各对象分配份额原值之和与金额相符。
5. 在预览后另交 audit 复算代码，至少实际执行一个 assert 并打印核验信息。复核时原件和程序重放产生的 report 必须与预览相同。调用 bonus_export 分页下载 verified 返回的 result_id，核实完整文件摘要。报表中保留程序、材料版本、核验输出和汇总公式。

复算仍由同一 Agent 编写。断言通过只说明实际检查的条件成立。使用前请另行验证数据完整性、分配口径和未经独立核实的业务假设。
