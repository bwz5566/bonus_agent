from copy import deepcopy
from decimal import Decimal as D

import pytest
from openpyxl import load_workbook
from bonus_agent.adaptive_funding import recognize_residual_funding,build_residual_funding,replay_residual_funding
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import CalculationProgram,Dataset,Inputs,Record,ProgramError


def ref(mid):return {'ref':mid}
def metric(label,expr,kind='number'):return {'label':label,'expr':expr,'type':kind,'rules':[],'owner':'project_policy'}
def unique(field):return {'query':{'dataset':'$project','aggregate':'unique','match':{},'value':{'field':field},'empty':'error','nulls':'error','duplicates':'error'}}


def source_rules():
    def rule(quote,formula=None,kind='policy',**extra):return {'quote':quote,'formula':formula,'kind':kind,'phase':'hold_policy',**extra}
    risk='奖金总额*(1-质检系数)+奖金总额*(1-滞留系数)'
    return {'g':rule('奖金总金额 | 基数*费率','基数*费率','formula'),
            'r':rule('每个项目都先算「质检+滞留暂扣」='+risk+'，欠付项目也一样要算。',risk,'formula'),
            'n':rule('没有欠付的项目：正常分配=奖金总额-质检+滞留暂扣。','奖金总额-质检+滞留暂扣','formula',defined_formula_symbols={'质检+滞留暂扣':'r'}),
            'd':rule('有欠付的项目：剩下的部分（奖金总额-质检+滞留暂扣）整笔记为「欠付暂扣」，正常分配为0。'),
            'f':rule('项目存在未回款，冻结金额=项目奖金总金额；全部已回款，冻结金额=奖金总金额*(1-质检系数)+奖金总金额*(1-滞留系数)','奖金总金额*(1-质检系数)+奖金总金额*(1-滞留系数)','formula'),
            'p':rule('本次可分配奖金 | 奖金总金额-冻结奖金','奖金总金额-冻结奖金','formula'),
            'q':rule('每个项目正常可分配奖金先四舍五入到两位。项目舍入产生的资金对账差额单列。'),
            's':rule('欠付清单内项目冻结，未列项目不冻结。'),
            't':rule('汇总奖金金额'),
            'b':rule('汇总核算里：欠付暂扣+质检+滞留暂扣+正常分配=奖金总额合计。',kind='validation')}


