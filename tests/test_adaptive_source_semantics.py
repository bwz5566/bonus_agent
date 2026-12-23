"""Different source segmentation and actual grain must not change semantics."""
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals, reviewed_inventory, source_attributes,preflight_rule_candidate
from bonus_agent.adaptive_rules import validate_independent_obligations
from bonus_agent.adaptive_authority import authority_requirement_kind, source_authority_proofs
from bonus_agent.adaptive_symbols import build_symbol_contract, normalize_key_references, typed_repair_context
from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
from bonus_agent.commission_sources import Catalog, Sheet,ParameterTable
from bonus_agent.llm import LLMError, RunBudgetError
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import Record, ProgramError


def proposal(quotes, level='primary', operation='calculation'):
    return {'disposition':'operative','reason':'真实原件','clauses':[
        {'quote':q,'meaning':q,'kind':'policy','level':level,'operation':operation} for q in quotes]}


def test_rule_review_accepts_list_detail_from_real_declared_counts_and_schema():
    from bonus_agent.adaptive_compiler import source_semantic_recognizers
    from bonus_agent.adaptive_source_semantics import actual_source_effect_witness, source_rule_review_instructions
    units={'A':{'file':'policy.md','where':'2','text':'数据包含 4 名员工、6 笔订单、12 条回款、3 个品类和 3 条预发记录。'},
           'B':{'file':'policy.md','where':'5','text':'| 表名 | 字段 | 唯一键 |\n| --- | --- | --- |\n| 人员 | 员工编号、姓名、计奖系数 | 员工编号 |'}}
    witness=actual_source_effect_witness(units,source_semantic_recognizers())
    assert any(isinstance(e.get('detail'),list) for effects in witness.values() for e in effects)
    packet={'units':units,'program_verified_source_effects':{'units':witness}}
    prompt=source_rule_review_instructions(packet)
    assert '已确认的实际角色类别列别名' not in prompt
    witness['C']=[{'effect':'role_category_alias_answer','detail':{'confirmed_category_aliases':{'A':'B'}}}]
    assert '已确认的实际角色类别列别名' in source_rule_review_instructions(packet)
    witness['C']=[{'effect':'role_table_unit_descriptor','detail':{'confirmed_category_aliases':{'A':'B'}}}]
    assert '已确认的实际角色类别列别名' in source_rule_review_instructions(packet)


@settings(max_examples=24,deadline=None)
@given(document=st.sampled_from(['本说明','本补充文件','该文件','本通知','本约定']),
       verb=st.sampled_from(['仅补充','只说明','仅明确','只澄清']),
       topic=st.sampled_from(['舍入时点','金额精度','人员身份格式','实际归属方式','发放条件']),
       replacement=st.sampled_from(['不替代','不修改','不得取代','不改变']),
       policy=st.sampled_from(['制度','现行政策','原有规则']),
       protected=st.lists(st.sampled_from(['比例','计算基数','冻结','暂扣','费率','扣款','发放']),min_size=1,max_size=4,unique=True))
def test_document_nonreplacement_is_not_a_new_funding_action(document,verb,topic,replacement,policy,protected):
    from bonus_agent.adaptive_authority import self_document_nonreplacement_guard
    from bonus_agent.adaptive_rules import verified_primary_funding_action_routes
    from bonus_agent.adaptive_compiler import source_semantic_recognizers
    from bonus_agent.adaptive_source_semantics import source_unit_effects,source_rule_review_instructions
    quote=f'{document}{verb}{topic}，{replacement}{policy}中的'+'、'.join(protected)+'等其他口径。'
    unit={'file':'supplement.md','where':'第7行','text':quote};units={'U':unit}
    proof=self_document_nonreplacement_guard(quote)
    assert proof and proof['supplemented_topic']==topic and proof['protected_topics']==protected
    wrong={'units':{'U':proposal([quote],operation='funding')}}
    preflight_rule_candidate(units,wrong)
    effective=wrong['units']['U']['clauses'][0]
    assert (effective['phase'],effective['level'],effective['operation'],effective['kind'])==('reference_mapping','source','validation','validation')
    assert not verified_primary_funding_action_routes(units) and not verified_primary_funding_action_routes(units,wrong)
    effects=source_unit_effects(unit,source_semantic_recognizers())
    assert len(effects)==1 and effects[0]['effect']=='self_document_nonreplacement_guard'
    assert '非替代边界' in source_rule_review_instructions({'units':units,'program_verified_source_effects':{'version':'actual_source_effects_v12','units':{'U':effects}}})
    _,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,wrong['units'])
    assert rules['U:1']['source_effect']=='self_document_nonreplacement_guard' and rules['U:1']['phase']=='reference_mapping'
    authority=source_authority_proofs(units,rules,'2028-03')['U:1']
    assert authority['boundary']==proof and authority['requirement']['quote'].rstrip('。')==quote.rstrip('。')
    assert authority['requirement']['source_digest']==fingerprint(quote)
    assert not any(e['effect']=='self_document_nonreplacement_guard' for e in source_unit_effects(unit,source_semantic_recognizers('actual_source_effects_v11')))
    assert self_document_nonreplacement_guard(quote.rstrip('。')+'，但未回款项目冻结奖金。') is None
    assert self_document_nonreplacement_guard(quote+'项目未回款时冻结奖金。') is None


def test_nonreplacement_guard_preserves_adjacent_real_financial_action():
    from bonus_agent.adaptive_rules import verified_primary_funding_action_routes
    guard='本文件仅明确金额精度，不修改原制度中的费率、计算基数、暂扣等其他规则。'
    action='项目订单存在未回款，整个项目冻结奖金发放。'
    u={'U':{'file':'policy.md','where':'8','text':guard+action}}
    candidate={'units':{'U':proposal([guard,action],operation='funding')}}
    preflight_rule_candidate(u,candidate)
    clauses=candidate['units']['U']['clauses']
    assert len(clauses)==2 and clauses[0]['operation']=='validation' and clauses[1]['operation']=='funding'
    actual=verified_primary_funding_action_routes(u,candidate)
    assert [v['quote'] for v in actual['U']]==[action]
    _,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),u,candidate['units'])
    assert [r['phase'] for r in rules.values()]==['reference_mapping','hold_policy']
    assert len(source_authority_proofs(u,rules,'2028-03'))==1


