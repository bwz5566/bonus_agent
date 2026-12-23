"""Only confirmed scoped timeout or remote disconnect receives a reserved retry."""
from pathlib import Path
import json

import pytest

from bonus_agent import llm as llm_module
from bonus_agent.llm import LLMError, RunBudgetError, ScopedRequestDeadline, NODE_REQUEST_LIMITS
from bonus_agent.recovery import RunBudget
from tests.test_request_budget import model, transport, response


def timed_out():
    return ScopedRequestDeadline('节点模型请求超过 300 秒墙时上限；已调用传输，服务结果和用量尚未确认')


def test_web_and_cli_require_explicit_unknown_cost_retry(monkeypatch, tmp_path):
    import inspect
    from bonus_agent import cli, web
    from bonus_agent.web_runner import Runner
    captured = []
    monkeypatch.setattr(web, 'serve', lambda *a, **kw: captured.append(kw['auto_timeout_recovery']))
    for flags in ([], ['--no-timeout-recovery'], ['--timeout-recovery']):
        assert cli.main(['serve', '--data', str(tmp_path), *flags]) == 0
    assert captured == [False, False, True]
    for fn in (web.create_app, Runner):
        assert inspect.signature(fn).parameters['auto_timeout_recovery'].default is False


def test_cancel_before_recovery_preserves_original_unknown_usage(monkeypatch, tmp_path):
    client, llm, budget, deadlines, _ = configured(monkeypatch, tmp_path, [timed_out(), response()])
    budget.should_stop = lambda: bool(client.requests)
    with pytest.raises((LLMError, RunBudgetError)):
        ask(llm)
    s = budget.snapshot()
    assert len(client.requests) == 1 and s['unconfirmed_reserved_tokens'] > 0
    assert not s.get('inflight_reserved_tokens') and not s.get('timeout_recoveries')


def configured(monkeypatch,tmp_path,outcomes,*,enabled=True,tokens=100_000,seconds=2000,steps=10):
    client=transport(monkeypatch,outcomes);llm=model();ledger=tmp_path/'usage.json'
    budget=RunBudget.for_case(ledger,tmp_path,0,tokens,max_seconds=seconds)
    budget.auto_timeout_recovery=enabled;budget.bind(llm);budget.start_model_step_window(steps)
    deadlines=[];actual=llm_module._completion_with_deadline
    def careful(c,kw,limit):deadlines.append(limit);return actual(c,kw,limit)
    monkeypatch.setattr(llm_module,'_completion_with_deadline',careful)
    return client,llm,budget,deadlines,ledger


def ask(llm,text='actual same JSON packet'):
    token=NODE_REQUEST_LIMITS.set((300,1024))
    try:return llm.chat_json([{'role':'user','content':text}],max_tokens=100,think=True)
    finally:NODE_REQUEST_LIMITS.reset(token)


def test_timeout_recovery_keeps_unknown_charge_and_extends_one_actual_request(monkeypatch,tmp_path):
    client,llm,budget,deadlines,ledger=configured(monkeypatch,tmp_path,[timed_out(),response()])
    assert ask(llm)=={}
    assert len(client.requests)==2 and deadlines==[300,600]
    s=budget.snapshot();assert not budget.error and s['actual_used_tokens']==150 and s['unconfirmed_reserved_tokens']>0
    assert s['inflight_reserved_tokens']==0 and s['timeout_recoveries'][0]['preserved_unknown_tokens']==s['unconfirmed_reserved_tokens']
    assert len(llm.last_call['request_attempts'])==2 and budget.model_step_status()['used']==2
    assert json.loads(ledger.read_text('utf8'))['unconfirmed_reserved_tokens']==s['unconfirmed_reserved_tokens']


def test_repeated_timeout_does_not_keep_dispatching(monkeypatch,tmp_path):
    client,llm,budget,deadlines,_=configured(monkeypatch,tmp_path,[timed_out(),timed_out(),response()])
    with pytest.raises(LLMError):ask(llm)
    assert len(client.requests)==2 and deadlines==[300,600]
    s=budget.snapshot();assert budget.error and s['unconfirmed_reserved_tokens']>s['timeout_recoveries'][0]['preserved_unknown_tokens']
    with pytest.raises(RunBudgetError):ask(llm)
    assert len(client.requests)==2


@pytest.mark.parametrize('kwargs',[{'enabled':False},{'seconds':320},{'steps':1},{'tokens':200}])
def test_unsafe_or_not_authorized_timeout_cannot_send_again(monkeypatch,tmp_path,kwargs):
    client,llm,budget,deadlines,_=configured(monkeypatch,tmp_path,[timed_out(),response()],**kwargs)
    with pytest.raises((LLMError,RunBudgetError)):ask(llm)
    assert len(client.requests)<=1 and len(deadlines)<=1


