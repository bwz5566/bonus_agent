from copy import deepcopy

import pytest

from bonus_agent.adaptive_material_disposition import context_source_options,validate_context_sources,normalize_redundant_context_producers
from bonus_agent.adaptive_compiler import _validate_data_use
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_core.engine.adaptive import ProgramError


def test_only_already_routed_rule_sheet_duplicate_data_disposition_is_removed():
    from bonus_agent.adaptive_material_disposition import routed_rule_sheet_evidence,normalize_routed_rule_sheet_context_proposals
    cat=Catalog([]);cat.sheets={
        'S1':Sheet('S1','制度.xlsx','计奖规则',[('项目','条件'),('有效订单','订单金额非零'),('客服','按名单份额分配'),('输出','人员金额表')]),
        'S2':Sheet('S2','名单.xlsx','本月名单',[('编号','姓名'),('1','甲')]),
        'S3':Sheet('S3','混合.xlsx','混合',[('编号','金额'),('A',100)]),
        'S4':Sheet('S4','新制度.xlsx','另一部门',[('备注','未曾识别的额外规则')])}
    inventory={'sheets':{'S1':{'kind':'rule'},'S2':{'kind':'data'},'S3':{'kind':'mixed'},'S4':{'kind':'rule'}}}
    units={uid:{'file':'制度.xlsx','where':f'计奖规则!{n}','text':text} for uid,n,text in
           [('U1',1,'项目 | 条件'),('U2',2,'有效订单 | 订单金额非零'),('U3',3,'客服 | 按名单份额分配'),('U4',4,'输出 | 人员金额表')]}
    proposals={'U1':{'disposition':'context','reason':'结构表头','clauses':[]},'U2':{'disposition':'operative','clauses':[{'quote':'订单金额非零'}]},
               'U3':{'disposition':'operative','clauses':[{'quote':'按名单份额分配'}]},'U4':{'disposition':'output','clauses':[{'quote':'人员金额表'}]}}
    rules={'U2:1':{'unit':'U2','phase':'scope_mapping','quote':'订单金额非零'},'U3:1':{'unit':'U3','phase':'roster','quote':'按名单份额分配'},
           'U4:1':{'unit':'U4','phase':'export','quote':'人员金额表'}}
    before=deepcopy((inventory,units,proposals,rules));proof=routed_rule_sheet_evidence(cat,inventory,units,proposals,rules)
    assert set(proof)=={'S1'} and proof['S1']['actual_nonempty_rows']==4
    assert proof['S1']['actual_rule_rows'][2]['actual_rule_owners']=={'U3:1':'roster'} and proof['S1']['actual_rule_rows'][-1]['actual_rule_owners']=={'U4:1':'export'}
    wrong={sid:{'reason':'模型误登记','covered_by':['source'],'rule_ids':['U2:1']} for sid in ('S1','S2','S3','S4','S999')}
    expected={k:v for k,v in wrong.items() if k!='S1'};changes=normalize_routed_rule_sheet_context_proposals(wrong,proof)
    assert wrong==expected and len(changes)==1 and changes[0]['datasets_and_rules_unchanged']
    assert (inventory,units,proposals,rules)==before
    assert not normalize_routed_rule_sheet_context_proposals(wrong,proof)
    # Partial, stale or misclassified material must never disappear through
    # this normalization. An actual additional rule row prevents the proof.
    for broken_units,broken_proposals,broken_rules in [(dict(units,U3={**units['U3'],'text':'旧份额规则'}),proposals,rules),
            (units,{k:v for k,v in proposals.items() if k!='U3'},rules),
            (units,proposals,{'U2:1':rules['U2:1']})]:
        assert not routed_rule_sheet_evidence(cat,inventory,broken_units,broken_proposals,broken_rules)
    cat.sheets['S1']=Sheet('S1','制度.xlsx','计奖规则',[*cat.sheets['S1'].rows,('新条款','另有金额例外')])
    assert not routed_rule_sheet_evidence(cat,inventory,units,proposals,rules)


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


