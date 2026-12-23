"""Evidence and instructions for the common Web / MCP ledger author."""
from __future__ import annotations


VERSION = "agent-expressions-v1"

_TASKS = {
    "project_policy": "核对实际销售筛选、币种、例外路线和月龄，再绑定阶梯表。累进阶梯在相邻端点连续，整笔阶梯仍需明确端点。",
    "coefficient_policy": "按本期口径确认每张表的分子、分母、默认条件与系数位置。缺值与数值零分开处理。",
    "hold_policy": "写出项目金额的完整计算过程。按本期规则区分两类暂扣、欠款和可分配余额，舍入交给项目结算。",
    "roster": "根据本期制度表和实际名单，写出单个角色单份额的原值。区分待分配金额和实名金额，舍入交给人员汇总。",
}
_EXPRESSIONS = {
    "hold_policy": {
        "total": "提成总额。变量 tier 阶梯金额、region_factor 区域系数、customer_factor 客户系数、gross_factor 毛利系数",
        "hold": "库存和逾期暂扣。变量 total、stock_factor 库存系数、overdue_factor 逾期系数",
        "debt": "欠款暂扣。变量 total、hold、frozen 是否冻结",
        "payable": "本期正常可分配未舍入值。变量 total、hold、debt、frozen",
    },
    "roster": {"raw": "单份额未舍入金额。变量 alloc 项目已到分可分配金额、role_rate 制度比例、share 名单份额。比例均已转为比值"},
}


def author_packet(owner, data, prompt):
    data = dict(data, authoring=VERSION, objective=_TASKS[owner])
    if owner in _EXPRESSIONS:
        data["python_fields"] = _EXPRESSIONS[owner]
        prompt += (
            "上述 JSON 还必须增加同级字段 python，对象内逐个填写 python_fields 所列的全部键。"
            "值是对应的 Python 算式字符串，只写等号右侧。每个算式只用该键声明的变量、括号、0、1、+、-、*。"
            "有 frozen 变量时可以用 x if frozen else y 形式的条件表达式。不使用函数、取整、赋值、注释或具体金额。"
        )
    if owner == "hold_policy":
        prompt += "核对场景是否细分欠款与库存逾期暂扣。冻结总金额与其中一项暂扣的含义要分开。"
    if owner == "roster":
        prompt += "角色表实际表头数决定列数。区分表头中的脚注标记和分区标签。仅按提供的制度表和名单作判断。"
    prompt += ("本次只处理 objective 内的事项。其他步骤的要求由各自节点负责。"
               "遇校验反例先对照原件修正，返回修改后的完整节点。若现有算子不能表达原文，附具体出处。")
    return data, prompt


def audit_packet(data, prompt, packets, *, people):
    """Give Pro the actual source, current drafts and results at each financial checkpoint.

    Keep raw task instructions, old feedback and out-of-scope stages out of this view.
    Deduplicate by physical id rather than matching similar text.
    """
    owners = ("roster",) if people else ("project_policy","coefficient_policy","hold_policy")
    blocks, tables, physical = {}, {}, {}
    for owner in owners:
        packet = packets[owner]
        for key in ("sources","scope_notes"):
            blocks.update(packet.get(key, {}))
        tables.update(packet.get("tables", {}))
        for key in ("roster","sales_scope","source_headers","written_filters","allowed_variants"):
            if key in packet:
                physical[key] = packet[key]
    data = dict(data, authoring=VERSION, original_tables=tables, original_blocks=blocks,
                actual_bindings=physical, expression_definitions=_EXPRESSIONS[owners[-1]])
    prompt += ("本阶段合并复核各项绑定、算式和实际结果。使用 original_blocks 和 original_tables 对照 selections、"
               "actual_bindings 和实际样例。Python 只负责金额表达式，程序单独执行取数、分组、舍入及全量算术复算。"
               "同一内容的展示别名不构成额外列。只对能指出原文位置、实际绑定及影响的错误退回责任节点。"
               "规则之间有优先说明时按明确的适用范围判定。若仍需决定，给出实际受影响的项目、两个可选口径及差别。")
    return data, prompt
