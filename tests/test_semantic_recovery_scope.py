"""A semantic counterexample is not a request-length problem."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
from hypothesis import given,settings,strategies as st

from bonus_agent.adaptive_compiler import reviewed_rule_batches
from bonus_agent import case as cs,commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.llm import FakeLLM
from bonus_core.engine.adaptive import ProgramError
from test_adaptive_commission_workflow import Contracts,_write_sources


def test_ownership_conflict_shows_the_actual_source_and_requested_change():
    from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
    from bonus_agent.adaptive_recovery import effective_repair_error
    source = {'file': '范围.md', 'where': '第6行', 'text': '仅排除预算表内的空白行。'}
    conflict = {'path': ['assignments', 'U:2', 'effect'], 'before': {'missing': True},
                'requested': 'reference_binding', 'effective': {'missing': True}}
    error = effective_repair_error('adaptive/rule_ownership/abc', 'scope_mapping', [conflict], {},
                                   {'U': source})
    diagnosis = error.diagnostic()
    assert diagnosis['rules'] == ['U:2'] and diagnosis['location'] == '范围.md/第6行'
    summary = describe_adaptive_failure(diagnosis)
    assert '参考来源' in summary['example'] and '未保留' in summary['example']
    assert '0.3' not in summary['example']


def test_actual_semantic_failure_is_not_retried_by_shrinking_rule_batches():
    units={f'U{i}':{'file':'rules.txt','where':str(i),'text':f'独立真实规则{i}'} for i in range(8)}
    calls=[];events=[]
    def compile_chunk(chunk):
        calls.append(list(chunk))
        if 'U2' in chunk:
            raise ProgramError('实际合同修正后仍与原文不一致',owner='scope_mapping',kind='contract',rules=['U2:1'],
                details={'failure_code':'review_repair_no_progress','local_attempts_exhausted':True})
        return tuple(chunk)
    with pytest.raises(ProgramError):list(reviewed_rule_batches(units,compile_chunk,lambda *a:events.append(a)))
    assert calls==[list(units)]
    assert not any(e[0]=='adaptive/rules/source_batch_split' for e in events)


@given(st.integers(min_value=2,max_value=8),st.integers(min_value=0,max_value=1000))
@settings(max_examples=12,deadline=None)
def test_same_physical_semantic_failure_stays_bounded_across_packet_and_round(size,value):
    from bonus_agent.adaptive_recovery import record_source_semantic_failure,source_semantic_context
    from bonus_agent.commission_chain import source_binding_epoch
    units={f'R{i}':{'file':'rules.txt','where':str(i),'text':f'实际规则 {i}：{value}'} for i in range(size)}
    state={'files':{'rules.txt':'actual-file-hash'},'period':'202701','profile':'current','events':[{'round':2}]}
    epoch=source_binding_epoch(state)
    def diagnostic(task):
        return ProgramError('实际修改未能修复原文义务',owner='scope_mapping',kind='contract',rules=['R1:1'],
            location='rules.txt/1',details={'failure_code':'review_repair_no_progress','task':task,'local_attempts_exhausted':True}).diagnostic()
    first=record_source_semantic_failure(state,units,diagnostic('adaptive/rules/abcd'),epoch=epoch,profile='current',round_number=1)
    second=record_source_semantic_failure(state,{'R1':units['R1']},diagnostic('adaptive/rules/1234'),epoch=epoch,profile='current',round_number=2)
    assert first['id']==second['id'] and second['status']=='BLOCKED'
    with pytest.raises(ProgramError) as exc:
        list(reviewed_rule_batches({'R1':units['R1']},lambda c:pytest.fail('same actual source must not issue another request'),lambda *a:None,state=state))
    assert exc.value.details['blocked_without_request']
    changed={'R1':{**units['R1'],'text':'真正修订后的业务规则'}}
    assert not source_semantic_context(state,changed,epoch=epoch,profile='current')
    assert not source_semantic_context(state,units,epoch='new-financial-authority',profile='current')


@given(st.integers(min_value=0,max_value=10000),st.integers(min_value=1,max_value=10000))
@settings(max_examples=20,deadline=None)
def test_requested_and_effective_value_are_compared_independently_of_explanation(old,delta):
    from bonus_agent.adaptive_recovery import effective_repair_conflicts
    a={'parameter':{'value':old,'reason':'原说明'}}
    b={'parameter':{'value':old+delta,'reason':'不同说明'}}
    normalized={'parameter':{'value':old,'reason':'又一个说明'}}
    conflicts=effective_repair_conflicts(a,b,normalized)
    assert any(c['path']==['parameter','value'] and c['requested']==old+delta and c['effective']==old for c in conflicts)
    assert not effective_repair_conflicts(a,b,b)


class FundingNormalizationConflict(Contracts):
    def __init__(self,*,persistent):
        super().__init__();self.bad_gross=False;self.persistent=persistent
        self.attempts=0;self.reconciled=False;self.task=None;self.protected=False

    def reviewer(self,messages):
        packet=json.loads(messages[-1]['content'])
        task=packet['current_node']
        if task.startswith('adaptive/rules/') and 'candidate' in packet:
            full=deepcopy(packet['candidate']);projection=packet.get('program_owned_candidate_fields',{})
            for field in projection.get('fields',[]):
                if field.get('mode')=='required_prefix':continue
                parent=full
                for part in field['path'][:-1]:parent=parent[part]
                parent[field['path'][-1]]=deepcopy(field['value'])
            for uid,u in full['units'].items():
                for index,c in enumerate(u['clauses']):
                    if c['quote']!='奖金总额=净销售额×提成率×回款及时率系数':continue
                    self.task=task;self.attempts+=1
                    assert c['operation']=='funding' and c['phase']=='hold_policy'
                    path=['units',uid,'clauses',index,'operation']
                    if any(f['path']==path and f['value']=='funding' for f in projection.get('fields',[])):
                        self.protected=True
                        if packet.get('review_protocol_error'):
                            self.reconciled=True
                            if not self.persistent:return json.dumps({'status':'PASS','reason':'已核对实际完整金额原文和程序只读的资金责任；不再误改技术字段。'},ensure_ascii=False)
                        return json.dumps({'status':'REVISE','reason':'故意请求更改已证明的资金责任动作',
                            'patches':[{'op':'set','path':path,'value':'calculation'}]},ensure_ascii=False)
                    reconciliation=packet['input'].get('effective_repair_reconciliation')
                    if reconciliation:
                        assert any(x['path'][-1]=='operation' and x['requested']=='calculation' and x['effective']=='funding' for x in reconciliation)
                        self.reconciled=True
                        if not self.persistent:return json.dumps({'status':'PASS','reason':'实际原文定义完整奖金总额，属于资金层；执行合同正确。'},ensure_ascii=False)
                    replace=deepcopy(u)
                    replace['clauses'][index].update(operation='calculation',phase='project_policy',meaning=f'不同解释措辞{self.attempts}')
                    return json.dumps({'status':'REVISE','reason':'请求改变计算动作标签',
                        'replacement':{'units':{uid:replace}},
                        'repair_advice':{'cause':'审核误将真实完整资金定义归为普通指标','change':'改变该合同动作标签','checks':['重新核对实际原文及资金义务']}},ensure_ascii=False)
        return super().reviewer(messages)


@pytest.mark.parametrize('persistent',[False,True])
def test_real_non_roster_normalization_conflict_is_reconciled_not_rechunked(tmp_path,persistent):
    fixture=FundingNormalizationConflict(persistent=persistent);paths=_write_sources(tmp_path/'materials');out=tmp_path/'case'
    primary=FakeLLM(fixture.primary,name='fixture-flash');primary.checker_llm=FakeLLM(fixture.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=150)
    result=run();s=rv.state_of(cs.load_case(out))
    assert fixture.reconciled and fixture.protected and 2<=fixture.attempts<=6,result.error
    assert not any(e['node']=='adaptive/rules/source_batch_split' for e in s['events'])
    if persistent:
        assert result.status=='FAILED' and result.failure_context['failure_code']=='review_protocol'
        assert fixture.task not in s['receipts']
        # This is now an explicit invalid review protocol, not a valid
        # requested executable repair that normalization silently undoes.
        # It may be retried by an explicit future user action; it must never
        # be recorded as a successful contract or trigger chunk splitting.
        assert '只读证据' in result.error
    else:
        assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
        cs.confirm_totals(out,SCHEME,rv.receipt_token(s),'虚构测试财务')
        final=run();assert final.status=='OK',final.error
