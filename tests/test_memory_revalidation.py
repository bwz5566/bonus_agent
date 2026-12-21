"""Distinguish evidence from an old case from this batch's decisions."""
from copy import deepcopy
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest
from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.adaptive_memory import AdaptiveMemory, source_unit_key
from bonus_agent.commission_chain import ADAPTIVE_MODE, SCHEME
from bonus_agent.recovery import fingerprint
from test_adaptive_commission_workflow import _write_sources
from test_adaptive_memory import MemoryContracts, _run


def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(rv, "approval_matches", lambda state: True)
    path = tmp_path / "hints.json"
    unit = {"file": "rules.md", "where": "第2行", "text": "按有出货的月份计算月均。"}
    files = {"rules.md": "stable"}
    key = source_unit_key(unit, files)
    proposal = {"disposition": "operative", "clauses": [{"quote": unit["text"], "meaning": "按实际月数"}]}
    proof = {"digest": fingerprint(unit), "proposal": proposal, "answer_ids": [], "answer_key": fingerprint([]),
             "receipt": {"status": "PASS", "reviewer": "checker", "output": fingerprint(proposal)}}
    state = {"status": "OK", "period": "2027-01", "profile": "v", "files": files,
             "receipts": {"basis_review": {"status": "PASS"}, "settlement_review": {"status": "PASS"}},
             "adaptive_rule_unit_proofs": {"R1": proof}}
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.adaptive_questions import SOURCE_ANSWER_SCOPE_VERSION
    receipt = proof["receipt"]
    task = "adaptive/rules/one"
    packet = {"units": {"R1": deepcopy(proposal)}}
    receipt.update(output=fingerprint(packet), semantic_review={"semantic_review_policy": VERSION,
                   "decision": "PASS", "thinking": True, "response_digest": "proof"})
    proof.update(task=task, answer_scope_version=SOURCE_ANSWER_SCOPE_VERSION, answer_ids=[], answer_key=fingerprint([]))
    state["receipts"][task] = deepcopy(receipt)
    state["specs"] = {task: packet}
    return path, state, {"R1": unit}, key


@pytest.mark.parametrize("evidence", ["direct", "legacy", "initial"])
def test_case_specific_interpretation_cannot_be_published_as_source_memory(tmp_path, monkeypatch, evidence):
    path, state, units, _ = sample(tmp_path, monkeypatch)
    proof = state["adaptive_rule_unit_proofs"]["R1"]
    if evidence == "initial":
        state["initial_instruction"] = {"owner": "scope_mapping", "text": "只有这次零金额也算一个月"}
    else:
        state["questions"] = [{"id": "current", "related": "scope_mapping", "answer": "这批零金额也计入"}]
        proof["answer_key"] = fingerprint([("current", "这批零金额也计入")])
        if evidence == "direct":
            proof["answer_ids"] = ["current"]
        else:
            proof.pop("answer_ids")
    mem = AdaptiveMemory(path, "scene")
    assert mem.remember_case(state, units)["sources"] == 0
    assert AdaptiveMemory(path, "scene").source_candidates(units, state["files"]) == ({}, {})


@pytest.mark.parametrize("fault", ["old", "simulation", "receipt", "edited", "scope", "partial"])
def test_uncertified_or_foreign_memory_does_not_seed_a_live_case(tmp_path, monkeypatch, fault):
    path, state, units, key = sample(tmp_path, monkeypatch)
    proof = state["adaptive_rule_unit_proofs"]["R1"]
    if fault == "receipt":
        proof["receipt"]["semantic_review"]["decision"] = "REVISE"
    elif fault == "edited":
        proof["proposal"]["clauses"][0]["meaning"] = "套用未经审核的旧口径"
    elif fault == "scope":
        proof.pop("answer_scope_version")
    elif fault == "simulation":
        proof["receipt"]["semantic_review"]["simulated"] = True
        state["receipts"][proof["task"]] = deepcopy(proof["receipt"])
    elif fault == "partial":
        state["questions"] = [{"id": "q", "answer": "本批单列", "related": "scope_mapping"}]
    reader = AdaptiveMemory(path, "scene")
    saved = reader.remember_case(state, units)
    if fault in ("old", "simulation"):
        assert saved["sources"] == 1
        if fault == "old":
            data = json.loads(path.read_text("utf8"))
            del data["sources"][key]["evidence_version"]
            path.write_text(json.dumps(data), encoding="utf8")
        else:
            assert reader.source_candidates(units, state["files"], simulated=True)[0]
    else:
        assert not saved["sources"]
    assert reader.source_candidates(units, state["files"]) == ({}, {})


