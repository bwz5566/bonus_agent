"""Validate requested output columns and numeric band coverage against the documents."""

import re

from .calculation_author import _RULES, merge
from .calculation_evidence import tables
from .calculation_run import NeedEvidence, require_answer


def step_matrices(inv):
    for file, page, rows in tables(inv):
        if len(rows) < 3:
            continue
        for col in range(1, len(rows[0])):
            values = []
            for row in rows[1:]:
                if not re.match(r"^\s*\d+(?:\.\d+)?\s*$", row[col]) or "%" not in row[0]:
                    break
                values.append([row[0], row[col]])
            else:
                yield dict(source=file, page=page, input=rows[0][0], label=rows[0][col], levels=values)


async def complete_columns(model, inv, b, draft, save):
    task = dict(
        scope=inv["scope"],
        bindings=b["keys"],
        metrics={k: v[0] for k, v in draft["metrics"].items()},
        existing={k: m[1] for k, m in draft["metrics"].items() if "q(" not in m[1]},
        primary={k: draft.get(k) for k in ("gross", "net", "holds", "amount")},
    )
    columns = [
        text
        for name, text in inv["documents"].items()
        if re.search(r"输出要求|交付要求|报表格式|输出格式", name)
    ]
    if not columns:
        return draft
    task["requirements"] = columns
    task["matrices"] = list(step_matrices(inv))
    reply = require_answer(
        await model.request(
            "columns",
            _RULES
            + """
    独立核对最终报表的指标。依据requirements逐列对照，不改已确定的业务或分配。中间结果即使可以用其他列求出，也要按要求给独立列。所有比率须正确处理零分母。若有分档表，逐列数清每一档并核对现有公式中每个输出值和区间，任何实际未发生的分档也不能遗漏。例如五档区间须有完整的4个阈值和5种结果，不能漏掉中间的1.0档。返回 {"notes":"逐项列出漏项或已覆盖的对应","metrics":{"新增的指标或必须修正系数的原代号":["唯一中文名","表达式","证据"]}}。必要时直接补齐完整的系数公式，不改变正确的其他类别。保持已有指标代号；已有中文名不能复用作新代号的显示名。只返回改动，不给付人员、不改动终点、原始列、阶梯基数及已定舍入。""",
            task,
            maximum=3800,
            review=True,
        )
    )
    save("columns", reply)
    if not isinstance(reply.get("metrics"), dict):
        raise NeedEvidence("输出列核验未返回。")
    return merge(draft, reply)


async def map_columns(model, inv, b, draft, save):
    docs = [
        text
        for name, text in inv["documents"].items()
        if re.search(r"输出要求|交付要求|报表格式|输出格式", name)
    ]
    if not docs:
        return draft
    task = dict(
        scope=inv["scope"],
        keys=b["keys"],
        requirements=docs,
        primary={k: draft.get(k) for k in ("gross", "net", "holds", "amount")},
        metrics={k: v[:2] if "q(" not in v[1] else v[:1] for k, v in draft["metrics"].items()},
    )
    reply = require_answer(
        await model.request(
            "layout",
            _RULES
            + """
    工作是把原件要求的每个输出列名绑定到已计算指标。只做逐项目的原始列、计算列和备注列，人员与汇总由后续节点处理。按顺序列出所有列，一个都不能漏。如果没有某个中间列，请新增，即使只需把其他两列做加减或相除也必须单独输出。原文列名使用未加额外解释的标题，如原文“比率（分子÷分母）”的标题为“比率”。缺少的派生列使用現有 M.代号构成算式；分母为0时保护。返回 {"metrics":{"仅新增的代号":["原文中文列名","表达式文本","来源"]},"columns":{"原文中文列名":"M.代号或K.键"},"sheets":["主明细表名","汇总表名"]}。不改已有指标，不用代码，不要算式代替columns中的代号。原文要求的每个计算列一定要输出，特别是最终比例、各扣减及扣减前后小计。""",
            task,
            maximum=3400,
            review=True,
        )
    )
    save("layout", reply)
    if set(reply["metrics"]) & set(draft["metrics"]):
        raise NeedEvidence("补充报表时不能覆盖既有金额公式。")
    return merge(draft, {"metrics": reply["metrics"]})


