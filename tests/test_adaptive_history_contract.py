from copy import deepcopy
from decimal import Decimal,localcontext

import pytest
from hypothesis import given,settings,strategies as st

from bonus_agent.adaptive_compiler import _compile_prefix,_empty_fragment,source_period_averages
from bonus_agent.adaptive_history import prepare_history_contract
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_core.engine.adaptive import ProgramError


def fixture(months=(100,200,300),other=None,with_history=True):
    cat=Catalog.__new__(Catalog);cat.blocks={};cat.tables={}
    fields={'month':{'kind':'month','nullable':False},'store':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}}
    headers=('月份','门店','出货金额')
    main=[headers,('202703','A',months[2]),('202703','B',200)]
    cat.sheets={'S1':Sheet('S1','transactions.xlsx','本期交易',main)}
    history=[('月份','门店','求和项:出货金额'),('202701','A',months[0]),('202702','A',months[1]),('202703','A',months[2]),('202702','B',0),('202703','B',200)]
    if with_history:cat.sheets['S2']=Sheet('S2','history.xlsx','实际历史',history)
    if other is not None:
        copy=deepcopy(history);copy[1]=('202701','A',other);cat.sheets['S3']=Sheet('S3','alternative.xlsx','另一来源',copy)
    scope={'datasets':{'main':{'label':'本期','fields':fields,'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','store':'B','amount':'C'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error'},'rules':[]}},'population':{'dataset':'main','keys':['month','store'],
        'where':{'op':'and','args':[{'op':'in_period','args':[{'field':'month'}]},{'op':'ne','args':[{'field':'amount'},0]}]},'rules':[]}}
    rules={'A:1':{'phase':'project_policy','quote':'按项目汇总出货金额','source':{'file':'rules','where':'1'},'unit':'A'},
           'B:1':{'phase':'coefficient_policy','quote':'月平均出货：门店本年1月到本月的出货金额合计 ÷ 该门店实际有出货的月份数。','source':{'file':'rules','where':'2'},'unit':'B'}}
    inventory={'sheets':{sid:{'kind':'data'} for sid in cat.sheets}}
    return cat,inventory,scope,rules


@settings(max_examples=20,deadline=None)
@given(prior1=st.integers(-300,300),prior2=st.integers(-300,300),current=st.integers(1,300))
def test_single_month_compiles_proven_history_and_nonzero_activity_months(prior1,prior2,current):
    cat,inv,scope,rules=fixture((prior1,prior2,current));reference={'datasets':{},'checks':[]}
    proof=prepare_history_contract(cat,inv,rules,'2027-03',scope,reference)
    assert proof and proof['actual_months']==['202701','202702','202703']
    assert proof['current_groups_verified']==2 and proof['sources'][0]['sheet']=='S2'
    old=deepcopy(reference);assert prepare_history_contract(cat,inv,rules,'2027-03',scope,reference)==proof and reference==old
    data={**scope['datasets'],**reference['datasets']};probe=_compile_prefix(cat,scope['datasets'],scope['population'],_empty_fragment(),'2027-03',calculate=False)
    metrics,covered=source_period_averages(cat,scope,rules,'2027-03',probe,history_binding=proof)
    assert covered=={'B:1'} and len(metrics)==1;mid=next(iter(metrics));fragment=_empty_fragment();fragment['metrics'].update(metrics)
    compiled=_compile_prefix(cat,data,scope['population'],fragment,'2027-03');b=compiled.basis()
    values={r['key_values']['store']:Decimal(str(r['metrics'][mid])) for r in b['projects'].values()}
    with localcontext() as ctx:
        ctx.prec=40
        expected=Decimal(prior1+prior2+current)/sum(bool(v) for v in (prior1,prior2,current))
        assert abs(values['A']-expected)<Decimal('1e-30') and values['B']==Decimal(200)


def test_history_conflicting_complete_sources_are_not_guessed():
    cat,inv,scope,rules=fixture(other=999)
    with pytest.raises(ProgramError) as exc:prepare_history_contract(cat,inv,rules,'2027-03',scope,{'datasets':{},'checks':[]})
    d=exc.value.details;assert d['failure_code']=='source_history_coverage' and exc.value.kind=='material'
    assert len(d['history_choice_options'])==2 and d['history_choice_example']['month']=='202701'
    cat.blocks['answer']={'authority':{'id':'real-fixture','kind':'question_answer','owner':'reference_mapping','value':d['history_choice_options'][1],'scope':'current','question':d['history_choice_marker']+'：实际选择'}}
    proof=prepare_history_contract(cat,inv,rules,'2027-03',scope,{'datasets':{},'checks':[]})
    assert proof['sources'][0]['sheet']=='S3' and proof['actual_financial_decision']['id']=='real-fixture'


def test_missing_history_requires_exact_actual_batch_answer():
    cat,inv,scope,rules=fixture(with_history=False)
    with pytest.raises(ProgramError) as e:prepare_history_contract(cat,inv,rules,'2027-03',scope,{'datasets':{},'checks':[]})
    d=e.value.details;assert d['missing_months']==['202701','202702'] and d['actual_material_conflict']
    cat.blocks['answer']={'authority':{'id':'q-real-fixture','kind':'question_answer','owner':'reference_mapping','value':d['confirmation_option'],'scope':'current','question':d['confirmation_marker']+'：请确认真实历史是否完整'}}
    r={'datasets':{},'checks':[]};proof=prepare_history_contract(cat,inv,rules,'2027-03',scope,r)
    assert proof['dataset']=='main' and proof['actual_financial_decision']['id']=='q-real-fixture' and not proof['generated']
    cat.blocks['answer']['authority']['question']='另一期间的历史出货确认'
    with pytest.raises(ProgramError,match='月份缺口'):prepare_history_contract(cat,inv,rules,'2027-03',scope,{'datasets':{},'checks':[]})


def test_generated_history_projection_does_not_confuse_extra_display_keys_with_its_actual_grain():
    cat,inv,scope,rules=fixture()
    cat.sheets['S2'].rows=[(*row,'订单号' if i==0 else 'same') for i,row in enumerate(cat.sheets['S2'].rows)]
    reference={'datasets':{},'checks':[]};proof=prepare_history_contract(cat,inv,rules,'2027-03',scope,reference)
    original=deepcopy(reference);did=proof['dataset'];aux=reference['datasets'][did]
    aux['fields']['order']={'kind':'id','nullable':False};aux['sources'][0]['columns']['order']='D'
    aux['grain']['keys']=['month','store','order'];normalized={}
    assert prepare_history_contract(cat,inv,rules,'2027-03',scope,reference,normalized_projection=normalized)==proof
    assert reference==original and normalized['removed_additional_columns']==['order']
    assert normalized['actual_grain']['keys']==[]
    # A changed original range/filter or unrelated actual obligations must
    # not be dropped as merely redundant identity metadata.
    for alteration in ('range','relationship'):
        bad=deepcopy(original);d=bad['datasets'][did]
        d['fields']['order']={'kind':'id','nullable':False};d['sources'][0]['columns']['order']='D'
        if alteration=='range':d['sources'][0]['start_row']=3
        else:d['relationships']=[{'fields':['order'],'target':'actual_other_dataset'}]
        with pytest.raises(ProgramError) as exc:prepare_history_contract(cat,inv,rules,'2027-03',scope,bad)
        assert exc.value.details['failure_code']=='source_history_contract_collision'