def test_explicit_residual_funding_preserves_signed_total_and_two_destinations():
    rules=source_rules();p=recognize_residual_funding(rules);assert p is not None
    upstream={'metrics':{'amount':metric('实际基数',unique('amount')),'rate':metric('费率',.1),'qc':metric('质检系数',.9),'storage':metric('滞留系数',.8),'blocked':metric('欠付冻结标记',unique('blocked'),'bool')}}
    binding={'gross_symbols':{'基数':ref('amount'),'费率':ref('rate')},'risk_symbols':{'奖金总额':ref(p['ids']['gross']),'质检系数':ref('qc'),'滞留系数':ref('storage')},'freeze_flag':'blocked'}
    f=build_residual_funding(p,rules,upstream,binding);replay_residual_funding(p,rules,upstream,f)
    data=Dataset({'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False},'blocked':{'kind':'bool','nullable':False}},(Record({'id':'A','amount':D(100),'blocked':False},'one'),Record({'id':'B','amount':D(-100),'blocked':True},'two')))
    engine=CalculationProgram(Inputs({'sales':data}),{'population':{'dataset':'sales','keys':['id'],'where':True,'rules':[]},'metrics':{**upstream['metrics'],**f['metrics']},'funding':f['funding']},'2027-01')
    rows={r['key_values']['id']:r for r in engine.basis()['projects'].values()}
    assert rows['A']['total']==D(10) and rows['A']['alloc']==D(7)
    assert rows['B']['total']==D(-10) and rows['B']['alloc']==0
    assert rows['B']['destinations']=={p['ids']['risk']:D(-3),p['ids']['debt']:D(-7)}
    bad=deepcopy(f);bad['metrics'][p['ids']['debt']]['expr']['args'][1]=ref(p['ids']['gross'])
    with pytest.raises(ProgramError,match='原文条件'):
        replay_residual_funding(p,rules,upstream,bad)
    rules['extra']={'quote':'另扣手续费','formula':None,'kind':'policy'}
    witness={}
    assert recognize_residual_funding(rules,diagnostic=witness) is None
    assert witness['core_complete'] and witness['unclassified_rules']==['extra']


def test_residual_funding_consumes_actual_closed_membership_proof_from_other_source_clause():
    from types import SimpleNamespace
    from bonus_agent.adaptive_rules import literal_branch_pair
    from bonus_agent.adaptive_paired_category import actual_paired_source_contracts
    rules=source_rules();rules['f']['quote']=rules['f']['quote'].replace('项目存在未回款','项目订单存在未回款').replace('；全部已回款','；项目订单全部已回款')
    plan=recognize_residual_funding(rules);assert plan
    pair=literal_branch_pair(rules['f']['quote']);assert pair;rules['f']['paired_formula']=pair
    # The Boolean producer cites the actual valid closed-list rule; that
    # rule does NOT repeat the later amount formula's "回款" condition token.
    rules['AUTH']={'quote':'清单内项目冻结，未列项目不冻结。','unit':'U_confirmed','source':{'file':'confirmed.md','where':'第1行'},'phase':'coefficient_policy'}
    rules['BIND']={'quote':'按项目编号匹配实际欠款清单。','unit':'U_confirmed','source':{'file':'confirmed.md','where':'第1行'},'phase':'reference_mapping'}
    rules['LIST']={'quote':'项目存在未回款，整个项目冻结奖金发放','source':{'file':'list.xlsx','where':'register!C1'},'phase':'hold_policy'}
    main={'fields':{'id':{'kind':'id'}},'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A'}}]}
    listing={'fields':{'list_id':{'kind':'id','rules':['BIND']}},'sources':[{'sheet':'S2','header_row':1,'columns':{'list_id':'A'}}],
             'grain':{'kind':'unique','keys':['list_id'],'rules':['BIND']},'rules':['BIND']}
    scope={'population':{'dataset':'detail','keys':['id']},'datasets':{'detail':main}};datasets={**scope['datasets'],'authorized_list':listing}
    def sheet(src):return SimpleNamespace(file='detail.xlsx' if src['sheet']=='S1' else 'list.xlsx',name='records' if src['sheet']=='S1' else 'register',header_values=lambda s:['项目编号'])
    cat=SimpleNamespace(sheet=sheet)
    expr={'op':'gt','args':[{'query':{'dataset':'authorized_list','aggregate':'count','match':{'list_id':{'key':'id'}},'empty':'zero','nulls':'ignore'}},0]}
    m={'amount':metric('金额',100),'rate':metric('费率',.1),'qc':metric('质检系数',.9),'storage':metric('滞留系数',.8),
       'blocked':{**metric('欠付清单冻结标记',expr,'bool'),'rules':['AUTH'],'owner':'coefficient_policy'},
       'wrong':{**metric('欠付冻结标记',False,'bool'),'rules':['AUTH'],'owner':'coefficient_policy'}}
    upstream={'metrics':m};groups={('A',):[SimpleNamespace(values={'id':'A'},source='row-a')],('B',):[SimpleNamespace(values={'id':'B'},source='row-b')]}
    prog=SimpleNamespace(prepare_population=lambda:(groups,{}),inputs=SimpleNamespace(datasets={'authorized_list':SimpleNamespace(rows=[SimpleNamespace(values={'list_id':'A'})])}))
    assert not actual_paired_source_contracts(cat,scope,datasets,m,{'f':pair},rules,prog)  # legacy proof policy
    proof=actual_paired_source_contracts(cat,scope,datasets,m,{'f':pair},rules,prog,include_linked_metric_authority=True)['f'];assert proof['membership']['authority_proved'] and proof['membership']['matched_objects']==1
    assert proof['membership']['linked_metric_authority_proofs']['AUTH']['matching_physical_binding_rule_ids']==['BIND']
    foreign=deepcopy(rules);foreign['AUTH']['source']['where']='第2行'
    assert not actual_paired_source_contracts(cat,scope,datasets,m,{'f':pair},foreign,prog,include_linked_metric_authority=True)
    binding={'gross_symbols':{'基数':ref('amount'),'费率':ref('rate')},'risk_symbols':{'奖金总额':ref(plan['ids']['gross']),'质检系数':ref('qc'),'滞留系数':ref('storage')},'freeze_flag':'blocked'}
    with pytest.raises(ProgramError) as exc:build_residual_funding(plan,rules,upstream,binding)
    assert exc.value.owner=='hold_policy' and exc.value.details['actual_condition_metric']=='blocked' and exc.value.rules==['f']
    f=build_residual_funding(plan,rules,upstream,binding,physical_condition=proof)
    condition=f['formula_bindings']['f']['paired_condition'];assert condition['mode']=='authoritative_complete_key_membership' and set(condition['source_rules'])=={'AUTH','LIST'}
    replay_residual_funding(plan,rules,upstream,f,physical_condition=proof)
    with pytest.raises(ProgramError) as exc:build_residual_funding(plan,rules,upstream,{**binding,'freeze_flag':'wrong'},physical_condition=proof)
    assert exc.value.owner=='hold_policy' and exc.value.details['failure_code']=='paired_membership_authority'


