"""Unit declarations are source contracts, not financial conversion formulas.

Exercise both sides of the boundary: reject the T37-4 style routing error
and reject a percentage policy borrowed for an unrelated source.
"""
from copy import deepcopy
from decimal import Decimal as D

import pytest
from hypothesis import given, settings, strategies as st

from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
from bonus_agent.adaptive_role_matrix import recognize_role_matrix
from bonus_agent.adaptive_sources import convert_value, read_literal, read_parameters
from bonus_agent.commission_sources import Catalog, ParameterTable
from bonus_core.engine.adaptive import ProgramError


def test_binding_reuses_only_typed_month_literals_and_validates_all_rows(monkeypatch):
    from bonus_agent import adaptive_sources
    from bonus_agent.adaptive_sources import read_datasets
    from test_adaptive_program import fixture
    c, ds, _, _, _ = fixture()
    source = c.sheets['S1']
    source.rows[1:] = [
        (7, 'N', '202701', 0), (8, None, '202701', 10),
        (9, 'S', 202701, 15), (10, 'S', '202701', 20),
    ]
    source.formats = {(2, 1): '0000', (5, 1): '000'}
    source.merges = ((2, 2, 2, 3),)
    ds['orders']['sources'] = ds['orders']['sources'][:1]
    ds['orders']['fields']['revenue']['maximum'] = 20
    calls = []
    real_month = adaptive_sources.month
    def observe(value, loc):
        calls.append((value, loc))
        return real_month(value, loc)
    monkeypatch.setattr(adaptive_sources, 'month', observe)
    data, _ = read_datasets(c, ds, period='2027-01')
    rows = data['orders'].rows
    assert [r.values['month'] for r in rows] == ['202701'] * 4
    assert [r.values['agreement'] for r in rows] == ['0007', '8', '9', '010']
    assert rows[1].values['office'] == 'N' and rows[1].cells['office'].endswith('!B2')
    assert rows[0].values['revenue'] == 0 and rows[3].cells['month'].endswith('!C5')
    assert [v for v, loc in calls] == ['202701', 202701]
    source.rows[4] = (10, 'S', '202701', 21)
    with pytest.raises(ProgramError) as err:
        read_datasets(c, ds, period='2027-01')
    assert err.value.location.endswith('!D5') and 'maximum' in str(err.value)
    source.rows[4] = (10, 'S', '202713', 20)
    with pytest.raises(ProgramError) as err:
        read_datasets(c, ds, period='2027-01')
    assert err.value.location.endswith('!C5')


def proposal(quotes, level='primary', operation='adjustment'):
    return {'disposition':'operative','reason':'原文','clauses':[
        {'quote':q,'meaning':q,'kind':'policy','level':level,'operation':operation} for q in quotes]}


@settings(max_examples=24, deadline=None)
@given(points=st.integers(0,100), target=st.sampled_from(['售后奖金分配比例','渠道岗位分成比例','协作奖金归属比例']))
def test_unit_declaration_is_independent_of_model_phase_and_segmentation(points,target):
    first=f'{target}表中的角色份额未标单位时，默认按百分数（%）计算'
    second=f'填 {points} 与填 {points}% 均按 {D(points)/100} 参与分配'
    third='数值、行列表头或本期制度明示单位时，按明示单位计算'
    text='。'.join([first,second,third])+'。'
    units={'U':{'file':'policy.md','where':'45','text':text}}
    variants=[proposal([text]),proposal([first,second,third],'person','parameter'),
              {'disposition':'context','reason':'错误地认为是说明','clauses':[]}]
    results=[canonicalize_reviewed_rule_proposals(Catalog([]),units,{'U':v})[:2] for v in variants]
    assert results[0]==results[1]==results[2]
    rules=results[0][1]
    assert len(rules)==1
    assert rules['U:1']['phase']=='roster' and rules['U:1']['source_effect']=='role_unit_policy'
    assert not rules['U:1'].get('formula')


def matrix_sources(*, title='协作奖金分配比例', heading='项目类别', values=('25','75'), policy=None):
    cat=Catalog([])
    cat.tables['T1']=ParameterTable('T1','rules.pptx',1,1,title,[['角色',heading],['支持岗',values[0]],['实施岗',values[1]]])
    units={'A':{'table':'T1','row':2},'B':{'table':'T1','row':3}}
    rules={'a':{'unit':'A','quote':'支持岗实际制度比例'},'b':{'unit':'B','quote':'实施岗实际制度比例'}}
    if policy:
        units['P']={'file':'rules.md','where':'2','text':policy}
        rules['p']={'unit':'P','quote':policy}
    return cat,units,rules


def test_default_percent_must_not_leak_to_unrelated_table_or_ordinary_numbers():
    cat,units,rules=matrix_sources(policy='另一奖金分配比例表中的角色份额未标单位时，默认按百分数计算')
    assert recognize_role_matrix(cat,units,rules) is None
    for kind in ('money','number','ratio'):
        assert convert_value(25,{'kind':kind,'unit':'raw'})==D(25)
    cat.blocks['P']={'file':'rules.md','where':'2','text':'填 25 与填 25% 均按 0.25 参与分配'}
    # Do not loosen the actual numeric-citation gate to permit 100/0.01.
    for invented in (100,'0.01'):
        with pytest.raises(ProgramError,match='不在精确引用中'):
            read_literal(cat,{'block':'P','quote':cat.blocks['P']['text'],'value':invented})


@settings(max_examples=25,deadline=None)
@given(base=st.integers(1,500000),role=st.integers(0,100),share=st.integers(0,100))
def test_role_bare_units_and_individual_share_example_stays_in_recipient_layer(base,role,share):
    from bonus_agent.adaptive_compiler import source_semantic_recognizers
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    from bonus_agent.adaptive_role_matrix import recipient_worked_examples
    from bonus_agent.adaptive_role_units import role_product_policy,table_policies
    total=D(base)*D(role)*D(share)/10000
    q=(f'- 制度角色裸数按百分数解释，名单个人份额按其原文单位解释，两者相乘。'
       f'财务已确认的通用例子：项目可分配金额{base}元，角色值{role}、名单个人份额{share}%，该人原始金额={base}×{role}%×{share}%={total}元。'
       '该例是计算口径示意，不是本期金额。')
    u={'file':'decision.md','where':'3','text':q}
    p={'U':proposal([q],'primary','funding')}
    _,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),{'U':u},p)
    r=rules['U:1']
    assert r['source_effect']=='recipient_role_product_policy' and r['phase']=='roster' and r['quote'].rstrip('。')==q.rstrip('。')
    assert not any(e['effect']=='recipient_role_product_policy' for e in source_unit_effects(u,source_semantic_recognizers('actual_source_effects_v14')))
    actual=role_product_policy(q)
    assert actual['unit']=='percent' and actual['worked_product_example']['consistent']
    ex=recipient_worked_examples(rules)['U:1']
    assert D(ex['example']['calculated'])==total and ex['engine_expression']['args']==[{'ref':'@alloc'},{'ref':'@role_rate'},{'ref':'@share'}]
    t=ParameterTable('T1','rules.pptx',1,1,'协作奖金分配比例',[['角色','类别'],['支持岗','25'],['实施岗','75']])
    assert table_policies(t,rules)['U:1']['unit']=='percent'
    other=ParameterTable('T2','rules.pptx',1,2,'销售预算达成系数',[['区间','系数'],['A','25'],['B','75']])
    assert not table_policies(other,rules)
    assert not role_product_policy(q+'另扣100元。')
    assert not role_product_policy(q.replace('不是本期金额','必须用作本期金额'))
    assert not source_unit_effects({**u,'primary_grain':'direct_recipient_primary'},source_semantic_recognizers())


def test_recipient_example_conflict_is_preserved_as_material_issue_not_production_value():
    from bonus_agent.adaptive_role_units import role_product_policy
    from bonus_agent.adaptive_role_matrix import recipient_worked_examples
    q=('制度角色裸数按百分数解释，名单个人份额按其原文单位解释，两者相乘。'
       '示例：订单可分配金额800元，角色值40、名单个人份额50%，个人原始金额=800×40%×50%=100元。该例是计算口径示意，不是本期金额。')
    p=role_product_policy(q);assert p and not p['worked_product_example']['consistent']
    u={'U':{'file':'rule.md','where':'1','text':q}}
    _,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),u,{'U':proposal([q])})
    with pytest.raises(ProgramError) as err:recipient_worked_examples(rules)
    assert err.value.kind=='material' and err.value.details['actual_material_conflict']


