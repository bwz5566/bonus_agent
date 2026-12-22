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


def test_final_delivery_uses_the_answer_not_the_question_or_previous_exclusions():
    from bonus_agent.award_sources import delivery_evidence
    ev=SimpleNamespace(notes={},answers={},context={},where={'R8':'制度 / 第8条'},
        sources={'R8':'总额审核通过后，按人汇总。只出表不执行付款。'})
    assert delivery_evidence(ev)['required']['location']=='制度 / 第8条'
    ev.notes={'text':'本次无需输出个人明细。'}
    assert delivery_evidence(ev)['excluded']['source']=='request'
    ev.answers={'q2':{'question':'无需输出个人明细？','answer':'按人员汇总奖金。'}}
    assert delivery_evidence(ev)['required']['source']=='q2'
    ev.notes={}
    ev.answers={'q2':{'question':'确认后给出每人合计','answer':'另案处理'}}
    ev.context={'R8':'q2'}
    assert not delivery_evidence(ev)
    ev.context={}
    ev.sources['R9']='确认后不生成个人明细'
    assert set(delivery_evidence(ev))=={'required','excluded'}


@pytest.mark.parametrize('text',[
    '确认后个人奖金由财务另行汇总。','确认后是否输出每人金额？','示例：审批后输出个人汇总。',
    '□总额确认后给出每人合计','仅按员工分别计奖。确认后执行付款。','退款确认后汇总客户金额。',
    '另一个奖在审批后输出每人合计。','暂不生成个人明细，待总额确认后付款。'])
def test_payment_and_examples_do_not_imply_a_personal_report(text):
    from bonus_agent.award_sources import delivery_evidence
    ev=SimpleNamespace(notes={},answers={},context={},where={},sources={'R1':text})
    assert not delivery_evidence(ev)


def test_reduced_sum_must_keep_every_independent_award_and_the_same_scope():
    from bonus_agent.award_planner import _reduced_sum
    before=dict(mode='summary',outputs=['基数','计提','津贴'],reason='原判',tables=['S1'],rules=['R1'])
    after={**before,'outputs':['计提','津贴'],'reason':'只展示基数'}
    graph={'outputs':['base','pay','other'],'metrics':dict(
        base=dict(label='基数'),pay=dict(label='计提'),other=dict(label='津贴'))}
    def revision(target, pairs=(('base','pay'),)):
        return _reduced_sum(before,target,graph,pairs)
    assert revision(after)['keep']==['pay','other']
    assert not revision(after,())
    assert not revision(before)
    for update in [dict(outputs=['计提']),dict(outputs=['基数','津贴']),dict(outputs=['津贴','计提']),
                   dict(outputs=['计提','新奖']),dict(mode='direct'),dict(rules=['R2']),dict(tables=['S2']),
                   dict(grain='group',group_by=['门店'])]:
        assert not revision({**after,**update})
    graph['metrics']['other']['label']='计提'
    assert not revision(after)
    assert graph['outputs']==['base','pay','other']


def test_recompile_context_requires_the_same_columns_and_active_rules():
    from bonus_agent.award_planner import _formula_recheck, _reduced_sum
    original=dict(mode='summary',grain='group',group_by=['门店','品类'],rules=['R1'],
                  tables=['S1'],outputs=['收入','奖金'])
    revised={**original,'group_by':['门店'],'rules':['R1','R2'],'outputs':['奖金']}
    columns=dict(main='S1',keys=['A','B'],bindings={'S1':{'header':2}})
    current={**columns,'keys':['A']}
    formula=dict(outputs=['base','bonus'],metrics={'base':dict(label='收入'),'bonus':dict(label='奖金')})
    deps=[('base','bonus')]
    assert not _reduced_sum(original,revised,formula,deps)
    def check(goal=revised,mapping=current):
        return _formula_recheck(original,goal,columns,mapping,formula,deps)
    hint=check()
    assert hint['added_rules']==['R2'] and hint['removed']==['收入']
    assert hint['previous_keys']==['A','B'] and hint['current_keys']==['A']
    for delta in [dict(mode='direct'),dict(rules=['R2']),dict(tables=['S2']),dict(outputs=['收入'])]:
        assert not check({**revised,**delta})
    assert not check(mapping={**current,'bindings':{'S1':{'header':3}}})
    assert not check(mapping={**current,'main':'S2'})