async def check_layout(model, inv, b, base, layout, save):
    columns = layout["columns"]
    valid = (
        {"K." + k for k in b["keys"]}
        | {"M." + n for n in base["metrics"]}
        | {"M." + n for n in layout["metrics"]}
    )
    errors = {k: v for k, v in columns.items() if v not in valid}
    task = dict(
        order=columns,
        invalid=errors,
        keys=b["keys"],
        requested=layout["metrics"],
        existing={k: v[0] for k, v in base["metrics"].items()},
        balances={key: base.get(key) for key in ("gross", "net", "holds", "amount")},
    )
    task["evidence"] = [
        line[:340]
        for txt in inv["documents"].values()
        for line in txt.splitlines()
        if re.search(r"ROUND\(|暂扣|扣减|不发放|冻结|匹配列|标记|应发|分配金额|列结构|项目编号", line)
    ]
    response = require_answer(
        await model.request(
            "check_layout",
            _RULES
            + """
    按输出要求中的列次序与源公式结构逐列验算累计扣减。K仅可引用keys内字段，M引用既有或新增指标。列清单中 invalid 绝不能保留未绑定的键，请生成相应标记和匹配编号指标。若连续列为“扣款甲、某阶段应发额、扣款乙、分配额”且原文要求最后一步是ROUND(前两列相减,2)，则该阶段应发额只扣甲，不能提前扣乙导致重复扣减。余额列、备注列、标记列要可以核对。只做报表明细，不能改变任何已有计奖、扣留、舍入或人员公式。
    返回 {"metrics":{"必须输出requested的所有指标和必要新增项":["中文列名","表达式","依据"]},"mapping":{"只填需修正的列名":"M.指标代号"},"check":"对应原文和计算含义"}。匹配编号用concat按原件组合。用 == 比较，不能用 = 。""",
            task,
            maximum=3200,
            review=True,
        )
    )
    save("layout_response", response)
    for _ in range(3):
        valid = (
            {"K." + k for k in b["keys"]}
            | {"M." + n for n in base["metrics"]}
            | {"M." + n for n in response["metrics"]}
        )
        missing = {
            name: value for name, value in {**columns, **response["mapping"]}.items() if value not in valid
        }
        if not missing:
            break
        by_name = {v[0]: "M." + n for n, v in {**base["metrics"], **response["metrics"]}.items()}
        remainder = {}
        for name, old in missing.items():
            if name in by_name:
                response["mapping"][name] = by_name[name]
            elif old in response["metrics"]:
                response["mapping"][name] = "M." + old
            else:
                remainder[name] = old
        if not remainder:
            break
        fix = require_answer(
            await model.request(
                "layout_refs",
                _RULES
                + '只修正 invalid 中的未绑定输出列。请逐列补齐原件要求，返回 {"metrics":{"新增代号":["列名","表达式文本","依据"]},"mapping":{"列名":"M.代号"}}。不得覆盖existing中的已有项。用K.实际分组键及M.既有指标，拼接用concat。原字段指向无效，不得继续引用。',
                dict(
                    invalid=remainder,
                    existing={**task["existing"], **response["metrics"]},
                    keys=b["keys"],
                    evidence=task["evidence"],
                ),
                maximum=2400,
            )
        )
        response["mapping"].update(fix["mapping"])
        response["metrics"].update(fix["metrics"])
    out = merge(base, dict(metrics=response["metrics"]))
    changes = response["metrics"]
    if set(changes) & set(base["metrics"]):
        raise NeedEvidence("输出列覆盖了原核算。")
    corrected = {**columns, **response["mapping"]}
    valid = {"K." + k for k in b["keys"]} | {"M." + n for n in out["metrics"]}
    if set(corrected.values()) - valid:
        raise NeedEvidence("输出列存在未绑定字段。")
    info = dict(**response, columns=corrected, sheets=layout.get("sheets"))
    save("column_checks", info)
    return await running_balances(model, inv, out, info, save)


async def running_balances(model, inv, draft, layout, save):
    """Bind a statement's intermediate balances to the ordered, signed ledger.

    A model may identify a subtotal. Only the calculator builds that subtotal.
    This projection cannot change the amount, net, gross or the holds.
    """
    from copy import deepcopy

    gross = draft.get("gross")
    holds = set(draft.get("holds", {}))
    if not holds or not gross:
        return draft
    order = [v[2:] for v in layout["columns"].values() if v.startswith("M.")]
    if not (holds | {gross}) <= set(order):
        raise NeedEvidence("输出未覆盖总额或扣减项，请核实列顺序。")
    body = order[order.index(gross) :]
    indices = [j for j, n in enumerate(body) if n in holds]
    candidates = [k for k in body[min(indices) + 1 : max(indices)] if k not in holds and k in layout["metrics"]]
    if not candidates:
        return draft
    evidence = [
        line
        for text in inv["documents"].values()
        for line in text.splitlines()
        if "ROUND(" in line.upper() or "扣减" in line or "暂扣" in line
    ]
    query = dict(
        columns=[[k, draft["metrics"][k][0]] for k in body],
        gross=gross,
        deductions=sorted(holds),
        candidates=candidates,
        source=evidence[:12],
    )
    reply = require_answer(
        await model.request(
            "subtotal_types",
            """原件证据决定展示列的类型，禁止进行计算。按报表列序，在两项扣减之间列出的应发、中间余额等候选是否表示扣除前面的款项、尚未扣除后续款项的阶段余额？确认是阶段余额填 true，不是则 false，给出原文位置。只返回 {"balances":{"候选代号":true},"evidence":"依据"}。""",
            query,
            maximum=1100,
            review=True,
        )
    )
    save("balances", reply)
    if set(reply["balances"]) != set(candidates) or not reply.get("evidence"):
        raise NeedEvidence("需要澄清阶段余额。")
    out = deepcopy(draft)
    for k, yes in reply["balances"].items():
        if type(yes) != bool:
            raise NeedEvidence("余额类型不明确。")
        if not yes:
            continue
        if k in {gross, out["amount"], out["net"]} | holds:
            raise NeedEvidence("中间列不能覆盖资金主项。")
        prev = [n for n in body[: body.index(k)] if n in holds]
        if len(set(prev)) != len(prev):
            raise NeedEvidence("扣款列重复，不能重复扣减。")
        out["metrics"][k][1] = " - ".join("M." + n for n in [gross] + prev)
        out["metrics"][k][2] = reply["evidence"]
    return out