def test_running_reader_stops_proposing_a_withdrawn_source_and_repair(tmp_path, monkeypatch):
    path, state, units, key = sample(tmp_path, monkeypatch)
    writer = AdaptiveMemory(path, "scene")
    assert writer.remember_case(state, units)["sources"] == 1
    data = json.loads(path.read_text("utf8"))
    data["repairs"]["technical"] = dict(status="case_validated", code="operator_arity", owner="hold_policy",
                                         steps=["核对运算的参数个数"], proof="receipt", profile="v")
    path.write_text(json.dumps(data), encoding="utf8")
    diag = {"kind": "contract", "details": {"failure_code": "operator_arity"}, "owner": "hold_policy"}
    active = AdaptiveMemory(path, "scene")
    assert active.source_candidates(units, state["files"])[0] and active.repair_hints(diag)
    writer.withdraw([("sources", key), ("repairs", "technical")], "这两条已作废", "测试")
    assert (active.source_candidates(units, state["files"])[0], active.repair_hints(diag)) == ({}, [])
    assert active.remember_case(state, units)["sources"] == 0


def test_bad_file_does_not_reenable_previous_memory_or_stop_current_case(tmp_path, monkeypatch):
    path, state, units, key = sample(tmp_path, monkeypatch)
    mem = AdaptiveMemory(path, "scene")
    assert mem.remember_case(state, units)["sources"] == 1
    path.write_text("{", encoding="utf8")
    assert mem.source_candidates(units, state["files"]) == ({}, {})
    assert mem.warning
    assert mem.remember_case(state, units)["status"] == "memory_unavailable"
    assert path.read_text("utf8") == "{"


def test_simulation_cannot_replace_a_live_record(tmp_path, monkeypatch):
    path, state, units, key = sample(tmp_path, monkeypatch)
    reader = AdaptiveMemory(path, "scene")
    reader.remember_case(state, units)
    previous = deepcopy(reader.data["sources"][key])
    proof = state["adaptive_rule_unit_proofs"]["R1"]
    proof["receipt"]["semantic_review"]["simulated"] = True
    state["receipts"][proof["task"]] = deepcopy(proof["receipt"])
    assert reader.remember_case(state, units)["sources"] == 0
    assert reader.data["sources"][key] == previous


def test_status_counts_do_not_export_other_case_data_or_claim_old_rounds_as_empty():
    from bonus_agent.adaptive_memory import experience_summary, round_experience
    old = {"n": 1}
    assert experience_summary({"rounds": [old]}) is None
    state = {"adaptive_memory": {"enabled": True, "source_candidates": 400}, "events": [
        {"node": "test/当前原件经验候选", "round": 1, "result": {"memory_proof": {"R1": "FIRST"}}},
        {"node": "test/部分原件经验提示", "round": 2, "result": {"memory_proof": {"R2": "SECRET"}}},
        {"node": "test/本批公式草稿重验", "round": 2, "status": "FAIL"},
        {"node": "test/解析", "round": 2, "request": {"repair_memory_count": 2}},
    ]}
    stats = round_experience(state, 2)
    output = experience_summary({"rounds": [old, {"n": 2, "experience": dict(stats, raw="SECRET")}]})
    assert output["recorded_rounds"] == output["unrecorded_rounds"] == 1
    assert output["source_units"] == output["formula_passed"] == 0
    assert output["partial_hints"] == output["formula_rejected"] == output["repair_requests"] == 1
    assert "SECRET" not in json.dumps(output) and "未记录" in output["description"]


