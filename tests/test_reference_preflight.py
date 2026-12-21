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