@settings(max_examples=30,deadline=None)
@given(points=st.integers(0,1000))
def test_explicit_decimal_header_and_percent_cell_override_scoped_default_once(points):
    # A bare decimal in a declared decimal column and an explicit percent
    # in another cell represent complementary shares. Neither may be
    # converted a second time simply because the system has a default.
    fraction=D(points)/1000
    cat,units,rules=matrix_sources(heading='项目类别（小数）',values=(str(fraction),str((1-fraction)*100)+'%'),
        policy='协作奖金分配比例表中的角色份额未标单位时，默认按百分数计算')
    matrix=recognize_role_matrix(cat,units,rules)
    assert matrix is not None
    actual,_=read_parameters(cat,matrix['parameters'],owner='roster')
    assert set(actual.values())=={fraction,1-fraction}
    assert sum(actual.values())==1


def test_unrelated_percent_rule_does_not_grant_a_role_table_default():
    cat,units,rules=matrix_sources(policy='预算达成比例未标单位时默认按百分数')
    assert recognize_role_matrix(cat,units,rules) is None
    cat,units,rules=matrix_sources(title='预算分配比例',policy='角色比例未标单位时默认按百分数')
    cat.tables['T1'].rows=[['产品','年度'],['产品甲','25'],['产品乙','75']]
    assert recognize_role_matrix(cat,units,rules) is None


def test_conflicting_physical_units_have_coordinates_instead_of_silent_guess():
    cat,units,rules=matrix_sources(heading='项目类别（小数）',policy='角色比例未标单位时默认按百分数')
    cat.tables['T1'].rows[1][0]='支持岗（%）'
    with pytest.raises(ProgramError) as exc:
        recognize_role_matrix(cat,units,rules)
    assert exc.value.details['failure_code']=='role_unit_conflict'
    assert exc.value.location==cat.tables['T1'].location(2,2)


def test_root_recovery_can_reopen_actual_source_interpretation_when_parameter_has_no_rule_ids():
    from bonus_agent.adaptive_recovery import root_diagnostic_packet,validate_root_selection,invalidate_for_repair
    from bonus_agent.recovery import fingerprint
    source='制度角色份额未标单位时默认按百分数'
    u={'file':'rules.md','where':'8','text':source}
    p=proposal([source]);other=proposal(['其他业务金额按万元记录'])
    task='adaptive/rules/actual_chunk';contract={'units':{'U':p,'V':other}}
    state={'specs':{task:contract},'receipts':{task:{'status':'PASS','output':fingerprint(contract)}},
           'task_owners':{task:'scope_mapping'},'adaptive_rule_unit_proofs':{'U':{'task':task,'proposal':p},'V':{'task':task,'proposal':other}},
           'adaptive_rule_sources':{'U':u},'adaptive_rule_obligation_index':{'U:1':{'unit':'U','phase':'coefficient_policy','quote':source}}}
    diagnostic={'owner':'coefficient_policy','kind':'contract','metric':'a_parameter','rules':[],
        'details':{'failure_code':'parameter_source','source_unit':'U','ownership_candidates':['U:1'],
                   'local_attempts_exhausted':True,'task':'adaptive/coefficient_policy/group/unit'}}
    packet=root_diagnostic_packet(state,diagnostic)
    assert packet is not None and set(packet['actual_producers'])=={task}
    assert set(packet['actual_producers'][task]['contract']['units'])=={'U'}
    path=['units','U','clauses',0,'operation']
    answer={'status':'ROOT','task':task,'path':path,'actual':'adjustment','reason':'单位解释被错归为系数'}
    selected=validate_root_selection(packet,answer)
    assert selected and selected['tasks']==[task] and selected['owner']=='scope_mapping'
    assert validate_root_selection(packet,{**answer,'path':['units','V','clauses',0,'operation']}) is None
    diagnostic['details']['repair_tasks']=[task]
    diagnostic['details']['root_evidence']=selected
    invalidate_for_repair(state,{'reference_mapping':['scope_mapping'],'coefficient_policy':['reference_mapping']},selected['owner'],selected['tasks'],diagnostic)
    assert task not in state['receipts'] and 'U' not in state['adaptive_rule_unit_proofs']
    assert state['adaptive_rule_unit_proofs']['V']['proposal']==other
    assert contract==state['specs'][task]  # audit evidence remains
    # The actual selected unit can form a different chunk on the next build.
    # Its real rejected-source feedback must follow it, not its old task ID.
    from bonus_agent.commission_chain import scoped_node_feedback
    assert 'a_parameter' in scoped_node_feedback(state,'adaptive/rules/new_chunk','scope_mapping',{'units':{'U':u}},adaptive=True)
    assert scoped_node_feedback(state,'adaptive/rules/unrelated','scope_mapping',{'units':{'V':{'file':'rules.md','where':'9','text':'其他业务金额按万元记录'}}},adaptive=True)==''


def test_role_unit_rule_is_a_real_consumer_obligation_not_just_a_citation():
    from bonus_agent.adaptive_role_units import verify_role_unit_consumers
    cat,units,rules=matrix_sources(policy='协作奖金分配比例表中的角色份额未标单位时，默认按百分数计算')
    rules={k:{**v,'phase':'roster'} for k,v in rules.items()}
    source={'table':'T1','row':2,'column':2}
    p={'source':source,'kind':'ratio','unit':'percent','rules':['p','a']}
    roster={'roles':{'r':{'rate':{'param':'actual_rate'},'rules':['p','a']}},'parameters':{'actual_rate':p}}
    proof=verify_role_unit_consumers(cat,rules,roster)
    assert proof['actual_rate']['normalized_value']=='0.25'
    bad=deepcopy(roster);bad['parameters']['actual_rate']['unit']='raw'
    with pytest.raises(ProgramError) as exc:verify_role_unit_consumers(cat,rules,bad)
    assert exc.value.details['required_value']=='0.25' and exc.value.details['actual_value']=='25'
    bad=deepcopy(roster);bad['roles']['r']['rate']={'op':'if','args':[True,{'param':'actual_rate'},
        {'op':'div','args':[{'param':'actual_rate'},100]}]}
    with pytest.raises(ProgramError,match='凭空乘除'):verify_role_unit_consumers(cat,rules,bad)
    bad=deepcopy(roster);bad['roles']['r']['rate']=1
    with pytest.raises(ProgramError,match='尚未连接'):verify_role_unit_consumers(cat,rules,bad)


def test_current_explicit_table_unit_beats_general_default_without_guessing_ratio_from_magnitude():
    cat,units,rules=matrix_sources(values=('0.25','0.75'),policy='角色比例未标单位时默认按百分数')
    assert recognize_role_matrix(cat,units,rules) is None  # not silently assumed decimal
    units['E']={'file':'current.md','where':'4','text':'协作奖金分配比例表中的角色份额单位为小数'}
    rules['e']={'unit':'E','quote':units['E']['text']}
    matrix=recognize_role_matrix(cat,units,rules);assert matrix
    vals,_=read_parameters(cat,matrix['parameters'],owner='roster')
    assert set(vals.values())=={D('.25'),D('.75')}
    # Two genuinely contradictory explicit sources must produce a real
    # question, not be decided because one interpretation sums to 100%.
    units['E2']={'file':'another.md','where':'5','text':'协作奖金分配比例表中的角色份额单位为百分数'}
    rules['e2']={'unit':'E2','quote':units['E2']['text']}
    with pytest.raises(ProgramError) as exc:recognize_role_matrix(cat,units,rules)
    assert exc.value.details['actual_material_conflict'] and set(exc.value.rules)=={'p','e','e2'}


def test_example_is_not_a_business_parameter_and_contradictory_example_is_not_silently_fixed():
    from bonus_agent.adaptive_role_units import role_unit_policy
    from bonus_agent.adaptive_questions import verified_question_evidence
    text='角色比例未标单位时默认按百分数。填25与填25%均按0.025参与分配。'
    cat,units,rules=matrix_sources(policy=text)
    assert role_unit_policy(text)['example']['consistent'] is False
    with pytest.raises(ProgramError,match='相矛盾'):recognize_role_matrix(cat,units,rules)
    claim={'table':'T1','row':2,'column':2,'value':'25'}
    assert verified_question_evidence(cat,[claim])[0]['file']==cat.tables['T1'].location(2,2)
    assert verified_question_evidence(cat,[{**claim,'value':'0.25'},{**claim,'row':999}])==[]


def test_unit_semantics_do_not_consume_non_role_numbers_or_additional_source_obligations():
    from bonus_agent.adaptive_compiler import source_semantic_recognizers
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    from bonus_agent.adaptive_role_units import role_unit_policy
    for text in ('销售金额未标单位时默认按万元计算','预算达成比例未标单位时默认按百分数',
                 '角色奖金金额未标单位时默认按百分数','例如角色比例未标单位时默认按百分数',
                 '角色比例未标单位时默认按百分数，但退货项目另按50%扣减'):
        assert role_unit_policy(text) is None
    q='角色比例未标单位时默认按百分数';other='若已退货，项目金额应扣除退货金额'
    u={'file':'policy.md','where':'2','text':q+'。'+other+'。'}
    w={};_,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),{'U':u},{'U':proposal([u['text']])},semantic_witness=w)
    assert [v['effect'] for v in w['units']['U']['effects']]==['role_unit_policy']
    assert any(other in r['quote'] for r in rules.values())
    # A percent in a category label describes the category, not the rate unit.
    cat,units,rr=matrix_sources(heading='预算达成率<50%')
    assert recognize_role_matrix(cat,units,rr) is None


