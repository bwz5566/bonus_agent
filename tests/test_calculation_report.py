"""Regression tests for read-only report evidence and scoped personnel amendments."""
import asyncio
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from bonus_agent.calculation_cli import conversation
from bonus_agent.calculation_contracts import InvalidReply, validate
from bonus_agent.calculation_dialog import WaitingForUser
from bonus_agent.calculation_display import render
from bonus_agent.calculation_inquiry import clarify_report
from bonus_agent.calculation_python import Inspector
from bonus_agent.calculation_report import Evidence, pending_inventory, read_people, check_display
from bonus_agent.calculation_run import NeedEvidence, TechnicalStop
from bonus_agent.calculation_workflow import Journal, Workflow, digest

RID="b"*64
VERSION="c"*64
PEOPLE=[dict(id="x",name="X",destination="person",raw="8",amount="8.00")]
ROWS=[dict(name="X",destination="person",raw="8")]
LABELS=["其他团队预留","轮岗暂挂"]


def workbook():
    w=Workbook()
    w.active.title="汇总"
    w.active["B4"]=RID
    p=w.create_sheet("人员汇总")
    p.append(["编号","姓名","类型","原值","金额"])
    p.append(["x","X","person",8,8])
    d=w.create_sheet("分配明细")
    d.append(["id"])
    d.append(["x"])
    out=BytesIO()
    w.save(out)
    return out.getvalue()


def receipt(data):
    return dict(result_id=RID,sha256=sha256(data).hexdigest(),display_only=LABELS,
                policy=dict(mode="declared"),categories=dict(declared=LABELS))


def test_period_readback_uses_own_headers_and_checks_each_month():
    from openpyxl import load_workbook
    from bonus_agent.calculation_run import TechnicalStop
    w=load_workbook(BytesIO(workbook()))
    sheet=w.create_sheet("核算汇总")
    sheet.append(["group"]*11)
    sheet.append(["姓名或去向","类型","202408","202410","全期原值","归属金额"])
    sheet.append(["X","个人",5,3,8,8])
    w["分配明细"].append(["y"])
    plan=dict(population=dict(dataset="logs",keys=["cycle"]),
              tables={"logs":{"fields":{"cycle":"month"}}})
    objects=[dict(key=k,key_values={"cycle":m}) for k,m in [("P","202408"),("Q","202410")]]
    records=[dict(ROWS[0],person_id="x",project=p,raw=a) for p,a in [("P","5"),("Q","3")]]
    def check():
        out=BytesIO()
        w.save(out)
        data=out.getvalue()
        trace=dict(receipt(data),display_only=[])
        return read_people(data,PEOPLE,records,trace,plan=plan,objects=objects)
    assert check()["months"]==["202408","202410"]
    sheet["C3"],sheet["D3"]=3,5
    with pytest.raises(TechnicalStop,match="202408"):
        check()
    sheet["C3"],sheet["D3"]=5,3
    sheet["F2"]="其他金额"
    with pytest.raises(TechnicalStop,match="表头"):
        check()


def test_no_rounding_does_not_invent_precision_for_display():
    from openpyxl import load_workbook
    data=render(workbook(),LABELS,1,1,None)
    sheet=load_workbook(BytesIO(data))["人员汇总"]
    assert sheet["E3"].value == "=D3" and sheet["E4"].value == "=D4"


def test_readonly_results_same_version_and_zero_projection():
    raw=workbook()
    assert render(raw,[],1,1,2)==raw
    data=render(raw,LABELS,1,1,2)
    trace=receipt(data)
    got=read_people(data,PEOPLE,ROWS,trace)
    assert (got["ledger_count"],got["display_count"])==(1,3)
    assert [x["name"] for x in got["rows"] if x["display_only"]]==LABELS
    work=Evidence(data,trace,[],ROWS,PEOPLE)
    code="result=[len(results('records')),cells('人员汇总','D3:E4')]"
    result=Inspector({}, {}, None,report=work).run(code)
    n,cells=result["output"]
    assert n==1 and len(cells)==4 and all(v["formula"] and not v["error"] for v in cells)
    assert all(r["sha256"]==trace["sha256"] for r in result["reads"])
    test=dict(cell="E4",sheet="人员汇总",expected="0.00")
    assert check_display(work,[test])["status"]=="matched"
    assert check_display(work,[dict(test,expected=1)])["status"]=="different"
    with pytest.raises(TechnicalStop):
        Evidence(raw,trace,[])
    with pytest.raises(TechnicalStop):
        Evidence(data,dict(trace,result_id=VERSION),[])
    with pytest.raises(NeedEvidence):
        Inspector({}, {}, None).run(code)
    with pytest.raises(TechnicalStop):
        read_people(data,[dict(PEOPLE[0],amount="7.99")],ROWS,trace)
    with pytest.raises(TechnicalStop):
        read_people(data,PEOPLE,ROWS,dict(trace,display_only=LABELS[::-1]))


