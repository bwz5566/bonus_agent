"""Exact source-effect, scoped evidence and complete review packet invariants."""
from copy import deepcopy
from decimal import Decimal as D

import pytest
from hypothesis import given,settings,strategies as st

from bonus_agent.adaptive_scope import normalize_exact_numeric_predicates,normalize_primary_projection
from bonus_agent.adaptive_authority import source_authority_proofs
from bonus_agent.adaptive_rules import explicit_rule_effect,validate_clause_chunk,explicit_primary_sum_sequence,native_comparison_table_caption
from bonus_agent.adaptive_questions import (source_unit_answer_ids,source_unit_answer_key,compatible_source_answer_proof,
    SOURCE_ANSWER_SCOPE_VERSION,inventory_answer_ids,attach_confirmed_marker_notes,already_confirmed_marker_question)
from bonus_agent.adaptive_review_packets import mapping_review_facets,mapping_review_needed,validate_facet_review,observation_review,revalidated_authority_receipt
from bonus_agent.recovery import fingerprint
from bonus_agent.commission_sources import Catalog,ParameterTable
from bonus_core.engine.adaptive import CalculationProgram,Context,Record,ProgramError
from bonus_agent.adaptive_sources import compile_inputs
from test_adaptive_program import fixture,op,fld


@settings(max_examples=80,deadline=None)
@given(st.decimals(min_value=D('-1000000'),max_value=D('1000000'),places=6,allow_nan=False,allow_infinity=False),
       st.sampled_from(['ne','eq']),st.booleans())
def test_numeric_negation_identity_preserves_exact_signed_membership(value,cmp,reverse):
    c,ds,params,plan,_=fixture();program=CalculationProgram(compile_inputs(c,ds,params,{},period='2027-01'),plan,'2027-01')
    field=fld('amount');args=[field,op('neg',field)];before=op(cmp,*(args[::-1] if reverse else args))
    after,proof=normalize_exact_numeric_predicates(before,{'amount':{'kind':'money','nullable':False}})
    assert proof and after==op(cmp,field,0)
    ctx=Context(row=Record({'amount':value},'actual row'))
    expected=value!=0 if cmp=='ne' else value==0
    assert program.eval(before,ctx)==program.eval(after,ctx)==expected
    assert program.eval(before,ctx,exact=True)==program.eval(after,ctx,exact=True)==expected
    assert normalize_exact_numeric_predicates(after,{'amount':{'kind':'money','nullable':False}})==(after,None)
    assert normalize_exact_numeric_predicates(before,{'amount':{'kind':'number','nullable':True}})[0]==before