@settings(max_examples=30,deadline=None)
@given(entity=st.sampled_from(['合同','订单','交易','项目']),verb=st.sampled_from(['合计','汇总','求和']),
       opener=st.sampled_from(['','- ','2. ']),separator=st.sampled_from(['，','；','。']),
       field1=st.sampled_from(['合同编号','业务编号','客户代码']),field2=st.sampled_from(['产品型号','业务类型','部门编码']))
def test_source_grouping_and_total_are_independent_of_reviewed_clause_count(entity,verb,opener,separator,field1,field2):
    first=f'{opener}按{entity}核算：“月份、{field1}、{field2}”三列相同的记录归为一个{entity}'
    second=f'先{verb}每个{entity}的金额（计算基数），再按{entity}计算奖金和各项系数'
    raw=first+separator+second+'。';units={'U':{'file':'rules.md','where':'3','text':raw}}
    a={'U':proposal([raw])};b={'U':proposal([first,second])};original=deepcopy(a);w1={};w2={}
    ca,ra,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,a,semantic_witness=w1)
    cb,rb,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,b,semantic_witness=w2)
    assert a==original
    assert w1['digest']==w2['digest'] and ca==cb and ra==rb
    assert [x['phase'] for x in ra.values()]==['scope_mapping','project_policy']
    assert [x['source_effect'] for x in ra.values()]==['primary_grouping','primary_sum']
    new={};cc,rc,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,ca,semantic_witness=new)
    assert cc==ca and rc==ra and new['digest']==w1['digest']


def test_authority_limit_never_swallows_other_clause_or_infers_missing_decision():
    a='本目录《四舍五入确认》明确只适用于3月，不自动扩大到其他月份'
    b='未确认的跨期业务口径应有明确证据，不得根据验收金额倒推'
    c='跨期使用同一快照及月平均的实际计算窗口须依据适用规则或财务确认'
    raw=a+'。'+b+'。'+c+'。';units={'U':{'file':'notes.md','where':'1','text':raw}}
    assert authority_requirement_kind(raw) is None
    w={};_,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,{'U':proposal([raw])},semantic_witness=w)
    assert [x['source_effect'] for x in rules.values()]==['authority']*3
    assert len(w['units']['U']['effects'])==3
    proofs=source_authority_proofs(units,rules,'2028-01~2028-03')
    assert {x['kind'] for x in proofs.values()}=={'source_evidence_guard'}


def test_unrecognized_additional_policy_survives_source_normalization():
    q='先合计每个订单的金额（计算基数），再按订单计算奖金和各项系数'
    other='如果已退货，则不得用原始全价填充缺失金额'
    text=q+'。'+other+'。';units={'U':{'file':'rules.md','where':'2','text':text}}
    w={};_,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,{'U':proposal([text])},semantic_witness=w)
    assert any(other in r['quote'] for r in rules.values())
    assert len(w['units']['U']['effects'])==1
    # A direct recipient-primary calculation must not be reassigned as a
    # contract population simply because the source mentions order sums.
    units['U']['primary_grain']='direct_recipient_primary';w={}
    canonicalize_reviewed_rule_proposals(Catalog([]),units,{'U':proposal([text])},semantic_witness=w)
    assert not w['units']


@settings(max_examples=25,deadline=None)
@given(percent=st.integers(min_value=0,max_value=100),entity=st.sampled_from(['合同','订单','交易','项目']),
       role=st.sampled_from(['产品支持','履约顾问','质量岗','渠道协同']))
def test_actual_recipient_assignment_is_never_project_funding_even_if_grouped_by_project(percent,entity,role):
    first=f'业务角色分配名单 | 按{entity}准确匹配两个角色:{role},客户经理,按角色比例分配奖金金额'
    second=f'业务名单分配比例为空值时，指定该角色分配比例为{percent}%'
    third='角色为空时归类为角色未分配并计算未分配金额'
    text='。'.join([first,second,third])+'。';units={'U':{'file':'policy.md','where':'1','text':text}}
    a={};b={};c1,r1,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,{'U':proposal([text])},semantic_witness=a)
    c2,r2,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,{'U':proposal([first,second,third])},semantic_witness=b)
    assert c1==c2 and r1==r2 and a['digest']==b['digest']
    assert [r['phase'] for r in r1.values()]==['roster']*3
    assert [r['source_effect'] for r in r1.values()]==['recipient_matching','recipient_missing_share','recipient_unassigned']
    assert str(percent)+'%' in r1['U:2']['quote']
    separate=f'{role} | 单独作为一个角色，按{entity}计算分配奖金，待分配'
    units={'V':{'file':'policy.md','where':'2','text':separate}};w={}
    _,r,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,{'V':proposal([separate])},semantic_witness=w)
    assert r['V:1']['phase']=='roster' and w['units']['V']['effects'][0]['effect']=='recipient_unassigned'


def test_recipient_scope_does_not_hide_whole_project_freeze_or_unknown_exception():
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    for text in ('角色为空时冻结整个项目不发放','业务名单分配比例为空值时，指定该角色分配比例为80%，但例外情况为0%',
                 '研发岗 | 单独作为一个角色，按项目计算分配奖金，回款后才发放'):
        assert source_unit_effects({'file':'rules.md','where':'1','text':text},{})==[]


