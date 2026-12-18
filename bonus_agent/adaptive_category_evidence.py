"""Small, complete projections of the evaluated population for rate-table selection."""
from collections import Counter
from copy import deepcopy
import json

from bonus_core.engine.adaptive import ProgramError


def _encoded(values):
    return json.dumps(values, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def joint_categories(program, domains, *, max_groups=48, max_chars=6000):
    """A profile is all-or-nothing. Never infer a cross product from single-column counts."""
    if not 2 <= len(domains) <= 16:
        return None
    selectors = sorted(domains)
    counts = Counter()
    for ctx, _ in program._contexts.values():
        values = []
        for name in selectors:
            source, field = (ctx.keys, name[4:]) if name.startswith("key:") else (ctx.metrics, name)
            if field not in source:
                return None
            value = source[field]
            if value is not None and not isinstance(value, (str, bool)):
                return None
            values.append(value)
        row = _encoded(values)
        if len(row) > max_chars:
            return None
        counts[row] += 1
        if len(counts) > max_groups:
            return None
    if not counts:
        return None
    profile = {"selectors": selectors,
               "groups": [{"values": json.loads(row), "count": counts[row]} for row in sorted(counts)]}
    return profile if len(_encoded(profile)) <= max_chars else None


def validate_actual_selectors(binding, profile, owner):
    """Called after shape checks. Keep unused, documented branches and the full evaluator."""
    names = binding["selectors"]
    if not profile or not names or not set(names).issubset(profile["selectors"]):
        return
    indices = [profile["selectors"].index(n) for n in names]
    supplied = {_encoded(case["values"]) for case in binding["cases"]}
    missing = Counter()
    for group in profile["groups"]:
        key = _encoded([group["values"][i] for i in indices])
        if key not in supplied:
            missing[key] += group["count"]
    if missing:
        raise ProgramError(
            "费率选择未覆盖本期全部实际组合。请逐项核对制度和已确认答复，不能默认套用其他档位。",
            owner=owner, kind="coverage",
            details={"selectors": list(names),
                     "missing_combinations": [{"values": json.loads(k), "count": missing[k]}
                                              for k in sorted(missing)]},
        )


def confirmed_policy_sources(proof, checks, rules, units):
    """Forward only the current user answers tied to verified, relevant table indexes.

    This is evidence for the author and independent reviewer, never a new
    coverage receipt. Preserve exceptions in the original answer.
    """
    tables = {s["table"] for s in proof["schedules"].values() if s.get("table")}
    result = {}
    for rid, check in sorted(checks.items()):
        evidence = check.get("execution_evidence") or {}
        if evidence.get("kind") != "policy_source_index":
            continue
        entries = [e for e in evidence["entries"] if e["table"] in tables]
        uid = rules.get(rid, {}).get("unit")
        auth = units.get(uid, {}).get("authority") or {}
        if not entries or auth.get("kind") != "question_answer" or not auth.get("statement"):
            continue
        target = result.setdefault(uid, {"question": auth.get("question", ""),
                                          "statement": auth["statement"], "entries": []})
        for entry in entries:
            if entry not in target["entries"]:
                target["entries"].append(deepcopy(entry))
    return result
