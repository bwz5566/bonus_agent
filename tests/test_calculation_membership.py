"""End-to-end checks for scoped evidence. Never contact a model or a remote MCP."""
import asyncio
from copy import deepcopy

import pytest

from bonus_agent.calculation_grain import guard_population
from bonus_agent.calculation_run import TechnicalStop, page_all
from tests.test_calculator_protocol import calc


def plan():
    return dict(period="202507", tables={"work":dict(
        rows=[dict(site="A",n=4,flag=""),dict(site="A",n=4,flag=""),
              dict(site="A",n=8,flag="hold"),dict(site="B",n=-1,flag=""),
              dict(site="C",n=7,flag="hold")],
        fields=dict(site="text",n="number",flag="text"))},
        population=dict(dataset="work",keys=["site"],where={"op":"ne","args":[{"field":"flag"},"hold"]}),
        metrics={key:{"query":dict(dataset=ds,aggregate="sum",value={"field":"n"},match={},empty="zero",nulls="error")}
                 for key,ds in [("award","$project"),("pool","$population"),("raw","work")]},
        amount="award",digits=2)


def test_mcp_scope_is_read_only_and_matches_saved_membership(calc,tmp_path):
    p=plan()
    a=calc.call("bonus_check_claims",claims=[],view="population",plan=p)
    assert a.get("status")=="observed",a
    assert not list(tmp_path.rglob("results"))
    assert (a["input_rows"],a["included"],a["excluded"],a["groups"])==(5,3,2,2)
    assert a["status"]=="observed" and a["reviewed"] is False
    assert calc.call("bonus_check_claims",claims=[{"id":"bad"}],view="population",plan=p)["status"]=="invalid"
    receipt=calc.call("bonus_calculate",plan=p)
    rows=calc.call("bonus_read",result_id=receipt["result_id"],view="objects")["items"]
    assert rows[0]["metrics"]==dict(award="8",pool="7",raw="22")
    b=calc.call("bonus_check_claims",claims=[],view="population",result_id=receipt["result_id"])
    assert b==dict(a,result_id=receipt["result_id"])
    alt=deepcopy(p)
    alt["tables"]["work"]["rows"][1]["flag"]="hold"
    alt["tables"]["work"]["rows"][2]["flag"]=""
    c=calc.call("bonus_check_claims",claims=[],view="population",plan=alt)
    assert c["included"]==a["included"] and c["membership"]!=a["membership"]


def test_guard_proves_mandatory_not_incidental_expression():
    b=dict(primary="events",exclusions={"events":{"column":"status","value":"skip"}})
    bad=dict(where="F.status != 'skip' or F.n > 0")
    good=guard_population(b,bad)
    assert good!=bad
    assert guard_population(b,good)==good
    same=dict(where='F.n > 0 and F.status!="skip"')
    assert guard_population(b,same)==same


def test_changing_totals_during_pagination_must_stop():
    class Split:
        async def call(self, name, **kw):
            offset=kw["offset"]
            return dict(result_id="x",view="objects",items=[offset],count=3 if not offset else 2,
                        next_offset=None if offset else 1)
    with pytest.raises(TechnicalStop):
        asyncio.run(page_all(Split(),"x","objects"))



def test_compares_actual_rows_not_totals_and_rejects_tampering():
    from bonus_core.calculator.membership import Selection
    from bonus_agent.calculation_membership import VerifiedSelection,query_sources
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_run import NeedEvidence
    p=plan()
    sel=Selection(p,None)
    assert set(query_sources(p))=={"$project","$population","work"}
    with pytest.raises(TechnicalStop):
        VerifiedSelection(sel,p,dict(sel.proof,membership="e"*64))
    with pytest.raises(TechnicalStop):
        VerifiedSelection(sel,p,dict(sel.proof,excluded=3))
    v=VerifiedSelection(sel,p,sel.proof)
    r=Inspector({}, {}, None,selection=v).run(
        "result=[r['_loc'] for r in population('excluded','flag') if r['flag']=='hold']")
    assert r["output"]==["work!3","work!5"]
    assert r["reads"][0]["count"]==2
    with pytest.raises(NeedEvidence):
        Inspector({}, {}, None,selection=v).run("x=population('included'); x[0]['n']=0; result=x")
    ok=v.compare([dict(include="F.flag != 'hold'")])
    assert ok["status"]=="matched" and ok["reports"][0]["tested"]==5
    wrong=v.compare([dict(include="F.n != 4")])
    assert wrong["status"]=="different"
    assert wrong["reports"][0]["missing"]==wrong["reports"][0]["extra"]==2
    assert wrong["reports"][0]["example"]["source"]=="work!1"


