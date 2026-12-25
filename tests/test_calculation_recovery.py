"""Offline regressions. No business files, expected payouts, or model endpoints."""
import asyncio

import pytest

from bonus_agent.calculation_contracts import InvalidReply, validate
from bonus_agent.calculation_dialog import Dialogue, WaitingForUser
from bonus_agent.calculation_director import direct, supervise
from bonus_agent.calculation_feedback import CheckedModel
from bonus_agent.calculation_grain import check_grain
from bonus_agent.calculation_run import NeedEvidence, TrialFailure
from bonus_agent.calculation_workflow import Journal, Workflow

run = asyncio.run


class Replies:
    def __init__(self, *values):
        self.values = iter(values)
        self.calls = []

    async def request(self, node, prompt, packet, **kw):
        self.calls.append((node, packet))
        return next(self.values)


def workshop():
    inv = dict(scope=dict(period="2042-03", answer="工时按车间汇总。"),
               documents={"guide": "按车间汇总工时。\n跨厂调班另按班次核算。"},
               sheets={"src": dict(name="工单.xlsx", sheet="流水",
                                   columns=[[1, "车间", 3, 2, ["A", "B"]], [2, "工时", 3, 3, ["2", "3"]]])})
    b = dict(keys=["shop"], primary="logs", tables={"logs": dict(
        source="src", fields=dict(shop=[1, "text"], hours=[2, "number"]))})
    broken = dict(where="F.hours > 0", metrics={"duration": ["总工时", "F.hours", "原表"],
                                                "unit": ["车间", "K.shop", "分组"]})
    fixed = {"duration": ["总工时", "q('$project','sum',F.hours)", "按车间汇总"]}
    return inv, b, broken, fixed


def test_prefer_checked_operator_unless_agent_documents_an_exception(tmp_path, monkeypatch):
    from bonus_agent import calculation_project as project
    inv, _, _, _ = workshop()
    monkeypatch.setattr(project, "parameters", lambda inv: {"source": "src"})
    plan = dict(action="plan", pages=[], purpose="按组计奖", route="general", pins={})
    for i, (proposal, expected) in enumerate([
        (plan, "fixed"),
        (dict(plan, gap=dict(ref="R2", reason="工时需要按班次拆分，项目算子不支持。")), "general"),
    ]):
        j = Journal(tmp_path / str(i))
        actor = Replies(dict(action="read", pages=["P1"], purpose="查看原文", pins={}), proposal)
        state = run(direct(CheckedModel(actor, j), j, inv, None, ["general", "fixed"]))
        assert state["route"] == expected
        assert state["selection"]["requested"] == "general"
        assert state["selection"]["preferred"] == "fixed"
        assert j.read("case-memory") == state
    with pytest.raises(InvalidReply):
        validate("agent_plan", dict(plan, gap={"ref":"fake", "reason":"绕过"}), actor.calls[-1][1])


def test_incompatible_operator_or_abandoned_route_does_not_win_by_name(tmp_path, monkeypatch):
    from bonus_agent import calculation_project as project
    inv, *_ = workshop()
    def unsupported(inv):
        raise TrialFailure([dict(problem="没有所需算子")], {})
    monkeypatch.setattr(project, "parameters", unsupported)
    plan = dict(action="plan", route="general", pages=[], purpose="新制度", pins={})
    actor = Replies(plan, plan)
    for i, routes in enumerate((["general", "fixed"], ["general"])):
        j = Journal(tmp_path / str(i))
        state = run(direct(CheckedModel(actor, j), j, inv, None, routes))
        assert state["route"] == "general"
        assert not state["selection"]["preferred"]


@pytest.mark.parametrize("node", ["source_metrics", "input_review", "grouped_inputs", "grouped_metrics",
                                  "missing_inputs", "revise"])
@pytest.mark.parametrize("bad", ["F.hours", "K.unknown", "q('$project','sum',F.hours,match={'shop':F.shop})",
                                 "q('$population','sum',F.hours,where=F.hours > K.nothing)"])
