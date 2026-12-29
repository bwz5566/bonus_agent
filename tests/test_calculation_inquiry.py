"""Adversarial originals and scripted calls through the real host, no API access."""
import asyncio

import pytest

from bonus_agent.calculation_director import evidence_index, recall
from bonus_agent.calculation_inquiry import answer_pairs, inspect_risks
from bonus_agent.calculation_materials import inventory
from bonus_agent.calculation_run import NeedEvidence
from bonus_agent.calculation_workflow import Workflow


def refs(form):
    return evidence_index(dict(documents={"问卷": form}, sheets={}, scope={}))


def test_link_only_original_answers():
    form = """段1 过保工单用哪档？
段2 | 算例 | 90% |
段3 请确认：
段4 按0%，不补贴
段5 其他：……
段6 加班怎么算？
段7 请确认：
段8 ☐ 双倍
段9 ☑ 单倍"""
    indexed = refs(form)
    assert answer_pairs(indexed) == {"R1": "R4", "R6": "R9"}
    memo = dict(pins={"rates": {"R1": indexed["R1"]}})
    assert set(recall("line_rate", memo, {}, indexed)) == {"R1", "R4"}
    assert not recall("allocation", memo, {}, indexed)
    for text in ["☐ 双倍", "在此填写", "☑ A\n☑ B", "若干？", "待确认", "0%\n5%", "☑ "]:
        assert not answer_pairs(refs("费率？\n请确认：\n" + text))
    assert not answer_pairs({"R1": indexed["R1"], "R2": dict(indexed["R4"], source="其他")})


def materials(tmp_path, date="2025-02-28", extra=""):
    files = [tmp_path / name for name in ("early.csv", "late.csv", "dates.csv")]
    files[0].write_text("month,id,agent,owner,n\n202505,A,,甲,2\n", encoding="utf8")
    files[1].write_text("id,month,agent,owner,n\nB,202505,乙,乙,1\n", encoding="utf8")
    files[2].write_text(f"id,first\nA,2025-05-01\nB,{date}\n{extra}", encoding="utf8")
    fields = dict(month=[1, "month"], item=[2, "id"], agent=[3, "text"], owner=[4, "text"], n=[5, "number"])
    fields2 = dict(fields, item=[1, "id"], month=[2, "month"])
    tables = dict(orders=dict(parts=[dict(source="T1", fields=fields), dict(source="T2", fields=fields2)]),
                  dates=dict(source="T3", fields=dict(key=[1, "id"], first=[2, "date"])))
    return files, dict(tables=tables, primary="orders", keys=["item"])


LINK = dict(table="dates", keys={"item": "key"}, value="first")
AGE = dict(table="orders", where=[["n", "nonzero"]], lookup=LINK, gap=["month", "gt", 3])
EMPTY = dict(table="orders", where=[["owner", "present"], ["agent", "blank"]])


def check(files, binding, *queries):
    return inspect_risks(files, inventory(files), binding, {str(i): q for i, q in enumerate(queries)})


def test_all_parts_calendar_cutoff_and_multiple_risks(tmp_path):
    files, b = materials(tmp_path)
    results = check(files, b, AGE, EMPTY, dict(AGE, gap=["month", "ge", 3]))
    assert [r["hits"] for r in results.values()] == [0, 1, 1]
    assert results["0"]["eligible"] == 2
    assert "early.csv" in results["1"]["example"]
    assert "late.csv" in results["2"]["example"]


def test_blank_date_is_a_hit_even_when_only_testing_age(tmp_path):
    files, b = materials(tmp_path, "")
    result = check(files, b, AGE)["0"]
    assert result["hits"] == 1 and "为空" in result["example"]


@pytest.mark.parametrize("value,extra", [("2025-03-02", "B,2025-03-02\n"), ("bad", "")])
def test_bad_reference_never_means_no_risk(tmp_path, value, extra):
    files, b = materials(tmp_path, value, extra)
    with pytest.raises(NeedEvidence):
        check(files, b, AGE)


def test_no_empty_coverage_no_tampering(tmp_path):
    files, b = materials(tmp_path)
    inv = inventory(files)
    with pytest.raises(NeedEvidence):
        check(files, b, dict(AGE, where=[["item", "eq", "X"]]))
    files[1].write_text("changed")
    with pytest.raises(NeedEvidence, match="变更"):
        inspect_risks(files, inv, b, {"Q": AGE})


class Script:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = []

    async def request(self, node, prompt, task, **options):
        self.calls.append((node, task, options))
        return next(self.answers)


def run_binding(tmp_path, files, *replies):
    actor = Script(*replies)
    host = Workflow(None, actor, tmp_path / "journal", files, {})
    inv = inventory(files)
    host.index_documents(inv)
    return asyncio.run(host.model.request("bind", "原表", inv)), actor


ISSUES = [dict(detail="旧设备如何处理？"), dict(detail="缺安装日期怎么办？")]
QUERIES = dict(queries=dict(Q1=AGE, Q2=dict(table="orders", lookup=LINK)))
VERDICT = dict(resolved=dict(Q1=dict(hits=0, reason="未过保"), Q2=dict(hits=0, reason="均有安装日期")))


def test_inquiry_releases_only_frozen_binding_and_resumes_without_more_calls(tmp_path):
    files, b = materials(tmp_path)
    result, actor = run_binding(tmp_path, files, dict(b, issues=ISSUES), QUERIES, VERDICT)
    assert result == b
    assert [node for node, _, _ in actor.calls] == ["bind", "inquiry_checks", "inquiry_review"]
    assert actor.calls[2][1]["reports"]["Q2"]["groups"] == 2
    assert run_binding(tmp_path, files)[0] == b


@pytest.mark.parametrize("q,v", [
    (dict(queries=dict(Q1=AGE)), VERDICT),
    (QUERIES, dict(resolved={"Q1": VERDICT["resolved"]["Q1"]})),
    (QUERIES, dict(VERDICT, question="还有别的条件")),
    (QUERIES, dict(VERDICT, tables={})),
    (QUERIES, dict(resolved=dict(VERDICT["resolved"], Q2=dict(hits=False, reason="未知")))),
])
def test_no_partial_resolution_or_new_policy(tmp_path, q, v):
    files, b = materials(tmp_path)
    with pytest.raises(NeedEvidence, match="旧设备"):
        run_binding(tmp_path, files, dict(b, issues=ISSUES), q, v)


def test_hit_pauses_before_adjudication(tmp_path):
    files, b = materials(tmp_path, "2025-01-01")
    with pytest.raises(NeedEvidence, match="实际命中.*late.csv"):
        run_binding(tmp_path, files, dict(b, issues=ISSUES), QUERIES)


def test_repair_only_bad_query_and_recheck_every_condition(tmp_path):
    files, b = materials(tmp_path)
    bad = dict(queries=dict(QUERIES["queries"], Q1=dict(AGE, comments="extra")))
    result, actor = run_binding(tmp_path, files, dict(b, issues=ISSUES), bad, dict(queries={"Q1":AGE}), VERDICT)
    assert result == b
    assert actor.calls[2][0] == "inquiry_repair"
    assert actor.calls[2][1]["questions"] == {"Q1":ISSUES[0]}
    assert "comments" in actor.calls[2][1]["errors"]["Q1"]
    assert actor.calls[3][1]["reports"]["Q2"]["groups"] == 2
    assert actor.calls[3][1]["query_changes"]["fixed"] == {"Q1":AGE}
    assert run_binding(tmp_path, files)[0] == b


@pytest.mark.parametrize("replacement", [dict(Q1=dict(AGE, where=[])), dict(Q1=AGE,Q2=EMPTY),
                                         dict(Q1=dict(AGE, bad=True)), dict(Q1=EMPTY)])
def test_repair_cannot_weaken_or_change_unrelated_queries(tmp_path, replacement):
    files, b = materials(tmp_path)
    bad = dict(queries=dict(QUERIES["queries"], Q1=dict(AGE, comments="extra")))
    with pytest.raises(NeedEvidence, match="旧设备"):
        run_binding(tmp_path, files, dict(b, issues=ISSUES), bad, dict(queries=replacement))


