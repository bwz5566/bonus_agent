"""Invariants across source renames, column order, denominator and payout boundaries."""
from decimal import Decimal as D,ROUND_HALF_UP
from types import SimpleNamespace
from hypothesis import given,settings,strategies as st
import pytest

from bonus_agent.award_sources import bind
from bonus_agent.award_planner import _trial
from bonus_agent.award_insights import answer
from bonus_agent.commission_sources import Sheet
from bonus_core.engine.adaptive import ProgramError
from bonus_core.engine.award_plan import build,calculate


def material(rows,columns,formats=None):
    sheet=Sheet('S1','f.xlsx','测试',rows,formats=formats)
    return bind(SimpleNamespace(sheets={'S1':sheet},tables={}),{'S1':dict(header=1,columns=columns)})


def plan(expr='round(S1.A*S1.B,2)'):
    return dict(main='S1',keys=['ROW'],where='True',outputs=['p'],sources=['R1'],digits=2,
                metrics={'p':dict(label='金额',expr=expr,sources=['R1'])})


def scaled_sources():
    sheets={'S1':Sheet('S1','a.xlsx','销售',[('余额（万元）','件数','分成比例'),(2,3,15)]),
            'S2':Sheet('S2','b.xlsx','对照',[('原值','对应金额（亿元）','费率（‰）'),(7,2,5)])}
    return bind(SimpleNamespace(sheets=sheets,tables={}),{
        'S1':dict(header=1,columns={'A':['余额（万元）','number','wan'],'B':['件数','number'],
                                    'C':['分成比例','percent_points']}),
        'S2':dict(header=1,columns={'A':['原值','number'],'B':['对应金额（亿元）','number','yi'],
                                    'C':['费率（‰）','number','permille']})})


@pytest.mark.parametrize('expr,source',[
    ('sum(S1.A)*10000','S1.A'),('sum(10000*S1.A)','S1.A'),
    ('IF(S1.A/0.0001 > 1000, 1, 0)','S1.A'),('round(abs(S1.A),2)*10000','S1.A'),
    ('get(S2.B,A=S1.B)*100000000','S2.B'),('S1.C/100','S1.C'),
    ('sum_by(S2.C,A=S1.B)*.001','S2.C'),('sum_by(S1.A,B=S1.B)*10000','S1.A'),
])
def test_repeated_unit_conversion_identifies_exact_formula_and_physical_column(expr,source):
    with pytest.raises(ProgramError) as caught:
        build(scaled_sources(),plan(expr),'202702',{'R1'})
    error=caught.value
    assert error.metric=='p' and error.owner=='project_policy'
    assert error.details['failure_code']=='possible_double_scale'
    assert error.details['binding']==source and error.details['stage']=='formula'


@pytest.mark.parametrize('expr',[
    'IF(sum(S1.A) < 10000, 0, 1)*10000','min(sum(S1.A),10000)',
    'S1.B*10000+S1.A*.01','get(S2.A,B=S1.A)*10000',
    'count_by(S1.A,B=S1.B)*10000','(sum(S1.A)/10000)*10000',
    'S1.C*100/100','S1.A/S1.A*10000','S1.A*S1.C*.02',
])
def test_normalized_units_do_not_taint_unrelated_quantities(expr):
    build(scaled_sources(),plan(expr),'202702',{'R1'})


@pytest.mark.parametrize('expr', [
    'S1.A*S1.B/100', 'S1.A*(S1.B/100)', 'sum(S1.A*S1.B)/100',
    'sum(S1.A/100*S1.B)', 'S1.A*S1.B*.01', '.01*S1.A*S1.B', 'S1.B*0.01*S1.A',
])
@pytest.mark.parametrize('value,kind,fmt', [
    ('25%', 'mixed', None), ('25%', 'number', None),
    (D('.25'), 'number', {(2,2): '0.0%'}), (25, 'percent_points', None),
])
def test_normalized_share_is_checked_on_either_side_of_the_price(expr,value,kind,fmt):
    data=material([('基数','份额'),(10000,value)],{'A':['基数','number'],'B':['份额',kind]},fmt)
    assert data.datasets['S1'].rows[0].values['B']==D('.25')
    with pytest.raises(ProgramError) as caught:
        build(data, plan(expr), '202702', {'R1':'按已核定的份额计算。另一个奖的费率为11%。'})
    assert caught.value.details['binding']=='S1.B' and caught.value.metric=='p'
    assert caught.value.details['sample']['cell'].endswith('B2')


@pytest.mark.parametrize('expr',['S1.A*S1.C*.01', 'S1.A*(S1.C/100)', '.01*S1.A*S1.C'])
def test_extra_rate_matches_a_cited_independent_rule(expr):
    data=scaled_sources()
    rule={'R1':'奖金为余额乘分成比例后，另按 1.00％ 计提。'}
    spec=plan(expr)
    program=build(data,spec,'202702',rule)
    assert calculate(program,spec)['pool']==30
    assert program.rate_checks['r1']['sources']==['R1']
    assert program.rate_checks['r1']['binding']=='S1.C'
    with pytest.raises(ProgramError):
        build(data,spec,'202702',{'R1':'比例为 0.1%，不超过 11%。','R2':rule['R1']})


