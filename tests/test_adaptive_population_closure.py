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

def _marker_case(quote, *, rows=None, headers=('订单号','金额','状态','发货')):
    cat=Catalog([])
    cat.sheets={'S1':Sheet('S1','订单.xlsx','流水',[headers,*(rows or [
        ('A',100,'取消','已发货'),('B',200,'取消','未发货'),
        ('C',300,'正常','已发货'),('D',400,'正常','未发货')])])}
    rules={'R':{'quote':quote,'phase':'scope_mapping','operation':'population'}}
    ds={'label':'订单明细','fields':{'order':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'order':'A','amount':'B'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    return cat,{'datasets':{'orders':ds},'population':{'dataset':'orders','keys':['order'],'where':True,'rules':[]}},rules


def _actual_orders(cat,scope):
    program=compile_scope(cat,scope,'2027-01')
    return {r.values['order']:int(r.values['amount']) for r in program._population_rows}


BOTH='本批订单明细中「状态」列值为「取消」且「发货」列值为「未发货」的行不参与核算。'


@pytest.mark.parametrize('join,expected',[
    ('且',{'A':100,'C':300,'D':400}),('并且',{'A':100,'C':300,'D':400}),
    ('或',{'C':300}),('或者',{'C':300}),
])
def test_literal_conditions_keep_their_boolean_meaning_and_replay(join,expected):
    cat,scope,rules=_marker_case(BOTH.replace('且',join))
    assert apply_literal_source_exclusions(cat,scope,rules)
    assert _actual_orders(cat,scope)==expected
    saved=deepcopy(scope)
    apply_literal_source_exclusions(cat,scope,rules)
    assert scope==saved and _actual_orders(cat,scope)==expected


def test_model_partial_skip_is_repaired_without_changing_other_source_rules():
    cat,scope,rules=_marker_case(BOTH)
    rules['other']={'quote':'「订单号」列值为「D」的行不参与核算。','phase':'scope_mapping'}
    src=scope['datasets']['orders']['sources'][0]
    unrelated={'column':'A','values':['D'],'reason':rules['other']['quote'],'rules':['other']}
    src['skip']=[{'column':'C','values':['取消'],'reason':'误以为一律取消','rules':['R']},deepcopy(unrelated)]
    apply_literal_source_exclusions(cat,scope,rules)
    assert _actual_orders(cat,scope)=={'A':100,'C':300}
    assert unrelated in src['skip']


@pytest.mark.parametrize('quote',[
    '「状态」列值为「取消」且未发货的行不参与核算。',
    '如果客户未回款，「状态」列值为「取消」的行不参与核算。',
    '「状态」列值为「取消」的行不参与核算，但已发货的除外。',
    '「状态」列值为「取消」的行不参与核算。例外：已发货的参与。',
    '假设「状态」列值为「取消」的行不参与核算。',
    '旧规则：「状态」列值为「取消」的行不参与核算。',
    '仅《其他订单.xlsx》中「状态」列值为「取消」的行不参与核算。',
    '「状态」列值为「取消」的行不参与核算；仅限未发货的订单。',
])
def test_qualified_marker_does_not_silently_filter_or_supply_confirmation(quote):
    from bonus_agent.adaptive_questions import confirmed_marker_evidence
    cat,scope,rules=_marker_case(quote)
    initial=deepcopy(scope)
    assert apply_literal_source_exclusions(cat,scope,rules)==[] and scope==initial
    assert not confirmed_marker_evidence(_confirmation_units(quote),'2027-01')


def _confirmation_units(quote):
    return {'A':{'file':'confirmed.md','where':'1','text':'本文件记录本批已取得的真实财务确认。适用于2027-01。待确认事项，以下列已经确认的内容为准。'},
            'B':{'file':'confirmed.md','where':'2','text':quote}}


def test_conditional_cannot_answer_unconditional_question_for_any_of_its_columns():
    from bonus_agent.adaptive_questions import confirmed_marker_evidence
    assert not confirmed_marker_evidence(_confirmation_units(BOTH),'2027-01')
    single='本批订单明细中「状态」列值为「取消」的行不参与核算。'
    proof=confirmed_marker_evidence(_confirmation_units(single),'2027-01')
    assert len(proof)==1 and proof[0]['quote']=='「状态」列值为「取消」的行不参与核算'


@pytest.mark.parametrize('headers',[('订单号','金额','状态','状态'),('订单号','金额','状态','去向')])
def test_ambiguous_or_missing_marker_column_is_an_atomic_binding_error(headers):
    quote=BOTH if headers[-1]=='去向' else '「状态」列值为「取消」的行不参与核算。'
    cat,scope,rules=_marker_case(quote,headers=headers)
    initial=deepcopy(scope)
    with pytest.raises(ProgramError) as caught:apply_literal_source_exclusions(cat,scope,rules)
    err=caught.value
    assert err.owner=='scope_mapping' and err.kind=='binding' and '订单.xlsx/流水' in str(err)
    assert 'R' in err.rules and scope==initial


@pytest.mark.parametrize('quote',[
    '金额为0.5元的记录不参与核算。','金额为0且状态为取消时不参与核算。',
    '例如金额为0，不参与核算。','未收金额为0的记录不参与核算。'])
def test_zero_filter_must_be_literal_and_on_the_exact_amount_field(quote):
    from bonus_agent.adaptive_compiler import validate_explicit_zero_exclusion
    cat,scope,rules=_marker_case(quote,rows=[('A',0,'正常','已发货'),('B',10,'正常','未发货')])
    p=compile_scope(cat,scope,'2027-01')
    validate_explicit_zero_exclusion(cat,scope,rules,p)
    with pytest.raises(ProgramError,match='零值'):
        validate_explicit_zero_exclusion(cat,scope,{'R':{'quote':'金额为0的记录不参与核算。'}},p)

def _grid_case(note,marked=0,amount_rule='筛选原始数据 | 销售金额为0，不计算'):
    cat=Catalog([])
    cat.blocks={'zero':{'text':amount_rule},'flag':{'text':note}}
    cat.sheets={'S1':Sheet('S1','销售.xlsx','订单',[('月份','销售金额','判断','发货'),('202701',marked,'剔除','已发货'),('202701',15,None,None)])}
    spec={'sheet':'S1','header_row':1,'columns':{'month':'A','amount':'B','exclude':'C'}}
    return cat,{'periods':['202701'],'source':{'sales':[spec]}}


def test_monthly_grid_admission_never_flattens_partially_supported_filters(monkeypatch):
    from bonus_agent import commission_grid as grid,commission_grid_review as dispatch
    for text in [
        '「判断」列值为「剔除」且「发货」列值为「未发货」的行不参与核算。',
        '「判断」列值为「剔除」的行不参与核算，但已发货的除外。',
        '「其他状态」列值为「剔除」的行不参与核算。',
    ]:
        cat,ix=_grid_case(text,100)
        state={}
        monkeypatch.setattr(grid,'discover',lambda *a:ix)
        assert dispatch.select_program(cat,'2027-01',state) is None
        assert '筛选' in state['monthly_grid_disabled']


def test_monthly_grid_distinguishes_zero_example_from_unconditional_marker():
    from bonus_agent import commission_grid as grid
    included='- 销售金额为 0 的行（包括判断为“剔除”的行）不参与核算，也不算作有出货的月份。'
    unconditional='本批销售明细中「判断」列值为「剔除」的行不参与核算。'
    for quote,amount,expected in [(included,0,True),(included,20,False),(included,-1,False),(unconditional,20,True)]:
        cat,ix=_grid_case(quote,amount)
        if expected:
            assert grid.grid_filter_values(cat,ix,quote,cat.blocks['zero']['text'])=={'剔除'}
        else:
            with pytest.raises(grid.Unsupported,match='销售.xlsx/订单!2'):
                grid.grid_filter_values(cat,ix,quote,cat.blocks['zero']['text'])
    with pytest.raises(grid.Unsupported):
        grid.grid_filter_values(cat,ix,unconditional,'销售金额为0.5元的记录不计算。')


def test_independent_physical_enumeration_catches_broken_combined_filter():
    cat,scope,rules,period,a,b,partitions=fixture(2027,3,12)
    scope['population']['where']['args'].pop()
    for sheet in cat.sheets.values():
        sheet.rows=[(*r,extra) for r,extra in zip(sheet.rows,['发货','已发货','未发货','已发货',
                                                             '已发货' if sheet.id=='S1' else '未发货'])]
    for s in scope['datasets']['detail']['sources']:s.pop('skip')
    rules['marker']['quote']='「判断」列值为「剔除」且「发货」列值为「未发货」的行不参与核算。'
    apply_literal_source_exclusions(cat,scope,rules)
    p=compile_scope(cat,scope,period)
    proof=verify_primary_population_membership(cat,scope,rules,period,p,partitions)
    assert proof and proof['required_eligible_rows_by_month']=={a:3,b:2}
    assert {r.values['id'] for r in p._population_rows}=={'A','B','D','E','F'}
    scope['datasets']['detail']['sources'][0]['skip']=[{'column':'D','values':['剔除'],'reason':'错误地只检查一个条件','rules':['marker']}]
    with pytest.raises(ProgramError) as err:
        verify_primary_population_membership(cat,scope,rules,period,compile_scope(cat,scope,period),partitions,allow_repair=True)
    assert err.value.details['missing_rows']==1


def test_broken_or_unsupported_filter_is_never_accepted_from_history():
    cat,scope,rules=_marker_case(BOTH)
    src=scope['datasets']['orders']['sources'][0]
    apply_literal_source_exclusions(cat,scope,rules)
    src['skip'][0]['all_of'][1]['values']=['已发货']
    initial=deepcopy(scope)
    with pytest.raises(ProgramError):apply_literal_source_exclusions(cat,scope,rules)
    assert scope==initial
    with pytest.raises(ProgramError):compile_scope(cat,scope,'2027-01')
    rules['R']['quote']='「状态」列值为「取消」且未发货的行不参与核算。'
    src['skip']=[{'column':'C','values':['取消'],'rules':['R'],'reason':'单条件'}]
    with pytest.raises(ProgramError,match='完整筛选'):apply_literal_source_exclusions(cat,scope,rules)


def test_review_samples_and_engine_see_the_same_composite_filter():
    from bonus_agent.adaptive_review_packets import mapping_relationship_context
    cat,scope,rules=_marker_case(BOTH)
    apply_literal_source_exclusions(cat,scope,rules)
    ds=scope['datasets']['orders']
    ds['relationships']=[{'fields':['order'],'target':'ref','target_fields':['key'],'cardinality':'optional_unique','rules':[]}]
    ref={'sources':[{'sheet':'S1','header_row':1,'columns':{'key':'A'}}]}
    review=mapping_relationship_context({'orders':ds},{'ref':ref},{},cat)
    sample=review['relationships'][0]['actual_physical_key_examples'][0]
    assert [pair['local']['raw'] for pair in sample['same_text_examples']]==['A','C','D']


@settings(max_examples=25,deadline=None)
@given(st.sampled_from(['且','或']),st.lists(st.tuples(st.integers(-999,999),
       st.sampled_from(['取消','正常',None]),st.sampled_from(['未发货','已发货',None])),min_size=1,max_size=12),
       st.booleans())
def test_source_order_sign_and_blank_cells_cannot_change_boolean_eligibility(join,values,swap):
    rows=[('base',1,None,None)]+[(str(i),amount,s,f) for i,(amount,s,f) in enumerate(values)]
    keep={'base':1}
    for i,(amt,s,f) in enumerate(values):
        tests=(s=='取消',f=='未发货')
        if not (all(tests) if join=='且' else any(tests)):keep[str(i)]=amt
    headers=('单据','金额','状态','发货')
    if swap:
        rows=[(i,v,f,s) for i,v,s,f in rows]
        headers=('单据','金额','发货','状态')
    cat,scope,rules=_marker_case(BOTH.replace('且',join),rows=rows,headers=headers)
    apply_literal_source_exclusions(cat,scope,rules)
    assert _actual_orders(cat,scope)==keep

@pytest.mark.parametrize("place",["where","literal","unbound","multi_rule","wrong_pair","valid_or"])
def test_an_earlier_partial_exclusion_must_not_override_the_full_clause(place):
    cat,scope,rules=_marker_case(BOTH)
    ds=scope['datasets']['orders']
    ds['fields']['state']={'kind':'text','nullable':True}
    ds['fields']['shipping']={'kind':'text','nullable':True}
    src=ds['sources'][0]
    src['columns'].update(state='C',shipping='D')
    pop=scope['population']
    pop['rules']=['R']
    first={'op':'ne','args':[{'field':'state'},'取消']}
    second={'op':'ne','args':[{'field':'shipping'},'未发货']}
    if place=='where':pop['where']={'op':'and','args':[True,first,second]}
    elif place=='literal':pop['where']={'op':'not','args':[{'op':'eq','args':['取消',{'field':'state'}]}]}
    elif place=='valid_or':pop['where']={'op':'or','args':[first,second]}
    else:
        rules['extra']={'phase':'scope_mapping','quote':'按订单编号统计。'}
        src['skip']=[{'column':'D' if place=='wrong_pair' else 'C',
                     'values':['已发货' if place=='wrong_pair' else '取消'],
                     'rules':{'multi_rule':['R','extra'],'wrong_pair':['R'],'unbound':[]}[place],'reason':BOTH}]
    before=deepcopy(scope)
    if place in ('multi_rule','wrong_pair'):
        with pytest.raises(ProgramError) as err:apply_literal_source_exclusions(cat,scope,rules)
        assert err.value.details['failure_code']=='source_marker_binding' and before==scope
        return
    apply_literal_source_exclusions(cat,scope,rules)
    assert _actual_orders(cat,scope)=={'A':100,'C':300,'D':400}
    if place=='valid_or':
        assert pop['where']==before['population']['where']
    saved=deepcopy(scope)
    apply_literal_source_exclusions(cat,scope,rules)
    assert scope==saved


def test_explicit_additional_filter_kept_and_authority_exception_never_hidden():
    from bonus_agent.adaptive_questions import confirmed_marker_evidence
    simple='「状态」列值为「取消」的行不参与核算。'
    units=_confirmation_units(simple)
    units['C']={'text':'「状态」列值为「取消」的行中，已发货订单除外。','file':'confirmed.md','where':'3'}
    assert not confirmed_marker_evidence(units,'2027-01')
    cat,scope,rules=_marker_case(BOTH)
    rules['extra']={'phase':'scope_mapping','quote':simple}
    apply_literal_source_exclusions(cat,scope,rules)
    assert _actual_orders(cat,scope)=={'C':300,'D':400}
    apply_literal_source_exclusions(cat,scope,rules)
    assert _actual_orders(cat,scope)=={'C':300,'D':400}

def test_formal_scope_gate_repair_records_actual_evidence_only_when_changed():
    from bonus_agent.adaptive_compiler import validate_scope_contract
    cat,scope,rules=_marker_case(BOTH)
    rules['R'].update(kind='policy',meaning='明细筛选',level='source',unit='U1')
    ds=scope['datasets']['orders']
    ds['fields']['state']={'kind':'text','nullable':True}
    src=ds['sources'][0]
    src['columns']['state']='C'
    src['skip']=[{'column':'C','values':['取消'],'reason':'误以为一律取消','rules':['R']}]
    scope['population']['where']={'op':'ne','args':[{'field':'state'},'取消']}
    scope['population']['rules']=['R']
    inventory={'sheets':{'S1':{'kind':'data'}}}
    events=[]
    p,proof=validate_scope_contract(cat,inventory,rules,'2027-01',scope,event=lambda *a:events.append(a))
    assert {r.values['order'] for r in p._population_rows}=={'A','C','D'}
    event,=events
    assert event[:2]==('scope_mapping/literal_exclusion_binding',True)
    assert event[2] in proof
    record=event[2]
    assert record['source_rules']=={'R':BOTH} and record['where_repaired']
    assert record['sources'][0]['location']=='订单.xlsx/流水!第1行'
    assert record['sources'][0]['before'][0]['column']=='C'
    assert [t['column'] for t in record['sources'][0]['after'][0]['all_of']]==['C','D']
    saved=deepcopy(scope)
    events.clear()
    p,_=validate_scope_contract(cat,inventory,rules,'2027-01',scope,event=lambda *a:events.append(a))
    assert not events and saved==scope
    assert sum(r.values['amount'] for r in p._population_rows)==800


def test_second_source_instruction_must_not_be_ignored_by_monthly_operator():
    from bonus_agent import commission_grid as grid
    active='本批销售明细中「判断」列值为「剔除」的行不参与核算。'
    cat,ix=_grid_case(active,100)
    cat.blocks['other']={'text':'「判断」列值为「调整」且「发货」列值为「未发货」的行不参与核算。'}
    with pytest.raises(grid.Unsupported,match='筛选'):
        grid.grid_filter_values(cat,ix,active,cat.blocks['zero']['text'])

def test_a_dated_marker_cannot_cover_a_different_or_wider_period():
    from bonus_agent.adaptive_questions import confirmed_marker_evidence
    text='本批2027年2月订单明细中「状态」列值为「取消」的行不参与核算。'
    cat,scope,rules=_marker_case(text)
    assert not confirmed_marker_evidence(_confirmation_units(text),'2027-01')
    assert apply_literal_source_exclusions(cat,scope,rules,period='2027-01~2027-02')==[]
    assert apply_literal_source_exclusions(cat,scope,rules,period='2027-01')==[]
    assert apply_literal_source_exclusions(cat,scope,rules,period='2027-02')==['R']
