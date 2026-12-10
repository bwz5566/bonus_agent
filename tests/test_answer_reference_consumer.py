from copy import deepcopy

import pytest
from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.adaptive_compiler import prepared_rule_units,canonicalize_reviewed_rule_proposals,answer_owner_overrides
from bonus_agent.commission_sources import Catalog, Sheet, ParameterTable


def sources(field='质量达成率',change=None):
    cat=Catalog([])
    cat.sheets['S1']=Sheet('S1','reference.xlsx','明细',[('对象',field,'备注'),('A',.2,'合并核验'),('B',.2,'合并核验')])
    cat.tables['T1']=ParameterTable('T1','rules.pptx',1,1,'部门考核',
        [[field+'范围','实际系数'],['10%以下','.8'],['10%以上（含10%）','1.1']])
    cat.blocks['R1']={'file':'rules.md','where':'第1行','text':f'{field}按对象匹配，查不到{field}时匹配系数指定1，低于最低档取最低档系数。'}
    q={'id':'q1','text':f'备注行的{field}如何使用？','related':'project_policy','decision_owner':'project_policy',
       'decision_type':'policy','decision_key':'a','scope_fingerprint':'batch',
       'answer':f'C2对应对象A，C3对应对象B。按各自完整对象键读取实际{field}，不重新合并奖金。查不到或原格为空则{field}系数为1。',
       'evidence':[{'kind':'original_quote','file':'reference.xlsx / 明细!C2','quote':'合并核验','ok':True}]}
    q2={**q,'id':'q2','decision_key':'b','text':f'非空{field}应该取哪个系数？','answer':f'非空{field}按实际制度区间取对应系数，不能直接等于{field}。','evidence':[
        {'kind':'original_quote','file':'本批实际财务答复 / q1','quote':f'查不到或原格为空则{field}系数为1。','ok':True}]}
    if change=='wrong_evidence':q['evidence'][0]['file']='wrong.xlsx / 明细!C2'
    if change=='wrong_value':q['evidence'][0]['quote']='不存在'
    if change=='wrong_axis':cat.tables['T1'].rows[0][0]='另外的指标范围'
    if change=='not_coefficient':cat.tables['T1'].rows[0][1]='实际金额'
    if change=='missing_original_rule':cat.blocks.clear()
    if change=='mixed_new_action':q['answer']+='另外发放固定奖金100元。'
    if change=='bad_scope':q['scope_fingerprint']='other'
    if change=='broken_chain':q2['evidence'][0]['quote']='不存在' 
    attach_question_authority(cat,[q,q2],'batch')
    return cat,[q,q2]


@pytest.mark.parametrize('field',['质量达成率','服务满意率','产能利用率'])
def test_reference_answer_consumers_are_proved_from_physical_sources_not_asking_node(field):
    cat,questions=sources(field)
    units,_=prepared_rule_units(cat,{'sheets':{'S1':{'kind':'data','reason':'reference','rule_ranges':[],'rule_cells':[]}},'unreadable':{}},'2027-01')
    picked={k:v for k,v in units.items() if k.startswith('Rans_')}
    proposals={k:{'disposition':'operative','reason':'实际答复各句','clauses':[{'quote':line+'。','meaning':line,'kind':'policy','level':'primary','operation':'calculation'}
        for line in v['text'].split('。') if line]} for k,v in picked.items()}
    _,rules,_=canonicalize_reviewed_rule_proposals(cat,picked,proposals)
    assert all(r['phase']=='coefficient_policy' for r in rules.values())
    assert all(r['actual_answer_consumer']['physical_field']==field for r in rules.values())
    assert answer_owner_overrides(questions,rules)=={'q1':'coefficient_policy','q2':'coefficient_policy'}
    assert set(r['unit'] for r in rules.values())==set(picked)
    assert picked['Rans_q1']['authority']['owner']=='project_policy'


@pytest.mark.parametrize('change',['wrong_evidence','wrong_value','wrong_axis','not_coefficient',
    'missing_original_rule','mixed_new_action','bad_scope'])
def test_no_reference_consumer_proof_without_exact_source_scope_and_native_coefficients(change):
    cat,_=sources(change=change)
    units,_=prepared_rule_units(cat,{'sheets':{'S1':{'kind':'data','reason':'reference','rule_ranges':[],'rule_cells':[]}},'unreadable':{}},'2027-01')
    assert not units.get('Rans_q1',{}).get('reference_coefficient_answer_consumer')