def test_resume_technical_question_only_never_create_a_user_answer(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_inquiry import _summary
    from bonus_agent.calculation_feedback import describe
    files, b = materials(tmp_path)
    raw = dict(b, issues=ISSUES)
    bad = dict(queries=dict(QUERIES["queries"], Q1=dict(AGE, comments="extra")))
    actor = Script(raw, bad)
    host = Workflow(None, actor, tmp_path / "host", files, {})
    spec = host.identify()
    async def scan():
        return inventory(files)
    inv = asyncio.run(host.j.step("inventory", spec, scan))
    host.index_documents(inv)
    # Recreate the legacy checkpoint just before submitting a repair.
    async def pause(label, *a, **kw):
        if label == "inquiry_repair":
            raise RuntimeError("pause")
        return await actor.request(label, *a, **kw)
    actor.request_once = pause
    with pytest.raises(RuntimeError, match="pause"):
        asyncio.run(host.model.request("bind","资料",inv))
    rid = next(p.stem[14:] for p in host.j.root.glob("inquiry-input-*.json") if "checkpoint" not in p.stem)
    reason = "原件核查还不能解决以下问题。有无法识别的核查条件。\n" + _summary(raw)
    with pytest.raises(WaitingForUser) as wait:
        host.model.dialogue.ask(describe("bind"), reason, subject=rid)
    ident = wait.value.card["issue_id"]
    with pytest.raises(NeedEvidence):
        host.recheck_sources("a"*64)
    host.recheck_sources(ident)
    assert host.j.has("archived-"+ident) and not host.j.has("reply-"+ident)
    actor.request_once = Script(dict(queries={"Q1":AGE}),VERDICT).request
    assert asyncio.run(host.model.request("bind","资料",inv)) == b
    with pytest.raises(NeedEvidence):
        host.recheck_sources(ident)


@pytest.mark.parametrize("node", ["line_aggregates", "line_grouping"])
def test_supplement_is_metered_scoped_and_does_not_authorize_an_answer(tmp_path,node):
    files, b = materials(tmp_path)
    raw = dict(evidence_request=dict(reason="有无超期",queries={"Q1":AGE}))
    decision = dict(metrics={},proof="按期内明细核对")
    actor = Script(raw,decision)
    host = Workflow(None, actor, tmp_path / "host", files, {})
    host.identify()
    host.index_documents(inventory(files))
    host.model.binding = b
    assert asyncio.run(host.model.request(node, "检查", {}, review=True)) == decision
    assert actor.calls[-1][1]["source_evidence"]["reports"]["Q1"]["scanned"] == 2
    assert all(opt["review"] for _,_,opt in actor.calls)
    assert asyncio.run(host.model.request(node, "检查", {}, review=True)) == decision
    assert len(actor.calls) == 2
    actor.answers = iter([dict(raw,question="另有争议")])
    from bonus_agent.calculation_dialog import WaitingForUser
    with pytest.raises(WaitingForUser):
        asyncio.run(host.model.request(node,"新争议",{},review=True))
    assert len(actor.calls) == 3


def test_user_notice_and_one_repair_of_missing_shape(tmp_path):
    files, b = materials(tmp_path)
    actor = Script(dict(metrics={}),dict(proof="没有跨表计算"))
    actor.correct_structure_once = True
    host = Workflow(None, actor, tmp_path / "host", files, {})
    host.identify()
    host.index_documents(inventory(files))
    host.model.binding = b
    assert asyncio.run(host.model.request("line_grouping","聚合",{})) == dict(metrics={},proof="没有跨表计算")
    assert len(actor.calls) == 2 and host.j.has("issue-notice") and not host.j.has("interaction")


def test_question_survives_generic_request_and_second_call_is_bounded(tmp_path):
    files, b = materials(tmp_path)
    raw = dict(evidence_request=dict(reason="过保时按哪档", refs=["R1"]))
    actor = Script(raw,dict(question="制度没有明确过保费率"))
    host = Workflow(None, actor, tmp_path / "host", files, {})
    inv = dict(inventory(files),documents={"问卷":"过保时按哪档？\n答复：由当前财务确认"},scope={})
    host.index_documents(inv)
    host.model.binding = b
    for _ in range(2):
        with pytest.raises(NeedEvidence,match="过保费率"):
            asyncio.run(host.model.request("line_grouping","查证",{}))
    assert len(actor.calls)==2 and "R2" in actor.calls[1][1]["source_evidence"]["answers"]


@pytest.mark.parametrize("quote", ["段4 0%", "段4 3%"])
def test_exact_document_quote_and_required_pin(tmp_path, quote):
    form = "段1 残次品如何计奖？\n段2 抽检统计\n段3 请确认：\n段4 0%"
    evidence = refs(form)
    packet = dict(evidence=evidence, answer_pairs={"R1": "R4"}, routes=["general"])
    plan = dict(action="plan", pages=[], route="general", purpose="计算质检奖金", pins={"rates":["R4"]})
    script = Script(dict(question="第1题（R1–R4）有无约定？"),
                    dict(plan, resolution=dict(ref="R4", quote=quote, reason="同一题的明确答复")))
    host = Workflow(None, script, tmp_path, [], {})
    host.index_documents(dict(documents={"问卷":form}, sheets={}))
    work = host.model.request("agent_plan", "原文", packet)
    if quote == "段4 0%":
        assert asyncio.run(work) == plan
    else:
        with pytest.raises(NeedEvidence, match="逐字"):
            asyncio.run(work)


def test_full_interactive_path_reports_real_location_and_never_reasks_provider(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser

    files, b = materials(tmp_path, "2024-04-01")
    actor = Script(dict(b, issues=ISSUES), QUERIES)
    host = Workflow(None, actor, tmp_path / "host", files, {})
    inv = inventory(files)
    host.identify()
    host.index_documents(inv)
    for _ in range(2):
        with pytest.raises(WaitingForUser):
            asyncio.run(host.model.request("bind", "确认覆盖", inv))
        card = host.j.read("interaction")
        assert "late.csv" in card["problem"] and "旧设备" in card["problem"]
        assert "accept" not in card["choices"]
    assert len(actor.calls) == 2


def test_long_documents_retain_plain_text_answer_but_not_empty_options():
    from bonus_agent.calculation_row_rules import focused

    doc = "前言" * 3000 + "\n段2 值班如何折算？\n段3 请确认：\n段4 按0.65折算\n段5 ☐ 双倍"
    material = focused(dict(documents={"条款": doc}, scope={}, sheets={}))
    assert material["documents"]["条款"] == ["段2 值班如何折算？", "段4 按0.65折算"]


def test_never_lift_missing_decision_by_empty_or_narrowed_condition(tmp_path):
    files, b = materials(tmp_path)
    with pytest.raises(NeedEvidence, match="互相排斥"):
        check(files, b, dict(table="orders", where=[["agent", "present"], ["agent", "blank"]]))
    b["tables"]["orders"]["parts"][1]["end"] = 2
    with pytest.raises(NeedEvidence, match="完整原表"):
        check(files, b, AGE)


def test_secondary_objection_preserves_original_question(tmp_path):
    files, b = materials(tmp_path)
    with pytest.raises(NeedEvidence, match="没有说明实际负责人") as exc:
        run_binding(tmp_path, files, dict(b, issues=ISSUES), dict(question="原文没有说明实际负责人"))
    assert "缺安装日期" in str(exc.value)


def test_source_question_cannot_reopen_business_approval(tmp_path):
    files, b = materials(tmp_path)
    with pytest.raises(NeedEvidence, match="业务确认"):
        run_binding(tmp_path, files, dict(b, question="哪个部门承担？"))



def test_group_check_all_parts_including_nonblank_normal_flags(tmp_path):
    files, b = materials(tmp_path)
    q = dict(table="orders", where=[["n", "nonzero"], ["agent", "ne", "exclude"]], distinct=["owner"])
    assert check(files, b, q)["0"]["hits"] == 0
    with files[1].open("a", encoding="utf8") as f:
        f.write("A,202505,X,乙,2\n")
    assert check(files, b, q)["0"]["hits"] == 1
    with pytest.raises(NeedEvidence):
        check(files, b, dict(q, where=[["owner", "eq", "甲"]]))


def test_multiple_group_fields_have_separate_domains(tmp_path):
    from bonus_agent.calculation_materials import inspect_checks
    files, b = materials(tmp_path)
    b["checks"] = [dict(table="orders", group=["item"], values=["month", "owner"], reason="核查")]
    assert inspect_checks(files, inventory(files), b)[0]["hits"] == 0
    with files[1].open("a", encoding="utf8") as f:
        f.write("A,202505,X,乙,2\n")
    assert inspect_checks(files, inventory(files), b)[0]["hits"] == 1


def test_only_identical_reference_values_with_an_explicit_dependency(tmp_path):
    from bonus_agent.calculation_row_rules import reconcile_unique_inputs
    files, b = materials(tmp_path, extra="A,2025-05-01\n")
    draft = dict(metrics={
        "n": ["条数", "iff(is_missing(M.item),None,q('dates','count',match={'key':M.item}))", "来源"],
        "day": ["日期", "iff(not is_missing(M.n) and M.n == 1,q('dates','unique',F.first,match={'key':M.item}),None)", "来源"],
    })
    def run():
        return reconcile_unique_inputs(files, inventory(files), b, draft)
    assert run()[1] == []
    b["checks"] = [dict(table="dates", group=["key"], values=["first"], reason="日期唯一")]
    result, proofs = run()
    assert proofs[0]["groups"] == 2 and proofs[0]["rows"] == 3
    assert result["metrics"]["n"] == draft["metrics"]["n"]
    assert "duplicates='identical'" in result["metrics"]["day"][1]
    assert "duplicates" not in draft["metrics"]["day"][1]
    with files[2].open("a", encoding="utf8") as f:
        f.write("A,2024-05-01\n")
    with pytest.raises(NeedEvidence, match="同键"):
        run()



def test_response_format_from_the_same_document_only():
    from bonus_agent.calculation_inquiry import answer_context
    original = refs("答复方式：勾选或直接写明\n夜班算几小时？\n请确认：\n8小时\n其他：……")
    original["R6"] = dict(source="其他", row=1, text="填写说明：仅接受盖章")
    exchange = dict(source="问卷", context=["夜班算几小时？", "请确认："], answer="8小时")
    evidence, = answer_context(original, [exchange])
    assert evidence["instructions"] == {"R1":"答复方式：勾选或直接写明"}
    assert not answer_context(original, [dict(exchange, context=["日班算几小时？"])])
    assert not answer_context(original, [dict(exchange, source="其他")])


AGREE = dict(decision="agree",reason="核查项目和影响范围正确")
LATER = dict(action="defer",reason="安装人只改变归属，不改变项目总额",refs=["R1"])
CLEAR = dict(action="absent",reason="完整键匹配原始日期，无超期",refs=["R1"])


def setup_case(tmp_path, *responses, active=True):
    files,b = materials(tmp_path)
    actor = Script(*responses)
    actor.agent_led = active
    host = Workflow(None,actor,tmp_path / "host",files,{})
    spec = host.identify()
    async def scan():
        return dict(inventory(files),scope={},documents={"制度":"按工单核算团队金额。安装人信息仅用于后续个人归属。"})
    inv = asyncio.run(host.j.step("inventory", spec, scan))
    host.index_documents(inv)
    return host,actor,inv,b


def test_partial_legacy_migration_and_fresh_allocation_gate(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_research import settle, agenda
    from bonus_agent.calculation_feedback import describe
    from bonus_agent.calculation_inquiry import _summary
    host,actor,inv,b = setup_case(tmp_path,active=False)
    raw=dict(b,issues=[ISSUES[0],dict(detail="安装人身份在哪核查？")])
    actor.answers=iter([raw,dict(queries={"Q1":AGE,"Q2":None}),dict(queries={"Q2":None})])
    def execute():
        return asyncio.run(host.model.request("bind","原表",inv))
    with pytest.raises(WaitingForUser) as exc:
        execute()
    card=exc.value.card
    assert "Q2 查询修订后仍无法执行" in card["problem"]
    rid=next(p.stem[14:] for p in host.j.root.glob("inquiry-input-*.json") if "checkpoint" not in p.stem)
    # Older deployments archived the first format error before issuing this second card.
    from bonus_agent.calculation_run import fingerprint
    old={"issue_id":"b"*64}
    host.j.put("archived-"+old["issue_id"],old)
    host.j.put("source-query-replay",dict(request=rid,issue_id=old["issue_id"],
               plan=fingerprint(host.j.read("inquiry-"+rid+"-inquiry_checks"))))
    actor.agent_led=host.model.agent_led=True
    with pytest.raises(NeedEvidence):
        host.recheck_sources("wrong")
    host.recheck_sources(card["issue_id"])
    actor.answers=iter([CLEAR,AGREE,LATER,AGREE,dict(action="ask",reason="需要安装人的姓名")])
    assert execute()==b and execute()==b
    assert [node for node,_,_ in actor.calls[3:]]==["inquiry_decide","inquiry_assess"]*2
    assert actor.calls[3][1]["observations"][0]["scanned"]==2
    assert agenda(host.j)[rid]["Q2"]["action"]=="defer"
    with pytest.raises(NeedEvidence,match="安装人的姓名"):
        asyncio.run(settle(host.model,b,"new"))
    assert not host.j.has("local-confirmation") and not list(host.j.root.glob("reply-*.json"))
    content=host.j.read("investigations")
    content["findings"].clear()
    host.j.put("investigations",content)
    with pytest.raises(NeedEvidence,match="原件已变化"):
        agenda(host.j)


def test_research_can_change_method_without_changing_originals(tmp_path):
    from bonus_agent.calculation_research import research
    host,actor,inv,b = setup_case(tmp_path,
        dict(action="inspect",query={"table":"unknown"}),dict(action="inspect",query=AGE),
        CLEAR,dict(decision="investigate",reason="补核关联"),dict(action="inspect",query=dict(table="orders",lookup=LINK)),
        dict(CLEAR,reason="已核对唯一日期和月差"),AGREE)
    async def trial():
        return await research(host.model,actor.request,b,"basis",ISSUES[0],"trial")
    solved=asyncio.run(trial())
    assert len(solved["observations"])==2
    assert "未绑定" in actor.calls[1][1]["previous"][0]["error"]
    assert asyncio.run(trial())==solved and len(actor.calls)==7


def test_sibling_proof_preserved_when_a_business_answer_is_required(tmp_path):
    from bonus_agent.calculation_research import resolve_group
    host,actor,inv,b=setup_case(tmp_path,dict(action="ask",reason="分配表缺少工号"),CLEAR,AGREE)
    with pytest.raises(NeedEvidence,match="已保存 Q2") as exc:
        asyncio.run(resolve_group(host.model,actor.request,b,dict(Q1=ISSUES[1],Q2=ISSUES[0]),"trial",dict(Q2=AGE)))
    assert "缺少工号" in str(exc.value) and "旧设备如何处理" not in str(exc.value)
    assert not host.j.has("investigations")


@pytest.mark.parametrize("proposal", [CLEAR, LATER, dict(action="documented",refs=["R999"],reason="不存在")])
def test_no_auto_resolution_of_unproven_or_deferred_decisions(tmp_path,proposal):
    from bonus_agent.calculation_research import research
    host,actor,inv,b=setup_case(tmp_path,proposal,proposal)
    with pytest.raises(NeedEvidence,match="重复"):
        asyncio.run(research(host.model,actor.request,b,"allocation",ISSUES[0],"pending",EMPTY))
    assert len(actor.calls)==2 and all(not o["review"] for _,_,o in actor.calls)


def test_stage_fact_request_returns_to_same_compiler_with_separate_review(tmp_path):
    host,actor,inv,b=setup_case(tmp_path,dict(evidence_request=dict(reason="范围内是否存在过保工单？")),
        dict(action="inspect",query=AGE),CLEAR,AGREE,dict(metrics={},proof="本批未过保"))
    host.model.binding=b
    assert asyncio.run(host.model.request("line_grouping","核查",{},review=True))["proof"]=="本批未过保"
    assert [o["review"] for _,_,o in actor.calls]==[True,False,False,True,True]
    assert actor.calls[-1][1]["source_evidence"]["investigation"]["observations"][0]["scanned"]==2



def test_raw_report_retains_auditable_join_details(tmp_path):
    files,b=materials(tmp_path)
    report=check(files,b,AGE)["0"]
    assert [x["months"] for x in report["details"]]==[0,3]
    assert [x["value"] for x in report["details"]]==["2025-05-01","2025-02-28"]
    assert report["coverage"]["checked_dates"]==2 and report["coverage"]["unmatched"]==0
    files[2].write_text("id,first\nA,\n",encoding="utf8")
    report=check(files,b,AGE)["0"]
    assert report["coverage"]["empty"]==report["coverage"]["unmatched"]==1
    assert [x["status"] for x in report["details"]]==["blank","missing"] and report["hits"]==2


PY_JOIN="""first={d['key']:d['first'] for d in rows('dates')}
parsed=[]
for x in rows('orders','item','month','n'):
    if x['n']==0:
        continue
    start=first.get(x['item'])
    parsed.append(month_diff(x['month'],start) if start else None)
result={'hits':sum(x is None or x>3 for x in parsed),'months':parsed}
"""
PY_REVIEW="""orders=rows('orders')
index={}
for x in rows('dates'):
    index[x['key']]=x['first']
n=0
for x in orders:
    if x['n'] and (not index.get(x['item']) or month_diff(x['month'],index[x['item']])>3):
        n+=1
result={'hits':n,'records':len(orders),'unique':len(index)}
"""


def drive(host,actor,b,seed=None):
    from bonus_agent.calculation_research import research
    return asyncio.run(research(host.model,actor.request,b,"basis",ISSUES[0],"case",seed))


def test_both_parties_program_and_review_progress_not_steps(tmp_path):
    actions=[dict(action="python",code=f"result={{'count':sum(r['n'] for r in rows('orders','n'))*{i}}}")
             for i in range(1,8)]
    host,actor,inv,b=setup_case(tmp_path,*actions,dict(action="python",code=PY_JOIN),CLEAR,
        dict(action="python",code=PY_REVIEW), AGREE)
    proof=drive(host,actor,b)
    assert len(actor.calls)==11
    author,reviewer=proof["observations"][-2:]
    assert author["requested_by"]=="编制" and reviewer["requested_by"]=="独立审核"
    assert author["output"]==dict(hits=0,months=[0,3]) and reviewer["output"]==dict(hits=0,records=2,unique=2)
    assert len(reviewer["reads"][0]["sources"])==2 and reviewer["reads"][0]["count"]==2
    assert [x[2]["review"] for x in actor.calls[-3:]]==[False,True,True]
    assert actor.calls[-1][1]["observations"][-1]==reviewer
    assert drive(host,actor,b)==proof and len(actor.calls)==11


def test_conflicting_python_observation_blocks_release(tmp_path):
    probe=dict(action="python",code="result={'hits':sum(x['agent'] is None for x in rows('orders'))}")
    host,actor,inv,b=setup_case(tmp_path,probe,CLEAR,dict(action="ask",reason="证明不一致"))
    with pytest.raises(NeedEvidence,match="证明不一致"):
        drive(host,actor,b,AGE)
    assert "零命中" in actor.calls[-1][1]["previous"][-1]["error"]


def test_evidence_repeat_does_not_continue_charging(tmp_path):
    probe=dict(action="python",code=PY_JOIN)
    host,actor,inv,b=setup_case(tmp_path,probe,probe,probe)
    with pytest.raises(NeedEvidence,match="相同方案|重复问题"):
        drive(host,actor,b)
    assert len(actor.calls)==3


@pytest.mark.parametrize("code",[
    "import os", "result=open('example')", "result=rows.__globals__", "result=eval('1')",
    "rows('orders')[0]['n']=0", "rows('orders').append(0)", "result=(lambda:1)()",
    "a=[]\na.append(a)\nresult=a", "result=10**5000","while True: pass",
    "result=rows('not_bound')","result=rows('orders','invented')","result='s'*500000000",
    "result=Decimal('NaN')", "result=__import__('os')"])
def test_python_does_not_run_host_or_edit_data(tmp_path,code):
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_materials import source_reader
    files,b=materials(tmp_path)
    inv=inventory(files)
    read=source_reader(files,inv)
    with pytest.raises(NeedEvidence):
        Inspector(inv,b,read).run("result=rows('orders')\n"+code)
    assert Inspector(inv,b,read).run(PY_JOIN)["output"]["months"]==[0,3]


def test_python_preserves_tuple_keys_precision_and_limits(tmp_path):
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_materials import source_reader
    files,b=materials(tmp_path)
    inv=inventory(files)
    read=source_reader(files,inv)
    raw=Inspector(inv,b,read).run("result={'rows':{(d['item'],d['month']):d['n']*0.1234567890123456789 for d in rows('orders')}}")
    assert raw["output"]["rows"][0]==[["A","202505"],"0.2469135780246913578"]
    p=Inspector(inv,b,read)
    p.fuel=1
    with pytest.raises(NeedEvidence,match="资源"):
        p.run(PY_JOIN)


def test_supplement_continues_with_new_questions_on_same_caller(tmp_path):
    host,a,inv,b=setup_case(tmp_path,dict(evidence_request=dict(reason="核实期限")),
        dict(action="inspect",query=AGE),CLEAR,AGREE,dict(evidence_request=dict(reason="核实角色依据")),
        dict(action="documented",refs=["R1"],reason="制度已说明"),AGREE,dict(metrics={},proof="查完"))
    host.model.binding=b
    r=asyncio.run(host.model.request("line_grouping","核查",{},review=True))
    assert r["proof"]=="查完" and a.calls[-1][1]["earlier_evidence"][0]["request"]["reason"]=="核实期限"


def test_pages_of_complete_output_reassembled_without_clipping(tmp_path):
    from bonus_agent.calculation_run import fingerprint
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_materials import source_reader
    import json
    code="result={'hits':0,'data':[r['owner'] for r in rows('orders')],'label':'"+"团"*6950+"'}"
    host,a,inv,b=setup_case(tmp_path)
    expected=Inspector(inv,b,source_reader(host.model.original_files,inv)).run(code)
    ident=fingerprint(expected["digest"])
    a.answers=iter([dict(action="python",code=code),CLEAR,dict(action="page",payload_id=ident,page=2),AGREE])
    proof=drive(host,a,b,AGE)
    original=proof["observations"][1]
    assert original["hits"]==0
    assert json.loads(original["output"]["json_fragment"]+proof["observations"][2]["json_fragment"])==expected["output"]
    assert host.j.read("payload-"+ident)["content"]==expected["output"]



def test_verified_old_research_reopens_only_outstanding_evidence(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_feedback import describe
    from bonus_agent.calculation_run import fingerprint
    from bonus_agent.calculation_research import agenda
    host,a,inv,b=setup_case(tmp_path,active=False)
    raw=dict(b,issues=[dict(ISSUES[0],source="文件1"),ISSUES[1]])
    plan=dict(queries={"Q1":AGE,"Q2":None})
    a.answers=iter([raw,plan,dict(queries={"Q2":None})])
    def run():
        return asyncio.run(host.model.request("bind","原表",inv))
    with pytest.raises(WaitingForUser):
        run()
    j=host.j
    rid=next(p.stem[14:] for p in j.root.glob("inquiry-input-*.json") if "checkpoint" not in p.stem)
    (j.root/"interaction.json").replace(j.root/"archived-old.json")
    j.put("source-query-replay",dict(request=rid,plan=fingerprint(plan),issue_id="old",second_issue="second"))
    async def stored(name,data):
        async def produce():
            return data
        await j.step(name,{},produce)
    review=dict(decision="investigate",reason="缺少记录来源")
    for i,item in enumerate(raw["issues"],1):
        tag="research-"+fingerprint([[rid,"Q"+str(i)],"basis",b,item])
        asyncio.run(stored(tag+"-4-inquiry_assess",review if i==1 else AGREE))
        if i==2:
            asyncio.run(stored(tag+"-4-inquiry_decide",LATER))
            j.put(tag+"-finding",dict(issue=item,action=LATER["action"],review=AGREE["reason"],reason=LATER["reason"]))
    a.agent_led=host.model.agent_led=True
    with pytest.raises(WaitingForUser) as exc:
        host.model.dialogue.ask(describe("bind"),"已保存 Q2 的核查结果。\n文件1 旧设备如何处理？。现有证据仍不足以判断。缺少记录来源",subject=rid)
    host.recheck_sources(exc.value.card["issue_id"])
    a.answers=iter([CLEAR,AGREE])
    assert run()==b
    assert len(a.calls)==5
    assert a.calls[-2][1]["previous"][0]=={"previous_review":"缺少记录来源"}
    assert len(a.calls[-2][1]["observations"][0]["details"])==2
    assert agenda(j)[rid]["Q2"]["action"]=="defer"
    assert not j.has("local-confirmation") and not list(j.root.glob("reply-*.json"))


def test_followup_can_return_facts_to_caller_with_real_schedule(tmp_path):
    from bonus_agent.calculation_project import execution_evidence
    schedule=dict(method="progressive",negative="signed",steps=[["0","0.02",True],["25","0.03",False]])
    d=dict(metrics=dict(value=["金额","tier('rate',M.qty)"],net=["原值","M.value"]),
           net="net",amount="value",schedules={"rate":schedule})
    host,a,inv,b=setup_case(tmp_path,dict(evidence_request=dict(reason="核实费率、是否有反例")),
        dict(action="python",code="result=min(r['n'] for r in rows('orders'))"),
        dict(action="facts",reason="最小数量为1",refs=[]),dict(supported=True,proof="已核实",objections=[]))
    host.model.binding=b
    packet=execution_evidence(d)
    assert packet["definitions"]["round_delta"]["formula"]=="value - net"
    reply=asyncio.run(host.model.request("project_contract","复核",packet,review=True))
    assert reply["supported"]
    assert a.calls[1][1]["execution"]["schedules"]=={"rate":schedule}
    assert a.calls[-1][1]["source_evidence"]["investigation"]["action"]=="facts"
    assert a.calls[-1][2]["review"]
    assert not host.j.has("local-confirmation")


def test_local_index_lists_mutable_source_lists_not_mutable(tmp_path):
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_materials import source_reader
    files,b=materials(tmp_path)
    inv=inventory(files)
    read=source_reader(files,inv)
    local="""g={}
for r in rows('orders','item','n'):
    g.setdefault(r['item'],[0])[0]+=r['n']
result=g"""
    assert Inspector(inv,b,read).run(local)["output"]=={"A":["2"],"B":["1"]}
    with pytest.raises(NeedEvidence):
        Inspector(inv,b,read).run("data=rows('orders')\ndata[0]=None\nresult=data")



def test_revalidate_independent_custom_shape_without_more_api_calls(tmp_path,monkeypatch):
    from bonus_agent import calculation_research as rc
    from bonus_agent.calculation_dialog import WaitingForUser
    grouped="""s={}
for r in rows('orders'):
    k=((r['item'],r['month']),r['n'])
    s[k]=s.get(k,0)+1
"""+PY_REVIEW.replace("'hits':n","'异常数':n,'by_key':s")
    host,actor,inv,b=setup_case(tmp_path,dict(bypass=False))
    raw=dict(b,issues=[ISSUES[0],dict(detail="安装人身份在哪核查？")])
    actor.answers=iter([raw,dict(action="python",code=PY_JOIN),CLEAR,dict(action="python",code=grouped),
        AGREE,dict(AGREE,reason="组别与日期已全量核实"),LATER,AGREE])
    def run():
        return asyncio.run(host.model.request("bind","原表",inv))
    original=rc._require
    def legacy(test,message):
        if str(message).startswith("请独立查证相同"):
            raise NeedEvidence("请独立用 Python 复算原表命中数 hits 或直接查询原表。")
        return original(test,message)
    with monkeypatch.context() as m:
        m.setattr(rc,"_require",legacy)
        with pytest.raises(WaitingForUser) as wait:
            run()
    assert "已保存 Q2" in wait.value.card["problem"]
    host.recheck_sources(wait.value.card["issue_id"])
    assert run()==b
    assert len(actor.calls)==8
    items=next(iter(rc.agenda(host.j).values()))
    assert items["Q1"]["observations"][1]["output"]["异常数"]==0
    assert items["Q2"]["action"]=="defer" and not host.j.has("local-confirmation")


def test_unverified_answer_does_not_become_proof(tmp_path):
    host,actor,inv,b=setup_case(tmp_path,dict(action="python",code=PY_JOIN),CLEAR,
        AGREE,dict(action="ask",reason="未复算，待核实"))
    with pytest.raises(NeedEvidence,match="未复算"):
        drive(host,actor,b)
    assert not host.j.has("local-confirmation")



def test_conflict_follows_same_population_and_cannot_skip_true_hits(tmp_path):
    from bonus_agent.calculation_materials import inspect_checks, audit_population, group_conflict, pending_groups
    from bonus_agent.calculation_dialog import WaitingForUser
    host,actor,inv,b=setup_case(tmp_path)
    test=dict(table="orders",group=["month"],values=["owner","n"],reason="同组属性不一致")
    b=dict(b,checks=[test])
    reports=inspect_checks(host.files,inv,b)
    assert reports[0]["hits"]==2 and pending_groups(b,reports)==[test]
    inv0=inv["sheets"]["T1"]
    address=inv0["name"]+"/"+inv0["sheet"]+"!2"
    receipt=dict(result_id="r",checks=dict(excluded=1,population_rows=1))
    audit=audit_population(host.files,inv,b,b,reports,receipt,[address])
    assert audit["reports"][0]["hits"]==0 and audit["reports"][0]["eligible"]==1
    with pytest.raises(NeedEvidence,match="范围"):
        audit_population(host.files,inv,b,b,reports,receipt,["wrong"])
    with pytest.raises(NeedEvidence,match="仍有冲突"):
        audit_population(host.files,inv,b,b,reports,dict(receipt,checks=dict(excluded=0,population_rows=2)),[])
    for test2 in (dict(test,group=["$row"]),dict(test,table="dates")):
        assert not pending_groups(b,[dict(test=test2,hits=1)])
    host.j.put("bind-0",b)
    host.j.put("source-checks",reports)
    why=group_conflict(reports)
    stage="核算依据核对"
    with pytest.raises(WaitingForUser) as w:
        host.model.dialogue.ask(stage,why,subject=[stage,why])
    host.recheck_sources(w.value.card["issue_id"])
    assert host.j.has("population-recheck") and not host.j.has("local-confirmation")


@pytest.mark.parametrize("denominator,expected",[(None,1),(0,1),(50,2),(-50,-2)])
def test_guarded_ratio_does_not_mask_unrelated_failures(denominator,expected):
    from decimal import Decimal
    from bonus_agent.calculation_conditions import _interpreter
    from bonus_agent.calculation_expression import expression
    from bonus_core.engine.adaptive import Context, ProgramError
    engine=_interpreter("202702",["key"])
    expr=expression("iff(is_missing(M.d) or M.d==0,1,M.n/M.d)")
    ctx=Context(metrics={"n":Decimal("100"),"d":Decimal(denominator) if denominator is not None else None})
    for exact in (False,True):
        assert engine.eval(expr,ctx,exact=exact)==expected
        with pytest.raises(ProgramError):
            engine.eval(expression("M.n/0"),ctx,exact=exact)


@pytest.mark.parametrize("review",[True,False])
def test_same_requester_corrects_its_own_python_and_uses_original_scalar_formula(tmp_path,review):
    code=("n=sum(row['n'] for row in rows('orders','n'))\n"
          "result=[trial('unit_price',{'count':c,'total':n}) for c in [None,0,2,-2]]")
    host,a,inv,b=setup_case(tmp_path,
        dict(evidence_request=dict(reason="读取原表",code="result=rows('orders','unknown')")),
        dict(evidence_request=dict(reason="实际表达式怎样处理不同件数",code=code)),
        dict(metrics={},proof="实际读取两行，虚构对照不代表原表"))
    host.model.binding=b
    inv["scope"]["period"]="202505"
    metric="iff(is_missing(M.count) or M.count==0,None,M.total/M.count)"
    packet={"expressions":[["unit_price","单价",metric]]}
    answer=asyncio.run(host.model.request("line_grouping","检查计算",packet,review=review))
    assert answer["proof"].startswith("实际读取")
    assert [o["review"] for _,_,o in a.calls]==[review]*3
    assert "script_error" in a.calls[1][1]["source_evidence"]
    proof=a.calls[-1][1]["source_evidence"]["python"]
    assert proof["requested_by"]==("独立审核" if review else "编制")
    assert proof["reads"][0]["count"]==2
    assert [x["value"] for x in proof["output"]["result"]]==[None,None,"1.5","-1.5"]
    assert all(x["expression"]==metric for x in proof["output"]["simulations"])
    assert not host.j.has("local-confirmation")


def test_trial_keeps_errors_and_separates_keys_from_metrics(tmp_path):
    from bonus_agent.calculation_python import Inspector
    d={"metrics":{"x":["均价","iff(K.kind=='退货',-M.total/M.count,M.total/M.count)","出处"]}}
    def run(code):
        return Inspector({"scope":{"period":"202505"}}, {}, None, execution={"program":d}).run(code)
    report=run("result=[trial('x',{'total':7,'count':v},{'kind':'退货'}) for v in [0,2]]")
    assert not report["reads"]
    assert report["output"]["result"][0]["status"]=="error"
    assert report["output"]["result"][1]==dict(status="value",value="-3.5")
    with pytest.raises(NeedEvidence,match="实际公式"):
        run("result=trial('x',{'total':2})")
    with pytest.raises(NeedEvidence,match="实际提供"):
        run("result=trial('M.total+1',{})")
    with pytest.raises(NeedEvidence,match="跨表"):
        Inspector({}, {}, None,execution={"expressions":{"x":["工单数","q('orders','count')"]}}).run(
            "result=trial('x',{})")
    with pytest.raises(NeedEvidence,match="未提供实际表达式"):
        Inspector({}, {}, None).run("result=trial('x',{})")


def test_direct_pages_round_trip_only_inside_request(tmp_path):
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_materials import source_reader
    import json
    host,a,inv,b=setup_case(tmp_path)
    host.model.binding=b
    code="result=[rows('orders','n'),'"+'甲'*7600+"']"
    data=Inspector(inv,b,source_reader(host.model.original_files,inv)).run(code)
    req=dict(evidence_request=dict(reason="继续看完整记录",payload_id=data["digest"],page=2))
    a.answers=iter([dict(evidence_request=dict(reason="查看原表",code=code)),req,dict(metrics={},proof="有两行")])
    asyncio.run(host.model.request("line_grouping","查证",{},review=True))
    first=a.calls[-1][1]["earlier_evidence"][0]["python"]["output"]
    last=a.calls[-1][1]["source_evidence"]["fragment"]
    assert json.loads(first["json_fragment"]+last["json_fragment"])==data["output"]
    assert host.j.read("payload-"+data["digest"])["content"]==data["output"]
    a.answers=iter([req])
    from bonus_agent.calculation_dialog import WaitingForUser
    with pytest.raises(WaitingForUser) as exc:
        asyncio.run(host.model.request("line_grouping","下一题",{},review=True))
    assert "不属于本题" in exc.value.card["problem"]


def test_script_failure_never_counts_as_verified(tmp_path):
    host,a,inv,b=setup_case(tmp_path,dict(evidence_request=dict(reason="核对",code="result=0")),
                            dict(metrics={},proof="没问题"))
    host.model.binding=b
    from bonus_agent.calculation_dialog import WaitingForUser
    with pytest.raises(WaitingForUser) as exc:
        asyncio.run(host.model.request("line_grouping","核对",{},review=True))
    assert "不能据此通过" in exc.value.card["problem"]
    assert not host.j.has("local-confirmation")


def carried_probe(tmp_path, *, personnel=False):
    """A completed inquiry may legitimately be included in a later review."""
    from bonus_agent.calculation_research import paginate
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_materials import source_reader
    from bonus_agent.calculation_run import fingerprint
    from bonus_agent.calculation_workflow import Journal
    host,actor,inv,b=setup_case(tmp_path)
    host.model.binding=b
    j=host.j
    host.model.finding_source=j
    host.model.journal=Journal(tmp_path/"allocation")
    code="result={'items':rows('orders','n'),'comment':'"+"长"*7200+"'}"
    report=Inspector(inv,b,source_reader(host.model.original_files,inv)).run(code)
    ident=fingerprint(report["digest"])
    report["requested_by"]="编制"
    where=host.model.journal if personnel else j
    paginate(where,{},report,ident)
    check=dict(issue=ISSUES[0],citations={},observations=[report],action="documented")
    if personnel:
        host.model.settled={"item":check}
    else:
        host.model.findings=[check]
    return host,actor,where,report,ident


@pytest.mark.parametrize("personnel", [False,True])
def test_review_can_finish_paging_a_carried_check(tmp_path,personnel):
    import json
    host,actor,j,report,ident=carried_probe(tmp_path,personnel=personnel)
    verdict=dict(version="trial",verdict="revise",evidence=["时段","单价","工时"],issues=["尾页例外"])
    request=dict(evidence_request=dict(reason="查看原查证末尾",payload_id=ident,page=2))
    actor.answers=iter([request,verdict])
    def run():
        return asyncio.run(host.model.request("independent_allocation","复核",{"version":"trial"},review=True))
    assert run()==verdict
    page=actor.calls[-1][1]["source_evidence"]["fragment"]
    assert page["payload_id"]==ident and page["page"]==2
    assert json.loads(report["output"]["json_fragment"]+page["json_fragment"])==j.read("payload-"+ident)["content"]
    assert run()==verdict and len(actor.calls)==2
    assert not host.j.has("local-confirmation")


@pytest.mark.parametrize("damage",["missing","last_page","header","moved"])
def test_reject_broken_carried_page_before_another_model_call(tmp_path,damage):
    from bonus_agent.calculation_run import TechnicalStop
    host,actor,j,report,ident=carried_probe(tmp_path)
    label="payload-"+ident
    saved=j.read(label)
    if damage=="last_page":
        saved["content"]["comment"]=saved["content"]["comment"][:-1]+"改"
        j.put(label,saved)
    elif damage=="header":
        report["output"]["pages"]+=1
    else:
        if damage=="moved":
            host.model.journal.put(label,saved)
        (j.root/(label+".json")).unlink()
    actor.answers=iter([dict(evidence_request=dict(reason="看尾页",payload_id=ident,page=2))])
    with pytest.raises(TechnicalStop,match="查证分页"):
        asyncio.run(host.model.request("independent_basis","复核",{"version":"trial"},review=True))
    assert len(actor.calls)==1


def test_request_text_cannot_authorize_another_steps_pages(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,actor,j,report,ident=carried_probe(tmp_path)
    fake={"case_checks":host.model.findings}
    host.model.findings=[]
    actor.answers=iter([dict(evidence_request=dict(reason="看尾页",payload_id=ident,page=2))])
    with pytest.raises(WaitingForUser) as caught:
        asyncio.run(host.model.request("line_grouping","查证",fake))
    assert "不属于本题" in caught.value.card["problem"]
    assert len(actor.calls)==1


def test_review_must_not_treat_a_pending_python_request_as_agreement(tmp_path):
    host,a,inv,b=setup_case(tmp_path,CLEAR,dict(AGREE,action="python",code=PY_REVIEW),
                           dict(decision="ask",reason="本条还需要责任说明"))
    with pytest.raises(NeedEvidence,match="责任说明"):
        drive(host,a,b,AGE)
    assert "不能同时" in a.calls[-1][1]["previous"][-1]["error"]


def test_many_real_observations_and_replay_by_both_roles(tmp_path):
    def observations():
        return [dict(action="python",code=f"result=sum(r['n'] for r in rows('orders','n'))*{i}")
                for i in range(1,14)]
    host,a,_,b=setup_case(tmp_path,*observations(),CLEAR,*observations(),AGREE)
    proof=drive(host,a,b)
    assert [x["output"] for x in proof["observations"]]==list(map(str,range(3,40,3)))*2
    assert [x[2]["review"] for x in a.calls]==[False]*14+[True]*14
    assert drive(host,a,b)==proof and len(a.calls)==28


def test_all_agent_binding_issues_reach_independent_review(tmp_path):
    host,a,inv,b=setup_case(tmp_path)
    issues=[dict(detail=f"第{i}种设备是否超期？") for i in range(9)]
    a.answers=iter([dict(b,issues=issues)]+[dict(action="inspect",query=AGE),CLEAR,AGREE]*len(issues))
    assert asyncio.run(host.model.request("bind","原表",inv))==b
    assert [x[1]["question_under_review"] for x in a.calls if x[0]=="inquiry_assess"]==issues


def test_long_review_is_split_without_skipping_objections(monkeypatch):
    from bonus_agent import calculation_challenge
    from bonus_agent.calculation_attestation import verify_objections
    async def audit(model, inv, d, stage, issue, **options):
        return issue,options["position"]
    monkeypatch.setattr(calculation_challenge,"challenge",audit)
    a=Script()
    a.agent_led=True
    issues=[f"{i}. 核查第{i}组" for i in range(1,15)]
    for group in (issues,["\n".join(issues)]):
        result=asyncio.run(verify_objections(a,{},dict(result_id="r",bindings={}),{},"basis",
                                             dict(issues=group),None))
        assert result==[(issue,(i,len(issues))) for i,issue in enumerate(issues,1)]


def test_nested_check_can_reopen_and_verify_full_table_pages(tmp_path):
    import json
    from bonus_agent.calculation_research import paginate, research
    from bonus_agent.calculation_run import fingerprint
    host,a,_,b=setup_case(tmp_path)
    data=[dict(key=str(i),info="行"*100) for i in range(130)]
    original=dict(details=data,hits=0,scanned=130,eligible=130)
    ident=fingerprint(original)
    report=dict(original,query=AGE,requested_by="编制")
    paginate(host.j,{},report,ident)
    host.model.findings=[dict(issue=ISSUES[0],observations=[report])]
    execution=dict(case_checks=host.model.findings)
    assert report["details"]["pages"]==3
    a.answers=iter([dict(action="page",payload_id=ident,page=i) for i in (2,3)]
                   +[dict(action="facts",reason="看完末行",refs=["R1"])])
    async def check():
        return await research(host.model,a.request,b,"basis",ISSUES[1],"new",execution=execution)
    proof=asyncio.run(check())
    assert json.loads("".join(x["json_fragment"] for x in [report["details"],*proof["observations"]]))==data
    assert asyncio.run(check())==proof and len(a.calls)==3


FORM = """段1 答复方式：可勾选或直接填写文字。
段2 3. 跨季度加急工单应归属哪个月？
段3 | 样例工单 | 四月 |
段4 请确认：
段5 按实际签收月份
段6 另定说明：……
段7 4. 转岗人员如何分配？
段8 请确认：
段9 在此填写"""
ASK_FORM = dict(question="跨季度加急工单的归属月份没有打勾，请确认。")
SOLVE_FORM = dict(resolution=dict(ref="R5",quote="按实际签收月份",reason="原件允许文字答复，签收月只用于加急单。"),
                  response=dict(metrics={},proof="按签收月汇总"))


def form_case(tmp_path, *answers):
    host,a,inv,b=setup_case(tmp_path,*answers)
    inv=dict(inv,documents={"结算说明":FORM})
    host.j.put("inventory",inv)
    from bonus_agent.calculation_run import fingerprint
    meta=host.j.read("inventory-checkpoint")
    host.j.put("inventory-checkpoint",dict(meta,output=fingerprint(inv)))
    host.index_documents(inv)
    host.model.binding=b
    return host,a


FORM_DOUBT = dict(ask=True,ref="R5",quote="按实际签收月份",
                  reason="原答复没有区分分批签收。",missing="分两次签收的工单按哪次签收月份归属？")


def word_case(tmp_path,*responses,box=None):
    from docx import Document
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    word=tmp_path/"跨季工单说明.docx"
    document=Document()
    for n,line in enumerate(FORM.splitlines(),1):
        p=document.add_paragraph()
        text=line.split(" ",1)[1]
        if n==5 and box is not None:
            p._p.append(parse_xml(f'<w:sdt {nsdecls("w","w14")}><w:sdtPr><w14:checkbox>'
                f'<w14:checked w14:val="{box}"/></w14:checkbox></w:sdtPr>'
                '<w:sdtContent><w:r><w:t>☑</w:t></w:r></w:sdtContent></w:sdt>'))
        if n==6:
            p._p.append(parse_xml(f'<w:sdt {nsdecls("w")}><w:sdtPr><w:text/></w:sdtPr>'
                f'<w:sdtContent><w:r><w:t>{text}</w:t></w:r></w:sdtContent></w:sdt>'))
        else:
            p.add_run(text).bold=(n==5)
    document.save(word)
    actor=Script(*responses)
    actor.agent_led=True
    host=Workflow(None,actor,tmp_path/"journal",[word],{})
    spec=host.identify()
    async def scan():
        return dict(inventory([word]),scope={})
    host.index_documents(asyncio.run(host.j.step("inventory",spec,scan)))
    return host, actor, word


@pytest.mark.parametrize("review",[False,True])
def test_word_structure_at_recheck_and_followup_python(tmp_path,review):
    lookup=dict(evidence_request=dict(reason="答复与备选栏是否同属文本控件",
                code="result=[word(k)['controls'] for k in ['R5','R6']]"))
    host,a,_=word_case(tmp_path,ASK_FORM,lookup,SOLVE_FORM)
    def run():
        return asyncio.run(host.model.request("line_grouping","按工单汇总",{},review=review))
    assert run()==SOLVE_FORM["response"]
    layout=a.calls[1][1]["word_layout"]
    assert layout["R5"]["controls"]==[] and layout["R5"]["bold_runs"]==1
    assert layout["R6"]["controls"]==[dict(kind="text")]
    assert "R7" not in layout and "R1" in layout
    last=a.calls[2][1]["source_evidence"]["python"]
    assert last["output"]==[[],[dict(kind="text")]]
    assert [r["reference"] for r in last["reads"]]==["R5","R6"]
    assert all(r["view"]=="word" and r["sha256"]==host.j.read("originals")["sha256"]["跨季工单说明.docx"]
               for r in last["reads"])
    assert run()==SOLVE_FORM["response"] and len(a.calls)==3
    assert all(call[2]["review"]==review for call in a.calls)
    assert not host.j.has("interaction") and not list(host.j.root.glob("reply-*"))


@pytest.mark.parametrize("box,expected",[("1",True),("0",False),("weird",None)])
def test_word_structure_reads_control_not_glyph(tmp_path,box,expected):
    host,a,_=word_case(tmp_path,dict(evidence_request=dict(reason="读取控件",code="result=word('R5')")),
                      SOLVE_FORM["response"],box=box)
    asyncio.run(host.model.request("line_grouping","工单",{},review=True))
    result=a.calls[1][1]["source_evidence"]["python"]["output"]
    assert result["controls"]==[dict(kind="checkbox",checked=expected)]
    assert "☑" in result["text"]


def test_word_structure_immutable_and_rechecks_hash(tmp_path):
    from bonus_agent.calculation_python import Inspector
    host,_,path=word_case(tmp_path,box="1")
    def run(code):
        return Inspector(host.model.inventory,{},None,word=host.model.word).run(code)
    for code in ("result=word('../outside.docx')","result=word('R55')",
                 "x=word('R5'); x['controls'][0]['checked']=False; result=x"):
        with pytest.raises(NeedEvidence):
            run(code)
    assert run("result=word('R5')['controls'][0]['checked']")["output"] is True
    path.write_bytes(path.read_bytes()+b"modified")
    with pytest.raises(NeedEvidence,match="已变更"):
        run("result=word('R5')")


def test_word_structure_disagreement_does_not_resolve_question(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,a,_=word_case(tmp_path,ASK_FORM,dict(SOLVE_FORM,resolution=dict(
        SOLVE_FORM["resolution"],quote="☑按实际签收月份")),box="0")
    with pytest.raises(WaitingForUser) as stopped:
        asyncio.run(host.model.request("line_grouping","工单",{},review=True))
    assert len(a.calls)==1
    assert "控件" in stopped.value.card["message"] and not list(host.j.root.glob("reply-*"))


@pytest.mark.parametrize("change",["accepted","declined","tampered","followup","objection","changed_file","interrupted"])
def test_word_structure_only_by_explicit_request_once(tmp_path,monkeypatch,change):
    from bonus_agent import calculation_inquiry as inquiry
    from bonus_agent.calculation_dialog import WaitingForUser
    old=FORM_DOUBT if change=="objection" else dict(ask=True)
    new={"declined":FORM_DOUBT,"followup":dict(evidence_request=dict(
         reason="再查一次",code="result=word('R1')"))}.get(change,SOLVE_FORM)
    host,a,path=word_case(tmp_path,ASK_FORM,old,new)
    def run():
        return asyncio.run(host.model.request("line_grouping","工单",{},review=True))
    with monkeypatch.context() as m:
        m.setattr(inquiry,"FORM_CLARIFY",inquiry.LEGACY_ASK)
        m.setattr(host.model,"word",None)
        with pytest.raises(WaitingForUser) as stopped:
            run()
    card=stopped.value.card
    issue=card["issue_id"]
    host.recheck_sources(issue)
    with pytest.raises(WaitingForUser):
        run()
    assert len(a.calls)==2
    host.recheck_sources(issue,recheck_layout=True)
    saved=next(host.j.root.glob("form-evidence-*-checkpoint.json")).stem.removesuffix("-checkpoint")
    if change=="tampered":
        host.j.put(saved,dict(ask=False))
    if change=="interrupted":
        host.j.put(saved.replace("form-evidence-","form-layout-")+"-requested",dict(issue=issue))
    if change=="changed_file":
        path.write_bytes(path.read_bytes()+b"changed")
    if change=="accepted":
        assert run()==SOLVE_FORM["response"] and run()==SOLVE_FORM["response"]
        assert host.j.read("archived-"+issue)==card
        assert len(a.calls)==3 and a.calls[2][1]["previous_review"]==old
        assert a.calls[2][1]["word_layout"]["R5"]["document_checkboxes"]==0
    else:
        for _ in range(2):
            with pytest.raises(WaitingForUser):
                run()
        assert host.j.read("interaction")==card
        assert len(a.calls)==(3 if change in ("declined","followup") else 2)
    assert not host.j.has("reply-"+issue) and not host.j.has("local-confirmation")


@pytest.mark.parametrize("review", [False, True])
def test_form_doubt_shows_evidence_and_keeps_original_card(tmp_path,review):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,a=form_case(tmp_path,dict(ASK_FORM,impact="影响归属月份。",example="一笔工单在两个月签收。"),FORM_DOUBT)
    def run():
        with pytest.raises(WaitingForUser) as stop:
            asyncio.run(host.model.request("line_grouping","工单",{},review=review))
        return stop.value.card
    card=run()
    assert ASK_FORM["question"] in card["problem"]
    for part in ("结算说明","段5 按实际签收月份",FORM_DOUBT["reason"],FORM_DOUBT["missing"],
                 "影响归属月份。","一笔工单在两个月签收。"):
        assert part in card["message"]
    assert "accept" not in card["choices"]
    host.recheck_sources(card["issue_id"])
    assert run()==card and FORM_DOUBT["missing"] in host.model.form_status
    assert len(a.calls)==2 and not list(host.j.root.glob("reply-*"))
    assert not list(host.j.root.glob("form-evidence-*-verified.json"))


@pytest.mark.parametrize("patch",[dict(ref="R7"),dict(quote="按下单月份"),dict(missing=" "),
                                   dict(ask=1),dict(response=SOLVE_FORM["response"]),dict(reason=[]),
                                   dict(ref=["R5"]),dict(quote=None)])
def test_form_doubt_does_not_relay_unchecked_claims(tmp_path,patch):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,a=form_case(tmp_path,ASK_FORM,dict(FORM_DOUBT,**patch))
    with pytest.raises(WaitingForUser) as stop:
        asyncio.run(host.model.request("line_grouping","工单",{},review=True))
    card=stop.value.card
    assert "段5 按实际签收月份" in card["message"]
    assert "按下单月份" not in card["message"] and FORM_DOUBT["reason"] not in card["message"]
    assert "accept" not in card["choices"] and len(a.calls)==2


@pytest.mark.parametrize("tamper",[False,True])
def test_form_doubt_legacy_prompt_never_bills_again(tmp_path,monkeypatch,tamper):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent import calculation_inquiry as inquiry
    host,a=form_case(tmp_path,ASK_FORM,dict(ask=True))
    def run():
        with pytest.raises(WaitingForUser) as stop:
            asyncio.run(host.model.request("line_grouping","工单",{},review=True))
        return stop.value.card
    with monkeypatch.context() as m:
        m.setattr(inquiry,"FORM_CLARIFY",inquiry.LEGACY_ASK)
        card=run()
    if tamper:
        name=next(host.j.root.glob("form-evidence-*-checkpoint.json")).stem.removesuffix("-checkpoint")
        host.j.put(name,SOLVE_FORM)
    host.recheck_sources(card["issue_id"])
    assert run()==card and len(a.calls)==2
    assert ("未完成核对" if tamper else "没有记录具体疑点") in host.model.form_status
    assert not list(host.j.root.glob("candidate-response-*"))


@pytest.mark.parametrize("ids",[["P1"],["P1","P1"],["R5"]])
def test_delegated_repeat_read_not_a_failed_lookup(tmp_path,ids):
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="工单月份")),
                     dict(action="read",pages=ids),dict(action="ask",reason=ASK_FORM["question"]),SOLVE_FORM)
    assert asyncio.run(host.model.request("line_grouping","核对归属",{},review=True))==SOLVE_FORM["response"]
    assert not a.calls[2][1]["previous"]
    assert "R5" in a.calls[2][1]["page_refs"]["P1"] and "R5" in a.calls[2][1]["evidence"]
    assert len(a.calls)==4 and not host.j.has("interaction")


def test_mixed_seen_and_new_page_preserves_each_source():
    from bonus_agent.calculation_research import resolve_pages
    catalog={"P1":{"R1":{"source":"甲"}},"P2":{"R2":{"source":"乙"}}}
    assert resolve_pages(catalog,["P1","P2","R2"])==["P1","P2"]
    with pytest.raises(NeedEvidence,match="P404"):
        resolve_pages(catalog,["P1","P404"])
    with pytest.raises(NeedEvidence):
        resolve_pages(catalog,[])


def test_repeated_reads_cannot_loop_by_changing_reason(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="确认适用月份")),
                     dict(action="read",pages=["P1"],reason="第一次"),
                     dict(action="read",pages=["P1","P1"],reason="更换表达"))
    with pytest.raises(WaitingForUser) as stopped:
        asyncio.run(host.model.request("line_grouping","查证",{},review=True))
    assert "同一证据" in stopped.value.card["problem"]
    assert len(a.calls)==3


def rate_grid_case(tmp_path,*answers):
    from docx import Document
    word=tmp_path/"设备检修.docx"
    d=Document()
    d.add_paragraph("维修工单以季度结案量计奖")
    t=d.add_table(rows=4,cols=2)
    for i,pair in enumerate([("类别","单价"),("",""),("小修","8元"),("中修","16元")]):
        for c,text in zip(t.rows[i].cells,pair):
            c.text=text
    d.save(word)
    a=Script(*answers)
    a.agent_led=True
    host=Workflow(None,a,tmp_path/"journal",[word],{})
    spec=host.identify()
    async def scan():
        return dict(inventory([word]),scope={})
    host.index_documents(asyncio.run(host.j.step("inventory",spec,scan)))
    return host,a


def test_word_table_evidence_is_not_paragraph_control_proof(tmp_path):
    from bonus_agent.calculation_inquiry import _word_layout
    host,a=rate_grid_case(tmp_path)
    reader=host.model.word
    assert reader("R3")["kind"]=="table_separator"
    row=reader("R4")
    assert row["row"]==3 and row["cells"]==["小修","8元"] and row["headings"]==["类别","单价"]
    assert "小修" in row["text"] and reader("R5")["cells"]==["中修","16元"]
    assert _word_layout(host.model,dict(source=row["source"],passage={"R4":"小修"},instructions={}))=={}
    host.model.documents["R4"]["text"]="小修 80元"
    with pytest.raises(ValueError):
        reader("R4")


@pytest.mark.parametrize("change",["first","archived","tamper"])
def test_direct_failure_preceding_delegated_read_loop(tmp_path,change):
    from bonus_agent.calculation_dialog import WaitingForUser
    req=dict(evidence_request=dict(reason="查核单价",code="result=word('R4')"))
    retry=dict(evidence_request=dict(reason="按类别查核单价"))
    page=dict(action="read",pages=["P1"])
    reply=dict(metrics={},proof="已核对原表")
    host,a=rate_grid_case(tmp_path,req,retry,page,page,reply)
    orig=host.model.word
    def legacy(ref):
        raise ValueError(f"{ref} 不是可逐字核对的独立 Word 段落。请查阅对应原文或表格。")
    host.model.word=legacy
    def run():
        return asyncio.run(host.model.request("line_grouping","查证检修类别",{},review=True))
    with pytest.raises(WaitingForUser) as stopped:
        run()
    card=stopped.value.card
    assert "同一证据" in card["problem"] and len(a.calls)==4
    host.model.word=orig
    if change=="archived":
        path=next(host.j.root.glob("source-facts-*-observed.json"))
        host.j.capture(path.stem,dict(request=req["evidence_request"],python={}))
    if change=="tamper":
        name=next(host.j.root.glob("source-facts-*-decision.json")).stem
        host.j.put(name,dict(question="哪种单价？"))
    host.recheck_sources(card["issue_id"])
    if change=="tamper":
        with pytest.raises(WaitingForUser):
            run()
        assert len(a.calls)==4 and host.j.read("interaction")==card
        return
    assert run()==reply and len(a.calls)==5 and a.calls[-1][2]["review"]
    assert a.calls[-1][1]["source_evidence"]["python"]["output"]["cells"]==["小修","8元"]
    assert host.j.read("archived-"+card["issue_id"])==card and not host.j.has("local-confirmation")


@pytest.mark.parametrize("change",["fixed","unavailable","tamper","objection"])
def test_read_loop_after_table_error_replays_verified_probe_only(tmp_path,change):
    from bonus_agent.calculation_dialog import WaitingForUser
    req=dict(evidence_request=dict(reason="查检修类别的单价"))
    script=dict(action="python",code="result=word('R4')")
    page=dict(action="read",pages=["P1"])
    reply=dict(metrics={},proof="依据检修表小修单价8元")
    host,a=rate_grid_case(tmp_path,req,script,page,page,page,page,
                         dict(question="两类设备都要归在小修吗？") if change=="objection" else reply)
    orig=host.model.word
    def legacy(ref):
        raise ValueError(f"{ref} 不是可逐字核对的独立 Word 段落。请查阅对应原文或表格。")
    host.model.word=legacy
    def run():
        return asyncio.run(host.model.request("line_grouping","查证检修类别",{},review=True))
    with pytest.raises(WaitingForUser) as stopped:
        run()
    card=stopped.value.card
    assert "同一证据" in card["problem"] and len(a.calls)==4
    if change=="tamper":
        p=next(host.j.root.glob("inquiry-input-*-checkpoint.json"))
        host.j.put(p.stem,dict(host.j.read(p.stem),output="changed"))
        with pytest.raises(NeedEvidence):
            host.recheck_sources(card["issue_id"])
        assert len(a.calls)==4 and host.j.read("interaction")==card
        return
    host.recheck_sources(card["issue_id"])
    if change=="unavailable":
        with pytest.raises(WaitingForUser):
            run()
        assert host.j.read("interaction")==card and len(a.calls)==4
        return
    host.model.word=orig
    if change=="objection":
        with pytest.raises(WaitingForUser) as ask:
            run()
        assert "小修" in ask.value.card["problem"]
    else:
        assert run()==reply and run()==reply and not host.j.has("interaction")
    assert host.j.read("archived-"+card["issue_id"])==card
    assert not host.j.has("local-confirmation") and not list(host.j.root.glob("reply-*"))
    assert len(a.calls)==7 and a.calls[-1][2]["review"] is True
    facts=a.calls[-1][1]["source_evidence"]["investigation"]
    assert facts["action"]=="facts" and facts["observations"][0]["output"]["cells"]==["小修","8元"]
    assert "小修" in facts["citations"]["R4"]["text"]


@pytest.mark.parametrize("page",["P1","P404"])
def test_recover_legacy_page_rejection_only_after_resolving_original_ids(tmp_path,monkeypatch,page):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent import calculation_research as research
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="原件说明")),
                     dict(action="read",pages=[page]),dict(action="ask",reason=ASK_FORM["question"]),SOLVE_FORM)
    def run():
        return asyncio.run(host.model.request("line_grouping","查证",{},review=True))
    def old(*args):
        raise NeedEvidence("请选择尚未读取的材料页。")
    with monkeypatch.context() as m:
        m.setattr(research,"resolve_pages",old)
        m.setattr(research,"inquiry_question",lambda x:None)
        with pytest.raises(WaitingForUser) as stopped:
            run()
    card=stopped.value.card
    assert len(a.calls)==3 and card["problem"]==ASK_FORM["question"]
    host.recheck_sources(card["issue_id"])
    if page=="P1":
        assert run()==SOLVE_FORM["response"]
        assert len(a.calls)==4 and a.calls[-1][0]=="line_grouping"
        proof=a.calls[-1][1]["prior_checks"][0]["investigation_question"]
        assert "R5" in proof["page_refs"][page] and "R5" in proof["evidence"]
        assert not host.j.has("interaction")
    else:
        with pytest.raises(WaitingForUser):
            run()
        assert "P404" in host.model.form_status and len(a.calls)==3
        assert host.j.read("interaction")==card
    assert not list(host.j.root.glob("reply-*"))


