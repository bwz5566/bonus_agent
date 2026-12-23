from copy import deepcopy
from decimal import Decimal as D

import pytest

from bonus_agent.adaptive_primary import (DIRECT,apply_primary_contract,direct_funding_check,
    direct_phase,direct_scope_check,direct_witness,primary_contract_context,validate_primary_contract,prepare_primary_draft)
from bonus_agent.adaptive_sources import check_relationships,normalize_relationship_scopes,validate_row_scope_authority
from bonus_core.engine.adaptive import CalculationProgram,Dataset,Inputs,ProgramError,Record


def rules_and_decision():
    texts={
        'a':'逐名职员分别核算；本期名册作为核算对象。',
        'b':'没有共享奖金池。',
        'c':'应付款项直接记入本人账户。',
        'd':'本期名册中未达到标准的人员也保留零额行。',
        'e':'实际支付=ROUND(未支付余额,2)',
        'f':'奖励已预付金额先扣抵。',
        'g':'资格条件为已完成培训。',
    }
    units={k:{'file':'fictional.md','where':k,'text':v} for k,v in texts.items()}
    evidence={role:[{'unit':uid,'quote':texts[uid]}] for role,uid in zip(('independent','no_pool','handoff','include_all','final_payable'),'abcde')}
    return units,{'mode':DIRECT,'reason':'依实际名册逐名计奖，非共享分池。','evidence':evidence}


def test_reviewed_grain_uses_real_evidence_without_prescribed_wording():
    units,decision=rules_and_decision()
    assert direct_witness(units) is None
    assert set('abcde')<=set(primary_contract_context(units))
    proof=apply_primary_contract(units,decision)
    assert proof['mode']==DIRECT and proof['final_payable'][0]['where']=='e'
    assert direct_phase({'quote':units['g']['text'],'kind':'policy'},units['g'],'scope_mapping','source','population',None)==('project_policy','primary','calculation')
    assert direct_phase({'quote':units['e']['text'],'kind':'formula'},units['e'],'roster','person','calculation','ROUND(未支付余额,2)')==('hold_policy','primary','funding')
    bad=deepcopy(decision);bad['evidence']['handoff'][0]['quote']='凭空生成的归属原文'
    with pytest.raises(ProgramError,match='真实有效材料'):validate_primary_contract(units,bad)
    bad=deepcopy(decision);bad['evidence'].pop('no_pool')
    with pytest.raises(ProgramError,match='四种原文证据'):validate_primary_contract(units,bad)


def test_prepare_object_before_review_adds_no_financial_evidence_and_preserves_frozen_contract():
    units={'B':{'file':'orders.md','where':'2','text':'每笔订单先算奖励，再按人员份额分配。'}}
    decision={'mode':'object_primary','reason':'先按订单计算。'}
    with pytest.raises(ProgramError,match='evidence'):
        apply_primary_contract(units,deepcopy(decision))
    prepared=deepcopy(decision)
    prepare_primary_draft(units,prepared)
    prepare_primary_draft(units,prepared)
    assert prepared=={**decision,'evidence':{}}
    assert apply_primary_contract(units,prepared) is None
    for change in ({'mode':DIRECT},{'mode':'unknown'},{'reason':' '},{'evidence':None},
                   {'evidence':[]},{'evidence':{'no_pool':[{'unit':'B','span':1}]}},{'extra':{}}):
        invalid={**decision,**change}
        with pytest.raises(ProgramError):prepare_primary_draft(units,invalid)
        assert invalid=={**decision,**change}
    person_units,employee=rules_and_decision()
    original=deepcopy(employee)
    prepare_primary_draft(person_units,employee)
    assert employee==original
    employee['evidence'].pop('handoff')
    with pytest.raises(ProgramError):prepare_primary_draft(person_units,employee)