def test_preflight_supplies_actual_known_formula_without_accepting_missing_unknown_prose():
    literal='佣金总额 | 合格收入*实际费率'
    guard='未确认的跨期业务口径应有明确证据，不得根据验收金额倒推'
    other='上一年度费率不得用于新合同'
    units={'F':{'file':'rules.md','where':'10','text':literal},'A':{'file':'rules.md','where':'11','text':guard+'。'+other+'。'}}
    context={'disposition':'context','reason':'模型漏摘','clauses':[]}
    candidate={'units':{u:deepcopy(context) for u in units}}
    w=preflight_rule_candidate(units,candidate)
    assert candidate['units']['F']['clauses'][0]['formula']=='合格收入*实际费率'
    assert candidate['units']['F']['clauses'][0]['phase']=='hold_policy'
    assert candidate['units']['A']['clauses'][0]['quote']==guard
    assert w['units']['F']['effects'][0]['effect']=='literal_funding'
    independent={'units':{'F':proposal([literal]),'A':proposal([guard,other])}}
    with pytest.raises(ProgramError,match='没有进入当前规则合同'):validate_independent_obligations(units,candidate,independent)
    # Reject a wrong model interpretation for a completely proved literal
    # source; reconstruct ONLY the real original, not the invented amount.
    bad={'units':{'F':proposal(['佣金总额 | 合格收入*虚构费率']),'A':deepcopy(context)}}
    proof=preflight_rule_candidate(units,bad)
    assert bad['units']['F']['clauses'][0]['formula']=='合格收入*实际费率' and proof['rejected_model_quotes'][0]['unit']=='F'
    bad={'units':{'F':proposal([literal]),'A':proposal(['未确认的跨期业务口径可以倒推'])}}
    with pytest.raises(ProgramError):preflight_rule_candidate(units,bad)  # unknown source residual cannot be replaced


def test_unknown_formula_is_not_assigned_a_guessed_phase_or_classified_as_context():
    q='其他指标 | 工时*等级值';units={'U':{'file':'rules.md','where':'2','text':q}}
    with pytest.raises(ProgramError):preflight_rule_candidate(units,{'units':{'U':{'disposition':'context','reason':'模型遗漏','clauses':[]}}})
    # A supplied exact RHS can safely regain its actual adjacent row label;
    # this does not require knowledge of the particular financial metric.
    candidate={'units':{'U':proposal(['工时*等级值'])}}
    preflight_rule_candidate(units,candidate)
    assert candidate['units']['U']['clauses'][0]['quote']==q
    assert candidate['units']['U']['clauses'][0]['formula']=='工时*等级值'


@settings(max_examples=20,deadline=None)
@given(entity=st.sampled_from(['合同','订单','交易']),factor=st.sampled_from(['履约系数','质量系数','回款系数']),
       total=st.sampled_from(['佣金总额','奖金总额','奖励总金额']))
def test_funding_branches_preserve_label_both_conditions_and_full_arithmetic(entity,factor,total):
    a=f'{entity}存在未验收，暂扣金额={total}'
    b=f'{entity}全部已验收，暂扣金额={total}*(1-{factor})'
    q='暂扣部分 | '+a+'；'+b;units={'U':{'file':'rules.md','where':'3','text':q}}
    left={'units':{'U':proposal([q])}};right={'units':{'U':proposal([a,b])}}
    w1=preflight_rule_candidate(units,left);w2=preflight_rule_candidate(units,right)
    assert left==right and w1['digest']==w2['digest']
    clause=right['units']['U']['clauses'][0]
    assert clause['quote']==q and clause['formula']==total+'*(1-'+factor+')' and clause['phase']=='hold_policy'
    assert w1['units']['U']['effects'][0]['effect']=='funding_branches'


def test_native_comparison_caption_uses_actual_physical_axis_and_complete_ratio_definition():
    from bonus_agent.adaptive_compiler import annotate_native_reference_axis_contracts,native_reference_axis_titles
    cat=Catalog([]);title='库存金额 VS 客户月平均金额'
    cat.tables['T']=ParameterTable('T','policy.pptx',1,1,title,[['比例','库存系数'],['100%以下','0.5'],['100%以上','0.8']])
    q='库存比例 | 对应客户，滞销库存金额/客户的月平均金额，查不到滞销库存金额时，匹配系数指定1'
    units={'C':{'file':'policy.pptx','where':'第1页','text':title},'D':{'file':'rules.xlsx','where':'Sheet1!2','text':q}}
    annotate_native_reference_axis_contracts(cat,units)
    assert units['C']['native_reference_axis_contract']['definition']=='D'
    a={'C':proposal([title]),'D':proposal([q])};b={'C':proposal(['库存金额','客户月平均金额'],'source','binding'),'D':proposal([q])};w1={};w2={}
    c1,r1,_=canonicalize_reviewed_rule_proposals(cat,units,a,semantic_witness=w1)
    c2,r2,_=canonicalize_reviewed_rule_proposals(cat,units,b,semantic_witness=w2)
    assert c1==c2 and r1==r2 and w1['digest']==w2['digest']
    assert r1['C:1']['phase']=='coefficient_policy' and native_reference_axis_titles(cat,units,r1)['C:1']['definition']=='D:1'
    # No physical same-page table or a competing ratio definition: no
    # deterministic alias; never delete the original source requirement.
    other=deepcopy(units);other['C']['where']='第9页';annotate_native_reference_axis_contracts(cat,other)
    assert 'native_reference_axis_contract' not in other['C']
    duplicate=deepcopy(units);duplicate['E']={**duplicate['D'],'where':'Sheet1!3'};annotate_native_reference_axis_contracts(cat,duplicate)
    assert 'native_reference_axis_contract' not in duplicate['C']