def test_row_field_or_unbound_key_is_not_a_group_metric(node, bad):
    proposal = dict(metrics={"duration": ["总工时", bad, "原表"]})
    if node in ("source_metrics", "grouped_inputs"):
        proposal["where"] = "F.hours > 0"
    with pytest.raises(InvalidReply, match="总工时"):
        validate(node, proposal, {"key_fields": ["shop"]})


def test_grouping_does_not_block_legal_filters_lookups_or_row_workflows():
    _, _, broken, fixed = workshop()
    validate("source_metrics", broken, {"key_fields": ["$row"]})
    ok = dict(broken, metrics={**broken["metrics"], **fixed, "rate": [
        "费率", "q('rates','unique',F.factor,match={'zone':K.shop},where=F.active == 1)", "制度"]})
    validate("grouped_inputs", ok, {"keys": ["shop"]})


def test_unusable_answer_not_reused_and_only_failed_metrics_repaired_on_resume(tmp_path):
    inv, b, broken, fixed = workshop()
    j = Journal(tmp_path)
    actor = Replies(broken, dict(metrics=fixed))
    def start():
        model = CheckedModel(actor, j)
        model.memory = dict(route="general", routes=["general"])
        model.dialogue = Dialogue(j, inv["scope"])
        return run(check_grain(model, inv, b, broken, j.capture))
    with pytest.raises(WaitingForUser) as pause:
        start()
    assert len(actor.calls) == 1
    assert "总工时" in pause.value.card["message"] and "工时" in pause.value.card["message"]
    assert not list(tmp_path.glob("*response-*.json"))
    with pytest.raises(WaitingForUser):
        start()
    assert len(actor.calls) == 1
    Dialogue(j, inv["scope"]).answer(pause.value.card["issue_id"], "accept")
    result = start()
    assert result["metrics"] == {**broken["metrics"], **fixed}
    assert actor.calls[1][1]["correction"]["failed_metrics"]["duration"][1] == "F.hours"
    assert start() == result
    assert len(actor.calls) == 2


def test_same_failed_formula_with_new_wording_escalates_once_across_resume(tmp_path):
    inv, b, broken, _ = workshop()
    actor = Replies(broken, dict(metrics={"duration":["换个名称", "F.hours", "改写依据"]}),
                    dict(action="plan", ref="R1", reason="换用适合汇总的算子"))
    def start():
        host = Workflow(None, actor, tmp_path, [], inv["scope"])
        host.j.put("inventory", inv)
        host.model.dialogue = Dialogue(host.j, inv["scope"])
        host.verify_sources = lambda: inv["scope"]
        host.model.memory = dict(route="general", routes=["general","fixed"])
        async def calculate():
            if "agent_plan" in host.model.refocus:
                return "replanned"
            return await check_grain(host.model, inv, b, broken, host.j.capture)
        host._calculate = calculate
        return run(supervise(host))
    for phase in ("公式与分组计算", "试算与验证"):
        with pytest.raises(WaitingForUser) as card:
            start()
        assert card.value.card["stage"] == phase
        Dialogue(Journal(tmp_path), inv["scope"]).answer(card.value.card["issue_id"],"accept")
    assert start() == "replanned"
    assert [n for n, _ in actor.calls] == ["grouped_inputs", "grouped_inputs", "course_correct"]
    assert len(Journal(tmp_path).read("navigation")["decisions"]) == 1


def test_partial_fix_cannot_corrupt_a_valid_metric_even_after_an_invalid_patch(tmp_path):
    inv, b, broken, fixed = workshop()
    model = CheckedModel(Replies(broken, {"metrics": {"duration": []}},
                                 {"metrics": {**fixed, "unit": ["车间", "'constant'", "改动"]}}),
                         Journal(tmp_path))
    with pytest.raises(NeedEvidence):
        run(check_grain(model, inv, b, broken, model.journal.capture))
    assert len(model.model.calls) == 3
    assert model.model.calls[-1][1]["correction"]["kept_metrics"] == {"unit": "车间"}
    assert not model.journal.has("grouped-0")