def test_primary_grain_coordinate_keeps_original_punctuation_and_rejects_joined_fragments():
    units,decision=rules_and_decision();context=primary_contract_context(units)
    exact=deepcopy(decision)
    for role,entries in exact['evidence'].items():
        for e in entries:
            e.pop('quote');e['span']=context[e['unit']]['spans'][0]['span']
    proof=validate_primary_contract(units,exact)
    assert proof['independent'][0]['quote']=='逐名职员分别核算；'
    forged=deepcopy(exact);forged['evidence']['handoff'][0]['span']=99
    with pytest.raises(ProgramError,match='段号不存在'):validate_primary_contract(units,forged)


def test_primary_evidence_does_not_turn_child_aggregate_into_population_or_delay_native_factor():
    from bonus_agent.commission_sources import Catalog,ParameterTable
    from bonus_agent.adaptive_rules import rule_units
    from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
    units,decision=rules_and_decision();units['child']={'file':'fictional.md','where':'8','text':'每名职员本期认可的记录金额合计；其他月份不计入。'}
    decision['evidence']['independent'].append({'unit':'child','quote':units['child']['text']})
    c=Catalog([]);c.tables['T1']=ParameterTable('T1','fictional.pptx',1,1,'评分整档系数',[['得分','系数'],['<70','0.9'],['≥70','1.1']])
    table_units=rule_units(c,{'sheets':{},'unreadable':{}});units.update(table_units);apply_primary_contract(units,decision)
    assert direct_phase({'quote':units['child']['text'],'kind':'policy'},units['child'],'scope_mapping','source','population',None)==('project_policy','primary','calculation')
    selected={uid:units[uid] for uid,u in table_units.items() if u.get('row',0)>1}
    proposals={uid:{'disposition':'operative','reason':'actual parameter','clauses':[{'quote':u['text'],'meaning':'score parameter','kind':'table','level':'primary','operation':'adjustment'}]} for uid,u in selected.items()}
    witness={};_,obligations,_=canonicalize_reviewed_rule_proposals(c,selected,proposals,semantic_witness=witness)
    assert obligations and all(r['phase']=='project_policy' for r in obligations.values())
    assert any(e['effect']=='native_interval_coefficient_row' for u in witness['units'].values() for e in u['effects'])


def test_direct_funding_summary_is_not_a_batch_sum_repeated_per_person():
    from bonus_agent.adaptive_primary import direct_funding_binding_rules
    units,decision=rules_and_decision();proof=apply_primary_contract(units,decision)
    inputs,plan=direct_program();p=CalculationProgram(inputs,plan,'2027-01')
    summary='核算总额为计奖金额合计，扣抵金额为抵扣金额合计，实际发放为实际支付合计。'
    r={'Rfinal':{'unit':'e','quote':units['e']['text'],'formula':'ROUND(未支付余额,2)'},
       'Rded':{'unit':'f','quote':'抵扣金额=MIN(计奖金额,预付款)','formula':'MIN(计奖金额,预付款)'},
       'summary':{'unit':'summary','quote':summary,'formula':None}}
    b={'Rfinal':{'target':'final'},'Rded':{'target':'offset','symbols':{'计奖金额':{'ref':'gross'},'预付款':{'ref':'advance'}}}}
    assert direct_funding_binding_rules(proof,r)=={'summary'}
    direct_funding_check(proof,p,r,b)
    bad=deepcopy(plan);bad['funding'].update(total='final',payable='final',alloc='final',destinations={})
    with pytest.raises(ProgramError,match='计奖金额'):direct_funding_check(proof,CalculationProgram(inputs,bad,'2027-01'),r,b)


