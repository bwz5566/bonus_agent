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


def routing(operator="不等于"):
    from bonus_agent.calculation_project import region_rules
    sheet = dict(name="假设制度.xlsx", sheet="归属", rows=[
        [], ["区域指定", f"当区域=LAB-RED，客户简称2{operator}松木，归类区域为LAB-BLUE"]])
    return region_rules(sheet)


def rate_packet(operator="不等于"):
    from bonus_agent.calculation_conditions import probes
    rules = routing(operator)
    return dict(scope=dict(period="2042-02"), categories={"u": "LAB-RED", "v": "LAB-BLUE", "w": "北区"},
                exceptions=rules, probes=probes(rules),
                tariffs=dict(s="北区", z="LAB (BLUE 负责 RED 渠道)", x="LAB RED"),
                margins=dict(j="BLUE 系数", k="LAB 系数", l="北区"),
                coefficients=dict.fromkeys("abcd"))


def rate_answer():
    return dict(categories=dict(u=["x", "k"], v=["z", "j"], w=["s", "l"]),
                coefficients=dict(region="a", customer="b", reserve="c", arrears="d"),
                proof={"Q1a": "u", "Q1b": "v"})


@pytest.mark.parametrize("op,polarity", [("不等于", "ne"), ("!=", "ne"), ("≠", "ne"),
                                          ("等于", "eq"), ("=", "eq"), ("==", "eq")])
def test_conditions_have_locations_and_opposite_probes_even_if_sample_absent(op, polarity):
    from bonus_agent.calculation_conditions import derive_formula, verify_formula
    packet = rate_packet(op)
    rules = packet["exceptions"]
    rule = rules[0]
    assert rule["operator"] == polarity and op in rule["quote"]
    assert rule["row"] == 2 and rule["sheet"] == "归属" and rule["file"] == "假设制度.xlsx"
    right = rate_answer()
    wrong = dict(right, proof={"Q1a": "v", "Q1b": "u"})
    if polarity == "eq":
        right, wrong = wrong, right
    validate("physical_classification", right, packet)
    with pytest.raises(InvalidReply) as error:
        validate("physical_classification", wrong, packet)
    assert {x["key"] for x in error.value.faults} == {"Q1a", "Q1b"}
    verify_formula(derive_formula(rules), rules, "2042-02")
    with pytest.raises(NeedEvidence):
        verify_formula(derive_formula(routing("等于" if polarity == "ne" else "≠")), rules, "2042-02")


def test_scope_complement_does_not_reclassify_another_category():
    from bonus_agent.calculation_conditions import verify_formula
    with pytest.raises(NeedEvidence):
        verify_formula("iff(K.customer!='松木','LAB-BLUE',M.region)", routing(), "2042-03")


def test_reject_uncompiled_business_qualifiers_instead_of_guessing():
    from bonus_agent.calculation_project import region_rules
    with pytest.raises(ValueError):
        routing("不包含")
    with pytest.raises(ValueError):
        region_rules(dict(rows=[["区域指定","当区域=A,客户简称2不等于甲且月份大于3,归类区域为B"]]))


def test_counterexamples_and_all_sources_checked_before_memoizing(tmp_path):
    from bonus_agent.calculation_contracts import FieldErrors
    p = rate_packet()
    good = rate_answer()
    bad = dict(good, proof={"理由": "格式正确即可"}, categories=dict(good["categories"], u=["z", "j"]))
    with pytest.raises(FieldErrors) as raised:
        validate("physical_classification", bad, p)
    assert {x["field"] for x in raised.value.faults} == {"categories", "proof"}
    assert {"tariff", "margin"} <= {x["kind"] for x in raised.value.faults}
    j = Journal(tmp_path)
    agent = Replies(bad, dict(proof=good["proof"], categories={"u":["x","k"]}))
    def run_step():
        model = CheckedModel(agent, j)
        model.dialogue = Dialogue(j, p["scope"])
        model.memory = dict(pins={"rates":{"doc":"类别条款"}, "formulas":{"skip":"另一步"}})
        return run(model.request("physical_classification", "查来源", p))
    with pytest.raises(WaitingForUser) as stop:
        run_step()
    msg = stop.value.card["message"]
    assert all(term in msg for term in ["第 2 行", "LAB-RED", "阶梯", "毛利", "不等于"])
    assert not list(tmp_path.glob("candidate-response-*.json"))
    assert agent.calls[0][1]["case_evidence"] == {"doc":"类别条款"}
    with pytest.raises(WaitingForUser):
        run_step()
    Dialogue(j, p["scope"]).answer(stop.value.card["issue_id"], "accept")
    assert run_step() == good == run_step()
    assert len(agent.calls) == 2
    fix = agent.calls[1][1]["correction"]
    assert set(fix["editable"]) == {"categories","proof"} and fix["editable"]["categories"] == ["u"]
    assert "coefficients" not in fix["editable"]


