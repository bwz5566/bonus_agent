"""Reference preflight for redundant scope declarations and invalid checks."""

import re

from bonus_core.engine.adaptive import OPERATORS, ProgramError


def without_scope_echo(candidate, state, already_bound, reviewer, *, simulated=False):
    """Remove only exact reprints of this run's accepted primary definitions.

    Do not compare by sheet, name, subset of columns or loose Python equality.
    The effective draft will still be compiled and independently reviewed.
    """
    from copy import deepcopy
    from bonus_agent.adaptive_audit import deep_receipt
    from bonus_agent.recovery import fingerprint

    if (not isinstance(candidate, dict) or candidate.get("questions")
            or not isinstance(candidate.get("datasets"), dict)
            or not isinstance(candidate.get("checks"), list)
            or not isinstance(already_bound, dict)):
        return None
    collisions = candidate["datasets"].keys() & already_bound.keys()
    if not collisions:
        return None
    try:
        scope = state["specs"]["scope_mapping"]
        receipt = state["receipts"]["scope_mapping"]
        if (not reviewer or not deep_receipt(receipt) or receipt["reviewer"] != reviewer
                or bool(receipt["semantic_review"].get("simulated")) != simulated
                or not receipt["inputs"] or receipt["inputs"] != state["task_inputs"]["scope_mapping"]
                or receipt["output"] != fingerprint(scope)):
            return None
        from bonus_agent.adaptive_compiler import _schema_summary
        if fingerprint(_schema_summary(scope["datasets"], physical=True)) != fingerprint(already_bound):
            return None
        for key in collisions:
            if fingerprint(candidate["datasets"][key]) != fingerprint(scope["datasets"][key]):
                return None
        effective = deepcopy(candidate)
        for key in collisions:
            del effective["datasets"][key]
        return effective, {"datasets": sorted(collisions), "scope_digest": receipt["output"],
                           "submitted_digest": fingerprint(candidate), "effective_digest": fingerprint(effective)}
    except (AttributeError, LookupError, ValueError, TypeError):
        return None


def _unsupported_path(expr, path):
    # Only expose fixed expression keys and list offsets. Never copy an
    # arbitrary operator, expression value, customer name or check message.
    if not isinstance(expr, dict) or len(path) > 48:
        return None
    if isinstance(expr.get("op"), str) and expr["op"] not in OPERATORS:
        return [*path, "op"]
    if isinstance(expr.get("op"), str) and expr["op"] in OPERATORS and isinstance(expr.get("args"), list):
        for i, arg in enumerate(expr["args"]):
            if hit := _unsupported_path(arg, [*path, "args", i]):
                return hit
    if isinstance(expr.get("query"), dict):
        for key in ("where", "value"):
            if hit := _unsupported_path(expr["query"].get(key), [*path, "query", key]):
                return hit
    return None


def reference_compile_issue(candidate, already_bound, error) -> dict | None:
    """Explain this rejected draft only. Do not rewrite it or grant a receipt."""
    if (not isinstance(error, ProgramError) or error.owner != "reference_mapping"
            or error.kind != "contract" or not isinstance(error.details, dict)
            or error.details.get("actual_material_conflict") or error.details.get("failure_code")
            or not isinstance(candidate, dict) or candidate.get("questions")
            or not isinstance(candidate.get("datasets"), dict) or not isinstance(candidate.get("checks"), list)
            or not isinstance(already_bound, dict)):
        return None

    # _merge_map does not emit a structured collision. Require the exact
    # compiler diagnostic AND the actual intersection with the upstream map.
    clash = candidate["datasets"].keys() & already_bound.keys()
    if clash:
        if not all(isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", k)
                   and isinstance(already_bound[k], dict) and already_bound[k].get("fields")
                   and already_bound[k].get("sources") for k in clash):
            return None
        if str(error) != f"数据集 重复声明：{sorted(clash)}":
            return None
        return {"code": "reference_dataset_redeclared", "path": ["datasets", min(clash)],
                "author_check": "该数据集已在 already_bound 中绑定。直接引用原数据集，保留原文要求的字段、关联和核对。"
                                "如已有字段不足，请说明缺少的绑定。修正后提交完整候选，仍须独立复核。"}

    check = error.details.get("check")
    if (not isinstance(check, dict) or not isinstance(check.get("id"), str)
            or error.details.get("supported_ops") != list(OPERATORS)
            or not str(error).startswith(f"参考检查 {check['id']} 使用未支持的运算 ")):
        return None
    matches = [i for i, item in enumerate(candidate["checks"])
               if isinstance(item, dict) and item.get("id") == check["id"]]
    if len(matches) != 1 or candidate["checks"][matches[0]] != check:
        return None
    if path := _unsupported_path(check.get("expr"), ["checks", matches[0], "expr"]):
        return {"code": "reference_check_unsupported_operator", "path": path,
                "author_check": "此处 op 不受支持。按原文使用 supported_ops 中的布尔与比较运算，查表使用 query 对象，"
                                "聚合写在 aggregate。保留实际核对义务，修正后提交完整候选，仍须独立复核。"}
    return None
