from copy import deepcopy
from decimal import Decimal as D

from hypothesis import given,settings,strategies as st
import pytest

from bonus_agent.adaptive_compiler import AdaptiveCompiler,native_interval_layouts
from bonus_agent.commission_sources import Catalog,ParameterTable
from bonus_agent.endpoint_policy import endpoint_contracts,verify_endpoint_usage,declared_endpoint_policy,verified_endpoint_source_policies
from bonus_agent.adaptive_questions import already_confirmed_endpoint_question
from bonus_core.engine.adaptive import ProgramError
from bonus_core.engine.intervals import Interval,resolve_inclusions
from bonus_core.engine.commission import bracket,tier_amount


@settings(max_examples=30,deadline=None)
@given(st.integers(1,30),st.integers(1,30),st.integers(1,30))
def test_native_explicit_mixed_endpoint_authority_does_not_invent_one_default(a,delta,beyond):
    from bonus_agent.endpoint_policy import verified_explicit_native_endpoints
    from bonus_agent.adaptive_questions import already_explicit_endpoint_question,verified_question_evidence
    b=a+delta;c=b+beyond
    rows=[['达成率',f'<{a}% (含)',f'{a}–{b}% (含)',f'{b}-{c}% ',f'{c}% (含)+'],['等级系数','0.7','0.8','0.9','1.1']]
    cat=Catalog([]);cat.tables['T9']=ParameterTable('T9','actual.pptx',6,1,'分档系数',rows)
    proof=verified_explicit_native_endpoints(cat)
    assert set(proof)=={'T9'}
    actual=proof['T9']['forms'][0]['actual_shared_boundaries']
    assert [D(x['bound']) for x in actual]==[D(a)/100,D(b)/100,D(c)/100]
    assert [x['belongs_to'] for x in actual]==['lower_band','lower_band','upper_band']
    assert not proof['T9']['new_default_inferred']
    q={'decision_type':'policy','text':'第6页表T9的相邻端点，统一按什么规则取档？'}
    claim={'id':'T9R1','quote':' | '.join(rows[0])}
    e=verified_question_evidence(cat,claim)
    assert e and e[0]['kind']=='physical_row' and already_explicit_endpoint_question(cat,q,e,'202703',verified_policies=proof)
    assert not already_explicit_endpoint_question(cat,q,e,'202703',verified_policies={})
    assert not already_explicit_endpoint_question(cat,q,e+[{'file':'another.md / 第1行','quote':'另一条边界规则','ok':True}],'202703')
    assert not already_explicit_endpoint_question(cat,{**q,'text':q['text']+' 是否封顶？'},e,'202703')
    assert not verified_question_evidence(cat,{**claim,'quote':claim['quote']+'不存在的原文'})
    assert not verified_question_evidence(cat,{**claim,'id':'T9R99'})
    # Missing actual marks or contradictory marks/gaps cannot be resolved
    # through a convenient label or uniformly selecting one side.
    for col,newlabel in ((2,f'{a}-{b}%'),(2,f'{a}%(含)-{b}%(含)'),(3,f'{b+1}-{c}%'),(4,f'{c}%以上')):
        original=cat.tables['T9'].rows[0][col];cat.tables['T9'].rows[0][col]=newlabel
        assert not verified_explicit_native_endpoints(cat)
        assert not already_explicit_endpoint_question(cat,q,e,'202703')
        cat.tables['T9'].rows[0][col]=original