def test_missing_or_wrong_supporting_proposal_uses_only_unique_current_actual_authority():
    from bonus_agent.adaptive_material_disposition import complete_unique_context_proposals,material_disposition_review_evidence
    cat=Catalog.__new__(Catalog);cat.sheets={
        'S1':Sheet('S1','现行预算.xlsx','预算',[('月份','部门','预算金额'),('202701','D1',100)]),
        'S2':Sheet('S2','历史底稿.xlsx','历史预算',[('月份','部门','预算金额'),('202612','D1',10)]),
        'S3':Sheet('S3','另一预算.xlsx','另一预算',[('月份','部门','预算金额'),('202701','D1',200)])}
    inv={'sheets':{s:{'kind':'data'} for s in cat.sheets}}
    data={'official':{'label':'预算','fields':{'m':{'kind':'month','nullable':False},'d':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False,'rules':['R1']}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'m':'A','d':'B','amount':'C'}}],'grain':{'kind':'unique','keys':['m','d'],'duplicates':'error'},'rules':['R1','M']}}
    rules={'R1':{'quote':'按《现行预算.xlsx》实际预算金额计算','phase':'reference_mapping'},'M':{'quote':'按月份部门匹配','phase':'roster'}}
    # A generic match rule alone cannot establish a supporting purpose.
    proposed={'S2':{'reason':'旧审核给出错误通用引用','covered_by':['official'],'rule_ids':['M']}}
    before=deepcopy(data);changes=complete_unique_context_proposals(cat,inv,data,rules,proposed)
    assert {x['sheet'] for x in changes}=={'S2','S3'} and all(x['requires_independent_source_purpose_review'] for x in changes)
    assert proposed['S2']['rule_ids']==proposed['S3']['rule_ids']==['R1'] and data==before
    evidence=material_disposition_review_evidence(cat,inv,data,rules,proposed)
    assert evidence['complete_material_disposition'] and evidence['independent_review_still_required']
    assert evidence['actual_required_data_sheets']==['S1','S2','S3']
    assert evidence['actual_supporting_sources']['S2']['actual_producers'][0]['actual_producer_authority']['R1']['quote']==rules['R1']['quote']
    assert not complete_unique_context_proposals(cat,inv,data,rules,proposed)
    mandatory={**rules,'X':{'quote':'必须读取《历史底稿.xlsx》实际预算','phase':'reference_mapping'}}
    pending={};complete_unique_context_proposals(cat,inv,data,mandatory,pending)
    assert 'S2' not in pending
    with pytest.raises(ProgramError,match='S2'): _validate_data_use(inv,data,complete=True,context_sources=validate_context_sources(cat,inv,data,mandatory,pending))
    # Two separately authorised possible producers are a real ambiguity, not
    # permission to pick the first table or compare a preferred amount.
    second=deepcopy(data['official']);second['sources'][0]['sheet']='S3';second['rules']=['R3'];second['fields']['amount']['rules']=['R3']
    data2={**data,'second':second};rules2={**rules,'R3':{'quote':'按《另一预算.xlsx》实际预算金额计算','phase':'reference_mapping'}}
    pending={};assert not complete_unique_context_proposals(cat,inv,data2,rules2,pending) and pending=={}