def material(rows,columns,formats=None):
    sheet=Sheet('S1','f.xlsx','测试',rows,formats=formats)
    return bind(SimpleNamespace(sheets={'S1':sheet},tables={}),{'S1':dict(header=1,columns=columns)})


def plan(expr='round(S1.A*S1.B,2)'):
    return dict(main='S1',keys=['ROW'],where='True',outputs=['p'],sources=['R1'],digits=2,
                metrics={'p':dict(label='金额',expr=expr,sources=['R1'])})


@pytest.mark.parametrize('outer,inner,eligible',[
    ('sum(bonus)','round(min(IF(net>=120, net*0.075, 0),36),2)',True),
    ('SUM(bonus)','net',True),
    ('avg(bonus)','net',False),('sum(bonus)*2','net',False),
    ('sum(bonus * 2)','net',False),('sum(bonus)','avg(S1.B)',False),
    ('sum(bonus)','net * S1.B',False),('sum(bonus)','net + avg(S1.B)',False),
    ('sum(bonus)','net + unknown',False),('sum(bonus)','net + bonus',False),
    ('sum(bonus)','net + p',False),
])
def test_nested_aggregate_stays_invalid_and_only_a_group_total_can_be_retried(outer,inner,eligible):
    from bonus_agent.award_planner import _group_output_alias
    data=material([('组','基数'),('X',130),('X',-10),('Y',119)],
                  {'A':['组','text'],'B':['基数','number']})
    goal=dict(grain='group',group_by=['组'],outputs=['金额'])
    spec={**plan(outer),'keys':['A']}
    def metric(expr):
        return dict(label='中间值',expr=expr,sources=['R1'])
    spec['metrics'].update(net=metric('sum(S1.B)'),bonus=metric(inner))
    with pytest.raises(ProgramError) as err:
        build(data,spec,'202612',{'R1','S1'})
    exc=err.value
    assert exc.metric=='p' and exc.details['failure_code']=='nested_group_aggregate'
    assert _group_output_alias(goal,spec,exc)==('bonus' if eligible else None)
    if not eligible:
        return
    assert spec['metrics']['p']['expr']==outer
    for change in [dict(grain='row'),dict(group_by=[]),dict(outputs=['金额','补贴'])]:
        assert _group_output_alias({**goal,**change},spec,exc) is None
    for change in [dict(outputs=['net']),dict(outputs=['p','bonus']),dict(person='bonus'),dict(person='p'),
                   dict(checks=[{'expr':'p>0'}]),dict(metrics={**spec['metrics'],'other':metric('p+1')}),
                   dict(metrics={**spec['metrics'],'p':metric('sum(net)')})]:
        assert _group_output_alias(goal,{**spec,**change},exc) is None
    assert _group_output_alias(goal,spec,ProgramError(str(exc),metric='p')) is None


def _direct(rows, *, group=False, digits=2, overrides=()):
    from bonus_agent.award_report import settle
    data=material([('单号','计奖额','归属人'),*rows],
                  {'A':['单号','text'],'B':['计奖额','number'],'C':['归属人','text']})
    spec=plan('sum(S1.B)/1000' if group else 'S1.B/1000')
    spec.update(person='owner',keys=['A'] if group else ['ROW'],digits=digits)
    spec['metrics']['owner']=dict(label='归属人',expr='S1.C',sources=['S1'])
    program=build(data,spec,'202612',{'R1','S1'})
    basis=calculate(program,spec)
    return program,basis,settle(program,basis,spec,overrides),spec


@settings(max_examples=32,deadline=None)
@given(st.lists(st.tuples(st.integers(-5000,5000),st.sampled_from(['001','002','A-3'])),min_size=1,max_size=14),
       st.integers(0,3))