def _projection():
    fields={'month':{'kind':'month','nullable':False,'rules':['g']},'id':{'kind':'id','nullable':False,'rules':['g']}}
    source={'sheet':'S1','header_row':1,'start_row':2,'end_row':10,'columns':{'month':'A','id':'B'}}
    detail={'label':'原始明细','fields':{**deepcopy(fields),'amount':{'kind':'money','nullable':False}},
            'sources':[{'columns':{**source['columns'],'amount':'C'},**{k:v for k,v in source.items() if k!='columns'}}],
            'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    alias={'label':'项目视图','fields':fields,'sources':[source],'grain':{'kind':'unique','keys':['month','id'],'duplicates':'error','rules':['g']},'rules':['g']}
    return {'datasets':{'detail':detail,'projection':alias},'population':{'dataset':'projection','keys':['month','id'],'where':op('ne',fld('amount'),0),'rules':[]}}, {'g':{'quote':'月份和合同编号相同的记录归为同一合同','phase':'scope_mapping'}}


def test_primary_projection_uses_only_identical_physical_detail_and_keeps_all_rules():
    scope,rules=_projection();proof=normalize_primary_projection(scope,rules)
    assert proof and list(scope['datasets'])==['detail'] and scope['population']['dataset']=='detail'
    assert scope['population']['rules']==['g'] and scope['datasets']['detail']['rules']==['g']
    assert normalize_primary_projection(scope,rules) is None
    scope,rules=_projection();scope['datasets']['detail']['sources'][0]['start_row']=3
    assert normalize_primary_projection(scope,rules) is None
    scope,rules=_projection();scope['datasets']['other']=deepcopy(scope['datasets']['detail'])
    assert normalize_primary_projection(scope,rules) is None
    scope,rules=_projection();rules['g']['quote']='每行原始合同编号必须唯一，不得重复'
    assert normalize_primary_projection(scope,rules) is None
    scope,rules=_projection();scope['datasets']['projection']['grain']=[]
    assert normalize_primary_projection(scope,rules) is None
    scope,rules=_projection();scope['datasets']['projection']['invented_constraint']=True
    assert normalize_primary_projection(scope,rules) is None


def test_real_rule_effects_separate_classification_reference_reshape_and_scope():
    phrases={'首单后满12个月的新客户转为老客户':'project_policy',
             '新项目的适用奖励标准以首次发货6个月为界限':'project_policy',
             '客户预算表仅将明确月份列转为纵向的月份、客户编号、预算值，保留原金额':'reference_mapping',
             '如该部门没有业务负责人，会把业务负责人的部分归入部门奖金池':'roster'}
    for quote,phase in phrases.items():
        assert explicit_rule_effect(quote)['phase']==phase,quote
        unit={'file':'policy.md','where':'1','text':quote}
        ob,_=validate_clause_chunk({'R':unit},{'units':{'R':{'disposition':'operative','reason':'原件条款','clauses':[{'quote':quote,'meaning':quote,'kind':'policy','level':'source','operation':'population'}]}}})
        assert ob['R:1']['phase']==phase
    assert explicit_rule_effect('首次发货满12个月的旧项目不参与本期计算') is None
    assert explicit_rule_effect('所有业务主表以月份、编号为唯一键') is None


def test_explicit_multirow_answer_is_context_only_for_named_peer_in_same_table():
    source = {'file':'口径.md','where':'第8行','text':'| 东区 渠道激励 | 负责人、经办人 | 长期、短期 | % |'}
    peer = {**source,'where':'第9行','text':source['text'].replace('东区','西区')}
    q = {'id':'q1','related':'scope_mapping','decision_type':'material','scope_fingerprint':'current',
         'decision_key':'decision','text':'东区和西区的两份渠道激励表是否都只有两列？',
         'answer':'东区和西区的表都只有两列。','evidence':[
             {'file':'口径.md / 第8行','quote':source['text'],'ok':True,'kind':'original_quote'}]}
    orig = deepcopy(q)
    def ids(unit, answer=q, scope='current'):
        return source_unit_answer_ids(unit,[answer],scope=scope)
    assert ids(source)==ids(peer)=={'q1'}
    assert ids(peer,{**q,'answer':'补充说明：西区和东区表的实际列头为准。'})=={'q1'}
    assert q == orig
    old=source_unit_answer_key(peer,[],scope='current')
    new=source_unit_answer_key(peer,[q],scope='current')
    assert old!=new and not compatible_source_answer_proof(
        {'answer_scope_version':SOURCE_ANSWER_SCOPE_VERSION,'answer_key':old},new,new)
    assert not ids(peer,scope='past') and not ids(peer,scope=None)
    for update in ({'withdrawn':'更正'},{'answer':'只确认东区。'},{'text':'东区的渠道激励表有几列？'},
                   {'decision_key':''},{'answer':'东区和其他区域一样。'},{'decision_type':'identity'},
                   {'answer':'东区和西区分部都按原表'},{'answer':'关东区和西区都按原表'},
                   {'answer':'东区只有两列。西区情况未知。'}):
        assert not ids(peer,{**q,**update})
    for update in ({'file':'政策.md'},{'where':'第19行'},{'superseded_entirely':True},
                   {'text':peer['text'].replace('西区','北区')},{'text':peer['text'].replace('%','元')},
                   {'text':peer['text'].replace('激励','处罚')},{'active_text':'已被本期新规替换'}):
        assert not ids({**peer,**update})


def test_explicit_multirow_answer_requires_complete_distinct_identifiers():
    a='| AB 规则 | 名单 | 分类 |'
    b={'file':'notes.md','where':'第2行','text':a.replace('AB','ABX')}
    q={'id':'q1','decision_owner':'scope_mapping','decision_type':'binding','scope_fingerprint':'s',
       'decision_key':'d','text':'AB 和 ABX 的规则都按原表吗？','answer':'AB 和 ABX 都按原表',
       'evidence':[{'ok':True,'kind':'original_quote','file':'notes.md / 第1行','quote':a}]}
    assert source_unit_answer_ids(b,[q],scope='s')=={'q1'}
    for text in ('按 ABX 表处理','AB 和 ABXY 都按原表','只适用于 AAB 和 ABX'):
        assert not source_unit_answer_ids(b,[{**q,'answer':text}],scope='s')


def test_source_answer_invalidation_is_actual_quote_location_and_old_proof_safe():
    a={'file':'policy.md','where':'2','text':'退货是否纳入以确认结果为准。'};b={'file':'policy.md','where':'3','text':'费率取制度表。'}
    q={'id':'q1','related':'scope_mapping','decision_type':'policy','answer':'保留退货','evidence':[{'file':'policy.md / 2','quote':'退货是否纳入以确认结果为准。','ok':True,'kind':'original_quote'}]}
    empty=fingerprint([]);global_key=fingerprint([('q1','保留退货')]);ak=source_unit_answer_key(a,[q]);bk=source_unit_answer_key(b,[q])
    assert ak==global_key and bk==empty and source_unit_answer_ids(a,[q])=={'q1'} and source_unit_answer_ids(b,[q])==set()
    assert compatible_source_answer_proof({'answer_key':empty},bk,global_key)
    assert not compatible_source_answer_proof({'answer_key':empty},ak,global_key)
    assert compatible_source_answer_proof({'answer_key':bk,'answer_scope_version':SOURCE_ANSWER_SCOPE_VERSION},bk,global_key)
    changed={**q,'answer':'排除退货'};assert source_unit_answer_key(a,[changed])!=ak and source_unit_answer_key(b,[changed])==bk
    assert source_unit_answer_ids(b,[{**q,'evidence':[]}])=={'q1'}  # unlocalized old answer stays conservative
    assert inventory_answer_ids([q])==set() and inventory_answer_ids([{**q,'decision_type':'material'}])=={'q1'}
    assert source_unit_answer_ids({'file':'本批实际财务答复','where':'q1','text':q['answer'],'authority':{'kind':'question_answer','id':'q1'}},[q])=={'q1'}


def test_current_confirmed_marker_note_requires_actual_authority_period_and_no_conflict():
    units={'A':{'file':'confirmed.md','where':'1','text':'本文件记录本批已取得的真实财务确认。适用于2027-01。待确认事项，以下列已经确认的内容为准。'},
           'B':{'file':'confirmed.md','where':'2','text':'本批订单明细中「状态」列值为「取消」的行不参与核算。'},
           'C':{'file':'notes.md','where':'1','text':'原件保留「状态」列，非零行标记取消，是否采用该标记以实际财务确认及规则为准。'}}
    cat=Catalog([]);cat.blocks=deepcopy(units);local=deepcopy(units)
    proof=attach_confirmed_marker_notes(cat,local,'2027-01');assert set(proof)=={'C'} and proof['C'][0]['unit']=='B'
    question={'text':'是否采用取消标记？','missing':'取消标记是否排除','decision_type':'policy'}
    evidence=[{'file':'notes.md / 1','quote':units['C']['text'],'ok':True,'kind':'original_quote'}]
    assert already_confirmed_marker_question(cat,question,evidence)
    assert not already_confirmed_marker_question(cat,{**question,'answer':'确认'},evidence)
    assert not attach_confirmed_marker_notes(Catalog([]),deepcopy(units),'2027-02')
    conflict=deepcopy(units);conflict['D']={'file':'confirmed.md','where':'3','text':'状态为取消的记录仍参与核算。'}
    assert not attach_confirmed_marker_notes(Catalog([]),conflict,'2027-01')


def test_mapping_review_packets_cover_every_actual_field_rule_and_global_dependency():
    scope,rules=_projection();normalize_primary_projection(scope,rules);ds=scope['datasets']['detail']
    for i in range(27):
        name='field_'+str(i);ds['fields'][name]={'kind':'text','nullable':True,'rules':['g']};ds['sources'][0]['columns'][name]='D'
    data={'period':'2027-01','rules':rules,'physical_sheets':[{'id':'S1','file':'detail.xlsx','header_candidates':[['actual header']]},{'id':'S2','file':'aux.xlsx'}]}
    assert mapping_review_needed('scope_mapping',scope)
    facets=mapping_review_facets(data,scope,field_chunk=8);assert facets and len(facets)>=5
    assert set().union(*(set(f['rule_ids']) for f in facets))==set(rules)
    field_facets=[f for f in facets if f['kind']=='fields'];assert set().union(*(set(f['input']['reviewed_fields']) for f in field_facets))==set(ds['fields'])
    assert all(len(f['input']['reviewed_fields'])<=8 and [p['id'] for p in f['input']['physical_sheets']]==['S1'] for f in field_facets)
    assert any(f['kind']=='global' and f['candidate']['population']==scope['population'] for f in facets)
    first=field_facets[0];actual=first['input']['reviewed_fields'][0]
    validate_facet_review(first,{'status':'REVISE','patches':[{'op':'set','path':['datasets','detail','fields',actual,'label'],'value':'真实列名称'}]},scope,owner='scope_mapping')
    with pytest.raises(ProgramError):validate_facet_review(first,{'status':'REVISE','patches':[{'op':'set','path':['population','where'],'value':True}]},scope,owner='scope_mapping')
    with pytest.raises(ProgramError):validate_facet_review(first,{'status':'REVISE','replacement':scope},scope,owner='scope_mapping')


def test_mapping_field_facet_knows_actual_primary_key_column_and_alternative_same_header():
    fields={k:{'kind':'text','nullable':False,'rules':r} for k,r in [('order',['key']),('member',['key','choice']),('member_raw',['compare'])]}
    ds={'label':'实际订单','fields':fields,'grain':{'kind':'detail','keys':['order','member'],'duplicates':'keep'},'relationships':[],
        'sources':[{'sheet':'S1','header_row':1,'start_row':2,'columns':{'order':'A','member':'E','member_raw':'C'}}],'rules':['key']}
    scope={'datasets':{'detail':ds},'population':{'dataset':'detail','keys':['order','member'],'where':True,'rules':['key']}}
    catalogue={'key':{'quote':'订单号、会员简称2是主键。','phase':'scope_mapping'},
               'choice':{'quote':'会员简称2取订单明细E列，按实际财务确认。','phase':'scope_mapping'},
               'compare':{'quote':'按本期非零交易记录核对订单二键。原始订单表的C、E两列会员简称在3条记录上不同；E二键对分配名单、毛利率均能匹配完整的本期5个订单，C列只能匹配4个。这里的订单数只是字段选择的覆盖证据；从新材料重新计算，不作为预设行数或验收目标。','phase':'reference_mapping'}}
    data={'period':'2027-01','rules':{'key':catalogue['key']},'physical_sheets':[{'id':'S1','file':'orders.xlsx','header_candidates':[{'row':1,'cells':{'A':'订单号','C':'会员简称','E':'会员简称'}}]}]}
    facets=mapping_review_facets(data,scope,field_chunk=1,actual_rule_catalogue=catalogue)
    f=next(x for x in facets if x['kind']=='fields' and x['input']['reviewed_fields']==['member_raw']);p=f['input']
    assert p['actual_primary_key_bindings']['sources'][0]['columns']['member']=='E'
    assert p['actual_primary_key_bindings']['rules']['choice']['quote']==catalogue['choice']['quote']
    group,=p['actual_same_header_field_roles'];assert group['heading']=='会员简称'
    assert {v['field']:(v['column'],v['is_population_key']) for v in group['fields']}=={'member':('E',True),'member_raw':('C',False)}
    assert group['actual_comparison_rules'][0]['selected_column']=='E' and group['actual_comparison_rules'][0]['alternate_columns']==['C']
    assert 'member' not in f['candidate']['datasets']['detail']['fields']  # read-only, not patchable in this facet


def test_mapping_wide_table_review_shows_actual_converted_labels_rejects_parser_objects():
    from bonus_agent.commission_sources import Sheet
    from bonus_agent.adaptive_sources import validate_unpivot_shapes,_unpivot_view
    from bonus_agent.adaptive_compiler import validate_reference_contract
    c=Catalog([]);c.sheets['S1']=Sheet('S1','targets.xlsx','Targets',[('地区','求和项:1月收入','求和项:2月收入'),('北方',120,150)])
    fields={k:{'kind':kind,'nullable':False,'rules':['R']} for k,kind in [('area','text'),('month','month'),('target','money')]}
    source={'sheet':'S1','header_row':1,'start_row':2,'columns':{'area':'A'},'unpivot':{'columns':['B','C'],'label':'month','value':'target'}}
    ds={'label':'指标表','purpose':'lookup','fields':fields,'sources':[source],'grain':{'kind':'unique','keys':['area','month'],'duplicates':'error'},'rules':['R']}
    candidate={'datasets':{'targets':ds},'checks':[]};data={'period':'203104','physical_sheets':[{'id':'S1','file':'targets.xlsx'}],
        'rules':{'R':{'quote':'以实际对应月份和地区取指标。','phase':'reference_mapping'}}}
    f=next(x for x in mapping_review_facets(data,candidate,actual_catalog=c) if x['kind']=='structure')
    labels,=f['input']['actual_unpivot_label_values'];assert labels['label_is_field_id_not_parser']
    assert [(x['column'],x['actual_converted_label']) for x in labels['actual_columns']]==[('B','203101'),('C','203102')]
    from bonus_agent.adaptive_review_packets import verified_wide_view_question
    state={'adaptive_mapping_pending':{'reference_mapping':{'candidate':candidate,'digest':fingerprint(candidate)}},
        'events':[{'node':'reference_mapping/分片待审核合同','status':'PASS','result':{'candidate_digest':fingerprint(candidate)}}]}
    question={'decision_type':'binding','text':'当前候选 targets 的 month、target 是否拆行？','options':['按B/C列拆成长表','保留宽表与对应月份列']}
    evidence=[{'ok':True,'kind':'physical_cell','file':'targets.xlsx/Targets!B1','quote':'求和项:1月收入'}]
    checked=verified_wide_view_question(c,state,'reference_mapping',question,evidence,'203104')
    assert checked['representation_only'] and checked['candidate_digest']==fingerprint(candidate)
    assert not verified_wide_view_question(c,state,'reference_mapping',{**question,'options':['拆成长表','保留宽表并把空值归零']},evidence,'203104')
    assert not verified_wide_view_question(c,{**state,'events':[]},'reference_mapping',question,evidence,'203104')
    assert not verified_wide_view_question(c,state,'reference_mapping',question,[{**evidence[0],'file':'targets.xlsx/Targets!D1'}],'203104')
    bad=deepcopy(candidate);bad['datasets']['targets']['sources'][0]['unpivot']['label']={'field':'month','parse':{'pattern':'x','group':1}}
    for validator in (lambda:validate_unpivot_shapes(bad['datasets'],owner='reference_mapping'),
        lambda:_unpivot_view(c.sheets['S1'],bad['datasets']['targets']['sources'][0],fields,'203104','reference_mapping'),
        lambda:validate_reference_contract(c,{}, {},'203104',{'datasets':{}},bad)):
        with pytest.raises(ProgramError) as exc:validator()
        assert exc.value.details['failure_code']=='unpivot_shape'


def test_mapping_packets_preserve_cross_phase_obligations_constants_and_unbound_headers():
    scope,rules=_projection();normalize_primary_projection(scope,rules);ds=scope['datasets']['detail']
    ds['fields']['unit_rate']={'kind':'ratio','nullable':False,'rules':['rate']}
    ds['sources'][0]['constants']={'unit_rate':{'sheet':'S2','row':3,'column':'B','value':'0.2','rules':['rate']}}
    data={'period':'2027-01','rules':rules,'required_basis_metrics':{'rate':{'meaning':'制度费率来源'}},
          'source_binding_requirements':{'hist':{'quote':'还需要实际历史表'}},'global_binding_assertions':{'g':['原件表头']},
          'actual_population_boundary':{'g':rules['g']['quote']},'project_keys':['month','id'],
          'physical_sheets':[{'id':'S1','file':'detail.xlsx','header_candidates':[{'row':1,'cells':{'A':'月份'}}]},
                             {'id':'S2','file':'policy.xlsx','header_candidates':[{'row':2,'cells':{'B':'费率'}}]},
                             {'id':'S3','file':'history.xlsx','header_candidates':[{'row':1,'cells':{'A':'历史月份'}}]}]}
    facets=mapping_review_facets(data,scope,field_chunk=1,rule_chunk=1);assert facets
    field=next(f for f in facets if f['kind']=='fields' and f['input']['reviewed_fields']==['unit_rate'])
    assert field['candidate']['datasets']['detail']['sources'][0]['constants']==ds['sources'][0]['constants']
    assert {p['id'] for p in field['input']['physical_sheets']}=={'S1','S2'}
    glob=[f for f in facets if f['kind']=='global'];assert set().union(*(set(f['rule_ids']) for f in glob))=={'g','rate','hist'}
    for f in glob:
        assert f['input']['project_keys']==data['project_keys']
        assert any(p['id']=='S3' and p['header_candidates'] for p in f['input']['physical_inventory'])
        assert f['input']['all_actual_dataset_bindings']['detail']['sources'][0]['constants']==ds['sources'][0]['constants']
    assert any(f['input'].get('required_basis_metrics')==data['required_basis_metrics'] for f in glob)
    assert any(f['input'].get('source_binding_requirements')==data['source_binding_requirements'] for f in glob)


def test_observation_review_requires_actual_complete_noncontradictory_evidence():
    complete={'complete':True,'findings':[]}
    assert observation_review(complete,owner='scope_mapping',task='facet')['actual_observation']==complete
    assert observation_review(complete,owner='scope_mapping',task='facet')['status']=='PASS'
    rejected={'status':'REVISE','reason':'全部正确，无需修订','patches':[]}
    assert observation_review(rejected,owner='scope_mapping',task='facet')==rejected  # never manufactures PASS
    for invalid in ({'complete':False,'findings':[]},{'complete':True,'findings':[],'status':'REVISE'},
                    {'complete':True,'findings':[{'reason':'差异','patches':[]}]}):
        with pytest.raises(ProgramError):observation_review(invalid,owner='scope_mapping',task='facet')
    patch={'op':'set','path':['datasets','detail','fields','id','label'],'value':'订单编号'}
    raw={'complete':True,'findings':[{'reason':'原文明确订单编号','patches':[patch]}]}
    revised=observation_review(raw,owner='scope_mapping',task='facet')
    assert revised['status']=='REVISE' and revised['patches']==[patch] and revised['actual_observation']==raw


def test_mapping_facets_carry_actual_citations_without_claiming_other_phase_coverage():
    from bonus_agent.adaptive_review_packets import mapping_linked_rule_evidence
    scope,rules=_projection();normalize_primary_projection(scope,rules);ds=scope['datasets']['detail']
    names=list(ds['fields']);assert len(names)>1
    field=names[0];ds['fields'][field]['rules']=['linked']
    catalogue={**{rid:{**r,'phase':'scope_mapping'} for rid,r in rules.items()},
       'linked':{'unit':'U2','quote':'判断列保留原值，数值不是排除标记。','phase':'reference_mapping','source':{'file':'policy.md','where':'第6行'}},
       'unrelated':{'unit':'U3','quote':'另一指标','phase':'roster','source':{'file':'other.md','where':'第9行'}}}
    data={'period':'2027-01','rules':rules,'physical_sheets':[{'id':'S1','file':'detail.xlsx','physical_sheet_name':'Sheet1','contract_sheet_value':'S1'}]}
    original=deepcopy(scope);facets=mapping_review_facets(data,scope,field_chunk=1,actual_rule_catalogue=catalogue);assert facets and scope==original
    selected=next(f for f in facets if f['kind']=='fields' and f['input']['reviewed_fields']==[field]);links=selected['input']['actual_linked_rule_references']
    assert set(links)=={'linked'} and links['linked']['quote']==catalogue['linked']['quote'] and links['linked']['responsible_phase']=='reference_mapping'
    assert 'linked' not in selected['rule_ids'] and 'linked' not in selected['input']['rules']
    for other in facets:
        if other['kind']=='fields' and other is not selected:assert 'linked' not in other['input'].get('actual_linked_rule_references',{})
        if other['kind']=='global':assert other['input']['actual_candidate_rule_index']['linked']=='reference_mapping' and 'unrelated' not in other['input']['actual_candidate_rule_index']
    assert set(mapping_linked_rule_evidence(scope,catalogue,rules))=={'linked'}
    altered=deepcopy(scope);altered['datasets']['detail']['fields'][field]['rules']=['nonexistent']
    assert not mapping_linked_rule_evidence(altered,catalogue,rules)  # no invented evidence


def test_multi_source_structure_review_is_physically_partitioned_and_path_scoped():
    scope,rules=_projection();normalize_primary_projection(scope,rules);ds=scope['datasets']['detail']
    ds['sources']=[dict(deepcopy(ds['sources'][0]),sheet=sid) for sid in ('S1','S2','S3')]
    data={'period':'2027-01','rules':rules,'physical_sheets':[{'id':sid,'file':sid+'.xlsx','preview':[1,2]} for sid in ('S1','S2','S3')]}
    assert mapping_review_needed('scope_mapping',scope)
    facets=mapping_review_facets(data,scope);assert facets
    sources=[f for f in facets if f['kind']=='source'];assert len(sources)==3
    for i,f in enumerate(sources):
        assert f['input']['reviewed_source_index']==i and [p['id'] for p in f['input']['physical_sheets']]==[f'S{i+1}']
        assert f['candidate']['datasets']['detail']['sources'][i]['end_row']==10
        assert all(path[3]==i for path in f['allowed_paths'])
        with pytest.raises(ProgramError):validate_facet_review(f,{'status':'REVISE','patches':[{'op':'set','path':['datasets','detail','sources',(i+1)%3,'end_row'],'value':20}]},scope,owner='scope_mapping')


@pytest.mark.parametrize('period,count',[('2028-04',3),('2031-12',8),('2029-01~2029-02',2)])
def test_registered_confirmation_scope_uses_actual_registered_files_not_row_filter(period,count):
    from bonus_agent.adaptive_authority import self_document_registered_scope_limit
    from bonus_agent.adaptive_compiler import source_semantic_recognizers,canonicalize_reviewed_rule_proposals
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    from bonus_agent.registered_confirmations import verify_registrations
    quote=(f'仅适用于核算期间 {period}，且本批 {count} 份原始上传材料和场景说明的文件指纹全部与登记版本一致的案卷。'
           '其他期间、制度修订、原始数据变动时重新核对适用范围。'
           '本文件整理此前已收到的财务答复和已核对的原文定位，不是参考答案，不确认任何本期核算结果，也不替代本案总额确认或独立复核。')
    unit={'file':'decisions.md','where':'第5行','text':quote}
    guard=self_document_registered_scope_limit(quote)
    assert guard['declared_period']==period and guard['raw_material_count']==count and guard['includes_guide']
    assert not self_document_registered_scope_limit(quote+' 所有小于0的奖金归零。')
    assert not self_document_registered_scope_limit(quote.replace('不是参考答案','最终答案'))
    old_effects=source_unit_effects(unit,source_semantic_recognizers('actual_source_effects_v13'))
    assert not any(x['effect']=='self_document_registered_scope_limit' for x in old_effects)
    candidate={'U':{'disposition':'operative','reason':'文档适用边界','clauses':[{'quote':quote,'meaning':quote,'level':'source','operation':'validation','kind':'validation'}]}}
    _,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),{'U':unit},candidate)
    assert rules['U:1']['source_effect']=='self_document_registered_scope_limit' and rules['U:1']['phase']=='reference_mapping'
    assert not source_authority_proofs({'U':unit},rules,period)  # a self-claim isn't a registration
    raw={f'raw{i}.xlsx':fingerprint(i) for i in range(count)}
    registered={**raw,'guide.md':fingerprint('guide')};scope={'organization':'工程部','award':'业务奖','mode':'configured'}
    entries={'decisions.md':{'period':period,'material_hashes':registered,'guide_name':'guide.md','document_sha256':fingerprint('decisions'),'business_scope':scope}}
    actual={**registered,'decisions.md':fingerprint('decisions'),'output.md':fingerprint('report')}
    proofs=verify_registrations(entries,actual,raw,period,scope)
    unit['registered_confirmation_proof']=proofs['decisions.md']
    result=source_authority_proofs({'U':unit},rules,period)['U:1']
    assert result['kind']=='self_document_registered_scope_limit' and result['does_not_approve_amounts']
    assert not source_authority_proofs({'U':unit},rules,'2039-01')
    assert not source_authority_proofs({'U':{**unit,'registered_confirmation_proof':{**proofs['decisions.md'],'raw_material_names':[]}}},rules,period)
    for changed in ({**actual,'raw0.xlsx':fingerprint('changed')},{**actual,'decisions.md':fingerprint('changed')}):
        with pytest.raises(ValueError):verify_registrations(entries,changed,raw,period,scope)
    with pytest.raises(ValueError):verify_registrations(entries,actual,raw,period,{**scope,'organization':'另一部门'})
    with pytest.raises(ValueError):verify_registrations(entries,actual,list(raw)+['another.xlsx'],period,scope)
    if '~' in period:
        first=period.split('~')[0];child=verify_registrations(entries,actual,raw,first,scope,parent_period=period)
        assert source_authority_proofs({'U':{**unit,'registered_confirmation_proof':child['decisions.md']}},rules,first)['U:1']['does_not_approve_amounts']
        with pytest.raises(ValueError):verify_registrations(entries,actual,raw,first,scope)


