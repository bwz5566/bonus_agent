"""A real ambiguous-column lookup gets one author retry, never a review waiver."""
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from bonus_agent import case as cases, commission_revision
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts, _write_sources
from test_adaptive_program import fld, key, op, query


@pytest.mark.parametrize("wrong_id, code", [("other", "lookup_empty"), ("0007", "lookup_duplicate")])
@pytest.mark.parametrize("repeat", [False, True])
def test_reference_lookup_retry_requires_fresh_review(tmp_path, wrong_id, code, repeat):
    directory = tmp_path / "materials"
    files = _write_sources(directory)
    policy = directory / "entirely_new_rules.md"
    text = policy.read_text(encoding="utf8").replace("办事处与合同编号", "合同编号")
    policy.write_text(text.replace("实际回款数据每合同唯一", "用首列合同号，按合同核对办事处一致"), encoding="utf8")
    source = directory / "quality.xlsx"
    book = load_workbook(source)
    for row, (agreement, office) in enumerate([("Agreement", "Office"), ("0007", "N"), (wrong_id, "S")], 1):
        book.active.cell(row, 3, agreement)
        book.active.cell(row, 4, office)
    book.save(source)
    book.close()
    calls = []

    class LookupContracts(Contracts):
        def reply(self, msg):
            packet = json.loads(msg[-1]["content"])
            candidate = super().reply(msg)
            if packet["current_node"] != "reference_mapping":
                return candidate
            feedback = packet.get("specific_counterexample", "")
            calls.append(("author", bool(feedback)))
            if feedback:
                assert code in feedback and "reference_key_evidence" in feedback
            data = candidate["datasets"]["collection"]
            data["grain"].update(kind="detail", keys=[])
            data["fields"]["office"] = {"kind": "text", "nullable": False}
            data["sources"][0]["columns"].update(office="D", agreement="A" if feedback and not repeat else "C")
            original = query("$project", "unique", fld("office"), duplicates="identical")
            mapped = query("collection", "unique", fld("office"), match={"agreement": key("agreement")},
                           duplicates="identical")
            candidate["checks"] = [{"id": "office_check", "expr": op("eq", original, mapped),
                                     "message": "合同办事处不一致", "rules": [self.rid("ref")]}]
            return candidate

        def reviewer(self, msg):
            packet = json.loads(msg[-1]["content"])
            if packet["current_node"] == "reference_mapping":
                passed = packet["candidate_validation"]["status"] == "PASS"
                draft = packet["candidate"]
                columns = draft["datasets"]["collection"]["sources"][0]["columns"]
                calls.append(("review", passed, columns["agreement"]))
                if passed:
                    measured, = packet["input"]["reference_key_evidence"]
                    assert measured["selected"] == "A" and measured["columns"]["C"]["missing"] == 1
                else:
                    columns["agreement"] = "A"
                    return json.dumps({"status": "REVISE", "reason": "按原文使用第一列合同号", "replacement": draft})
            return super().reviewer(msg)

    contracts = LookupContracts()
    contracts.bad_gross = False
    contracts.plan["population"]["keys"] = ["agreement"]
    flash = FakeLLM(contracts.primary, name="fixture-flash")
    flash.checker_llm = FakeLLM(contracts.reviewer, name="fixture-pro")
    scenario = SimpleNamespace(id="fictional", execution=ADAPTIVE_MODE, files=[], rule_store=None)
    out = tmp_path / "out"
    result = run_agent(flash, files, out, scenario=scenario, period="2027-01", max_steps=250)
    assert result.status == "AWAITING_TOTAL_CONFIRMATION", result.error
    assert calls[:2] == [("author", False), ("author", True)], calls
    assert calls[2:] == ([("review", False, "C")] if repeat else []) + [("review", True, "A")]
    state = commission_revision.state_of(cases.load_case(out))
    event, = [e for e in state["events"] if e["node"] == "reference_mapping/reference_query_preflight"]
    details = event["result"]["diagnostic"]["details"]
    assert details["failure_code"] == code and details["reference_key_evidence"][0]["selected"] == "C"
    assert Decimal(state["basis_view"]["pool"]) == Decimal("108.80")