def test_old_semantic_version_cannot_change_an_approved_answer_owner():
    cat,_=sources()
    units,_=prepared_rule_units(cat,{'sheets':{'S1':{'kind':'data','reason':'reference','rule_ranges':[],'rule_cells':[]}},'unreadable':{}},'2027-01',
        semantic_version='actual_source_effects_v16')
    assert not units['Rans_q1'].get('reference_coefficient_answer_consumer')


def test_independently_reviewed_substantive_answer_can_have_multiple_consumers_but_formal_revision_is_locked():
    from bonus_agent.adaptive_questions import execution_authority_owner,answer_route_flexible
    from bonus_agent.adaptive_rules import route_clause
    unit={'text':'按实际名单分配；按每人汇总后舍入。','file':'本批实际财务答复','where':'q',
          'authority':{'kind':'question_answer','owner':'scope_mapping'},
          'question_execution_route_version':'reviewed_answer_clause_v1'}
    assert answer_route_flexible(unit) and execution_authority_owner(unit) is None
    assert route_clause({'quote':'按实际名单分配','meaning':'实际人员归属','kind':'policy','level':'person','operation':'assignment'},unit,None)=='roster'
    scalar={**unit,'text':'75%'}
    assert not answer_route_flexible(scalar) and execution_authority_owner(scalar)=='scope_mapping'
    formal={**unit,'authority':{'kind':'financial_revision','owner':'hold_policy'}}
    assert not answer_route_flexible(formal) and execution_authority_owner(formal)=='hold_policy'


def test_prior_mapping_receipt_matches_only_identical_actual_task_inputs():
    from bonus_agent.commission_chain import prior_mapping_input_matches,physical_binding_epoch
    from bonus_agent.recovery import fingerprint
    from bonus_agent.adaptive_audit import VERSION
    payload={'identity':'new','node':'scope_mapping','data':{'rules':['actual_rule']},'instructions':'same','answers':[]}
    spec={'datasets':{},'population':{'keys':['id']}}
    record={'spec':spec,'receipt':{'status':'PASS','reviewer':'pro','output':fingerprint(spec),
        'inputs':fingerprint({**payload,'identity':'old'}),
        'semantic_review':{'semantic_review_policy':VERSION,'thinking':True,'decision':'PASS',
                           'model':'pro','response_id':'test-response','response_digest':'test-digest'}}}
    assert prior_mapping_input_matches(record,payload,'old','pro')
    assert not prior_mapping_input_matches(record,{**payload,'data':{'rules':['changed_rule']}},'old','pro')
    assert not prior_mapping_input_matches(record,{**payload,'answers':[('q','changed binding')]},'old','pro')
    assert not prior_mapping_input_matches(record,payload,'old','another reviewer')
    state={'files':{'a':'hash'},'period':'202701','business_scope':{'organization':'A'},'questions':[]}
    assert physical_binding_epoch(state)==physical_binding_epoch({**state,'questions':[{'answer':'only later answer'}]})
    assert physical_binding_epoch(state)!=physical_binding_epoch({**state,'files':{'a':'changed'}})


def test_reference_answer_row_identity_is_not_a_separate_coefficient_producer():
    from bonus_agent.adaptive_compiler import reference_ratio_families,native_interval_layouts
    cat,_=sources()
    units,_=prepared_rule_units(cat,{'sheets':{'S1':{'kind':'data','reason':'reference','rule_ranges':[],'rule_cells':[]}},'unreadable':{}},'2027-01')
    picked={k:v for k,v in units.items() if k=='R1' or k.startswith('Rans_')}
    proposals={k:{'disposition':'operative','reason':'实际原文',
        'clauses':[{'quote':x+'。','meaning':x,'kind':'policy','level':'primary','operation':'adjustment'}
                   for x in v['text'].split('。') if x]} for k,v in picked.items()}
    _,rules,_=canonicalize_reviewed_rule_proposals(cat,picked,proposals)
    layouts=native_interval_layouts(cat);form=layouts['T1']['forms'][0]
    schedules={'actual_schedule':{'method':'whole','layout':form['layout']}}
    proof={'project_ratio:R1:1':{'subject':'质量达成率','dataset':'reference','metric':'actual_ratio','fallback':'1'}}
    families=reference_ratio_families(cat,rules,proof,schedules,datasets={'reference':{'sources':[{'sheet':'S1'}]}})
    assert len(families)==1 and set(families[0]['rules'])==set(rules)
    assert families[0]['value_metric']=='actual_ratio'