def test_source_authority_proofs_require_current_actual_scope_and_all_substantive_decisions():
    units={
      'prelude':{'file':'approved.md','where':'1','text':'本文件记录本批已取得的真实财务确认。适用于2027-01~2027-03。待确认事项，以下列已经确认的内容为准；原仅适用3月的舍入说明，现已由财务确认扩展为下列全期口径。'},
      'snapshot':{'file':'approved.md','where':'2','text':'现有风险快照用于本期全部对象。'},
      'average':{'file':'approved.md','where':'3','text':'客户月平均出货按本年1月累计至所属月份，再除实际出货月份数。'},
      'round':{'file':'approved.md','where':'4','text':'按人员汇总后四舍五入到两位。'},
      'old':{'file':'舍入确认.md','where':'1','text':'适用范围：202703核算；不自动适用于其他批次。'},
      'need':{'file':'notes.md','where':'1','text':'跨期使用同一快照及月平均的实际计算窗口须依据适用规则或财务确认。'},
      'limited':{'file':'notes.md','where':'2','text':'已有的《舍入确认》明确只适用于3月，不自动扩大到其他月份。'},
      'guard':{'file':'notes.md','where':'3','text':'未确认的跨期业务口径应有明确证据，不得根据验收金额倒推。'},
      'mixed':{'file':'notes.md','where':'4','text':'使用同一快照且所有负值归零须依据规则或财务确认。'}}
    phases={'snapshot':'coefficient_policy','average':'project_policy','round':'roster'}
    rules={uid:{'unit':uid,'quote':u['text'],'phase':phases.get(uid,'reference_mapping'),'operation':'calculation' if uid in phases else 'validation'} for uid,u in units.items() if uid not in ('prelude','old')}
    proofs=source_authority_proofs(units,rules,'2027-01~2027-03')
    assert set(proofs)=={'need','limited','guard'}
    assert {x['decision_rule'] for x in proofs['need']['decisions']}=={'snapshot','average'}
    assert proofs['limited']['old_scope']['unit']=='old' and {x['decision_rule'] for x in proofs['limited']['decisions']}=={'round'}
    missing=deepcopy(rules);missing.pop('average');assert 'need' not in source_authority_proofs(units,missing,'2027-01~2027-03')
    assert 'need' not in source_authority_proofs(units,rules,'2027-01')  # range prefix is not exact authority
    assert 'limited' not in source_authority_proofs(units,rules,'2028-03')  # same month, wrong year
    assert source_authority_proofs(units,rules,'2027-03')['limited']['kind']=='original_scope_limit'
    duplicate=deepcopy(units);duplicate['other']={'file':'approved.md','where':'9','text':'另一风险快照用于本期全部对象。'}
    c=deepcopy(rules);c['other']={'unit':'other','quote':duplicate['other']['text'],'phase':'coefficient_policy','operation':'adjustment'}
    assert 'need' not in source_authority_proofs(duplicate,c,'2027-01~2027-03')  # conflicting scope witnesses are not guessed


