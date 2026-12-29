"""A natural request with several originals, no case manifest or legacy ledger."""
import asyncio
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from bonus_agent.calculation_run import NeedEvidence, fingerprint
from bonus_agent.calculation_session import SessionStop
from integrations import openwebui_bonus_pipe as ui


def originals():
    return [("工单.csv", "日期,工单,件数\n2031-05-03,N,15\n".encode()),
            ("制度.md", "2031年修理补贴。每件2元，重复返工由车间确认。".encode())]


def test_revise_only_reviewed_unapproved_version(tmp_path,monkeypatch):
    import hashlib
    from bonus_agent.calculation_cli import conversation
    file=tmp_path/"jobs.csv"
    file.write_bytes(originals()[0][1])
    args=(None,SimpleNamespace(),tmp_path/"work",[file],{"answer":"只算检修奖"},[])
    h=conversation(*args)
    rid="a"*64
    note="每行每项先四舍五入到分，再汇总。"
    parsed,approve=ui.action(f"修订总额 {rid} {note}")
    assert parsed==dict(basis_revision=(rid,note)) and approve is None
    with pytest.raises(NeedEvidence):
        ui.amend_reviewed_basis(h,rid,note)
    t=ui.Journal(h.j.root/"basis")
    data=b"immutable"
    (t.root/"preview.xlsx").write_bytes(data)
    sha=hashlib.sha256(data).hexdigest()
    t.put("verified",dict(status="agent_reviewed",stage="basis",result_id=rid,workbook_sha256=sha,evidence=["a","b","c"]))
    t.put("basis",dict(result_id=rid,period="2031Q2",total="1.01",checks=dict(projects=2)))
    prior=h.j.put("awaiting-confirmation",dict(status="awaiting_confirmation",basis_id=rid,sha256=sha))
    monkeypatch.setattr(h,"recall",lambda:None)
    with pytest.raises(NeedEvidence):
        ui.amend_reviewed_basis(h,"b"*64,note)
    ui.amend_reviewed_basis(h,rid,note)
    new=conversation(*args)
    assert new.scope["answer"].endswith(note) and not new.j.has("awaiting-confirmation")
    assert not new.j.has("local-confirmation") and h.j.read("awaiting-confirmation")==prior
    assert (t.root/"preview.xlsx").read_bytes()==data and conversation(*args).j.root==new.j.root
    with pytest.raises(NeedEvidence):
        ui.amend_reviewed_basis(new,rid,note)


def test_missing_rounding_is_raised_only_when_amounts_diverge(tmp_path):
    from bonus_agent.calculation_tariffs import verify_rounding
    from bonus_agent.calculation_dialog import WaitingForUser
    j=ui.Journal(tmp_path)
    m=SimpleNamespace(dialogue=ui.Dialogue(j,{}))
    cfg=j.put("classified",dict(base="amt",outputs=[{"name":"工时奖"}],rounding=dict(when="after_sum",digits=2)))
    draft=dict(metrics=dict(amt=["计奖"],rate_1=["系数"],pay_1=["工时奖"]))
    inv=dict(documents={},sheets={},scope={"answer":"计算检修奖"})
    rows=[dict(source=str(i),metrics={"计奖":"1","系数":"0.015","工时奖":"0.015"}) for i in (1,2)]
    verify_rounding(m,j,inv,draft,rows[:1])
    with pytest.raises(WaitingForUser) as pending:
        verify_rounding(m,j,inv,draft,rows)
    assert all(s in pending.value.card["problem"] for s in ("0.03","0.04"))
    assert j.read("rounding-impact")["changed"]
    other=ui.Journal(tmp_path/"new")
    other.put("classified",dict(cfg,rounding=dict(when="each",digits=2)))
    for row in rows:
        row["metrics"]["工时奖"]="0.02"
    inv["scope"]["answer"]="每行每项分别四舍五入到分，再汇总。"
    verify_rounding(SimpleNamespace(dialogue=ui.Dialogue(other,{})),other,inv,draft,rows)
    assert not other.has("interaction")