@pytest.mark.parametrize('phrase',['正好为','刚好是','恰好','等于'])
@pytest.mark.parametrize('direction',['左开右闭','左闭右开'])
def test_question_comparing_two_literal_rates_needs_one_real_shared_edge(phrase,direction):
    cat=Catalog([])
    t=cat.tables['T6']=ParameterTable('T6','matrix.pptx',8,2,'申请奖励',
        [['合同金额阶梯','一组','二组'],['75万以上','8%','6%'],['25-75万','7%','3%'],['25万以下','4%','2%']])
    cat.blocks['period']={'file':'本期.md','where':'1','text':'仅适用于核算期间 2027-03。'}
    cat.blocks['statement']={'file':'本期.md','where':'2','text':f'本批阶梯表中未注明的相邻合同金额档位为{direction}。'}
    text=f'合同金额{phrase}75万元时，应按“75万以上”档的8%还是“25-75万”档的7%计算奖励？'
    evidence=[{'file':t.file+' / '+t.location(2,1),'quote':'75万以上 | 8% | 6%','ok':True,'kind':'original_quote'}]
    def result(prompt,period='202703',ev=evidence):
        return already_confirmed_endpoint_question(cat,{'decision_type':'policy','text':prompt},ev,period)
    proof=result(text)
    assert proof and proof['direction'].startswith(direction) and proof['source_only_not_user_answer']
    assert not result(text,period='202704')
    for bad in (text.replace('75万元','750元'),text.replace('7%','3%'),text.replace('8%','9%'),
                text.replace('合同金额','回款金额'),text.replace('25-75万','25万以下'),
                text+'还需要确认是否封顶？',text+'是否换算汇率？',text+'是否累进？'):
        assert not result(bad)
    assert not result(text,ev=[{**evidence[0],'quote':'75万以上 | 9%'}])
    assert not result(text,ev=evidence+[{'ok':True,'file':'其他制度 / 第7行','quote':'按旧合同'}])
    del cat.blocks['statement']
    assert not result(text)


def test_native_explicit_boundary_can_verify_actual_quoted_row_in_vertical_table():
    from bonus_agent.endpoint_policy import verified_explicit_native_endpoints
    from bonus_agent.adaptive_questions import already_explicit_endpoint_question,verified_question_evidence
    cat=Catalog([]);cat.tables['T2']=ParameterTable('T2','actual.pptx',2,1,'实际计奖金额',[['金额（元）','费率'],
        ['<=320元','5%'],['320-900元(不含)','8%'],['>=900元','10%']])
    proof=verified_explicit_native_endpoints(cat)
    assert [x['belongs_to'] for x in proof['T2']['forms'][0]['actual_shared_boundaries']]==['lower_band','upper_band']
    q={'decision_type':'policy','text':'第2页表T2端点恰好等于320时，应归入哪一档？'}
    e=verified_question_evidence(cat,{'id':'T2R2','quote':'<=320元 | 5%'})
    assert already_explicit_endpoint_question(cat,q,e,'202704')


@settings(max_examples=70,deadline=None)
@given(st.integers(1,100000),st.integers(1,30),st.integers(1,30),st.booleans())
def test_shared_endpoint_default_is_rate_semantics_not_a_change_to_progressive_amount(bound,r1,r2,left_closed):
    intervals=[Interval('first',None,D(bound)),Interval('second',D(bound),None)]
    includes=resolve_inclusions(intervals,[True,True],default_shared=left_closed,continuous_amount=True)
    assert includes==[True,left_closed]
    first,second=D(r1)/100,D(r2)/100
    s=[(D(0),first,True),(D(bound),second,includes[1])];other=[s[0],(D(bound),second,not includes[1])]
    assert bracket(D(bound),s)[1]==(second if left_closed else first)
    assert tier_amount(D(bound),s,'progressive','signed')==tier_amount(D(bound),other,'progressive','signed')==D(bound)*first
    explicit=[Interval('first',None,D(bound),include_upper=True),Interval('second',D(bound),None)]
    assert resolve_inclusions(explicit,[True,True],default_shared=True,continuous_amount=True)[1] is False


