import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.responses import JSONResponse, StreamingResponse

from bonus_agent.calculation_session import SessionStop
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