def test_final_amount_is_not_redeclared_in_an_upstream_or_retained_mixed_group():
    from bonus_agent.adaptive_primary import validate_direct_stage_metrics
    from bonus_agent.adaptive_compiler import retained_metric_groups,_empty_fragment
    from bonus_agent.recovery import fingerprint
    units,decision=rules_and_decision();proof=apply_primary_contract(units,decision)
    metrics={'raw':{'label':'实际支付原值','type':'number','expr':{'num':'1'},'rules':['a']},'paid':{'label':'实际支付：按分舍入','expr':{'op':'round','args':[{'ref':'raw'},2]},'rules':['a','b']}}
    validate_direct_stage_metrics(proof,{'raw':metrics['raw']},'project_policy')
    with pytest.raises(ProgramError,match='上游组不能再次声明'):validate_direct_stage_metrics(proof,metrics,'project_policy')
    validate_direct_stage_metrics(proof,metrics,'hold_policy')
    fragment=_empty_fragment();fragment['metrics']=metrics;task='adaptive/project_policy/group/old'
    state={'specs':{task:fragment},'receipts':{task:{'status':'PASS','reviewer':'fixture','output':fingerprint(fragment)}}}
    rules={'a':{'phase':'project_policy'},'b':{'phase':'hold_policy'}}
    assert retained_metric_groups(state,'project_policy',{'a':rules['a']},rules)==[]


def direct_program():
    fields={k:{'kind':v,'nullable':False} for k,v in {'m':'month','id':'id','gross':'money','advance':'money'}.items()}
    records=[Record({'m':month,'id':i,'gross':D(g),'advance':D(a)},s) for month,i,g,a,s in [
        ('202701','E1','11.235','1','source!2'),('202701','E2','0','2','source!3'),('202612','E3','90','2','source!4')]]
    ds=Dataset(fields,tuple(records));ref=lambda m:{'ref':m};op=lambda x,*a:{'op':x,'args':list(a)}
    q=lambda f:{'query':{'dataset':'$project','aggregate':'unique','match':{},'value':{'field':f},'empty':'error','nulls':'error','duplicates':'error'}}
    metrics={k:{'label':k,'expr':e,'type':'number','rules':r} for k,e,r in [
        ('gross',q('gross'),[]),('advance',q('advance'),[]),('offset',op('min',ref('gross'),ref('advance')),['Rded']),
        ('net',op('sub',ref('gross'),ref('offset')),[]),('final',op('round',ref('net'),2),['Rfinal'])]}
    plan={'population':{'dataset':'people','keys':['m','id'],'where':True,'rules':[]},'metrics':metrics,
        'funding':{'total':'gross','payable':'net','alloc':'final','destinations':{'offset':'已付扣抵'},'labels':{'total':'计提','alloc':'实际支付'},'summary_digits':2,'rules':['Rded','Rfinal']}}
    return Inputs({'people':ds}),plan


def test_direct_person_keeps_actual_deduction_and_all_current_people():
    units,decision=rules_and_decision();proof=apply_primary_contract(units,decision)
    inputs,plan=direct_program();p=CalculationProgram(inputs,plan,'2027-01');basis=p.basis()
    obligations={'Rfinal':{'unit':'e','quote':units['e']['text'],'formula':'ROUND(未支付余额,2)'}};bindings={'Rfinal':{'target':'final'}}
    direct_scope_check(proof,p,basis);direct_funding_check(proof,p,obligations,bindings)
    assert basis['sums']['total']==D('11.235') and basis['sums']['offset']==D(1) and basis['pool']==D('10.24')
    assert {r['key_values']['id'] for r in basis['projects'].values()}=={'E1','E2'}
    wrong=deepcopy(plan);wrong['funding'].update(total='gross',payable='gross',alloc='gross',destinations={})
    with pytest.raises(ProgramError,match='没有引用原文实际个人最终应发'):
        direct_funding_check(proof,CalculationProgram(inputs,wrong,'2027-01'),obligations,bindings)
    wrong=deepcopy(plan);wrong['population']['where']={'op':'gt','args':[{'field':'gross'},0]}
    p=CalculationProgram(inputs,wrong,'2027-01')
    with pytest.raises(ProgramError,match='被过滤或合并'):direct_scope_check(proof,p,p.basis())