@pytest.mark.parametrize('year,month',[(2027,3),(2032,6),(2028,1)])
def test_document_own_scope_is_authority_not_global_population(year,month):
    from bonus_agent.adaptive_authority import self_document_scope_limit
    from bonus_agent.adaptive_compiler import source_semantic_recognizers,canonicalize_reviewed_rule_proposals
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    month_label=f'{year}-{month:02d}';whole=f'{year}-01~{year}-12'
    quote=f'适用范围：本说明的{year}{month:02d}核算；不自动适用于其他批次或其他规则。'
    old={'file':'人员舍入说明.md','where':'第3行','text':quote}
    assert self_document_scope_limit(quote)['declared_period']==month_label
    assert not self_document_scope_limit(quote+' 所有小于0的奖金归零。')
    assert not self_document_scope_limit(f'本期核算范围：{month_label}。')
    assert not self_document_scope_limit(f'适用范围：本说明的{year}{month:02d}核算；不自动适用于其他批次，未回款不发。')
    assert not any(e['effect']=='self_document_scope_limit' for e in source_unit_effects(old,source_semantic_recognizers('actual_source_effects_v10')))
    candidate={'old':{'disposition':'operative','reason':'错把旧说明当作主集合','clauses':[{'quote':quote,'meaning':quote,'level':'source','operation':'population','kind':'policy'}]}}
    witness={};_,actual,_=canonicalize_reviewed_rule_proposals(Catalog([]),{'old':old},candidate,semantic_witness=witness)
    rule=actual['old:1'];assert rule['phase']=='reference_mapping' and rule['operation']=='validation' and rule['source_effect']=='self_document_scope_limit'
    from bonus_agent.adaptive_source_semantics import SOURCE_SEMANTIC_VERSION
    assert rule.get('formula') is None and witness['version']==SOURCE_SEMANTIC_VERSION
    assert source_authority_proofs({'old':old},actual,month_label)['old:1']['kind']=='self_document_original_scope'
    assert not source_authority_proofs({'old':old},actual,f'{year+1}-{month:02d}')
    units={'old':old,'extension':{'file':'approved.md','where':'第1行','text':f'本文件记录本批已取得的真实财务确认。适用于{whole}。待确认事项，以下列已经确认的内容为准；原仅适用{month}月的舍入说明，现已由财务确认扩展为下列全期口径。'},
        'limit':{'file':'notes.md','where':'第8行','text':f'已有的《人员舍入说明》明确只适用于{month}月，不自动扩大到其他月份。'},
        'decision':{'file':'approved.md','where':'第2行','text':'按人员汇总后四舍五入到两位。'}}
    full={**actual,'limit:1':{'unit':'limit','phase':'reference_mapping','operation':'validation','quote':units['limit']['text']},
        'decision:1':{'unit':'decision','phase':'roster','operation':'validation','quote':units['decision']['text']}}
    proof=source_authority_proofs(units,full,whole)['old:1']
    assert proof['kind']=='self_document_scope_extension' and proof['linked_scope_authority_rule']=='limit:1'
    assert proof['not_primary_population_filter'] and {v['decision_rule'] for v in proof['decisions']}=={'decision:1'}
    no_decision={k:v for k,v in full.items() if k!='decision:1'}
    assert 'old:1' not in source_authority_proofs(units,no_decision,whole)
    no_link={k:v for k,v in full.items() if k!='limit:1'}
    assert 'old:1' not in source_authority_proofs(units,no_link,whole)