@pytest.mark.parametrize("broken",["page","script"])
def test_invalid_page_or_unresolved_script_is_not_evidence(tmp_path,broken):
    from bonus_agent.calculation_dialog import WaitingForUser
    request=(dict(action="read",pages=["P1","P404"]) if broken=="page"
             else dict(action="python",code="result=rows('nonexistent')"))
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="确认适用月份")),request,
                     dict(action="read",pages=["P1"]),dict(action="ask",reason=ASK_FORM["question"]))
    with pytest.raises(WaitingForUser):
        asyncio.run(host.model.request("line_grouping","查证",{},review=True))
    assert len(a.calls)==4 and not list(host.j.root.glob("form-evidence*"))
    if broken=="page":
        assert "P404" in a.calls[2][1]["previous"][0]["error"]


@pytest.mark.parametrize("review", [False,True])
@pytest.mark.parametrize("question", [ASK_FORM,dict(action="ask",reason=ASK_FORM["question"])])
def test_delegated_filled_exchange_returns_to_original_caller(tmp_path,review,question):
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="工单月份按哪天算")),
                     dict(action="python",code=PY_JOIN),question,SOLVE_FORM)
    def run():
        return asyncio.run(host.model.request("line_grouping","核对归属",{},review=review))
    assert run()==SOLVE_FORM["response"]
    assert [c[0] for c in a.calls]==["line_grouping","inquiry_decide","inquiry_decide","line_grouping"]
    assert a.calls[-1][2]["review"]==review
    task=a.calls[-1][1]
    assert task["forms"][0]["answer_ref"]=="R5"
    trace=task["prior_checks"][0]["investigation_question"]
    assert trace["reply"]==question and trace["observations"][0]["output"]["hits"]==0
    assert not host.j.has("interaction") and not host.j.has("local-confirmation")
    assert run()==SOLVE_FORM["response"] and len(a.calls)==4