def test_a_bare_number_or_one_formatted_cell_does_not_turn_the_column_into_a_ratio():
    for vals in [(25,40),('25%',40),(D('.25'),D('.4'))]:
        data=material([('分值',), (vals[0],), (vals[1],)],{'A':['分值','number']})
        build(data,plan('S1.A / 100'),'202702',{'R1'})
    data=material([('费率',),('6‰',)],{'A':['费率','number']})
    with pytest.raises(ProgramError):
        build(data,plan('S1.A / 1000'),'202702',{'R1':'抽取份额1%。'})


def test_extra_rate_review_cannot_clip_a_different_rate_or_quote_a_question():
    from bonus_agent.award_planner import _rates_verified
    from bonus_core.data.numeric import states_rate
    rule='销售另按1%，采购按11%提取。'
    assert states_rate(rule,D('.01'),quote='销售另按1%')
    assert not states_rate(rule,D('.01'),quote='1%提取')
    assert states_rate('额外费率，1.0％适用于本组。',D('.01'))
    assert states_rate('本次另计千分之一',D('.001'))
    assert not states_rate('百分之一十、11%、0.1%、-1%、1‰',D('.01'))
    data={'rate_checks':{'r1':dict(sources=['q1'],factor='0.01')},'rules':{},
          'answers':{'q1':dict(question='另按1%吗？',answer='仅按名单分配')}}
    assert not _rates_verified(data,{'checked_rates':{'r1':dict(source='q1',quote='另按1%')}})


def test_normalized_source_is_traced_through_grouped_and_constant_metrics():
    spec=plan('round(converted*0.025,2)')
    for name,expr in [('converted','net*factor'),('net','sum(S1.A)'),('factor','10000')]:
        spec['metrics'][name]=dict(label=name,expr=expr,sources=['R1'])
    with pytest.raises(ProgramError) as caught:
        build(scaled_sources(),spec,'202702',{'R1'})
    assert caught.value.metric=='converted' and caught.value.details['binding']=='S1.A'


@settings(max_examples=45,deadline=None)
@given(st.integers(-100000,100000),st.integers(0,100),st.booleans(),
       st.sampled_from(['本币净额','Base','合格产值']),st.sampled_from(['text','format','points']))
def test_column_and_unit_changes(cents,pct,flip,header,encoding):
    amt=D(cents)/100
    ratio={'text':str(pct)+'%','points':pct,'format':D(pct)/100}[encoding]
    kind='percent_points' if encoding=='points' else 'percent'
    columns=[(header,'number',amt),('适用率',kind,ratio)]
    if flip:columns.reverse()
    data=material([tuple(c[0] for c in columns),tuple(c[2] for c in columns)],
                  {c:[item[0],item[1]] for c,item in zip('AB',columns)},
                  {(2,1 if flip else 2):'0.00%'} if encoding=='format' else {})
    spec=plan()
    result=calculate(build(data,spec,'202702',{'R1'}),spec)
    assert result['pool']==(amt*pct/100).quantize(D('.01'),rounding=ROUND_HALF_UP)


def test_percent_points_and_percent_refuse_double_scale_and_ambiguous_numerics():
    for raw,kind,fmt in [(25,'percent','0.0'),('25%','percent_points','General'),(0.25,'percent_points','0%')]:
        with pytest.raises(ProgramError):
            material([('数据',),(raw,)],{'A':['数据',kind]},{(2,1):fmt})
    data=material([('数据',),(25,)],{'A':['数据','number']})
    assert data.datasets['S1'].rows[0].values['A']==25


def test_independent_award_requires_recorded_units_for_changed_numeric_inputs():
    from bonus_agent.award_sources import attach_award_units

    for header, kind, value, target in [
            ("提成率（%）","number",5,D(".05")), ("提成率（%）","number","5%",D(".05")),
            ("份额（‰）","mixed",5,D(".005")), ("份额（‰）","mixed","不计奖","不计奖"),
            ("金额（万元）","number",5,D(50000)), ("金额（万元）","number","5元",D(5))]:
        src=Sheet("S1","source.xlsx","明细",[(header,),(value,)])
        cat=SimpleNamespace(sheets={"S1":src},tables={})
        before={"bindings":{"S1":dict(header=1,columns={"A":[header,kind]})}}
        draft=attach_award_units(before)
        assert draft==attach_award_units(draft)
        assert len(before["bindings"]["S1"]["columns"]["A"])==2
        result=bind(cat,draft["bindings"])
        assert result.datasets["S1"].rows[0].values["A"]==target
        if value==5:
            with pytest.raises(ProgramError, match="旧方案"):
                bind(cat,before["bindings"])
        draft["bindings"]["S1"]["columns"]["A"][2]="yi"
        with pytest.raises(ProgramError, match="表头"):
            bind(cat,draft["bindings"])
    for heading in ("结算金额（元）","参与份额（‰）"):
        with pytest.raises(ProgramError, match="表头"):
            material([(heading,),(5,)],{"A":[heading,"percent_points"]})


