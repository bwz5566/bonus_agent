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


def test_rejected_local_contract_is_visible_to_root_and_not_accepted():
    from bonus_agent.adaptive_recovery import remember_rejected_candidate,root_diagnostic_packet,validate_root_selection
    from bonus_agent.commission_chain import source_binding_epoch
    task='reference_mapping';candidate={'datasets':{'aux':{'fields':{'actual':{'kind':'text'}}}},'checks':[]}
    state={'profile':'code-v1','period':'2027-01','files':{'new.xlsx':'hash'},'task_inputs':{task:'inputs'},'task_owners':{task:task},'specs':{}}
    d=ProgramError('有效规则尚未进入任何执行组件：U:1',owner=task,kind='coverage',rules=['U:1'],details={'missing':['U:1'],'task':task,'local_attempts_exhausted':True}).diagnostic()
    remember_rejected_candidate(state,task,candidate,d,inputs='inputs',epoch=source_binding_epoch(state),round_number=2,review={'status':'REVISE','patches':[{'op':'remove','path':['datasets','aux','unused']}]})
    state=json.loads(json.dumps(state,ensure_ascii=False))
    p=root_diagnostic_packet(state,d)
    assert p['actual_producers'][task]['status']=='REJECTED'
    assert p['actual_producers'][task]['contract']==candidate and task not in state['specs']
    assert p['actual_producers'][task]['review']['patches']
    selection={'status':'ROOT','task':task,'path':['checks'],'actual':[],'reason':'实际校验未登记'}
    assert validate_root_selection(p,selection)['tasks']==[task]
    assert validate_root_selection(p,{**selection,'path':['contract','checks']})['tasks']==[task]
    assert validate_root_selection(p,{**selection,'path':['contract','nonexistent']}) is None
    assert validate_root_selection(p,{**selection,'actual':['fabricated']}) is None
    changed=deepcopy(state);changed['files']['new.xlsx']='new bytes'
    assert root_diagnostic_packet(changed,d) is None
    changed=deepcopy(state);changed['task_inputs'][task]='different inputs'
    assert root_diagnostic_packet(changed,d) is None


def test_distinct_real_local_failures_have_bounded_independent_repair_space():
    from bonus_agent.adaptive_recovery import LocalFailureProgress
    p=LocalFailureProgress()
    def issue(code):
        return ProgramError(code,owner='reference_mapping',kind='binding',details={'failure_code':code}).diagnostic()
    # Three different executable configurations exposed three different real
    # defects. The next local attempt must be available, not cut off by a
    # flat three-attempt counter. Cosmetic changes and the same defect do
    # not earn extensions, and there is still a finite global envelope.
    assert p.observe(issue('duplicate_column'),{'column':'A'})
    assert p.observe(issue('required_formula'),{'column':'B'})
    assert p.observe(issue('missing_coverage'),{'column':'C'})
    assert p.can_attempt(3)
    assert p.observe(issue('missing_coverage'),{'column':'D'})
    assert not p.observe(issue('missing_coverage'),{'column':'D','reason':'new wording'})
    q=LocalFailureProgress()
    for i in range(q.hard_limit):
        if not q.can_attempt(i):break
        q.observe(issue('different_'+str(i)),{'column':str(i)})
    assert not q.can_attempt(q.hard_limit)


def test_actual_distinct_contracts_across_rounds_continue_but_cycles_block():
    state={};d=diagnostic()
    for i in range(1,6):
        assert record(state,d,i,contract=f'actual-contract-{i}')['status']=='OPEN'
    assert record(state,d,6,contract='actual-contract-2')['status']=='BLOCKED'
    local={};d=diagnostic()
    for i in range(1,5):
        d['details']['candidate_progress']=f'local-real-{i}'
        assert record(local,d,i,'local_contract',contract=None)['status']=='OPEN'
    d['details']['candidate_progress']='local-real-2'
    assert record(local,d,5,'local_contract',contract=None)['status']=='BLOCKED'


def test_upgrade_recovers_actual_reviewer_patch_only_as_new_candidate():
    from bonus_agent.commission_chain import revalidate_archived_binding_draft
    base={'checks':['invalid'],'datasets':{'a':{}}};review={'status':'REVISE','patches':[{'op':'set','path':['checks'],'value':[]}]}
    events=[{'node':'reference_mapping/解析','model':'flash','status':'PASS','source_binding_epoch':'same','result':base,'round':1},
            {'node':'reference_mapping/独立复核','model':'pro','status':'PASS','source_binding_epoch':'same','result':review,'review_base':base,'review_base_digest':fingerprint(base),'round':1}]
    def validator(v):
        if v['checks']:raise ProgramError('actual invalid',owner='reference_mapping')
    assert revalidate_archived_binding_draft(events,'reference_mapping',validator,epoch='same')==(None,None)
    candidate,proof=revalidate_archived_binding_draft(events,'reference_mapping',validator,epoch='same',include_review_patches=True)
    assert candidate['checks']==[] and proof['original_status']=='REVISE' and proof['new_independent_review_required']
    assert revalidate_archived_binding_draft(events,'reference_mapping',validator,epoch='other',include_review_patches=True)==(None,None)
    tampered=deepcopy(events);tampered[-1]['review_base']['checks'].append('not original')
    assert revalidate_archived_binding_draft(tampered,'reference_mapping',validator,epoch='same',include_review_patches=True)==(None,None)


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


def test_reference_upgrade_prefers_actual_complete_candidate_over_late_partial_recompile():
    from bonus_agent.commission_chain import revalidate_archived_binding_draft
    def source(sheet):return {'sources':[{'sheet':sheet}]}
    complete={'datasets':{'first':source('S1'),'second':source('S2')},'checks':['bad']}
    short={'datasets':{'first':source('S1')},'checks':[]}
    fixed={'status':'REVISE','patches':[{'op':'set','path':['checks'],'value':[]}]}
    e=lambda n,r,**extra:{'node':'reference_mapping/'+n,'model':'pro' if n=='独立复核' else 'flash','status':'PASS','source_binding_epoch':'same','result':r,**extra}
    events=[e('解析',complete,round=1),e('独立复核',fixed,round=1,review_base=complete,review_base_digest=fingerprint(complete)),
            e('解析',short,round=2),e('独立复核',fixed,round=2,review_base=short,review_base_digest=fingerprint(short))]
    def validator(v):
        if v['checks']:raise ProgramError('actual bad contract',owner='reference_mapping')
    c,p=revalidate_archived_binding_draft(events,'reference_mapping',validator,epoch='same',include_review_patches=True)
    assert set(c['datasets'])=={'first','second'} and p['new_independent_review_required'] and p['original_round']==1
