"""Repair identity, bounded progress and stage-specific verification."""
from copy import deepcopy
from decimal import Decimal as D
import json
from types import SimpleNamespace

from bonus_agent.adaptive_recovery import (record_contract_failure,local_handoff,resolve_local,resolve_runtime,blocked_runtime,supersede_repairs)
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def diagnostic(*,name='arbitrary_metric',observed='1',object_='A'):
    return ProgramError('实际检查不成立',owner='hold_policy',kind='check',metric=name,key=object_,rules=['R1:1'],
        details={'failure_code':'check_failed','check_expression':{'op':'ge','args':[{'ref':name},0]},
                 'referenced_metrics':{name:{'label':'实际余额','value':observed}}}).diagnostic()


def record(state,diag,round_,kind='runtime_contract',contract='c1',inputs='inputs'):
    return record_contract_failure(state,diag,task='hold_policy',inputs=inputs,epoch='source-v1',profile='code-v1',round_number=round_,kind=kind,contract=contract,tasks=['group'])


def test_runtime_same_actual_failure_cannot_restart_by_renaming_metric():
    state={'specs':{'group':{'metric':'unchanged'}}};contract=fingerprint({'group':state['specs']['group']})
    first=record(state,diagnostic(),1,contract=contract)
    assert first['status']=='OPEN'
    second=record(state,diagnostic(name='new_id_same_actual_fact'),2,contract=contract)
    assert second['id']==first['id'] and second['status']=='BLOCKED'
    assert blocked_runtime(state,epoch='source-v1',profile='code-v1',owners=['hold_policy'])['id']==first['id']
    assert blocked_runtime(state,epoch='source-v2',profile='code-v1',owners=['hold_policy']) is None
    fresh=record(state,diagnostic(object_='another-real-object'),2,contract=contract)
    assert fresh['id']!=first['id'] and fresh['status']=='OPEN'
    resolve_runtime(state,['hold_policy'],epoch='source-v1',profile='code-v1',round_number=2,proof={'actual_amount_digest':'verified'})
    assert state['repair_tickets'][fresh['id']]['status']=='VERIFIED'
    assert state['repair_tickets'][first['id']]['status']=='BLOCKED'


def test_local_repair_attempts_survive_roundtrip_and_only_same_inputs_block():
    state={};t=record(state,diagnostic(),1,'local_contract',contract=None)
    state=json.loads(json.dumps(state));t2=record(state,diagnostic(),2,'local_contract',contract=None)
    assert t['id']==t2['id'] and t2['status']=='BLOCKED'
    assert local_handoff(state,'hold_policy','inputs')['repeat_count']==2
    assert local_handoff(state,'hold_policy','new-inputs')=={}
    # A genuine financial revision changes scope and preserves the old record.
    supersede_repairs(state,{'hold_policy'},'new-financial-version')
    assert state['repair_tickets'][t['id']]['status']=='SUPERSEDED'


def test_runtime_funding_failure_goes_to_metric_producer_and_can_finish(tmp_path):
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    from bonus_agent import case as cs, commission_revision as rv
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from test_financial_invariant_contract import NaturalRounding
    from test_adaptive_commission_workflow import _write_sources
    class Repairable(NaturalRounding):
        def __init__(self):super().__init__('gross');self.fixed=False
        def reply(self,msg):
            payload=json.loads(msg[-1]['content'])
            if payload['current_node']=='adaptive/hold_policy/group/amounts' and payload.get('specific_counterexample'):
                diag=json.loads(payload['specific_counterexample'])
                if diag.get('details',{}).get('failure_code')=='funding_rounding_invariant':
                    assert diag['metric']=='pay';self.problem=None;self.fixed=True
            return super().reply(msg)
    files=_write_sources(tmp_path/'materials');policy=next(x for x in files if x.suffix=='.md')
    policy.write_text(policy.read_text('utf8').replace('项目分配金额=ROUND(正常可分配,2)','项目分配金额按正常可分配金额四舍五入到2位小数。'),encoding='utf8')
    c=Repairable();flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro');out=tmp_path/'case'
    ar=run_agent(flash,files,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    state=rv.state_of(cs.load_case(out));assert c.fixed and D(state['basis_view']['pool'])==D('108.80')
    assert any(t['kind']=='runtime_contract' and t['status']=='VERIFIED' and t['failure_code']=='funding_rounding_invariant' for t in state['repair_tickets'].values())
