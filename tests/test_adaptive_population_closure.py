from copy import deepcopy

from hypothesis import given,settings,strategies as st
import pytest

from bonus_agent.adaptive_compiler import _compile_prefix,_empty_fragment,apply_literal_source_exclusions,validate_primary_source_month_partitions
from bonus_agent.adaptive_population_closure import verify_primary_population_membership
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_core.engine.adaptive import ProgramError


def fixture(year,lo,amount):
    a=f'{year}{lo:02d}';b=f'{year}{lo+1:02d}';period=f'{year}-{lo:02d}~{year}-{lo+1:02d}'
    cat=Catalog([])
    header=('月份','订单','订单金额(本位币)','判断')
    cat.sheets={'S1':Sheet('S1','part-a.xlsx','明细',[header,(a,'A',amount,1),(a,'B',-amount,None),(a,'C',0,None),(a,'D',amount,'剔除')]),
                'S2':Sheet('S2','part-b.xlsx','明细',[header,(b,'E',amount,None),(b,'F',-amount,2),(b,'G',0,None),(b,'H',amount,'剔除')])}
    quotes={'period':f'本目录仅包含实际材料。核算期间为 {period}。','partition':f'两份订单明细文件覆盖互斥的月份：{lo}月、{lo+1}月。原始表头和全部物理行保留；不要重复导入相同订单数据。',
            'zero':'筛选原始数据 | 订单金额为0，不计算','marker':'「判断」列值为「剔除」的行不参与核算；即使订单金额不为0也排除。'}
    rules={k:{'quote':v,'phase':'scope_mapping','operation':'population'} for k,v in quotes.items()}
    fields={'month':{'kind':'month','nullable':False},'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False},'flag':{'kind':'text','nullable':True}}
    sources=[{'sheet':k,'header_row':1,'columns':{'month':'A','id':'B','amount':'C','flag':'D'}} for k in cat.sheets]
    guard={'op':'in_period','args':[{'field':'month'}]};zero={'op':'ne','args':[{'field':'amount'},0]}
    where={'op':'and','args':[guard,zero,{'op':'eq','args':[{'field':'month'},b]}]}
    scope={'datasets':{'detail':{'label':'订单明细','fields':fields,'sources':sources,'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':list(rules)}},
           'population':{'dataset':'detail','keys':['month','id'],'where':where,'rules':list(rules)}}
    apply_literal_source_exclusions(cat,scope,rules)
    partitions=validate_primary_source_month_partitions(cat,scope,rules);assert partitions
    return cat,scope,rules,period,a,b,partitions


def compile_scope(cat,scope,period):return _compile_prefix(cat,scope['datasets'],scope['population'],_empty_fragment(),period,allow_unbound=True)


@settings(max_examples=18,deadline=None)
@given(st.integers(2025,2040),st.integers(1,11),st.integers(1,30000))
def test_full_material_membership_detects_literal_month_narrowing_and_repairs_only_proved_term(year,lo,amount):
    cat,scope,rules,period,a,b,partitions=fixture(year,lo,amount)
    p=compile_scope(cat,scope,period);assert len(p._population_rows)==2
    with pytest.raises(ProgramError) as error:verify_primary_population_membership(cat,scope,rules,period,p,partitions)
    assert error.value.details['failure_code']=='source_population_membership_mismatch' and error.value.details['missing_rows']==2
    proof=verify_primary_population_membership(cat,scope,rules,period,p,partitions,allow_repair=True)
    assert proof['normalized_month_predicate'] and proof['required_eligible_rows_by_month']=={a:2,b:2}
    p=compile_scope(cat,scope,period);checked=verify_primary_population_membership(cat,scope,rules,period,p,partitions)
    assert checked['required_row_identity_digest']==checked['actual_row_identity_digest'] and len(p._population_rows)==4
    assert {r.values['id'] for r in p._population_rows}=={'A','B','E','F'}  # includes negative and numeric marker


def test_membership_never_removes_unknown_real_eligibility_or_repairs_unproven_other_filter():
    cat,scope,rules,period,a,b,partitions=fixture(2027,3,12)
    original=deepcopy(scope);real=deepcopy(rules);real['other']={'quote':'只核算4月的订单。','phase':'scope_mapping','operation':'population'}
    p=compile_scope(cat,scope,period);assert verify_primary_population_membership(cat,scope,real,period,p,partitions,allow_repair=True) is None and scope==original
    real=deepcopy(rules);real['period']['quote']+='；只计算已经验收的订单。'
    assert verify_primary_population_membership(cat,scope,real,period,p,partitions,allow_repair=True) is None and scope==original
    uncertain=deepcopy(partitions);uncertain['partition']['quote']=uncertain['partition']['quote'].replace('原始表头和全部物理行保留；','')
    assert verify_primary_population_membership(cat,scope,rules,period,p,uncertain,allow_repair=True) is None and scope==original
    # Removing a month-only predicate cannot repair an earlier erroneous
    # physical skip. Do not claim success or guess away that actual skip.
    scope['datasets']['detail']['sources'][0]['skip'].append({'column':'B','values':['A'],'reason':'错误的模型附加筛选','rules':['marker']})
    p=compile_scope(cat,scope,period)
    with pytest.raises(ProgramError) as error:verify_primary_population_membership(cat,scope,rules,period,p,partitions,allow_repair=True)
    assert error.value.details['missing_rows']==2 and scope['population']['where']==original['population']['where']