@pytest.mark.parametrize("reply", ["不影响核算", "图中文字 每个合格工单另奖一元"])
def test_picture_decision_is_owner_bound_and_reaches_scope(tmp_path,reply):
    import re
    import docx
    from PIL import Image
    from bonus_agent.calculation_workflow import Journal
    from bonus_agent.webui_intake import resolve_scope,receive
    photo=io.BytesIO()
    Image.new("RGB",(12,12),"red").save(photo,"PNG")
    doc=docx.Document()
    doc.add_paragraph("2031年5月维修奖")
    for _ in range(2):
        doc.add_picture(io.BytesIO(photo.getvalue()))
    raw=io.BytesIO()
    doc.save(raw)
    async def read(_):
        return "修理.docx",raw.getvalue()
    sent=[]
    async def send(data,sha,name):
        assert data==photo.getvalue() and name.endswith(".png")
        sent.append(sha)
        return "预览本图"
    class Agent:
        async def request(self,node,prompt,packet,**kw):
            assert packet["exchanges"][0]["answer"]==reply
            assert "2031年5月维修奖" in packet["documents"]["修理.docx"]
            return dict(action="calculate",period="2031-05",
                        evidence=[dict(source="修理.docx",quote="维修奖")])
    folder=tmp_path/"folder"
    state=Journal(tmp_path/"log")
    pkg=asyncio.run(receive([1],read,folder,"本月核算",ui.unpack))
    def step(text):
        return asyncio.run(resolve_scope(Agent(),state,folder,pkg,ui.action(text)[0],send=send))
    prompt=step("继续")
    assert "预览本图" in prompt and "2 处" in prompt and "修理.docx" in prompt
    assert prompt==step("继续") and len(sent)==1
    ident=re.search("补充 ([0-9a-f]{64})",prompt)[1]
    with pytest.raises(NeedEvidence):
        step("补充 "+"f"*64+" 不影响核算")
    assert step("采纳 "+ident)==prompt and step("补充 "+ident+" 不确定")==prompt
    result=step("补充 "+ident+" "+reply)
    assert result==step("继续") and result[2]==sent and reply in result[1]["answer"]


def raw(text, names=None):
    turn = dict(role="user", content=text, id="m", files=[dict(id=str(i),name=n) for i,n in
                enumerate(names or ("工单.csv","制度.md"))])
    return ui.current_turn({},dict(user_message=turn, chat_id="x", user_id="a"),[{"id":"old"}],"a","x")


def test_natural_start_excludes_history_and_decisions():
    for request in ("帮我算五月的修理补贴", "计算Q3总额", "How much is owed for these work orders?"):
        text,files=raw(request)
        assert text==request and [f["id"] for f in files]==["0","1"]
    for verb in ("确认总额 "+"1"*64,"补充 "+"a"*64+" 10元","采纳 "+"1"*64, "继续"):
        with pytest.raises(NeedEvidence):
            raw(verb)


def test_scoped_budget_is_durable_and_not_a_reset(tmp_path,monkeypatch):
    monkeypatch.setattr(ui,"CASE_BUDGET",dict(chat=fingerprint("chat"),tokens=50000))
    def meter(chat):
        return ui.budget(tmp_path,chat)
    m=meter("chat")
    seq=m.reserve("t","classify","fake",b'{"max_tokens":100}')
    m.finish(seq,dict(prompt_tokens=100,completion_tokens=25),"r",1)
    assert meter("chat").summary()["used"]==125
    assert meter("chat").ceiling("t")==50000
    assert meter("other").ceiling("t")==ui.LIMIT and not meter("other").summary()["used"]
    with pytest.raises(SessionStop):
        m.reserve("t","apply","fake",b'{"max_tokens":49000}')


