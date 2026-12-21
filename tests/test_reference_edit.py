"""One current input, one writable object, full-program validation afterwards."""
from copy import deepcopy
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from bonus_agent import case as cases, commission_revision
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from bonus_agent.recovery import fingerprint
from bonus_agent.reference_edit import reference_edit
from bonus_core.engine.adaptive import ProgramError
from test_adaptive_commission_workflow import Contracts, _write_sources
from test_adaptive_program import query, op, key


def local_candidate():
    candidate = {"datasets": {"terms": {"fields": {"name": {"kind": "text"}},
                  "sources": [{"sheet": "S1", "columns": {"name": "B"}}]},
                  "other": {"label": "other" * 4000}}, "checks": []}
    err = ProgramError("missing", owner="reference_mapping", dataset="terms", kind="data",
                       details={"raw_candidate_digest": fingerprint(candidate),
                                "physical_required_value_missing": True})
    return candidate, err


def test_large_tables_stay_local_while_the_author_edits_one_binding():
    draft, err = local_candidate()
    original = deepcopy(draft)
    slot = reference_edit(draft, err)
    proposal = slot.offer(show_full=False)
    assert "other" not in json.dumps(proposal)
    proposal["current"]["sources"][0]["columns"]["name"] = "C"
    change = {"reference_edit": {"id": proposal["id"], "replacement": proposal["current"]}}
    revised = slot.apply(change)
    assert revised["datasets"]["terms"] == proposal["current"]
    assert revised["datasets"]["other"] == original["datasets"]["other"]
    assert draft == original == slot.draft
    revised["checks"].append({})
    assert not slot.draft["checks"]
    assert not reference_edit(revised, err)


@pytest.mark.parametrize("failure", ["path", "stale", "patch", "approval", "lost", "source", "noop", "mutation"])
def test_stale_or_out_of_scope_edits_are_ineligible(failure):
    draft, err = local_candidate()
    slot = reference_edit(draft, err)
    value = deepcopy(draft["datasets"]["terms"])
    edit = {"id": slot.token, "replacement": value}
    response = {"reference_edit": edit}
    if failure != "noop":
        value["sources"][0]["columns"]["name"] = "C"
    if failure == "path":
        edit["path"] = ["datasets", "other"]
    elif failure == "stale":
        edit["id"] = "stale"
    elif failure == "patch":
        response["patches"] = []
    elif failure == "approval":
        response["status"] = "PASS"
    elif failure == "lost":
        value["fields"].clear()
    elif failure == "source":
        value["sources"][0]["sheet"] = "S2"
    elif failure == "mutation":
        slot.draft["checks"].append({})
    with pytest.raises(ValueError):
        slot.apply(response)
    assert fingerprint(draft) == err.details["raw_candidate_digest"]


@pytest.mark.parametrize("duplicate", [False, True, "exact"])
def test_compile_before_independent_review(tmp_path, duplicate):
    files = _write_sources(tmp_path / "inputs")
    calls = []
    check = op("eq", query("collection", "count", match={"agreement": key("agreement")}), 1)

    class Repair(Contracts):
        def reply(self, messages):
            payload = json.loads(messages[-1]["content"])
            result = super().reply(messages)
            if payload["current_node"] != "reference_mapping":
                return result
            calls.append("author")
            if not payload.get("specific_counterexample"):
                if duplicate:
                    result["datasets"]["orders"] = deepcopy(self.ds["orders"])
                    if duplicate == "exact":
                        result["datasets"]["orders"]["rules"] = [self.rid("scope")]
                else:
                    result["checks"] = [dict(id="by_contract", rules=[self.rid("ref")],
                        expr=op("one_row", key("agreement")), message="合同须有一条回款记录")]
                return result
            issue = json.loads(payload["specific_counterexample"])["compile_issue"]
            if duplicate:
                assert issue["code"] == "reference_dataset_redeclared"
                assert "reference_edit" not in payload["input"]
                return result
            assert issue["code"] == "reference_check_unsupported_operator"
            target = payload["input"]["reference_edit"]
            assert target["path"] == ["checks", 0, "expr"]
            return {"reference_edit": {"id": target["id"], "replacement": check}}

        def reviewer(self, messages):
            packet = json.loads(messages[-1]["content"])
            if packet["current_node"] == "reference_mapping":
                calls.append("review")
                assert packet["candidate_validation"]["status"] == "PASS"
                assert set(packet["candidate"]["datasets"]) == {"collection"}
                assert "reference_edit" not in packet["input"]
                if not duplicate:
                    assert packet["candidate"]["checks"][0]["expr"] == check
            return super().reviewer(messages)

    compiler = Repair()
    compiler.bad_gross = False
    model = FakeLLM(compiler.primary, name="local-author")
    model.checker_llm = FakeLLM(compiler.reviewer, name="local-independent")
    out = tmp_path / "out"
    run = run_agent(model, files, out, scenario=SimpleNamespace(
        id="fictional", execution=ADAPTIVE_MODE, files=[], rule_store=None), period="2027-01", max_steps=250)
    assert run.status == "AWAITING_TOTAL_CONFIRMATION", run.error
    assert calls == (["author", "review"] if duplicate == "exact" else ["author", "author", "review"])
    state = commission_revision.state_of(cases.load_case(out))
    assert Decimal(state["basis_view"]["pool"]) == Decimal("108.80")
    assert sum(e["node"] == "reference_mapping/reference_compile_preflight" for e in state["events"]) == int(duplicate != "exact")
    assert sum(e["node"] == "reference_mapping/unchanged_scope_echo" for e in state["events"]) == int(duplicate == "exact")
    if not duplicate:
        log, = [e for e in state["events"] if e["request"].get("reference_edit")]
        assert log["request"]["reference_edit"]["expanded_digest"] == fingerprint(log["result"])
    assert not (out / "result.xlsx").exists()
