"""Use the production reference compiler. No model calls, workbook access or approvals."""
from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_compiler import _schema_summary, validate_reference_contract
from bonus_agent.reference_preflight import reference_compile_issue
from bonus_core.engine.adaptive import ProgramError
from tests.test_reference_comparison import packet


def rejected(*, duplicate=False, expr=None):
    args = packet()
    scope, draft = args[-2:]
    if duplicate:
        draft["datasets"]["orders"] = deepcopy(scope["datasets"]["orders"])
    if expr is not None:
        draft["checks"][0].update(expr=expr, message="private-customer")
    with pytest.raises(ProgramError) as caught:
        validate_reference_contract(*args)
    return draft, _schema_summary(scope["datasets"], physical=True), caught.value


def _current_scope():
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.recovery import fingerprint
    *_, scope, draft = packet()
    draft["datasets"]["orders"] = deepcopy(scope["datasets"]["orders"])
    receipt = {"status": "PASS", "inputs": "current", "output": fingerprint(scope), "reviewer": "independent",
               "semantic_review": {"semantic_review_policy": VERSION, "thinking": True,
                                   "response_digest": "verified", "decision": "PASS"}}
    state = {"specs": {"scope_mapping": scope}, "receipts": {"scope_mapping": receipt},
             "task_inputs": {"scope_mapping": "current"}}
    return draft, state, _schema_summary(scope["datasets"], physical=True)


def test_exact_scope_echo_preserves_all_checks_and_inputs():
    from bonus_agent.reference_preflight import without_scope_echo
    draft, state, bound = _current_scope()
    before = deepcopy((draft, state, bound))
    effective, proof = without_scope_echo(draft, state, bound, "independent")
    assert (draft, state, bound) == before
    assert set(effective["datasets"]) == {"shifts"} and proof["datasets"] == ["orders"]
    assert effective["checks"] == draft["checks"]
    assert proof["submitted_digest"] != proof["effective_digest"]
    validate_reference_contract(*packet()[:-1], effective)


@pytest.mark.parametrize("fault", ["unit", "rule", "question", "epoch", "unapproved", "simulation",
                                   "projection", "receipt", "typed", "view", "name"])
def test_similar_upstream_or_unverified_binding_is_not_removed(fault):
    from bonus_agent.reference_preflight import without_scope_echo
    draft, state, bound = _current_scope()
    ds = draft["datasets"]["orders"]
    receipt = state["receipts"]["scope_mapping"]
    if fault == "unit":
        ds["fields"]["rate"]["unit"] = "percent"
    elif fault == "rule":
        ds["rules"].append("additional:1")
    elif fault == "question":
        draft["questions"] = [{"text": "是否使用原表？"}]
    elif fault == "epoch":
        receipt["inputs"] = "previous"
    elif fault == "unapproved":
        receipt["status"] = "REVISE"
    elif fault == "simulation":
        receipt["semantic_review"]["simulated"] = True
    elif fault == "projection":
        bound["orders"]["physical_bindings"] = []
    elif fault == "receipt":
        state["specs"]["scope_mapping"]["population"]["where"] = False
    elif fault == "typed":
        ds["fields"]["group"]["nullable"] = 0
    elif fault == "view":
        ds["sources"][0]["columns"]["rate"] = "A"
    elif fault == "name":
        draft["datasets"]["other"] = draft["datasets"].pop("orders")
    assert without_scope_echo(draft, state, bound, "independent") is None


def test_exact_redeclaration_is_not_a_same_sheet_heuristic():
    draft, bound, error = rejected(duplicate=True)
    saved = deepcopy((draft, bound, error.diagnostic()))
    issue = reference_compile_issue(draft, bound, error)
    assert issue["code"] == "reference_dataset_redeclared"
    assert issue["path"] == ["datasets", "orders"] and "already_bound" in issue["author_check"]
    assert "独立复核" in issue["author_check"] and "status" not in issue
    assert (draft, bound, error.diagnostic()) == saved
    assert reference_compile_issue(draft, {}, error) is None
    draft["datasets"]["history_projection"] = draft["datasets"].pop("orders")
    assert reference_compile_issue(draft, bound, error) is None


@pytest.mark.parametrize("nested", [False, True])
def test_unsupported_operator_has_only_a_safe_physical_path(nested):
    unsupported = {"op": "private-operation", "args": ["private-data"]}
    expr = {"op": "eq", "args": [1, unsupported]} if nested else unsupported
    draft, bound, error = rejected(expr=expr)
    saved = deepcopy((draft, bound, error.diagnostic()))
    issue = reference_compile_issue(draft, bound, error)
    assert issue["code"] == "reference_check_unsupported_operator"
    assert issue["path"] == ["checks", 0, "expr"] + (["args", 1] if nested else []) + ["op"]
    assert "private" not in json.dumps(issue) and "独立复核" in issue["author_check"]
    assert (draft, bound, error.diagnostic()) == saved
    updated = deepcopy(draft)
    updated["checks"][0]["expr"] = {"op": "eq", "args": [1, 2]}
    assert reference_compile_issue(updated, bound, error) is None


@pytest.mark.parametrize("case", ["owner", "data", "material", "questions", "ambiguous", "unrelated", "missing_ops"])
def test_no_guess_for_unrelated_or_unproven_failure(case):
    draft, bound, error = rejected(expr={"op": "empty", "args": [{"op": "query", "args": []}]})
    if case == "owner":
        error.owner = "scope_mapping"
    elif case == "data":
        error.kind = "data"
    elif case == "material":
        error.details["actual_material_conflict"] = True
    elif case == "questions":
        draft["questions"] = [{"text": "待确认"}]
    elif case == "ambiguous":
        draft["checks"].append(deepcopy(draft["checks"][0]))
    elif case == "unrelated":
        error = ProgramError("检查项格式错误", owner="reference_mapping")
    else:
        error.details.pop("supported_ops")
    assert reference_compile_issue(draft, bound, error) is None