def test_direct_totals_use_display_precision_without_rounding_each_contribution(items,digits):
    from collections import defaultdict
    rows=[(str(i),n,pid) for i,(n,pid) in enumerate(items)]
    from bonus_agent.award_report import direct_population
    program,basis,result,spec=_direct(rows,digits=digits)
    amounts=defaultdict(lambda:D(0))
    for n,pid in items:amounts[pid]+=D(n)/1000
    def rounded(value):return value.quantize(D(1).scaleb(-digits),rounding=ROUND_HALF_UP)
    expected={pid:rounded(value) for pid,value in amounts.items()}
    assert direct_population(program,basis,spec)==dict(
        objects=len(items),distinct_ids=len(amounts),zero_objects=sum(n==0 for n,_ in items),
        only_zero_ids=len(set(amounts)-{pid for n,pid in items if n}))
    assert {x['id']:x['amount'] for x in result['people']}==expected
    assert basis['sums']['alloc']==sum(amounts.values())
    assert basis['pool']==basis['totals']['奖金合计']==rounded(sum(amounts.values()))
    assert result['allocated']==sum(expected.values())
    assert result['allocated']+result['pending']+result['residual']==basis['pool']
    for row in result['rows']:
        assert row['source']=='\n'.join(basis['projects'][row['project']]['sources'])


@pytest.mark.parametrize('parts,expected,tail',[
    ([5],'.01','0'),([-5],'-.01','0'),([5,5],'.01','-.01'),([-5,-5],'-.01','.01'),
    ([5,-5],'0','0'),([4,4],'.01','.01'),([-4,-4],'-.01','-.01')])
def test_direct_residual_is_not_the_rounding_of_the_unrounded_pool(parts,expected,tail):
    _,basis,result,_=_direct([(str(i),n,'职员'+str(i)) for i,n in enumerate(parts)])
    assert basis['totals']['奖金合计']==basis['pool']==D(expected)
    assert result['residual']==D(tail)


def test_zero_recipient_is_a_required_delivery_row_even_if_all_totals_still_match():
    from bonus_agent.award_report import check_direct_allocations
    program,basis,result,spec=_direct([('a',10,'01'),('b',0,'1'),('c',-10,'01')])
    assert check_direct_allocations(program,basis,spec,result,[])['checked_recipients']==2
    for missing in ['01','1']:
        reduced=[r for r in result['people'] if r['id']!=missing]
        with pytest.raises(ProgramError,match='人员汇总缺少'):
            check_direct_allocations(program,basis,spec,{**result,'people':reduced},[])


def test_direct_sources_follow_each_object_including_a_group_and_authorized_split():
    from bonus_agent.award_report import check_direct_allocations
    rows=[('A',100,'甲'),('B',-50,'甲'),('A',20,'甲'),('C',5,'甲')]
    change=dict(id='edit-1',project='["C"]',role='直接归属',
                shares=[dict(id='002',name='乙',share='0.40')])
    program,basis,result,spec=_direct(rows,group=True,overrides=[change])
    a,b,c,remainder=result['rows']
    assert a['source']=='\n'.join(basis['projects']['["A"]']['sources'])
    assert b['source']=='\n'.join(basis['projects']['["B"]']['sources'])
    assert a['source']!=b['source']
    assert (c['person_id'],c['share'],c['source'])==('002',D('.4'),'财务修订/edit-1')
    assert remainder['destination']=='pending' and remainder['share']==D('.6')
    assert result['residual']==D('.01')
    assert check_direct_allocations(program,basis,spec,result,[change])['revised_objects']==1
    with pytest.raises(ProgramError,match='人员'):
        check_direct_allocations(program,basis,spec,result,[])


def test_direct_review_samples_do_not_replace_full_coverage():
    from bonus_agent.award_report import check_direct_allocations
    from bonus_agent.award_planner import _direct_review_data
    rows=[(str(i),i-2,f'{i:04}') for i in range(200)]
    program,basis,result,spec=_direct(rows)
    proof=check_direct_allocations(program,basis,spec,result,[])
    packet=_direct_review_data(result,[])
    assert not packet['complete_people'] and len(packet['people'])==24
    assert proof['checked_recipients']==proof['checked_objects']==proof['checked_rows']==200
    assert len(packet['row_examples'])==3 and 'rows' not in packet
    assert result['people'][-1] not in packet['people']
    result['people'][-1]['amount']+=D('.01')
    with pytest.raises(ProgramError,match='0199'):
        check_direct_allocations(program,basis,spec,result,[])


