"""Build a new reference candidate after a verified answer.

Previous evidence can supply read definitions only. No review result, check
result, amount, or approval is copied. The ordinary full compiler, physical
checks, and independent reviewer must all see the new candidate.
"""
from __future__ import annotations

from copy import deepcopy

from bonus_agent.commission_sources import ChainError
from bonus_agent.recovery import fingerprint
from bonus_agent.reference_continuity import _prior
from bonus_agent.reference_resume import answered_lookup
from bonus_agent.reference_trial import lookup_trial
from bonus_core.engine.adaptive import ProgramError


_TASK = "reference_mapping"


def _range(source, sheet):
    # Do not transfer row filters, pivot assumptions, or altered windows.
    if source.keys() - {"sheet", "columns", "header_row", "start_row", "end_row"}:
        return None
    header = source["header_row"]
    return (header, source.get("start_row", header + 1), source.get("end_row", len(sheet.rows)))


def _locate(cat, source, tested, trial):
    """Map the actual tested fields onto another locally named view."""
    view, = source["sources"]
    probe, = tested["sources"]
    sheet = cat.sheets[trial["sheet"]]
    if (view["sheet"] != sheet.id or probe["sheet"] != sheet.id
            or _range(view, sheet) != (view["header_row"], view["header_row"] + 1, len(sheet.rows))
            or _range(view, sheet) != _range(probe, sheet)
            or source["grain"]["kind"] != "detail" or source["grain"]["keys"]
            or source.get("relationships")):
        return None
    columns = view["columns"]
    if (len(set(columns.values())) != len(columns) or trial["nonzero_column"] in columns.values()
            or set(columns) != set(source["fields"])):
        return None
    inverse = {col: field for field, col in columns.items()}
    result = {}
    for key in [*trial["by"], *trial["pairs"].values()]:
        actual = inverse[trial["columns"][key]]
        a, b = source["fields"][actual], tested["fields"][key]
        if any(a.get(k, default) != b.get(k, default) for k, default in (
                ("kind", None), ("unit", "raw"), ("nullable", None), ("normalize", "trim"))):
            return None
        result[key] = actual
    return result


def _prepare(stored, state, catalog, record, trial):
    # Revision owners persist after the revision is processed. The ticket,
    # source epoch and caller already require the exact financial version.
    if set(state.get("revision_owners", ())) != set(stored.get("revision_owners", ())):
        return None
    rules = state["adaptive_rule_obligation_index"]
    from bonus_agent.reference_answer_evidence import answer_parts, link_answer_clauses
    parts = answer_parts(catalog, rules, trial)
    if not parts:
        return None
    decision, companions = parts
    submitted = record["candidate"]
    source = submitted["datasets"][record["dataset"]]
    if submitted.get("structural_checks") or submitted.get("source_checks"):
        return None
    # The local rehearsal proves only its own checks. Never drop a second
    # proposed obligation to replace it with a prior read definition.
    if (set(submitted["datasets"]) != {record["dataset"]}
            or [c["id"] for c in submitted["checks"]] != trial["checks"]
            or len(set(trial["checks"])) != len(trial["checks"])):
        return None
    sid = trial["sheet"]
    sheet = catalog.sheets[sid]
    position = {"file": sheet.file, "coordinate": sheet.name, "kind": "sheet"}
    if any(context.get("source_manifest", {}).get(sid) != position for context in (stored, state)):
        return None
    binding = trial["prior_check_rule"]
    cited = [binding, *(a["rule"] for a in trial["aliases"])]
    previous = stored.get("specs", {}).get(_TASK)
    if previous is not None:
        probed = _prior(stored, state, record)
        if not probed or previous.keys() - {"datasets", "checks", "source_checks", "structural_checks"}:
            return None
        from bonus_agent.adaptive_rules import _walk
        referenced = {rid for _, item in _walk(previous["datasets"]) for rid in item.get("rules", [])}
        if (any(previous.get(k) for k in ("checks", "source_checks", "structural_checks"))
                or any(stored["adaptive_rule_obligation_index"].get(rid) != rules[rid]
                       for rid in referenced.union(cited))):
            return None
        datasets = deepcopy(probed[0])
        name, = [key for key, ds in datasets.items() if any(s["sheet"] == sid for s in ds["sources"])]
        ds = datasets[name]
        if binding not in ds.get("rules", []):
            return None
    else:
        # No previously accepted full mapping: modify only this isolated
        # failed draft. It may still be incomplete; run the full gate below.
        datasets = deepcopy(submitted["datasets"])
        name = record["dataset"]
        ds = datasets[name]
        for key, change in trial["column_changes"].items():
            ds["sources"][0]["columns"][key] = change["to"]
    keys = _locate(catalog, ds, source, trial)
    if not keys:
        return None
    column = trial["nonzero_column"]
    field = "nonzero_" + column
    if field in ds["fields"]:
        return None
    ds["fields"][field] = {"kind": "number", "nullable": False, "rules": [decision]}
    ds["sources"][0]["columns"][field] = column
    op = {"dataset": name, "by": {keys[k]: v for k, v in trial["by"].items()},
          "pairs": {k: keys[v] for k, v in trial["pairs"].items()},
          "nonzero": {"field": field, "rule": decision},
          "aliases": [{**item, "field": keys[item["field"]]} for item in trial["aliases"]]}
    check = {"id": "verified_comparison_" + fingerprint(op)[:16],
             "expr": {"compare_by_key": op}, "rules": [*cited, decision],
             "message": "按本批已确认的范围核对时，明细与主表的对应字段不一致。", "owner": _TASK}
    candidate = {"datasets": datasets, "checks": [check]}
    question, = stored["events"][-1]["result"]["questions"]
    details = link_answer_clauses(catalog, state["specs"]["scope_mapping"], candidate, rules, trial,
                                  decision, companions, question)
    if details is None:
        return None
    proof = {"dataset": name, "sheet": sid, "check": check["id"], "decision": decision,
             "bound_fields": sorted([*keys.values(), field]), "answer_evidence": details,
             "objects": trial["objects"], "retained_datasets": sorted(set(datasets) - {name}),
             "previous_binding": fingerprint(previous) if previous else None,
             "previous_failure": record["digest"], "requires_independent_review": True}
    return candidate, proof