def test_independent_scope_objection_checks_rows_before_decision(tmp_path):
    from bonus_core.calculator.membership import Selection
    from bonus_agent.calculation_membership import VerifiedSelection
    from bonus_agent.calculation_challenge import challenge
    from bonus_agent.calculation_workflow import Workflow
    from tests.test_calculation_interaction import Actor
    p=plan()
    sel=Selection(p,None)
    policy="冻结工单先剔除，剩余按站点计算"
    raw={"scope":{"period":"202507"},"documents":{"rules.txt":policy},"sheets":{}}
    actor=Actor(
        {"question":"请提供系统实际入选和排除的工单行号"},
        {"evidence_request":{"reason":"核对冻结记录","code":"result=[r['_loc'] for r in population('excluded')]"}},
        {"question":"保留的工单共有几行？"},
        {"evidence_request":{"reason":"核对剩余记录","code":"result=len(population('included'))"}},
        dict(view="population",reason="查冻结行",tests=[dict(ref="R1",quote="冻结工单先剔除",include="F.flag != 'hold'")]),
        dict(action="保留现有算式",evidence="实查五行，冻结两行确实已剔除",quote="冻结工单先剔除"))
    actor.agent_led=True
    h=Workflow(object(),actor,tmp_path/"run",[__file__],raw["scope"])
    h.identify()
    h.index_documents(raw)
    h.model.selection=VerifiedSelection(sel,p,sel.proof)
    draft=dict(metrics=dict(a=["奖","q('$project','sum',F.n)","工单"]),where="F.flag != 'hold'")
    r=asyncio.run(challenge(h.model,raw,draft,"basis","冻结工单是否仍进入合计？",
                            bindings={},position=(1,1),plan=p))
    assert r["observations"][0]["tested"]==5
    assert actor.calls[0][1]["contract"]["where"]==draft["where"]
    assert actor.calls[2][1]["source_evidence"]["python"]["output"]==["work!3","work!5"]
    assert actor.calls[3][1]["task"]["source_evidence"]["python"]["output"]==["work!3","work!5"]
    assert actor.calls[4][1]["source_evidence"]["python"]["output"]==3
    assert actor.calls[4][1]["earlier_evidence"][0]["python"]["output"]==["work!3","work!5"]
    assert not h.j.has("interaction") and not h.j.has("local-confirmation")


def test_business_question_is_not_answered_by_scope_check(tmp_path):
    from bonus_core.calculator.membership import Selection
    from bonus_agent.calculation_membership import VerifiedSelection
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_workflow import Workflow
    from tests.test_calculation_interaction import Actor
    p=plan()
    a=Actor({"question":"两份制度规定的奖金比例冲突，以哪个为准？"},{"ask":True})
    a.agent_led=True
    h=Workflow(None,a,tmp_path/"j",[__file__],{})
    h.identify()
    h.index_documents(dict(scope={},sheets={},documents={"rules":"按现行制度核算"}))
    s=Selection(p,None)
    h.model.selection=VerifiedSelection(s,p,s.proof)
    with pytest.raises(WaitingForUser) as pending:
        asyncio.run(h.model.request("review_probe","复核",dict(objection="分成比例"),review=True))
    assert "比例冲突" in pending.value.card["problem"] and len(a.calls)==2


def test_old_technical_issue_is_archived_without_deciding_or_changing_inputs(tmp_path):
    from bonus_agent.calculation_cli import conversation
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_run import NeedEvidence
    from types import SimpleNamespace
    args=(None,SimpleNamespace(agent_led=True,verify_membership=True),tmp_path/"run",[__file__],{},[])
    host=conversation(*args)
    spec=host.identify()
    j=host.j
    async def freeze():
        return {}
    for name in ("sources","inventory"):
        asyncio.run(j.step(name,spec,freeze))
    j.put("project_sources",{})
    j.put("applicability",{})
    with pytest.raises(WaitingForUser) as old:
        host.model.dialogue.ask("核实审核意见","无法确认先后次序",subject="scope",details=dict(original="是否先筛选？"))
    ident=old.value.card["issue_id"]
    with pytest.raises(NeedEvidence):
        conversation(*args,recheck=ident)
    j.put("challenge-"+"b"*64+"-notice",dict(issue="是否先筛选？",subject="b"*64))
    new=conversation(*args,recheck=ident)
    assert new.j.read("scope-recheck")["original"]=="是否先筛选？"
    assert new.j.has("archived-"+ident) and not new.j.has("reply-"+ident)
    assert new.identify()==spec and not new.j.has("local-confirmation")
    with pytest.raises(NeedEvidence):
        conversation(*args,recheck=ident)


def test_investigate_header_and_partial_rows_without_mislabeling_them_as_full_sheet(tmp_path):
    from bonus_agent.calculation_python import Inspector
    from bonus_agent.calculation_inquiry import _records
    from bonus_agent.calculation_run import NeedEvidence
    inv={"sheets":{"S":{"name":"foo.csv","sheet":"CSV"}}}
    b={"tables":{"log":{"source":"S","fields":{"sign":[1,"text"]},"header":2,"start":3,"end":4}}}
    read=lambda _: [["notes"],["sign"],[" A "],["B"],["not in range"]]
    out=Inspector(inv,b,read).run("result=[x['sign'] for x in rows('log','sign')]")
    assert out["output"]==[" A ","B"]
    with pytest.raises(NeedEvidence):
        list(_records(read,inv,b,"log",["sign"]))
