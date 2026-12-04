from copy import deepcopy
from decimal import Decimal as D

import pytest

from bonus_agent.adaptive_report_counts import (compile_report_record_counts,
    missing_report_record_counts,report_count_candidates,literal_shared_record_count_bindings,compiled_count_evidence)
from bonus_agent.adaptive_report_layout import direct_primary_table_fields,report_plan
from bonus_agent.adaptive_sources import compile_inputs
from bonus_core.engine.adaptive import CalculationProgram,ProgramError
from test_adaptive_program import fixture,query,key,op,fld


def test_literal_parenthesized_report_fields_are_columns_not_instructions():
    rules={
        'r':{'phase':'export','quote':'输出按职员编号一行的核算表（编号、姓名、岗位与职责、应出勤与实际出勤、实际折算前后金额、认定记录数、奖金金额（元）），按人汇总。'},
        'source':{'phase':'scope_mapping','quote':'员工输入原始列：编号、姓名、历史记录数'},
        'note':{'phase':'export','quote':'输出核算表（以实际业务为准）。'},
    }
    actual=[x['label'] for x in direct_primary_table_fields(rules)]
    assert actual==['编号','姓名','岗位与职责','应出勤','实际出勤','实际折算前金额','实际折算后金额','认定记录数','奖金金额（元）']
    assert missing_report_record_counts(rules,{},direct_primary=True)==[{'rule':'r','label':'认定记录数'}]
    plan=report_plan({k:v for k,v in rules.items() if v['phase']=='export'},direct_primary=True)
    assert [x['label'] for x in plan['base']]==actual


def test_counts_reuse_exact_verified_membership_without_modifying_funding():
    catalog,ds,parameters,plan,_=fixture()
    # The old-period row of contract 0008 must not be counted; the two
    # current-period physical rows of 0007 must both count. Monetary sums
    # cannot stand in for a row count.
    plan['metrics']['eligible_volume']={'label':'当前期间认可金额','owner':'project_policy',
        'type':'number','rules':['source'],'expr':query('orders','sum',fld('revenue'),
            match={'agreement':key('agreement'),'office':key('office')},
            where=op('eq',fld('month'),{'period':'month'}),empty='zero')}
    rules={'r':{'phase':'export','quote':'输出核算底稿（合同编号、认定记录数、计奖金额）'},
        'source':{'phase':'project_policy','quote':'仅计算本期合同明细的净额。'}}
    original=deepcopy(plan)
    # Regenerations may pick either verified query, but the contract cannot
    # supply a new dataset or predicate and cannot supply a count value.
    assert 'eligible_volume' in report_count_candidates(plan['metrics'])
    decision={'bindings':{'认定记录数':{'source_metric':'eligible_volume','reason':'本期、同一合同和办公室的已审核明细'}}}
    extra=compile_report_record_counts(rules,plan['metrics'],decision,direct_primary=True)
    mid,metric=next(iter(extra.items()))
    assert plan==original
    before=original['metrics']['eligible_volume']['expr']['query'];after=metric['expr']['query']
    assert after['aggregate']=='count' and 'value' not in after
    assert all(after[k]==before[k] for k in ('dataset','match','where'))
    assert metric['rules']==['r','source']
    plan['metrics'].update(extra)
    inp=compile_inputs(catalog,ds,parameters,{},period='2027-01')
    base=CalculationProgram(inp,original,'2027-01').basis()
    updated=CalculationProgram(inp,plan,'2027-01').basis()
    assert base['pool']==updated['pool']==D('108.80')
    assert {r['key_values']['agreement']:r['metrics'][mid] for r in updated['projects'].values()}=={'0007':D(2),'0008':D(1)}
    assert missing_report_record_counts(rules,plan['metrics'],direct_primary=True)==[]
    for wrong in (
        {'bindings':{}},
        {'bindings':{'认定记录数':{'source_metric':'missing','reason':'wrong'}}},
        {'bindings':{'认定记录数':{'source_metric':'eligible_volume','reason':'wrong','where':False}}},
    ):
        with pytest.raises(ProgramError):
            compile_report_record_counts(rules,original['metrics'],wrong,direct_primary=True)