def test_single_case_extension_keeps_original_ledger_and_excludes_other_cases(tmp_path,monkeypatch):
    from tools.build_openwebui_pipe import build
    chat="test-conversation"
    monkeypatch.setattr(ui,"CASE_BUDGET",dict(chat=fingerprint(chat),tokens=50000))
    pkg=fingerprint("case-input")
    meter=ui.budget(tmp_path,chat)
    rid=meter.reserve("trial","classify","fake",b'{"max_tokens":100}')
    meter.finish(rid,dict(prompt_tokens=21,completion_tokens=4),"ack",1)
    grant=dict(chat=fingerprint(chat),package=pkg,previous=50000,ceiling=75000,
               used=25,reserved=0,calls=1,next={})
    monkeypatch.setattr(ui,"GRANT",grant)
    assert ui.budget(tmp_path,chat).ceiling("trial")==50000
    root=tmp_path/"trial"
    ui.Journal(root).put("package",dict(sha256=pkg))
    def activate(c):
        return asyncio.run(ui.handle("登记额度 75000",root,tmp_path,None,[],None,None,None,None,chat=c))
    with pytest.raises(SessionStop):
        activate("other")
    assert "74,975" in activate(chat)
    assert ui.budget(tmp_path,chat).ceiling("trial")==75000
    assert ui.budget(tmp_path,chat).summary()["used"]==25
    assert ui.budget(tmp_path,"other").ceiling("trial")==ui.LIMIT
    with pytest.raises(SessionStop):
        activate(chat)
    for invalid in [dict(grant,chat=fingerprint("other")),dict(grant,next={pkg:1})]:
        with pytest.raises(ValueError):
            build(grant=invalid,case_chat=chat,case_tokens=50000)


def test_natural_ask_answer_resume_never_invents_decisions(tmp_path,monkeypatch):
    events=[]
    target=tmp_path/"chat"
    issued=dict(action="ask",question="工单.csv 第2行有15件，若全部为返工则金额不同。是否含返工？",
                evidence=[dict(source="制度.md",quote="重复返工由车间确认")])
    outcome=dict(action="calculate",period="2031-05",award="修理补贴",organization="",
                 evidence=[dict(source="制度.md",quote="2031年修理补贴")])
    async def complete(form):
        events.append(form)
        answer=issued if len(events)==1 else outcome
        return dict(model=form["model"],usage=dict(prompt_tokens=90,completion_tokens=18),
                    choices=[dict(message=dict(role="assistant",content=json.dumps(answer)),finish_reason="stop")])
    async def get(f):
        return originals()[int(f["id"])]
    async def quiet(*_): pass
    seen=[]
    class ReachedWorkflow(Exception): pass
    def end(client,session,root,files,scope,decorative,**kw):
        seen.append((scope,[f.name for f in files],kw))
        raise ReachedWorkflow()
    monkeypatch.setattr(ui,"conversation",end)
    def call(text,files=()):
        return asyncio.run(ui.handle(text,target,tmp_path,SimpleNamespace(),files,get,
                                     quiet,complete,quiet,chat="chat"))
    msg=call(*raw("算一下五月的修理补贴"))
    assert "返工" in msg and "等待" in msg
    import re
    ident=re.search("补充 ([0-9a-f]{64})",msg)[1]
    assert "返工" in call("继续") and len(events)==1
    with pytest.raises(NeedEvidence):
        call("补充 "+"f"*64+" 不含返工")
    with pytest.raises(ReachedWorkflow):
        call("补充 "+ident+" 本月工单均为新维修")
    assert len(events)==2 and "本月工单均为新维修" in events[-1]["messages"][1]["content"]
    data=json.loads(events[-1]["messages"][1]["content"].split("\n",1)[1])
    assert data["exchanges"][0]["source"]=="reply1" and "reply1" in data["source_ids"]
    scope,names,kw=seen[-1]
    assert names==["工单.csv","制度.md"] and not kw and scope["period"]=="2031-05"
    assert "本月工单均为新维修" in scope["answer"] and "算一下五月的修理补贴" in scope["answer"]
    assert "全部为返工" not in scope["answer"]
    with pytest.raises(ReachedWorkflow):
        call("继续")
    assert len(events)==2 and seen[0]==seen[1]
    (target/"input"/"制度.md").write_bytes(b"changed")
    with pytest.raises(NeedEvidence,match="变化|不一致"):
        call("继续")
    assert len(events)==2


@pytest.mark.parametrize("name",["archive.zip","../outside.csv","a\\pat.csv",".x.csv","b.py","nul.txt","rule.xlsm"])
def test_unsafe_names_cannot_cross_cases(name,tmp_path):
    from bonus_agent.webui_intake import receive
    async def read(_):
        return name, b"text"
    with pytest.raises(NeedEvidence):
        asyncio.run(receive([1],read,tmp_path/"input","帮我核对",ui.unpack))
    assert not (tmp_path/"input").exists()