def test_review_projection_of_proved_axis_does_not_create_a_second_adjustment():
    """The actual production annotation (not just a bare text) is essential."""
    from bonus_agent.adaptive_compiler import annotate_native_reference_axis_contracts,native_reference_axis_titles
    cat=Catalog([]);title='库存金额 \vVS \v客户月平均金额'
    cat.tables['T']=ParameterTable('T','policy.pptx',1,1,title,[['','<100%','100%以上'],['客户月平均金额','1','0.8']])
    q='库存比例 | 对应客户，滞销库存金额/客户的月平均金额，查不到滞销库存金额时，匹配系数指定1'
    units={'C':{'file':'policy.pptx','where':'第1页','text':title},'D':{'file':'rules.xlsx','where':'Sheet1!2','text':q}}
    annotate_native_reference_axis_contracts(cat,units)
    assert units['C']['native_reference_axis_contract']['definition']=='D'
    old={'C':proposal([title],'primary','adjustment'),'D':proposal([q])}
    requested={'units':{'C':{'disposition':'context','reason':'标题关联真实参数表而非另一道公式','clauses':[]},'D':proposal([q])}}
    result=deepcopy(requested);w=preflight_rule_candidate(units,result)
    assert result['units']['C']['disposition']=='context' and result['units']['C']['clauses']==[]
    assert w['units']['C']['effects'][0]['effect']=='reference_axis_title'
    historical=deepcopy({'units':old});preflight_rule_candidate(units,historical)
    assert historical['units']['C']==result['units']['C']
    # Full canonical execution is unchanged and contains exactly one link to
    # the actual ratio definition, not an additional factor or a lost rule.
    a,r1,_=canonicalize_reviewed_rule_proposals(cat,units,old)
    b,r2,_=canonicalize_reviewed_rule_proposals(cat,units,result['units'])
    assert a==b and r1==r2
    assert native_reference_axis_titles(cat,units,r2)['C:1']=={'definition':'D:1','table':'T','quote':title}
    unmatched=deepcopy(units['C']);unmatched.pop('native_reference_axis_contract')
    retained={'units':{'C':proposal([title],'primary','adjustment')}}
    preflight_rule_candidate({'C':unmatched},retained)
    assert retained['units']['C']['disposition']=='operative'


def test_verified_read_only_source_echo_in_reviewer_patch_is_not_a_rule_change():
    text='实际客户按本期订单金额汇总'
    u={'file':'new_rules.md','where':'第5行','text':text,'source_lines':{'1':text}}
    declared=proposal([text]);v={'units':{'R1':{**u,**declared}}}
    preflight_rule_candidate({'R1':u},v)
    assert not set(u).intersection(v['units']['R1'])
    bad={'units':{'R1':{**u,**declared,'text':'不同的原件'}}}
    with pytest.raises(ProgramError):preflight_rule_candidate({'R1':u},bad)


@pytest.mark.parametrize('text',[
    '1. 月平均交付：本年以来的交付数量合计 ÷ 实际交付月份数（不含空月）。以验收数为准。',
    '履约率（部门、分组）：本月验收额（不含税，人民币）合计 ÷ 当月目标；不用订单金额。',
    '绩效奖金：本期有效工时 × 系数。',
    'Average cost: Actual expense / active days.',
])
def test_review_can_classify_narrated_arithmetic_without_compiling_prose(text):
    from bonus_agent.adaptive_recovery import effective_repair_conflicts
    units={'A':{'file':'policy.md','where':'3','text':text}}
    prior={'units':{'A':proposal([text])}}
    preflight_rule_candidate(units,prior)
    requested=deepcopy(prior)
    requested['units']['A']['clauses'][0]['kind']='formula'
    actual=deepcopy(requested)
    witness=preflight_rule_candidate(units,actual)
    assert not effective_repair_conflicts(prior,requested,actual)
    assert actual==requested and 'formula' not in actual['units']['A']['clauses'][0]
    evidence=witness['review_arithmetic']['A'][0]
    assert text[evidence['start']:evidence['end']]==evidence['quote']
    assert evidence['executable_binding'] is False
    assert preflight_rule_candidate(units,actual)['review_arithmetic']==witness['review_arithmetic']
    parsed=[]
    for item in (actual,prior):
        canonical,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,item['units'])
        assert all(not r.get('formula') for r in rules.values())
        parsed.append((canonical,rules))
    assert parsed[0]==parsed[1]


@pytest.mark.parametrize('text',[
    '起算日：2026/09/01。','占比：20%-30%。','比率：USD / CNY。','金额：100 / 200。',
    '金额：目录/本月/原件。','计分：甲 / 乙。','类型：组长 / 成员。','规格：长度×宽度。',
    '参考示例：销售额 ÷ 目标额。','达成率：200万以下 0.2%。','比例：25。',
    '计算举例：销售额 ÷ 目标额。','总额：10元。其他 ÷ 项目。','名称：原件.xlsx / 备份.xlsx。'
])
def test_non_arithmetic_colon_text_has_no_review_witness(text):
    from bonus_agent.adaptive_source_semantics import narrated_arithmetic
    assert not narrated_arithmetic({'X':{'file':'note.txt','where':'2','text':text}})


def test_narrated_math_focus_is_local_to_active_review_units():
    from bonus_agent.adaptive_source_semantics import narrated_arithmetic,source_rule_review_instructions
    from bonus_agent.adaptive_source_recovery import narrow_source_audit_packet
    units={'A':{'file':'policy.md','where':'3','text':'有效率：有效件数 ÷ 到货件数。'},
           'B':{'file':'policy.md','where':'8','text':'从每月第一天开始统计。'}}
    packet={'units':units,'program_observed_narrated_math':{'version':'review_arithmetic_v1','units':narrated_arithmetic(units)}}
    assert set(packet['program_observed_narrated_math']['units'])=={'A'}
    assert '原文以冒号' in source_rule_review_instructions(packet)
    skipped=narrow_source_audit_packet(packet,{'B':units['B']})
    assert '原文以冒号' not in source_rule_review_instructions(skipped)
    assert not skipped['program_observed_narrated_math']['units']