def descriptor_fixture(unit='%',values=('25','75')):
    cat,_,_=matrix_sources(title='甲区 协作奖金分配比例',heading='任务类别*',values=values)
    cat.blocks.update({
        'R1':{'file':'新制度.md','where':'第7行','text':'| 制度表标题 | 适用行 | 适用列 | 裸数默认单位 |'},
        'R2':{'file':'新制度.md','where':'第8行','text':'| --- | --- | --- | --- |'},
        'R3':{'file':'新制度.md','where':'第9行','text':f'| 甲区 协作奖金分配比例 | 支持岗、实施岗 | 任务类别、任务类别* | {unit} |'}})
    return cat


@settings(max_examples=18,deadline=None)
@given(points=st.integers(0,100),scale=st.sampled_from([(100,'%'),(1000,'‰'),(1,'小数')]))
def test_actual_descriptor_review_is_source_binding_but_role_unit_is_consumed_exactly(points,scale):
    from bonus_agent.adaptive_compiler import prepared_rule_units,preflight_rule_candidate,source_semantic_recognizers
    from bonus_agent.adaptive_source_semantics import source_unit_effects,source_rule_review_instructions
    from bonus_agent.adaptive_role_units import verify_role_unit_consumers
    amount=D(points)/100;cat=descriptor_fixture(scale[1],(str(amount*scale[0]),str((1-amount)*scale[0])))
    units,_=prepared_rule_units(cat,{'sheets':{},'unreadable':{}},'2028-04')
    chosen={k:units[k] for k in ('R3','T1R2','T1R3')};u=chosen['R3']
    raw={'units':{'R3':{'disposition':'operative','reason':'实际制度表结构','clauses':[{'quote':u['text'],'meaning':'表标题与范围、默认单位','kind':'table','level':'source','operation':'binding'}]}}}
    preflight_rule_candidate({'R3':u},raw)
    review=raw['units']['R3']['clauses'][0]
    assert (review['level'],review['operation'],review['kind'])==('source','binding','table')
    effects=source_unit_effects(u,source_semantic_recognizers())
    assert len(effects)==1 and effects[0]['effect']=='role_table_unit_descriptor'
    assert effects[0]['detail']['table']=='T1' and effects[0]['detail']['actual_rate_values_not_in_descriptor']
    assert '制度表描述' in source_rule_review_instructions({'units':{'R3':u},'program_verified_source_effects':{'version':'current','units':{'R3':effects}}})
    proposals={**raw['units'],**{k:proposal([chosen[k]['text']],'person','parameter') for k in ('T1R2','T1R3')}}
    saved,rules,_=canonicalize_reviewed_rule_proposals(cat,chosen,proposals)
    # Both accurate descriptions share the same physical evidence, so a
    # reviewer may choose either without triggering a normalization loop.
    alternate=deepcopy(raw);alternate['units']['R3']['clauses'][0].update(level='person',operation='parameter',phase='roster')
    preflight_rule_candidate({'R3':u},alternate)
    assert alternate['units']['R3']['clauses'][0]['level']=='person' and alternate['units']['R3']['clauses'][0]['operation']=='parameter'
    alt_saved,alt_rules,_=canonicalize_reviewed_rule_proposals(cat,chosen,{**proposals,**alternate['units']})
    assert alt_saved==saved and alt_rules==rules
    descriptor=rules['R3:1'];assert (descriptor['phase'],descriptor['level'],descriptor['operation'])==('roster','person','parameter')
    assert descriptor['source_effect']=='role_table_unit_descriptor' and descriptor['role_table_unit_descriptor']['source_digest']
    matrix=recognize_role_matrix(cat,chosen,rules);assert matrix
    values,_=read_parameters(cat,matrix['parameters'],owner='roster')
    assert sorted(values.values())==sorted([amount,1-amount]) and sum(values.values())==1
    used=verify_role_unit_consumers(cat,rules,{},matrix)
    assert used and all('R3:1' in p['policy_rules'] for p in used.values())
    assert not any(e['effect']=='role_table_unit_descriptor' for e in source_unit_effects(u,source_semantic_recognizers('actual_source_effects_v12')))
    _,old_rules,_=canonicalize_reviewed_rule_proposals(cat,chosen,proposals,semantic_version='actual_source_effects_v12')
    assert not old_rules['R3:1'].get('role_table_unit_descriptor')


@pytest.mark.parametrize('change',['wrong_header','wrong_title','wrong_role','wrong_category','numeric_unit','duplicate_table','unrelated_numbers'])
def test_descriptor_scope_proof_does_not_infer_units_from_unrelated_tables(change):
    from bonus_agent.adaptive_compiler import prepared_rule_units,source_semantic_recognizers
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    cat=descriptor_fixture()
    if change=='wrong_header':cat.blocks['R1']['text']=cat.blocks['R1']['text'].replace('裸数默认单位','本期金额')
    if change=='wrong_title':cat.blocks['R3']['text']=cat.blocks['R3']['text'].replace('甲区','乙区')
    if change=='wrong_role':cat.blocks['R3']['text']=cat.blocks['R3']['text'].replace('实施岗','另一人')
    if change=='wrong_category':cat.blocks['R3']['text']=cat.blocks['R3']['text'].replace('任务类别、任务类别*','另一种类别')
    if change=='numeric_unit':cat.blocks['R3']['text']=cat.blocks['R3']['text'].replace('%','25%')
    if change=='duplicate_table':cat.tables['T2']=ParameterTable('T2','other.pptx',1,1,cat.tables['T1'].title,deepcopy(cat.tables['T1'].rows))
    if change=='unrelated_numbers':cat.tables['T1'].title='年度预算比例';cat.tables['T1'].rows[0][0]='产品';cat.blocks['R3']['text']='| 年度预算比例 | 支持岗、实施岗 | 任务类别* | % |'
    units,_=prepared_rule_units(cat,{'sheets':{},'unreadable':{}},'2028-04')
    assert not units['R3'].get('role_table_unit_descriptor')
    assert not any(e['effect']=='role_table_unit_descriptor' for e in source_unit_effects(units['R3'],source_semantic_recognizers()))
    for kind in ('money','number','ratio'):assert convert_value(25,{'kind':kind,'unit':'raw'})==D(25)


def test_descriptor_default_does_not_override_explicit_cells_or_guess_conflicting_defaults():
    from bonus_agent.adaptive_compiler import prepared_rule_units
    cat=descriptor_fixture('‰',('25%','750'))
    def compile_actual(ids):
        units,_=prepared_rule_units(cat,{'sheets':{},'unreadable':{}},'2028-04')
        chosen={k:units[k] for k in ids}
        _,rules,_=canonicalize_reviewed_rule_proposals(cat,chosen,{k:proposal([u['text']],'person','parameter') for k,u in chosen.items()})
        return recognize_role_matrix(cat,chosen,rules)
    matrix=compile_actual(('R3','T1R2','T1R3'));assert matrix
    actual,_=read_parameters(cat,matrix['parameters'],owner='roster')
    assert sorted(actual.values())==[D('0.25'),D('0.75')]
    assert {v['unit_source'] for v in matrix['unit_evidence'].values()}=={'cell','policy'}
    cat.blocks['R4']={'file':'新制度.md','where':'第10行','text':cat.blocks['R3']['text'].replace('‰','%')}
    with pytest.raises(ProgramError) as err:compile_actual(('R3','R4','T1R2','T1R3'))
    assert err.value.details['failure_code']=='role_unit_conflict' and err.value.details['actual_material_conflict']


@pytest.mark.parametrize('header,values',[
    ('调节系数（%）',('80','120')),('调节系数',('0.8','1.2')),
])
def test_native_interval_axis_and_rate_units_are_independent_physical_contracts(header,values):
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules
    cat=Catalog([]);cat.tables['T1']=ParameterTable('T1','rule.pptx',1,1,'服务质量按档取系数',
        [['达成率（%）',header],['50以下',values[0]],['50以上',values[1]]])
    units={'U':{'table':'T1','row':2,'text':'50以下 | '+values[0]}}
    rules={'r':{'unit':'U','quote':units['U']['text'],'meaning':'实际调节系数','kind':'table','phase':'coefficient_policy'}}
    def request(task,data,prompt,validate,**kw):
        sid,=data['required_schedule_ids'];candidate={'schedules':{sid:{'bound_unit':'raw','rate_unit':'raw',
            'method':'whole','negative':'error','below':'first','includes':[True,True],'rules':[]}}}
        validate(candidate);return candidate
    fragment,_=AdaptiveCompiler(cat,'2027-01',request,lambda *a:None,{})._compile_native_schedules('coefficient_policy',rules,units)
    actual,_=read_schedules(cat,fragment['schedules']);schedule,=actual.values()
    assert schedule.steps==((D(0),D('.8'),True),(D('.5'),D('1.2'),True))
    bad=deepcopy(fragment['schedules']);next(iter(bad.values()))['bound_unit']='raw'
    with pytest.raises(ProgramError,match='明示单位'):read_schedules(cat,bad)
    if '%' in header:
        bad=deepcopy(fragment['schedules']);next(iter(bad.values()))['rate_unit']='raw'
        with pytest.raises(ProgramError,match='明示单位'):read_schedules(cat,bad)


