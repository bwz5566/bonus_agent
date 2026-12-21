"""Formula memory is scoped advice, never a review or a payout."""
from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_audit import VERSION
from bonus_agent.adaptive_memory import AdaptiveMemory, SOURCE_EVIDENCE
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.formula_drafts import accepted_drafts, current_candidate, draft_key
from bonus_agent.recovery import fingerprint


NAME = "adaptive/project_policy/group/gross"


def fixture():
    cat = Catalog([])
    cat.sheets['S1'] = Sheet("S1", "订单.csv", "订单", [("数量", "月份"), (10, "202701")])
    mapping = {"datasets": {"orders": {"sources": [{"sheet": "S1", "header_row": 1, "columns": {"qty": "A"}}],
                                      "fields": {"qty": {"kind": "number", "unit": "raw"}}}}}
    ref = {"datasets": {}}
    proposal = {"metrics": {"volume": {"label": "总数量", "type": "number", "owner": "project_policy",
                                       "rules": ["R1:1"], "expr": {"query": {
                                           "dataset": "$project", "aggregate": "sum", "match": {},
                                           "empty": "error", "nulls": "error", "value": {"field": "qty"}}}}},
                "formula_bindings": {}, "parameters": {}, "checks": [], "schedules": {}}
    payload = {"identity": "batch", "node": NAME, "instructions": "Test",
               "data": {"group": {"metrics": {"volume": "数量合计"}}}}
    review = {"status": "PASS", "reviewer": "independent", "semantic_review": {
        "semantic_review_policy": VERSION, "decision": "PASS", "thinking": True, "response_digest": "review"}}
    state = {"status": "OK", "period": "202701", "profile": "p", "model_route_fingerprint": "model",
             "mode": "test", "files": {"订单.csv": "a", "政策.md": "r"}, "source_order": ["订单.csv", "政策.md"],
             "adaptive_rule_obligation_index": {"R1:1": {"unit": "R1", "source": {"file": "政策.md"}, "quote": "合计数量。"}},
             "adaptive_rule_unit_proofs": {"R1": {"digest": "r", "proposal": {"clauses": []}}},
             "specs": {"scope_mapping": mapping, "reference_mapping": ref, NAME: proposal},
             "receipts": {"scope_mapping": {"output": fingerprint(mapping)}, "reference_mapping": {"output": fingerprint(ref)},
                          "basis_review": review, "settlement_review": review,
                          NAME: {**review, "inputs": "input", "output": fingerprint(proposal)}},
             "task_inputs": {NAME: "input"}}
    key = draft_key(state, cat, "alpha", payload)
    assert key
    state["adaptive_formula_inputs"] = {NAME: {"inputs": "input", "simulated": False, "key": key}}
    sources = {"origin": {"proposal": {"clauses": []}, "proposal_digest": fingerprint({"clauses": []}),
                          "status": "case_validated", "profile": "p", "period": "202701",
                          "review_receipt": "pass", "source_sha": "r", "evidence_version": SOURCE_EVIDENCE, "simulated": False}}
    return state, cat, payload, sources, key


@pytest.mark.parametrize("factor", ["period", "profile", "model", "policy", "new_sheet", "headers", "schema",
                                   "withdrawn", "revision", "scenario", "raw", "mode", "dependency", "simulated"])
def test_exact_eligibility_is_tighter_than_data_equality(factor):
    state, cat, payload, _, key = fixture()
    payload["identity"] = "new"
    state["files"]["订单.csv"] = "new-data"
    cat.sheets["S1"].rows[1] = (150, "202701")
    assert draft_key(state, cat, "alpha", payload) == key
    if factor == "period": state["period"] = "202702"
    if factor == "profile": state["profile"] = "new"
    if factor == "model": state["model_route_fingerprint"] = "route2"
    if factor == "mode": state["mode"] = "award"
    if factor == "policy": state["files"]["政策.md"] = "new-policy"
    if factor == "new_sheet": cat.sheets["S2"] = Sheet("S2", "新表", "新表", [])
    if factor == "headers": cat.sheets["S1"].rows[0] = ("箱数", "月份")
    if factor == "schema":
        scope = state["specs"]["scope_mapping"]
        scope["datasets"]["orders"]["fields"]["qty"]["unit"] = "percent"
        state["receipts"]["scope_mapping"]["output"] = fingerprint(scope)
    if factor == "raw": state["adaptive_rule_obligation_index"]["R1:1"]["quote"] = "计算件数"
    if factor == "withdrawn": state["questions"] = [{"withdrawn": True}]
    if factor == "dependency": payload["data"]["dependency_digest"] = "different"
    if factor == "revision": payload["data"]["financial_revision"] = {"note": "修订"}
    scenario = "beta" if factor == "scenario" else "alpha"
    assert draft_key(state, cat, scenario, payload, simulated=factor == "simulated") != key


