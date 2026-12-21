"""Ask about zero-only months only when two readings produce different results."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, localcontext

from bonus_agent.adaptive_rules import normalized
from bonus_core.engine.adaptive import ProgramError


INCLUDE = "每月只要有有效出货记录就计一个月，只有零金额的月份也计入"
EXCLUDE = "每月有非零出货记录才计一个月，只有零金额的月份不计入"
OPTIONS = [INCLUDE, EXCLUDE]


def contrast(rows, current, axes):
    """Compare months with eligible rows to months with nonzero transactions.

    A pair of oppositely signed sales counts in both calculations. The window
    ends at each group's actual project month, not the end of the batch.
    """
    activity = defaultdict(dict)
    for row in rows:
        values = row.values
        group, month, value = (values[k] for k in (axes["group"], axes["month"], axes["amount"]))
        if value is None or not month:
            continue
        bucket = activity[group, month[:4]].setdefault(month, [Decimal(0), False, None])
        bucket[0] += value
        if value:
            bucket[1] = True
        elif not bucket[2]:
            bucket[2] = row.cells.get(axes["amount"]) or row.source
    for cutoff, group in sorted(current, key=str):
        relevant = {m: row for m, row in activity.get((group, cutoff[:4]), {}).items() if m <= cutoff}
        empty = sorted(m for m, row in relevant.items() if not row[1])
        if not empty:
            continue
        active = len(relevant) - len(empty)
        total = sum(row[0] for row in relevant.values())
        if active and not total:
            continue
        with localcontext() as ctx:
            ctx.prec = 40
            return dict(group=str(group), cutoff=cutoff, month=empty[0], cell=relevant[empty[0]][2],
                        total=str(total), with_zeros=len(relevant), nonzero=active,
                        include=str(total / len(relevant)), exclude=str(total / active) if active else None)
    return None


def describe_difference(example):
    if not example:
        return ""
    lines = [f"以 {example['group']} 的 {example['month']} 为例。"]
    for option, item in example["sources"].items():
        name = option.removeprefix("采用").replace("作为本批累计出货的实际来源", "")
        if item["amount"] is None:
            detail = "没有记录" if example.get("compares_zero_rows") else "没有非零出货记录"
        elif not item["has_activity"]:
            detail = "只有零金额记录"
        elif not Decimal(item["amount"]):
            detail = "有非零出货记录，正负相抵后为 0"
        else:
            detail = f"出货合计为 {item['amount']}"
        lines.append(f"《{name}》{detail}。")
    return "\n".join(lines)


def question_for(example, rules, ids):
    """Use actual amounts for illustration, never as rule input."""
    e = example
    def amount(value):
        return format(Decimal(value), ",.2f")
    first = f"按有记录的月份算，{e['total']} ÷ {e['with_zeros']} ≈ {amount(e['include'])}"
    second = (f"只算有非零出货的月份，{e['total']} ÷ {e['nonzero']} ≈ {amount(e['exclude'])}"
              if e["nonzero"] else "若只算有非零出货的月份，目前没有可作分母的月份，需同时说明没有出货时月均取值")
    return {"text": f"计算月平均出货时，只有零金额记录的月份算出货月吗？例如 {e['group']} 在 {e['month']} "
                    f"有记录但金额全为 0，可查看 {e['cell']}。算到 {e['cutoff']}，{first}。{second}。",
            "identified": "制度按实际出货月份计算月均。同一月份有多笔记录时只计一个月。",
            "missing": "本批只有零金额记录的月份是否计入月数",
            "impact": "这会改变月均出货金额，进而影响用它计算的系数。正负出货相抵为零的月份仍有非零记录。",
            "example": f"{first}。{second}。",
            "decision_type": "policy", "options": list(OPTIONS),
            "source": [{"id": rules[rid]["unit"], "quote": rules[rid]["quote"]} for rid in ids]}


def resolve_choice(cat, rules, axes, example):
    """Use only a live decision bound to this question, scope and cited policy."""
    ids = axes["definition_rules"]
    payload = question_for(example, rules, ids)
    scope = getattr(cat, "quality_scope", None)
    from bonus_agent.adaptive_questions import verified_question_evidence
    claims = verified_question_evidence(cat, payload["source"])
    answers = []
    for q in getattr(cat, "quality_questions", []):
        if (not scope or q.get("scope_fingerprint") != scope or q.get("withdrawn")
                or q.get("decision_type") != "policy" or not q.get("decision_key")
                or q.get("text") != payload["text"] or q.get("options") != OPTIONS
                or (q.get("decision_owner") or q.get("related")) != "coefficient_policy"
                or len(claims) != len(ids) or not all(claim in q.get("evidence", []) for claim in claims)):
            continue
        unit = "Rans_" + q["id"]
        block = cat.blocks.get(unit, {})
        auth = block.get("authority") or {}
        answer = q.get("answer")
        if (answer and auth.get("kind") == "question_answer" and auth.get("value") == answer
                and auth.get("id") == q["id"] and auth.get("scope") == scope
                and auth.get("owner") == "coefficient_policy" and auth.get("question") == payload["text"]
                and auth.get("decision_key") == q["decision_key"] and not block.get("superseded_entirely")
                and block.get("active_text", block.get("text")) == answer):
            answers.append((unit, answer))
    if not answers:
        raise ProgramError(payload["text"], owner="coefficient_policy", kind="material", rules=ids,
                           details={"failure_code": "history_zero_months", "actual_material_conflict": True,
                                    "activity_example": example})
    if len(answers) != 1:
        return None
    unit, answer = answers[0]
    if answer not in OPTIONS or (answer == EXCLUDE and not example["nonzero"]):
        # A custom exception or zero divisor needs the normal formula author.
        return None
    cited = [rid for rid, r in rules.items() if r.get("unit") == unit]
    text = "".join(normalized(rules[r]["quote"]).rstrip("。") for r in cited)
    if (not cited or text != normalized(answer) or any(rules[r]["phase"] != "coefficient_policy" for r in cited)):
        return None
    return answer == INCLUDE, cited


def activity_example(program, axes, pop, period, binding, parent):
    """Inspect only eligible source rows, independently of inclusion as a project."""
    from bonus_agent.commission_segments import partition_history_where
    from bonus_core.engine.adaptive import Context

    if binding and binding.get("generated"):
        return binding.get("activity_example")
    if not any(r.values.get(axes["amount"]) == 0 for r in program.sales.rows):
        return None
    groups, _ = program.prepare_population()
    rows = [r for group in groups.values() for r in group]
    current = {(r.values[axes["month"]], r.values[axes["group"]]) for r in rows}
    if binding or parent:
        where = binding["where"] if binding else partition_history_where(pop, program.sales.fields, period)
        if where is None:
            return None
        rows = [r for r in program.sales.rows if program._bool(program.eval(where, Context(row=r)))]
    return contrast(rows, current, axes)