def test_reject_recounted_subtotals_before_running():
    data=material([('数据',),(25,)],{'A':['数据','number']})
    p=plan('S1.A')
    p['metrics'].update(other=dict(label='另项',expr='S1.A*2',sources=['R1']),
                        total=dict(label='两个组成合起来',expr='p+other',sources=['R1']))
    p['outputs'].extend(['other','total'])
    with pytest.raises(ProgramError,match='重复引用'):
        build(data,p,'202702',{'R1'})


def test_row_and_group_are_not_interchangeable():
    data=material([('批号','金额'),('x',25),('x',25)],{'A':['批号','text'],'B':['金额','number']})
    p=plan('sum(S1.B)')
    binding={k:p.pop(k) for k in ('main','keys')}
    binding['keys']=['A']
    goal={'mode':'summary','outputs':['金额'],'grain':'row'}
    with pytest.raises(ProgramError,match='逐行核算'):
        _trial(data,binding,goal,p,'202702',{'R1'})
    goal['grain']='group'
    _,result=_trial(data,binding,goal,p,'202702',{'R1'})
    assert result['pool']==50


@pytest.mark.parametrize('expr',["__import__('os')","S1.A.__class__","[i for i in []]","(lambda x:x)(0)","open('a')","1e309"])
def test_user_text_cannot_execute(expr):
    data=material([('数据',),(25,)],{'A':['数据','number']})
    with pytest.raises(ProgramError):build(data,plan(expr),'202702',{'R1'})


def test_insights_use_actual_evidence():
    data=material([('类型','金额'),('x',25),('y',0)],{'A':['类型','text'],'B':['金额','number']})
    p=plan('S1.B')
    p['metrics']['kind']=dict(label='种类',expr='S1.A',sources=['S1'])
    p['checks']=[dict(message='不可空',expr='not is_missing(kind)',sources=['R1'])]
    basis=calculate(build(data,p,'202702',{'S1','R1'}),p)
    state={'basis_view':basis,'period':'202702','adaptive_basis_contract':{'parts':{'formula':p}}}
    assert '25.00' in answer(state,'按种类汇总')
    assert '1 个' in answer(state,'哪些明细为零')
    assert 'f.xlsx' in answer(state,next(iter(basis['projects'])))
    assert '没有改变' in answer(state,'改成 12345 元')
    assert basis['pool']==25


def test_recipient_labels_cannot_turn_an_unassigned_category_into_a_person():
    from bonus_agent import case as cs
    state = {"basis_view": {"projects": {}, "totals": {}}, "period": "202610"}
    # Names are intentionally misleading. Only the explicit destination decides.
    data = {"people": [
        dict(name="甲（待分配组）", id="A", raw="11", amount="11", destination="person"),
        dict(name="小林", id="B", raw="20", amount="20", destination="pending")]}
    personal = answer(state, "人员汇总", data)
    assert "甲（待分配组）" in personal and "11.00" in personal and "小林" not in personal
    pending = answer(state, "待分配汇总", data)
    assert "小林" in pending and "20.00" in pending and "甲（待分配组）" not in pending
    assert "待分配类别" in answer(state, "小林", data)
    data["people"][1].pop("destination")
    with pytest.raises(cs.ConfirmError, match="去向"):
        answer(state, "人员汇总", data)


def test_member_formula_is_evaluated_before_group_sum_and_rounding():
    data=material([('工号','计件数','价值'),('AX',2,5.05),('AX',4,1.21),('BY',5,3.345)],
                  {'A':['工号','text'],'B':['计件数','number'],'C':['价值','number']})
    p=plan('round(sum(raw),2)')
    p['keys']=['A']
    p['metrics'].update(rate=dict(label='费率',expr='0.06',sources=['R2']),
                        raw=dict(label='逐笔原值',expr='S1.B*S1.C*rate',sources=['R3']))
    program=build(data,p,'202702',{'R1','R2','R3'})
    result=calculate(program,p)
    assert result['pool']==D('1.90')
    assert [r['alloc'] for r in result['projects'].values()]==[D('.90'),D('1.00')]
    assert set(program.metrics['p']['rules'])=={'R1','R2','R3'}
    assert 'raw' not in program.metrics
    assert any(q['selected']==2 for q in result['trace_pool'].values())


def test_member_formula_rejects_recursive_or_ambiguous_aggregation():
    data=material([('工号','计件数'),('AX',2),('AX',3)],{'A':['工号','text'],'B':['计件数','number']})
    p=plan('sum(raw)')
    p['keys']=['A']
    p['metrics']['raw']=dict(label='循环',expr='raw * 2',sources=['R1'])
    with pytest.raises(ProgramError,match='循环'):
        build(data,p,'202702',{'R1'})
    p['metrics']['raw']['expr']='sum(S1.B)'
    with pytest.raises(ProgramError,match='嵌套'):
        build(data,p,'202702',{'R1'})