def test_arithmetic_label_requires_the_whole_quote_and_current_source():
    from bonus_agent.adaptive_source_semantics import narrated_arithmetic
    text='绩效系数：出库件数 ÷ 目标件数。根据原始记录计算。'
    unit={'file':'note.md','where':'3','text':text}
    for changed in ({'active_text':'绩效系数：以实际为准。'}, {'structural_header':True}, {'superseded_entirely':True}):
        assert not narrated_arithmetic({'A':dict(unit,**changed)})
    units={'A':unit}
    p={'units':{'A':proposal(text.split('。')[:2])}}
    for row in p['units']['A']['clauses']:row['kind']='formula'
    preflight_rule_candidate(units,p)
    assert [r['kind'] for r in p['units']['A']['clauses']]==['formula','policy']
    literal='实际奖金=净收入×费率'
    assert not narrated_arithmetic({'B':dict(unit,text=literal)})
    q={'units':{'B':proposal([literal])}}
    preflight_rule_candidate({'B':dict(unit,text=literal)},q)
    assert q['units']['B']['clauses'][0]['formula']=='净收入*费率'


@pytest.mark.parametrize('expression',['ROUND(BA-BB, 2)','ROUND(X-Y,3)','MAX(AA, AB)'])
def test_reference_sheet_formula_notation_can_be_reviewed_without_inventing_binding(expression):
    """Model review classification is not the executable formula property."""
    text=f'参考底稿的公式结构：本期合同金额按规则保留到分。该列结构为 {expression}，不包含任何结果值。'
    units={'U':{'file':'new_policy.md','where':'第8行','text':text}}
    p={'units':{'U':proposal([text])}};q=deepcopy(p);q['units']['U']['clauses'][0]['kind']='formula'
    preflight_rule_candidate(units,p);w=preflight_rule_candidate(units,q)
    assert q['units']['U']['clauses'][0]['kind']=='formula' and 'formula' not in q['units']['U']['clauses'][0]
    assert w['verified_formula_notations']['U'][0]['expression']==expression
    # Both review forms have identical actual parsed execution obligations.
    ca,ra,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,p['units'])
    cb,rb,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,q['units'])
    assert ca==cb and ra==rb and all(not r.get('formula') for r in rb.values())
    assert p['units']['U']['clauses'][0]['kind']=='policy'
    echo=deepcopy(q);echo['units']['U']['clauses'][0]['formula']=expression
    preflight_rule_candidate(units,echo)
    assert echo==q
    # Do not downgrade a real arithmetic definition to a sketch.
    actual='合同奖金=净收入×实际费率';other={'V':{'file':'rules.md','where':'2','text':actual}}
    real={'units':{'V':proposal([actual])}};proof=preflight_rule_candidate(other,real)
    assert 'verified_formula_notations' not in proof and real['units']['V']['clauses'][0]['kind']=='formula'


def test_full_actual_team_directory_is_recipient_structure_not_primary_population():
    lines=['服务团队结构','项目负责人（项目沟通与协调）','履约执行人（安排服务与跟进）','质量主管（检查服务质量）']
    raw='\n'.join(lines);units={'U':{'file':'policy.pptx','where':'第1页','text':raw}}
    whole={'units':{'U':proposal([raw])}};split={'units':{'U':proposal(lines,'source','population')}}
    a=preflight_rule_candidate(units,whole);b=preflight_rule_candidate(units,split)
    assert whole==split and a['digest']==b['digest']
    clause=whole['units']['U']['clauses'][0];assert clause['quote']==raw and clause['phase']=='roster'
    assert a['units']['U']['effects'][0]['effect']=='recipient_role_directory'
    from bonus_agent.adaptive_source_semantics import source_unit_effects
    assert not source_unit_effects({**units['U'],'text':raw.replace('检查服务质量','必须扣减奖金10%')},{})


@settings(max_examples=40,deadline=None)
@given(entity=st.sampled_from(['合同','订单','业务','项目','任务']),
       award=st.sampled_from(['奖金','提成','奖励']),
       verb=st.sampled_from(['收取','收集','取得','获取']),
       action=st.sampled_from(['population','binding','assignment']))
def test_recipient_collection_review_aliases_do_not_change_canonical_execution(entity,award,verb,action):
    from bonus_agent.adaptive_source_semantics import verified_recipient_roster_collections
    from bonus_agent.adaptive_recovery import effective_repair_conflicts
    raw=f'5. 根据核算出的底稿，分区域向业务部门{verb}{entity}{award}分配名单'
    units={'U':{'file':'new-policy.md','where':'第8行','text':raw}}
    prior={'units':{'U':proposal([raw],'person','assignment')}}
    preflight_rule_candidate(units,prior);change=deepcopy(prior);change['units']['U']['clauses'][0]['operation']=action;requested=deepcopy(change)
    proof=preflight_rule_candidate(units,change)
    assert proof['verified_recipient_roster_collections']==verified_recipient_roster_collections(units)
    assert change['units']['U']['clauses'][0]['operation']==action
    if action!='assignment':assert not effective_repair_conflicts(prior,requested,change)
    else:assert prior==requested==change
    again=deepcopy(change);preflight_rule_candidate(units,again);assert again==change
    ca,ra,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,prior['units'])
    cb,rb,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,change['units'])
    assert ca==cb and ra==rb and rb['U:1']['phase']=='roster' and rb['U:1']['operation']=='assignment'
    assert rb['U:1']['formula'] is None


@pytest.mark.parametrize('raw',[
    '先扣减欠款奖金，再向业务部门收取项目提成分配名单',
    '收取订单奖金分配名单；销售人员奖金=合同金额×实际比例',
    '只有资格人员才能收取项目提成分配名单',
    '收取订单奖金分配名单后按50%分配金额',
    '无需收集订单奖金分配名单',
    '不需要获取合同奖金分配名单',
])
def test_monetary_and_eligibility_rules_are_not_collection_review_aliases(raw):
    from bonus_agent.adaptive_source_semantics import verified_recipient_roster_collections
    assert not verified_recipient_roster_collections({'U':{'file':'policy.md','where':'2','text':raw}})