def test_native_table_caption_and_primary_sequence_do_not_become_duplicate_financial_rules():
    c=Catalog([]);title='计划收入 VS 实际收入 的奖金调整'
    c.tables['T1']=ParameterTable('T1','policy.pptx',3,1,title+' | 无计划时系数为1',[['','<50%','50%以上'],['收入任务','0.8','1.1']])
    unit={'file':'policy.pptx','where':'第3页','text':title}
    assert native_comparison_table_caption(unit,c)['table']=='T1'
    assert native_comparison_table_caption({**unit,'where':'第4页'},c) is None
    assert native_comparison_table_caption({**unit,'text':'无计划时系数为1'},c) is None
    raw_ratio='库存金额 VS 客户月平均金额';c.tables['T2']=ParameterTable('T2','policy.pptx',4,1,raw_ratio,[['','<50%','50%以上'],['库存清理','0.8','1.1']])
    assert native_comparison_table_caption({'file':'policy.pptx','where':'第4页','text':raw_ratio},c) is None
    q='先汇总每个合同的金额（计算基数），再按合同计算奖金和各项系数'
    assert explicit_primary_sum_sequence(q)=='先汇总每个合同的金额(计算基数)'
    assert explicit_rule_effect(q)['phase']=='project_policy'
    assert explicit_primary_sum_sequence(q+'并额外扣减10%') is None
    assert explicit_rule_effect('管理部门按实际职责比例提供完整人员名单后再分配。')['phase']=='roster'
    assert explicit_rule_effect('客户付款后再发放。') is None