@pytest.mark.parametrize('value_label,values,expected',[
    ('团队任务',('0.65','1.1'),('0.65','1.1')),
    ('团队任务（%）',('65','110'),('0.65','1.1')),
    ('团队任务',('65%','110%'),('0.65','1.1')),
])
def test_native_factor_from_actual_group_definition_not_percentage_axis_or_model_meaning(value_label,values,expected):
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,native_factor_unit_proofs,verify_native_factor_schedule_units
    from bonus_agent.adaptive_sources import read_schedules
    cat=Catalog([]);cat.tables['budget']=ParameterTable('budget','rules.pptx',4,1,'本期团队销售预算与实际销售完成值',
        [['','50%以下','50%以上'],[value_label,*values],['另一个费率（%）','3','5']])
    quote='团队达成比例 | 对应月份，团队，求和实际金额/预算金额，查不到预算金额时，匹配系数指定1'
    units={'u':{'file':'rules.md','where':'第1行','text':quote},
           'n':{'table':'budget','row':2,'file':'rules.pptx','where':'第4页','text':value_label+' | '+' | '.join(values)},
           'other':{'table':'budget','row':3,'file':'rules.pptx','where':'第4页','text':'另一个费率（%） | 3 | 5'}}
    rules={rid:{'unit':uid,'quote':u['text'],'meaning':'大模型错误猜单位为百分数','kind':'table' if uid!='u' else 'policy','phase':'coefficient_policy'} for rid,uid in [('d','u'),('n','n'),('other','other')] for u in [units[uid]]}
    proofs=native_factor_unit_proofs(cat,units,rules);assert set(proofs)=={'interval_budget_r2'}
    assert proofs['interval_budget_r2']['definition_rule']=='d'
    def request(task,data,prompt,validate,**kw):
        edits={sid:{'bound_unit':'percent','rate_unit':'percent','method':'whole','negative':'signed','below':'first','includes':[True,True],'rules':[]} for sid in data['required_schedule_ids']}
        obj={'schedules':edits};validate(obj);return obj
    fragment,_=AdaptiveCompiler(cat,'2028-07',request,lambda *a:None,{})._compile_native_schedules('coefficient_policy',rules,units)
    actual,_=read_schedules(cat,fragment['schedules']);assert tuple(x[1] for x in actual['interval_budget_r2'].steps)==tuple(D(x) for x in expected)
    assert [str(x[1]) for x in actual['interval_budget_r3'].steps]==['0.03','0.05']
    verify_native_factor_schedule_units(cat,units,rules,fragment['schedules'])
    if value_label=='团队任务' and '%' not in values[0]:
        bad=deepcopy(fragment['schedules']);bad['interval_budget_r2']['rate_unit']='percent'
        with pytest.raises(ProgramError) as exc:verify_native_factor_schedule_units(cat,units,rules,bad)
        assert exc.value.details['failure_code']=='physical_rate_unit'
        # The same cells selected individually, in reverse order, do not
        # bypass proof of the unsuffixed multiplier on this physical row.
        candidate = bad['interval_budget_r2']
        candidate.pop('layout')
        candidate['bands'] = [dict(label=dict(table='budget', row=1, column=i),
                                   rate=dict(table='budget', row=2, column=i)) for i in (3, 2)]
        with pytest.raises(ProgramError) as err:
            verify_native_factor_schedule_units(cat, units, rules, bad)
        assert err.value.details['actual_factor_source_proof']['definition_rule'] == 'd'
        from bonus_agent.adaptive_sources import repair_schedule_bindings
        fixes = repair_schedule_bindings(cat, bad, owner='coefficient_policy',
                    check_source=lambda x: verify_native_factor_schedule_units(cat, units, rules, x))
        assert [x['after'] for x in fixes] == ['raw']
        assert [x[1] for x in read_schedules(cat, bad)[0]['interval_budget_r2'].steps] == [D(x) for x in expected]
    # The source definition must match the real table and row, not just the
    # presence of a percentage axis or coefficient words elsewhere.
    assert not native_factor_unit_proofs(cat,units,{k:v for k,v in rules.items() if k!='d'})


def _tier_source(kind="table", *, horizontal=False, band_list=True, title="提成率（%）",
                 values=("5", "10"), bound="销售额", labels=("100以下", "100及以上")):
    from bonus_agent.commission_sources import Sheet

    rows = [[bound, title, "额外倍数（小数）"], [labels[0], values[0], "0.8"], [labels[1], values[1], "1.1"]]
    if horizontal:
        rows = [list(row) for row in zip(*rows)]
    cat = Catalog([])
    if kind == "table":
        cat.tables["T"] = ParameterTable("T", "制度.pptx", 8, 1, "区间表", rows)
        src = {"table": "T"}
    else:
        cat.sheets["S"] = Sheet("S", "制度.xlsx", "费率", [tuple(row) for row in rows])
        src = {"sheet": "S"}

    def col(c):
        return "ABC"[c-1] if kind == "sheet" else c

    def cell(i, j):
        r, c = (j, i) if horizontal else (i, j)
        return dict(src, row=r, column=col(c))

    s = dict(bound_unit="raw", rate_unit="raw", rules=["tier"], method="whole",
             negative="signed", below="first", includes=[True, True])
    if band_list:
        s["bands"] = [{"label": cell(i, 1), "rate": cell(i, 2)} for i in (2, 3)]
    elif horizontal:
        s["layout"] = dict(src, orientation="columns", columns=[col(2), col(3)], band_row=1, rate_row=2)
    else:
        s["layout"] = dict(src, orientation="rows", rows=[2, 3], band_column=col(1), rate_column=col(2))
    return cat, s


@pytest.mark.parametrize("kind", ["table", "sheet"])
@pytest.mark.parametrize("horizontal", [False, True])
@pytest.mark.parametrize("band_list", [False, True])
def test_tier_units_are_checked_for_each_source_representation(kind, horizontal, band_list):
    from bonus_agent.adaptive_sources import read_schedules

    cat, s = _tier_source(kind, horizontal=horizontal, band_list=band_list)
    with pytest.raises(ProgramError) as err:
        read_schedules(cat, {"sales": s})
    assert err.value.details["failure_code"] == "physical_rate_unit"
    assert err.value.details["required_unit"] == "percent"
    assert err.value.details["actual_heading"] == "提成率（%）"
    assert err.value.metric == "sales"
    assert s["rate_unit"] == "raw"
    s["rate_unit"] = "percent"
    compiled = read_schedules(cat, {"sales": s})[0]["sales"]
    assert [x[1] * 1000 for x in compiled.steps] == [D(50), D(100)]


@pytest.mark.parametrize("kind", ["table", "sheet"])
@pytest.mark.parametrize("horizontal", [False, True])
def test_tier_mispaired_cells_and_units_are_repaired_before_review_only(kind, horizontal):
    from bonus_agent.adaptive_sources import read_schedules

    cat, s = _tier_source(kind, horizontal=horizontal)
    first, second = s["bands"]
    first["rate"], second["rate"] = second["rate"], first["rate"]
    frozen = deepcopy(s)
    with pytest.raises(ProgramError) as err:
        read_schedules(cat, {"sales": s})
    assert err.value.details["failure_code"] == "physical_band_pair"
    assert err.value.details["label_source"] != err.value.details["rate_source"]
    assert s == frozen
    from bonus_agent.adaptive_sources import repair_schedule_bindings
    proof = repair_schedule_bindings(cat, {"sales": s}, owner="project_policy")
    assert {p["field"] for p in proof} == {"bands", "rate_unit"}
    assert repair_schedule_bindings(cat, {"sales": s}, owner="project_policy") == []
    compiled = read_schedules(cat, {"sales": s})[0]["sales"]
    assert [x[1] * 1000 for x in compiled.steps] == [D(50), D(100)]
    assert s["rate_unit"] == "percent"
    # Moving both members of a pair is just a different input order.
    s["bands"].reverse()
    assert read_schedules(cat, {"sales": s})[0]["sales"].steps == compiled.steps


