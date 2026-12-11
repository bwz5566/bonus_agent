from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import preflight_rule_candidate
from bonus_agent.adaptive_object_plan import source_plan,verify_source_plan
from bonus_agent.adaptive_source_recovery import accepted_source_audit_units,narrow_source_audit_packet
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_core.engine.adaptive import ProgramError


def rule(quote,phase='project_policy',effect=None):
    return {'quote':quote,'phase':phase,'source':{'file':'policy.md','where':'2'},**({'source_effect':effect} if effect else {})}


def case(label):
    cat=Catalog([]);cat.sheets={'S1':Sheet('S1','orders.xlsx',label,[('业务编码','客户编码'),('01','A')]),
        'S2':Sheet('S2','detail.xlsx','明细流水',[('流水编码','业务编码'),('01','01')]),
        'S3':Sheet('S3','person.xlsx','人员',[('身份编号','姓名'),('P1','甲')])}
    inv={'sheets':{sid:{'kind':'data'} for sid in cat.sheets}}
    manifest=f'| 表名 | 字段 | 唯一键 |\n| --- | --- | --- |\n| {label} | 业务编码、客户编码 | 业务编码 |\n| 明细流水 | 流水编码、业务编码 | 流水编码 |\n| 人员 | 身份编号、姓名 | 身份编号 |'
    rules={'A':rule(f'先在{label}层计算奖励'), 'B':rule('再按人员身份汇总发放','roster'),
        'C':rule(f'每个{label}分别汇总明细流水；没有符合条件的明细时，净额为0。'),
        'D':rule(manifest,'reference_mapping','physical_schema_manifest')}
    def ds(sid,fields,key):return {'fields':{k:{'kind':'id'} for k in fields},'sources':[{'sheet':sid,'header_row':1,'start_row':2,'columns':dict(zip(fields,('A','B')))}],
                                    'grain':{'kind':'unique','keys':[key],'duplicates':'error'}}
    scope={'datasets':{'business':ds('S1',['key','client'],'key'),'detail':ds('S2',['row','key'],'row'),'roster':ds('S3',['person','name'],'person')},
           'population':{'dataset':'business','keys':['key'],'where':True,'rules':[]}}
    return cat,inv,rules,scope


@pytest.mark.parametrize('label',['订单','合同','服务工单','制造批次','交付任务'])
def test_primary_plan_crosses_phase_and_checks_dynamic_physical_grain(label):
    cat,inv,rules,scope=case(label);before=deepcopy(scope)
    plan=verify_source_plan(cat,inv,rules,scope)
    assert scope==before and plan['exact_primary_object']['sheet']=='S1'
    assert plan['exact_primary_object']['entity']==label and plan['exact_primary_object']['keys']==['业务编码']
    assert 'B' in {r['rule'] for r in plan['calculation_order']}
    for wrong,key in [('detail','row'),('roster','person')]:
        candidate=deepcopy(scope);candidate['population'].update(dataset=wrong,keys=[key])
        with pytest.raises(ProgramError,match='选错基础对象') as err:verify_source_plan(cat,inv,rules,candidate)
        assert err.value.details['expected_physical_sheet']=='S1'
    candidate=deepcopy(scope);candidate['datasets']['detail']['grain']['kind']='detail'
    with pytest.raises(ProgramError,match='唯一键结构') as err:verify_source_plan(cat,inv,rules,candidate)
    assert err.value.dataset=='detail'


def test_conflicting_primary_declarations_and_unproven_physical_names_are_not_guessed():
    cat,inv,rules,scope=case('合同');rules['E']=rule('先在人员层计算奖励')
    assert 'exact_primary_object' not in source_plan(cat,inv,rules)
    rules.pop('E');rules.pop('D')
    assert 'exact_primary_object' not in source_plan(cat,inv,rules)


def test_only_valid_independent_units_are_retained_and_failed_units_are_reissued():
    units={'A':{'file':'policy.md','where':'1','text':'名单尚未确认时保留角色金额。'},
           'B':{'file':'policy.md','where':'2','text':'报表中单列待分配金额。'}}
    def item(q):return {'disposition':'operative','reason':'原文实际义务','clauses':[{'quote':q,'meaning':q,'level':'person','operation':'assignment','kind':'policy'}]}
    raw={'units':{'A':item('名单尚未确认时保留角色金额'), 'B':item('错误引文')}};original=deepcopy(raw)
    accepted,failed=accepted_source_audit_units(units,raw,preflight_rule_candidate)
    assert raw==original and set(accepted)=={'A'} and set(failed)=={'B'}
    packet={'period':'2026-09','units':units,'program_verified_source_effects':{'version':'v','units':{'A':[1],'B':[2]}},
            'program_observed_literal_formulas':{'A':['a'],'B':['b']}}
    reduced=narrow_source_audit_packet(packet,{'B':units['B']})
    assert set(reduced['units'])=={'B'} and reduced['program_verified_source_effects']['units']=={'B':[2]}
    assert reduced['program_observed_literal_formulas']=={'B':['b']}
    assert set(packet['units'])=={'A','B'}