@pytest.mark.parametrize('changes,amount',[
    ([],None),([('A','1')],None),([('A','0.5')],D('.05')),
    ([('A','0.5'),('B','0.5')],D('0')),([('C','0.5')],D('0'))])
def test_pending_is_evidence_based_even_if_the_amount_cancels_or_is_zero(changes,amount,tmp_path):
    from openpyxl import load_workbook
    from bonus_agent.award_report import check_direct_allocations,direct_delivery,tables,workbook
    from bonus_agent.recovery import fingerprint
    overrides=[dict(id='r'+key,project='["'+key+'"]',role='direct',
                    shares=[dict(name='丙',id='003',share=share)]) for key,share in changes]
    p,b,r,spec=_direct([('A',100,'甲'),('B',-100,'乙'),('C',0,'乙')],group=True,overrides=overrides)
    check_direct_allocations(p,b,spec,r,overrides)
    state={'adaptive_basis_contract':{'parts':{'goal':{'mode':'direct','reason':'模拟'},
           'formula':spec,'refs':[]}},'basis_digest':fingerprint(b),'receipts':{}}
    ev=SimpleNamespace(period='202612',target='模拟')
    rows=dict(next(tables(ev,state,b,r))[1])
    advertised=direct_delivery(spec,settlement=r)['核算汇总']
    assert ('待分配' in advertised['rows'])==('待分配' in advertised['reconciliation'])==(amount is not None)
    assert ('待分配' in rows)==(amount is not None)
    assert rows.get('待分配')==amount
    assert sum(rows[label] for label in advertised['rows'])==rows['奖金合计']
    path=tmp_path/'pending.xlsx'
    workbook(path,ev,state,b,r,program=p)
    w=load_workbook(path,read_only=True,data_only=True)
    try:
        actual=dict(w['核算汇总'].values)
        assert ('待分配' in actual)==(amount is not None)
        if amount is not None:
            assert D(str(actual['待分配']))==amount
    finally:w.close()
    if amount is None:
        with pytest.raises(ProgramError,match='待分配有金额'):
            direct_delivery(spec,settlement={**r,'pending':D('1')})


def test_large_group_preserves_all_locations_in_excel_and_separate_revisions(tmp_path):
    from openpyxl import load_workbook
    from bonus_agent.award_report import workbook,_verify_projection
    from bonus_agent.recovery import fingerprint
    rows=[('A',1,'甲')]*2400+[('B',2,'乙')]*12
    change=dict(id='rec-9',project='["B"]',role='direct',shares=[dict(id='019',name='丙',share='1')])
    p,basis,result,spec=_direct(rows,group=True,overrides=[change])
    assert len(result['rows'][0]['source'])>32767
    ev=SimpleNamespace(period='202612',target='示例')
    state={'adaptive_basis_contract':{'parts':{'goal':{'mode':'direct','reason':'虚构试算'},
           'formula':spec,'refs':[]}},'basis_digest':fingerprint(basis),'receipts':{}}
    candidate=tmp_path/'local.xlsx'
    workbook(candidate,ev,state,basis,result,program=p)
    w=load_workbook(candidate,read_only=True,data_only=True)
    try:
        data={sheet.title:[list(r) for r in sheet.values] for sheet in w}
    finally:w.close()
    assert data['来源清单'][1:]==[[k,i,loc] for k,row in basis['projects'].items()
                                 for i,loc in enumerate(row['sources'],1)]
    assert data['计算明细'][1][1]==data['逐笔归属'][1][-1]=='共 2400 行，见“来源清单”第 2–2401 行'
    assert data['逐笔归属'][2][-1]=='财务修订/rec-9'
    for title in ('逐笔归属','来源清单','计算明细','人员汇总'):
        missing={**data,title:data[title][:-1]}
        with pytest.raises(ProgramError,match=title):
            _verify_projection(missing,basis,result)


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