def test_shared_tariff_is_valid_when_original_source_is_common():
    p, reply = rate_packet(), rate_answer()
    p["tariffs"] = {"common":"LAB RED 和 BLUE 共用", "s":"北区"}
    p["margins"] = {"common":"LAB 系数", "l":"北区"}
    for key in ("u","v"):
        reply["categories"][key] = ["common","common"]
    validate("physical_classification", reply, p)
    with pytest.raises(InvalidReply):
        validate("physical_classification", dict(reply, proof="已确认"), p)


def test_failed_items_cannot_be_used_to_rewrite_passed_items(tmp_path):
    good = rate_answer()
    agent = Replies(dict(good, categories=dict(good["categories"], u=["z","j"]), proof="错"),
                    dict(good, categories=dict(good["categories"], w=["z","j"])),
                    dict(proof=good["proof"], categories={"u":["x","k"]}))
    result = run(CheckedModel(agent, Journal(tmp_path)).request("physical_classification","核对",rate_packet()))
    assert len(agent.calls) == 3 and result == good


def test_multiple_independent_rate_column_errors_are_correctable_together(tmp_path):
    p = {k: {"columns":[{"id":i}]} for i,k in enumerate("abc",1)}
    agent = Replies({"map":{"a":9, "b":8, "c":3}}, {"map":{"a":1, "b":2}})
    model = CheckedModel(agent, Journal(tmp_path))
    model.memory = dict(pins={"rates":{"R1":"工时"}})
    assert run(model.request("bind_rates","按列选",p)) == {"map":{"a":1,"b":2,"c":3}}
    assert agent.calls[1][1]["correction"]["editable"] == {"map":["a","b"]}


def test_all_live_rows_checked_including_other_labels():
    from bonus_agent.calculation_conditions import audit_records
    draft = dict(metrics=dict(region=["来源", "unused"], derived_region=["归属", "unused"]))
    def row(region, customer, new):
        return dict(key=customer, key_values=dict(customer=customer), metrics={"来源":region,"归属":new})
    rows = [row("LAB-RED", "松木","LAB-RED"),row("LAB-RED", "果木","LAB-BLUE"),row("北区","果木","北区")]
    report = audit_records(draft, routing(), rows)
    assert (report["checked"],report["reclassified"],report["unchanged"]) == (3,1,2)
    rows[0]["metrics"]["归属"] = "LAB-BLUE"
    rows[2]["metrics"]["归属"] = "LAB-BLUE"
    with pytest.raises(TrialFailure) as bad:
        audit_records(draft, routing(), rows)
    assert len(bad.value.errors) == 2
    rows[0]["key_values"] = {}
    with pytest.raises(NeedEvidence):
        audit_records(draft, routing(), rows)


def test_distinct_source_rules_do_not_cascade_and_conflicts_require_evidence():
    from bonus_agent.calculation_conditions import derive_formula, verify_formula
    from bonus_agent.calculation_project import region_rules
    base = ["区域指定","当区域=A,客户简称2不等于甲,归类区域为B"]
    second = ["区域指定","当区域=B,客户简称2不等于乙,归类区域为C"]
    sheet = dict(name="制度", sheet="政策", rows=[base,second])
    rules = region_rules(sheet)
    verify_formula(derive_formula(rules), rules, "2042-03")
    with pytest.raises(NeedEvidence, match="优先级"):
        region_rules(dict(sheet, rows=[base,base]))