def test_text_membership_condition_projects_only_a_unique_physical_approved_predicate():
    from types import SimpleNamespace
    from bonus_agent.adaptive_paired_category import actual_paired_source_contracts,reviewed_membership_projections
    from bonus_agent.adaptive_funding import required_membership_binding,normalize_required_membership_binding
    from bonus_agent.adaptive_rules import literal_branch_pair
    from bonus_agent.adaptive_review_packets import project_program_owned_review
    rules=source_rules();rules['f']['quote']='项目订单存在未回款，冻结金额=项目奖金总金额；项目订单全部已回款，冻结金额='+rules['f']['formula']
    pair=literal_branch_pair(rules['f']['quote']);assert pair;rules['f']['paired_formula']=pair
    rules['AUTH']={'quote':'按欠款清单标记不发。','source':{'file':'guide.md','where':'第3行'},'unit':'U','phase':'coefficient_policy'}
    rules['BIND']={'quote':'按月份及订单编号匹配实际欠款清单。','source':rules['AUTH']['source'],'unit':'U','phase':'reference_mapping'}
    rules['LIST']={'quote':'项目存在未回款，整个项目冻结奖金发放','source':{'file':'list.xlsx','where':'register!D1'},'phase':'hold_policy'}
    main={'fields':{'month':{'kind':'month'},'order':{'kind':'id'},'paid':{'kind':'text'}},'sources':[{'sheet':'main','header_row':1,'columns':{'month':'A','order':'B','paid':'C'}}]}
    listing={'fields':{'m':{'kind':'month','rules':['BIND']},'o':{'kind':'id','rules':['BIND']}},'sources':[{'sheet':'list','header_row':1,'columns':{'m':'A','o':'B'}}],
        'grain':{'kind':'unique','keys':['m','o'],'rules':['BIND']},'rules':['BIND']}
    scope={'population':{'dataset':'record','keys':['month','order']},'datasets':{'record':main}};datasets={**scope['datasets'],'outstanding':listing}
    def sheet(src):
        return SimpleNamespace(file='main.xlsx' if src['sheet']=='main' else 'list.xlsx',name='orders' if src['sheet']=='main' else 'register',header_values=lambda s:['月份','订单编号','回款状态'])
    cat=SimpleNamespace(sheet=sheet)
    groups={('202701','A'):[SimpleNamespace(values={'month':'202701','order':'A','paid':'未回款'},source='row1')],
            ('202702','A'):[SimpleNamespace(values={'month':'202702','order':'A','paid':'已回款'},source='row2')]}
    prog=SimpleNamespace(prepare_population=lambda:(groups,{}),inputs=SimpleNamespace(datasets={'outstanding':SimpleNamespace(rows=[SimpleNamespace(values={'m':'202701','o':'A'})])}))
    predicate={'op':'gt','args':[{'query':{'dataset':'outstanding','aggregate':'count','match':{'m':{'key':'month'},'o':{'key':'order'}},'empty':'zero','nulls':'ignore'}},0]}
    text_metric={**metric('名单分类',{'op':'if','args':[predicate,'冻结','不冻结']},'text'),'rules':['AUTH'],'owner':'coefficient_policy'}
    metrics={'source:record:paid':{**metric('回款状态',unique('paid'),'text'),'owner':'scope_mapping'},'label':text_metric}
    def project(m=metrics,r=rules):return reviewed_membership_projections(cat,scope,datasets,m,{'f':pair},r,prog,include_linked_metric_authority=True)
    assert 'membership' not in actual_paired_source_contracts(cat,scope,datasets,metrics,{'f':pair},rules,prog,include_linked_metric_authority=True)['f']
    before=deepcopy(metrics);projection=project();assert projection and before==metrics and projection==project()
    mid=projection['proofs']['f']['metric'];assert projection['metrics'][mid]['expr']==predicate and projection['metrics'][mid]['type']=='bool'
    proof=projection['proofs']['f']['actual_membership_evidence'];assert proof['matched_objects']==1 and proof['actual_objects']==2 and proof['source_status_objectwise_agrees']
    expanded={**metrics,**projection['metrics']};condition=actual_paired_source_contracts(cat,scope,datasets,expanded,{'f':pair},rules,prog,include_linked_metric_authority=True)['f']
    assert required_membership_binding(condition)==mid and project(expanded) is None
    plan=recognize_residual_funding(rules={k:v for k,v in rules.items() if v['phase']=='hold_policy' and k!='LIST'});assert plan
    upstream={'metrics':{**expanded,'amount':metric('金额',100),'rate':metric('费率',.1),'qc':metric('质检系数',.9),'storage':metric('滞留系数',.8)}}
    bound={'gross_symbols':{'基数':ref('amount'),'费率':ref('rate')},'risk_symbols':{'奖金总额':ref(plan['ids']['gross']),'质检系数':ref('qc'),'滞留系数':ref('storage')},'freeze_flag':plan['ids']['freeze']}
    assert normalize_required_membership_binding(bound,condition)==mid and bound['freeze_flag']==mid
    no_flag={k:v for k,v in bound.items() if k!='freeze_flag'};normalize_required_membership_binding(no_flag,condition);assert no_flag==bound
    readable,readonly=project_program_owned_review(bound,[{'path':['freeze_flag'],'value':mid,'source':{'actual_membership':proof}}],owner='hold_policy')
    assert 'freeze_flag' not in readable and readonly['full_candidate_digest']==fingerprint(bound)
    result=build_residual_funding(plan,rules,upstream,bound,physical_condition=condition)
    replay_residual_funding(plan,rules,upstream,result,physical_condition=condition)
    for labels in ('action_reversed','status_reversed','irrelevant','same','partial_key','constant'):
        wrong=deepcopy(metrics);args=wrong['label']['expr']['args']
        if labels=='action_reversed':args[1:]=['不冻结','冻结']
        elif labels=='status_reversed':args[1:]=['已回款','未回款']
        elif labels=='irrelevant':args[1:]=['发放','不发放']
        elif labels=='same':args[1:]=['冻结','冻结']
        elif labels=='partial_key':del args[0]['args'][0]['query']['match']['m']
        else:args[0]=True
        assert project(wrong) is None, labels
    status=deepcopy(metrics);status['label']['expr']['args'][1:]=['未回款','已回款'];assert project(status)
    ambiguous={**metrics,'duplicate':deepcopy(text_metric)};assert project(ambiguous) is None
    unrelated=deepcopy(rules);unrelated['AUTH']['unit']='different';assert project(r=unrelated) is None
    # The same customer/order in a new month is not the same list member.
    # If the source status actually disagrees and the original source has
    # not established a closed-list precedence, do not fix it by choosing
    # the observed text or arbitrarily selecting a Boolean.
    groups[('202702','A')][0].values['paid']='未回款';assert project() is None
    proposal={'gross_symbols':{},'risk_symbols':{},'freeze_flag':'actual_choice'}
    assert normalize_required_membership_binding(proposal,{'membership':{'authority_proved':False,'metric_candidates':{mid:{}}}}) is None and proposal['freeze_flag']=='actual_choice'