def test_program_authority_revalidation_never_reuses_changed_mapping_or_other_reviewer():
    a={'datasets':{'X':{'fields':{'amount':{'kind':'money'}}}},'checks':[],'authority_proofs':{'r':{'source_digest':'old'}}}
    b=deepcopy(a);b['authority_proofs']['r']['source_digest']='current'
    receipt={'output':fingerprint(a),'status':'PASS','reviewer':'actual-pro','facet_review_digest':'actual-facets'}
    verified=revalidated_authority_receipt(a,b,receipt,'actual-pro')
    assert verified['output']==fingerprint(b) and verified['prior_facet_review_digest']=='actual-facets' and 'facet_review_digest' not in verified
    assert verified['prior_reviewed_output']==fingerprint(a)
    assert revalidated_authority_receipt(a,b,receipt,'different-pro') is None
    b['datasets']['X']['fields']['amount']['kind']='text'
    assert revalidated_authority_receipt(a,b,receipt,'actual-pro') is None


def test_reference_facet_review_gets_actual_program_owned_rule_and_proof_as_one_scoped_packet():
    scope,rules=_projection();normalize_primary_projection(scope,rules)
    claims={'K:1':'原文键核对','I:1':'制度索引原文'}
    proofs={rid:{'components':[['actual',rid]],'execution_evidence':{'actual_rule':quote}} for rid,quote in claims.items()}
    supplied={'period':'2027-01','rules':rules,'program_owned_source_assertions':claims,'program_verified_reference_source_receipts':proofs}
    facets=mapping_review_facets(supplied,scope,rule_chunk=1)
    assert facets
    for rid,proof in proofs.items():
        matching=[f for f in facets if rid in f['rule_ids'] and f['kind']=='global']
        assert len(matching)==1
        packet=matching[0]['input']
        assert packet['program_owned_source_assertions']=={rid:claims[rid]}
        assert packet['program_verified_reference_source_receipts']=={rid:proof}
    assert all('program_verified_reference_source_receipts' not in f['input'] for f in facets if f['kind']!='global')