def test_grouping_rejects_an_empty_patch_and_bad_source_but_permits_foreign_row_filter():
    fields = dict(keys=["team"], primary="orders", column_names={"orders":["team","hours"], "skill":["id","grade"]})
    with pytest.raises(InvalidReply, match="未处理"):
        validate("grouped_metrics", {"metrics": {}}, dict(fields, free_fields={"bonus":["hours"]}))
    for code in ["q('skill','sum',F.hours)", "q('missing','sum',F.grade)",
                 "q('skill','sum',F.grade,match={'bad':K.team})"]:
        with pytest.raises(InvalidReply):
            validate("grouped_metrics", {"metrics": {"x":["评分",code,"手册"]}},fields)
    validate("grouped_metrics", {"metrics":{"x":["评分",
             "q('skill','sum',F.grade,match={'id':K.team},where=F.grade > 0)", "手册"]}},fields)


def test_row_table_is_only_preferred_for_row_policy_and_never_overrides_a_gap():
    from bonus_agent.calculation_director import capabilities, selection
    inv, *_ = workshop()
    inv["sheets"]["rates"] = dict(name="fees", sheet="charges", rows=[
        ["工种", "级别", "系数", "标准"], ["修理","C","30%","2"], ["检验","B","20%","3"]])
    tools = capabilities(inv, ["rows", "general"])
    assert "rows" in tools
    plan = dict(route="general", grain="row")
    assert selection(plan, tools)["route"] == "rows"
    assert selection(dict(plan, grain="group"), tools)["route"] == "general"
    assert selection(dict(plan, gap=dict(ref="R2", reason="规则要求汇总")), tools)["route"] == "general"


def test_unchanged_input_reuses_candidate_but_a_different_scope_cannot(tmp_path):
    inv, _, _, fixed = workshop()
    actor = Replies(dict(metrics=fixed), dict(metrics=fixed))
    j = Journal(tmp_path)
    for period in ("2042-03", "2042-03", "2042-04"):
        model = CheckedModel(actor, j)
        model.dialogue = Dialogue(j, dict(inv["scope"], period=period))
        run(model.request("input_review", "测试", {"key_fields":["shop"]}))
    assert len(actor.calls) == 2
    assert not j.has("release-check")


def test_recall_separates_stage_pins_and_carries_current_answer_once(tmp_path):
    from bonus_agent.calculation_director import recall
    answers = {"R3": {"source":"scope","row":"answer","text":"指定型号按工厂汇总"}}
    model = CheckedModel(Replies({"metrics": {}}), Journal(tmp_path))
    model.memory = dict(answers=answers, pins={"inputs": {"R1": {}}, "formulas": {"R2": {}}})
    assert set(recall("grouped_inputs", model.memory)) == {"R1", "R3"}
    assert set(recall("compute_metrics", model.memory)) == {"R2", "R3"}
    run(model.request("input_review", "", {"scope": {"answer": answers["R3"]["text"]}}))
    assert set(model.model.calls[0][1]["case_evidence"]) == {"R1"}


@pytest.mark.parametrize("step, args", [("calculate", ()), ("review", ()), ("allocate", ("old",))])
def test_direct_host_surfaces_unresolved_evidence_without_an_approval(tmp_path, step, args):
    host = Workflow(None, Replies(), tmp_path, [], {})
    host.model.dialogue = Dialogue(host.j, {"id":"same"})
    def blocked():
        raise NeedEvidence("《班组制度》第 7 行未说明跨厂工时如何归属。")
    host.recall = host.verify_sources = blocked
    with pytest.raises(WaitingForUser) as ask:
        run(getattr(host, step)(*args))
    assert "第 7 行" in ask.value.card["message"]
    assert "accept" not in ask.value.card["choices"]
    assert not host.model.model.calls
    assert not host.j.has("release-check")
