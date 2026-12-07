"""The independent reviewer must locate an actual fact and route it to its owner."""
from copy import deepcopy
from decimal import Decimal as D
import json
from types import SimpleNamespace

import pytest

from bonus_agent.agent import run_agent
from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.commission_chain import ADAPTIVE_MODE, _basis_counterexample_issue, _settlement_counterexample_issue
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts, _write_sources
from test_adaptive_program import fld, query


@pytest.mark.parametrize('object_,target,actual', [('missing','net','100'),('real','missing','100'),('real','net','123')])
def test_review_source_quote_does_not_prove_fabricated_object_or_value(object_,target,actual):
    rule={'quote':'按未扣减余额算奖金','phase':'project_policy'}
    data={'rule_coverage':{'R1':rule},'metric_directory':{'m1':'net'},'example_metric_ids':['m1'],
          'project_examples':[{'key':'real','metric_values':[D('100')]}]}
    review={'counterexample':{'rule_id':'R1','quote':rule['quote'],'object':object_,'target':target,'actual':actual,'expected':'120'}}
    assert _basis_counterexample_issue(data,review)
    people={'coverage':{'R1':{'clause':rule}},'recipient_amount_examples':[{'id':'real','net':D('100'),'destination':'person'}]}
    assert _settlement_counterexample_issue(people,review)


def test_named_metric_evidence_does_not_depend_on_position_or_key_insertion_order():
    from bonus_agent.adaptive_review import _project_view
    data={'metric_directory':{'m26':'risk_factor','m27':'margin_factor'},'example_metric_ids':['m26','m27'],
          'project_examples':[{'key':'actual','metric_values':{'m27':D('1.1'),'m26':D('1')}}],
          'rule_coverage':{'R':{'quote':'总额依实际毛利系数','phase':'coefficient_policy'}}}
    actual=_project_view(data,None)['projects']['actual']['metrics'];assert actual=={'margin_factor':D('1.1'),'risk_factor':D('1')}
    review={'counterexample':{'rule_id':'R','quote':'总额依实际毛利系数','object':'actual','target':'m27','actual':'1','expected':'1.1'}}
    assert _basis_counterexample_issue(data,review)
    review['counterexample']['actual']='1.1';review['counterexample']['expected']='1.2';assert not _basis_counterexample_issue(data,review)


class FinalCounterexample(Contracts):
    def __init__(self,*,repair,resolve,forge=None):
        super().__init__();self.bad_gross=False;self.repair=repair;self.resolve=resolve;self.forge=forge
        self.sales_compiles=0;self.review_calls=0;self.saw_feedback=False;self.ticket=None

    def reply(self,msg):
        p=json.loads(msg[-1]['content']);v=super().reply(msg)
        if p['current_node']=='adaptive/project_policy/group/base':
            self.sales_compiles+=1
            # Deliberately use one wrong aggregation; valid JSON and money
            # arithmetic, but not the original rule's sum of all transactions.
            if self.sales_compiles>1 and p.get('specific_counterexample'):
                error=json.loads(p['specific_counterexample']);assert error['details']['counterexample']['target']=='sales_net'
                assert D(str(error['details']['counterexample']['verified_actual']))==D('1000');self.saw_feedback=True
            if not (self.repair and self.saw_feedback):v['metrics']['sales_net']['expr']=query('$project','max',fld('revenue'))
        return v

    def reviewer(self,msg):
        p=json.loads(msg[-1]['content']);node=p['current_node']
        if node=='basis_review':
            self.review_calls+=1;d=p['input'];rid,uid,quote=self.rules['sales']
            project=next(x for x in d['project_examples'] if '0007' in x['key'])
            mid=next(k for k,v in d['metric_directory'].items() if v=='sales_net');actual=project['metric_values'][mid] if isinstance(project['metric_values'],dict) else project['metric_values'][d['example_metric_ids'].index(mid)]
            if self.review_calls==1 or self.forge:
                return json.dumps({'status':'REVISE','owner':'project_policy','reason':'原文要求全部净收入求和，而不是取最大一笔',
                    'repair_advice':{'cause':'当前销售净额使用MAX，遗漏同合同其他实际交易','change':'保留当前实际合同键和筛选，净收入聚合由max改为sum','checks':['逐合同核对全部有效交易净收入合计','复算奖金及履约暂扣资金']},
                    'counterexample':{'rule_id':rid,'quote':quote,'object':'wrong-project' if self.forge=='object' else project['key'],
                        'target':'wrong-metric' if self.forge=='target' else mid,'actual':'999999' if self.forge=='value' else actual,'expected':'1200'}},ensure_ascii=False)
            if self.resolve and self.saw_feedback:
                cards=d['repair_tickets'];assert len(cards)==1;self.ticket=cards[0]['id']
                return json.dumps({'status':'PASS','reason':'已按全部实际交易汇总并核对归属金额',
                    'repair_resolutions':[{'id':self.ticket,'status':'corrected','current':actual,'reason':'按原文全部本期净收入求和，实际反例已消失','rule_id':rid,'quote':quote}]},ensure_ascii=False)
            # A later bare PASS MUST NOT hide the unresolved real finding.
            return json.dumps({'status':'PASS','reason':'未逐反例解释'},ensure_ascii=False)
        return super().reviewer(msg)


@pytest.mark.parametrize('repair,resolve,forge,passed', [(True,True,None,True),(False,False,None,False),(True,True,'value',False),(True,True,'object',False)])
def test_final_review_closes_only_real_targeted_repairs(tmp_path,repair,resolve,forge,passed):
    fixture=FinalCounterexample(repair=repair,resolve=resolve,forge=forge)
    flash=FakeLLM(fixture.primary,name='fixture-flash');flash.checker_llm=FakeLLM(fixture.reviewer,name='fixture-pro')
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case'
    ar=run_agent(flash,paths,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    state=rv.state_of(cs.load_case(out))
    if passed:
        assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
        assert fixture.sales_compiles==2 and fixture.saw_feedback and fixture.ticket
        assert state['repair_tickets'][fixture.ticket]['status']=='VERIFIED'
        plan=state['repair_tickets'][fixture.ticket]['repair_plan']
        assert plan['model_advice']['change'].endswith('由max改为sum') and 'export' in plan['affected_nodes']
        assert plan['verification_conditions'] and plan['tasks']==state['repair_tickets'][fixture.ticket]['tasks']
        assert D(state['basis_view']['pool'])==D('108.80')
    else:
        assert ar.status=='FAILED',ar.error
        assert not (out/'总额预核算.xlsx').is_file()
        if forge:
            assert fixture.sales_compiles==1
            # Record an actual review protocol error, not a fabricated
            # financial counterexample or a reopened compiler task.
            assert not any(t['kind']=='independent_counterexample' for t in state.get('repair_tickets',{}).values())
            assert any(t['failure_code']=='review_protocol' for t in state['repair_tickets'].values())
        else:assert state['repair_tickets'] and any(t['status']!='VERIFIED' for t in state['repair_tickets'].values())