@settings(max_examples=25,deadline=None)
@given(row=st.integers(2,30),rate=st.integers(1,10),cols=st.lists(st.integers(2,20),min_size=2,max_size=5,unique=True))
def test_program_owned_review_projection_carries_full_candidate_identity(row,rate,cols):
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    from bonus_agent.adaptive_audit import review_evidence,VERSION
    layout={'table':'T','orientation':'columns','rate_row':row,'band_row':1,'columns':cols}
    candidate={'schedules':{'first':{'layout':layout,'method':'whole','rules':['source'], 'extra_editable_value':rate}}}
    evidence=[{'path':['schedules','first','layout'],'value':deepcopy(layout),'source':{'kind':'native','table':'T','physical_row':row}}]
    view,projection=project_program_owned_review(candidate,evidence)
    assert 'layout' not in view['schedules']['first'] and 'layout' in candidate['schedules']['first']
    assert projection['full_candidate_digest']==fingerprint(candidate) and projection['editable_candidate_digest']==fingerprint(view)
    assert projection['fields'][0]['value']==layout
    for path in (['schedules','first','layout'],['schedules','first','layout','rate_row'],['schedules','first'],['schedules']):
        with pytest.raises(ProgramError,match='只读证据'):
            validate_projected_review_patch({'status':'REVISE','patches':[{'op':'remove','path':path}]},projection,owner='coefficient_policy',task='actual')
    validate_projected_review_patch({'status':'REVISE','patches':[{'op':'set','path':['schedules','first','rules'],'value':['correct']}]},projection,owner='coefficient_policy',task='actual')
    response={'status':'PASS','reason':'actual fixture source and metadata checked'}
    event={'node':'actual/独立复核','status':'PASS','result':response,'review_base':candidate,'review_base_digest':fingerprint(candidate),
        'request':{'semantic_review_policy':VERSION,'thinking':True,'actual_review_projection':projection,'simulated':True}}
    proof=review_evidence([event],'actual',response,candidate=candidate)
    assert proof['reviewed_full_candidate_digest']==fingerprint(candidate) and proof['program_owned_projection_digest']==fingerprint(projection)
    broken=deepcopy(event);broken['request']['actual_review_projection']['fields'][0]['value']['rate_row']+=1
    assert review_evidence([broken],'actual',response,candidate=candidate) is None
    broken=deepcopy(event);broken['request']['actual_review_projection']['editable_candidate_digest']='fake'
    assert review_evidence([broken],'actual',response,candidate=candidate) is None