def test_redundant_key_citation_does_not_block_the_actual_recipient_source():
    cat=Catalog.__new__(Catalog);cat.sheets={
        'S1':Sheet('S1','已确认名单.xlsx','名单',[('月份','订单编号','客户经理1','实际比例'),('202701','A','甲','100%')]),
        'S2':Sheet('S2','旧报表.xlsx','旧名单',[('月份','订单编号','客户经理1','金额'),('202701','A','乙',99)]),
        'S3':Sheet('S3','其他键表.xlsx','订单键',[('月份','订单编号'),('202701','A')])}
    inv={'sheets':{s:{'kind':'data'} for s in cat.sheets}}
    keys={'month':{'kind':'month','nullable':False},'order':{'kind':'id','nullable':False}}
    key_cols={'month':'A','order':'B'}
    base={'fields':keys,'sources':[{'sheet':'S1','header_row':1,'columns':key_cols,'start_row':2,'end_row':2}],
          'grain':{'kind':'unique','keys':['month','order'],'duplicates':'error'},'rules':[]}
    actual={'fields':{**keys,'manager':{'kind':'text','nullable':True,'rules':['R1']},'share':{'kind':'text','nullable':True,'rules':['R1']}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{**key_cols,'manager':'C','share':'D'},'start_row':2,'end_row':2,
                    'row_scope':{'field':'month','window':'period','rules':['R2']}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'identical'},'rules':['R1','R2']}
    data={'key_view':base,'official':actual,'other_keys':{**deepcopy(base),'sources':[{**base['sources'][0],'sheet':'S3'}]}}
    rules={'R1':{'phase':'roster','quote':'《已确认名单.xlsx》D列文字中的人名与比例即客户经理的实际分配，C列客户经理1为实际姓名。'},
           'R2':{'phase':'roster','quote':'- 分配名单只取核算月的行。'}}
    proposed={'S2':{'reason':'含旧名单姓名和金额，不应假定相等','covered_by':['official','key_view'],'rule_ids':['R1','R2']}}
    with pytest.raises(ProgramError):validate_context_sources(cat,inv,data,rules,proposed)
    before=deepcopy(data);changes=normalize_redundant_context_producers(cat,inv,data,rules,proposed)
    assert data==before and proposed['S2']['covered_by']==['official'] and proposed['S2']['rule_ids']==['R1','R2']
    assert changes[0]['discarded_evidence_only_citations'][0]['kind']=='same_physical_key_only_projection'
    assert '不声明单元格或金额相等' in proposed['S2']['reason']
    assert validate_context_sources(cat,inv,data,rules,proposed)['S2']['not_a_value_equivalence_claim']
    assert not normalize_redundant_context_producers(cat,inv,data,rules,proposed)
    wrong={'S2':{**proposed['S2'],'covered_by':['official','other_keys']}}
    unchanged=deepcopy(wrong);assert not normalize_redundant_context_producers(cat,inv,data,rules,wrong) and wrong==unchanged
    mandatory={**rules,'direct':{'phase':'roster','quote':'必须读取《旧报表.xlsx》实际名单'}}
    required={'S2':{**proposed['S2'],'covered_by':['official','key_view']}}
    assert not normalize_redundant_context_producers(cat,inv,data,mandatory,required)
    with pytest.raises(ProgramError,match='直接义务'):validate_context_sources(cat,inv,data,mandatory,required)


@pytest.mark.parametrize('axis',['预算金额','计划收入','订单数量'])
def test_only_redundant_unlicensed_shared_value_axis_citation_is_removed(axis):
    cat=Catalog.__new__(Catalog);cat.sheets={
        'S1':Sheet('S1','本期业务.xlsx','本期',[('部门',axis),('D1',20)]),
        'S2':Sheet('S2','历史明细.xlsx','辅助',[('部门',axis,'成本金额'),('D1',5,4)]),
        'S3':Sheet('S3','其他汇总.xlsx','其他',[('部门',axis),('D1',18)]),
        'S4':Sheet('S4','实际成本.xlsx','成本',[('部门','成本金额'),('D1',9)])}
    inv={'sheets':{s:{'kind':'data'} for s in cat.sheets}}
    def dataset(sid,rule_ids):return {'fields':{'d':{'kind':'id','nullable':False},'v':{'kind':'money','nullable':False,'rules':rule_ids}},
        'sources':[{'sheet':sid,'header_row':1,'columns':{'d':'A','v':'B'}}],'grain':{'kind':'unique','keys':['d'],'duplicates':'error'},'rules':rule_ids}
    data={'authoritative':dataset('S1',['R1']),'unlicensed_alias':dataset('S3',[]),'distinct_value':dataset('S4',[])}
    rules={'R1':{'phase':'reference_mapping','quote':f'按《本期业务.xlsx》实际{axis}计算'}}
    proposed={'S2':{'reason':'仅用于追溯','covered_by':['authoritative','unlicensed_alias'],'rule_ids':['R1']}}
    before=deepcopy(data);changes=normalize_redundant_context_producers(cat,inv,data,rules,proposed)
    assert data==before and proposed['S2']['covered_by']==['authoritative']
    assert changes[0]['discarded_evidence_only_citations'][0]['kind']=='unsupported_duplicate_value_axis_citation'
    assert validate_context_sources(cat,inv,data,rules,proposed)['S2']['actual_producers'][0]['dataset']=='authoritative'
    wrong={'S2':{**proposed['S2'],'covered_by':['authoritative','distinct_value']}}
    assert not normalize_redundant_context_producers(cat,inv,data,rules,wrong)
    with pytest.raises(ProgramError):validate_context_sources(cat,inv,data,rules,wrong)