def test_explicit_exclusive_terminal_rounding_is_verified_not_recompiled_as_money():
    from bonus_agent.adaptive_primary import direct_funding_binding_rules
    units,decision=rules_and_decision();proof=apply_primary_contract(units,decision)
    inputs,plan=direct_program()
    rules={'Rfinal':{'unit':'e','quote':units['e']['text'],'formula':'ROUND(未支付余额,2)'},
        'scope':{'unit':'other','quote':'仅实际支付在个人粒度四舍五入两位小数，其余原值保留完整精度。','formula':None},
        'unrelated':{'unit':'other','quote':'实际支付在人员粒度四舍五入后另扣10元。','formula':None}}
    bindings={'Rfinal':{'target':'final'}}
    assert direct_funding_binding_rules(proof,rules)=={'scope'}
    witness=direct_funding_check(proof,CalculationProgram(inputs,plan,'2027-01'),rules,bindings)
    assert witness['scope']['metric']=='final' and witness['scope']['digits']==2
    wrong=deepcopy(plan);expr=wrong['metrics']['gross']['expr']
    wrong['metrics']['gross']['expr']={'op':'round','args':[expr,2]}
    with pytest.raises(ProgramError,match='提前舍入') as err:
        direct_funding_check(proof,CalculationProgram(inputs,wrong,'2027-01'),rules,bindings)
    assert err.value.metric=='gross'
    # Both independently reviewed clause segmentation styles must enforce
    # the same precision constraint without requiring a duplicate formula.
    combined={'Rfinal':{**rules['Rfinal'],'quote':rules['Rfinal']['quote']+'。'+rules['scope']['quote']}}
    direct_funding_check(proof,CalculationProgram(inputs,plan,'2027-01'),combined,bindings)
    with pytest.raises(ProgramError,match='提前舍入'):
        direct_funding_check(proof,CalculationProgram(inputs,wrong,'2027-01'),combined,bindings)


def test_explicit_relationship_window_preserves_history_and_rejects_current_orphan():
    fields={'m':{'kind':'month'},'id':{'kind':'id'}}
    target=Dataset(fields,(Record({'m':'202701','id':'A'},'master!2'),))
    child=Dataset(fields,(Record({'m':'202701','id':'A'},'detail!2'),Record({'m':'202612','id':'B'},'detail!3')))
    rel={'fields':['m','id'],'target':'master','target_fields':['m','id'],'cardinality':'exactly_one','rules':['R1']}
    specs={'master':{'fields':fields},'child':{'fields':fields,'relationships':[rel]}}
    rules={'R1':{'quote':'本期记录若没有匹配的人员身份属于数据问题。'}}
    with pytest.raises(ProgramError,match='detail!3'):check_relationships({'master':target,'child':child},specs,period='2027-01')
    assert normalize_relationship_scopes(specs,rules)
    validate_row_scope_authority(specs,rules)
    result=check_relationships({'master':target,'child':child},specs,period='2027-01')['child:0']
    assert result['scope']['outside_scope']==1 and result['matched']==1 and len(child.rows)==2
    orphan=Dataset(fields,child.rows+(Record({'m':'202701','id':'B'},'detail!4'),))
    with pytest.raises(ProgramError,match='detail!4'):check_relationships({'master':target,'child':orphan},specs,period='2027-01')
    with pytest.raises(ProgramError,match='没有明确'):validate_row_scope_authority(specs,{'R1':{'quote':'全部记录必须匹配人员身份。'}})


def test_structured_index_can_require_two_independent_tiers_without_fake_selectors():
    from bonus_agent.adaptive_reference_evidence import verify_policy_index_usage
    evidence={'R':{'components':[],'execution_evidence':{'kind':'policy_source_index','structured_contract':True,'usage_contract':'tier','entries':[{'table':'one','label':'rate'},{'table':'two','label':'factor'}]}}}
    schedules={'r':{'layout':{'table':'one'}},'f':{'layout':{'table':'two'}}}
    metrics={k:{'expr':{'tier':{'schedule':s,'value':{'ref':'source'},'output':'rate'}}} for k,s in [('rate','r'),('factor','f')]}
    proof=deepcopy(evidence);verify_policy_index_usage(proof,metrics,schedules,set(metrics));assert not proof['R']['execution_evidence']['usage_pending']
    reverse=deepcopy(evidence);verify_policy_index_usage(reverse,metrics,schedules,list(reversed(list(metrics))))
    assert reverse==proof
    assert [x['metric'] for x in proof['R']['execution_evidence']['actual_dispatch']]==sorted(metrics)
    with pytest.raises(ProgramError,match='尚未进入'):verify_policy_index_usage(deepcopy(evidence),metrics,schedules,{'rate'})
    evidence['R']['execution_evidence']['dispatch_required']=True
    with pytest.raises(ProgramError,match='尚未进入'):verify_policy_index_usage(evidence,metrics,schedules,set(metrics))