def test_native_schedule_covers_confirmed_endpoint_scope_and_linked_rules_without_extra_metrics():
    cat=Catalog([]);cat.tables['T1']=ParameterTable('T1','fictional.pptx',1,1,'节约金额奖励表',[
        ['节约金额阶梯','奖金率'],['100元以下','5%'],['100-300元','8%'],['300元以上','10%']])
    cat.tables['T2']=ParameterTable('T2','fictional.pptx',2,1,'其他金额奖励表',[
        ['其他金额阶梯','奖金率'],['100元以下','4%'],['100元以上','7%']])
    units={};rules={}
    def put(uid,quote,table=None,rid=None,row=None):
        units.setdefault(uid,{'table':table,'row':row} if table else {})
        rules[rid or uid+':1']={'unit':uid,'quote':quote,'meaning':quote,'phase':'project_policy','kind':'policy'}
    put('T1R2','5%',table='T1',row=2);put('T2R2','4%',table='T2',row=2)
    put('A','金额采用超额累进，负基数照算')
    put('B','对本批制度阶梯表中未注明比较符号的相邻节约金额档位，区间为左开右闭：等于上界归本档。')
    put('B','原文已经明确比较符号或边界的，以该条原文为准。',rid='B:2')
    put('B','这里仅确认含糊的档位端点，不改变分段累进计算规则。',rid='B:3')
    c=AdaptiveCompiler(cat,'2027-01',lambda *args,**kw:pytest.fail('明确来源不需要再次调用模型'),lambda *args:None,{})
    f,covered=c._compile_native_schedules('project_policy',rules,units)
    a=f['schedules']['interval_T1_c2'];b=f['schedules']['interval_T2_c2']
    assert a['includes']==[True,False,False] and b['includes']==[True,True]
    assert {'B:1','B:2','B:3'}<=covered and {'B:1','B:2','B:3'}<=set(a['rules'])
    assert not {'B:1','B:2','B:3'}&set(b['rules']) and not f['metrics'] and not f['checks']
    verify_endpoint_usage(rules,units,native_interval_layouts(cat),f['schedules'],owner='project_policy')
    damaged=deepcopy(f['schedules']);damaged['interval_T1_c2']['includes'][1]=True
    with pytest.raises(ProgramError):verify_endpoint_usage(rules,units,native_interval_layouts(cat),damaged,owner='project_policy')
    assert not declared_endpoint_policy('例如未明确的相邻节约金额档位左开右闭')


@settings(max_examples=35,deadline=None)
@given(st.integers(1,10000),st.booleans(),st.sampled_from(['节约金额','合同金额','销售额','贡献金额']))
def test_cross_node_endpoint_question_is_resolved_only_by_actual_current_source_and_physical_axis(bound,left_closed,axis):
    cat=Catalog([])
    for no in (1,2):
        cat.tables[f'T{no}']=ParameterTable(f'T{no}','policy.pptx',no,1,'实际奖励阶梯',[
            [axis+'阶梯（元）','奖金率'],[f'{bound}元以下','5%'],[f'{bound}元以上','8%']])
    direction='左闭右开' if left_closed else '左开右闭'
    cat.blocks['scope']={'file':'confirmed.md','where':'第1行','text':'仅适用于核算期间 2027-03。'}
    cat.blocks['P']={'file':'confirmed.md','where':'第2行','text':f'对本批制度阶梯表中未注明比较符号的相邻{axis}档位，区间为{direction}。'}
    question={'decision_type':'policy','text':f'第1页表T1和第2页表T2的阶梯档位共用{bound}元边界值，边界值应归入哪一档？'}
    t=cat.tables['T1'];evidence=[{'file':t.file+' / '+t.location(2,1),'quote':f'{bound}元以下 | 5%','ok':True,'kind':'original_quote'}]
    proof=already_confirmed_endpoint_question(cat,question,evidence,'202703')
    assert proof and set(proof['tables'])=={'T1','T2'} and proof['direction'].startswith(direction)
    assert proof['source_only_not_user_answer'] and all(f['default_shared']==left_closed for p in proof['tables'].values() for f in p['forms'])
    assert not already_confirmed_endpoint_question(cat,question,evidence,'202704')
    assert not already_confirmed_endpoint_question(cat,question,[{**evidence[0],'quote':'非实际表行'}],'202703')
    assert not already_confirmed_endpoint_question(cat,{**question,'text':question['text']+'计算方法是超额累进还是全额计算？'},evidence,'202703')
    cat.tables['T2'].rows[0][0]='不同指标阶梯'
    assert not already_confirmed_endpoint_question(cat,question,evidence,'202703')
    cat.tables['T2'].rows[0][0]=axis+'阶梯（元）'
    cat.blocks['conflict']={'file':'another.md','where':'第9行','text':f'对本批制度阶梯表中未注明比较符号的相邻{axis}档位，区间为'+('左开右闭' if left_closed else '左闭右开')+'。'}
    assert not already_confirmed_endpoint_question(cat,question,evidence,'202703')