@pytest.mark.parametrize('raw,kind,fmt',[
    ('25%', 'percent', None), (D('.25'), 'percent', {(2,1):'0.00%'}),
    (25, 'percent_points', None), ('25%', 'mixed', None),
])
def test_normalized_units_explain_every_explicit_share_binding(raw,kind,fmt):
    from bonus_agent.award_sources import normalized_units
    data=material([('份额','评分'),(raw,25)],{'A':['份额',kind],'B':['评分','number']},fmt)
    units=normalized_units(data)
    assert list(units)==['S1.A']
    assert units['S1.A']['source_unit']=='percent' and units['S1.A']['formula_unit']=='小数比例'
    assert D(units['S1.A']['normalized'])==D('.25') and units['S1.A']['cell'].endswith('A2')
    assert units['S1.A']['raw'].endswith('%') == (kind!='percent_points')


@pytest.mark.parametrize('text,quote',[
    ('扣减金额按 - 1%计算','1%计算'), ('比例为负 1%计提','1%计提'),
    ('实际比例为−\u00a0１％计提','１％计提'), ('额外按负 百分之一计提','百分之一计提'),
    ('年费率 1e1%提取','1%提取'), ('月度按 0. 1%计算','1%计算'),
    ('只取 1 1%作为分配基数','1%作为分配基数'),
])
def test_quote_does_not_lose_the_sign_or_first_part_of_a_rate(text,quote):
    from bonus_agent.award_planner import _rates_verified
    from bonus_core.data.numeric import states_rate
    packet={'rate_checks':{'r1':dict(sources=['R1'],factor='0.01')},'rules':{'R1':text}}
    assert not states_rate(text,D('.01'))
    assert not _rates_verified(packet,{'checked_rates':{'r1':dict(source='R1',quote=quote)}})
    assert states_rate(text+'。另按 1% 计提。',D('.01'),quote='另按 1% 计提')


@pytest.mark.parametrize('expr,col',[
    ('S1.A*S1.C/(10*10)','S1.C'),('S1.A*S1.C/(99+1)','S1.C'),
    ('S1.A*S1.C/10/10','S1.C'),('S1.A/10*(S1.C/10)','S1.C'),
    ('sum(S1.A*S1.C/(200/2))','S1.C'),('abs(S1.C/(-100))','S1.C'),
    ('S1.A*S1.C*((1+1)/200)','S1.C'),('S1.A*S1.C*IF(S1.B>0,.01,.01)','S1.C'),
    ('sum(S1.A)*(100*100)','S1.A'),('100*sum(S1.A)*100','S1.A'),
    ('sum(S1.A)*100*100','S1.A'),('sum(S1.A)*100/(1/100)','S1.A'),
    ('S1.A*S1.C*0.1*0.1','S1.C'),('S1.A*(S1.C*(0.1*0.1))','S1.C'),
    ('S1.C*(.01*.1)','S1.C'), ('S1.C*(.1*.01)','S1.C'),
])
def test_split_scale_still_identifies_the_original_field(expr,col):
    with pytest.raises(ProgramError) as caught:
        build(scaled_sources(),plan(expr),'202702',{'R1':'余额按份额分配，勿重复换算。'})
    assert caught.value.details['failure_code']=='possible_double_scale'
    assert caught.value.details['binding']==col


def test_constant_expression_proof_is_local_to_the_cited_metrics():
    spec=plan('sum(S1.A)*S1.C/den')
    spec['metrics']['den']=dict(label='费率分母',expr='10 * 10',sources=['R2'])
    with pytest.raises(ProgramError):
        build(scaled_sources(),spec,'202702',{'R1':'按份额结算。','R2':'百分数除以100。'})
    p=build(scaled_sources(),spec,'202702',{'R1':'按份额结算。','R2':'另收服务费1%。'})
    assert p.rate_checks['r1']['sources']==['R2'] and calculate(p,spec)['pool']==30


