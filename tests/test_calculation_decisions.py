"""Exercise the host, checks and journal with synthetic sources, never a paid API."""

import asyncio
import copy

import pytest

from bonus_agent.calculation_contracts import InvalidReply, validate
from bonus_agent.calculation_director import apply_revision, supervise
from bonus_agent.calculation_dialog import WaitingForUser
from bonus_agent.calculation_feedback import CheckedModel
from bonus_agent.calculation_planner import binding_facts, repair_binding
from bonus_agent.calculation_run import NeedEvidence, TrialFailure
from bonus_agent.calculation_semantics import checked_formulas
from bonus_agent.calculation_sources import contracts, physical, primary_ids
from bonus_agent.calculation_workflow import Journal, Workflow, bind


class Actor:
    def __init__(self, *answers):
        self.calls = []
        self.answers = iter(answers)

    async def request(self, node, prompt, packet, **options):
        self.calls.append((node, packet, options))
        return next(self.answers)


run = asyncio.run


def choose(k, *refs):
    return dict(action="select", option=k, refs=list(refs), reason="按原件的日期和原值取数。", pages=[])


def fixture(first="current", *, monthly=True):
    identity = ["月份", "客户编码", "客户简称", "型号"]
    main = identity + ["汇率", "产品系列", "币别", "销售区域", "本位币销售金额"]
    periods = ["204008"] if monthly else ["204001", "204008"]
    tabs = {}

    def table(name, labels, months=periods):
        tabs[name] = dict(name=name+".xlsx", sheet="raw", rows=[labels] + [
            [m if col == "月份" else "1" for col in labels] for m in months])

    table("current", main)
    table("other", main[::-1])
    table("dimension", main[:-1])
    table("archive", ["月份", "客户简称", "合计销售金额(本位币)"], ["204001", "204008"])
    table("quota", ["区域", "月份", "预算金额"])
    table("goals", ["客户名称", "月份", "预算金额"])
    for code in ("stock", "balances"):
        table(code, ["客户名称", "金额"])
    table("frozen", identity)
    table("margins", identity + ["毛利率"])
    table("start", identity + ["首发日期"])
    table("team", identity + ["经办人"])
    tabs["rules"] = dict(name="guide.xlsx", sheet="rule",
                         rows=[["超额累进 达成比例 月平均", "阶梯 毛利 提成"]])
    inv = dict(scope={"period":"204008"}, documents={"policy":"按本年1月到本月累计。\n以本期有效明细计奖。"},
               sheets=tabs)
    b = dict(primary="items", tables={"items":dict(source=first, fields={"when":[1,"month"]})},
             keys=["when"], intent="按月核对")
    s = dict(primary=["current"], budget_group="quota", budget_account="goals",
             reserve="stock", arrears="balances", freeze="frozen", profit="margins",
             origin="start", roster="team", history="archive" if monthly else None,
             evidence="原件覆盖本期和历史。")
    return inv, b, s


@pytest.mark.parametrize("first", ["current", "dimension"])
def test_history_is_checked_independently_from_primary(tmp_path, first):
    inv, draft, selection = fixture(first)
    j = Journal(tmp_path)
    actor = Actor(draft, dict(selection, history=None), selection)
    model = CheckedModel(actor, j)
    model.memory = {"route":"fixed"}
    inv["sheets"]["archive"]["columns"] = [[1,"月份",2,2,["204001","204008"]], [2,"客户简称",2,1,["X"]],
                                            [3,"合计销售金额(本位币)",2,1,["1"]]]
    sketch = run(bind(model, inv, {first:{}}, j.capture))
    assert not binding_facts(inv, sketch)
    result = run(contracts(model, inv, sketch, j.capture))
    assert primary_ids(result) == ["current"]
    assert result["tables"]["history"]["source"] == "archive"
    assert result["tables"]["primary"]["fields"]["sales"] == [9,"money"]
    assert [n for n, *_ in actor.calls] == ["bind", "choose_sources", "choose_sources"]
    assert "204001" in actor.calls[2][1]["failed"]["proposed"]["problem"]
    assert actor.calls[1][2]["think"]
    assert j.read("source-verdict")["initial"] == [first]


@pytest.mark.parametrize("winner", ["initial", "proposed"])
def test_two_working_layouts_need_an_evidence_decision_in_either_direction(tmp_path, winner):
    inv, draft, selection = fixture("other", monthly=False)
    key = "other" if winner == "initial" else "current"
    decision = choose(winner, "sheet:"+key)
    actor = Actor(selection, decision)
    j = Journal(tmp_path)
    result = run(contracts(CheckedModel(actor, j), inv, draft, j.capture))
    assert primary_ids(result) == [key]
    assert "history" not in result["tables"]
    assert result["tables"]["primary"]["fields"]["sales"][0] == (1 if key == "other" else 9)
    assert result["coverage"] == decision["reason"]
    assert actor.calls[-1][0] == "evaluate_options"
    assert j.read("decision-sources")["answer"] == decision