@settings(max_examples=40,deadline=None)
@given(bounds=st.lists(st.integers(10,400),min_size=2,max_size=5,unique=True).map(sorted),upper=st.lists(st.booleans(),min_size=5,max_size=5))
def test_native_explicit_endpoints_own_current_lower_not_previous_upper(bounds,upper):
    from decimal import Decimal
    from types import SimpleNamespace
    from bonus_agent.adaptive_interval_evidence import native_boundary_evidence,verify_native_boundary_execution
    from bonus_core.engine.commission import bracket
    labels=[f'<{bounds[0]}%'+(' (含)' if upper[0] else '')]
    for i in range(1,len(bounds)):
        labels.append(f'{bounds[i-1]}-{bounds[i]}% '+('(含)' if upper[i] else '(不含)'))
    labels.append(f'{bounds[-1]}%+')
    form={'labels':labels,'rates':[str(i+1) for i in range(len(labels))]}
    proof=native_boundary_evidence(form,'percent')
    assert proof and proof['all_lower_flags_determined']
    assert proof['fixed_lower_inclusions']==[True,*[not x for x in upper[:len(bounds)]]]
    steps=tuple((x,Decimal(i+1),flag) for i,(x,flag) in enumerate(zip([Decimal(0),*[Decimal(b)/100 for b in bounds]],proof['fixed_lower_inclusions'])))
    verify_native_boundary_execution(SimpleNamespace(steps=steps),proof,owner='coefficient_policy',schedule_id='actual')
    for i,b in enumerate(bounds):
        x=Decimal(b)/100;expected=i if upper[i] else i+1
        assert bracket(x,steps)==steps[expected]
        assert proof['exact_boundary_probes'][i]['selected_original_label']==labels[expected]


def test_native_ambiguous_shared_endpoints_remain_editable_unless_actual_authority():
    from bonus_agent.adaptive_interval_evidence import native_boundary_evidence
    form={'labels':['100%以下','100-200%','200%以上'],'rates':['0.7','0.8','0.9']}
    raw=native_boundary_evidence(form,'percent');assert raw['fixed_lower_inclusions']==[True,None,None]
    assert not raw['all_lower_flags_determined'] and not raw['exact_boundary_probes']
    current=native_boundary_evidence(form,'percent',endpoint={'default_shared':False,'rules':['actual_authority']})
    assert current['fixed_lower_inclusions']==[True,False,False] and current['actual_endpoint_rule_ids']==['actual_authority']
    not_overridden=native_boundary_evidence({'labels':['<100%','100-200% (含)','200%+'],'rates':['0.7','0.8','0.9']},'percent',
        endpoint={'default_shared':True,'rules':['actual_authority']})
    assert not_overridden['fixed_lower_inclusions']==[True,True,False]