@pytest.mark.parametrize("reason",[
    dict(action="ask",reason="请问另一张表的说明在哪里？"),
    dict(action="ask",reason=ASK_FORM["question"],objections=["原件冲突"]),
    dict(action="ask",reason=ASK_FORM["question"],refusal=True),
    dict(action="ask",reason=ASK_FORM["question"],error="未读到原件"),
])
def test_delegated_refusals_and_unrelated_questions_not_resolved(tmp_path,reason):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="工单月份")),reason)
    with pytest.raises(WaitingForUser):
        asyncio.run(host.model.request("line_grouping","核对归属",{},review=True))
    assert len(a.calls)==2 and not list(host.j.root.glob("form-evidence*"))
    with pytest.raises(NeedEvidence):
        host.recheck_sources(host.j.read("interaction")["issue_id"])


@pytest.mark.parametrize("change", ["unchanged","stale","refused","wrong_source","missing_probe"])
def test_resume_old_delegated_question_from_exact_saved_probe(tmp_path,monkeypatch,change):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent import calculation_inquiry as inquiry
    answer=SOLVE_FORM
    if change=="refused":
        answer={"ask":True}
    elif change=="wrong_source":
        answer=dict(answer,resolution=dict(answer["resolution"],ref="R7"))
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="原件如何作答")),
                     dict(action="ask",reason=ASK_FORM["question"]),answer)
    def run():
        return asyncio.run(host.model.request("line_grouping","核对归属",{},review=True))
    with monkeypatch.context() as m:
        m.setattr(inquiry,"form_evidence",lambda *_:[])
        with pytest.raises(WaitingForUser) as stopped:
            run()
    card=stopped.value.card
    assert card["problem"]==ASK_FORM["question"]
    if change in ("stale","missing_probe"):
        probe=next(host.j.root.glob("probe-*-inquiry_decide.json"))
        if change=="stale":
            host.j.put(probe.stem,dict(action="ask",reason="新问题"))
        else:
            probe.rename(probe.with_suffix(".saved"))
        with pytest.raises(NeedEvidence):
            host.recheck_sources(card["issue_id"])
        assert host.j.read("interaction")==card and len(a.calls)==2
        return
    host.recheck_sources(card["issue_id"])
    if change=="unchanged":
        assert run()==SOLVE_FORM["response"]
        assert host.j.read("archived-"+card["issue_id"])==card and not host.j.has("interaction")
    else:
        for _ in range(2):
            with pytest.raises(WaitingForUser):
                run()
        assert host.j.read("interaction")==card
    assert [c[0] for c in a.calls]==["line_grouping","inquiry_decide","line_grouping"]
    assert not list(host.j.root.glob("reply-*")) and not host.j.has("local-confirmation")