def test_reviewed_residual_companions_prove_whole_conditions_and_duplicate_formula():
    from bonus_agent.adaptive_funding import complete_residual_companions
    from bonus_agent.adaptive_rules import literal_branch_pair
    rules=source_rules();rules['q']['quote']='项目“分配奖金金额”先按正常可分配金额保留到分。'
    rules['f']['quote']='项目存在未回款，冻结金额=项目奖金总金额；项目全部已回款，冻结金额=奖金总金额*(1-质检系数)+奖金总金额*(1-滞留系数)'
    rules['f']['paired_formula']=literal_branch_pair(rules['f']['quote']);assert rules['f']['paired_formula']
    rules['s']['quote']='欠付清单内项目冻结，未列项目不冻结；包括未回款项目。'
    rules['dup']={**rules['r'],'quote':'质检+滞留暂扣='+rules['r']['formula']+'，按已明确余额分类办法。'}
    rules['sign']={'quote':'负值按同一公式保留符号。','formula':None,'kind':'policy'}
    rules['carry']={'quote':'冻结仍按现行分类扣减规则。','formula':None,'kind':'policy'}
    partial=recognize_residual_funding(rules,extended=True,allow_partial=True)
    assert partial and set(partial['unclassified_rules'])=={'dup','sign','carry'}
    decision={'assignments':{rid:{'quote':rules[rid]['quote'],'effect':effect,'reason':'actual reviewed source'} for rid,effect in [('dup','same_risk_formula'),('sign','signed_values'),('carry','confirmed_same_graph')]}}
    p=complete_residual_companions(partial,rules,decision)
    upstream={'metrics':{'amount':metric('实际基数',D('-100')),'rate':metric('费率',.1),'qc':metric('质检系数',.9),'storage':metric('滞留系数',.8),'blocked':{**metric('欠付冻结标记',True,'bool'),'rules':['s']}}}
    binding={'gross_symbols':{'基数':ref('amount'),'费率':ref('rate')},'risk_symbols':{'奖金总额':ref(p['ids']['gross']),'质检系数':ref('qc'),'滞留系数':ref('storage')},'freeze_flag':'blocked'}
    f=build_residual_funding(p,rules,upstream,binding);replay_residual_funding(p,rules,upstream,f)
    assert f['formula_bindings']['dup']['target']==f['formula_bindings']['r']['target']
    assert f['formula_bindings']['f']['paired_condition']['metric']=='blocked' and f['formula_bindings']['f']['path']==[]
    assert set(rules)<=set(f['funding']['rules'])
    changed=deepcopy(rules);changed['dup']['formula']='奖金总额*质检系数*滞留系数'
    with pytest.raises(ProgramError,match='算式实际不同'):build_residual_funding(p,changed,upstream,binding)
    independent=deepcopy(decision);independent['assignments']['carry']['effect']='separate'
    assert complete_residual_companions(partial,rules,independent) is None