@settings(max_examples=24,deadline=None)
@given(st.integers(1,100000),st.integers(1,20),st.integers(21,40))
def test_progressive_question_deferred_only_for_actual_continuous_money(bound,r1,r2):
    from bonus_agent.endpoint_policy import verified_progressive_amount_endpoints
    from bonus_agent.adaptive_questions import deferred_progressive_endpoint_question
    cat=Catalog([]);cat.blocks['R1']={'file':'method.md','where':'第1行','text':'阶梯提成 | 按区域对应超额累进阶梯比例计算'}
    cat.blocks['scope']={'file':'method.md','where':'第2行','text':'仅适用于核算期间 2027-03。'}
    cat.tables['T1']=t=ParameterTable('T1','policy.pptx',3,1,'区域销售提成',[['销售额阶梯（元）','新项目'],[f'{bound}元以下',f'{r1}%'],[f'{bound}元以上',f'{r2}%']])
    cat.tables['T2']=ParameterTable('T2','policy.pptx',4,1,'销售提成调整系数',[['达成率','系数'],['100%以下','0.5'],['100%以上','1.2']])
    q={'decision_type':'policy','text':f'第3页T1销售额阶梯端点{bound}元恰好相等时，归入哪一档？'}
    evidence=[{'file':t.location(2,1),'quote':f'{bound}元以下','ok':True,'kind':'physical_cell'}]
    facts=verified_progressive_amount_endpoints(cat,'202703');assert set(facts)=={'T1'}
    proof=deferred_progressive_endpoint_question(cat,q,evidence,'202703');assert proof and proof['endpoint_policy_confirmed'] is False
    probe=facts['T1']['forms'][0]['actual_shared_boundary_probes'][0]
    assert D(probe['exact_shared_amount'])==bound and D(probe['amount_under_both_assignments'])==D(bound)*D(r1)/100
    assert not deferred_progressive_endpoint_question(cat,q,evidence,'202704')
    assert not deferred_progressive_endpoint_question(cat,{**q,'text':q['text']+' 同时按T2确定？'},evidence,'202703')
    assert not deferred_progressive_endpoint_question(cat,{**q,'text':q['text']+' 需要输出整档费率'},evidence,'202703')
    assert not deferred_progressive_endpoint_question(cat,{**q,'text':q['text']+' 计算方法是超额累进还是全额计算？'},evidence,'202703')
    assert not deferred_progressive_endpoint_question(cat,q,[{**evidence[0],'quote':'不存在的档位'}],'202703')
    cat.blocks['conflict']={'file':'another.md','where':'第4行','text':'阶梯提成按整档费率全额计算'}
    assert not verified_progressive_amount_endpoints(cat,'202703')
    del cat.blocks['conflict']
    cat.blocks['policy']={'file':'confirmed.md','where':'第1行','text':'对本批制度阶梯表中未注明比较符号的相邻销售额档位，区间为左闭右开。'}
    assert not deferred_progressive_endpoint_question(cat,q,evidence,'202703')
    assert already_confirmed_endpoint_question(cat,q,evidence,'202703')


def test_ambiguous_progressive_boundary_never_guesses_discrete_rate():
    from bonus_agent.adaptive_sources import read_schedules
    from bonus_core.engine.adaptive import CalculationProgram,Inputs,Context
    cat=Catalog([]);cat.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'实际金额比例',[
        ['金额阶梯（元）','奖金率'],['100元以下','5%'],['100元以上','8%']])
    s={'bound_unit':'raw','rate_unit':'percent','method':'progressive','negative':'signed','below':'first',
       'includes':[True,True],'rules':['method'],'layout':{'table':'T1','orientation':'rows','rows':[2,3],'band_column':1,'rate_column':2}}
    tables,_=read_schedules(cat,{'award':s});assert tables['award'].unresolved_rate_boundaries==(D(100),)
    program=object.__new__(CalculationProgram);program.inputs=Inputs({},schedules=tables)
    def evaluate(value,output,exact=False):return program.eval({'tier':{'schedule':'award','value':value,'output':output}},Context(),exact=exact)
    for exact in (False,True):
        assert evaluate(100,'amount',exact)==5
        with pytest.raises(ProgramError) as err:evaluate(100,'rate',exact)
        assert err.value.details['failure_code']=='progressive_rate_endpoint_needed' and err.value.details['lower_rate']==D('.05') and err.value.details['upper_rate']==D('.08')
        assert evaluate(99,'rate',exact)==(D('.05') if not exact else __import__('fractions').Fraction(1,20))
    # A real bound policy or explicit physical mark resolves the exact rate;
    # whole amount is kept on its own, separately reviewed semantics.
    authorized=deepcopy(s);authorized['includes']=[True,False];authorized['endpoint_policy']={'default_shared':False,'rule_ids':['method']}
    tables,_=read_schedules(cat,{'award':authorized});assert not tables['award'].unresolved_rate_boundaries
    program.inputs=Inputs({},schedules=tables);assert evaluate(100,'rate')==D('.05')
    explicit=deepcopy(s);explicit['includes']=[True,False];cat.tables['T1'].rows[1][0]='<=100元';cat.tables['T1'].rows[2][0]='>100元'
    tables,_=read_schedules(cat,{'award':explicit});assert not tables['award'].unresolved_rate_boundaries
    whole=deepcopy(s);whole['method']='whole';tables,_=read_schedules(cat,{'award':{**whole,'includes':[True,False]}});assert not tables['award'].unresolved_rate_boundaries