def test_multiple_wrong_fields_cannot_erase_user_question(tmp_path):
    p, j = rate_packet(), Journal(tmp_path)
    bad = dict(categories=[],proof=False)
    actor = Replies(bad, dict(question="两套分档都写了同一个类别，以哪份为准？"))
    model = CheckedModel(actor,j)
    model.dialogue = Dialogue(j,p["scope"])
    with pytest.raises(WaitingForUser) as stop:
        run(model.request("physical_classification","查表",p))
    model.dialogue.answer(stop.value.card["issue_id"],"accept")
    with pytest.raises(WaitingForUser) as objection:
        run(model.request("physical_classification","查表",p))
    assert "两套分档" in objection.value.card["message"] and "accept" not in objection.value.card["choices"]
    assert not list(tmp_path.glob("candidate-response-*.json"))


def test_two_malformed_formulas_do_not_make_valid_metric_editable(tmp_path):
    bad = dict(metrics=dict(a=["时长","M.a+", "原件"], b=["工价","iff(", "原件"], c=["工号","K.uid","名单"]))
    actor = Replies(bad, dict(metrics=dict(a=["时长","1","原件"],b=["工价","2","原件"])))
    model = CheckedModel(actor,Journal(tmp_path))
    result = run(model.request("input_review","核对",dict(key_fields=["uid"])))
    assert result["metrics"]["c"] == bad["metrics"]["c"]
    assert actor.calls[-1][1]["correction"]["editable"] == {"metrics":["a","b"]}


def test_malformed_case_and_duplicate_coefficient_detected_together():
    from bonus_agent.calculation_contracts import FieldErrors
    answer = rate_answer()
    answer["categories"]["w"] = [[], None]
    answer["coefficients"]["reserve"] = answer["coefficients"]["customer"]
    answer["proof"]["Q1b"] = []
    with pytest.raises(FieldErrors) as error:
        validate("physical_classification",answer,rate_packet())
    assert error.value.editable == dict(categories=["w"], coefficients=["customer","reserve"], proof=["Q1b"])


def test_independent_contrasts_are_not_tied_to_region_or_text_only():
    from bonus_agent.calculation_conditions import review_contrasts
    draft = dict(metrics=dict(
        level=["等级", "iff(M.hours >= 7.5,'全勤','短时')", "假设工时表"],
        use=["适用", "K.grade!='访客'", "假设范围"],
        eligible=["可用", "M.net < -2", "假设扣分"],
        omitted=["比对", "M.sales < M.target", "需要真实两列"],
    ))
    report = review_contrasts(draft,"2042-03")
    assert set(report) == {"level","use","eligible"}
    assert [v["matched"] for v in report["level"]["cases"]] == [False, True, True]
    assert [v["matched"] for v in report["eligible"]["cases"]] == [True, False, False]
    assert [v["matched"] for v in report["use"]["cases"]] == [False, True]
    assert report["use"]["cases"][0]["input"] == "访客"


def test_original_group_key_can_change_without_rewriting_rule_semantics():
    from bonus_agent.calculation_project import region_rules
    from bonus_agent.calculation_conditions import derive_formula, verify_formula
    rules = region_rules(dict(name="考核",sheet="分类",rows=[
        ["区域指定","当区域=北部，产品型号等于银，归类区域为银组"],
        ["区域指定","当区域=南部，客户编码!=002，归类区域为蓝组"]]))
    formula = derive_formula(rules)
    assert "K.product" in formula and "K.account" in formula and "customer" not in formula
    verify_formula(formula,rules,"2042-03")


def test_row_rate_simultaneous_column_and_condition_faults_preserve_other_groups(tmp_path):
    packet = dict(columns={"r":{"allowed_columns":{"1":1}}}, metrics={}, choices={
        "first":dict(table="r",bands=["h"]), "other":dict(table="r",bands=["h"])},
        required_axes=[dict(ref="D",use="shift",avoid="status")])
    bad = dict(columns={"r":2}, categories={"first":"M.status == '0'", "other":"M.shift == '1'"},
               bands={"r":{"h":"M.status != '0'"}}, proof="")
    fix = dict(columns={"r":1}, categories={"first":"M.shift == '0'"}, bands={"r":{"h":True}}, proof="按班次")
    actor = Replies(bad,fix)
    answer = run(CheckedModel(actor,Journal(tmp_path)).request("line_rate","核对",packet))
    assert answer["categories"]["other"] == bad["categories"]["other"]
    assert actor.calls[-1][1]["correction"]["editable"] == {
        "columns":["r"],"categories":["first"],"bands":["r"],"proof":None}