@pytest.mark.parametrize("path", ["observe", "prepared", "incomplete", "removed"])
def test_rehearsal_is_author_only_and_fresh_review_is_mandatory(tmp_path, monkeypatch, path):
    """Exercise the full resume boundary with an identifiable observation as a spy."""
    from bonus_agent import reference_trial, reference_rebind

    seen = []
    observation = {"current_answer_id": "synthetic-sentinel", "prior_round": 1,
                   "prior_candidate_digest": "b" * 64, "objects": 2, "checks": ["local_check"],
                   "observations_only": True}

    def observe(stored, state, catalog, reviewer, period):
        assert stored["status"] == "NEEDS_CONFIRMATION"
        assert not stored["questions"][0].get("answer") and state["questions"][0]["answer"]
        assert reviewer == "fixture-pro" and state["period"] == period
        assert state["specs"]["scope_mapping"] and catalog.sheets
        seen.append("rehearsal")
        return observation

    # The proof and full query execution are covered separately using
    # physical cells in test_reference_resume. This tests the caller.
    monkeypatch.setattr(reference_trial, "answered_trial", observe)

    def prepare(stored, state, catalog, reviewer, period):
        assert reviewer == "fixture-pro" and state["period"] == period
        assert state["questions"][0]["answer"] and not stored["questions"][0].get("answer")
        seen.append("binding")
        candidate = Contracts.reply(contracts, [{"content": json.dumps({
            "current_node": "reference_mapping", "input": {}})}])
        if path == "incomplete":
            candidate["datasets"]["collection"]["sources"][0]["columns"]["agreement"] = "ZZ"
        candidate["checks"] = [{"id": "by_contract", "rules": [contracts.rid("ref")],
            "expr": op("eq", query("collection", "count", match={"agreement": key("agreement")}), 1),
            "message": "合同须有一条回款记录", "owner": "reference_mapping"}]
        return candidate, {"requires_independent_review": True, "check": "by_contract",
                           "note": "synthetic-sentinel", "dataset": "collection", "bound_fields": ["agreement"]}

    if path != "observe":
        monkeypatch.setattr(reference_rebind, "prepare_answered_binding", prepare)

    class Resume(Contracts):
        asked = False

        def reply(self, msg):
            packet = json.loads(msg[-1]["content"])
            if packet["current_node"] == "reference_mapping":
                assert packet["input"]["answered_reference_trial"] == observation
                assert "candidate" not in packet
                seen.append("author")
            else:
                assert "synthetic-sentinel" not in str(packet)
            return super().reply(msg)

        def reviewer(self, msg):
            packet = json.loads(msg[-1]["content"])
            assert "synthetic-sentinel" not in str(packet)
            node = packet["current_node"]
            if node.startswith("adaptive/source_obligation_audit/") and not self.asked:
                for uid, unit in packet["input"]["units"].items():
                    if unit["text"].startswith("未指定实名"):
                        self.asked = True
                        return json.dumps({"questions": [{
                            "text": "未指定人的份额是否保留待分配？", "identified": "制度写明未指定实名份额",
                            "missing": "是否沿用现有规则", "impact": "影响人员归属", "decision_type": "policy",
                            "example": "未指定人的10元进入待分配", "options": ["确认", "另有规定"],
                            "source": [{"id": uid, "quote": unit["text"]}]}]})
            if node == "reference_mapping":
                assert packet["candidate_validation"]["status"] == "PASS"
                assert set(packet["candidate"]["datasets"]) == {"collection"}
                seen.append("review")
                if path == "removed":
                    assert packet["candidate"]["checks"]
                    if seen.count("review") == 1:
                        return json.dumps({"status": "REVISE", "reason": "错误地建议移除已确认的核对项",
                            "patches": [{"op": "set", "path": ["checks"], "value": []}]})
                    assert "answered_comparison_changed" in str(packet["rejected_previous_review"])
            return super().reviewer(msg)

    contracts = Resume()
    contracts.bad_gross = False
    flash = FakeLLM(contracts.primary, name="fixture-flash")
    flash.checker_llm = FakeLLM(contracts.reviewer, name="fixture-pro")
    files = _write_sources(tmp_path / "materials")
    out = tmp_path / "case"
    options = dict(scenario=SimpleNamespace(execution=ADAPTIVE_MODE, files=[], rule_store=None),
                   period="2027-01", max_steps=250)
    first = run_agent(flash, files, out, **options)
    assert first.status == "NEEDS_CONFIRMATION" and not seen, first.error
    question, = commission_revision.state_of(cases.load_case(out))["questions"]
    resumed = run_agent(flash, files, out, **options, answers=[{"id": question["id"], "answer": "确认"}])
    assert resumed.status == "AWAITING_TOTAL_CONFIRMATION", resumed.error
    state = commission_revision.state_of(cases.load_case(out))
    events = [e for e in state["events"] if e["node"].startswith("reference_mapping/answered_binding_")]
    if path in ("prepared", "removed"):
        assert seen == ["binding", "review"] + (["review"] if path == "removed" else [])
        assert state["specs"]["reference_mapping"]["checks"][0]["id"] == "by_contract"
        event, = events
        assert event["node"].endswith("_candidate") and event["result"]["review_status"] == "PENDING"
        assert event["result"]["candidate_digest"] == state["receipts"]["reference_mapping"]["output"]
    else:
        assert seen == (["binding"] if path == "incomplete" else []) + ["rehearsal", "author", "review"]
        if path == "incomplete":
            assert len(events) == 1 and events[0]["node"].endswith("_rejected")
        else:
            assert not events
    assert "synthetic-sentinel" not in str(state["specs"])
    assert Decimal(state["basis_view"]["pool"]) == Decimal("108.80") and not state.get("approval")