def test_pending_source_revise_work_retained_as_draft_only_for_same_financial_epoch():
    from bonus_agent.commission_chain import retained_pending_source_drafts,source_binding_epoch
    from bonus_agent.adaptive_audit import VERSION
    state={'files':{'policy.md':'actual-sha'},'source_order':['policy.md'],'period':'2026-08','questions':[]}
    task='adaptive/rules/current-chunk'
    candidate={'units':{'U':proposal(['收取订单奖金分配名单'],'person','assignment')}}
    response={'status':'REVISE','reason':'实际名单收集不涉及新金额','replacement':candidate}
    digest=fingerprint(candidate)
    state['adaptive_review_pending']={task:{'epoch':source_binding_epoch(state),'candidate':candidate,
        'digest':digest,'effective_repair_exhausted':True,'revision_count':2}}
    state['events']=[{'node':task+'/独立复核','status':'PASS','model':'reviewer','round':3,'result':response,
        'request':{'semantic_review_policy':VERSION,'thinking':True,'reasoning_effort':'high','response_id':'real-record'}},
        {'node':task+'/修复待深度复核','status':'PASS','round':3,'result':{'candidate_digest':digest}}]
    drafts=retained_pending_source_drafts(state,'reviewer')
    assert drafts[task]['candidate']==candidate and drafts[task]['digest']==digest and 'receipt' not in drafts[task]
    assert drafts[task]['actual_review_response']==fingerprint(response)
    assert not retained_pending_source_drafts(state,'another-reviewer')
    changed=deepcopy(state);changed['period']='2026-09'
    assert not retained_pending_source_drafts(changed,'reviewer')
    invalid=deepcopy(state);invalid['adaptive_review_pending'][task]['candidate']['units']['U']['reason']='different'
    assert not retained_pending_source_drafts(invalid,'reviewer')
    no_deep=deepcopy(state);no_deep['events'][0]['request']['thinking']=False
    assert not retained_pending_source_drafts(no_deep,'reviewer')


def test_confirmed_marker_note_is_provenance_not_a_second_population_filter():
    from bonus_agent.adaptive_questions import attach_confirmed_marker_notes
    units={'A':{'file':'confirmed.md','where':'1','text':'本文件记录本批已取得的真实财务确认。适用于2027-01。待确认事项，以下列已经确认的内容为准。'},
           'B':{'file':'confirmed.md','where':'2','text':'本批订单明细中「状态」列值为「取消」的行不参与核算。'},
           'C':{'file':'notes.md','where':'1','text':'历史原件保留「状态」列及明细；1月原始汇总透视明确筛选「状态」为空白。1月存在少量非零订单标记取消，是否采用该标记以实际财务确认及规则为准。'}}
    cat=Catalog([]);cat.blocks=deepcopy(units);assert attach_confirmed_marker_notes(cat,units,'2027-01')
    p={'A':{'disposition':'context','reason':'范围声明','clauses':[]},'B':proposal([units['B']['text']],'source','population'),
       'C':proposal([units['C']['text']],'source','population')};w={};_,rules,_=canonicalize_reviewed_rule_proposals(cat,units,p,semantic_witness=w)
    assert rules['C:1']['source_effect']=='confirmed_marker_provenance' and rules['C:1']['phase']=='reference_mapping'
    proof=source_authority_proofs(units,rules,'2027-01');assert proof['C:1']['decisions'][0]['decision_rule']=='B:1'
    assert 'C:1' not in source_authority_proofs(units,{k:v for k,v in rules.items() if k!='B:1'},'2027-01')
    assert 'C:1' not in source_authority_proofs(units,rules,'2027-02')
    assert attach_confirmed_marker_notes(cat,units,'2027-02')=={}
    assert 'current_confirmed_marker_evidence' not in units['C'] and 'current_confirmed_marker_evidence' not in cat.blocks['C']


def test_cold_and_resume_units_use_identical_actual_annotations():
    from bonus_agent.adaptive_compiler import prepared_rule_units
    title='库存金额 VS 客户月平均金额';header=['','<100%','100%以上'];rate=['客户月平均金额','1','0.8']
    cat=Catalog([]);cat.tables['T1']=ParameterTable('T1','policy.pptx',1,1,title,[header,rate])
    cat.blocks={
        'R1':{'file':'confirmed.md','where':'1','text':'本文件记录本批已取得的真实财务确认。适用于2027-01。待确认事项，以下列已经确认的内容为准。'},
        'R2':{'file':'confirmed.md','where':'2','text':'本批订单明细中「状态」列值为「取消」的行不参与核算。'},
        'R3':{'file':'notes.md','where':'1','text':'原始汇总保留「状态」列，标记取消的订单是否采用该标记以实际财务确认及规则为准。'},
        'R4':{'file':'policy.pptx','where':'第1页','text':title},
        'R5':{'file':'policy.md','where':'2','text':'库存比例 | 对应客户，滞销库存金额/客户的月平均金额，查不到滞销库存金额时，匹配系数指定1'}}
    inventory={'sheets':{},'unreadable':{}}
    first,confirmed=prepared_rule_units(cat,inventory,'2027-01')
    first_hash=fingerprint(first)
    assert confirmed and first['R4']['native_reference_axis_contract']['table']=='T1'
    assert first['T1R2']['native_interval_row_contract']['phase']=='coefficient_policy'
    again,reconfirmed=prepared_rule_units(cat,inventory,'2027-01')
    assert fingerprint(again)==first_hash and reconfirmed==confirmed
    different,new=prepared_rule_units(cat,inventory,'2027-02')
    assert new=={} and 'current_confirmed_marker_evidence' not in different['R3']
    assert fingerprint(different)!=first_hash