def test_group_budget_wide_month_axis_is_not_project_grain_or_fixed_month():
    from bonus_agent.commission_sources import Catalog,Sheet,ParameterTable
    from bonus_agent.adaptive_compiler import (source_group_budget_coefficients,source_attributes,
        _compile_prefix,_empty_fragment,verify_explicit_group_scope)
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','activity.xlsx','Activity',[('月份','任务编号','组别','实绩金额'),('202701','a','北',60),('202701','b','北',40),('202702','c','北',90),('202702','d','北',60)])
    c.sheets['S2']=Sheet('S2','预算.xlsx','预算',[('计划组','1月收入','2月收入'),('北',200,100)])
    c.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'预算达成任务系数',[['','100%以下','100%以上'],['组别任务','0.5','1.2']])
    fields=lambda **kinds:{k:{'kind':v,'nullable':False} for k,v in kinds.items()}
    sale={'label':'real facts','fields':fields(month='month',task='id',team='text',amount='money'),'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','task':'B','team':'C','amount':'D'}}],'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    budget={'label':'real budget','fields':fields(team_plan='text',p1='money',p2='money'),'sources':[{'sheet':'S2','header_row':1,'columns':{'team_plan':'A','p1':'B','p2':'C'}}],'grain':{'kind':'unique','keys':['team_plan'],'duplicates':'error','rules':[]},'rules':[]}
    pop={'dataset':'facts','keys':['month','task'],'where':True,'rules':[]};scope={'datasets':{'facts':sale},'population':pop};ds={'facts':sale,'plan':budget}
    quote='对应月份，组别与计划组，求和实绩金额/预算数，查不到预算时，匹配系数指定1'
    units={'U':{'text':'组别达成比例 | '+quote}};rules={'R':{'unit':'U','phase':'coefficient_policy','quote':quote}}
    schedule={'s':{'layout':{'table':'T1','orientation':'columns','columns':[2,3],'band_row':1,'rate_row':2},'method':'whole','negative':'signed','below':'first','bound_unit':'percent','rate_unit':'raw','includes':[True,True],'rules':['R']}}
    probe=_compile_prefix(c,scope['datasets'],pop,_empty_fragment(),'2027-01~2027-02',calculate=False,allow_unbound=True);attrs=source_attributes(scope,probe)
    metrics,covered,proof=source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedule,'2027-01~2027-02',probe,wide=True)
    assert covered=={'R'} and proof['R']['actual_wide_month_fields']=={'202701':'p1','202702':'p2'}
    f=_empty_fragment();f['metrics']={**attrs,**metrics};f['schedules']=schedule
    p=_compile_prefix(c,ds,pop,f,'2027-01~2027-02');b=p.basis();total,denom,ratio,factor=proof['R']['metrics']
    actual={v['key_values']['task']:tuple(v['metrics'][x] for x in (total,denom,ratio,factor)) for v in b['projects'].values()}
    assert actual=={'a':(D(100),D(200),D('.5'),D('.5')),'b':(D(100),D(200),D('.5'),D('.5')),'c':(D(150),D(100),D('1.5'),D('1.2')),'d':(D(150),D(100),D('1.5'),D('1.2'))}
    wrong={'m':{'label':'fake group amount','rules':['R'],'expr':{'query':{'dataset':'$project','aggregate':'sum','value':{'field':'amount'}}}}}
    with pytest.raises(ProgramError,match='单个核算对象'):verify_explicit_group_scope(c,scope,rules,wrong,{'m'})
    # The amount label may be generated by a spreadsheet pivot. Only the
    # explicit grouped SUM can use this alias. The group still spans tasks.
    original=c.sheets['S1']
    def pivot(header,*extra,enabled=True):
        c.sheets['S1']=Sheet('S1','activity.xlsx','Activity',[('月份','任务编号','组别',header,*extra),*original.rows[1:]])
        return source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedule,'2027-01~2027-02',probe,
                                                wide=True,pivot_sum_headers=enabled)
    for label in ['求和项：实绩金额（本位币）','求和項: 实绩金额']:
        bound,seen,evidence=pivot(label)
        assert bound==metrics and seen==covered
        assert evidence['R']['pivot_sum_source'][0]['column']=='D'
        with pytest.raises(ProgramError,match='单个核算对象'):
            verify_explicit_group_scope(c,scope,rules,wrong,{'m'})
        verify_explicit_group_scope(c,scope,rules,wrong,{'m'},pivot_sum_headers=False)
        assert pivot(label,enabled=False)==({},set(),{})
    for label in ['计数项:实绩金额','平均值项:实绩金额','求和项:实绩金额(原币)','求和项:实绩金额(万元)',
                  '求和项:实绩金额(含税)','求和项:实绩金额(美元)','说明求和项:实绩金额']:
        assert pivot(label)==({},set(),{})
    for rival in ['实绩金额','求和项:实绩金额','求和项:实绩金额(原币)','实绩金额（未税）']:
        assert pivot('求和项:实绩金额',rival)==({},set(),{})
    sale['fields']['amount']['unit']='percent'
    assert pivot('求和项:实绩金额')==({},set(),{})
    sale['fields']['amount']={'kind':'number','nullable':False}
    assert pivot('求和项:实绩金额')==({},set(),{})