def test_withdrawal_during_independent_read_and_partial_hints_in_real_runner(tmp_path):
    store = tmp_path / "memory.json"
    scenario = SimpleNamespace(id="demo", execution=ADAPTIVE_MODE, files=[], rule_store=None,
                               use_memory=True, memory_store=store)
    files = _write_sources(tmp_path / "inputs")
    first = tmp_path / "first"
    author = MemoryContracts()
    ar, _ = _run(author, files, first, scenario)
    assert ar.status == "AWAITING_TOTAL_CONFIRMATION", ar.error
    cs.confirm_totals(first, SCHEME, rv.receipt_token(rv.state_of(cs.load_case(first))), "虚构审批")
    final, _ = _run(author, files, first, scenario)
    assert final.status == "OK", final.error
    saved = json.loads(store.read_text("utf8"))
    assert len(saved["sources"]) > 1 and saved.get("formula_drafts")
    records = {v["source_location"]["where"]: k for k, v in saved["sources"].items()
               if v["source_location"]["file"].endswith(".md")}
    assert len(records) > 2

    class Delayed(MemoryContracts):
        def __init__(self):
            super().__init__()
            self.removed = None
            self.shown = []
            self.sent_for_review = []

        def primary(self, messages):
            info = json.loads(messages[-1]["content"])
            if info["current_node"].startswith("adaptive/rules/"):
                hints = info["input"].get("current_source_memory_hints", {}).get("units", {})
                self.shown.extend(info["input"]["units"][uid]["where"] for uid in hints)
            return super().primary(messages)

        def reviewer(self, messages):
            info = json.loads(messages[-1]["content"])
            node = info["current_node"]
            if "current_source_memory_hints" in info["input"]:
                self.sent_for_review.append(node)
            if node.startswith("adaptive/source_obligation_audit/") and not self.removed:
                for u in info["input"]["units"].values():
                    if u["file"].endswith(".md") and u["where"] in records:
                        self.removed = u["where"]
                        AdaptiveMemory(store, "demo").withdraw([("sources", records[self.removed])], "停用错误解释", "测试")
                        break
            return super().reviewer(messages)

    changed = next(p for p in files if p.name == "transactions.csv")
    changed.write_text(changed.read_text("utf8").replace(",1000", ",1500", 1), encoding="utf8")
    out = tmp_path / "new"
    c = Delayed()
    ar, _ = _run(c, files, out, scenario)
    assert ar.status == "AWAITING_TOTAL_CONFIRMATION", ar.error
    new = rv.state_of(cs.load_case(out))
    assert c.removed and Decimal(new["basis_view"]["pool"]) == Decimal("140.80")
    assert c.rule_requests > 0 and c.shown and c.removed not in c.shown
    assert not c.sent_for_review
    from bonus_agent.adaptive_memory import experience_summary
    summary = experience_summary(cs.load_case(out))
    assert summary["partial_hints"] >= len(c.shown) and summary["formula_passed"] == 0
    assert new["adaptive_memory"]["source_candidates"] == len(saved["sources"]) - 1
    assert not any(e["node"].endswith("/本批公式草稿重验") for e in new["events"])
    assert not new.get("approval")
    # A new process sees a partial match from the start as well.
    c2 = Delayed()
    c2.removed = c.removed
    third, _ = _run(c2, files, tmp_path / "again", scenario)
    assert third.status == "AWAITING_TOTAL_CONFIRMATION", third.error
    assert c2.shown and c2.removed not in c2.shown and not c2.sent_for_review