@pytest.mark.parametrize('expr',[
    'sum(S1.A)/(100*100)*10000', 'S1.A*S1.C/(S1.B+97)',
    'S1.A/(S1.A/S1.B)*10000', 'S1.C*10*10/100', 'S1.C*100/(10*10)',
    'S1.A*S1.C*0.1*0.2', 'sum(S1.B*100*100)', 'sum(S1.A)*IF(S1.B>0,10,100)*10',
    'S1.A*S1.C*round(0.01,0)', 'S1.A*S1.C*0.1/0.1',
    'S1.A*(100*0.01)*100', 'S1.A*100*0.01*100', 'S1.A*100*(0.01*100)',
    'S1.C*0.1*10*0.1', 'S1.C*0.1*2*0.1', 'S1.A*100*2*100',
    'S1.A*100*.25*100', 'S1.A*(10000*.0001)', '(S1.C*.1/.1)*.1', 'S1.A*sum(10000)',
])
def test_dynamic_ratios_unrelated_fields_and_reversed_conversions_are_not_double_scales(expr):
    p=build(scaled_sources(),plan(expr),'202702',{'R1'})
    assert not p.rate_checks


def test_two_distinct_fee_terms_can_make_one_percent_without_reusing_one_rate():
    from bonus_agent.award_planner import _rates_verified
    rules={'R1':'先按10%计算渠道份额，再按10%计提奖金。'}
    for expr in ['S1.A*S1.C*.1*.1','S1.A*S1.C*(.1*.1)']:
        with pytest.raises(ProgramError,match='一处原文'):
            build(scaled_sources(),plan(expr),'202702',{'R1':'先按10%计算渠道份额。'})
        p=build(scaled_sources(),plan(expr),'202702',rules)
        assert len(p.rate_checks)==2 and calculate(p,plan(expr))['pool']==30
        packet={'rules':rules,'rate_checks':p.rate_checks}
        a,b='按10%计算渠道份额','再按10%计提奖金'
        def proof(first,second):
            return {'checked_rates':{'r1':dict(source='R1',quote=first),'r2':dict(source='R1',quote=second)}}
        assert _rates_verified(packet,proof(a,b))
        assert not _rates_verified(packet,proof(a,a))
        assert not _rates_verified(packet,proof(a,'先'+a))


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


@pytest.mark.parametrize('second',[
    'round(fee*0.2,2)','round(S1.A*0.1*0.2,2)','IF(S1.A>0,fee*0.2,0)',
    'round(S1.A*.10*.2,2)', 'round(fee,2)*0.2',
])
def test_displayed_base_cannot_hide_in_the_sum_of_independent_awards(second):
    data=material([('净值',),(1000,)],{'A':['净值','number']})
    p=plan(second)
    p['metrics']['fee']=dict(label='中间金额',expr='S1.A*0.1',sources=['R1'])
    p['outputs'].insert(0,'fee')
    graph=build(data,p,'202702',{'R1'})
    assert graph.output_dependencies==[('fee','p')]
    assert calculate(graph,p)['pool']==120


@pytest.mark.parametrize('second',['S1.A*0.2','IF(fee>0,S1.A*0.2,0)','round(S1.A*.2,2)'])
def test_independent_components_may_share_a_source_or_test_a_threshold(second):
    data=material([('净值',),(1000,)],{'A':['净值','number']})
    p=plan(second)
    p['metrics']['fee']=dict(label='第一项',expr='S1.A*0.1',sources=['R1'])
    p['outputs'].insert(0,'fee')
    graph=build(data,p,'202702',{'R1'})
    assert graph.output_dependencies==[]
    assert calculate(graph,p)['pool']==300


