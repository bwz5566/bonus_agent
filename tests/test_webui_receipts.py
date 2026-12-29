import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.responses import JSONResponse, StreamingResponse

from bonus_agent.calculation_session import ReplyFormatError, SessionStop
from bonus_agent.webui_host import Models, WebMeter
from bonus_agent.webui_receipts import events, token_receipt
from integrations.openwebui_bonus_pipe import WRITER, REVIEWER, handle


async def quiet(*a):
    pass


def adapter(meter, answer):
    async def complete(form):
        assert form["stream"] is True and form["stream_options"] == {"include_usage":True}
        assert form["model"] == REVIEWER
        assert form["response_format"]["json_schema"]["name"] == "project_contract"
        if isinstance(answer,Exception):
            raise answer
        return answer
    model = Models(meter,"a",complete,quiet,lambda **kw:None,WRITER,REVIEWER)
    return asyncio.run(model.request_once("project_contract","x",{},review=True))


def response():
    return dict(model=REVIEWER, id="a", choices=[dict(finish_reason="stop",message=dict(
        role="assistant",content='{"x":"核对"}'))],usage={"prompt_tokens":3,"completion_tokens":5,"total_tokens":8})


def stream():
    v = response()
    return "".join("data: "+json.dumps({"model":REVIEWER,"id":"a",**c},ensure_ascii=False)+"\r\n\r\n"
                   for c in (
                       {"choices":[{"delta":{"role":"assistant","content":'{"x":"核'}}]},
                       {"choices":[{"delta":{"content":'对"}'},"finish_reason":"stop"}]},
                       {"choices":[],"usage":v["usage"]},
                   ))+"data: [DONE]\n\n"


def replies():
    d = response()
    r = {"model":REVIEWER,"status":"completed","output":[{"type":"message","role":"assistant","content":[
        {"type":"output_text","text":d["choices"][0]["message"]["content"]}]}],
        "usage":{"input_tokens":3,"output_tokens":5}}
    yield JSONResponse(d)
    yield SimpleNamespace(model_dump=lambda:d)
    yield r
    yield 'event: response.completed\ndata: '+json.dumps({"type":"response.completed","response":r})+'\n\n'
    yield stream()
    yield StreamingResponse(iter(bytes([x]) for x in stream().encode()))


def test_provider_envelopes(tmp_path):
    meter = WebMeter(tmp_path/"m", 999999)
    for n, value in enumerate(replies(),1):
        assert adapter(meter,value)=={"x":"核对"}
        assert meter.summary()=={"used":n*8,"calls":n,"reserved":0}


def phase_message(phase, value='{"ok":true}', **kwargs):
    return dict(type="message", role="assistant", phase=phase,
                content=[{"type":"output_text", "text":value}], **kwargs)


def phases(*items):
    return dict(model=REVIEWER, status="completed", output=list(items),
                usage={"input_tokens":3,"output_tokens":5})


@pytest.mark.parametrize("sse", [False, True])
def test_only_explicit_final_after_progress_is_a_decision(tmp_path, sse):
    r=phases({"type":"reasoning"}, phase_message("commentary"),
             phase_message("commentary","draft"), {"type":"reasoning"},
             phase_message("final_answer",'{"ok":false}',status="completed"))
    value='data: '+json.dumps(dict(type="response.completed",response=r))+'\n\n' if sse else r
    meter=WebMeter(tmp_path/"m",999999)
    assert adapter(meter,value)=={"ok":False}
    assert meter.summary()=={"used":8,"calls":1,"reserved":0}


@pytest.mark.parametrize("items,why",[
    ([phase_message("final_answer")]*2,"2 份终稿"),
    ([phase_message(None)]*2,"标记"),
    ([phase_message("commentary"),phase_message(None)],"标记"),
    ([phase_message("final_answer"),phase_message("commentary")],"之后"),
    ([phase_message("draft")],"标记"),
    ([dict(phase_message("final_answer"),role="user")],"身份"),
    ([phase_message("final_answer",status="incomplete")],"未完成"),
    ([dict(phase_message("commentary"),content=[{"type":"refusal"}]),phase_message("final_answer")],"拒绝"),
    ([phase_message("commentary",tool_calls=[{}]),phase_message("final_answer")],"工具"),
])
def test_no_arbitrary_selection_or_silent_approval(tmp_path,items,why):
    meter=WebMeter(tmp_path/"m",999999)
    with pytest.raises(SessionStop,match=why):
        adapter(meter,phases(*items))
    assert meter.summary()=={"used":8,"calls":1,"reserved":0}


