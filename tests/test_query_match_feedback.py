"""Reject invalid range syntax with actual evidence, never approve a guessed data window."""
from copy import deepcopy
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from bonus_agent import case as cases, commission_revision
from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from bonus_core.engine.adaptive import CalculationProgram, ProgramError
from test_adaptive_commission_workflow import Contracts, _write_sources
from test_adaptive_program import fixture, fld, key, op


@pytest.mark.parametrize("dataset", ["$project", "$population", "orders"])
def test_invalid_match_preserves_equalities_and_history_boundaries(dataset):
    cat, specs, params, plan, _ = fixture()
    inputs = compile_inputs(cat, specs, params, {}, period="202701")
    metric = plan["metrics"]["sales_net"]
    metric["rules"] = ["A:1"]
    query = metric["expr"]["query"]
    query.update(dataset=dataset, where=op("eq", fld("office"), key("office")),
                 match={"agreement": key("agreement"), "month": {"$gte": "202612", "$lte": "202701"},
                        "revenue": {"$ne": 0}})
    before = deepcopy(query)
    with pytest.raises(ProgramError) as caught:
        CalculationProgram(inputs, plan, "2027-01")
    error = caught.value
    assert query == before
    assert error.owner == "project_policy" and error.dataset == dataset
    assert error.metric == "sales_net" and error.rules == ["A:1"]
    assert "query.match" in str(error) and "where" in str(error)
    detail = error.details
    assert detail["failure_code"] == "query_match_comparison"
    assert detail["comparison_fields"] == {"month": ["$gte", "$lte"], "revenue": ["$ne"]}
    assert detail["where_example_only"] == op("and", op("ge", fld("month"), "202612"),
                                             op("le", fld("month"), "202701"), op("ne", fld("revenue"), 0))
    assert "历史" in detail["scope_warning"]
    assert "保留" in detail["action"] and "分组" in detail["action"]
    json.dumps(error.diagnostic(), allow_nan=False)
    # The same syntax on the wrong scope still omits history. The engine must
    # never silently replace the chosen dataset or its filter.
    query.update(match={"agreement": key("agreement")},
                 where=op("and", before["where"], detail["where_example_only"]))
    baseline = deepcopy(query)
    result = CalculationProgram(inputs, plan, "2027-01").basis()
    assert query == baseline
    totals = {r["key_values"]["agreement"]: r["metrics"]["sales_net"] for r in result["projects"].values()}
    assert totals == {"0007": 1200, "0008": 1799 if dataset == "orders" else 800}


@pytest.mark.parametrize("match", [
    {"$and": [{"month": {"$gte": "202612"}}, {"revenue": {"$ne": 0}}]},
    {"$or": [{"month": {"$lte": "202701"}}]},
    {"month": {"$gte": {"field": "start"}}},
    {"month": {"$gte": "202601", "$unknown": "202701"}},
    {"month": {"$ne": None}},
    {"month": {"$gte": "202612"}, "revenue": {"$unknown": 0}},
])
def test_no_executable_suggestion_for_ambiguous_predicates(match):
    cat, specs, params, plan, _ = fixture()
    inputs = compile_inputs(cat, specs, params, {}, period="202701")
    plan["metrics"]["sales_net"]["expr"]["query"]["match"] = deepcopy(match)
    with pytest.raises(ProgramError) as caught:
        CalculationProgram(inputs, plan, "2027-01")
    details = caught.value.details
    assert details["failure_code"] == "query_match_comparison"
    assert "where_example_only" not in details


@pytest.mark.parametrize("origin", ["author", "reviewer", "repeated"])
def test_only_one_syntax_retry_and_no_unreviewed_success(tmp_path, origin):
    node = "adaptive/project_policy/group/base"
    events = []

    def invalid(candidate):
        candidate["metrics"]["sales_net"]["expr"]["query"]["match"] = {"month": {"$gte": "202701"}}
        return candidate

    class Queries(Contracts):
        def reply(self, msg):
            payload = json.loads(msg[-1]["content"])
            candidate = super().reply(msg)
            if payload["current_node"] != node:
                return candidate
            if not events:
                events.append("author")
                return candidate if origin == "reviewer" else invalid(candidate)
            events.append("author_retry")
            assert "query_match_comparison" in payload["specific_counterexample"]
            return invalid(candidate) if origin == "repeated" else candidate

        def reviewer(self, msg):
            payload = json.loads(msg[-1]["content"])
            if payload["current_node"] == node:
                valid = payload["candidate_validation"]["status"] == "PASS"
                if origin == "reviewer" and events == ["author"]:
                    events.append("bad_revision")
                    assert valid
                    return json.dumps({"status": "REVISE", "reason": "尝试改动期间", "patches": [
                        {"op": "set", "path": ["metrics", "sales_net", "expr", "query", "match"],
                         "value": {"month": {"$gte": "202701"}}}]}, ensure_ascii=False)
                if not valid:
                    events.append("invalid_review")
                    assert "query_match_comparison" in str(payload)
                    return json.dumps({"status": "REVISE", "reason": "本项目已筛选期间", "patches": [
                        {"op": "set", "path": ["metrics", "sales_net", "expr", "query", "match"],
                         "value": {}}]}, ensure_ascii=False)
                if origin == "reviewer":
                    assert "specific_counterexample" not in payload
                    rejected = payload["rejected_previous_review"]
                    assert rejected["status"] == "REJECTED_NOT_APPLIED"
                    assert "query_match_comparison" in str(rejected)
                assert payload["candidate"]["metrics"]["sales_net"]["expr"]["query"]["match"] == {}
                events.append("reviewed")
            return super().reviewer(msg)

    c = Queries()
    c.bad_gross = False
    flash = FakeLLM(c.primary, name="fixture-flash")
    flash.checker_llm = FakeLLM(c.reviewer, name="fixture-pro")
    scenario = SimpleNamespace(id="fictional", execution=ADAPTIVE_MODE, files=[], rule_store=None)
    out = tmp_path / "out"
    result = run_agent(flash, _write_sources(tmp_path / "materials"), out, scenario=scenario,
                       period="2027-01", max_steps=250)
    assert result.status == "AWAITING_TOTAL_CONFIRMATION", (events, result.error)
    expected = ["author", "bad_revision" if origin == "reviewer" else "author_retry"]
    if origin == "repeated":
        expected.append("invalid_review")
    assert events == expected + ["reviewed"]
    state = commission_revision.state_of(cases.load_case(out))
    assert Decimal(state["basis_view"]["pool"]) == Decimal("108.80")
    assert sum(e["node"] == node + "/query_match_preflight" for e in state["events"]) == int(origin != "reviewer")
    assert not (out / "result.xlsx").exists()