@pytest.mark.parametrize('quote',[
    '负奖金按原公式保留符号。财务原答复：“负值按同一公式进入暂扣、可分配和人员汇总”。不能将负奖金或负的后续金额擅自归零。',
    '负数按同一公式保留符号。禁止把负金额取绝对值。',
    '负值按同一公式保留符号。负值不得设为0。',
])
def test_signed_money_prohibitions_do_not_become_positive_zero_operations(quote):
    from bonus_agent.adaptive_funding import signed_value_policy_proof,complete_residual_companions
    r={'negative':{'quote':quote,'formula':None,'kind':'policy'}};plan={'unclassified_rules':['negative']}
    decision={'assignments':{'negative':{'quote':quote,'effect':'signed_values','reason':'同一有符号运算'}}}
    proof=signed_value_policy_proof(quote);assert proof and proof['actual_prohibitions_against_changing_sign']
    assert complete_residual_companions(plan,r,decision)['companion_rules']==['negative']
    for extra in ('负值归零。','另扣实际费用。','负值转入部门备用金。','如果未回款则归零。','扣款5元。'):
        bad=quote+extra;r['negative']['quote']=bad;decision['assignments']['negative']['quote']=bad
        assert not signed_value_policy_proof(bad)
        with pytest.raises(ProgramError):complete_residual_companions(plan,r,decision)


@pytest.mark.parametrize('marker',['- ','* ','+ ','• ','12. ','7、','（3） '])
def test_actual_presentation_markers_are_not_money_actions(marker):
    from bonus_agent.adaptive_funding import (signed_value_policy_proof,proved_signed_companion_assignments,
        normalize_proved_signed_companions,complete_residual_companions)
    from bonus_agent.adaptive_review_packets import project_program_owned_review
    quote=marker+'负提成按原公式保留符号。财务原答复：“负值按同一公式进入暂扣、可分配和人员汇总”。不能将负提成或负的后续金额擅自归零。'
    proof=signed_value_policy_proof(quote)
    assert proof and proof['actual_quote']==quote and proof['actual_presentation_markers']==[marker]
    rule={'quote':quote,'formula':None}
    good={'signed':rule};proved=proved_signed_companion_assignments(good,['signed'])
    draft={'assignments':{'signed':{'quote':quote,'effect':'separate','reason':'incorrect','formula':'invented'}}}
    normalize_proved_signed_companions(draft,proved)
    assert draft['assignments']['signed']['effect']=='signed_values' and 'formula' not in draft['assignments']['signed']
    assert complete_residual_companions({'unclassified_rules':['signed']},good,draft)['companion_rules']==['signed']
    fields=[{'path':['assignments','signed'],'value':proved['signed']['assignment'],'source':proved['signed']['source']}]
    editable,witness=project_program_owned_review(draft,fields,owner='hold_policy')
    assert editable=={'assignments':{}} and witness['fields'][0]['source']['actual_quote']==quote
    for extra in ('另扣50元。','部分负值归零。','负奖金另行分配。','员工低于0则不计算。'):
        bad={'signed':{**rule,'quote':quote+extra}}
        assert not signed_value_policy_proof(bad['signed']['quote'])
        assert not proved_signed_companion_assignments(bad,['signed'])