@pytest.mark.parametrize("review",[False,True])
def test_written_answer_checked_after_python_without_user_decision(tmp_path,review):
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="计算日期",code=PY_JOIN)),ASK_FORM,SOLVE_FORM)
    def run():
        return asyncio.run(host.model.request("line_grouping","按工单汇总",{},review=review))
    assert run()==SOLVE_FORM["response"]
    assert len(a.calls)==3 and all(c[2]["review"]==review for c in a.calls)
    task=a.calls[-1][1]
    assert task["prior_checks"][0]["python"]["output"]["hits"]==0
    assert task["forms"][0]["instructions"]["R1"].startswith("段1")
    assert "R6" in task["forms"][0]["passage"] and "R7" not in task["forms"][0]["passage"]
    assert run()==SOLVE_FORM["response"] and len(a.calls)==3
    assert not host.j.has("interaction") and not host.j.has("local-confirmation")
    assert not list(host.j.root.glob("reply-*.json"))


@pytest.mark.parametrize("bad",[dict(ask=True),dict(resolution=SOLVE_FORM["resolution"]),
    dict(SOLVE_FORM,resolution=dict(SOLVE_FORM["resolution"],quote="按发货月")),
    dict(SOLVE_FORM,resolution=dict(SOLVE_FORM["resolution"],ref="R1")),
    dict(SOLVE_FORM,response=dict(SOLVE_FORM["response"],question="还有别的疑问")),
    dict(SOLVE_FORM,response=dict(SOLVE_FORM["response"],issues=["证据矛盾"])),
    dict(SOLVE_FORM,refusal="未解决"),dict(SOLVE_FORM,response={"proof":"遗漏字段"})])
