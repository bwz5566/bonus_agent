from copy import deepcopy
from decimal import Decimal as D

import pytest

from bonus_agent.adaptive_report_counts import (compile_report_record_counts,
    missing_report_record_counts,report_count_candidates)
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