def test_actual_native_interval_rate_rows_use_the_proved_axis_not_model_phase():
    from bonus_agent.adaptive_compiler import annotate_native_reference_axis_contracts
    cat=Catalog([]);title='库存金额 VS 客户月平均金额';header=['','<100%','100%以上'];rate=['客户月平均金额','1','0.8']
    cat.tables['T']=ParameterTable('T','policy.pptx',1,1,title,[header,rate])
    q='库存比例 | 对应客户，滞销库存金额/客户的月平均金额，查不到滞销库存金额时，匹配系数指定1'
    units={'C':{'file':'policy.pptx','where':'第1页','text':title},'D':{'file':'policy.md','where':'2','text':q},
           'T':{'file':'policy.pptx','where':'T.R2','text':' | '.join(rate),'table':'T','row':2,'table_header':header,'title':title}}
    annotate_native_reference_axis_contracts(cat,units)
    assert units['T']['native_interval_row_contract']['phase']=='coefficient_policy'
    p={'units':{'T':proposal(['模型误引用另一页的规则'],'source','binding')}}
    w=preflight_rule_candidate({'T':units['T']},p)
    assert p['units']['T']['clauses'][0]['quote']==units['T']['text'] and p['units']['T']['clauses'][0]['phase']=='coefficient_policy'
    assert w['rejected_model_quotes'][0]['unit']=='T'
    from bonus_agent.adaptive_compiler import source_semantic_recognizers
    from bonus_agent.adaptive_rules import verified_rule_route_review_fields
    from bonus_agent.adaptive_source_semantics import actual_source_effect_witness
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    selected={'T':units['T']}
    fields=verified_rule_route_review_fields(selected,p,source_effects=actual_source_effect_witness(selected,source_semantic_recognizers()))
    meaning=next(f for f in fields if f['path'][-1]=='meaning')
    assert meaning['source']['actual_physical_source']['actual_header']==header
    assert meaning['source']['actual_physical_source']['actual_layouts']==units['T']['native_interval_row_contract']['layouts']
    editable,projection=project_program_owned_review(p,fields)
    assert 'meaning' not in editable['units']['T']['clauses'][0] and editable['units']['T']['clauses'][0]['quote']==units['T']['text']
    with pytest.raises(ProgramError):
        validate_projected_review_patch({'status':'REVISE','patches':[{'op':'set','path':meaning['path'],'value':'重复描述物理区间'}]},
            projection,owner='scope_mapping',task='adaptive/rules/actual',candidate=p)


@settings(max_examples=45,deadline=None)
@given(groups=st.lists(st.lists(st.text(alphabet='ABCDE',min_size=1,max_size=4),min_size=1,max_size=4),min_size=1,max_size=5))
def test_key_can_be_rebound_only_with_real_per_object_scalar_evidence(groups):
    rows={(str(i),):[Record({'id':str(i),'region':v,'amount':Decimal(i+j+1)},f'ledger!{i}:{j}') for j,v in enumerate(values)] for i,values in enumerate(groups)}
    program=SimpleNamespace(prepare_population=lambda:(rows,[]))
    scope={'population':{'dataset':'ledger','keys':['id'],'rules':[]},'datasets':{'ledger':{
        'fields':{'id':{'kind':'id','nullable':False},'region':{'kind':'text','nullable':False},'amount':{'kind':'money','nullable':False}},
        'grain':{'kind':'detail','keys':[]},'rules':[]}}}
    attrs=source_attributes(scope,program);symbols=build_symbol_contract(scope,program,attrs)
    fragment={'metrics':{'m':{'expr':{'key':'region'},'rules':['U:1']}},'checks':[],
              'formula_bindings':{'U:1':{'target':'m','symbols':{'区域':{'key':'region'}}}}}
    before=deepcopy(fragment);varying=sum(len(set(v))>1 for v in groups)
    if not varying:
        changes=normalize_key_references(fragment,symbols,attrs,owner='project_policy')
        assert len(changes)==2 and fragment['metrics']['m']['expr']=={'ref':'source:ledger:region'}
        assert fragment['formula_bindings']['U:1']['symbols']['区域']=={'ref':'source:ledger:region'}
        assert normalize_key_references(fragment,symbols,attrs,owner='project_policy')==[]
        # A model lookalike metric cannot replace the actual proof.
        fake=deepcopy(attrs);fake['source:ledger:region']['expr']={'num':'1'}
        with pytest.raises(ProgramError):normalize_key_references(before,symbols,fake,owner='project_policy')
    else:
        with pytest.raises(ProgramError) as e:normalize_key_references(fragment,symbols,attrs,owner='project_policy')
        assert fragment==before
        assert e.value.details['raw_field_evidence']['varying_objects']==varying
        assert len(set(r['value'] for r in e.value.details['raw_field_evidence']['example']['records']))==2
        assert describe_adaptive_failure(e.value.diagnostic())['failure_code']=='typed_symbol_scope'
    bad={'metrics':{'m':{'expr':{'key':'amount'},'rules':['U:2']}}}
    with pytest.raises(ProgramError):normalize_key_references(bad,symbols,attrs,owner='project_policy')
    assert symbols['primary_keys']==['id']  # Never mutate the population grain.


def test_inventory_response_failure_subdivides_but_unknown_usage_does_not():
    cat=Catalog([]);cat.sheets={f'S{i}':Sheet(f'S{i}',f'a{i}.xlsx','data',[('ID',),(i,)]) for i in range(4)}
    index={'sheets':[{'id':name,'file':sheet.file} for name,sheet in cat.sheets.items()],'documents':{}}
    calls=[]
    def reply(name,owner,data,instructions,validator):
        ids=[x['id'] for x in data['sheets']];calls.append(ids)
        if len(ids)>2:raise LLMError('finish_reason=length')
        result={'sheets':{i:{'kind':'data','reason':'实际交易数据','rule_ranges':[]} for i in ids},'unreadable':{}}
        validator(result);return result
    result=reviewed_inventory(cat,index,reply,lambda *args:None,'2028-01','')
    assert set(result['sheets'])==set(cat.sheets) and sorted(x for group in calls[2:] for x in group)==sorted(cat.sheets)
    for failure in (RunBudgetError('用量未确认'),LLMError('ScopedRequestDeadline')):
        calls.clear()
        def unknown(*args):calls.append(args[0]);raise failure
        with pytest.raises(type(failure)):reviewed_inventory(cat,index,unknown,lambda *args:None,'2028-01','')
        assert calls==['adaptive/source_inventory']