def _terms(expr):
    # Only an unconditional conjunction can be split into obligations.
    if isinstance(expr, dict) and expr.get("op") == "and":
        for item in expr["args"]:
            yield from _terms(item)
    else:
        yield fingerprint(expr)


def _projection(dataset, fields):
    """Keep the checked fields and row window, not labels or unrelated columns."""
    def project(view):
        return {**view, "columns": {k: view["columns"][k] for k in fields}}
    def operand(field):
        return {k: v for k, v in field.items() if k not in ("label", "rules")}
    return fingerprint({"sources": [project(view) for view in dataset["sources"]],
                        "fields": {k: operand(dataset["fields"][k]) for k in fields}})


def checked_obligation(proposed, proof):
    """Called only after executing the freshly built comparison on all objects."""
    check, = [c for c in proposed["checks"] if c["id"] == proof["check"]]
    name, fields = proof["dataset"], proof["bound_fields"]
    return {"dataset": name, "fields": fields, "rules": sorted(check["rules"]),
            "terms": sorted(_terms(check["expr"])),
            "projection": _projection(proposed["datasets"][name], fields)}


def require_obligation(current, obligation):
    """Check a revision without implicitly deciding the disputed business issue."""
    name = obligation["dataset"]
    try:
        retained = {t for c in current["checks"] if set(obligation["rules"]) <= set(c["rules"])
                    for t in _terms(c["expr"])}
        if (set(obligation["terms"]) <= retained and
                _projection(current["datasets"][name], obligation["fields"]) == obligation["projection"]):
            return
    except (LookupError, TypeError, AttributeError):
        pass
    raise ProgramError(f"修改后，{name} 没有保留本次答复已核实的全部核对条件或原始列。"
                       "请保留已核实的核对项，再对有问题的部分修改。有新依据时请明确指出冲突原文。",
                       owner=_TASK, kind="binding", dataset=name, rules=obligation["rules"],
                       details={"failure_code": "answered_comparison_changed",
                                "checked_fields": obligation["fields"]})


def resumed_obligation(state, inputs, epoch):
    """Only this task's current material, answer and rule context is eligible."""
    for event in reversed(state.get("events", [])):
        if event.get("node") != _TASK + "/answered_binding_candidate" or event.get("status") != "PASS":
            continue
        result = event.get("result")
        if (isinstance(result, dict) and result.get("inputs") == inputs
                and result.get("epoch") == epoch and result.get("review_status") == "PENDING"):
            return result.get("obligation")


def prepare_answered_binding(stored, state, catalog, reviewer, period):
    """Optional, private candidate. No model-supplied trial or receipts."""
    try:
        if record := answered_lookup(stored, state, catalog, reviewer):
            trial = lookup_trial(catalog, state["specs"]["scope_mapping"],
                                 state["adaptive_rule_obligation_index"], period, record)
            if trial:
                return _prepare(stored, state, catalog, record, trial)
    except (ProgramError, ChainError, LookupError, TypeError, ValueError, ArithmeticError, AttributeError):
        pass
    return None