@pytest.mark.parametrize("items,kind", [
    ([], "no_message"), ([{"type":"reasoning"}], "no_message"),
    ([phase_message("commentary")], "progress_only")
])
def test_no_final_is_a_missing_reply_not_a_decision(tmp_path,items,kind):
    meter=WebMeter(tmp_path/"m",999999)
    with pytest.raises(ReplyFormatError) as exc:
        adapter(meter,phases(*items))
    assert exc.value.kind==kind
    assert meter.summary()=={"used":8,"calls":1,"reserved":0}


@pytest.mark.parametrize("sse",[False,True])
def test_chat_cannot_promote_a_progress_message(tmp_path,sse):
    d=response()
    d["choices"][0]["message"]["phase"]="commentary"
    value=stream().replace('"role": "assistant"','"role":"assistant","phase":"commentary"') if sse else d
    meter=WebMeter(tmp_path/"m",999999)
    with pytest.raises(ReplyFormatError) as exc:
        adapter(meter,value)
    assert exc.value.kind=="progress_only"
    assert meter.summary()=={"used":8,"calls":1,"reserved":0}


@pytest.mark.parametrize("invalid", [
    {}, {"prompt_tokens":True,"completion_tokens":2}, {"input_tokens":3,"output_tokens":2,"total_tokens":6},
    {"prompt_tokens":3,"input_tokens":4,"completion_tokens":2}, {"input_tokens":3,"output_tokens":2,"estimated":True},
    {"total_tokens":7}, {"completion_tokens":0,"prompt_tokens":0},
])
def test_no_guessed_usage(invalid):
    with pytest.raises(SessionStop):
        token_receipt(invalid)


@pytest.mark.parametrize("invalid",[
    stream().split('data: ')[1], stream().split("data: ")[0], stream().replace('"id": "a"', '"id":"b"',1),
    stream().replace("data: [DONE]",'data: {"usage":{"input_tokens":3,"output_tokens":6}}'),
    stream().replace('"role": "assistant"','"role":"tool"'),
    stream().replace('"finish_reason": "stop"','"finish_reason": null')
])
def test_broken_stream_is_never_accepted(invalid):
    with pytest.raises(SessionStop):
        events(invalid)


@pytest.mark.parametrize("value,why",[
    (JSONResponse({"error":{"message":"hidden","param":"max_tokens","type":"invalid_request_error"}},status_code=400),"HTTP 400"),
    (TimeoutError("hidden"), "TimeoutError"),
    (dict(response(), usage=None), "用量"),
    (dict(response(), usage={}, choices=[{"message":{"content":'{"usage":{"input_tokens":3,"output_tokens":1}}'}}]),"用量")
])
def test_unknown_stops_without_masking_origin(tmp_path,value,why):
    meter = WebMeter(tmp_path/"m",999999)
    with pytest.raises(SessionStop,match=why) as e:
        adapter(meter,value)
    assert "hidden" not in str(e.value)
    assert meter.blocked() and meter.summary()["reserved"]>0
    with pytest.raises(SessionStop):
        adapter(meter,response())
    assert meter.summary()["calls"]==1


