"""A concrete read failure belongs to the author before a full review."""
import json
from decimal import Decimal
from types import SimpleNamespace

from openpyxl import load_workbook
import pytest

from bonus_agent import case as cases, commission_revision
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts, _write_sources


@pytest.mark.parametrize("repeat", [False, True])
def test_required_cell_failure_goes_to_author_once_and_cannot_approve_a_mapping(tmp_path, repeat):
    files = _write_sources(tmp_path / "materials")
    source = next(p for p in files if p.name == "quality.xlsx")
    book = load_workbook(source)
    book.active["C1"] = "Memo"
    book.active["C2"] = "Recorded"
    book.save(source)
    book.close()
    calls = []

    class MemoContracts(Contracts):
        def reply(self, msg):
            payload = json.loads(msg[-1]["content"])
            candidate = super().reply(msg)
            if payload["current_node"] != "reference_mapping":
                return candidate
            diagnostic = payload.get("specific_counterexample", "")
            calls.append(("author", bool(diagnostic)))
            if diagnostic:
                assert "C3" in diagnostic and "memo" in diagnostic
            bound = candidate["datasets"]["collection"]
            bound["fields"]["memo"] = {"kind": "text", "nullable": bool(diagnostic) and not repeat}
            bound["sources"][0]["columns"]["memo"] = "C"
            if diagnostic and not repeat:
                slot = payload["input"]["reference_edit"]
                assert slot["path"] == ["datasets", "collection"]
                assert not payload["candidate"]["datasets"]["collection"]["fields"]["memo"]["nullable"]
                return {"reference_edit": {"id": slot["id"], "replacement": bound}}
            return candidate

        def reviewer(self, msg):
            payload = json.loads(msg[-1]["content"])
            if payload["current_node"] == "reference_mapping":
                assert "reference_edit" not in payload["input"]
                passed = payload["candidate_validation"]["status"] == "PASS"
                if passed:
                    assert payload["candidate"]["datasets"]["collection"]["fields"]["memo"]["nullable"]
                calls.append(("reviewer", passed))
                if not passed:
                    draft = payload["candidate"]
                    draft["datasets"]["collection"]["fields"]["memo"]["nullable"] = True
                    return json.dumps({"status": "REVISE", "reason": "备注未列入计算规则，第三行可为空。",
                                       "replacement": draft}, ensure_ascii=False)
            return super().reviewer(msg)

    c = MemoContracts()
    flash = FakeLLM(c.primary, name="fixture-flash")
    flash.checker_llm = FakeLLM(c.reviewer, name="fixture-pro")
    scenario = SimpleNamespace(id="fictional", execution=ADAPTIVE_MODE, files=[], rule_store=None)
    out = tmp_path / "out"
    result = run_agent(flash, files, out, scenario=scenario, period="2027-01", max_steps=250)
    assert calls[:2] == [("author", False), ("author", True)], calls
    assert result.status == "AWAITING_TOTAL_CONFIRMATION", result.error
    assert calls[2:] == ([("reviewer", False)] if repeat else []) + [("reviewer", True)]
    state = commission_revision.state_of(cases.load_case(out))
    assert Decimal(state["basis_view"]["pool"]) == Decimal("108.80")
    assert sum(e["node"] == "reference_mapping/required_cell_preflight" for e in state["events"]) == 1
    assert not (out / "result.xlsx").exists()
