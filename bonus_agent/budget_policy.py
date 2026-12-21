"""Evidence for a missing zero-budget decision, separate from absent data."""

import json
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint


def budget_zero_authority(quote):
    """Recognize an explicit final coefficient, never a question/decimal prefix."""
    text = re.sub(r"^\d+[.、]", "", normalized(quote))
    match = re.fullmatch(
        r"(?P<target>[\w]{0,20}?)达成(?:率|比例)查不到预算[,、]当月预算(?:为|等于|=)0"
        r"(?:[,、]或计算出错)?时[,、]该项系数(?:指定|固定|取)(?:为)?([+-]?\d+(?:\.\d+)?)[。.]?",
        text,
    )
    if not match or re.search(r"不含|仅限|除外|例如|假设|示例|是否|不能|不应|禁止|不使用", text):
        return None
    return match["target"], Decimal(match[2])


def zero_budget_question(state, failure):
    """Only ask about the denominator of the engine's own verified grouped ratio."""
    info = failure.get("details") or {}
    if (failure.get("owner") != "coefficient_policy" or info.get("failure_code") != "zero_denominator"
            or not failure.get("key")):
        return None
    task = "adaptive/coefficient_policy/source_group_budget"
    proof = state.get("specs", {}).get(task)
    receipt = state.get("receipts", {}).get(task, {})
    if (not proof or receipt.get("status") != "PASS" or receipt.get("output") != fingerprint(proof)
            or receipt.get("confidence") != "deterministic_group_budget"):
        return None
    candidates = [(rid, row) for rid, row in proof["bindings"].items()
                  if len(row.get("metrics", [])) == 4 and row["metrics"][2] == failure.get("metric")]
    if len(candidates) != 1:
        return None
    rid, binding = candidates[0]
    total, denominator, ratio, factor = binding["metrics"]
    division = {"op": "div", "args": [{"ref": total}, {"ref": denominator}]}
    missing = {"op": "is_missing", "args": [{"ref": denominator}]}
    metrics = proof["metrics"]
    if (info.get("expression") != division or rid not in (failure.get("rules") or [])
            or metrics[ratio]["expr"] != {"op": "if", "args": [missing, None, division]}
            or rid not in metrics[factor]["rules"]):
        return None
    rules = state.get("adaptive_rule_obligation_index", {})
    source = rules.get(rid, {})
    quote = source.get("quote", "")
    if not source.get("unit") or "查不到预算" not in normalized(quote):
        return None
    target = binding["prefix"]
    # Uncompiled or conflicting zero policies require diagnosis, not a new vote.
    for rule in rules.values():
        text = normalized(rule.get("quote", ""))
        if "预算" in text and re.search(r"(?:为|等于|=|是|≤|小于等于)(?:0(?![\d.])|零)", text):
            explicit = budget_zero_authority(text)
            if not explicit or explicit[0] in ("", target):
                return None
    try:
        if Fraction(str(info["denominator"])) != 0:
            return None
        num = Fraction(str(info["numerator"]))
        fallback = Decimal(binding["fallback"])
        key = json.loads(failure["key"])
    except (KeyError, ValueError, TypeError, InvalidOperation, ZeroDivisionError):
        return None
    if not fallback.is_finite() or not isinstance(key, list) or not key:
        return None
    project = " / ".join(map(str, key))
    display = str(info["numerator"]) if num.denominator != 1 else str(num.numerator)
    return {
        "decision_type": "policy",
        "text": f"{target}达成率遇到当月预算明确填了 0 时，是否也按找不到预算处理，直接取系数 {fallback}？",
        "identified": f"原文写了查不到预算时的系数。实际查到了预算记录，金额为 0。"
                      f"核对项目 {project} 时，这一组的实际销售额为 {display}，不能除以 0。",
        "missing": f"未明确{target}预算为 0 时该用什么系数。若有另一套规则，请写明算法及适用范围。",
        "impact": "这会影响同一分组下的提成系数及计提金额。非零预算仍按原规则计算。",
        "example": f"例如销售额为 100、预算为 0，若采用缺预算口径，最终系数直接取 {fallback}，无需再查档。",
        "options": [f"{target}达成率查不到预算、当月预算为0时，该项系数指定为{fallback}。"],
        "source": {"id": source["unit"], "quote": quote},
    }
