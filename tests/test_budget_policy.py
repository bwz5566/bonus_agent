"""Zero is an observed amount, not an absent record or an implied coefficient."""
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import json

import pytest

from bonus_agent.budget_policy import budget_zero_authority, zero_budget_question
from bonus_agent.case import save_case
from bonus_agent.commission_chain import _save_root_review, canonical_business_question
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import CalculationProgram, ProgramError


@pytest.mark.parametrize("quote", [
    "达成率查不到预算、当月预算为0.1时，该项系数指定为1。",
    "达成率查不到预算、当月预算为0时，该项系数指定为1？",
    "达成率查不到预算、当月预算为0时，该项系数不应指定为1。",
    "达成率查不到预算、当月预算为0时，该项系数指定为1%。",
    "达成率查不到预算、当月预算为0时，该项系数指定为1，另有例外。",
    "达成率查不到预算时，该项系数指定为1。",
])
def test_zero_rule_must_be_explicit(quote):
    assert budget_zero_authority(quote) is None


def test_unqualified_statement_and_target_specific_answer_do_not_have_the_same_scope():
    text = "达成率查不到预算、当月预算为0时，该项系数指定为0.85。"
    assert budget_zero_authority(text) == ("", Decimal("0.85"))
    assert budget_zero_authority("门店" + text) == ("门店", Decimal("0.85"))
    assert budget_zero_authority("6. 达成率查不到预算、当月预算为 0、或计算出错时，该项系数指定为 1。") == ("", 1)


def incident():
    task = "adaptive/coefficient_policy/source_group_budget"
    divide = {"op": "div", "args": [{"ref": "revenue"}, {"ref": "plan"}]}
    condition = {"op": "is_missing", "args": [{"ref": "plan"}]}
    proof = {
        "bindings": {"a": {"metrics": ["revenue", "plan", "ratio", "factor"],
                           "prefix": "门店", "fallback": "0.85"}},
        "metrics": {"ratio": {"expr": {"op": "if", "args": [condition, None, divide]}},
                    "factor": {"rules": ["a"]}},
    }
    state = {
        "specs": {task: proof},
        "receipts": {task: {"output": fingerprint(proof), "confidence": "deterministic_group_budget",
                            "status": "PASS"}},
        "adaptive_rule_obligation_index": {"a": {"unit": "R1", "quote": "查不到预算时，匹配系数指定0.85"}},
    }
    error = {
        "owner": "coefficient_policy", "metric": "ratio", "key": '["202711","West","X-02"]', "rules": ["a"],
        "details": {"failure_code": "zero_denominator", "denominator": 0, "numerator": 731,
                    "expression": deepcopy(divide)},
    }
    return state, error


def test_exact_denominator_observation_can_ask_a_scoped_question_and_not_make_a_decision():
    state, failure = incident()
    before = deepcopy(state)
    question = canonical_business_question(zero_budget_question(state, failure))
    assert question["decision_type"] == "policy"
    assert "731" in question["identified"] and "X-02" in question["identified"]
    assert question["source"]["quote"] == state["adaptive_rule_obligation_index"]["a"]["quote"]
    assert not question.get("answer") and state == before
    response, = question["options"]
    assert budget_zero_authority(response) == ("门店", Decimal("0.85"))
    state["adaptive_rule_obligation_index"]["reply"] = {"unit": "Rans_1", "quote": response}
    assert zero_budget_question(state, failure) is None


@pytest.mark.parametrize("change", ["unrelated", "missing", "nonzero", "inverted", "tampered", "other_rule"])
def test_never_expand_business_questions_beyond_the_actual_verified_division(change):
    state, failure = incident()
    if change == "unrelated":
        failure["metric"] = "inventory"
    if change == "missing":
        failure["details"]["denominator"] = None
    if change == "nonzero":
        failure["details"]["denominator"] = 0.001
    if change == "inverted":
        failure["details"]["expression"]["args"].reverse()
    if change == "tampered":
        next(iter(state["specs"].values()))["bindings"]["a"]["fallback"] = "2"
    if change == "other_rule":
        state["adaptive_rule_obligation_index"]["b"] = {"unit": "R2", "quote": "预算为零时不适用该计划。"}
    assert zero_budget_question(state, failure) is None


@pytest.mark.parametrize("exact", [False, True])
def test_zero_diagnostic_roundtrips_through_strict_case_json(tmp_path, exact):
    engine = object.__new__(CalculationProgram)
    with pytest.raises(ProgramError) as exc:
        engine.eval({"op": "div", "args": [712, 0]}, None, exact=exact)
    diagnostic = exc.value.diagnostic()
    assert isinstance(diagnostic["details"]["numerator"], Fraction if exact else Decimal)
    original = deepcopy(diagnostic)
    history = {}
    _save_root_review(history, "key", {"status": "UNRESOLVED", "failure": diagnostic,
                                      "repair_plan": {"evidence": diagnostic["details"]}})
    out = save_case(tmp_path, {"rounds": [], "workspace": {"workflow": {"fixed_commission": {
        "adaptive_root_diagnoses": history,
    }}}})
    saved = json.loads(out.read_text(encoding="utf8"))
    review = saved["workspace"]["workflow"]["fixed_commission"]["adaptive_root_diagnoses"]["key"]
    assert review["failure"]["details"]["numerator"] == "712"
    assert review["repair_plan"]["evidence"]["denominator"] == "0"
    assert diagnostic == original