def test_uncertain_recheck_keeps_original_question(tmp_path,bad):
    from bonus_agent.calculation_dialog import WaitingForUser
    host,a=form_case(tmp_path,ASK_FORM,bad)
    with pytest.raises(WaitingForUser) as e:
        asyncio.run(host.model.request("line_grouping","核实",{}))
    assert ASK_FORM["question"] in e.value.card["problem"] and len(a.calls)==2
    assert not list(host.j.root.glob("candidate-response-*"))


def test_ambiguous_or_unrelated_form_is_not_a_decision():
    from bonus_agent.calculation_inquiry import form_evidence
    ask=ASK_FORM["question"]
    assert form_evidence(refs(FORM),ask)
    assert not form_evidence(refs(FORM),"办理请假单需要哪个审批人？")
    for alt in ["☐ 按实际签收月份","待填写","……","按签收月份\n按发货月份"]:
        assert not form_evidence(refs(FORM.replace("按实际签收月份",alt)),ask)
    inv=dict(documents={"一":FORM,"二":FORM.replace("按实际签收月份","按下单月份")},scope={},sheets={})
    assert not form_evidence(evidence_index(inv),ask)


def test_old_question_recheck_only_reopens_same_task_and_keeps_python(tmp_path, monkeypatch):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent import calculation_inquiry as inquiry
    host,a=form_case(tmp_path,dict(evidence_request=dict(reason="核查",code=PY_JOIN)),ASK_FORM,SOLVE_FORM)
    def run(instruction="查证"):
        return asyncio.run(host.model.request("line_grouping",instruction,{},review=True))
    with monkeypatch.context() as m:
        m.setattr(inquiry,"form_evidence",lambda *_:[])
        with pytest.raises(WaitingForUser) as stopped:
            run()
    card=stopped.value.card
    with pytest.raises(NeedEvidence):
        host.recheck_sources("f"*64)
    host.recheck_sources(card["issue_id"])
    with pytest.raises(WaitingForUser):
        run("另外一个问题")
    assert host.j.read("interaction")==card and len(a.calls)==2
    assert run()==SOLVE_FORM["response"] and len(a.calls)==3
    assert host.j.read("archived-"+card["issue_id"])==card
    assert not host.j.has("interaction") and not host.j.has("reply-"+card["issue_id"])
    assert host.verify_sources()==host.j.read("originals")