def test_typed_diagnosis_receives_only_actual_failed_contract_and_references():
    fragment={'metrics':{'amount':{'expr':{'query':{'dataset':'lookup','value':{'ref':'base'},'match':{'name':{'key':'not_a_key'}}}}},
                         'unrelated':{'expr':{'num':'99'}}}}
    diag={'metric':'amount','dataset':'main','details':{'actual_symbol':{'key':'not_a_key'}}}
    data={'data_contracts':{x:{'fields':[x]} for x in ('main','lookup','unrelated')},
          'available_metrics':{'base':{'type':'number'},'unrelated':{'type':'number'}},'rules':{'R:1':{'quote':'实际规则'}}}
    packet=typed_repair_context(fragment,diag,data)
    assert set(packet['actual_data_contracts'])=={'main','lookup'}
    assert set(packet['available_referenced_metrics'])=={'base'}
    assert packet['failed_metric_or_check']==fragment['metrics']['amount']
    assert 'unrelated' not in str(packet)


@settings(max_examples=30,deadline=None)
@given(n=st.integers(min_value=1,max_value=50))
def test_mapping_failure_never_reopens_unrelated_actual_source_receipts(n):
    from bonus_agent.adaptive_recovery import select_runtime_repair_tasks
    tasks=[f'adaptive/rules/batch{i}' for i in range(n)]
    state={'specs':{'adaptive/source_inventory':{},'scope_mapping':{},**{k:{'units':{str(i):{}}} for i,k in enumerate(tasks)}},
           'task_owners':{k:'scope_mapping' for k in ['adaptive/source_inventory','scope_mapping',*tasks]},
           'adaptive_rule_unit_proofs':{f'U{i}':{'task':k} for i,k in enumerate(tasks)}}
    diag={'owner':'scope_mapping','kind':'coverage','rules':['U0:1'],'details':{'task':'scope_mapping','missing':['U0:1']}}
    assert select_runtime_repair_tasks(state,diag)==['scope_mapping']
    assert select_runtime_repair_tasks(state,{**diag,'details':{'source_unit':'U0'}})==[tasks[0]]
    assert select_runtime_repair_tasks(state,{'owner':'reference_mapping','kind':'binding','rules':['U0:1']})==['reference_mapping']


def test_runtime_repair_uses_actual_metric_and_rule_producers():
    from bonus_agent.adaptive_recovery import select_runtime_repair_tasks
    state={'specs':{'adaptive/phase/group/a':{'metrics':{'A':{'rules':['r1']}}},'adaptive/phase/group/b':{'metrics':{'B':{'rules':['r2']}}},
                    'adaptive/phase/outline':{'groups':[{'rules':['r1','r2']}] }},
           'task_owners':{k:'project_policy' for k in ('adaptive/phase/group/a','adaptive/phase/group/b','adaptive/phase/outline')}}
    d={'owner':'project_policy','metric':'A','rules':['r1']};assert select_runtime_repair_tasks(state,d)==['adaptive/phase/group/a']
    assert select_runtime_repair_tasks(state,{'owner':'project_policy','rules':['r2']})==['adaptive/phase/group/b']


def test_identical_local_validation_memo_preserves_full_prefix_dependencies_and_proof():
    from bonus_agent.adaptive_recovery import ExactValidationMemo
    memo=ExactValidationMemo(limit=4);prefix={'metrics':{'A':{'expr':{'ref':'source:attr'}}}}
    context={'actual_source':'same hash','period':'202701','upstream':'same digest','rules':['r']}
    assert memo.restore(context,deepcopy(prefix)) is None
    expected=({'rate':'0.1'},{'attr':['A']});memo.remember(context,prefix,expected)
    candidate=deepcopy(prefix);proof=memo.restore(context,candidate)
    assert candidate==prefix and proof==expected
    proof[0]['rate']='0.2';proof[1]['attr'].append('B')
    assert memo.restore(context,deepcopy(prefix))==expected
    for changed in ({**context,'upstream':'changed'},{**context,'period':'202702'},{**context,'actual_source':'different file'}):
        assert memo.restore(changed,deepcopy(prefix)) is None
    candidate['metrics']['A']['expr']={'num':'20'}
    assert memo.restore(context,candidate) is None


@settings(max_examples=32,deadline=None)
@given(count=st.integers(2,9),horizontal=st.booleans(),offset=st.integers(2,5))
def test_native_rate_rule_ownership_is_actual_axis_not_whole_table(count,horizontal,offset):
    from bonus_agent.adaptive_compiler import native_interval_form_rules
    tid='ANY';rows=list(range(offset,offset+count))
    if horizontal:
        forms=[{'id':f'form{i}','layout':{'table':tid,'orientation':'columns','columns':[2,3],'band_row':1,'rate_row':r}} for i,r in enumerate(rows)]
    else:
        forms=[{'id':f'form{i}','layout':{'table':tid,'orientation':'rows','rows':rows,'band_column':1,'rate_column':i+2}} for i in range(3)]
    table={'table':tid,'forms':forms};units={};rules={}
    for row in [1,*rows,offset+count+1]:
        uid=f'real-source-{row}';rid=f'rule-{row}'
        units[uid]={'table':tid,'row':row,'text':str(row)}
        rules[rid]={'unit':uid}
    all_table,assigned=native_interval_form_rules(table,rules,units)
    assert set(all_table)==set(rules)
    for i,f in enumerate(forms):
        expected=({f'rule-{rows[i]}','rule-1'} if horizontal else {f'rule-{r}' for r in rows})
        assert set(assigned[f['id']])==expected
    assert all(f'rule-{offset+count+1}' not in ids for ids in assigned.values())