def test_bad_new_choice_cannot_replace_good_older_source(tmp_path):
    inv, b, s = fixture()
    j = Journal(tmp_path)
    actor = Actor(dict(s, primary=["dimension"]), choose("initial", "sheet:current"))
    result = run(contracts(CheckedModel(actor,j), inv, b, j.capture))
    assert primary_ids(result) == ["current"]
    packet = actor.calls[-1][1]
    assert packet["eligible"] == ["initial"]
    assert "销售金额" in packet["candidates"]["proposed"]["problem"]
    with pytest.raises(InvalidReply):
        validate("evaluate_options", choose("initial", "sheet:dimension"), packet)
    with pytest.raises(InvalidReply):
        validate("evaluate_options", choose("proposed", "sheet:dimension"), packet)


def test_repeated_unusable_source_stops_even_when_explanation_changes(tmp_path):
    inv, b, s = fixture()
    s["history"] = None
    j = Journal(tmp_path)
    actor = Actor(s, dict(s, evidence="换了一句"))
    with pytest.raises(TrialFailure, match="204001"):
        run(contracts(CheckedModel(actor, j), inv, b, j.capture))
    assert len(actor.calls) == 2
    assert not j.has("source-verdict")


def test_unverified_fields_or_reusing_the_primary_for_history_stay_blocked():
    inv, b, s = fixture()
    with pytest.raises(NeedEvidence, match="重复引用"):
        physical(inv, b, dict(s, history="current"))
    inv["sheets"]["archive"]["rows"][1][2] = "(formula)"
    with pytest.raises(NeedEvidence, match="公式"):
        physical(inv, b, s)
    inv["sheets"]["archive"]["rows"][1][2] = "1"
    inv["sheets"]["current"]["rows"][1][-1] = "(error)"
    with pytest.raises(NeedEvidence, match="销售金额"):
        physical(inv, b, s)


def test_real_question_during_conflict_is_not_a_revision(tmp_path):
    inv, b, s = fixture("other")
    actor = Actor(s, dict(question="出库和签收两个日期谁为准？"))
    host = Workflow(None, actor, tmp_path, [], {})
    host.verify_sources = lambda: {"id":1}
    host.model.memory = dict(route="fixed")
    host.j.put("inventory", inv)
    host._calculate = lambda: contracts(host.model, inv, b, host.j.capture)
    with pytest.raises(NeedEvidence, match="签收"):
        run(supervise(host))
    assert not host.j.has("navigation")
    assert not host.j.has("source-verdict")
    assert len(actor.calls) == 2

def test_tool_reselection_after_wrong_grain_survives_restart(tmp_path, monkeypatch):
    from bonus_agent import calculation_workflow as workflow
    from bonus_agent import calculation_project as project
    inv, draft, _ = fixture()
    file = tmp_path / "rules.txt"
    file.write_text("synthetic")
    inv["sheets"]["grid"] = dict(name="g", sheet="rates", rows=[
        ["zone","level","factor","fee"],["W","1","2%","3%"],["N","2","1%","5%"]])
    async def sources(*args):
        return {"current":{}}
    async def evaluate(model, _inv, raw, j):
        return raw, {"verified": True}
    monkeypatch.setattr(workflow,"inventory",lambda *a, **kw: dict(documents=inv["documents"], sheets=inv["sheets"]))
    monkeypatch.setattr(workflow,"import_sheets",sources)
    monkeypatch.setattr(project,"project_program",evaluate)
    plan = dict(action="plan", route="rows", pages=[], pins={}, purpose="按单")
    actor = Actor(plan, draft, dict(action="plan", ref="R1", reason="主表应按项目汇总"),
                  dict(plan, route="fixed", purpose="项目"), draft)
    host = Workflow(None, actor, tmp_path / "case", [file], inv["scope"])
    host._calculate = host.prepare
    with pytest.raises(WaitingForUser) as ask:
        run(supervise(host))
    assert [x[0] for x in actor.calls] == ["agent_plan","bind","course_correct"]
    assert not host.j.has("navigation")
    with pytest.raises(WaitingForUser):
        run(supervise(host))
    host.model.dialogue.answer(ask.value.card["issue_id"],"accept")
    assert run(supervise(host))[-1]["verified"]
    assert [x[0] for x in actor.calls] == ["agent_plan","bind","course_correct","agent_plan","bind"]
    assert "recheck" in actor.calls[3][1]
    assert host.j.checked("mission",host.verify_sources())["route"] == "fixed"
    other = Workflow(None,Actor(),tmp_path / "case",[file],inv["scope"])
    other._calculate = other.prepare
    assert run(supervise(other))[-1]["verified"]
    assert not other.model.model.calls


def test_resolved_inputs_are_revisited_only_by_their_owner(tmp_path):
    j = Journal(tmp_path)
    m = CheckedModel(Actor(), j)
    a, b = dict(action="inputs", reason="列"), dict(action="rates", reason="档")
    apply_revision(m, j, [a, b])
    assert m.refocus["bind"] == a and m.refocus["line_rate"] == b
    assert j.context("binding", {}) != {}
    assert j.context("project_sources", {}) != {}
    assert j.context("inventory", {}) == {} and j.context("semantic-checks", {}) == {}


