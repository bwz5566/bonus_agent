"""Independent semantic review must actually request thinking and close repairs."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.adaptive_audit import (VERSION,candidate_changes,deep_receipt,repair_plan,repair_summary,
    review_advice,review_evidence)
from bonus_agent.adaptive_diagnostics import model_repair_plan,describe_adaptive_failure
from bonus_agent.adaptive_review_packets import observation_review
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.llm import FakeLLM,LLM,LLMError,Usage
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError
from test_adaptive_commission_workflow import Contracts,_write_sources


def test_review_advice_and_execution_plan_are_bound_to_actual_dependency_graph():
    advice=review_advice({'repair_advice':{'cause':'实际查询错误地取最大一笔','change':'净收入聚合改为sum并保留同一合同键',
        'checks':['逐合同复算全部有效交易','确认资金去向闭合']}},required=True)
    graph={'inventory':[],'project_policy':['inventory'],'coefficient_policy':['project_policy'],
           'hold_policy':['coefficient_policy'],'basis_review':['hold_policy'],'roster':['basis_review'],
           'settlement_review':['roster'],'export':['settlement_review'],'unrelated':['inventory']}
    diagnostic={'identified':'实际净收入查询使用MAX','owner':'project_policy','kind':'coverage','details':{}}
    p=repair_plan(graph,'project_policy',['adaptive/project_policy/group/net'],advice=advice,diagnostic=diagnostic)
    assert 'unrelated' not in p['affected_nodes'] and 'export' in p['affected_nodes']
    assert p['tasks']==['adaptive/project_policy/group/net'] and p['verification_conditions']==advice['checks']
    diagnostic['details']['repair_plan']=p
    assert model_repair_plan(diagnostic)['actual_execution_plan']==p
    guide=describe_adaptive_failure(diagnostic)
    assert guide['recommendation']==advice['change'] and guide['verification_conditions']==advice['checks']
    assert any('总额' in s for s in guide['repair_steps'])
    with pytest.raises(ProgramError,match='修改建议'):
        review_advice({'status':'REVISE'},required=True)
    with pytest.raises(ProgramError,match='复验条件'):
        review_advice({'repair_advice':{'cause':'原因','change':'修改','checks':[]}},required=True)


def test_review_evidence_requires_actual_thinking_and_same_candidate():
    verdict={'status':'PASS','reason':'核对实际金额和原件范围'};candidate={'x':1}
    event={'node':'task/独立复核','status':'PASS','result':verdict,'review_base_digest':fingerprint(candidate),
           'request':{'semantic_review_policy':VERSION,'thinking':True,'reasoning_effort':'high','model':'pro'}}
    proof=review_evidence([event],'task',verdict,candidate=candidate)
    assert deep_receipt({'status':'PASS','semantic_review':proof}) and not deep_receipt({'status':'FAIL','semantic_review':proof})
    assert not deep_receipt({'status':'PASS','reviewer':'pro'})
    assert not review_evidence([event],'task',verdict,candidate={'x':2})
    event['request']['thinking']=False
    assert not review_evidence([event],'task',verdict,candidate=candidate)
    with pytest.raises(ProgramError,match='assessment'):
        observation_review({'complete':True,'findings':[]},owner='scope_mapping',task='facet',require_assessment=True)
    actual=observation_review({'complete':True,'findings':[],'assessment':'实际客户键与当前表头对应，全部行范围一致'},
                              owner='scope_mapping',task='facet',require_assessment=True)
    assert actual['status']=='PASS' and '客户键' in actual['reason']
    p=repair_plan({},'export',['report'],changes=candidate_changes({'columns':{'a':{'key':'unused'}}},{'columns':{'a':{'ref':'actual'}}}),local=True)
    assert 'columns / a' in repair_summary(p)['recommendation']


class RealRequestCapture(LLM):
    """Real LLM request construction, local transport only (no external API)."""
    def __init__(self,responder,*,thinking=True):
        super().__init__('test-pro','test-pro','https://example.invalid/v1','fixture',
            think_body={'thinking':{'type':'enabled'},'reasoning_effort':'low'} if thinking else None,
            extra_body={'thinking':{'type':'disabled'}},think_max_tokens=8192)
        self.responder=responder;self.packets=[];self.once_length=True

    def context_window(self):return 100000

    def _send(self,kwargs,think):
        payload=json.loads(kwargs['messages'][-1]['content']);node=payload['current_node'];self.packets.append((node,deepcopy(kwargs),think))
        self.usage+=Usage(calls=1,prompt_tokens=10,completion_tokens=10)
        if node=='reference_mapping' and self.once_length:
            self.once_length=False;raise LLMError('真实式测试：finish_reason=length')
        content=self.responder(kwargs['messages'])
        return SimpleNamespace(model=self.model,id=f'resp-{len(self.packets)}',_request_id=f'req-{len(self.packets)}',
            choices=[SimpleNamespace(finish_reason='stop',message=SimpleNamespace(content=content,reasoning_content='测试模拟审核推理'))])


def test_formal_entry_requests_high_thinking_from_first_review_through_repair_retry_and_final(tmp_path):
    class Model(Contracts):
        def __init__(self):super().__init__();self.patch_rechecked=False
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content']);r=json.loads(super().reviewer(msg))
            if p['current_node']=='adaptive/hold_policy/group/amounts':
                if r.get('status')=='REVISE':
                    r['repair_advice']={'cause':'总额计算遗漏实际回款系数','change':'把原文回款系数加入乘积，保留其余实际资金表达式',
                                        'checks':['按真实原文核对三个乘数','复算所有资金去向']}
                elif p['input'].get('applied_repair_plan'):
                    plan=p['input']['applied_repair_plan'];assert plan['actual_changes'] and plan['recommendation'].startswith('把原文')
                    assert p['candidate_validation']['status']=='PASS';self.patch_rechecked=True
            return json.dumps(r,ensure_ascii=False)
    c=Model();primary=FakeLLM(c.primary,name='test-flash');checker=RealRequestCapture(c.reviewer);primary.checker_llm=checker
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    a=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    assert c.patch_rechecked and c.corrections==1
    assert checker.packets and all(think and packet['extra_body']=={'thinking':{'type':'enabled'},'reasoning_effort':'high'} for _,packet,think in checker.packets)
    assert len([p for p in checker.packets if p[0]=='reference_mapping'])==2  # length retry did not downgrade
    outputs=[packet['max_tokens'] for node,packet,_ in checker.packets if node=='reference_mapping']
    assert outputs[0]>=32768 and outputs[1]>outputs[0]  # a real cutoff gets real extra room
    s=rv.state_of(cs.load_case(out));assert deep_receipt(s['receipts']['basis_review'])
    assert s['adaptive_review_plans']['adaptive/hold_policy/group/amounts']['status']=='VERIFIED'
    assert deep_receipt(s['receipts']['adaptive/hold_policy/group/amounts'])
    cs.confirm_totals(out,SCHEME,rv.receipt_token(s),'虚构验收审批')
    a=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert a.status=='OK',a.error
    s=rv.state_of(cs.load_case(out));assert deep_receipt(s['receipts']['settlement_review'])
    assert all(e['request'].get('thinking') is True for e in s['events'] if e['node'].endswith('/独立复核') and e.get('request',{}).get('semantic_review_policy')==VERSION)
    assert {n for n,_,_ in checker.packets}>={'basis_review','settlement_review','adaptive/export/layout'}
    from openpyxl import load_workbook
    book=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        evidence={row[0]:row[4] for row in list(book['节点验收'].values)[1:]}
        assert evidence['basis_review']=='独立深度思考（high）' and evidence['settlement_review']=='独立深度思考（high）'
        rows=list(book['修复与复验'].values)[1:]
        assert any(row[0]=='adaptive/hold_policy/group/amounts' and row[1]=='VERIFIED' and '回款系数' in row[3] for row in rows)
    finally:book.close()


def test_real_reviewer_without_thinking_is_blocked_before_transport(tmp_path):
    c=Contracts();c.bad_gross=False;primary=FakeLLM(c.primary);checker=RealRequestCapture(c.reviewer,thinking=False);primary.checker_llm=checker
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    a=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert a.status=='FAILED' and not checker.packets and '深度思考' in a.error
    assert not (out/'总额预核算.xlsx').exists()


def test_interrupted_post_patch_review_resumes_same_validated_candidate(tmp_path):
    class Interrupted(Contracts):
        def __init__(self):super().__init__();self.compiles=0;self.interrupted=False;self.resumed=False
        def reply(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='adaptive/hold_policy/group/amounts':self.compiles+=1
            return super().reply(msg)
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='adaptive/hold_policy/group/amounts' and p['input'].get('applied_repair_plan'):
                if not self.interrupted:self.interrupted=True;raise LLMError('模拟审核连接中断')
                self.resumed=True
            return super().reviewer(msg)
    c=Interrupted();primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    node='adaptive/hold_policy/group/amounts'
    first=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert first.status=='FAILED' and c.interrupted
    s=rv.state_of(cs.load_case(out));pending=s['adaptive_review_pending'][node]
    assert pending['digest']==fingerprint(pending['candidate']) and node not in s['receipts']
    compiles=c.compiles
    second=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert second.status=='AWAITING_TOTAL_CONFIRMATION' and c.resumed,second.error
    assert c.compiles==compiles
    s=rv.state_of(cs.load_case(out));assert deep_receipt(s['receipts'][node]) and node not in s['adaptive_review_pending']


def test_more_than_three_distinct_valid_report_revisions_complete_formal_run(tmp_path):
    class ManyCorrections(Contracts):
        def __init__(self):
            super().__init__();self.bad_gross=False;self.reports=0
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='adaptive/export/layout' and self.reports<5:
                current=deepcopy(p['candidate'])
                # Each iteration adds a real already-computed field, not
                # cosmetic wording or an invented amount.
                mid=['sales_net','collect_factor','gross','reserve','net'][self.reports]
                label=self.plan['metrics'][mid]['label']+'（独立核验列）'
                current['columns'].append({'label':label,'source':{'ref':mid},'rules':[self.rid('output')]})
                self.reports+=1
                return json.dumps({'status':'REVISE','reason':f'实际已核算字段 {mid} 的输出核验列需补齐',
                    'replacement':current},ensure_ascii=False)
            return super().reviewer(msg)
    c=ManyCorrections();m=FakeLLM(c.primary,name='fixture-flash');m.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    first=run_agent(m,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    s=rv.state_of(cs.load_case(out));cs.confirm_totals(out,SCHEME,rv.receipt_token(s),'虚构验收审批')
    final=run_agent(m,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    assert final.status=='OK',final.error
    s=rv.state_of(cs.load_case(out));node='adaptive/export/layout'
    assert c.reports==5 and deep_receipt(s['receipts'][node])
    assert sum(e['node']==node+'/修复待深度复核' for e in s['events'])==5
    assert len([c for c in s['specs'][node]['columns'] if '独立核验列' in c['label']])==5
def test_review_advice_accepts_only_harmless_redundant_metadata():
    from copy import deepcopy
    import pytest
    from bonus_agent.adaptive_audit import review_advice
    from bonus_core.engine.adaptive import ProgramError
    plain={'cause':'实际源列的聚合范围不同','change':'同一对象使用已确认的键重算','checks':['全部对象复核','与原始范围核对']}
    for extra in ({'另外':None},{'checks_len':2},{'checks_count':2,'note':None},{'check_count':2}):
        actual={'repair_advice':{**plain,**extra}};unchanged=deepcopy(actual)
        assert review_advice(actual,required=True)==plain
        assert actual==unchanged  # retain the actual response for audit
    for extra in ({'checks_len':3},{'checks_len':True},{'checks_len':'2'},{'other':'未经确认的金额'},{'alternate_patch':{'value':0}}):
        with pytest.raises(ProgramError):review_advice({'repair_advice':{**plain,**extra}},required=True)
    with pytest.raises(ProgramError):review_advice({'repair_advice':{'cause':'实际原因','checks_len':0,'checks':[]}},required=True)


@pytest.mark.parametrize("placeholder", ["skip", "rules"])
def test_empty_repair_advice_lists_do_not_discard_real_counterexample(placeholder):
    from copy import deepcopy
    from bonus_agent.adaptive_audit import review_advice
    from bonus_core.engine.adaptive import ProgramError
    note = {"cause": "日期字段不一致", "change": "核对日期列", "checks": ["复算交易月份"]}
    raw = {"repair_advice": {**note, placeholder: []}}
    copy = deepcopy(raw)
    assert review_advice(raw, required=True) == note
    assert raw == copy
    for bad in (["rule"], [None], "", {}, False):
        with pytest.raises(ProgramError):
            review_advice({"repair_advice": {**note, placeholder: bad}}, required=True)
    with pytest.raises(ProgramError):
        review_advice({"repair_advice": {**note, "checks": [], placeholder: []}}, required=True)
    with pytest.raises(ProgramError):
        review_advice({"repair_advice": {**note, "operations": []}}, required=True)