@pytest.mark.parametrize('wrap',[
    lambda q:op('coalesce',q,0),
    lambda q:op('round',op('coalesce',q,{'num':'0'}),2),
    lambda q:op('mul',{'num':'100'},q),
])
def test_same_record_set_survives_verified_numeric_wrappers(wrap):
    catalog,ds,parameters,plan,_=fixture()
    selected=query('orders','sum',fld('revenue'),match={'agreement':key('agreement'),'office':key('office')},
        where=op('eq',fld('month'),{'period':'month'}),empty='null',nulls='ignore')
    plan['metrics']['amount']={'label':'认定基数','rules':['source'],'owner':'project_policy','type':'number','expr':wrap(selected)}
    rules={'r':{'phase':'export','quote':'输出核算底稿（编号、认定记录数、金额）'}}
    candidates=report_count_candidates(plan['metrics'])
    assert candidates['amount']['query']==selected['query'] and candidates['amount']['query_path'][-1]=='query'
    extra=compile_report_record_counts(rules,plan['metrics'],
        {'bindings':{'认定记录数':{'source_metric':'amount','reason':'实际同一筛选'}}},direct_primary=True)
    mid,m=next(iter(extra.items()));plan['metrics'][mid]=m
    inp=compile_inputs(catalog,ds,parameters,{},period='2027-01')
    b=CalculationProgram(inp,plan,'2027-01').basis()
    assert {r['key_values']['agreement']:r['metrics'][mid] for r in b['projects'].values()}=={'0007':D(2),'0008':D(1)}
    plan['metrics']['amount']['expr']=op('if',True,selected,0)
    assert 'amount' not in report_count_candidates(plan['metrics'])
    plan['metrics']['amount']['expr']=op('coalesce',selected,query('$project','sum',fld('revenue')))
    assert 'amount' not in report_count_candidates(plan['metrics'])


def test_literal_named_record_set_is_proven_by_actual_rules_and_ambiguity_is_not_guessed():
    rules={
        'report':{'phase':'export','quote':'输出核算底稿（编号、已核准记录数、奖金）'},
        'sum':{'phase':'project_policy','quote':'已核准金额为本期状态为核准的全部记录金额合计。'},
        'empty':{'phase':'project_policy','quote':'没有已核准记录的合计为0。'},
    }
    q=query('data','sum',fld('value'),match={'id':key('id')},where=op('eq',fld('status'),'核准'),empty='zero')
    metrics={'m':{'label':'本期已核准金额','rules':['sum','empty'],'expr':op('coalesce',q,0),'type':'number'}}
    decision,proof=literal_shared_record_count_bindings(rules,metrics,direct_primary=True)
    assert decision['bindings']['已核准记录数']['source_metric']=='m'
    assert proof['已核准记录数']['membership']['where']==q['query']['where']
    assert proof['已核准记录数']['query_path']==['args',0,'query']
    compiled=compile_report_record_counts(rules,metrics,decision,direct_primary=True)
    decision['compiled_counts']=compiled_count_evidence(compiled)
    assert compile_report_record_counts(rules,metrics,decision,direct_primary=True)==compiled
    decision['compiled_counts']['已核准记录数']['actual_count_query']['where']=True
    with pytest.raises(ProgramError,match='匹配筛选'):compile_report_record_counts(rules,metrics,decision,direct_primary=True)
    wrong=deepcopy(metrics);wrong['m']['rules']=['sum']
    assert literal_shared_record_count_bindings(rules,wrong,direct_primary=True) is None
    wrong=deepcopy(metrics);wrong['m']['label']='不已核准金额'
    assert literal_shared_record_count_bindings(rules,wrong,direct_primary=True) is None
    ambiguous=deepcopy(metrics);ambiguous['other']=deepcopy(ambiguous['m'])
    ambiguous['other']['expr']['args'][0]['query']['where']=op('eq',fld('status'),'其他')
    assert literal_shared_record_count_bindings(rules,ambiguous,direct_primary=True) is None