def test_actual_monthly_budget_authority_survives_an_already_unpivoted_auxiliary_source():
    from bonus_agent.commission_sources import Catalog,Sheet,ParameterTable
    from bonus_agent.adaptive_compiler import source_group_budget_coefficients,source_attributes,_compile_prefix,_empty_fragment
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','activity.xlsx','Activity',[('月份','任务编号','组别','实绩金额'),('202701','a','北',60),('202701','b','北',40),('202702','c','北',90),('202702','d','北',60)])
    c.sheets['S2']=Sheet('S2','经营预算.xlsx','Sheet1',[('计划组','求和项:1月收入','求和项:2月收入'),('北',200,100)])
    c.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'预算达成任务系数',[['','100%以下','100%以上'],['组别任务','0.5','1.2']])
    fields=lambda **kinds:{k:{'kind':v,'nullable':False} for k,v in kinds.items()}
    sale={'label':'real facts','fields':fields(month='month',task='id',team='text',amount='money'),'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','task':'B','team':'C','amount':'D'}}],'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    # Bound early because of another genuine material requirement; no
    # redundant ratio-rule citation is present on this already-normalized
    # input. Its original physical file and independent month columns are.
    budget={'label':'辅助数据（先前已核验）','fields':fields(team_plan='text',plan_month='month',plan_amount='money'),
        'sources':[{'sheet':'S2','header_row':1,'columns':{'team_plan':'A'},'unpivot':{'columns':['B','C'],'label':'plan_month','value':'plan_amount'}}],
        'grain':{'kind':'unique','keys':['team_plan','plan_month'],'duplicates':'error','rules':[]},'rules':[]}
    pop={'dataset':'facts','keys':['month','task'],'where':True,'rules':[]};ds={'facts':sale,'aux_plan':budget};scope={'datasets':ds,'population':pop}
    quote='对应月份，组别与计划组，求和实绩金额/预算数，查不到预算时，匹配系数指定1'
    units={'U':{'text':'组别达成比例 | '+quote}};rules={'R':{'unit':'U','phase':'coefficient_policy','quote':quote}}
    schedule={'s':{'layout':{'table':'T1','orientation':'columns','columns':[2,3],'band_row':1,'rate_row':2},'method':'whole','negative':'signed','below':'first','bound_unit':'percent','rate_unit':'raw','includes':[True,True],'rules':['R']}}
    probe=_compile_prefix(c,scope['datasets'],pop,_empty_fragment(),'2027-01~2027-02',calculate=False,allow_unbound=True);attrs=source_attributes(scope,probe)
    metrics,covered,proof=source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedule,'2027-01~2027-02',probe,wide=True)
    assert covered=={'R'}
    source_proof=proof['R']['derived_reference_relation']['actual_normalized_month_budget_source']
    assert source_proof[0]['file']=='经营预算.xlsx' and source_proof[0]['month_columns']==['B','C']
    f=_empty_fragment();f['metrics']={**attrs,**metrics};f['schedules']=schedule
    result=_compile_prefix(c,ds,pop,f,'2027-01~2027-02').basis();total,denom,ratio,factor=proof['R']['metrics']
    actual={v['key_values']['task']:tuple(v['metrics'][x] for x in (total,denom,ratio,factor)) for v in result['projects'].values()}
    assert actual=={'a':(D(100),D(200),D('.5'),D('.5')),'b':(D(100),D(200),D('.5'),D('.5')),'c':(D(150),D(100),D('1.5'),D('1.2')),'d':(D(150),D(100),D('1.5'),D('1.2'))}
    # A historical contract can still be replayed under its original
    # evidence version, and actual income must not masquerade as budget.
    assert source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedule,'2027-01~2027-02',probe,wide=True,normalized_month_axis=False)==({},set(),{})
    for file,headers in [('实际收入.xlsx',('计划组','求和项:1月收入','求和项:2月收入')),
                         ('经营预算.xlsx',('计划组','1月实际收入','2月实际收入')),
                         ('经营预算.xlsx',('计划组','1月收入','1月收入'))]:
        c.sheets['S2']=Sheet('S2',file,'Sheet1',[headers,('北',200,100)])
        assert source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedule,'2027-01~2027-02',probe,wide=True)==({},set(),{})


