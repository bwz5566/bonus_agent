"""An approved definition changes the execution, including after a web restart."""
import json
from decimal import Decimal as D
from types import SimpleNamespace
from copy import deepcopy

from openpyxl import load_workbook
import pytest
from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE, SCHEME
from bonus_agent.history_activity import OPTIONS
from bonus_agent.llm import FakeLLM
from tests.test_adaptive_commission_workflow import Contracts, _write_sources
from tests.test_adaptive_program import op, ref, param


@pytest.mark.parametrize("option", [0, 1])
def test_live_question_recompiled_from_source_through_export(tmp_path, option):
    paths = _write_sources(tmp_path / "materials")
    policy = paths[-1]
    csv = next(x for x in paths if x.name == "transactions.csv")
    csv.write_text(csv.read_text("utf8").replace("Office", "客户").replace("Net", "净收入"), encoding="utf8")
    ledger = next(x for x in paths if x.name == "different.xlsx")
    wb = load_workbook(ledger)
    ws = wb.active
    ws["A2"], ws["C2"], ws["B4"] = "净收入", "客户", "202703"
    ws.append([100, "202702", "S", "0008"])
    ws.append([0, "202702", "N", "0007"])
    ws.append([300, "202703", "N", "0007"])
    wb.save(ledger)
    wb.close()
    base = "奖金总额=净销售额×提成率×回款及时率系数"
    raw = policy.read_text("utf8").replace("项目由办事处与合同编号组成", "项目由月份、客户与合同编号组成")
    raw = raw.replace("本期交易的净收入求和", "每个项目的净收入求和").replace(base, base + "×(月平均出货金额/1000)")
    clause = "月平均出货：该客户本年1月到本月出货金额合计除以实际有出货的月份数。"
    policy.write_text(raw + "\n" + clause, encoding="utf8")
    mid = "source_period_average:orders:office:month:revenue"

    class History(Contracts):
        def handle_units(self, data):
            result = super().handle_units(data)
            for uid, unit in data["units"].items():
                text = unit["text"]
                if text == clause or text in OPTIONS:
                    result["units"][uid] = dict(disposition="operative", reason="核对月均",
                        clauses=[dict(quote=text, meaning="月均出货", phase="coefficient_policy", kind="policy")])
            return result

        def reply(self, msg):
            node = json.loads(msg[-1]["content"])["current_node"]
            if node.startswith("adaptive/coefficient_policy/group/remaining_"):
                m = deepcopy(self.plan["metrics"]["collect_factor"])
                m["rules"] = [self.rid("coeff")]
                return self._fragment({"collect_factor": m})
            result = super().reply(msg)
            if node == "adaptive/hold_policy/group/amounts":
                result["metrics"]["gross"]["expr"] = op("mul", ref("sales_net"), param("commission"),
                                                         ref("collect_factor"), op("div", ref(mid), 1000))
                result["formula_bindings"][self.rid("gross")]["symbols"]["月平均出货金额"] = ref(mid)
            return result

    scenario = SimpleNamespace(id="new", execution=ADAPTIVE_MODE, files=[])
    out = tmp_path / "out"
    def run(answers=None):
        # Recreate both providers. The persisted case, not chat memory, supplies the choice.
        c = History()
        if (out / "case.json").exists():
            # The script's symbolic names are not retained between sessions.
            # Re-index the persisted source texts, without feeding the script any amounts.
            saved = rv.state_of(cs.load_case(out))
            c.handle_units({"units": saved["adaptive_rule_sources"]})
        c.bad_gross = False
        c.plan["population"]["keys"].insert(0, "month")
        primary = FakeLLM(c.primary, name="fixture-flash")
        primary.checker_llm = FakeLLM(c.reviewer, name="fixture-pro")
        return run_agent(primary, paths, out, scenario=scenario, period="2027-01~2027-03", max_steps=400,
                         answers=answers)

    first = run()
    assert first.status == "NEEDS_CONFIRMATION", first.error
    q, = first.pending
    assert q["decision_type"] == "policy" and q["options"] == OPTIONS
    assert "1200 ÷ 2" in q["diagnosis"]["example"] and "1200 ÷ 1" in q["diagnosis"]["example"]
    assert "different.xlsx" in q["text"] and "!A6" in q["text"] and q["evidence"][0]["ok"]
    second = run([dict(id=q["id"], answer=OPTIONS[option], answered_by="虚构测试财务")])
    assert second.status == "AWAITING_TOTAL_CONFIRMATION", second.error
    state = rv.state_of(cs.load_case(out))
    basis = state["basis_view"]
    averages = {(p["key_values"]["month"], p["key_values"]["office"]): D(p["metrics"][mid])
                for p in basis["projects"].values()}
    assert averages["202702", "N"] == D(1200) / (2 if option == 0 else 1)
    assert averages["202703", "N"] == D(1500) / (3 if option == 0 else 2)
    assert D(basis["pool"]) == (D("154.45") if option == 0 else D("159.25"))
    assert not (out / "result.xlsx").exists()
    cs.confirm_totals(out, SCHEME, rv.receipt_token(state), "虚构测试财务")
    final = run()
    assert final.status == "OK", final.error
    detail = json.loads((out / "commission_details.json").read_text("utf8"))
    settlement = detail["settlement"]
    expected = D("154.45") if option == 0 else D("159.25")
    assert D(settlement["allocated"]) + D(settlement["pending"]) + D(settlement["residual"]) == expected
    assert (out / "result.xlsx").stat().st_size


@pytest.mark.parametrize("side,exception", [("primary", KeyError), ("review", IndexError)])
def test_adapter_failure_is_not_retried_as_a_business_correction(tmp_path, side, exception):
    from bonus_agent.failure import retryable

    c = Contracts()
    c.bad_gross = False
    paths = _write_sources(tmp_path / "materials")
    out = tmp_path / "out"
    scenario = SimpleNamespace(id="new", execution=ADAPTIVE_MODE, files=[])
    target = "adaptive/hold_policy/group/amounts"
    attempts = []

    def provider(role, respond):
        def invoke(msg):
            node = json.loads(msg[-1]["content"])["current_node"]
            if role == side and node == target:
                attempts.append(node)
                raise exception("private-provider-detail")
            return respond(msg)
        return invoke

    primary = FakeLLM(provider("primary", c.primary), name="fixture-flash")
    primary.checker_llm = FakeLLM(provider("review", c.reviewer), name="fixture-pro")
    result = run_agent(primary, paths, out, scenario=scenario, period="2027-01", max_steps=250)
    assert attempts == [target]
    assert result.status == "FAILED" and not result.pending and not retryable(result.error)
    assert "private-provider-detail" not in result.error
    assert result.failure_context["failure_code"] == "model_adapter_error"
    assert result.failure_context["category"] == "program"
    assert target in result.failure_context["item"]
    assert not (out / "result.xlsx").exists()
    state = rv.state_of(cs.load_case(out))
    assert state["receipts"]["adaptive/source_inventory"]["status"] == "PASS"
    assert target not in state["receipts"]