def test_unanswered_invalid_metrics_cannot_vanish_in_a_partial_fix(tmp_path):
    err = ["数量","M.x +","制度"]
    good = ["数量","K.qty","制度"]
    actor = Replies(dict(metrics={"a": err, "b": good}), dict(metrics={}), dict(metrics={"a":good}))
    result = run(CheckedModel(actor,Journal(tmp_path)).request("input_review","核对",dict(key_fields=["qty"])))
    assert result["metrics"] == {"a":good, "b":good} and len(actor.calls) == 3


def test_shared_source_can_coexist_with_a_separate_title():
    p, reply = rate_packet(), rate_answer()
    p["tariffs"]["joint"] = "LAB RED 和 BLUE 共用"
    for code in ("u","v"):
        reply["categories"][code][0] = "joint"
    validate("physical_classification", reply, p)


def test_unrelated_sources_with_identical_page_numbers_are_preserved(monkeypatch):
    from bonus_agent import calculation_bands as bands
    grid = [["阶梯","新","老"],["100以下","1%","2%"]]
    docs = {"原文一":"第3页 类别甲","原文二":"第3页 类别乙"}
    monkeypatch.setattr(bands, "tables", lambda inv: [(name,3,grid) for name in docs])
    tiers, _, _ = bands.index_tables(dict(documents=docs))
    assert {item["source"] for item in tiers.values()} == {name+" 第3页" for name in docs}


def test_release_waits_for_all_branch_checks_and_refuses_modified_audit(tmp_path, monkeypatch):
    import base64
    import hashlib
    from bonus_agent import calculation_project
    from bonus_agent.calculation_run import fingerprint
    class Client:
        exports = 0
        async def call(self, tool, **kwargs):
            assert tool == "bonus_export"
            self.exports += 1
            return dict(result_id=kwargs["result_id"], bytes=3, sha256=hashlib.sha256(b"abc").hexdigest(),
                        content_base64=base64.b64encode(b"abc").decode(),next_offset=None)
    host = Workflow(Client(),Replies(),tmp_path,[],{})
    host.verify_sources = lambda: {"case":"workshop"}
    inv = {"scope":{}}
    host.j.put("inventory",inv)
    monkeypatch.setattr(calculation_project,"parameters",lambda inv: {"exceptions": routing()})
    async def value():
        return {"route":"fixed"}
    host.model.memory = run(host.j.step("mission",host.verify_sources(),value))
    draft = dict(metrics=dict(region=["区域","M.unit","制度"],derived_region=["归类","M.region","制度"],
                              pay=["奖金","1","制度"]),amount="pay",digits=2)
    receipt = dict(result_id="trial",total="1.00",sums=dict(alloc="1"),checks=dict(projects=1))
    stage = Journal(tmp_path/"basis")
    stage.put("current",dict(draft=draft))
    stage.put("basis",receipt)
    row = dict(key="one",key_values={"customer":"松木"}, metrics={"区域":"LAB-RED","归类":"LAB-BLUE","奖金":"1"},
               total="1",payable="1",alloc="1",round_delta="0",destinations={})
    trial = dict(draft=draft,receipt=receipt,objects=[row])
    with pytest.raises(TrialFailure):
        run(host._publish(trial))
    assert not host.j.has("release-check") and not host.client.exports
    row["metrics"]["归类"] = "LAB-RED"
    run(host._publish(trial))
    host.recall()
    audit = host.j.read("classification-audit")
    assert fingerprint(audit) == host.j.read("release-check")["classification"]
    host.j.put("classification-audit",dict(audit,checked=99))
    with pytest.raises(NeedEvidence,match="归类核对"):
        host.recall()