def test_actual_negative_numeric_expression_is_not_a_presentation_marker():
    from bonus_agent.adaptive_funding import signed_value_policy_proof,proved_signed_companion_assignments
    quote='-100元奖励按原公式保留符号。不能将负奖金归零。'
    assert not signed_value_policy_proof(quote)
    assert not proved_signed_companion_assignments({'r':{'quote':quote,'formula':None}},['r'])


def test_complete_funding_core_reassesses_only_real_extra_obligations_once():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.commission_sources import Catalog
    rules=source_rules();rules['new_fee']={'quote':'另扣实际运输服务费','formula':None,'kind':'policy','phase':'hold_policy'}
    witness={};assert recognize_residual_funding(rules,diagnostic=witness) is None
    events=[];calls=[]
    compiler=AdaptiveCompiler(Catalog([]),'2027-01',None,lambda *args:events.append(args),{'identity':'real-source'})
    def retain(exc):calls.append(exc.details['missing']);return {}
    compiler.repair_rule_ownership=retain
    compiler.preflight_residual_funding_boundary(rules,witness);compiler.preflight_residual_funding_boundary(rules,witness)
    assert calls==[['new_fee']] and len(events)==1
    assert rules['new_fee']['quote']=='另扣实际运输服务费' and recognize_residual_funding(rules) is None
    compiler.state['questions']=[{'id':'actual','answer':'a new real decision'}]
    compiler.repair_rule_ownership=lambda exc: {'new_fee':{'old_phase':'hold_policy','new_phase':'roster'}}
    with pytest.raises(ProgramError) as caught:compiler.preflight_residual_funding_boundary(rules,witness)
    assert caught.value.details['preflight_moved']=={'new_fee':{'old_phase':'hold_policy','new_phase':'roster'}}


@pytest.mark.parametrize('quote',[
    '如该区没有销售負責人, 会把销售負責人的部分算入”事业部獎金包”',
    '若该地区没有售后主管，会把售后主管的份额归入“服务部奖金池”。',
])
def test_missing_named_role_pool_is_recipient_assignment_not_project_withholding(quote):
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    from bonus_agent.commission_sources import Catalog
    rules=source_rules();original=recognize_residual_funding(rules);assert original
    rules['role_pool']={'quote':quote,'formula':None,'kind':'policy','phase':'hold_policy','level':'primary','operation':'funding','unit':'Urole'}
    for rid,r in rules.items():r.setdefault('unit',rid);r.setdefault('level','primary');r.setdefault('operation','funding')
    units={r['unit']:{'text':r['quote']} for r in rules.values()}
    assert recognize_residual_funding(rules) is None
    normalize_calculation_phases(Catalog([]),units,rules)
    assert rules['role_pool']['phase']=='roster' and rules['role_pool']['operation']=='assignment'
    plan=recognize_residual_funding({k:v for k,v in rules.items() if v['phase']=='hold_policy'})
    assert plan and plan['ids']==original['ids'] and 'role_pool' not in plan['rules']
    # An instruction about the entire project's amount is not a role-pool
    # policy even if it mentions an unfilled role as its condition.
    from bonus_agent.adaptive_rules import explicit_unfilled_role_destination
    assert not explicit_unfilled_role_destination('若该地区没有售后主管，则整个项目提成金额归入服务部奖金池。')


