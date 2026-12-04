from copy import deepcopy

import pytest

from bonus_agent.adaptive_material_disposition import context_source_options,validate_context_sources
from bonus_agent.adaptive_compiler import _validate_data_use
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_core.engine.adaptive import ProgramError


def test_supporting_source_needs_actual_field_overlap_and_direct_source_authority():
    cat=Catalog.__new__(Catalog);cat.sheets={
        'S1':Sheet('S1','经确认的预算.xlsx','预算',[('期间','部门','预算金额'),('202701','D1',100)]),
        'S2':Sheet('S2','历史预算.xlsx','历史',[('期间','部门','预算金额'),('202612','D1',10)]),
        'S3':Sheet('S3','员工主表.xlsx','人员',[('部门','员工编号','员工姓名'),('D1','E1','甲')])}
    inventory={'sheets':{s:{'kind':'data'} for s in cat.sheets}}
    data={'official':{'label':'预算','fields':{'m':{'kind':'month','nullable':False},'d':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False,'rules':['R:1']}},
         'sources':[{'sheet':'S1','header_row':1,'columns':{'m':'A','d':'B','amount':'C'}}],'grain':{'kind':'unique','keys':['m','d'],'duplicates':'error'},'rules':['R:1']}}
    rules={'R:1':{'quote':'按《经确认的预算.xlsx》本期预算金额计算','phase':'reference_mapping'}}
    proposed={'S2':{'reason':'当前明确选用本期确认预算，历史表仅供追溯','covered_by':['official'],'rule_ids':['R:1']}}
    proof=validate_context_sources(cat,inventory,data,rules,proposed);assert proof['S2']['not_a_value_equivalence_claim']
    assert context_source_options(cat,inventory,data,rules)['S2']['possible_actual_producers']
    # Real unbound employee master still blocks final source coverage.
    with pytest.raises(ProgramError,match='S3'):_validate_data_use(inventory,data,complete=True,context_sources=proof)
    fake={'S3':proposed['S2']}
    with pytest.raises(ProgramError,match='实际共同字段'):validate_context_sources(cat,inventory,data,rules,fake)
    changed=deepcopy(rules);changed['R:2']={'phase':'reference_mapping','quote':'必须读取《历史预算.xlsx》中的实际预算'}
    with pytest.raises(ProgramError,match='直接义务'):validate_context_sources(cat,inventory,data,changed,proposed)
    weak={'R:1':{'quote':'按部门匹配','phase':'reference_mapping'}}
    with pytest.raises(ProgramError,match='直接原文依据'):validate_context_sources(cat,inventory,data,weak,proposed)
    with pytest.raises(ProgramError):validate_context_sources(cat,inventory,data,rules,{'S1':proposed['S2']})


def test_generic_amount_header_cannot_dispose_a_different_business_source():
    cat=Catalog.__new__(Catalog);cat.sheets={
        'S1':Sheet('S1','当前库存.xlsx','库存',[('客户','金额'),('A',100)]),
        'S2':Sheet('S2','旧人员金额.xlsx','名单',[('客户','人员','金额'),('A','甲',10)])}
    inv={'sheets':{s:{'kind':'data'} for s in cat.sheets}}
    data={'stock':{'label':'库存','fields':{'c':{'kind':'id','nullable':False},'v':{'kind':'money','nullable':False,'rules':['R:1']}},'sources':[{'sheet':'S1','header_row':1,'columns':{'c':'A','v':'B'}}],'grain':{'kind':'unique','keys':['c'],'duplicates':'error'},'rules':['R:1']}}
    rules={'R:1':{'quote':'按《当前库存.xlsx》读取实际库存金额','phase':'reference_mapping'}}
    assert not context_source_options(cat,inv,data,rules)['S2']['possible_actual_producers']
    with pytest.raises(ProgramError):validate_context_sources(cat,inv,data,rules,{'S2':{'reason':'都含金额','covered_by':['stock'],'rule_ids':['R:1']}})
