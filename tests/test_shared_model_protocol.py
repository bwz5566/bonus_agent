import json
from types import SimpleNamespace

import pytest

from bonus_agent import case as cs,commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM,LLMError,parse_json
from test_adaptive_commission_workflow import Contracts,_write_sources


def test_reviewer_candidate_presentation_envelope_is_not_a_real_formula_key():
    from bonus_agent.commission_chain import apply_review_patches
    from bonus_core.engine.adaptive import ProgramError
    base={'metrics':{'total':{'expr':{'num':'1'}}},'formula_bindings':{}}
    patch={'op':'set','path':['candidate','metrics','total','expr'],'value':{'num':'2'}}
    merged=apply_review_patches(base,[patch],owner='project_policy')
    assert merged['metrics']['total']['expr']=={'num':'2'}
    assert base['metrics']['total']['expr']=={'num':'1'}
    real_key={'candidate':{'metrics':{'total':{'expr':{'num':'3'}}}},**base}
    actual=apply_review_patches(real_key,[patch],owner='project_policy')
    assert actual['candidate']['metrics']['total']['expr']=={'num':'2'}
    assert actual['metrics']==base['metrics']
    with pytest.raises(ProgramError,match='无法定位'):
        apply_review_patches(base,[patch,{'op':'remove','path':['candidate','not_a_real_key','field']}],owner='project_policy')


def test_json_syntax_repair_does_not_change_strings_fields_or_values():
    diagnostics={}
    assert parse_json('{"amount":12,"text":"literal ,}","x":[1,2,],}',diagnostics=diagnostics)=={'amount':12,'text':'literal ,}','x':[1,2]}
    assert diagnostics['json_syntax_normalized']=={'kind':'trailing_comma','removed':2}
    with pytest.raises(LLMError) as error:parse_json('{"amount":12,"x":[1,')
    assert error.value.json_diagnostic['char_count']>0 and error.value.json_diagnostic['parser_message']


@pytest.mark.parametrize("bad", ['{"metrics":{"unfinished":', '{"value":1,"value":2}', '{"a":1}{"b":2}'])
def test_repeated_malformed_compile_response_switches_only_current_node_to_reasoning_then_reviews(tmp_path,bad):
    contracts=Contracts();contracts.bad_gross=False;requests=[]
    target='adaptive/project_policy/group/base'
    class BrokenProtocol(FakeLLM):
        def chat(self,messages,**kw):
            node=json.loads(messages[-1]['content'])['current_node']
            if node==target:
                requests.append(bool(kw.get('think')))
                if len(requests)<=2:
                    self.last_call={'finish_reason':'stop','status':'completed','actual_input_tokens':100}
                    self.calls.append(messages)
                    return bad
            return super().chat(messages,**kw)
    primary=BrokenProtocol(contracts.primary,name='fixture-flash')
    primary.think_llm=FakeLLM([],name='fixture-reasoning')
    primary.checker_llm=FakeLLM(contracts.reviewer,name='fixture-independent')
    files=_write_sources(tmp_path/'materials');out=tmp_path/'case'
    result=run_agent(primary,files,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    assert requests==[False,False,True]
    state=rv.state_of(cs.load_case(out));events=[e for e in state['events'] if e['node']==target+'/协议恢复']
    assert len(events)==2 and events[-1]['result']['actual_protocol']['alternate_model']=='fixture-reasoning'
    assert state['receipts'][target]['reviewer']=='fixture-independent' and state['receipts'][target]['status']=='PASS'


def test_real_source_audit_retry_keeps_valid_siblings_in_formal_runner(tmp_path):
    contracts=Contracts();contracts.bad_gross=False;seen=[];target=[None];failed=[None]
    def reviewer(messages):
        payload=json.loads(messages[-1]['content']);node=payload['current_node'];reply=contracts.reviewer(messages)
        value=json.loads(reply) if isinstance(reply,str) else reply
        if node.startswith('adaptive/source_obligation_audit/') and len(payload['input'].get('units',{}))>1 and target[0] is None:
            uid=next((u for u,p in value['units'].items() if p.get('clauses')),None)
            if uid:
                target[0]=node;failed[0]=uid;seen.append(set(payload['input']['units']))
                value['units'][uid]['clauses'][0]['quote']='不存在的原文';return json.dumps(value,ensure_ascii=False)
        elif node==target[0]:seen.append(set(payload['input']['units']))
        return reply
    primary=FakeLLM(contracts.primary,name='fixture-flash');primary.checker_llm=FakeLLM(reviewer,name='fixture-independent')
    files=_write_sources(tmp_path/'materials');out=tmp_path/'case'
    result=run_agent(primary,files,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    assert len(seen)==2 and len(seen[0])>1 and seen[1]=={failed[0]}
    state=rv.state_of(cs.load_case(out));events=[e for e in state['events'] if e['node']==target[0]+'/actual_unit_progress']
    assert len(events)==1 and set(events[0]['result']['retained_units'])==seen[0]-seen[1]
    assert any(v.get('partial_source_response') for v in state['source_obligation_audits'].values())