def test_new_actual_failures_are_explained_without_blaming_materials_or_conflating_observations():
    from bonus_agent.adaptive_diagnostics import describe_adaptive_failure,semantic_failure_identity
    p=ProgramError('实际片段错误',owner='scope_mapping',kind='coverage',rules=['R1'],location='policy.md/3',details={'failure_code':'primary_grain_evidence','unit':'R1','span':9,'actual_spans':[1,2]}).diagnostic()
    g=describe_adaptive_failure(p);assert g['category']=='program' and '段' in g['cause'] and g['example'] and any('9' in x for x in g['facts'])
    q=deepcopy(p);q['details']['span']=8;assert semantic_failure_identity(p)!=semantic_failure_identity(q)
    p=ProgramError('范围错误',owner='coefficient_policy',kind='coverage',details={'failure_code':'group_aggregation_grain','required_group_fields':['month','team'],'actual_primary_keys':['month','order']}).diagnostic()
    g=describe_adaptive_failure(p);assert g['category']=='program' and '合计100' in g['example'] and any('team' in x for x in g['facts'])


def test_real_worded_nonnegative_rule_is_not_removed_as_an_invented_check():
    from bonus_agent.adaptive_compiler import normalize_unbacked_sign_checks
    m={'label':'实际实发','expr':{'num':'1'},'rules':['R']}
    check={'id':'no_negative','expr':{'op':'ge','args':[{'ref':'amount'},0]},'rules':['R'],'message':'非负'}
    f={'metrics':{'amount':m},'checks':[check]}
    assert normalize_unbacked_sign_checks(deepcopy(f),{'R':{'quote':'按实际扣抵后支付，不产生负实发。'}})[0]==[]
    g=deepcopy(f);assert normalize_unbacked_sign_checks(g,{'R':{'quote':'负值按同一公式照算，保留符号。'}})[0]
    assert not g['checks']
