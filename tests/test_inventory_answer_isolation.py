"""Scope source inventory to uploads while keeping answer authority in the rule graph."""

import json
from types import SimpleNamespace

import pytest
from PIL import Image

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.adaptive_compiler import AdaptiveCompiler
from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.adaptive_rules import rule_units, source_index
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.commission_sources import Catalog
from bonus_agent.llm import FakeLLM
from bonus_agent.scope_evidence import inventory_context
from bonus_core.engine.adaptive import ProgramError
from test_adaptive_commission_workflow import Contracts, _write_sources

INVENTORY = "adaptive/source_inventory"


def decision(owner, qid="q1"):
    return {
        "id": qid, "text": "取哪个来源？", "answer": "取历史交易表的实收金额。",
        "related": owner, "decision_owner": owner, "decision_type": "binding",
        "decision_key": "verified-" + qid, "scope_fingerprint": "batch",
        "evidence": [{"file": "rules.md / 1", "quote": "实收口径待确认", "ok": True}],
    }


def test_answer_is_not_an_upload_but_stays_executable_even_with_same_document_label(tmp_path):
    path = tmp_path / "rules.md"
    path.write_text("实收口径待确认", encoding="utf8")
    cat = Catalog([path])
    q = decision("coefficient_policy")
    # A physical record with the same display name must not be filtered out.
    cat.blocks["Rphysical"] = dict(file="本批实际财务答复", where="1", text="真实制度正文")
    original = source_index(cat)
    uid, = attach_question_authority(cat, [q], "batch")
    assert source_index(cat) == original
    assert rule_units(cat, {"sheets": {}, "unreadable": {}})[uid]["text"] == q["answer"]


def test_independent_award_inventory_still_receives_actual_material_choices(tmp_path):
    path = tmp_path / "rules.md"
    path.write_text("实收口径待确认", encoding="utf8")
    cat = Catalog([path])
    qs = [decision("coefficient_policy"), decision("scope_mapping", "q2")]
    original = source_index(cat)
    uids = attach_question_authority(cat, qs, "batch")
    data, ids = inventory_context(cat, source_index(cat), qs, "batch")
    assert data == original and ids == {"q2"}
    assert set(uids) <= set(rule_units(cat, {"sheets": {}, "unreadable": {}}))


@pytest.mark.parametrize("sharded", [False, True])
def test_actual_answer_reuses_only_physical_inventory_and_enters_rule_extraction(tmp_path, monkeypatch, sharded):
    files = _write_sources(tmp_path / "materials")
    logo = tmp_path / "image.png"
    Image.new("RGB", (20, 20), "blue").save(logo)
    files.append(logo)
    if sharded:
        original = AdaptiveCompiler.ask

        def small_context(self, name, *args, **kwargs):
            if name == INVENTORY:
                raise ProgramError("local packet limit", owner="scope_mapping", kind="contract",
                                   details={"failure_code": "context_budget", "local_attempts_exhausted": True,
                                            "request_not_sent": True})
            return original(self, name, *args, **kwargs)

        monkeypatch.setattr(AdaptiveCompiler, "ask", small_context)

    class Answered(Contracts):
        answer_rule = None

        def handle_units(self, data):
            result = super().handle_units(data)
            for uid, unit in data["units"].items():
                if unit["text"] == answer:
                    self.answer_rule = uid + ":1"
                    result["units"][uid] = {"disposition": "operative", "reason": "实际取数口径", "clauses": [
                        {"quote": answer, "meaning": "实收月份", "phase": "coefficient_policy", "kind": "policy"}
                    ]}
            return result

    fixture = Answered()
    fixture.bad_gross = False
    question_node = "adaptive/coefficient_policy/group/collection"
    out = tmp_path / "out"
    scenario = SimpleNamespace(id="fictional", execution=ADAPTIVE_MODE, files=[], rule_store=None)
    calls = []
    answer = "回款及时率取合同的当月实收金额。"

    def author(messages):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload)
        if payload["current_node"] == question_node and not fixture.answer_rule:
            return json.dumps({"questions": [{
                "text": "回款及时率用哪个月的实收金额？",
                "identified": "规则要求按合同核对实收金额。",
                "missing": "没有说明回款数据采用当月还是上月。",
                "impact": "例如当月收款100元、上月80元，使用的分子相差20元。",
                "decision_type": "binding",
                "source": [{"id": fixture.rules["coeff"][1], "quote": fixture.rules["coeff"][2]}],
                "options": [answer, "回款及时率取合同的上月实收金额。"],
            }]}, ensure_ascii=False)
        if payload["current_node"].startswith(INVENTORY + "/"):
            return fixture.primary([{"content": json.dumps({**payload, "current_node": INVENTORY})}])
        result = fixture.reply(messages)
        if fixture.answer_rule:
            if payload["current_node"] == "adaptive/coefficient_policy/outline":
                result["groups"][0]["rules"].append(fixture.answer_rule)
            if payload["current_node"] == question_node:
                result["metrics"]["collect_factor"]["rules"].append(fixture.answer_rule)
        return json.dumps(result, ensure_ascii=False)

    def reviewer(messages):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload)
        if payload["current_node"] == question_node and not fixture.answer_rule:
            return author(messages)
        return fixture.reviewer(messages)

    def run(answers=None):
        flash = FakeLLM(author, name="fixture-flash")
        flash.checker_llm = FakeLLM(reviewer, name="fixture-pro")
        return run_agent(flash, files, out, scenario=scenario, period="2027-01", answers=answers, max_steps=200)

    image = run().pending[0]
    first = run([{"id": image["id"], "answer": "确认列出的图像仅为装饰或说明，不含核算规则"}])
    assert first.status == "NEEDS_CONFIRMATION", first.error
    q, = first.pending
    assert q["decision_type"] == "binding"
    tasks = [p["current_node"] for p in calls if p["current_node"].startswith(INVENTORY)]
    assert len(tasks) == 2 and tasks[0] == tasks[1]
    assert (tasks[0] != INVENTORY) is sharded
    state = rv.state_of(cs.load_case(out))
    receipt = state["receipts"][tasks[0]]
    calls.clear()
    second = run([{"id": q["id"], "answer": answer, "answered_by": "虚构测试财务"}])
    assert not [p["current_node"] for p in calls if p["current_node"].startswith(INVENTORY)]
    state = rv.state_of(cs.load_case(out))
    assert state["receipts"][tasks[0]] == receipt
    # Earlier events already belong to this same active run. A hot
    # checkpoint is not another independent historical attempt.
    assert not state.get("candidate_archive")
    uid = "Rans_" + q["id"]
    assert state["adaptive_rule_sources"][uid]["text"] == answer, second.error
    assert any(uid in p["input"].get("units", {}) for p in calls)
    assert second.status == "AWAITING_TOTAL_CONFIRMATION", second.error