def test_missing_usage_is_not_a_retryable_scoped_timeout(monkeypatch,tmp_path):
    client,llm,budget,_,_=configured(monkeypatch,tmp_path,[response(reported=False),response()])
    with pytest.raises(RunBudgetError):ask(llm)
    assert budget.error and len(client.requests)==1 and budget.snapshot()['unconfirmed_reserved_tokens']>0


def remote_disconnect(message='Server disconnected without sending a response.'):
    from openai import APIConnectionError
    import httpx
    err=APIConnectionError(request=httpx.Request('POST','https://example.invalid/v1/chat/completions'))
    err.__cause__=httpx.RemoteProtocolError(message)
    return err


TRUNCATED_BODY='peer closed connection without sending complete message body (incomplete chunked read)'


@pytest.mark.parametrize('message',['Server disconnected without sending a response.',TRUNCATED_BODY])
def test_actual_remote_disconnect_recovers_once_with_unknown_reserve_retained(monkeypatch,tmp_path,message):
    client,llm,budget,deadlines,ledger=configured(monkeypatch,tmp_path,[remote_disconnect(message),response()])
    assert ask(llm)=={}
    assert len(client.requests)==2 and deadlines==[300,300]
    s=budget.snapshot()
    assert not budget.error and s['actual_used_tokens']==150 and s['unconfirmed_reserved_tokens']>0
    assert llm.last_call['transport_recovery']['interruption_kind']=='remote_disconnect'
    assert s['timeout_recoveries'][0]['preserved_unknown_tokens']==s['unconfirmed_reserved_tokens']
    assert len(llm.last_call['request_attempts'])==2 and budget.model_step_status()['used']==2
    assert json.loads(ledger.read_text('utf8'))['unconfirmed_reserved_tokens']==s['unconfirmed_reserved_tokens']


@pytest.mark.parametrize('message',['Server disconnected without sending a response.',TRUNCATED_BODY])
def test_repeated_remote_disconnect_or_other_unconfirmed_connection_errors_do_not_loop(monkeypatch,tmp_path,message):
    client,llm,budget,_,_=configured(monkeypatch,tmp_path,[remote_disconnect(message),remote_disconnect(message),response()])
    with pytest.raises(LLMError):ask(llm)
    assert len(client.requests)==2 and budget.error and budget.snapshot()['unconfirmed_reserved_tokens']>0
    client,llm,budget,_,_=configured(monkeypatch,tmp_path/'another',[remote_disconnect('Other protocol failure'),response()])
    with pytest.raises(LLMError):ask(llm)
    assert len(client.requests)==1 and budget.error


def test_truncated_response_is_not_retried_without_consent(monkeypatch,tmp_path):
    client,llm,budget,_,_=configured(monkeypatch,tmp_path,[remote_disconnect(TRUNCATED_BODY),response()],enabled=False)
    with pytest.raises(LLMError):ask(llm)
    assert len(client.requests)==1 and budget.error
    assert budget.snapshot()['unconfirmed_reserved_tokens']>0


@pytest.mark.parametrize('interruption,expected',[('wall',[300,600]),('disconnect',[300,300])])
def test_explicitly_unlimited_job_still_uses_scoped_deadlines_and_preserves_usage(monkeypatch,tmp_path,interruption,expected):
    first=timed_out() if interruption=='wall' else remote_disconnect()
    client,llm,budget,deadlines,ledger=configured(monkeypatch,tmp_path,[first,response()],seconds=0)
    assert ask(llm)=={} and len(client.requests)==2 and deadlines==expected
    s=budget.snapshot()
    assert s['remaining_seconds'] is None and s['actual_used_tokens']==150 and s['unconfirmed_reserved_tokens']>0
    assert s['remaining_tokens']==100_000-s['actual_used_tokens']-s['unconfirmed_reserved_tokens']
    assert s['inflight_reserved_tokens']==0 and len(s['timeout_recoveries'])==1
    assert json.loads(ledger.read_text('utf8'))['unconfirmed_reserved_tokens']==s['unconfirmed_reserved_tokens']


def test_unlimited_job_never_means_unlimited_retry_or_unknown_usage(monkeypatch,tmp_path):
    client,llm,budget,deadlines,_=configured(monkeypatch,tmp_path,[timed_out(),timed_out(),response()],seconds=0)
    with pytest.raises(LLMError):ask(llm)
    assert len(client.requests)==2 and deadlines==[300,600] and budget.error
    assert budget.snapshot()['remaining_seconds'] is None
    with pytest.raises(RunBudgetError):ask(llm)
    assert len(client.requests)==2