def test_changed_roster_then_changed_policy_and_period_reach_workbook(tmp_path):
    from openpyxl import load_workbook
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    from bonus_agent.adaptive_memory import experience_summary

    scenario = SimpleNamespace(id="demo", execution=ADAPTIVE_MODE, files=[], rule_store=None,
                               use_memory=True, memory_store=tmp_path / "memory.json")
    files = _write_sources(tmp_path / "inputs")
    by_name = {f.name: f for f in files}

    def complete(label, period, pool, people, previous=None):
        from shutil import copy2
        c = MemoryContracts()
        out = tmp_path / label
        # Keep each batch's original inputs immutable while later batches
        # change their fee rule, roster and period.
        bundle = tmp_path / (label + "_originals")
        bundle.mkdir()
        frozen = [copy2(p, bundle / p.name) for p in files]
        primary = FakeLLM(c.primary, name="fixture-flash")
        primary.checker_llm = FakeLLM(c.reviewer, name="fixture-pro")

        def run():
            return run_agent(primary, frozen, out, scenario=scenario, period=period, max_steps=300)

        draft = run()
        assert draft.status == "AWAITING_TOTAL_CONFIRMATION", draft.error
        state = rv.state_of(cs.load_case(out))
        assert not state.get("approval") and not (out / "result.xlsx").exists()
        assert Decimal(state["basis_view"]["pool"]) == Decimal(pool)
        token = rv.receipt_token(state)
        if previous:
            with pytest.raises(cs.ConfirmError):
                cs.confirm_totals(out, SCHEME, previous, "旧版不能批准本批")
        cs.confirm_totals(out, SCHEME, token, "本批测试审批")
        final = run()
        assert final.status == "OK", final.error
        current, _, _ = cs._checked_round(out)
        book = load_workbook(out / "result.xlsx", read_only=True, data_only=True)
        try:
            amounts = [(r[2], Decimal(str(r[1]))) for r in book["核算汇总"].values
                       if r[3] in ("person", "pending")]
            assert len(amounts) == len(people)
            assert dict(amounts) == {k: Decimal(v) for k, v in people.items()}
            assert sum(v for _, v in amounts) == Decimal(pool)
        finally:
            book.close()
        return token, experience_summary(current)

    p = "售后服务待分配"
    old, first = complete("seed", "2027-01", "108.80", {"A001": "65.28", "B001": "30.72", p: "12.8"})
    assert not first["formula_passed"]
    wb = load_workbook(by_name["people.xlsx"])
    for row, (staff, name) in enumerate((("A900", "新名单甲"), ("B900", "新名单乙"), ("C900", "新名单丙")), 2):
        wb.active.cell(row, 2).value = staff
        wb.active.cell(row, 3).value = name
    wb.save(by_name["people.xlsx"])
    wb.close()
    # Same basis and amount, different payees. Never accept the prior approval.
    last, refreshed = complete("roster", "2027-01", "108.80",
                               {"A900": "46.08", "B900": "30.72", "C900": "19.2", p: "12.8"}, old)
    assert refreshed["formula_passed"] == 3
    policy = by_name["entirely_new_rules.md"]
    formula = "奖金总额=净销售额×提成率×回款及时率系数"
    policy.write_text(policy.read_text("utf8").replace(formula, formula + "×0.5"), encoding="utf8")
    current, adjusted = complete("policy", "2027-01", "54.40",
                                 {"A900": "23.04", "B900": "15.36", "C900": "9.60", p: "6.40"}, last)
    assert adjusted["formula_passed"] == 0 and adjusted["formula_rejected"] == 0
    # Next month with more sales. Prior-month extra rows must drop out.
    sales = by_name["transactions.csv"]
    sales.write_text(sales.read_text("utf8").replace("202701", "202702").replace(",1000", ",1500"), encoding="utf8")
    _, later = complete("February", "2027-02", "64.00",
                        {"A900": "28.80", "B900": "19.20", "C900": "9.60", p: "6.40"}, current)
    assert not later["formula_passed"]
    for label in ("seed", "roster", "policy", "February"):
        verified, _, _ = cs._checked_round(tmp_path / label)
        assert rv.approval_matches(rv.state_of(verified))
    from tools.verify_archived_bonus import verify
    verified = verify(tmp_path / "February")
    assert verified["calculation"] == verified["delivery"] == "MATCH"
    assert Decimal(verified["total"]) == Decimal("64.00")
    # A damaged copy of the output cannot invalidate the independent
    # arithmetic, and matching arithmetic cannot certify that copy.
    book_path = tmp_path / "February" / "result.xlsx"
    original = book_path.read_bytes()
    try:
        book_path.write_bytes(original[:-5])
        damaged = verify(tmp_path / "February")
        assert damaged["calculation"] == "MATCH"
        assert damaged["delivery"] == "UNVERIFIED" and "result.xlsx" in damaged["reason"]
    finally:
        book_path.write_bytes(original)