def test_no_ledger_insertion_and_no_rounded_zero_assumption():
    role=dict(recipients=dict(kind="name",missing="pending",pending_label=LABELS[0]))
    other=dict(recipients=dict(kind="pending",label=LABELS[1]))
    roster=dict(roles={"warehouse":role,"backup":role,"QA":other})
    pending=dict(name=LABELS[1],destination="pending",raw="0.004",amount="0")
    res=pending_inventory([pending],[pending],roster)
    assert res["absent"]==[LABELS[0]] and res["declared"]==LABELS
    with pytest.raises(TechnicalStop):
        pending_inventory([], [pending],roster)
    with pytest.raises(TechnicalStop):
        pending_inventory([pending,pending],[pending],roster)


def test_declared_requires_verbatim_evidence():
    packet=dict(evidence={"R9":{"text":"报告所有去向分别列示"}})
    for reply in (dict(mode="declared"),dict(mode="declared",ref="R9",quote="不存在的要求"),
                  dict(mode="declared",ref=[],quote=7)):
        with pytest.raises(InvalidReply):
            validate("report_layout",reply,packet)
    for reply in (dict(mode="observed"),dict(mode="observed",ref="",quote=""),
                  dict(mode="declared",ref="R9",quote="所有去向分别列示")):
        validate("report_layout",reply,packet)


def case(tmp_path):
    f=tmp_path/"data.csv"
    f.write_text("quantity\n1\n")
    args=(None,SimpleNamespace(agent_led=True),tmp_path/"work",[f],dict(period="202408"),[])
    h=conversation(*args)
    p=Journal(h.j.root/"basis")
    p.put("basis",dict(result_id=VERSION))
    p.put("current",dict(bindings={}))
    wb=p.root/"preview.xlsx"
    wb.write_bytes(b"original")
    fact=dict(basis_id=VERSION,sha256=digest(wb))
    h.j.put("awaiting-confirmation",fact)
    h.j.put("local-confirmation",fact)
    p.put("verified",dict(result_id=VERSION,workbook_sha256=digest(wb),status="agent_reviewed"))
    return args,h,p


def ask(h,stage):
    with pytest.raises(WaitingForUser) as exc:
        h.model.dialogue.ask(stage,"review",subject="old",details=dict(original="check row"))
    return exc.value.card["issue_id"]


def test_only_explicit_personnel_answer_reuses_basis(tmp_path):
    args,h,p=case(tmp_path)
    key=ask(h,"人员分配独立复核")
    changed=conversation(*args,issue=key,choice="amend",note="按工号归属",allocation_only=True)
    assert changed.j.root==h.j.root and changed.distribution_root!=h.j.root
    assert "按工号归属" in changed.effective_scope["answer"] and "answer" not in changed.scope
    assert not changed.model.journal.has("local-confirmation")
    assert changed.distribution_root==conversation(*args).distribution_root
    (p.root/"preview.xlsx").write_bytes(b"changed")
    with pytest.raises(NeedEvidence):
        conversation(*args)


def test_scope_change_cannot_skip_basis(tmp_path):
    args,h,p=case(tmp_path)
    key=ask(h,"总额独立复核")
    with pytest.raises(NeedEvidence):
        conversation(*args,issue=key,choice="amend",note="扩大范围",allocation_only=True)
    fresh=conversation(*args,issue=key,choice="amend",note="扩大范围")
    assert fresh.j.root!=h.j.root and not fresh.j.has("local-confirmation")


def test_recheck_requires_current_card_and_unreleased_version(tmp_path):
    args,h,p=case(tmp_path)
    key=ask(h,"核实审核意见")
    t=Journal(p.root/"personnel")
    rec=t.put("distribution",dict(result_id=RID,basis_id=VERSION))
    t.put("independent-allocation-0",dict(verdict="revise",issues=["check row"],version=RID[:16]))
    async def emit():
        return rec
    asyncio.run(t.step("submitted",[VERSION,p.read("current"),"physical-dimensions-v2"],emit))
    w=t.root/"result.xlsx"
    w.write_bytes(workbook())
    t.put("export",dict(result_id=RID,sha256=digest(w)))
    with pytest.raises(NeedEvidence):
        conversation(*args,report_recheck="a"*64)
    fresh=conversation(*args,report_recheck=key)
    assert fresh.j.has("archived-"+key) and not fresh.j.has("reply-"+key)
    assert t.has("report-recheck") and not t.has("verified") and not fresh.j.has("delivery")
    with pytest.raises(NeedEvidence):
        conversation(*args,report_recheck=key)


def test_clarify_never_treats_unverified_answer_as_release(tmp_path):
    args,h,p=case(tmp_path)
    raw=workbook()
    h.model.report=Evidence(raw,receipt(raw),[],ROWS,PEOPLE)
    h.model.inventory={"scope":{}}
    async def try_pass(*a,**kw):
        return dict(verdict="pass")
    question={"question":"实际列示在哪里"}
    assert asyncio.run(clarify_report(h.model,try_pass,"review_probe",{},question,"id",{}))==question
    from bonus_agent.calculation_run import TechnicalStop
    async def unable(*a,**kw):
        return {"technical":"未收到该版本的报表凭证"}
    with pytest.raises(TechnicalStop,match="报表凭证"):
        asyncio.run(clarify_report(h.model,unable,"review_probe",{},question,"id2",{}))