def test_model_can_reread_an_unseen_source_and_reject_a_destructive_patch(tmp_path):
    inv, b, _ = fixture()
    before = copy.deepcopy(b)
    j = Journal(tmp_path)
    actor = Actor(dict(tables={"items":dict(source="dimension",fields={"when":[1,"month"]})}),
                  dict(action="read", option="-", refs=[], reason="查原文", pages=["P1"]),
                  dict(action="rebuild", option="-", refs=["R2"], reason="只剩对照表，缺销售额",pages=[]))
    with pytest.raises(TrialFailure, match="缺销售额"):
        run(repair_binding(CheckedModel(actor,j), inv, b, {"dimension":{}}, "字段错误"))
    assert b == before
    assert "R2" not in actor.calls[1][1]["evidence"]
    assert actor.calls[2][1]["evidence"]["R2"]["text"] == "以本期有效明细计奖。"
    assert "P1" not in actor.calls[2][1]["unread"]


@pytest.mark.parametrize("answer", ["select", "rebuild", "question"])
def test_formula_proposals_need_a_second_decision_and_cannot_remove_tests(tmp_path, answer):
    inv = dict(scope={}, documents={"guide":"准点率按40%分档"}, sheets={})
    inputs = dict(rate=["准点率","q('$project','unique',F.rate)","表"])
    original = dict(metrics=dict(**inputs, category=["级别","iff(M.rate < 40, 1, 2)","guide"]))
    tests = dict(units=[dict(metric="category", input="rate", limits=["40%"], ref="R1")], groups=[])
    frozen = copy.deepcopy(tests)
    reply = choose("after", "R1")
    if answer == "rebuild":
        reply.update(action="rebuild", option="-", reason="检查比例原始单位")
    if answer == "question":
        reply = dict(question="百分比格式依据不足")
    j = Journal(tmp_path)
    model = CheckedModel(Actor(reply), j)
    call = checked_formulas(model, j, inv, original, tests, inputs, "classify")
    if answer == "select":
        actual = run(call)
        assert "0.4" in actual["metrics"]["category"][1]
        assert len(j.read("semantic-edits")) == 1
    else:
        with pytest.raises(TrialFailure if answer == "rebuild" else NeedEvidence):
            run(call)
        assert not j.has("semantic-edits")
    assert " < 40" in original["metrics"]["category"][1] and frozen == tests


def test_unsupported_template_can_return_to_agent_but_duplicate_rules_cannot():
    from bonus_agent.calculation_project import parameters

    inv, *_ = fixture()
    with pytest.raises(TrialFailure) as exc:
        parameters(inv)
    assert exc.value.owners == ("plan",)
    inv["sheets"]["rules"]["rows"] += [
        ["阶梯比率的计算基数","含税"],["阶梯比率的计算基数","不含税"]]
    with pytest.raises(NeedEvidence, match="多个版本") as conflict:
        parameters(inv)
    assert not isinstance(conflict.value, TrialFailure)


def test_exhausted_field_repair_reaches_supervisor_and_preserves_other_nodes(tmp_path):
    inv, draft, _ = fixture()
    bad = dict(draft, primary="absent")
    agent = Actor(bad, {"primary":"absent"}, dict(action="inputs", ref="R2", reason="改用明细"), draft)
    host = Workflow(None, agent, tmp_path, [], {})
    host.verify_sources = lambda: {"id":1}
    host.j.put("inventory",inv)
    host.model.memory = {"route":"general","pins":{"inputs":{"R2":{}}}}
    async def attempt():
        return await host.j.step("binding",{},lambda: bind(host.model,inv,{"current":{}},host.j.capture))
    host._calculate = attempt
    assert run(supervise(host)) == draft
    assert agent.calls[-1][1]["recheck"]["action"] == "inputs"
    assert [c[0] for c in agent.calls] == ["bind","bind","course_correct","bind"]
    assert run(supervise(host)) == draft
    assert len(agent.calls) == 4


def test_no_template_can_drop_a_frozen_row_check(tmp_path):
    host = Workflow(None,Actor(),tmp_path,[],{})
    host.verify_sources = lambda: {"id":1}
    host.model.memory = {"route":"fixed"}
    host.j.put("semantic-checks",dict(examples=[{"row":8}]))
    draft = dict(metrics=dict(unit=["工时","M.hours","原件"]), amount="unit", digits=2)
    row = dict(key="one", source="time!8", metrics={"工时":"1.00"}, total="1.00", payable="1.00",
               alloc="1.00", round_delta="0", destinations={})
    receipt = dict(result_id="a", total="1.00", sums={"alloc":"1"}, checks={"projects":1})
    with pytest.raises(NeedEvidence, match="更换粒度"):
        run(host._publish(dict(draft=draft, receipt=receipt, objects=[row])))
    assert not host.j.has("release-check")