def test_split_rounding_definition_and_delta_share_the_same_funding_graph():
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    from bonus_agent.commission_sources import Catalog
    rules=source_rules();original=recognize_residual_funding(rules);assert original
    rules['q']={**rules['q'],'unit':'Uround','phase':'project_policy','level':'primary','operation':'calculation','quote':'每个项目正常可分配奖金先四舍五入到两位（元），之后才进行角色分配；'}
    rules['delta']={**rules['q'],'phase':'coefficient_policy','operation':'adjustment','quote':'项目舍入产生的资金对账差额单列。'}
    for rid,r in rules.items():r.setdefault('unit',rid);r.setdefault('level','primary');r.setdefault('operation','funding')
    units={r['unit']:{'text':r['quote']} for r in rules.values()};units['Uround']['text']=rules['q']['quote']+rules['delta']['quote']
    normalize_calculation_phases(Catalog([]),units,rules)
    assert rules['q']['phase']==rules['delta']['phase']=='hold_policy'
    plan=recognize_residual_funding(rules);assert plan and plan['ids']==original['ids'] and plan['digits']==2
    assert {'q','delta'}<=set(plan['rounding_rules'])
    upstream={'metrics':{'amount':metric('已核验基数',D('100.012')),'rate':metric('费率',1),'qc':metric('质检系数',1),'storage':metric('滞留系数',1),'blocked':metric('欠付冻结标记',False,'bool')}}
    binding={'gross_symbols':{'基数':ref('amount'),'费率':ref('rate')},'risk_symbols':{'奖金总额':ref(plan['ids']['gross']),'质检系数':ref('qc'),'滞留系数':ref('storage')},'freeze_flag':'blocked'}
    f=build_residual_funding(plan,rules,upstream,binding);replay_residual_funding(plan,rules,upstream,f)
    assert f['metrics'][plan['ids']['alloc']]['expr']=={'op':'round','args':[ref(plan['ids']['payable']),2]}
    assert f['metrics'][plan['ids']['round_delta']]['expr']=={'op':'sub','args':[ref(plan['ids']['alloc']),ref(plan['ids']['payable'])]}
    assert {'q','delta'}<=set(f['metrics'][plan['ids']['round_delta']]['rules'])
    wrong=deepcopy(rules);wrong['delta']['unit']='other-paragraph'
    assert recognize_residual_funding(wrong) is None


def test_explicit_balance_and_prior_release_rules_keep_current_funding_unchanged():
    rules=source_rules()
    original=recognize_residual_funding(rules)
    rules.pop('t')  # The aggregate balance proves the current totals itself.
    rules['b']['kind']='policy'
    rules['past']={'quote':'当客户处理完质检问题, 会把之前暂时未发放的奖金发放。','formula':None,'kind':'policy'}
    rules['period']={'quote':'如果有奖金暂缓发放，以季度为单位依据回款情况做奖金补发。','formula':None,'kind':'policy'}
    rules['conditions']={'quote':'两类暂扣分开记，因为补发条件不同：结清后补发「欠付暂扣」，处理质检与滞留后补发「质检+滞留暂扣」。','formula':None,'kind':'validation'}
    rules['carryover']={'quote':'其他暂扣仍按现行规则。','formula':None,'kind':'policy'}
    actual=recognize_residual_funding(rules);assert actual is not None
    assert actual['ids']==original['ids']
    assert actual['release_conditions']==[{'rule':'past','kind':'prior_period_release'},
        {'rule':'period','kind':'prior_period_release'},{'rule':'conditions','kind':'separate_release_conditions'}]
    upstream={'metrics':{'amount':metric('实际基数',100),'rate':metric('费率',.1),'qc':metric('质检系数',.9),'storage':metric('滞留系数',.8),'blocked':metric('欠付冻结标记',True,'bool')}}
    binding={'gross_symbols':{'基数':ref('amount'),'费率':ref('rate')},'risk_symbols':{'奖金总额':ref(actual['ids']['gross']),'质检系数':ref('qc'),'滞留系数':ref('storage')},'freeze_flag':'blocked'}
    old=build_residual_funding(original,source_rules(),upstream,binding)
    new=build_residual_funding(actual,rules,upstream,binding)
    assert {mid:m['expr'] for mid,m in old['metrics'].items()}=={mid:m['expr'] for mid,m in new['metrics'].items()}
    assert 'conditions' in new['metrics'][actual['ids']['risk']]['rules']
    assert 'conditions' in new['metrics'][actual['ids']['debt']]['rules']
    assert {'past','period','conditions','carryover'}<=set(new['funding']['rules'])
    replay_residual_funding(actual,rules,upstream,new)
    rules['current']={'quote':'本期额外补发上月暂扣金额的50%。','formula':None,'kind':'policy'}
    assert recognize_residual_funding(rules) is None