@settings(max_examples=25,deadline=None)
@given(required=st.lists(st.text(alphabet='ABCDE',min_size=1,max_size=5),min_size=1,max_size=5,unique=True),
       optional=st.lists(st.text(alphabet='vwxyz',min_size=1,max_size=5),min_size=1,max_size=5,unique=True))
def test_program_required_rule_prefix_preserves_editable_optional_rules(required,optional):
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    from bonus_agent.adaptive_audit import review_evidence,VERSION
    path=['schedules','factor','rules']
    candidate={'schedules':{'factor':{'rules':required+optional,'negative':'error'}}}
    fields=[{'path':path,'value':required,'mode':'required_prefix','source':{'kind':'actual_native_rules'}},
            {'path':['schedules','factor','negative'],'value':'error','source':{'kind':'amount_not_authorized'}}]
    editable,projection=project_program_owned_review(candidate,fields)
    assert editable['schedules']['factor']['rules']==required+optional
    assert 'negative' not in editable['schedules']['factor']
    review=lambda patches:{'status':'REVISE','patches':patches}
    for bad in ([{'op':'remove','path':path+[0]}],
                [{'op':'set','path':path,'value':optional}],
                [{'op':'remove','path':['candidate',*path,0]}],
                [{'op':'set','path':['factor','negative'],'value':None}]):
        with pytest.raises(ProgramError,match='只读|必需|程序'):
            validate_projected_review_patch(review(bad),projection,owner='coefficient_policy',task='native',candidate=candidate)
    validate_projected_review_patch(review([{'op':'remove','path':path+[len(required)]}]),projection,owner='coefficient_policy',task='native',candidate=candidate)
    validate_projected_review_patch(review([{'op':'set','path':path,'value':required+['replacement']}]),projection,owner='coefficient_policy',task='native',candidate=candidate)
    response={'status':'PASS','reason':'actual fixture'}
    event={'node':'native/独立复核','status':'PASS','result':response,'review_base':candidate,'review_base_digest':fingerprint(candidate),
        'request':{'semantic_review_policy':VERSION,'thinking':True,'actual_review_projection':projection,'simulated':True}}
    assert review_evidence([event],'native',response,candidate=candidate)['reviewed_full_candidate_digest']==fingerprint(candidate)
    broken=deepcopy(event);broken['request']['actual_review_projection']['fields'][0]['value']=['forged']
    assert review_evidence([broken],'native',response,candidate=candidate) is None