def test_explicit_hold_does_not_return_budget_or_change_billing(tmp_path):
    meter = WebMeter(tmp_path/"m",30000)
    with pytest.raises(SessionStop):
        adapter(meter,TimeoutError())
    original=meter.summary()
    reserved=original['reserved']
    for account,seq,amount,model in (("other",1,reserved,REVIEWER),("a",1,reserved+1,REVIEWER),
                                    ("a",2,reserved,REVIEWER),("a",1,reserved,WRITER)):
        with pytest.raises(SessionStop):
            meter.withhold(account,seq,amount,model)
    meter.withhold("a",1,reserved,REVIEWER)
    assert meter.summary()==original and not meter.blocked()
    with pytest.raises(SessionStop):
        meter.withhold("a",1,reserved,REVIEWER)
    with pytest.raises(SessionStop):
        meter.reserve("a","anything",WRITER,b'{"max_tokens":25000}')
    assert adapter(meter,response())=={"x":"核对"}
    with pytest.raises(SessionStop):
        adapter(meter,TimeoutError())
    assert meter.blocked()
    assert meter.summary()["reserved"]==2*reserved


def test_chat_cannot_release_a_different_runs_cost(tmp_path):
    meter=WebMeter(tmp_path/"budget.sqlite",3_000_000)
    with pytest.raises(SessionStop):
        adapter(meter,TimeoutError())
    n=meter.summary()["reserved"]
    def ask(case):
        return asyncio.run(handle(f"保留预留 1 {n} {REVIEWER}",tmp_path/case,tmp_path,None,[],None,None,None,quiet))
    with pytest.raises(SessionStop):
        ask("other")
    assert f"{3000000-n:,}" in ask("a")
    assert meter.summary()==dict(calls=1,used=0,reserved=n)


def test_scope_grant_is_bound_to_the_exact_campaign_and_never_adds_calls(tmp_path,monkeypatch):
    from integrations import openwebui_bonus_pipe as ui
    from tools.build_openwebui_pipe import build
    from types import ModuleType
    base=3000000
    m=WebMeter(tmp_path/"budget.sqlite",base)
    adapter(m,response())
    with pytest.raises(SessionStop):
        adapter(m,TimeoutError())
    original=m.summary()
    p,q="1"*64,"2"*64
    grant=dict(chat=ui.fingerprint("start"),package=p,previous=base,ceiling=base+100000,
               used=original["used"],reserved=original["reserved"],calls=original["calls"],next={p:1,q:2})
    monkeypatch.setattr(ui,"GRANT",grant)
    ui.Journal(tmp_path/"a").put("package",dict(sha256=p))
    def send(case="a",chat="start",limit=3100000):
        return asyncio.run(ui.handle(f"登记额度 {limit}",tmp_path/case,tmp_path,None,[],None,None,None,quiet,chat=chat))
    with pytest.raises(SessionStop):
        send()
    m.withhold("a",2,original["reserved"],REVIEWER)
    for kwargs in (dict(case="x"),dict(chat="elsewhere"),dict(limit=4100000)):
        with pytest.raises(SessionStop):
            send(**kwargs)
    for field in ("used","reserved","calls","previous","package"):
        with monkeypatch.context() as patch:
            patch.setattr(ui,"GRANT",dict(grant,**{field:"3"*64 if field=="package" else grant[field]+1}))
            with pytest.raises(SessionStop):
                send()
    assert "3,100,000" in send()
    with pytest.raises(SessionStop):
        send()
    current=ui.budget(tmp_path)
    assert current.summary()==original and current.ceiling("a")==3100000 and m.ceiling("a")==base
    assert current.ceiling("other")==base
    for case in ["b","b","c"]:
        current.campaign(grant,case,q)
    current.campaign(grant,"d",p)
    for case,package in [("e",q),("f",p),("g","3"*64),("a",q)]:
        with pytest.raises(SessionStop):
            current.campaign(grant,case,package)
    assert current.summary()==original
    fake=b'{"max_tokens":3000000}'
    with pytest.raises(SessionStop,match="本次需预留"):
        current.reserve("other","node",WRITER,fake)
    current.reserve("d","node",WRITER,fake)
    with pytest.raises(SessionStop):
        current.reserve("b","node",WRITER,fake)
    assert current.summary()["calls"]==original["calls"]+1
    mod=ModuleType("scope")
    exec(compile(build(grant=grant),"<package>","exec",dont_inherit=True),mod.__dict__)
    assert mod._agent_service().GRANT==grant
    with pytest.raises(ValueError):
        build(grant=dict(grant,next={p:True}))