def test_zip_without_manifest_and_multiple_originals_are_equivalent(tmp_path):
    from bonus_agent.webui_intake import receive
    buf=io.BytesIO()
    with ZipFile(buf,"w") as z:
        for n,v in originals():
            z.writestr(n,v)
    async def read(i):
        return originals()[i] if i<2 else ("工单.zip",buf.getvalue())
    def register(files,path):
        return asyncio.run(receive(files,read,tmp_path/path,"计算补贴",ui.unpack))
    assert register([0,1],"loose")==register([2],"archive")
    for files in ([0,0],[1,2]):
        with pytest.raises(NeedEvidence):
            register(files,"bad")


def test_file_identity_comes_from_authenticated_storage(monkeypatch,tmp_path):
    import sys
    from bonus_agent.webui_host import attachment
    file=tmp_path/"test"
    file.write_bytes(b"x")
    record=SimpleNamespace(id="my-id",filename="real.xlsx",user_id="me",path=str(file))
    async def lookup(key): return record
    monkeypatch.setitem(sys.modules,"open_webui.models.files",
                        SimpleNamespace(Files=SimpleNamespace(get_file_by_id=lookup)))
    monkeypatch.setitem(sys.modules,"open_webui.storage.provider",
                        SimpleNamespace(Storage=SimpleNamespace(get_file=lambda n:n)))
    def get(owner):
        return asyncio.run(attachment(dict(id="my-id",name="wrong.zip"),SimpleNamespace(id=owner)))
    assert get("me")==("real.xlsx",b"x")
    with pytest.raises(NeedEvidence):
        get("other")


def test_missing_or_unquoted_evidence_does_not_start_a_case():
    from bonus_agent.webui_intake import check_scope
    packet=dict(request="核算上半年",sheets={},exchanges=[],documents={"f":"2032维修奖"})
    base=dict(action="calculate",period="2032-01~2032-06",award="维修奖",evidence=[dict(source="f",quote="维修奖")])
    check_scope(base,packet)
    for delta in [dict(award="考核奖"),dict(period="2033Q2"),dict(evidence=[]),
                  dict(evidence=[dict(source="f",quote="不存在")]),dict(action="approve")]:
        with pytest.raises(ValueError):
            check_scope(dict(base,**delta),packet)


def test_source_identifiers_are_visible_and_profiles_are_not_evidence():
    from bonus_agent.webui_intake import check_scope
    packet=dict(request="核算上半年", sheets={"T9":dict(name="资料.csv",sheet="工单",
                columns=[[1,"入库日期",101,27,["2032-01-01"]]],sha256="invented")},
                exchanges=[dict(answer="不影响核算"),dict(question="多少件",answer="只算已签收")],
                documents={})
    def check(*items):
        check_scope(dict(action="ask",question="谁签收？",evidence=[dict(source=k,quote=v)
                    for k,v in items]),packet)
    check(("T9","入库日期"),("reply2","只算已签收"),("资料.csv","2032-01-01"))
    with pytest.raises(ValueError,match="第1条.*reply2.*第2条.*第3条"):
        check(("reply1","只算已签收"),("T9","invented"),("reply2","多少件"))


def test_built_integration_preserves_scope_and_isolation(tmp_path):
    from tools.build_openwebui_pipe import build
    from types import ModuleType
    bundle=ModuleType("fixture_direct")
    code=build(case_chat="original",case_tokens=100000)
    exec(compile(code,"fixture.py","exec",dont_inherit=True),bundle.__dict__)
    service=bundle._agent_service()
    assert service.budget(tmp_path,"original").ceiling("x")==100000
    assert service.budget(tmp_path,"foreign").ceiling("x")==service.LIMIT
    with pytest.raises(ValueError):
        build(case_chat="bad",case_tokens=-1)
    async def read(i):
        return originals()[i]
    async def end(*a): pass
    async def send(form):
        return dict(model=form["model"],usage=dict(prompt_tokens=33,completion_tokens=20),
                    choices=[dict(finish_reason="stop",message=dict(role="assistant",content=json.dumps(
                        dict(action="ask",question="是否有返工？",evidence=[dict(source="制度.md",quote="返工")]))))])
    def ask(text,files):
        return asyncio.run(service.handle(text,tmp_path/"chat",tmp_path,None,files,read,end,send,end,chat="original"))
    assert "返工" in ask("计算修理补贴",[0,1])
    assert "返工" in ask("进度",[])
    assert service.budget(tmp_path,"original").summary()["calls"]==1
