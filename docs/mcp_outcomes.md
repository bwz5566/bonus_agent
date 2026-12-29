# 通过 MCP 按目标核算

## 选择架构

| 借鉴的项目 | 本项目采用的做法 | 使用边界 |
| --- | --- | --- |
| [Apache Hamilton](https://github.com/apache/hamilton) | 把要交付的指标与它依赖的明细组成图，分别处理定义与执行 | 只提取已有封闭算式中的指标引用，不执行模型生成的 Python |
| [LangGraph 中断与恢复](https://github.com/langchain-ai/docs/blob/main/src/oss/langgraph/interrupts.mdx) | 保留目标、原件版本、工作稿和用户答复，继续时核对当前版本 | 沿用本地不可变快照和计划日志。涉及付费调用时仍检查用量回执 |
| [Pydantic AI 延迟调用](https://github.com/pydantic/pydantic-ai/blob/main/docs/deferred-tools.md) | 需要用户判断时用结构化问题挂起，把答复和问题关联 | 一次回复可能只回答部分问题。不得推定用户已经批准 |
| [OpenAI Agents SDK 运行结果](https://github.com/openai/openai-agents-python/blob/main/docs/results.md) | 进度、需要输入、工具结果和交付分别记录 | 模型声称完成不能替代当前计算编号对应的 Excel 和文件摘要 |

保留已有解析器、Decimal 运算、公式编译、原件追溯和 Excel 导出。没有引入额外的 Agent 服务或编排依赖。普通聊天客户端和独立网页可分别运行。支持状态同步的客户端能获得完整诊断，直接使用单个计算工具仍可做未审试算。

## 一个可以迁移的例子

计算运费时，用户要的是费用。根据材料判断应按单还是按月，核对运输日期、里程、费率适用条件、退单和舍入。先把金额指标命名为 `fee`。若费率仍待确认，允许先用 `amount="km"` 核对入选公里数，保留 `target="fee"`。当单价确定，续编同一工作稿，提交费用算式及对应原件出处，将 `amount` 改为 `fee` 并执行。改变价目表、粒度、客户映射或舍入须核对受影响行后再导出。

| 服务返回 | Agent 应做的事 |
| --- | --- |
| bind | 查看有来源编号的原件目录和首行，确认实际表头与数据起点。长表继续通过原工具取数 |
| identify | 当前工作稿还未声明目标。Agent 对照用户原话判断，补充 target 并重算，不要求用户提供技术代号 |
| compose | 补齐缺失的字段与依赖，区分当前试算指标和交付指标 |
| repair | 阅读错误的字段、循环或实际反例，改写对应算式或核对条件 |
| execute | 执行新版，确认结果属于当前工作稿 |
| verify | 对照原文，抽查正反例、逐项范围与舍入差，检查适用的核对项并导出 |

这些是可返回的检查状态。新证据可以让 Agent 回到任一相关步骤。每轮写一次版本，多项读操作可以同轮执行。未声明目标或目标尚未算完时，在同步计划中通过 `trial_id` 查验试算，不作为本次正式交付。用户答复后须重新试算。核对存在反例时，重新做同一来源、同一编号和同一视图的核对，其他核对通过不能消除它。没有适用行并不能证明规则正确。目标名称由 Agent 依据本批要求提出，服务本身不能证明业务解释正确。

原件索引 `originals` 只从本案原件读取。文档块按原件代号、版本、物理位置、类型和原文逐个比对。本轮可见的原件回执已有相同文本块时，索引通过 `already_visible` 标记复用数量，`next_offset` 仍按原件位置计数。曾经查过但已从上下文移除的内容不算本轮可见。

## 恢复及交付

查证有重合时，计划视图中的 `recent_lookups` 展示最近的查询及新旧记录计数。它比较带出处的实际回执，不靠参数是否相同来判定查证进度。计数仅帮助选择下一步，即使重复也保留原工具。收到新答复或成功写入后清空这组提示。

普通 GPT 客户端仅在收到 `ask_user` 的结构化问题后进入 `awaiting_answer`。提供答复时仍使用原工作目录及相同额度。模型只给说明且未取得当前附件时记 `incomplete`。连续三次完全相同的失败请求后给模型一次改变方案的机会，下一轮仍是同一错误会保留检查点并记 `technical_block`。参数变化、得到新证据或收到新消息可改变处理路径。

`exported` 只表示本机有对应最新结果编号且 SHA-256 一致的 Excel。此状态不授予审批、发放或独立复核资格。普通 MCP 的 `bonus_export` 是底层试算文件导出接口，外部宿主仍需核对目标和反例。

## 验收

1. 用虚构数据覆盖改列名、换费率、缺列、循环依赖、错误回执、核对反例、答复改口和附件被替换。
2. 用历史失败日志的只读副本验证恢复路径。原件、旧日志和模型用量账本均不改写。
3. 用已验证的历史方案重新导入原件，核对全量明细和 Excel。标注为回放。
4. 从空案卷运行真实模型时，只提供获授权的原件和用户目标。原答复仅在问题一致后提供。参考答案留在核算进程之外。期间不得改代码或草稿、人工选列、代写公式、切换调试模式。记录每次调用、累计 tokens、问题数、耗时、逐项差异和 Excel 重算结果。四项验证分别报告。

核心回归可运行 `python -m pytest -q tests/test_goal_progress.py tests/test_mcp_planning.py tests/test_tool_memory.py tests/test_native_decisions.py tests/test_native_mcp_client.py tests/test_workpaper_mcp.py tests/test_calculator_protocol.py tests/test_calculator_generic.py`。
