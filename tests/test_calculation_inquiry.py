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
