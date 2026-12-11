import json
from types import SimpleNamespace as NS

import pytest
import yaml

from bonus_agent.llm import DEFAULT_CONFIG, LLM, LLMError
from bonus_agent.recovery import RunBudget
from bonus_agent.responses_transport import request_from_chat
from tests.test_request_budget import model, transport


def item(**data):
    return NS(model_dump=lambda **kwargs: data)


def response(*items, status='completed', text='', total=150):
    return NS(id='resp_1', model='gpt-6.2-sol', status=status, output=items,
              output_text=text, usage=NS(input_tokens=100, output_tokens=50, total_tokens=total,
                                        input_tokens_details=NS(cached_tokens=20)))


def response_transport(monkeypatch, replies):
    client = transport(monkeypatch, [])
    queue = list(replies)
    def create(**kwargs):
        client.requests.append(kwargs)
        return queue.pop(0)
    client.responses = NS(create=create)
    return client


def test_routes_use_responses_and_independent_same_model_review(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key')
    cfg = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding='utf-8'))
    for name in ('gpt-6.1-terra', 'gpt-6.2-sol'):
        primary = LLM.from_config(name, cfg)
        assert primary.api_style == primary.checker_llm.api_style == 'responses'
        assert primary.checker_required and primary.checker_llm is not primary
        assert primary.checker_llm.model == primary.model == name
        assert primary.checker_llm.think_body == {'reasoning_effort': 'high'}


def test_responses_replays_reasoning_tools_and_uses_common_budget(monkeypatch):
    reasoning = item(type='reasoning', id='rs_1', encrypted_content='opaque', summary=[])
    function = item(type='function_call', id='fc_1', call_id='call_1', name='read', arguments='{"x":1}')
    first = response(reasoning, function)
    second = response(item(type='message', id='msg_1', role='assistant', content=[{'type':'output_text','text':'{}'}]), text='{}', total=160)
    client = response_transport(monkeypatch, [first, second])
    llm = model('gpt-6.2-sol'); llm.api_style = 'responses'
    budget = RunBudget(0, 100_000, 0).bind(llm)
    messages = [{'role':'user','content':'Read the data.'}]
    tools = [{'type':'function','function':{'name':'read','parameters':{'type':'object','properties':{'x':{'type':'integer'}}}}}]
    reply = llm.chat_tools(messages, tools, max_tokens=100)
    messages += [reply['signed_message'], {'role':'tool','tool_call_id':'call_1','content':'value is 2'}]
    assert llm.chat_json(messages, max_tokens=100) == {}
    request, resumed = client.requests
    assert request['store'] is False and request['include'] == ['reasoning.encrypted_content']
    assert 'temperature' not in request and request['tools'][0]['strict'] is False
    assert resumed['input'][-3:] == [reasoning.model_dump(), function.model_dump(),
                                     {'type':'function_call_output','call_id':'call_1','output':'value is 2'}]
    assert resumed['text']['format'] == {'type':'json_object'}
    assert budget.snapshot()['actual_used_tokens'] == 310
    # Reasoning items are provider/model specific; never send Terra's opaque
    # state to Sol or a different Chat Completions provider.
    switched = request_from_chat({'model':'other','messages':messages,'max_tokens':100})
    assert not any(v.get('type') == 'reasoning' for v in switched['input'])
    assert model()._prepare(messages)[1].get('_responses_items') is None


@pytest.mark.parametrize('status', ['incomplete', 'failed'])
def test_responses_failed_or_incomplete_never_executes_tools(monkeypatch, status):
    client = response_transport(monkeypatch, [response(item(type='function_call', id='fc_1', call_id='call_1', name='read', arguments='{}'),status=status)])
    llm = model('gpt-6.2-sol'); llm.api_style='responses'
    with pytest.raises(LLMError, match='finish_reason'):
        llm.chat_tools([{'role':'user','content':'read'}], [], max_tokens=100)
    assert llm.usage.completion_tokens == 50