def test_addition_review_needs_a_selected_clause_or_a_real_answer_not_the_question():
    from bonus_agent.award_planner import _additions_verified
    clause='甲项和乙项分别计入，两项合并发放。'
    data={'addition_checks':{'a1':{'base':'甲项','derived':'乙项'}},
          'chosen':{'rules':['R1','R2']},
          'documents':{'file':[['R1','第1段','甲项需要列示。'],['R2','第2段',clause],['R3','未采用',clause]]},
          'answers':{'q1':{'question':'两项都计入吗？','answer':'都计入。'}}}
    def valid(key,quote):
        return _additions_verified(data,{'checked_additions':{'a1':dict(source=key,quote=quote,decision='both_payable')}})
    assert valid('R2',clause) and valid('q1','都计入。')
    assert not valid('R1','甲项需要列示。') and not valid('R2','甲项和乙项一并支付。')
    assert not valid('R3',clause) and not valid('q1','两项都计入吗？')
    data['answers']['q1']['answer']='不要都计入。'
    assert not valid('q1','都计入。')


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


@settings(max_examples=18,deadline=None)
@given(st.permutations(['区域','批次','负责人工号','金额']))
def test_grouping_checks_the_whole_physical_header_in_any_order(headings):
    from bonus_agent.award_sources import grouping_columns,group_key_aliases
    positions={label:col for label,col in zip(headings,'ABCD')}
    columns={col:[label,'text'] for label,col in positions.items()}
    sheet=Sheet('S1','f.xlsx','清单',[('说明',),tuple(headings),('a','b','c','d')])
    catalog=SimpleNamespace(sheets={'S1':sheet},tables={})
    group=['负责人工号','区域']
    keys=[positions[k] for k in group]
    record=dict(main='S1',keys=keys,bindings={'S1':dict(header=2,columns=columns)})
    goal=dict(grain='group',group_by=group)
    expected={f'S1.{positions[k]}':k for k in group}
    assert grouping_columns(catalog,goal,record)==expected
    assert group_key_aliases(catalog,{**record,'keys':group})==keys
    assert group_key_aliases(catalog,{**record,'keys':list(expected)[::-1]})==keys[::-1]
    assert group_key_aliases(catalog,record) is None
    with pytest.raises(ProgramError):
        grouping_columns(catalog,goal,{**record,'keys':group})
    for labels in [['区域','地区'],['区域','区域'],['S2.B'],['ROW','负责人工号'],['A','区域']]:
        assert group_key_aliases(catalog,{**record,'keys':labels}) is None
    assert grouping_columns(catalog,goal,{**record,'keys':keys[::-1]})==expected
    extra={**record,'keys':[*keys,positions['批次']]}
    assert grouping_columns(catalog,goal,extra,allow_extra=True)==expected
    with pytest.raises(ProgramError,match='分组'):
        grouping_columns(catalog,goal,extra)
    for wrong in [keys[:1],[keys[0],keys[0]],['ROW'],[keys[0],positions['批次']]]:
        with pytest.raises(ProgramError,match='分组'):
            grouping_columns(catalog,goal,{**record,'keys':wrong},allow_extra=True)


def test_grouping_cannot_hide_another_identically_named_header():
    from bonus_agent.award_sources import grouping_columns,group_key_aliases
    sheet=Sheet('S1','f.xlsx','清单',[('负责人','金额','负责人'),('A',100,'B')])
    catalog=SimpleNamespace(sheets={'S1':sheet},tables={})
    # C was not bound. Its presence still makes a bare label ambiguous.
    record=dict(main='S1',keys=['A'],bindings={'S1':dict(header=1,columns={'A':['负责人','text']})})
    assert group_key_aliases(catalog,{**record,'keys':['负责人']}) is None
    assert group_key_aliases(catalog,{**record,'keys':['金额']}) is None
    assert group_key_aliases(catalog,{**record,'keys':['S1.C']}) is None
    assert group_key_aliases(catalog,{**record,'keys':['S1.A']})==['A']
    for fields in [None,[],['负责人'],['S1.C'],['S1.A','S1.A'],['S2.A'],['负责'],['原始行号']]:
        with pytest.raises(ProgramError,match='分组'):
            grouping_columns(catalog,dict(group_by=fields),record,allow_extra=True)
    assert grouping_columns(catalog,dict(group_by=['S1.A']),record)=={'S1.A':'负责人'}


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