@pytest.mark.parametrize("change",["direct","answered","already_computed","different_request","refused"])
def test_rescan_uses_original_card_and_never_creates_a_user_reply(tmp_path,monkeypatch,change):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent import calculation_inquiry as inquiry
    host,a=form_case(tmp_path,ASK_FORM,dict(ask=True) if change=="refused" else SOLVE_FORM)
    def run():
        return asyncio.run(host.model.request("line_grouping","查证",{},review=True))
    with monkeypatch.context() as m:
        m.setattr(inquiry,"form_evidence",lambda *_:[])
        with pytest.raises(WaitingForUser) as stopped:
            run()
    card=stopped.value.card
    ident=card["issue_id"]
    if change in {"answered","already_computed"}:
        if change=="answered":
            host.model.dialogue.answer(ident,"amend","用户补录")
        else:
            host.j.put("draft",{})
        with pytest.raises(NeedEvidence):
            host.recheck_sources(ident)
        assert len(a.calls)==1
        return
    host.recheck_sources(ident)
    if change=="different_request":
        with pytest.raises(WaitingForUser):
            asyncio.run(host.model.request("line_grouping","查证",{"extra":True},review=True))
        assert len(a.calls)==1
    elif change=="refused":
        for _ in range(2):
            with pytest.raises(WaitingForUser):
                run()
        assert len(a.calls)==2
    else:
        assert run()==SOLVE_FORM["response"] and len(a.calls)==2
        assert not host.j.has("interaction")
        return
    assert host.j.read("interaction")==card and not host.j.has("reply-"+ident)


@pytest.mark.parametrize("recovered",[True,False])
def test_form_review_preserves_failed_probes_but_requires_later_success(tmp_path,recovered):
    from bonus_agent.calculation_dialog import WaitingForUser
    broken=dict(evidence_request=dict(reason="检查归属",code="result=rows('nonexistent')"))
    good=dict(evidence_request=dict(reason="改用已绑定表",code=PY_JOIN))
    host,a=form_case(tmp_path,broken,*([good] if recovered else []),ASK_FORM,SOLVE_FORM)
    def run():
        return asyncio.run(host.model.request("line_grouping","核对归属",{},review=True))
    if recovered:
        assert run()==SOLVE_FORM["response"]
        trail=a.calls[-1][1]["prior_checks"]
        assert "script_error" in trail[0] and trail[1]["python"]["reads"]
    else:
        with pytest.raises(WaitingForUser):
            run()
        assert len(a.calls)==2 and "后续成功" in host.model.form_status