@pytest.mark.parametrize("previous", ["absent", "wrong_unit", "correct"])
def test_group_reuse_cannot_grant_prior_review_to_a_changed_schedule(previous):
    from bonus_agent.adaptive_compiler import AdaptiveCompiler, _empty_fragment, _compile_prefix
    from bonus_agent.recovery import fingerprint
    from test_adaptive_program import fixture

    c, ds, _, plan, _ = fixture()
    scope = {"datasets": {"orders": ds["orders"]}, "population": plan["population"]}
    cat, schedule = _tier_source("sheet")
    c.sheets.update(cat.sheets)
    schedule["rules"] = ["R2"]
    units = {"R1": {"text": "净销售额按合同合计", "file": "policy.md", "where": "第1行"},
             "R2": {"text": "按净销售额查档，整笔乘以对应的提成率", "file": "policy.md", "where": "第2行"}}
    rules = {rid: dict(unit=rid, quote=u["text"], meaning=u["text"], phase="project_policy",
                       kind="policy", operation="calculation") for rid, u in units.items()}
    core = _empty_fragment()
    core["metrics"]["sales_net"] = {**plan["metrics"]["sales_net"], "rules": ["R1"]}
    draft = _empty_fragment()
    draft["schedules"]["rates"] = schedule
    draft["metrics"]["commission"] = dict(label="提成", type="number", owner="project_policy", rules=["R2"],
        expr={"tier": {"schedule": "rates", "value": {"ref": "sales_net"}, "output": "amount"}})
    base, tier = "adaptive/project_policy/group/base", "adaptive/project_policy/group/rates"
    state = {"specs": {base: core}}
    if previous != "absent":
        state["specs"][tier] = deepcopy(draft)
        if previous == "correct":
            state["specs"][tier]["schedules"]["rates"]["rate_unit"] = "percent"
    state["receipts"] = {k: dict(status="PASS", reviewer="independent", output=fingerprint(v))
                         for k, v in state["specs"].items()}
    reviewed, events = [], []

    def request(name, data, prompt, validate, **kwargs):
        assert set(data["rules"]) == {"R2"} and "sales_net" in data["available_metrics"]
        reply = deepcopy(draft)
        validate(reply)
        reviewed.append(deepcopy(reply))
        return reply

    compiler = AdaptiveCompiler(c, "2027-01", request, lambda *args: events.append(args), state)
    result = compiler._compile_phase("project_policy", rules, rules, units, scope["datasets"], scope, _empty_fragment())
    assert result["schedules"]["rates"]["rate_unit"] == "percent"
    assert len(reviewed) == (0 if previous == "correct" else 1)
    if reviewed:
        assert reviewed[0]["schedules"]["rates"] == result["schedules"]["rates"]
        assert any(task.endswith("/physical_binding") for task, _, _ in events)
    if previous == "wrong_unit":
        assert tier in state["retained_group_rejections"]
        assert state["specs"][tier]["schedules"]["rates"]["rate_unit"] == "raw"
    program = _compile_prefix(c, scope["datasets"], scope["population"], result, "2027-01")
    amounts = [p["metrics"]["commission"] for p in program.basis()["projects"].values()]
    assert sorted(amounts) == [D("80"), D("120")]


@pytest.mark.parametrize("kind", ["table", "sheet"])
@pytest.mark.parametrize("horizontal", [False, True])
@pytest.mark.parametrize("header,unit,bound", [
    ("金额（元）", "raw", "100"),
    ("交易额（万元）", "wan", "1000000"),
    ("达成率（%）", "percent", "1"),
    ("发生率（‰）", "permille", "0.1"),
])
@pytest.mark.parametrize("rate,rate_unit,expected", [
    ("提成率（%）", "percent", "0.10"),
    ("费率（‰）", "permille", "0.01"),
    ("系数（小数）", "raw", "10"),
    ("档位奖金（元）", "raw", "10"),
])
def test_explicit_tier_scales_do_not_leak_between_axes(kind, horizontal, header, unit, bound,
                                                       rate, rate_unit, expected):
    from bonus_agent.adaptive_sources import read_schedules, repair_schedule_bindings
    cat, s = _tier_source(kind, horizontal=horizontal, title=rate, bound=header)
    s["bound_unit"] = "raw" if unit != "raw" else "percent"
    s["rate_unit"] = "raw" if rate_unit != "raw" else "percent"
    original = deepcopy(s)
    fixes = repair_schedule_bindings(cat, {"t": s}, owner="project_policy")
    assert {f["field"] for f in fixes} == {"rate_unit", "bound_unit"}
    assert s == dict(original, rate_unit=rate_unit, bound_unit=unit)
    steps = read_schedules(cat, {"t": s})[0]["t"].steps
    assert steps[1] == (D(bound), D(expected), True)


def test_tier_repair_does_not_assume_a_rate_from_a_number_or_other_percentages():
    from bonus_agent.adaptive_sources import read_schedules, repair_schedule_bindings
    for title in ("系数", "达成率<50%", "固定金额", "档位值"):
        cat, s = _tier_source(title=title, bound="达成率（%）", labels=("100%以下", "100%及以上"))
        s["bound_unit"] = "percent"
        assert repair_schedule_bindings(cat, {"t": s}, owner="project_policy") == []
        assert read_schedules(cat, {"t": s})[0]["t"].steps[-1][1] == 10


@pytest.mark.parametrize("kind", ["table", "sheet"])
def test_tier_explicit_cell_units_win_and_styled_ratios_are_never_scaled_twice(kind):
    from bonus_agent.adaptive_sources import read_schedules, repair_schedule_bindings
    cat, s = _tier_source(kind, values=("5‰", "2.75%"))
    if kind == "sheet":
        cat.sheets["S"].rows[2] = ("100及以上", 0.0275, "1.1")
        cat.sheets["S"].formats = {(3, 2): "0.00%"}
    assert not repair_schedule_bindings(cat, {"t": s}, owner="project_policy")
    assert [v for _, v, _ in read_schedules(cat, {"t": s})[0]["t"].steps] == [D(".005"), D(".0275")]


@pytest.mark.parametrize("fault", ["duplicate", "conflict", "missing", "different_column"])
def test_tier_repair_is_atomic_and_never_invents_a_rate(fault):
    from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
    from bonus_agent.adaptive_sources import repair_schedule_bindings
    cat, s = _tier_source()
    all_schedules = {"correctable": deepcopy(s), "bad": s}
    if fault == "duplicate":
        s["bands"][1]["rate"]["row"] = 2
    elif fault == "missing":
        s["bands"][1]["rate"]["row"] = 4
    elif fault == "different_column":
        s["bands"][1]["rate"]["column"] = 3
    else:
        s["bands"][1]["rate"]["column"] = 3
        s["rate_unit"] = "percent"
    before = deepcopy(all_schedules)
    with pytest.raises(ProgramError) as err:
        repair_schedule_bindings(cat, all_schedules, owner="project_policy")
    assert all_schedules == before
    assert err.value.metric == "bad"
    if fault == "duplicate":
        info = describe_adaptive_failure(err.value.diagnostic())
        assert info["failure_code"] == "physical_band_pair"
        assert "P8.T1.R3.C1" in info["cause"] and "P8.T1.R2.C2" in info["cause"]
        assert info["example"] and info["repair_steps"]


def test_physical_workbook_with_title_row_moved_columns_and_formula_rates(tmp_path):
    from openpyxl import Workbook
    from bonus_agent.adaptive_sources import read_schedules, repair_schedule_bindings
    book = Workbook()
    ws = book.active
    ws.title = "调节"
    ws.append(["本页说明"])
    ws.append(["备注", "提成率（‰）", "销量（万元）"])
    ws.append(["低", "=2+1", "100以下"])
    ws.append(["高", 5, "100及以上"])
    path = tmp_path / "调整后.xlsx"
    book.save(path)
    book.close()
    c = Catalog([path])
    _, s = _tier_source("sheet")
    for i, band in enumerate(s["bands"], 3):
        band["label"].update(row=i, column="C", sheet="调节")
        band["rate"].update(row=i, column="B", sheet="调节")
    repair_schedule_bindings(c, {"value": s}, owner="project_policy")
    assert read_schedules(c, {"value": s})[0]["value"].steps == (
        (D(0), D(".003"), True), (D(1000000), D(".005"), True))