def test_shared_query_export_paginates_and_retains_every_project(tmp_path,monkeypatch):
    import bonus_agent.adaptive_export as exp
    monkeypatch.setattr(exp,'EXCEL_MAX_ROWS',8)
    fields={k:{'kind':t,'nullable':False} for k,t in [('id','id'),('group','text'),('amount','money')]}
    data=Dataset(fields,tuple(Record({'id':str(i),'group':'N','amount':D(i)},f'row{i}') for i in (1,2,3)))
    ms={'amount':metric('金额',unique('amount')),'group_sum':metric('分组合计',{'query':{'dataset':'$population','aggregate':'sum','match':{'group':{'key':'group'}},'value':{'field':'amount'},'empty':'error','nulls':'error'}})}
    funding={'total':'amount','payable':'amount','alloc':'amount','destinations':{},'labels':{'total':'奖金总额','alloc':'可分配金额'},'summary_digits':2,'rules':[]}
    program=CalculationProgram(Inputs({'sales':data}),{'population':{'dataset':'sales','keys':['group','id'],'where':True,'rules':[]},'metrics':ms,'funding':funding},'2027-01')
    b=program.basis();s={'adaptive_basis_contract':{'parts':{'project_policy':{'metrics':ms}}},'period':'2027-01','profile':'test','basis_digest':fingerprint(b),'identity':'test','receipts':{},'specs':{},'basis_revision':'','revision_id':''}
    path=tmp_path/'test.xlsx';exp.write_adaptive_workbook(path,b,None,s)
    book=load_workbook(path,read_only=True,data_only=True)
    try:
        pages=[n for n in book.sheetnames if n.startswith('计算查询')]
        assert len(pages)>1
        links=[row for n in pages for row in list(book[n].values)[1:] if isinstance(row[2],str) and row[2].startswith('共享真实查询')]
        assert len(links)==2 and all(row[3]==6 for row in links)
        assert len(list(book['提成奖核算底稿'].values))==4
    finally:book.close()


@pytest.mark.parametrize('entity,rounding,digits,columns',[('项目','保留到分',2,'AB-AC'),('订单','四舍五入到3位',3,'M-N'),('合同','保留到一位',1,'AA-AF')])
def test_reference_workpaper_structure_preserves_actual_primary_rounding_without_column_bindings(entity,rounding,digits,columns):
    from bonus_agent.adaptive_source_semantics import reference_project_rounding_contract,reference_rounding_review_fields,source_rule_review_instructions
    from bonus_agent.adaptive_compiler import preflight_rule_candidate,normalize_calculation_phases
    from bonus_agent.adaptive_review_packets import project_program_owned_review
    from bonus_agent.adaptive_funding import recognize_project_rounding
    from bonus_agent.commission_sources import Catalog
    first=f'旧版参考底稿的公式结构：{entity}“分配奖金金额”先按正常可分配金额{rounding}。'
    second=f'该列结构为 ROUND({columns}, {digits})，不包含任何结果值。'
    raw=first+second;units={'R':{'text':raw,'file':'actual_confirmation.md','where':'第7行'}}
    proof=reference_project_rounding_contract(units['R']);assert proof and proof['actual_precision_only']==digits and not proof['executable_reference_columns']
    assert 'program_verified_project_rounding_notations' in source_rule_review_instructions({'units':units,'program_verified_project_rounding_notations':{'R':proof}})
    for quotes in ([raw],[first,second]):
        draft={'units':{'R':{'disposition':'operative','reason':'旧参考说明','clauses':[{'quote':q,'meaning':'参考检查','level':'source','operation':'validation','kind':'validation'} for q in quotes]}}}
        preflight_rule_candidate(units,draft);clauses=draft['units']['R']['clauses'];assert len(clauses)==1
        assert clauses[0]['quote']==raw and clauses[0]['phase']=='hold_policy' and clauses[0]['operation']=='funding' and 'formula' not in clauses[0]
        again=deepcopy(draft);preflight_rule_candidate(units,again);assert again==draft
        fields=reference_rounding_review_fields(units,draft);assert len(fields)==4
        visible,projection=project_program_owned_review(draft,fields)
        assert visible['units']['R']['clauses'][0]['quote']==raw and projection['full_candidate_digest']==fingerprint(draft)
    # Historical mistaken reference owner or changed review label must be
    # reconnected to the actual funding operator, not to a source column.
    rules={'r':{'unit':'R','quote':raw,'formula':None,'phase':'reference_mapping','level':'source','operation':'validation','kind':'validation'}}
    normalize_calculation_phases(Catalog([]),units,rules)
    assert rules['r']['phase']=='hold_policy' and recognize_project_rounding(rules,extended=True)['digits']==digits
    for bad in (raw.replace('先按','仅在报表中显示'),raw.replace(f', {digits})',f', {(digits+1)%8})'),raw+'另外扣减奖金10元。',raw.replace('不包含任何结果值','已有最终结果值'),second):
        assert reference_project_rounding_contract({**units['R'],'text':bad}) is None
