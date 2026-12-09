"""Literal source evidence must execute, not just cite a clause ID."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from hypothesis import given,settings,strategies as st

from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
from bonus_agent.adaptive_reference_evidence import (reference_observation,policy_locator,prove_reference_comparison,
    prove_policy_index,verify_policy_index_usage,prepare_authoritative_key_views,reference_evidence_spans)
from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.commission_sources import Sheet,ParameterTable,Catalog
from bonus_core.engine.adaptive import ProgramError


def field(kind):return {'kind':kind,'nullable':False}


def ds(sheet,columns,fields,keys=None):
    return {'label':sheet,'purpose':'lookup' if keys else 'business','fields':fields,
            'sources':[{'sheet':sheet,'header_row':1,'columns':columns}],
            'grain':{'kind':'unique' if keys else 'detail','keys':keys or [],'duplicates':'error'},'rules':[]}


def sample(count,matched,subject='订单',n='两'):
    cat=Catalog.__new__(Catalog);cat.tables={};cat.sheets={}
    # False historical numbers are deliberately part of the source note.
    # A future batch must be checked at its actual, independently derived size.
    quote=f'按本期非零交易记录核对{subject}{n}键。原始交易的B、C两列客户编号在999条记录上不同；C{n}键对核对名单、折扣表均能匹配完整的本期888个{subject}，B列只能匹配777个。这里的{subject}数只是字段选择的覆盖证据；从新材料重新计算，不作为预设行数或验收目标。'
    rows=[('期间','客户编号','客户编号','交易金额')]
    refs=[('期间','客户编号2')]
    for i in range(count):
        current='K'+str(i);rows.append(('202701',current if i<matched else 'wrong'+str(i),current,100));refs.append(('202701',current))
    rows.append(('202701','excluded-old','excluded-new',0))
    cat.sheets['S1']=Sheet('S1','交易.xlsx','明细',rows)
    cat.sheets['S2']=Sheet('S2','核对名单.xlsx','名单',refs)
    cat.sheets['S3']=Sheet('S3','折扣表.xlsx','折扣',refs)
    data={'main':ds('S1',{'m':'A','key':'C','amount':'D'},{'m':field('month'),'key':field('id'),'amount':field('money')}),
          **{name:ds(sid,{'p':'A','k':'B'},{'p':field('month'),'k':field('id')},['p','k']) for name,sid in [('recipients','S2'),('discount','S3')]}}
    pop={'dataset':'main','keys':['m','key'],'where':{'op':'and','args':[{'op':'ne','args':[{'field':'amount'},0]},{'op':'in_period','args':[{'field':'m'}]}]},'rules':[]}
    r={'id':'U:1','unit':'U','quote':quote,'phase':'reference_mapping','source_effect':'reference_key_comparison','source':{'file':'rules.md','where':'1'}}
    return cat,data,pop,r


@settings(max_examples=24,deadline=None)
@given(count=st.integers(1,15),offset=st.integers(0,30))
def test_physical_comparison_recalculates_current_keys_never_pads_to_old_counts(count,offset):
    matched=min(count,offset);cat,data,pop,r=sample(count,matched)
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    demand=reference_observation(r['quote']);assert demand
    proof,_=prove_reference_comparison(cat,data,inp,pop,'2027-01',r,demand)
    assert proof['actual_key_counts']=={'C':count,'B':count} and proof['different_rows']==count-matched
    assert all(p['matched']=={'C':count,'B':matched} for p in proof['references'])
    # Removing a real required reference key must be caught; removing a
    # zero-value excluded primary row does not alter the valid universe.
    cat.sheets['S3'].rows.pop()
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    with pytest.raises(ProgramError) as exc:prove_reference_comparison(cat,data,inp,pop,'2027-01',r,demand)
    assert exc.value.details['failure_code']=='source_key_comparison'


def test_source_comparison_is_canonical_across_wrong_model_clause_segmentation():
    cat,_,_,r=sample(3,1);units={'U':{'file':'rules.md','where':'1','text':r['quote']}}
    a={'U':{'disposition':'context','reason':'模型误判为背景','clauses':[]}}
    b={'U':{'disposition':'operative','reason':'实际规则','clauses':[{'quote':r['quote'],'meaning':'校验','level':'source','operation':'validation','kind':'validation'}]}}
    ca,ra,_=canonicalize_reviewed_rule_proposals(cat,units,a);cb,rb,_=canonicalize_reviewed_rule_proposals(cat,units,b)
    assert ca==cb and ra==rb and ra['U:1']['source_effect']=='reference_key_comparison'
    assert reference_observation(r['quote'].replace('不作为预设行数或验收目标','必须保留888个对象')) is None


@settings(max_examples=18,deadline=None)
@given(st.integers(1,12),st.integers(0,12))
def test_structured_key_proof_executes_other_wording_and_different_headers(count,partial):
    cat,data,pop,r=sample(count,min(count,partial),subject='人员')
    # The model proposes actual coordinates and key contracts; no grammar
    # requires historical counts, the same Chinese name, or a sentence mold.
    r={k:v for k,v in r.items() if k!='source_effect'}
    r.update(quote='本期对象身份取第三列而非备用编号；用名单和考核表检查全部本期身份关联。上述数量只以实际材料为准。',level='source',operation='validation',kind='validation',formula=None)
    assert reference_observation(r['quote']) is None
    cat.sheets['S1'].rows[0]=('期间','备用员工号','实际人员ID','交易金额')
    checks={'U:1':{'kind':'key_coverage_comparison','quote':r['quote'],'key_field':'key',
        'alternatives':{'备用编号':{'0':'B'}},'references':[{ 'dataset':name,'key_map':{'m':'p','key':'k'}} for name in ('recipients','discount')]}}
    from bonus_agent.adaptive_source_assertions import source_assertion_receipts
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    proof=source_assertion_receipts(cat,{}, {'U:1':r},data,inp,{}, {},population=pop,period='2027-01',source_checks=checks)['U:1']['execution_evidence']
    assert proof['actual_key_counts']=={'current':count,'备用编号':count}
    assert proof['different_rows']=={'备用编号':count-min(count,partial)}
    assert all(x['matched']=={'current':count,'备用编号':min(count,partial)} for x in proof['references'])
    # A missing real reference must block regardless of the proposed quote.
    cat.sheets['S3'].rows.pop();inp=compile_inputs(cat,data,{}, {},period='2027-01')
    with pytest.raises(ProgramError) as exc:
        source_assertion_receipts(cat,{}, {'U:1':r},data,inp,{}, {},population=pop,period='2027-01',source_checks=checks)
    assert exc.value.details['failure_code']=='source_key_comparison'


def test_structured_evidence_cannot_claim_other_rule_or_fabricate_column():
    cat,data,pop,r=sample(4,1);r={k:v for k,v in r.items() if k!='source_effect'}
    r.update(quote='按选定真实工号核查所有名单身份。',level='source',operation='validation',kind='validation',formula=None)
    spec={'kind':'key_coverage_comparison','quote':r['quote'],'key_field':'key','alternatives':{'other':{'0':'B'}},'references':[{'dataset':'discount','key_map':{'m':'p','key':'k'}}]}
    from bonus_agent.adaptive_source_assertions import source_assertion_receipts
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    def run(rule,check):return source_assertion_receipts(cat,{}, {'U:1':rule},data,inp,{}, {},population=pop,period='2027-01',source_checks={'U:1':check})
    with pytest.raises(ProgramError):run(r,{**spec,'quote':'模型自己编的文字'})
    with pytest.raises(ProgramError):run({**r,'phase':'hold_policy','formula':'奖金=金额*比例'},spec)
    with pytest.raises(ProgramError):run(r,{**spec,'alternatives':{'other':{'0':'ZZ'}}})
    with pytest.raises(ProgramError):run(r,{**spec,'references':[{'dataset':'discount','key_map':{'key':'k'}}]})


def test_new_material_can_have_the_other_correct_physical_column():
    cat,data,pop,r=sample(4,0)
    # This is an observational source note, not a financial mandate to keep
    # using the once-correct column. Actual new material swaps those values.
    cat.sheets['S1'].rows=[cat.sheets['S1'].rows[0],*((a,c,b,d) for a,b,c,d in cat.sheets['S1'].rows[1:])]
    data['main']['sources'][0]['columns']['key']='B'
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    proof,_=prove_reference_comparison(cat,data,inp,pop,'2027-01',r,reference_observation(r['quote']))
    assert proof['selected_column']=='B' and proof['historically_observed_column']=='C'
    assert all(x['matched']=={'B':4,'C':0} for x in proof['references'])


def test_policy_source_index_checks_physical_title_and_final_dispatch():
    cat=SimpleNamespace(tables={'T4':ParameterTable('T4','本期制度.pptx',7,1,'北区奖励阶梯',[['金额','比例'],['100以下','1%']]),
        'T9':ParameterTable('T9','本期制度.pptx',2,1,'南区奖励阶梯',[['金额','比例'],['100以下','1%']])})
    q='阶梯原文的定位见制度PPT：北区第7页、南区第2页。';d=policy_locator(q);assert d
    r={'id':'R:1','quote':q};proof,paths=prove_policy_index(cat,r,d)
    assert proof['usage_pending'] and paths==[['policy_catalog','tables','T4'],['policy_catalog','tables','T9']]
    schedules={'north':{'layout':{'table':'T4'}},'south':{'layout':{'table':'T9'}}}
    m={'actual':{'expr':{'tier':{'output':'amount','selectors':[{'ref':'region'}],'cases':[{'values':['北区一组'],'schedule':'north'},{'values':['南区二组'],'schedule':'south'}]}}}}
    receipts={'R:1':{'components':[],'execution_evidence':deepcopy(proof)}}
    verify_policy_index_usage(receipts,m,schedules,{'actual'})
    assert receipts['R:1']['execution_evidence']['usage_pending'] is False
    wrong=deepcopy(m);wrong['actual']['expr']['tier']['cases'][0]['schedule']='south';wrong['actual']['expr']['tier']['cases'][1]['schedule']='north'
    with pytest.raises(ProgramError,match='制度页'):verify_policy_index_usage({'R:1':{'components':[],'execution_evidence':deepcopy(proof)}},wrong,schedules,{'actual'})
    with pytest.raises(ProgramError,match='资金计算'):verify_policy_index_usage({'R:1':{'components':[],'execution_evidence':deepcopy(proof)}},m,schedules,set())
    cat.tables['T4'].title='其他部门奖励阶梯'
    with pytest.raises(ProgramError,match='实际页标题'):prove_policy_index(cat,r,d)
    # A real numeric/additional rule must survive the locator recognizer.
    q2=q+'奖金低于100元时归零。';spans=reference_evidence_spans(q2)
    assert len(spans)==1 and spans[0][1]<len(q2)


@given(st.lists(st.sampled_from(['首次','续期','特殊']),max_size=40))
def test_policy_source_review_uses_complete_executed_routes_not_declared_categories(categories):
    from bonus_agent.adaptive_reference_evidence import current_policy_index_review
    selector=[{'ref':'contract_type'}];mid='fee'
    cases=[{'metric':mid,'schedule':f'fee_{i}','tables':['T1'],'values':[category],'selectors':selector}
           for i,category in enumerate(('首次','续期','特殊'))]
    proofs={'R1':{'kind':'policy_source_index','actual_dispatch':cases,'entries':[]}}
    projects={str(i):{'metrics':{mid:1},'traces':{mid:[{'kind':'schedule_selection','selectors':selector,
          'values':[category],'schedule':next(c['schedule'] for c in cases if c['values']==[category])}]}}
          for i,category in enumerate(categories)}
    before=deepcopy(proofs);result=current_policy_index_review(proofs,projects,{})['R1']
    assert proofs==before
    for declared,actual in zip(cases,result['actual_dispatch']):
        observed=actual['current_execution'];expected=categories.count(declared['values'][0])
        assert observed['all_project_traces_available'] and observed['population_projects']==len(categories)
        assert observed['observed_projects']==observed['observed_calls']==expected
        assert observed['scope']=='classified_route'
        assert {k:v for k,v in actual.items() if k!='current_execution'}==declared
    if projects:
        projects['0']['traces'].pop(mid)
        incomplete=current_policy_index_review(proofs,projects,{})['R1']
        assert all(not c['current_execution']['all_project_traces_available'] and c['current_execution']['observed_projects'] is None
                   for c in incomplete['actual_dispatch'])


def test_policy_source_review_links_only_actual_same_page_rule_and_distinguishes_dormant_branch():
    from bonus_agent.adaptive_reference_evidence import current_policy_index_review
    entry={'file':'policy.pptx','page':4,'table':'T1','actual_title':'北区｜特别事项按新费率执行','header':['金额','新费率','旧费率']}
    selector=[{'ref':'kind'}]
    proof={'R':{'kind':'policy_source_index','entries':[entry],'actual_dispatch':[
        {'metric':'fee','schedule':'old','tables':['T1'],'values':['旧'],'selectors':selector},
        {'metric':'fee','schedule':'new','tables':['T1'],'values':['新'],'selectors':selector}]}}
    rule=lambda file,where,quote:{'clause':{'source':{'file':file,'where':where},'quote':quote,'phase':'project_policy'}}
    rules={'A':rule('policy.pptx','第4页','特别事项按新费率执行'),
           'B':rule('policy.pptx','第5页','特别事项按新费率执行'),
           'C':rule('other.pptx','第4页','特别事项按新费率执行'),
           'D':rule('policy.pptx','第4页','没有原文的假规则')}
    projects={'1':{'metrics':{'fee':10},'traces':{'fee':[{'kind':'schedule_selection','selectors':selector,'values':['新'],'schedule':'new'}]}}}
    result=current_policy_index_review(proof,projects,rules)['R']
    assert [r['id'] for r in result['entries'][0]['related_original_rules']]==['A']
    assert result['actual_dispatch'][0]['current_execution']['observed_projects']==0
    assert result['actual_dispatch'][1]['current_execution']['observed_projects']==1
    # The same route is no longer dormant after a change in actual material.
    projects['2']={'metrics':{'fee':5},'traces':{'fee':[{'kind':'schedule_selection','selectors':selector,'values':['旧'],'schedule':'old'}]}}
    assert current_policy_index_review(proof,projects,rules)['R']['actual_dispatch'][0]['current_execution']['observed_projects']==1


def test_policy_source_review_does_not_equate_same_schedule_with_same_classification():
    from decimal import Decimal
    from bonus_agent.adaptive_reference_evidence import current_policy_index_review
    selector=[{'ref':'code'}];route=lambda value:{'metric':'fee','schedule':'shared','tables':['T1'],'values':[value],'selectors':selector}
    proofs={'R':{'kind':'policy_source_index','entries':[],'actual_dispatch':[route(1),route('1'),route(2)]}}
    event=lambda value,axes=selector:{'kind':'schedule_selection','selectors':axes,'values':[value],'schedule':'shared'}
    projects={'A':{'metrics':{'fee':10},'traces':{'fee':[event(Decimal('1.0')),event(1),event('1',[{'ref':'other'}])]}}}
    routes=current_policy_index_review(proofs,projects,{})['R']['actual_dispatch']
    assert [(r['current_execution']['observed_projects'],r['current_execution']['observed_calls']) for r in routes]==[(1,2),(0,0),(0,0)]


def test_named_recipient_source_replaces_only_nonessential_wrong_key_view():
    cat,data,pop,r=sample(4,1);cat.sheets['S4']=Sheet('S4','本期核对名单.xlsx','本期',list(cat.sheets['S2'].rows))
    cat.sheets['S2'].rows=[(*row,'金额' if i==0 else 10) for i,row in enumerate(cat.sheets['S2'].rows)]
    scope={'datasets':{'main':data['main']},'population':pop};ref={'datasets':{'recipients':data['recipients'],'discount':data['discount']},'checks':[]}
    ref['datasets']['recipients']['fields']['unused']=field('money');ref['datasets']['recipients']['sources'][0]['columns']['unused']='C'
    rules={'U:1':r,'P:1':{'phase':'roster','quote':'《本期核对名单.xlsx》C列文字中的姓名与比例即实际分配'}}
    before=deepcopy(ref);proof=prepare_authoritative_key_views(cat,scope,ref,rules)
    assert proof and ref['datasets']['recipients']['sources'][0]['sheet']=='S4'
    assert set(ref['datasets']['recipients']['fields'])=={'p','k'}
    assert not prepare_authoritative_key_views(cat,scope,ref,rules)
    before['datasets']['recipients']['fields']['unused']['rules']=['X:1'];rules['X:1']={'phase':'coefficient_policy','quote':'金额须另行计算'}
    with pytest.raises(ProgramError,match='非键依赖'):prepare_authoritative_key_views(cat,scope,before,rules)


def test_actual_recipient_consumer_must_use_named_workbook_and_portion_column():
    from bonus_agent.adaptive_reference_evidence import validate_named_recipient_contract
    cat,data,_,_=sample(3,1)
    cat.sheets['S4']=Sheet('S4','本期核对名单.xlsx','人员',[('期间','客户编号2','份额','姓名'),('202701','K0','甲100%','甲')])
    cat.sheets['S5']=Sheet('S5','旧底稿.xlsx','人员',list(cat.sheets['S4'].rows))
    data['actual_roster']=ds('S4',{'m':'A','k':'B','portion':'C','person':'D'},{'m':field('month'),'k':field('id'),'portion':field('text'),'person':field('text')},['m','k'])
    data['old_roster']=deepcopy(data['actual_roster']);data['old_roster']['sources'][0]['sheet']='S5'
    rules={'U:1':{'phase':'roster','quote':'《本期核对名单.xlsx》C列文字中的姓名与比例即客户经理的实际分配'}}
    roles={'manager':{'label':'客户经理','rules':['U:1'],'recipients':{'kind':'columns','dataset':'actual_roster','pairs':[{'name':'person'}],'text_share':'portion'}}}
    validate_named_recipient_contract(cat,rules,data,roles)
    roles['manager']['recipients']['dataset']='old_roster'
    with pytest.raises(ProgramError,match='指定的名单'):validate_named_recipient_contract(cat,rules,data,roles)
    roles['manager']['recipients']['dataset']='actual_roster';roles['manager']['recipients'].pop('text_share')
    with pytest.raises(ProgramError,match='指定的名单'):validate_named_recipient_contract(cat,rules,data,roles)


@settings(max_examples=14,deadline=None)
@given(st.integers(1,12),st.integers(0,12))
def test_actual_program_proof_owns_duplicate_not_additional_typed_checks(count,partial):
    from bonus_agent.adaptive_source_assertions import source_assertion_receipts
    cat,data,pop,r=sample(count,min(count,partial))
    generic={k:v for k,v in r.items() if k!='source_effect'}
    generic.update(id='V:1',quote='按实际第三列身份核查备用键的有效匹配。',phase='reference_mapping',level='source',operation='validation',kind='validation',formula=None)
    spec={'kind':'key_coverage_comparison','quote':r['quote'],'key_field':'key','alternatives':{'other':{'0':'B'}},
          'references':[{'dataset':name,'key_map':{'m':'p','key':'k'}} for name in ('recipients','discount')]}
    checks={'U:1':spec,'V:1':{**spec,'quote':generic['quote']}}
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    def run(checks,duplicates=None,inputs=inp):
        return source_assertion_receipts(cat,{}, {'U:1':r,'V:1':generic},data,inputs,{}, {},population=pop,period='2027-01',source_checks=checks,redundant_checks=duplicates)
    expected=run({'V:1':checks['V:1']});duplicates={};actual=run(checks,duplicates)
    assert actual==expected and set(duplicates)=={'U:1'} and duplicates['U:1']['actual_program_proof']==expected['U:1']
    assert 'V:1' in actual and actual['V:1']['execution_evidence']['structured_contract']
    for different in ({**spec,'quote':'不同真实原文'},{**spec,'kind':'policy_table_index'}):
        with pytest.raises(ProgramError):run({'U:1':different})
    with pytest.raises(ProgramError):run({'U:1':spec,'not_a_rule':spec})
    # A model duplicate cannot conceal a real missing current-source key.
    cat.sheets['S3'].rows.pop()
    broken=compile_inputs(cat,data,{}, {},period='2027-01');failed={}
    with pytest.raises(ProgramError) as exc:run(checks,failed,broken)
    assert exc.value.details['failure_code']=='source_key_comparison' and not failed


def test_policy_program_index_does_not_accept_a_different_parameter_usage_contract():
    from bonus_agent.adaptive_source_assertions import source_assertion_receipts
    cat=SimpleNamespace(tables={'T4':ParameterTable('T4','本期制度.pptx',7,1,'北区奖励阶梯',[['金额','比例'],['100以下','1%']]),
        'T9':ParameterTable('T9','本期制度.pptx',2,1,'南区奖励阶梯',[['金额','比例'],['100以下','1%']])})
    r={'id':'R:1','unit':'R','quote':'阶梯原文的定位见制度PPT：北区第7页、南区第2页。','phase':'reference_mapping','source_effect':'policy_source_index','source':{'file':'rules','where':'1'}}
    def run(checks=None,duplicates=None):return source_assertion_receipts(cat,{}, {'R:1':r},{},None,{}, {},source_checks=checks,redundant_checks=duplicates)
    proof=run();dup={}
    assert run({'R:1':{'kind':'policy_table_index','quote':r['quote'],'usage':'tier'}},dup)==proof
    assert dup['R:1']['actual_program_proof']==proof['R:1'] and proof['R:1']['execution_evidence']['usage_pending']
    with pytest.raises(ProgramError):run({'R:1':{'kind':'policy_table_index','quote':r['quote'],'usage':'parameters'}})


def test_workflow_overview_receipt_is_not_a_missing_financial_rule_or_new_source_parameter():
    from bonus_agent.adaptive_source_assertions import processing_overview_rule,source_assertion_receipts
    cat,data,pop,_=sample(4,1)
    r={'id':'W:1','unit':'W','quote':'3. 根据实际核算规则，处理原始数据，明确各项计算指标','phase':'reference_mapping','level':'source','operation':'binding','kind':'policy','source':{'file':'rules','where':'3'}}
    substantive={'id':'F:1','phase':'project_policy','quote':'应发=出货金额*奖金率'}
    assert processing_overview_rule(r)
    for q in ('按核算规则处理原始数据，明确奖金指标，费率为3%',
              r['quote']+'（剔除负数）','按核算规则，处理原始数据，明确毛利率指标','根据规则，处理原始数据，明确计算指标；仅取正数'):
        assert not processing_overview_rule({**r,'quote':q})
    inp=compile_inputs(cat,data,{}, {},period='2027-01')
    rules={'W:1':r,'F:1':substantive}
    assert not source_assertion_receipts(cat,{},rules,data,inp,{}, {})
    proof=source_assertion_receipts(cat,{},rules,data,inp,{}, {},workflow_overview=True)
    e=proof['W:1']['execution_evidence']
    assert set(e['actual_imported_sources'])==set(data) and e['remaining_basis_rule_ids']==['F:1']
    assert e['requires_complete_basis_rule_coverage_and_independent_review']
    from bonus_agent.adaptive_rules import coverage
    with pytest.raises(ProgramError) as exc:coverage(rules,{},phases=['reference_mapping','project_policy'],program_evidence=proof)
    assert exc.value.details['missing']==['F:1']
    with pytest.raises(ProgramError):source_assertion_receipts(cat,{},rules,data,None,{}, {},workflow_overview=True)
def _actual_lookup_basis(count,extra):
    from bonus_agent.recovery import fingerprint
    projects={};pool={}
    for i in range(count):
        key={'month':f'2027{(i%12)+1:02d}','item_id':f'item-{i}'}
        # Two logical keys may use one real physical row after a reshape.
        physical=f'values.xlsx/Sheet1!{i//2+2}'
        event={'kind':'query','dataset':'values','aggregate':'unique',
            'query':{'dataset':'values','match':{'period':{'key':'month'},'identifier':{'key':'item_id'}}},
            'rows':[physical],'selected':1,'items':[{'source':physical,'fields':{'period':key['month'],'identifier':key['item_id']}}]}
        ref=fingerprint(event);pool[ref]=event
        projects[str(i)]={'key_values':key,'traces':{'margin':[{'kind':'query_ref','id':ref}],'amount':[]}}
    return {'projects':projects,'key_fields':['month','item_id'],'metric_fields':{'margin':{},'amount':{}},'trace_pool':pool,
            'data_bindings':{'values':{'included':count+extra,'grain':{'kind':'unique','keys':['period','identifier']},'relationships':[]}}}


def test_complete_key_usage_proves_selected_logical_rows_not_loaded_row_count():
    from hypothesis import given,strategies as st
    from bonus_agent.adaptive_reference_evidence import current_full_key_reference_consumption
    @given(st.integers(min_value=1,max_value=20),st.integers(min_value=0,max_value=200))
    def check(n,extra):
        b=_actual_lookup_basis(n,extra);proof=current_full_key_reference_consumption(b)['values']
        assert proof['loaded_reference_rows']==n+extra and proof['actual_primary_objects']==n
        assert proof['distinct_selected_logical_reference_keys']==n
        assert proof['distinct_selected_physical_rows']==(n+1)//2
        assert proof['loaded_reference_rows_not_selected_by_current_metric_queries']==extra
        assert proof['all_actual_metric_queries_are_complete_primary_key_matches']
        assert proof['selected_calls_with_matching_item_key_values']==n
    check()


def test_scope_consumption_is_not_proved_from_partial_keys_or_incomplete_traces():
    from copy import deepcopy
    from bonus_agent.adaptive_reference_evidence import current_full_key_reference_consumption
    for kind in ('missing_trace','missing_query_ref','partial_key','wrong_selected_key','nonunique_source','more_used_than_loaded'):
        b=deepcopy(_actual_lookup_basis(2,2));e=next(iter(b['trace_pool'].values()))
        if kind=='missing_trace':b['projects']['0']['traces'].pop('margin')
        elif kind=='missing_query_ref':b['trace_pool'].pop(next(iter(b['trace_pool'])))
        elif kind=='partial_key':e['query']['match'].pop('period')
        elif kind=='wrong_selected_key':e['items'][0]['fields']['identifier']='outside-primary'
        elif kind=='nonunique_source':b['data_bindings']['values']['grain']['kind']='detail'
        elif kind=='more_used_than_loaded':b['data_bindings']['values']['included']=1
        assert current_full_key_reference_consumption(b)=={},kind


def test_missing_or_count_value_query_keeps_actual_scope_but_not_unobserved_item_proof():
    from bonus_agent.adaptive_reference_evidence import current_full_key_reference_consumption
    b=_actual_lookup_basis(2,3);a,z=b['trace_pool'].values()
    a.update(rows=[],selected=0,items=[]);z['items']=[];z['aggregate']='exists'
    p=current_full_key_reference_consumption(b)['values']
    assert p['objects_with_actual_lookup']==2 and p['objects_with_selected_reference_row']==1
    assert p['distinct_selected_logical_reference_keys']==1 and p['selected_calls_with_matching_item_key_values']==0
    assert p['loaded_reference_rows_not_selected_by_current_metric_queries']==4


def test_final_scope_review_cannot_show_loaded_count_without_its_actual_consumption_context():
    import pytest
    from copy import deepcopy
    from bonus_agent.adaptive_final_review_packets import final_review_facets,verify_final_partition
    from bonus_agent.adaptive_reference_evidence import current_full_key_reference_consumption
    from bonus_agent.recovery import fingerprint
    from bonus_core.engine.adaptive import ProgramError
    b=_actual_lookup_basis(3,9)
    count={**b['data_bindings']['values'],'actual_complete_key_consumption':current_full_key_reference_consumption(b)['values']}
    data={'totals':{'total':'100.00'},'rule_coverage':{'R1':{'phase':'scope_mapping','clause':{'quote':'仅主对象参与核算'}}},
          'source_counts':{'values':count}}
    facets=final_review_facets(data);scope=next(f for f in facets if f['input']['final_review_facet']['scope']=='rules:scope_mapping')
    assert scope['input']['source_counts']['values']==count
    bad=deepcopy(facets);victim=next(f for f in bad if f['id']==scope['id'])
    victim['input']['source_counts']['values'].pop('actual_complete_key_consumption');victim['input_digest']=fingerprint(victim['input'])
    with pytest.raises(ProgramError,match='参考数据计数上下文'):verify_final_partition(data,bad)