@pytest.mark.parametrize("title,labels,scale", [
    ("达成率（%）", ("50%以下", "50%及以上"), D(".5")),
    ("退货率（‰）", ("50‰以下", "50‰及以上"), D(".05")),
    ("销售额（万元）", ("50万元以下", "50万元及以上"), D("500000")),
])
def test_explicit_interval_dimension_is_repaired_without_double_scaling(title, labels, scale):
    from bonus_agent.adaptive_sources import read_schedules, repair_schedule_bindings
    cat, s = _tier_source("sheet", title="提成率（%）", bound=title, labels=labels, values=("5%", "10%"))
    s["bound_unit"] = "percent" if scale > 1 else "raw"
    fixes = repair_schedule_bindings(cat, {"t": s}, owner="project_policy")
    assert [fix["field"] for fix in fixes] == ["bound_unit"]
    assert read_schedules(cat, {"t": s})[0]["t"].steps[1] == (scale, D(".10"), True)


@pytest.mark.parametrize("kind", ["sheet", "table"])
@pytest.mark.parametrize("title,raw,initial,expected", [
    ("提成率（%）", "10", "raw", ".1"), ("费率（‰）", "5", "raw", ".005"),
    ("销售额（万元）", "25", "raw", "250000"), ("奖励金额（元）", "25", "percent", "25"),
    ("调节系数（小数）", "1.25", "percent", "1.25"),
])
def test_single_cell_parameters_use_explicit_physical_unit_only(kind, title, raw, initial, expected):
    from bonus_agent.adaptive_sources import repair_physical_bindings
    cat, _ = _tier_source(kind, title=title, values=(raw, "10"))
    src = {kind: "S" if kind == "sheet" else "T", "row": 2, "column": 2}
    fragment = dict(parameters={"p": dict(source=src, kind="number", unit=initial, rules=["r"])},
                    schedules={}, metrics={"x": dict(expr={"param": "p"})})
    with pytest.raises(ProgramError) as err:
        read_parameters(cat, fragment["parameters"])
    assert err.value.details["failure_code"] == "physical_parameter_unit"
    assert fragment["parameters"]["p"]["unit"] == initial
    proof = repair_physical_bindings(cat, fragment, owner="project_policy")
    assert len(proof) == 1 and proof[0]["parameter"] == "p"
    assert read_parameters(cat, fragment["parameters"])[0]["p"] == D(expected)
    assert not repair_physical_bindings(cat, fragment, owner="project_policy")


def test_single_parameter_conflicting_axes_keep_evidence_and_explicit_cell_wins():
    from bonus_agent.adaptive_sources import repair_physical_bindings
    cat, _ = _tier_source()
    cat.tables["T"].rows[1][0] = "折算率（‰）"
    p = dict(source={"table": "T", "row": 2, "column": 2}, kind="ratio", unit="raw", rules=["r"])
    fragment = dict(parameters={"rate": p}, schedules={}, metrics={})
    with pytest.raises(ProgramError) as err:
        repair_physical_bindings(cat, fragment, owner="project_policy")
    assert err.value.details["conflicting_headings"]
    assert {x["unit"] for x in err.value.details["headings"]} == {"percent", "permille"}
    assert p["unit"] == "raw"
    cat.tables["T"].rows[1][1] = "5‰"
    assert read_parameters(cat, {"rate": p})[0]["rate"] == D(".005")
    # Numeric identifiers do not become percentages.
    cat.tables["T"].rows[1][1] = "0005"
    assert read_parameters(cat, {"id": dict(p, kind="id")})[0]["id"] == "0005"


@pytest.mark.parametrize("case", ["parameter", "schedule", "bound", "other_metric"])
def test_matching_downstream_or_upstream_unit_transforms_block_only_the_automatic_edit(case):
    from bonus_agent.adaptive_sources import repair_physical_bindings
    from bonus_agent.adaptive_diagnostics import describe_adaptive_failure

    cat, s = _tier_source(bound="销售额（万元）")
    tier = {"tier": {"schedule": "s", "value": {"ref": "base"}, "output": "rate"}}
    base = dict(expr={"op": "div", "args": [{"key": "amount"}, 10000]} if case == "bound" else {"key": "amount"})
    p = dict(source={"table": "T", "row": 2, "column": 2}, kind="ratio", unit="raw", rules=["r"])
    source = {"param": "p"} if case == "parameter" else tier
    result = {"op": "div", "args": [{"ref": "rate"}, 100]} if case != "bound" else {"ref": "rate"}
    if case == "other_metric":
        result["args"][0] = {"key": "score"}
    fragment = dict(parameters={"p": p}, schedules={"s": s},
                    metrics={"rate": dict(expr=source), "out": dict(expr=result, label="实际计提")})
    before = deepcopy(fragment)
    if case == "other_metric":
        assert repair_physical_bindings(cat, fragment, owner="project_policy", available={"base": base})
        assert fragment["metrics"] == before["metrics"]
        return
    with pytest.raises(ProgramError) as err:
        repair_physical_bindings(cat, fragment, owner="project_policy", available={"base": base})
    assert err.value.details["failure_code"] == "possible_double_scale"
    assert err.value.details["binding"] == ("p" if case == "parameter" else "s")
    assert "重复" in describe_adaptive_failure(err.value.diagnostic())["title"]
    assert fragment == before


def test_actual_ratio_caption_proves_unmarked_native_multiplier_independently():
    from bonus_agent.adaptive_compiler import native_factor_unit_proofs,verify_native_factor_schedule_units,AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules
    cat=Catalog([]);title='滞纳金额 VS 该账户 月平均交易金额'
    cat.tables['r']=ParameterTable('r','rules.pptx',9,1,title,[['','<20%','20%以上'],['该账户月平均交易金额','1','0.82']])
    q='费用滞纳比例 | 对应账户，费用滞纳金额/账户月平均金额，查不到费用滞纳金额时，匹配系数指定1'
    units={'caption':{'file':'rules.pptx','where':'第9页','text':title},'def':{'file':'guide.xlsx','where':'政策!2','text':q},
           'row':{'table':'r','row':2,'file':'rules.pptx','where':'第9页','text':'该账户月平均交易金额 | 1 | 0.82'}}
    rules={'def':{'unit':'def','quote':q,'meaning':'账户比值','phase':'coefficient_policy','kind':'policy'},
           'row':{'unit':'row','quote':units['row']['text'],'meaning':'百分比档位','phase':'coefficient_policy','kind':'table'}}
    # Match the existing strict native amount/same-page caption grammar.
    title='滞纳金额 VS 该账户 月平均销售金额';cat.tables['r'].title=title;units['caption']['text']=title
    proofs=native_factor_unit_proofs(cat,units,rules);assert proofs['interval_r_r2']['definition_rule']=='def'
    def request(task,data,prompt,validate,**kw):
        sid,=data['required_schedule_ids'];obj={'schedules':{sid:{'bound_unit':'percent','rate_unit':'percent','method':'whole','negative':'signed','below':'first','includes':[True,True],'rules':[]}}};validate(obj);return obj
    frag,_=AdaptiveCompiler(cat,'2028-07',request,lambda *a:None,{})._compile_native_schedules('coefficient_policy',rules,units)
    compiled,_=read_schedules(cat,frag['schedules']);assert [str(x[1]) for x in compiled['interval_r_r2'].steps]==['1','0.82']
    verify_native_factor_schedule_units(cat,units,rules,frag['schedules'])
    units['caption']['where']='第8页';assert not native_factor_unit_proofs(cat,units,rules)