@pytest.mark.parametrize("fault", [
    "stale_receipt", "stale_input", "literal", "simulated", "roster", "review", "answers", "unverified",
    "text", "schedule", "hidden_note", "checks", "param", "symbol", "payload"
])
def test_ineligible_formulas_do_not_leave_the_case(fault):
    state, _, _, sources, key = fixture()
    assert list(accepted_drafts(state, sources)) == [key]
    group = state["specs"][NAME]
    metric = group["metrics"]["volume"]
    if fault == "stale_input": state["task_inputs"][NAME] = "stale"
    if fault == "literal": metric.update(expr={"num": "95000"})
    if fault == "simulated": state["receipts"][NAME]["semantic_review"]["simulated"] = True
    if fault == "roster": state["recipient_overrides"] = {"id": "name"}
    if fault == "review": state["receipts"]["basis_review"] = {}
    if fault == "answers": state["questions"] = [{"answer": "批次例外"}]
    if fault == "unverified": state["receipts"][NAME]["status"] = "REVISE"
    if fault == "text": metric["expr"] = {"op": "eq", "args": [{"field": "person"}, "某员工"]}
    if fault == "schedule": group["schedules"] = {"table": {"cases": [10, 20]}}
    if fault == "hidden_note": metric.update(note="涉及特定名单")
    if fault == "checks": group["checks"] = [{"message": "金额有差异"}]
    if fault == "param": group["parameters"]["p"] = {"source": {"value": 500}}
    if fault == "symbol": group["formula_bindings"]["R1:1"] = {"target":"volume","symbols":{"某客户":{"ref":"qty"}}}
    if fault == "payload": metric.update(expr={"query": {"value": 123, "match": 234}})
    state["receipts"][NAME]["output"] = "stale" if fault == "stale_receipt" else fingerprint(group)
    assert not accepted_drafts(state, sources)


def test_withdrawal_seen_by_already_open_reader_and_corruption_is_ignored(tmp_path):
    state, _, payload, sources, key = fixture()
    store = tmp_path / "memory.json"
    mem = AdaptiveMemory(store, "alpha")
    mem.data["sources"] = sources
    mem.data["formula_drafts"] = accepted_drafts(state, sources)
    assert "总数量" not in json.dumps(mem.data["formula_drafts"], ensure_ascii=False)
    store.write_text(json.dumps(mem.data), encoding="utf8")
    group = payload["data"]["group"]
    candidate, proof = current_candidate(mem, key, state, group)
    assert candidate["metrics"]["volume"]["label"] == "数量合计"
    assert "status" not in proof and "approval" not in proof
    candidate["metrics"].clear()
    assert current_candidate(mem, key, state, group)[0]["metrics"]
    bad = deepcopy(mem.data)
    bad["formula_drafts"][key]["draft"]["metrics"] = {}
    store.write_text(json.dumps(bad), encoding="utf8")
    assert current_candidate(mem, key, state, group) is None
    store.write_text(json.dumps(mem.data), encoding="utf8")
    other = AdaptiveMemory(store, "alpha")
    other.withdraw([("sources","origin")], "撤回错误依据", "测试")
    assert current_candidate(mem, key, state, group) is None


def test_parameter_coordinates_require_the_same_policy_file_sheet_and_row():
    state, cat, payload, sources, _ = fixture()
    param = {"source": {"sheet": "S1", "row": 2, "column": "A"}, "kind": "ratio", "unit": "raw", "rules": ["R1:1"]}
    state["specs"][NAME]["parameters"]["factor"] = param
    state["receipts"][NAME]["output"] = fingerprint(state["specs"][NAME])
    assert not accepted_drafts(state, sources)  # A numeric transaction, not an audited policy cell.
    policy = state["adaptive_rule_obligation_index"]["R1:1"]
    policy["unit"] = "S1R2"
    state["adaptive_rule_unit_proofs"]["S1R2"] = state["adaptive_rule_unit_proofs"].pop("R1")
    assert draft_key(state, cat, "alpha", payload) is None
    policy["source"]["file"] = "订单.csv"
    key = draft_key(state, cat, "alpha", payload)
    assert key
    state["adaptive_formula_inputs"][NAME]["key"] = key
    assert accepted_drafts(state, sources)
    state["files"]["订单.csv"] = "changed-row-order"
    assert draft_key(state, cat, "alpha", payload) != key
    param["source"]["row"] = 3
    state["receipts"][NAME]["output"] = fingerprint(state["specs"][NAME])
    assert not accepted_drafts(state, sources)