def test_downstream_source_counterexample_reaudits_the_rejected_unit_in_formal_runner(tmp_path,monkeypatch):
    """Fault injection of an actual omitted source span after total approval.

    Both simulated models initially omit the same real sentence. A later
    source counterexample must reopen the extraction and its independent
    source audit, not recycle the old agreement. No paid model or business
    answer is involved; the actual production scheduler handles the repair.
    """
    import json
    from types import SimpleNamespace
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from test_adaptive_commission_workflow import Contracts,_write_sources
    omitted='人员名单按合同和角色、员工编号精确匹配。'
    class SourceOmission(Contracts):
        def __init__(self):
            super().__init__();self.bad_gross=False;self.source_corrected=False;self.reaudits=0;self.root_requests=0
        def handle_units(self,data):
            result=super().handle_units(data)
            for uid,unit in data['units'].items():
                if not unit['text'].startswith('合作伙伴角色'):continue
                if uid in data.get('actual_source_rechecks',{}):self.source_corrected=True;self.reaudits+=1
                if not self.source_corrected:
                    clause=result['units'][uid]['clauses'][0];quote=unit['text'].split('。',1)[0]+'。';clause['quote']=quote
                    self.rules['roles']=(uid+':1',uid,quote)
            return result
        def reviewer(self,msg):
            payload=json.loads(msg[-1]['content']);node=payload['current_node']
            if node.startswith('adaptive/repair_root/'):
                self.root_requests+=1;p=payload['input'];uid=self.rules['roles'][1]
                task=next(t for t,v in p['actual_producers'].items() if uid in v.get('source_units',[]))
                quote=p['actual_producers'][task]['contract']['units'][uid]['clauses'][0]['quote']
                return json.dumps({'status':'ROOT','task':task,'path':['units',uid,'clauses',0,'quote'],'actual':quote,
                    'reason':'实际原文的人员身份关联句被遗漏，应重新独立读取本原文单元',
                    'repair_advice':{'cause':'原文单元只保留首句，遗漏身份关联义务','change':'重新独立读取该完整原文单元并补编实际记录身份关联','checks':['验证原文每项义务都进入实际合同','重新核对同一人员唯一ID及归属金额']}},ensure_ascii=False)
            return super().reviewer(msg)
    original=AdaptiveCompiler.build_roster
    def observe(self,basis,obligations,datasets,fragment,**kwargs):
        for uid,u in self.state['adaptive_rule_sources'].items():
            if omitted not in u['text']:continue
            candidates=[r for r in obligations.values() if r['unit']==uid]
            if not any(omitted.rstrip('。') in r['quote'] for r in candidates):
                raise ProgramError('实际原件中的人员身份关联义务没有进入当前执行合同',owner='roster',kind='contract',rules=[r['id'] for r in candidates],
                    details={'source_unit':uid,'actual_source':u['text'],'missing_actual_quote':omitted,'local_attempts_exhausted':True,'task':'roster'})
        return original(self,basis,obligations,datasets,fragment,**kwargs)
    monkeypatch.setattr(AdaptiveCompiler,'build_roster',observe)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';m=SourceOmission()
    llm=FakeLLM(m.primary,name='fixture-flash');llm.checker_llm=FakeLLM(m.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    run=lambda:run_agent(llm,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    before=rv.state_of(cs.load_case(out));uid=m.rules['roles'][1]
    assert omitted not in before['adaptive_rule_unit_proofs'][uid]['proposal']['clauses'][0]['quote']
    cs.confirm_totals(out,SCHEME,rv.receipt_token(before),'测试财务（虚构用例）')
    second=run();assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    after=rv.state_of(cs.load_case(out));assert m.root_requests==1 and m.source_corrected and m.reaudits>=2
    assert after['adaptive_source_rechecks'][uid]['status']=='RECHECKED'
    assert omitted.rstrip('。') in after['adaptive_rule_unit_proofs'][uid]['proposal']['clauses'][0]['quote']
    assert D(after['basis_view']['pool'])==D(before['basis_view']['pool'])
    assert not after.get('approval') and not (out/'result.xlsx').exists()
    cs.confirm_totals(out,SCHEME,rv.receipt_token(after),'测试财务（修订版）')
    final=run();assert final.status=='OK',final.error
    assert m.root_requests==1


def test_horizontal_native_rate_axes_keep_distinct_actual_row_obligations():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules
    cat=Catalog([]);cat.tables['T']=ParameterTable('T','real_axes.pptx',1,1,'达成系数',
        [['达成率','50%以下','50%以上'],['一组系数','0.8','1.2'],['二组系数','0.6','1.1']])
    units={'A':{'table':'T','row':2,'text':'一组系数 | 0.8 | 1.2'},
           'B':{'table':'T','row':3,'text':'二组系数 | 0.6 | 1.1'},
           'C':{'text':'缺少实际达成率时系数为1'},
           'N':{'table':'T','row':4,'text':'其他非费率的真实附加规则'}}
    rules={k+':1':{'unit':k,'quote':u['text'],'meaning':u['text'],'phase':'coefficient_policy','kind':'table' if u.get('table') else 'policy'} for k,u in units.items()}
    def request(task,data,prompt,validate,**kw):
        ids=data['required_schedule_ids'];own=data['program_contract']['actual_form_rule_ownership']
        assert own=={'interval_T_r2':['A:1'],'interval_T_r3':['B:1']}
        assert '只读证据' in kw['review_instructions']
        assert {('schedules',sid,'layout') for sid in ids}<={tuple(p['path']) for p in kw['review_readonly_fields']}
        result={'schedules':{sid:{'bound_unit':'raw','rate_unit':'raw','method':'whole','negative':'signed','below':'first',
             'includes':[True,True],'rules':['A:1','B:1','C:1','N:1']} for sid in ids}}
        validate(result)
        # Normalization may never re-introduce a sibling native row, including
        # after an independent reviewer makes the precise requested correction.
        assert result['schedules']['interval_T_r2']['rules']==['A:1','C:1']
        assert result['schedules']['interval_T_r3']['rules']==['B:1','C:1']
        expected=deepcopy(result);validate(result);assert result==expected
        return result
    f,covered=AdaptiveCompiler(cat,'2027-01',request,lambda *a:None,{})._compile_native_schedules('coefficient_policy',rules,units)
    assert covered=={'A:1','B:1'}  # N still belongs to real remaining-rule compilation
    raw,_=read_schedules(cat,f['schedules'])
    assert [x[1] for x in raw['interval_T_r2'].steps]==[D('.8'),D('1.2')]
    assert [x[1] for x in raw['interval_T_r3'].steps]==[D('.6'),D('1.1')]


def test_program_proven_native_boundary_array_is_readonly_with_actual_bracket_probes():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules
    from bonus_core.engine.commission import bracket
    cat=Catalog([]);cat.tables['T']=ParameterTable('T','interval_policy.pptx',1,1,'库存系数',
        [['达成率','<25%','25-50% (含)','50-75% (含)','75%+'],['库存系数','1.2','1.0','0.8','0.6']])
    units={'R':{'table':'T','row':2,'text':'库存系数 | 1.2 | 1.0 | 0.8 | 0.6'}}
    rules={'R:1':{'unit':'R','quote':units['R']['text'],'meaning':units['R']['text'],'kind':'table','phase':'coefficient_policy'}}
    def request(task,data,prompt,validate,**kw):
        sid,=data['required_schedule_ids'];proof=data['program_contract']['actual_interval_lower_bound_evidence'][sid]
        assert proof['fixed_lower_inclusions']==[True,True,False,False]
        protected=next(x for x in kw['review_readonly_fields'] if x['path'][-1]=='includes')
        assert protected['value']==proof['fixed_lower_inclusions']
        assert proof['exact_boundary_probes'][-1]['selected_physical_raw_rate']=='0.8'
        obj={'schedules':{sid:{'bound_unit':'percent','rate_unit':'raw','method':'whole','negative':'signed','below':'first','includes':[False,True,True,True],'rules':[]}}}
        validate(obj);assert obj['schedules'][sid]['includes']==protected['value']
        return obj
    f,_=AdaptiveCompiler(cat,'2027-01',request,lambda *a:None,{})._compile_native_schedules('coefficient_policy',rules,units)
    actual,_=read_schedules(cat,f['schedules']);schedule,=actual.values()
    assert bracket(D('.50'),schedule.steps)[1]==D('1.0') and bracket(D('.75'),schedule.steps)[1]==D('.8')


def test_native_factor_floor_protects_actual_mixed_fallback_clause_without_masking_missing_data():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    from bonus_core.engine.commission import bracket
    cat=Catalog([]);cat.tables['T']=ParameterTable('T','factor_policy.pptx',1,1,'制度项',
        [['实际评分率范围','团队系数','个人系数'],['20%以上（含20%）','1.2','1.3'],['5-20%（含5%）','0.9','1'],['5%以下','0.7','0.8']])
    units={'A':{'table':'T','row':2,'text':'20%以上（含20%） | 1.2 | 1.3'},
           'B':{'table':'T','row':3,'text':'5-20%（含5%） | 0.9 | 1'},'C':{'table':'T','row':4,'text':'5%以下 | 0.7 | 0.8'},
           'F':{'text':'7. 评分率：查不到评分率时系数为1；有评分率结果的，低于最低档（包括 0% 和负数）一律取最低档系数。'},
           'U':{'text':'其他项目的补充系数规定为1'}}
    rules={k+':1':{'unit':k,'quote':u['text'],'meaning':u['text'],'phase':'coefficient_policy','kind':'table' if u.get('table') else 'policy'} for k,u in units.items()}
    def request(task,data,prompt,validate,**kw):
        ids=data['required_schedule_ids'];p=data['program_contract']
        assert p['method']=='whole' and p['negative']=='error' and p['below']=='first'
        for sid in ids:
            proof=p['actual_determined_schedule_metadata'][sid]
            assert proof['negative']=='error' and proof['bound_unit']=='percent' and proof['rate_unit']=='raw' and proof['below']=='first'
        obj={'schedules':{sid:{'bound_unit':'raw','rate_unit':'percent','method':'progressive','negative':'zero','below':'zero','includes':[True]*3,'rules':['U:1']} for sid in ids}}
        validate(obj);before=deepcopy(obj);validate(obj);assert obj==before
        editable,projection=project_program_owned_review(obj,kw['review_readonly_fields'])
        for sid in ids:
            s=obj['schedules'][sid];assert s['negative']=='error' and s['below']=='first' and s['rate_unit']=='raw'
            assert s['rules']==['A:1','B:1','C:1','F:1','U:1']
            editable_fields=editable['schedules'][sid];assert 'negative' not in editable_fields and 'below' not in editable_fields
            with pytest.raises(ProgramError,match='只读|必需'):
                validate_projected_review_patch({'status':'REVISE','patches':[{'op':'remove','path':['schedules',sid,'rules',3]},{'op':'set','path':['schedules',sid,'negative'],'value':None}]},projection,owner='coefficient_policy',task=task,candidate=obj)
            validate_projected_review_patch({'status':'REVISE','patches':[{'op':'remove','path':['schedules',sid,'rules',4]}]},projection,owner='coefficient_policy',task=task,candidate=obj)
        return obj
    f,covered=AdaptiveCompiler(cat,'2027-01',request,lambda *a:None,{})._compile_native_schedules('coefficient_policy',rules,units)
    assert covered=={'A:1','B:1','C:1'}  # F's missing-value branch must still be compiled separately
    raw,_=read_schedules(cat,f['schedules']);a,b=raw.values()
    assert bracket(D('-.01'),a.steps)[1]==D('.7') and bracket(D(0),b.steps)[1]==D('.8')
    assert bracket(D('.05'),a.steps)[1]==D('.9') and bracket(D('.05'),b.steps)[1]==D(1)

def _column_example(title, raw, kind="number", unit="raw"):
    from bonus_agent.commission_sources import Sheet
    cat = Catalog([])
    cat.sheets["S"] = Sheet("S", "ledger.xlsx", "项目", [("类别",title),("a",raw)])
    view = dict(sheet="S", header_row=1, columns=dict(amount="B"))
    ds = dict(label="明细", rules=["r"], fields=dict(amount=dict(kind=kind,unit=unit,nullable=False)),
              sources=[view], grain=dict(kind="detail",keys=[],duplicates="error"))
    return cat, dict(datasets={"items":ds})


def _draft_read(cat, obj, events, locked=False):
    from bonus_agent.adaptive_sources import validate_source_draft, read_datasets
    def read(draft):
        values, _ = read_datasets(cat, draft["datasets"], period="2027-03")
        return [r.values["amount"] for r in values["items"].rows]
    return validate_source_draft(cat, obj, read, stage="scope_mapping", period="2027-03",
                                 event=lambda *args:events.append(args), obligations={}, locked=locked)


@pytest.mark.parametrize("title,raw,unit,expected,override", [
    ("奖金（万元）",5,"raw","50000","wan"), ("销量（亿）",5,"raw","500000000","yi"),
    ("奖金（元）",5,"percent","5","raw"), ("权重（‰）",5,"raw",".005","permille"),
    ("费率（%）",-5,"raw","-.05","percent"), ("比例（小数）",.05,"percent",".05","raw"),
    ("费率（%）","5‰","raw",".005",None), ("费率（%）",.05,"percent",".0005",None),
    ("需达成100%",5,"raw","5",None), ("销量（台）",5,"raw","5",None),
    ("未声明单位",5,"percent",".05",None), ("比例",5,"raw","5",None),
    ("金额（万元）","5元","raw","5",None), ("奖励金额",5,"wan","50000",None)
])
def test_physical_column_units_apply_only_to_bare_values_in_the_current_draft(title,raw,unit,expected,override):
    from bonus_agent.adaptive_sources import read_datasets
    from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
    cat, draft = _column_example(title,raw,unit=unit)
    original, events = deepcopy(draft), []
    if override:
        with pytest.raises(ProgramError) as ex:
            read_datasets(cat,draft["datasets"],period="2027-03")
        assert ex.value.details["required_unit"] == override
        assert D(ex.value.details["required_value"]) == D(expected)
        assert ex.value.location == "ledger.xlsx/项目!B2"
        assert title in str(describe_adaptive_failure(ex.value.diagnostic())["facts"])
        with pytest.raises(ProgramError):
            _draft_read(cat,draft,events,locked=True)
        assert draft == original and not events
    assert _draft_read(cat,draft,events) == [D(expected)]
    assert _draft_read(cat,draft,events) == [D(expected)]
    if override:
        original["datasets"]["items"]["sources"][0]["columns"]["amount"] = dict(column="B",unit=override)
    assert draft == original
    assert len(events) == int(bool(override))


def test_wide_units_follow_the_leaf_column_and_repairs_are_atomic():
    cat, draft = _column_example("一季度（万元）", 4)
    sheet = cat.sheets["S"]
    sheet.rows = [("对象","一季度（万元）","二季度（元）","三季度（亿）"),("甲",4,5,.06)]
    ds = draft["datasets"]["items"]
    ds["fields"].update(period=dict(kind="text",nullable=False))
    view = ds["sources"][0]
    view["columns"] = {}
    view["unpivot"] = dict(columns=["B","C","D"],label="period",value="amount")
    original, events = deepcopy(draft), []
    assert _draft_read(cat,draft,events) == [D(40000),D(5),D(6000000)]
    columns = draft["datasets"]["items"]["sources"][0]["unpivot"]["columns"]
    assert columns == [dict(column="B",unit="wan"),"C",dict(column="D",unit="yi")]
    assert [e[-1]["actual_authorization"]["column"] for e in events] == ["B","D"]
    sheet.rows[1] = ("甲",4,5,"不清楚")
    bad, events = deepcopy(original), []
    with pytest.raises(ProgramError, match="!D2"):
        _draft_read(cat,bad,events)
    assert original == bad and not events


def test_column_units_do_not_mask_ambiguous_headers_incompatible_kinds_or_repeated_scale():
    for label, kind in [("金额（元）","ratio"),("份额（%）","money")]:
        cat, draft = _column_example(label, 5, kind=kind)
        with pytest.raises(ProgramError) as ex:
            _draft_read(cat,draft,[])
        assert ex.value.details["incompatible_field"]
    cat, draft = _column_example("费率（%）", 5)
    cat.sheets["S"].rows.insert(0, ("身份","比例（‰）"))
    draft["datasets"]["items"]["sources"][0].update(header_row=2, header_rows=[1,2])
    with pytest.raises(ProgramError) as ex:
        _draft_read(cat,draft,[])
    assert ex.value.details["conflicting_headings"]
    assert all(s in str(ex.value) for s in ("B1","B2","B3"))
    cat, draft = _column_example("比例（%）",5)
    draft["population"] = dict(dataset="items",where={"op":"div","args":[{"field":"amount"},{"num":"100"}]})
    original = deepcopy(draft)
    with pytest.raises(ProgramError) as ex:
        _draft_read(cat,draft,[])
    assert ex.value.details["failure_code"] == "possible_double_scale"
    assert draft == original


def test_wrong_physical_table_returns_reusable_feedback_for_this_rate_axis():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules

    cat=Catalog([])
    units={}
    rules={}
    for i,amount in [(1,'1.2'),(2,'1.8')]:
        tid=f'T{i}'
        cat.tables[tid]=ParameterTable(tid,'factors.docx',None,i,'检测系数按完整精度判档',
            [['检测分数','检测系数'],['X≥95',amount],['80≤X<95','1.0'],['X<80','0.5']])
        units[tid]={'table':tid,'row':2,'text':'X≥95 | '+amount}
        rules['r'+str(i)]={'unit':tid,'quote':units[tid]['text'],'meaning':'系数','kind':'table','phase':'project_policy'}
    attempts=[]
    def request(task,data,prompt,validate,**kwargs):
        sid,=data['required_schedule_ids']
        table=data['actual_table']['table']
        other='r2' if table=='T1' else 'r1'
        reply={'schedules':{sid:{'bound_unit':'raw','rate_unit':'raw','method':'whole','negative':'error',
                                 'below':'first','includes':[True,True,True],'rules':[other]}}}
        with pytest.raises(ProgramError) as exc:validate(deepcopy(reply))
        d=exc.value.diagnostic()
        assert d['rules']==[other] and d['metric']==sid and d['owner']=='project_policy'
        feedback=d['details']
        assert feedback['failure_code']=='native_form_rule_ownership'
        assert feedback['actual_layout']['table']==table
        assert feedback['foreign_tables']=={other:rules[other]['unit']}
        assert feedback['actual_form_rules']==data['program_contract']['actual_form_rule_ownership'][sid]
        attempts.append(table)
        reply['schedules'][sid]['rules']=feedback['actual_form_rules']
        validate(reply)
        return reply
    compiled,covered=AdaptiveCompiler(cat,'2027-01',request,lambda *a:None,{})._compile_native_schedules('project_policy',rules,units)
    assert set(attempts)=={'T1','T2'} and covered=={'r1','r2'}
    schedules,_=read_schedules(cat,compiled['schedules'])
    assert schedules['interval_T1_c2'].steps[-1][1]==D('1.2')
    assert schedules['interval_T2_c2'].steps[-1][1]==D('1.8')
