"""Independent, fictional rules/data; no September-specific fields or amounts."""
from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction as F

import pytest
from hypothesis import given, strategies as st, settings, example

from bonus_agent.adaptive_sources import compile_inputs, read_datasets
from bonus_agent.adaptive_rules import (coverage, parse_literal_formula, validate_clause_chunk,
                                        rule_units, validate_source_inventory)
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_core.engine.adaptive import CalculationProgram, Dataset, Inputs, ProgramError, Record, apply_person_program


def op(name,*args): return {'op':name,'args':list(args)}
def ref(name):return {'ref':name}
def fld(name):return {'field':name}
def key(name):return {'key':name}
def param(name):return {'param':name}
def query(dataset,aggregate,value=None,*,match=None,where=None,empty='error',nulls='error',duplicates='error'):
    q={'dataset':dataset,'aggregate':aggregate,'match':match or {},'empty':empty,'nulls':nulls}
    if value is not None:q['value']=value
    if where is not None:q['where']=where
    if aggregate=='unique':q['duplicates']=duplicates
    return {'query':q}


def fixture():
    c=Catalog([])
    c.sheets={
        'S1':Sheet('S1','transactions.csv','transactions',[('Contract','Office','Period','Net'),('0007','N','202701',1000),('0008','S','202701',800)]),
        'S2':Sheet('S2','different.xlsx','ledger',[('January transactions',),('Revenue','Period','Office','Agreement'),(200,'202701','N','0007'),(999,'202612','S','0008')]),
        'S3':Sheet('S3','quality.xlsx','status',[('Agreement','Collection'),('0007','80%'),('0008','50%')]),
        'S4':Sheet('S4','rate.xlsx','rate',[('Scheme','Commission','Reserve'),('Service','10%','20%')]),
        'S5':Sheet('S5','people.xlsx','roster',[('Agreement','Employee ID','Person','Role','Share'),('0007','A001','同名甲','partner','100%'),('0007','B001','同名甲','service','100%'),('0008','A001','同名甲','partner','100%')]),
    }
    fields=lambda types:{k:{'kind':v,'nullable':False} for k,v in types.items()}
    def dataset(label,types,sources,keys=(),duplicates='error'):
        return {'label':label,'fields':fields(types),'sources':sources,'grain':{'kind':'unique' if keys else 'detail','keys':list(keys),'duplicates':duplicates,'rules':[]},'rules':[]}
    def source(sheet,cols,header=1):return {'sheet':sheet,'header_row':header,'columns':cols}
    ds={
        'orders':dataset('交易',{'agreement':'id','office':'text','month':'month','revenue':'money'},[source('S1',{'agreement':'A','office':'B','month':'C','revenue':'D'}),source('S2',{'agreement':'D','office':'C','month':'B','revenue':'A'},2)]),
        'collection':dataset('回款表现',{'agreement':'id','ratio':'ratio'},[source('S3',{'agreement':'A','ratio':'B'})],('agreement',)),
        'staff':dataset('员工分配',{'agreement':'id','employee':'id','name':'text','role':'text','share':'ratio'},[source('S5',{'agreement':'A','employee':'B','name':'C','role':'D','share':'E'})]),
    }
    parameters={k:{'source':{'sheet':'S4','row':2,'column':col},'kind':'ratio','unit':'raw','rules':[]} for k,col in [('commission','B'),('reserve','C')]}
    def metric(label,expr,owner='project_policy'):return {'label':label,'expr':expr,'rules':[],'owner':owner,'type':'number'}
    metrics={
        'sales_net':metric('净销售额',query('$project','sum',fld('revenue'))),
        'collect_factor':metric('回款及时率系数',query('collection','unique',fld('ratio'),match={'agreement':key('agreement')}),'coefficient_policy'),
        'gross':metric('奖金总额',op('mul',ref('sales_net'),param('commission'),ref('collect_factor')),'hold_policy'),
        'reserve':metric('履约暂扣',op('mul',ref('gross'),param('reserve')),'hold_policy'),
        'net':metric('未舍入可分配',op('sub',ref('gross'),ref('reserve')),'hold_policy'),
        'pay':metric('可分配',op('round',ref('net'),2),'hold_policy'),
    }
    plan={'population':{'dataset':'orders','keys':['office','agreement'],'where':op('eq',fld('month'),{'period':'month'}),'rules':[]},
          'metrics':metrics,'funding':{'total':'gross','payable':'net','alloc':'pay','destinations':{'reserve':'履约暂扣'},'labels':{'total':'合计','alloc':'可分配'},'summary_digits':2,'rules':[]}}
    def role(label,rate,role_id):
        return {'label':label,'rate':{'num':rate},'rules':[],'recipients':{'kind':'rows','dataset':'staff','match':{'agreement':key('agreement')},
            'where':op('eq',fld('role'),role_id),'pairs':[{'name':'name','id':'employee','share':'share'}],'missing_share':'error','missing':'pending','duplicates':'error','pending_label':label+'待分配','rules':[]}}
    roster={'roles':{'partner':role('合作伙伴','0.6','partner'),'service':role('售后服务','0.4','service')},'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]}
    return c,ds,parameters,plan,roster


@pytest.mark.parametrize('sign',[1,-1])
def test_rounding_shortcut_changes_real_money_for_two_half_cents(sign):
    from bonus_agent.adaptive_role_matrix import infer_person_rounding
    c,ds,params,plan,roster=fixture()
    rows=c.sheets['S1'].rows
    rows[1]=(*rows[1][:-1],D('1200.16')*sign-200)
    rows[2]=(*rows[2][:-1],D('800.25')*sign)
    for role in roster['roles'].values():role['rate']={'num':'0.5'}
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01')
    basis=p.basis()
    assert basis['pool']==D('108.82')*sign
    for text,total in [('人员奖金每笔四舍五入到两位再汇总，汇总后不再四舍五入。','54.42'),
                       ('员工按编号汇总后四舍五入到两位。','54.41')]:
        roster['rounding']=infer_person_rounding({'r':{'quote':text}})
        assert roster['rounding']
        result=p.settlement(roster,basis)
        assert next(r['amount'] for r in result['people'] if r['id']=='A001')==D(total)*sign
        assert result['allocated']+result['pending']+result['residual']==basis['pool']


def test_different_keys_sources_indicator_roles_and_same_name_identities():
    c,ds,params,plan,roster=fixture()
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01')
    b=p.basis();s=p.settlement(roster,b)
    assert len(b['projects'])==2 and b['key_fields']==['office','agreement']
    project1=next(v for v in b['projects'].values() if v['key_values']['agreement']=='0007')
    assert project1['metrics']['sales_net']==1200 and project1['total']==D(96) and project1['alloc']==D('76.8')
    assert b['pool']==D('108.8')
    people={(r['destination'],r['id']):r['amount'] for r in s['people']}
    assert people=={('person','A001'):D('65.28'),('person','B001'):D('30.72'),('pending','售后服务待分配'):D('12.80')}
    assert s['residual']==0 and s['allocated']+s['pending']==b['pool']


def test_explicit_iso_date_literal_query_includes_boundaries_refunds_and_zero_without_text_coercion():
    from bonus_agent.adaptive_export import excel_expr
    c,ds,params,plan,_=fixture()
    c.sheets['S6']=Sheet('S6','payments.xlsx','payments',[('Contract','Date','Amount'),
        ('0007','2027-01-01',100),('0007','2027-01-31',-20),('0007','2026-12-31',300),('0007','2027-02-01',400)])
    ds['payments']={'label':'付款','fields':{k:{'kind':v,'nullable':False} for k,v in {'agreement':'id','date':'date','amount':'money'}.items()},
        'sources':[{'sheet':'S6','header_row':1,'columns':{'agreement':'A','date':'B','amount':'C'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    start=op('date','2027-01-01');end=op('date','2027-01-31')
    plan['metrics']['window']={'label':'时间区间付款净额','expr':query('payments','sum',fld('amount'),match={'agreement':key('agreement')},
        where=op('and',op('ge',fld('date'),start),op('le',fld('date'),end)),empty='zero'),'type':'number','owner':'project_policy','rules':[]}
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01');b=p.basis()
    assert {r['key_values']['agreement']:r['metrics']['window'] for r in b['projects'].values()}=={'0007':D(80),'0008':D(0)}
    assert excel_expr(start,{},{},{},{},'2027-01')=='DATE(2027,1,1)'
    for bad in ('2027-01','2027-02-30',202701,'001',{'field':'date'}):
        invalid=deepcopy(plan);invalid['metrics']['window']['expr']['query']['where']['args'][0]['args'][1]=op('date',bad)
        with pytest.raises(ProgramError,match='日期常量'):CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),invalid,'2027-01')


def test_direct_roster_without_pending_needs_no_label_and_no_extra_rounding():
    from bonus_core.engine.adaptive import personal_program_inputs
    c,ds,params,plan,_=fixture();p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01');b=p.basis()
    roster={'roles':{'direct':{'label':'直接归属','rate':1,'rules':[],'recipients':{'kind':'rows','dataset':'collection','match':{'agreement':key('agreement')},'pairs':[{'name':'agreement','id':'agreement'}],
                  'missing_share':'single','default_share':1,'missing':'error','duplicates':'error','rules':[]}}},'rounding':{'when':'none','rules':[]},'rules':[]}
    s=p.settlement(roster,b);assert len(s['people'])==2 and s['pending']==0 and s['allocated']==b['pool'] and s['rounding']['digits']==2
    assert all(r.get('name_is_identity') for r in s['rows'])
    q=deepcopy(roster);q['roles']['direct']['recipients']['missing']='pending'
    with pytest.raises(ProgramError,match='待分配.*名称'):p.validate_roster(q)
    record={'project':'X','role_id':'direct','person_id':'0001','name':'0001','raw':D('1.005'),'destination':'person'}
    for when,expected in [('none',D('1.005')),('after_sum',D('1.005')),('per_record',D('1.01'))]:
        inputs=personal_program_inputs(p.inputs,{'rows':[record],'rounding':{'when':when,'digits':2}})
        assert inputs.datasets['approved_contributions'].rows[0].values['rounded_record']==expected


def test_unambiguous_model_expression_aliases_preserve_financial_semantics():
    c,ds,params,plan,_=fixture()
    clean=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),deepcopy(plan),'2027-01').basis()
    candidate=deepcopy(plan)
    candidate['population']['where']=op('and',op('eq',fld('month'),{'value':'202701'}),op('in_period',fld('month'),{'period':'month'}))
    candidate['metrics']['pay']['expr']=op('round',ref('net'),{'value':2})
    out=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),candidate,'2027-01').basis()
    assert out['pool']==clean['pool'] and out['funding']==clean['funding']
    assert {k:v['metrics'] for k,v in out['projects'].items()}=={k:v['metrics'] for k,v in clean['projects'].items()}
    # A month alias must not change the meaning of an actual quarterly period.
    with pytest.raises(ProgramError,match='参数数量|期间'):
        CalculationProgram(compile_inputs(c,ds,params,{},period='2027Q1'),candidate,'2027Q1')


@settings(max_examples=45,deadline=None)
@given(st.one_of(st.none(),st.booleans(),st.integers(-30,30),st.text(max_size=8)),
       st.lists(st.one_of(st.none(),st.booleans(),st.integers(-30,30),st.text(max_size=8)),max_size=10))
def test_nested_membership_list_is_a_semantic_alias_not_an_untyped_expression(value,members):
    from bonus_core.engine.adaptive import canonical_expression,Context
    c,ds,params,plan,_=fixture()
    program=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01')
    expr=canonical_expression(op('in',value,members),'2027-01')
    assert program.eval(expr,Context())==any(type(value)==type(x) and value==x for x in members)
    assert canonical_expression(expr,'2027-01')==expr


def test_calendar_month_type_is_full_year_month_not_month_ordinal():
    c,ds,params,plan,_=fixture()
    plan['metrics']['launch_month']={'label':'日期对应实际年月','expr':op('month','2025-11-09'),'type':'month','rules':[]}
    plan['metrics']['age']={'label':'实际经过月数','expr':op('months_between',ref('launch_month'),'202701'),'type':'number','rules':[]}
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01')
    for data in p.basis()['projects'].values():
        assert data['metrics']['launch_month']=='202511' and data['metrics']['age']==14
    from bonus_agent.adaptive_export import excel_expr
    display=excel_expr(op('months_between',ref('launch_month'),key('month')),
                       {('ref','launch_month'):'A2',('key','month'):'B2'},{},{},{},'2027-01')
    assert 'DATE(VALUE(LEFT(A2,4)),VALUE(RIGHT(A2,2)),1)' in display
    assert 'DATE(VALUE(LEFT(B2,4)),VALUE(RIGHT(B2,2)),1)' in display


def test_elapsed_month_source_direction_rejects_reversed_project_date_even_if_arithmetic_runs():
    from bonus_agent.adaptive_compiler import validate_elapsed_month_direction
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','orders.xlsx','Orders',[('月份','合同号'),('202701','A')],{})
    c.sheets['S2']=Sheet('S2','start.xlsx','Start',[('合同号','首次交付日期'),('A','2025-11-09')],{})
    scope={'population':{'dataset':'orders','keys':['month','contract']},'datasets':{
        'orders':{'fields':{'month':{'kind':'month'},'contract':{'kind':'id'}},'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','contract':'B'}}]}}}
    datasets={**scope['datasets'],'launch':{'fields':{'contract':{'kind':'id'},'started':{'kind':'date'}},'sources':[{'sheet':'S2','header_row':1,'columns':{'contract':'A','started':'B'}}]}}
    available={'start':{'label':'实际首交','expr':query('launch','unique',fld('started'),match={'contract':key('contract')})}}
    rules={'R1:1':{'quote':'合同月份与首次交付日期的月份进行比较，相差月数大于12个月为老合同，否则为新合同。','phase':'project_policy'}}
    metrics={'age':{'label':'合同月份差','expr':op('months_between',key('month'),ref('start')),'rules':['R1:1']}}
    with pytest.raises(ProgramError,match='起始日期在前'):
        validate_elapsed_month_direction(c,scope,datasets,metrics,available,rules,owner='project_policy')
    metrics['age']['expr']=op('months_between',ref('start'),key('month'))
    validate_elapsed_month_direction(c,scope,datasets,metrics,available,rules,owner='project_policy')


@given(threshold=st.integers(min_value=0,max_value=180),
       comparison=st.sampled_from([('大于','gt'),('大于等于','ge'),('小于','lt'),('不大于','le')]),
       prefix=st.sampled_from(['','期限类型 | ','类别定义：','2. 类别定义：']))
@settings(max_examples=44)
def test_month_category_parser_preserves_actual_threshold_and_comparator(threshold,comparison,prefix):
    from bonus_agent.adaptive_compiler import _elapsed_category_clause
    symbol,opname=comparison
    raw=f'{prefix}合同月份与首次交付日期的月份比较，相差月数{symbol}{threshold}个月，判定为长期合同，否则为普通合同。'
    p=_elapsed_category_clause(raw)
    assert p and p['limit']==threshold and p['op']==opname
    assert p['start']=='首次交付日期' and p['yes']=='长期合同' and p['no']=='普通合同'


def test_source_elapsed_categories_keep_full_identity_signed_age_and_explicit_endpoint():
    from bonus_agent.adaptive_compiler import literal_elapsed_categories,_compile_prefix,_empty_fragment
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','orders.xlsx','Orders',[('月份','合同号','销售额'),
        ('202701','X',100),('202702','X',200),('202702','Y',300)])
    c.sheets['S2']=Sheet('S2','dates.xlsx','Launch',[('统计月份','合同号','首次交付日期'),
        ('202701','X','2027-02-10'),('202702','X','2026-02-28'),('202702','Y','2026-01-01')])
    def fields(**kinds):return {k:{'kind':v,'nullable':False} for k,v in kinds.items()}
    sales={'label':'合同交易','fields':fields(month='month',contract='id',amount='money'),
        'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','contract':'B','amount':'C'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    dates={'label':'合同首交','fields':fields(stat_month='month',agreement='id',start='date'),
        'sources':[{'sheet':'S2','header_row':1,'columns':{'stat_month':'A','agreement':'B','start':'C'}}],
        'grain':{'kind':'unique','keys':['stat_month','agreement'],'duplicates':'error','rules':[]},'rules':[]}
    ds={'orders':sales,'start_dates':dates}
    scope={'datasets':{'orders':sales},'population':{'dataset':'orders','keys':['month','contract'],'where':True,'rules':[]}}
    q='合同月份与首次交付日期的月份对比，相差月数大于12个月，判定为老合同，否则为新合同'
    rules={'R1':{'quote':'期限分类 | '+q,'phase':'project_policy'},
        'R2':{'quote':'类别：'+q+'。','phase':'project_policy'},
        'R3':{'quote':'首次交付后(12个月)的新合同会转为老合同','phase':'project_policy'}}
    metrics,covered=literal_elapsed_categories(c,scope,ds,rules,{})
    assert covered=={'R1','R2','R3'}
    start,age,category=[next(k for k in metrics if k.startswith('source_elapsed_'+kind+':')) for kind in ('start','months','category')]
    assert metrics[start]['expr']['query']['match']=={'stat_month':key('month'),'agreement':key('contract')}
    assert metrics[start]['expr']['query']['aggregate']=='unique'
    f=_empty_fragment();f['metrics']=metrics
    p=_compile_prefix(c,ds,scope['population'],f,'2027-01~2027-02')
    actual={(r['key_values']['month'],r['key_values']['contract']):(r['metrics'][age],r['metrics'][category]) for r in p.basis()['projects'].values()}
    assert actual=={('202701','X'):(D(-1),'新合同'),('202702','X'):(D(12),'新合同'),('202702','Y'):(D(13),'老合同')}
    ambiguous=deepcopy(ds);ambiguous['other_start']=deepcopy(dates)
    assert literal_elapsed_categories(c,scope,ambiguous,rules,{})==({},set())
    conflict=deepcopy(rules);conflict['R2']['quote']=q.replace('12个月','10个月')
    assert literal_elapsed_categories(c,scope,ds,conflict,{})==({},set())
    incomplete=deepcopy(ds);incomplete['start_dates']['grain']['keys']=['agreement']
    assert literal_elapsed_categories(c,scope,incomplete,rules,{})==({},set())


def test_native_elapsed_category_dispatch_must_select_actual_new_old_rate_columns():
    from bonus_agent.adaptive_compiler import verify_progressive_amounts
    from bonus_agent.commission_sources import ParameterTable
    c=Catalog([])
    c.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'合同阶梯',[['销售额','新合同','旧合同'],['100元以下','10%','5%'],['100元以上','20%','10%']])
    metrics={'base':{'expr':100,'rules':[]},'source_elapsed_category:orders:dates:start':{
        'label':'期限类别','expr':op('if',op('gt',key('age'),12),'老合同','新合同'),'rules':['r']}}
    schedules={k:{'method':'progressive','layout':{'table':'T1','orientation':'rows','rows':[2,3],'band_column':1,'rate_column':i},'rules':['r']} for k,i in [('young',2),('old',3)]}
    rules={'r':{'quote':'按类别对应超额累进阶梯比例计算'}}
    metrics['amount']={'expr':{'tier':{'selectors':[key('other')],'cases':[{'values':['新合同'],'schedule':'young'},{'values':['老合同'],'schedule':'old'}],
        'value':ref('base'),'output':'amount'}},'rules':['r']}
    with pytest.raises(ProgramError,match='显式分类阶梯') as failure:
        verify_progressive_amounts(metrics,schedules,rules,financial_ids={'amount'},catalog=c)
    assert failure.value.details['dispatch_evidence'][0]['missing_classification_metrics']==['source_elapsed_category:orders:dates:start']
    metrics['amount']['expr']['tier']['selectors']=[ref('source_elapsed_category:orders:dates:start')]
    verify_progressive_amounts(metrics,schedules,rules,financial_ids={'amount'},catalog=c)
    cases=metrics['amount']['expr']['tier']['cases']
    cases[0]['schedule'],cases[1]['schedule']=cases[1]['schedule'],cases[0]['schedule']
    with pytest.raises(ProgramError,match='显式分类阶梯') as failure:
        verify_progressive_amounts(metrics,schedules,rules,financial_ids={'amount'},catalog=c)
    assert len(failure.value.details['dispatch_evidence'][0]['incorrect_physical_rate_columns'])==2


def test_same_page_age_rate_note_is_reviewed_with_actual_table_selection():
    from bonus_agent.adaptive_compiler import progressive_binding_families
    note='按新项目的奖励标准执行（新客户标准亦按首次交付12月为界限）'
    rules={'base':{'unit':'U1','quote':'按区域对应超额累进阶梯比例计算'},
           'note':{'unit':'U2','quote':note},
           'unrelated':{'unit':'U3','quote':note}}
    units={'U1':{'text':'阶梯金额 | 按区域对应超额累进阶梯比例计算'},
           'U2':{'file':'rules.pptx','where':'第3页','text':note},
           'U3':{'file':'rules.pptx','where':'第6页','text':note},
           'Trow':{'file':'rules.pptx','where':'rules.pptx/P3.T1.R2.C1','table':'T7','text':'100以下 | 1%'}}
    schedules={'rate':{'method':'progressive','rules':['base'],'layout':{'table':'T7'}}}
    assert [r['rules'] for r in progressive_binding_families(rules,units,schedules)]==[['base','note']]


def test_real_progressive_family_replans_split_category_and_amount_then_binds_physical_axes():
    from bonus_agent.adaptive_compiler import (progressive_binding_families,regroup_progressive_outline,
        native_progressive_contract,build_native_progressive_fragment,native_interval_layouts,
        _compile_prefix,_empty_fragment,_merge_fragment,verify_progressive_amounts)
    from bonus_agent.commission_sources import ParameterTable
    c,ds,_,plan,_=fixture()
    c.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'北部阶梯',
        [['销售额','新合同','旧合同'],['100元以下','10%','5%'],['100元以上','20%','10%']])
    c.tables['T2']=ParameterTable('T2','policy.pptx',2,1,'南部阶梯',
        [['销售额','新合同','旧合同'],['100元以下','8%','4%'],['100元以上','16%','8%']])
    rules={
        'r1':{'unit':'a','quote':'按部门对应超额累进阶梯比例计算','phase':'project_policy'},
        'r2':{'unit':'b','quote':'阶梯奖励按合同的计算基数算','phase':'project_policy'},
        'r3':{'unit':'c','quote':'北部的阶梯奖励率使用北部表','phase':'project_policy'},
        'r4':{'unit':'d','quote':'实际金额按合同汇总','phase':'project_policy'},
        'r5':{'unit':'e','quote':'欠款标记独立核对','phase':'project_policy'}}
    units={r['unit']:{'text':r['quote']} for r in rules.values()}
    units['a']['text']='阶梯奖励 | '+rules['r1']['quote']
    available=_empty_fragment()
    for tid,table in native_interval_layouts(c).items():
        for form in table['forms']:
            available['schedules'][form['id']]={'layout':form['layout'],'method':'progressive','negative':'signed','below':'first','bound_unit':'raw','rate_unit':'percent','includes':[True,True],'rules':['r1']}
    category='source_category:orders:office';age='source_elapsed_category:orders:date:launch'
    available['metrics']={'base':{'label':'合同计算基数','type':'number','rules':['r4'],'owner':'project_policy','expr':query('$project','sum',fld('revenue'))},
        category:{'label':'部门（原文归类）','type':'text','rules':['r3'],'owner':'project_policy','expr':key('office')},
        age:{'label':'原文月龄类别','type':'text','rules':['r3'],'owner':'project_policy','expr':op('if',op('eq',key('office'),'N'),'新合同','老合同')}}
    outline={'groups':[{'id':'base','purpose':'先基数','rules':['r4'],'metrics':{'base':'合同计算基数'}},
        {'id':'category','purpose':'错误地仅允许类别','rules':['r1','r3'],'metrics':{'category_only':'类别字符串'}},
        {'id':'amount','purpose':'实际金额','rules':['r2'],'metrics':{'another_amount':'阶梯金额'}},
        {'id':'other','purpose':'独立欠款标记','rules':['r5'],'metrics':{'other':'欠款标记'}}]}
    families=progressive_binding_families(rules,units,available['schedules'])
    assert [f['rules'] for f in families]==[['r1','r2','r3']]
    repaired,bindings,changes=regroup_progressive_outline(outline,families)
    assert len(repaired['groups'])==3 and repaired['groups'][0]==outline['groups'][0] and repaired['groups'][-1]==outline['groups'][-1]
    group=repaired['groups'][1];family=bindings[group['id']]
    assert group['metrics']=={} and set(group['rules'])=={'r1','r2','r3'} and changes[0]['old_groups']==['category','amount']
    proof=native_progressive_contract(c,family,available,rules)
    assert proof['mode']=='table_age' and proof['age_metric']==age and proof['required_base']=='base'
    domains={category:[{'value':'N'},{'value':'S'}],age:[{'value':'新合同'},{'value':'老合同'}]}
    binding={'base_metric':'base','selectors':[category],'cases':[{'values':['N'],'table':'T1'},{'values':['S'],'table':'T2'}]}
    f=build_native_progressive_fragment(family,binding,available,domains,proof,owner='project_policy')
    result=next(iter(f['metrics']))
    assert len(f['metrics'][result]['expr']['tier']['cases'])==4
    combined=deepcopy(available);_merge_fragment(combined,f,'project_policy')
    verify_progressive_amounts(combined['metrics'],combined['schedules'],rules,financial_ids={result},catalog=c)
    p=_compile_prefix(c,ds,plan['population'],combined,'2027-01')
    assert {v['key_values']['office']:v['metrics'][result] for v in p.basis()['projects'].values()}=={'N':D(230),'S':D(60)}
    for invalid in ({**binding,'cases':binding['cases'][:1]},
                    {**binding,'cases':binding['cases']+[binding['cases'][0]]},
                    {**binding,'base_metric':'raw_sales_guess'}):
        with pytest.raises(ProgramError):build_native_progressive_fragment(family,invalid,available,domains,proof,owner='project_policy')
    # Exercise the actual formal compilation path, including automatic
    # replan and independently-reviewed-binding receipt creation.
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.recovery import fingerprint
    for rid,r in rules.items():
        r.update(meaning=r['quote'],kind='policy',operation='calculation',source={'file':'policy.md','where':rid})
        units[r['unit']].update(file='policy.md',where=rid)
    phase={k:v for k,v in rules.items() if k in family['rules']}
    state={'specs':{},'receipts':{}};calls=[];events=[]
    def request(name,data,prompt,validate,**kwargs):
        calls.append(name)
        if name.endswith('/outline'):
            v={'groups':deepcopy(outline['groups'][1:3])}
        else:
            assert '/tier_binding/' in name
            assert data['rules']['r1']['quote']==rules['r1']['quote']
            assert data['source_binding_proof']['mode']=='table_age'
            actual=data['actual_combinations']
            assert category in actual['selectors'] and age in actual['selectors']
            assert sum(g['count'] for g in actual['groups'])==len(p.basis()['projects'])
            v=deepcopy(binding)
        validate(v)
        state['specs'][name]=deepcopy(v)
        state['receipts'][name]={'status':'PASS','reviewer':'test-independent','output':fingerprint(v)}
        return v
    comp=AdaptiveCompiler(c,'2027-01',request,lambda *a:events.append(a),state)
    scope={'datasets':{'orders':ds['orders']},'population':plan['population']}
    compiled=comp._compile_phase('project_policy',phase,rules,units,ds,scope,available)
    assert compiled['metrics']==f['metrics']
    # Every unresolved obligation already belongs to the actual source family;
    # no model should be asked to rediscover that grouping before the binding.
    assert len(calls)==1 and '/tier_binding/' in calls[0]
    assert any('outline/replan' in x[0] for x in events)
    assert any(r.get('confidence')=='deterministic_native_progressive_binding' for r in state['receipts'].values())


def test_outline_normalizes_only_proven_completed_dependencies():
    from bonus_agent.adaptive_compiler import validate_metric_outline
    obligations={'a':{'phase':'coefficient_policy','quote':'实际待算系数'},
                 'b':{'phase':'coefficient_policy','quote':'已核验的月均出货'},
                 'c':{'phase':'coefficient_policy','quote':'已绑定的库存费率表'},
                 'd':{'phase':'hold_policy','quote':'暂扣按总额计算'}}
    remaining={'a':obligations['a']}
    def group(gid,rids,metrics):return {'id':gid,'purpose':'实际依赖','rules':rids,'metrics':metrics}
    v={'groups':[group('mixed',['a','b'],{'monthly':'重复月均','new':'真实新系数'}),
                 group('old_tab',['c'],{'duplicated_rate':'旧费率'}),
                 group('read_only',[],{'actual_existing':'只读依赖'})]}
    changes=validate_metric_outline(v,remaining,obligations,owner='coefficient_policy',locked_rules=['b','c'],existing_metrics=['actual_existing'])
    assert len(changes)==3 and v['groups']==[group('mixed',['a'],{})]
    # Removing duplicate advisory work must not remove an actual outstanding
    # source obligation or silently migrate a future financial rule.
    for bad in ('d','not-a-real-rule'):
        candidate={'groups':[group('bad',['a',bad],{'new':'新系数'})]}
        with pytest.raises(ProgramError) as exc:
            validate_metric_outline(candidate,remaining,obligations,owner='coefficient_policy',locked_rules=['b','c','d'])
        assert exc.value.rules==[bad]
        assert exc.value.details['group_id']=='bad' and exc.value.details['remaining_rule_ids']==['a']
        assert bad in exc.value.details['invalid_rule_ids']
    candidate={'groups':[group('only_old',['b'],{'old':'旧指标'})]}
    with pytest.raises(ProgramError) as exc:
        validate_metric_outline(candidate,remaining,obligations,owner='coefficient_policy',locked_rules=['b'])
    assert exc.value.details['missing']==['a']
    with pytest.raises(ProgramError) as exc:
        validate_metric_outline({'groups':[group('invented',[],{'unknown':'新但没有原文依据'}),group('real',['a'],{})]},remaining,obligations,owner='coefficient_policy')
    assert exc.value.details['proposed_metric_ids']==['unknown']


def test_restated_source_clauses_review_existing_formula_without_recompiling_it():
    from bonus_agent.adaptive_compiler import (validate_metric_outline,existing_metric_source_contract,
                                               validate_existing_metric_source_bindings)
    rules={'old':{'phase':'project_policy','quote':'订单奖A=基础额×系数','formula':'基础额*系数'},
           'base':{'phase':'project_policy','quote':'基础额按实际订单汇总'},
           'new':{'phase':'project_policy','quote':'按订单汇总基础额，乘实际系数，得到订单奖A。'},
           'exception':{'phase':'project_policy','quote':'订单奖A另须按特殊身份加发。'}}
    fragment={'metrics':{'base':{'label':'基础额','expr':2,'rules':['base']},
                         'award':{'label':'订单奖A','expr':op('mul',ref('base'),param('rate')),'rules':['old']}},
              'parameters':{'rate':{'source':{'table':'T1','row':2,'column':2},'rules':['old']}},'schedules':{},'checks':[],
              'formula_bindings':{'old':{'target':'award','symbols':{'基础额':ref('base'),'系数':param('rate')}}}}
    plan={'groups':[{'id':'restated','purpose':'复核已有金额','rules':['new','exception'],'metrics':{'award':'订单奖A'}}]}
    validate_metric_outline(plan,{k:rules[k] for k in ('new','exception')},rules,owner='project_policy',existing_metrics=fragment['metrics'])
    group=plan['groups'][0];assert group['metrics']=={} and group['existing_metric_refs']==['award']
    proof=existing_metric_source_contract(group,fragment,rules);assert set(proof['existing_metrics'])=={'award','base'}
    assert set(proof['existing_parameters'])=={'rate'} and proof['root_formulas']=={'award':['old']}
    reply={'bindings':{'new':{'target':'award','subject_quote':'订单奖A','prior_rules':['old','base'],'reason':'同一原始公式和基础额汇总'}},'remaining':{'exception':'尚未实现额外身份加发'}}
    before=deepcopy(fragment);assert validate_existing_metric_source_bindings(reply,group,proof,rules,owner='project_policy')==reply and fragment==before
    for key,value in [('target','nonexistent'),('prior_rules',['base']),('subject_quote','其他奖项')]:
        bad=deepcopy(reply);bad['bindings']['new'][key]=value
        with pytest.raises(ProgramError):validate_existing_metric_source_bindings(bad,group,proof,rules,owner='project_policy')
    incomplete=deepcopy(reply);incomplete['remaining']={}
    with pytest.raises(ProgramError):validate_existing_metric_source_bindings(incomplete,group,proof,rules,owner='project_policy')
    assert existing_metric_source_contract(group,fragment,{**rules,'exception':{**rules['exception'],'formula':'A+10'}}) is None
    # A planner may list the output alongside its actual inputs. Only the
    # maximal formula root is a possible restated result.
    assert existing_metric_source_contract({**group,'existing_metric_refs':['base','award']},fragment,rules)['targets']==['award']


def test_outline_existing_reference_to_planned_output_orders_actual_producer_and_keeps_rule_coverage():
    from bonus_agent.adaptive_compiler import validate_metric_outline
    rules={rid:{'phase':'project_policy','quote':text} for rid,text in [('r1','新金额A'),('r2','核对A'),('old','原有金额B')]}
    plan={'groups':[{'id':'verify','purpose':'核对','rules':['r2'],'metrics':{},'existing_metric_refs':['new_amount']},
                    {'id':'calculate','purpose':'计算','rules':['r1'],'metrics':{'new_amount':'新金额A'}},
                    {'id':'completed','purpose':'已通过','rules':['old'],'metrics':{'old_amount':'原有金额B'}}]}
    changes=validate_metric_outline(plan,{k:rules[k] for k in ('r1','r2')},rules,owner='project_policy',locked_rules=['old'],existing_metrics=['old_amount'],reused_tasks=['adaptive/project_policy/group/completed'])
    assert [g['id'] for g in plan['groups']]==['calculate','verify'] and plan['groups'][1]['depends_on']==['calculate']
    assert any(x.get('actual_forward_refs')=={'new_amount':'calculate'} for x in changes)
    bad=deepcopy(plan);bad['groups'][1]['existing_metric_refs']=['invented_amount']
    with pytest.raises(ProgramError,match='既没有已核验结果'):validate_metric_outline(bad,{k:rules[k] for k in ('r1','r2')},rules,owner='project_policy')


def test_restated_source_with_multiple_actual_outputs_requires_all_and_full_precision_is_structural():
    from bonus_agent.adaptive_compiler import actual_summary_source_groups,existing_metric_source_contract,validate_existing_metric_source_bindings,existing_full_precision_tier_evidence
    rules={'a':{'quote':'按完整精度平均值查表得到系数K。','operation':'adjustment'},
           'b':{'quote':'实际记录逐条汇总计算扣减D。','operation':'calculation'},
           'summary':{'quote':'按完整精度查表得到K，另按真实记录计算扣减D。','operation':'calculation'},
           'precision':{'quote':'判档仍使用完整计算值','operation':'validation'}}
    calc={'metrics':{'avg':{'label':'平均值','type':'number','expr':op('div',95,3),'rules':[]},
                     'k':{'label':'质量系数K：完整精度','type':'number','expr':{'tier':{'schedule':'s','value':ref('avg'),'output':'rate'}},'rules':['a']},
                     'd':{'label':'扣减D=实际明细求和','type':'number','expr':query('events','sum',fld('fee')),'rules':['b']}},
          'parameters':{},'schedules':{'s':{'rules':['a']}},'checks':[],'formula_bindings':{}}
    groups=actual_summary_source_groups({'summary':rules['summary']},calc,rules);group,=groups
    proof=existing_metric_source_contract(group,calc,rules);assert proof['targets']==['d','k']
    k={'target':'k','subject_quote':'K','prior_rules':['a'],'reason':'同一实际完整精度系数查表'};d={'target':'d','subject_quote':'扣减D','prior_rules':['b'],'reason':'实际记录求和'}
    incomplete={'bindings':{'summary':{'components':[k]}},'remaining':{}}
    with pytest.raises(ProgramError,match='多个已计算结果'):validate_existing_metric_source_bindings(incomplete,group,proof,rules,owner='project_policy')
    assert validate_existing_metric_source_bindings({'bindings':{'summary':{'components':[k,d]}},'remaining':{}},group,proof,rules,owner='project_policy')
    assert existing_full_precision_tier_evidence({'precision':rules['precision']},calc,rules)['precision']['metric']=='k'
    calc['metrics']['avg']['expr']=op('round',calc['metrics']['avg']['expr'],2)
    assert existing_full_precision_tier_evidence({'precision':rules['precision']},calc,rules)=={}


def test_binding_duplicate_grain_is_not_a_model_default():
    c,ds,params,plan,_=fixture()
    c.sheets['S3'].rows.append(('0007','80%'))
    with pytest.raises(ProgramError,match='粒度键.*重复') as exc:
        read_datasets(c,ds,period='202701')
    assert exc.value.dataset=='collection' and exc.value.kind=='duplicate'
    assert exc.value.details['first'] and exc.value.details['second']
    ds['collection']['grain']['duplicates']='identical'
    assert len(read_datasets(c,ds,period='202701')[0]['collection'].rows)==2
    c.sheets['S3'].rows[-1]=('0007','81%')
    with pytest.raises(ProgramError,match='粒度键.*重复'):read_datasets(c,ds,period='202701')


def test_omitted_grain_citation_is_empty_metadata_not_a_business_default():
    c,ds,_,_,_=fixture()
    grain=ds['collection']['grain'];grain.pop('rules')
    records,diagnostics=read_datasets(c,ds,period='202701')
    assert len(records['collection'].rows)==2
    assert diagnostics['collection']['grain']['rules']==[]
    # Omitting the metadata cannot invent coverage of a real requirement.
    rule={'R1:1':{'phase':'reference_mapping','quote':'合同键必须唯一','formula':None}}
    with pytest.raises(ProgramError,match='尚未进入'):
        coverage(rule,{'reference_mapping':{'datasets':{'collection':ds['collection']}}},phases=['reference_mapping'],validate_literals=False)
    c.sheets['S3'].rows.append(('0007','81%'))
    with pytest.raises(ProgramError,match='粒度键.*重复'):read_datasets(c,ds,period='202701')


def test_review_cannot_replace_explicitly_present_mixed_source_column_with_absence():
    from bonus_agent.adaptive_sources import preserve_explicit_source_columns
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','transactions.xlsx','Orders',[('编号','原始状态'),('A',0),('B','未结清')],{})
    c._block('rules.md','第2行','本次交易表有「原始状态」列，原始数值与文字均保留。')
    base={'datasets':{'transactions':{'fields':{'status':{'kind':'text','nullable':True}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'status':'B'}}]}}}
    revised=deepcopy(base)
    src=revised['datasets']['transactions']['sources'][0];src['columns'].pop('status')
    src['absent_fields']={'status':{'reason':'混合数字和文本，不作为状态列','rules':[]}}
    with pytest.raises(ProgramError,match='实际存在的原始列'):
        preserve_explicit_source_columns(c,base,revised,owner='scope_mapping')
    # Correcting semantic names is permitted if the actual physical value is
    # still retained, rather than disappearing into a fabricated null.
    revised['datasets']['transactions']['fields']['raw_original']={'kind':'text','nullable':True}
    src['columns']['raw_original']='B'
    preserve_explicit_source_columns(c,base,revised,owner='scope_mapping')


def test_literal_formula_rule_cannot_be_satisfied_by_a_citation_only():
    c,ds,params,plan,_=fixture()
    chunk={'R17':{'file':'policy.md','where':'第1行','text':'奖金总额=净销售额×提成率×回款及时率系数'}}
    proposal={'units':{'R17':{'disposition':'operative','reason':'总额公式','clauses':[{'quote':chunk['R17']['text'],'meaning':'三项乘积','phase':'hold_policy','kind':'formula'}]}}}
    obligations,_=validate_clause_chunk(chunk,proposal);rid='R17:1'
    metrics=plan['metrics'];metrics['gross']['rules']=[rid]
    binding={rid:{'target':'gross','symbols':{'净销售额':ref('sales_net'),'提成率':param('commission'),'回款及时率系数':ref('collect_factor')}}}
    params_read=compile_inputs(c,ds,params,{},period='202701').parameters
    components={'hold_policy':{'metrics':{'gross':metrics['gross']}}}
    assert rid in coverage(obligations,components,phases=['hold_policy'],formula_bindings=binding,metrics=metrics,parameters=params_read)
    metrics['gross']['expr']=op('mul',ref('sales_net'),param('commission'))
    with pytest.raises(ProgramError,match='实际计算树不同'):coverage(obligations,components,phases=['hold_policy'],formula_bindings=binding,metrics=metrics,parameters=params_read)
    binding[rid]['symbols'].pop('回款及时率系数')
    with pytest.raises(ProgramError,match='未绑定符号'):coverage(obligations,components,phases=['hold_policy'],formula_bindings=binding,metrics=metrics,parameters=params_read)


def test_singleton_raw_attributes_and_model_selected_query_operands_are_real_metrics():
    from bonus_agent.adaptive_compiler import source_attributes,bind_formula_atoms,_empty_fragment
    c,ds,params,plan,_=fixture();orders=deepcopy(ds['orders']);orders['sources']=orders['sources'][:1]
    orders['grain']={'kind':'unique','keys':['agreement'],'duplicates':'error','rules':[]}
    scope={'datasets':{'orders':orders},'population':{'dataset':'orders','keys':['agreement'],'where':True,'rules':[]}}
    attrs=source_attributes(scope);raw_id='source:orders:revenue';assert raw_id in attrs
    assert source_attributes({'datasets':{'orders':ds['orders']},'population':scope['population']})=={}
    u={'R1':{'file':'policy','where':'1','text':'计提基数=min(合同额,max(净回款,0))'},
       'R2':{'file':'policy','where':'2','text':'提成金额=计提基数×费率'}}
    ob,_=validate_clause_chunk(u,{'units':{k:{'disposition':'operative','reason':'真实公式','clauses':[{'quote':v['text'],'meaning':'计算','phase':'project_policy','kind':'formula'}]} for k,v in u.items()}})
    read_amount=query('$project','max',fld('revenue'))
    read_rate=query('collection','unique',fld('ratio'),match={'agreement':key('agreement')})
    available={**attrs,'net':{'label':'净回款','expr':ref(raw_id),'rules':[]}}
    fragment=_empty_fragment();fragment['metrics']={'base':{'label':'计提基数','expr':op('min',read_amount,op('max',ref('net'),0)),'rules':['R1:1']},
                                                         'commission':{'label':'提成金额','expr':op('mul',ref('base'),read_rate),'rules':['R2:1']}}
    fragment['formula_bindings']={'R1:1':{'target':'base','symbols':{'合同额':read_amount,'净回款':ref('net'),'0':{'value':0}}},
                                  'R2:1':{'target':'commission','symbols':{'计提基数':ref('base'),'费率':read_rate}}}
    bind_formula_atoms(fragment,available,scope,ob,'project_policy','2027-01')
    assert fragment['formula_bindings']['R1:1']['symbols']=={'合同额':ref(raw_id),'净回款':ref('net')}
    helper=fragment['formula_bindings']['R2:1']['symbols']['费率']['ref'];assert fragment['metrics'][helper]['expr']==read_rate
    metrics={**available,**fragment['metrics']}
    assert len(coverage(ob,{'project_policy':fragment},phases=['project_policy'],formula_bindings=fragment['formula_bindings'],metrics=metrics,keys=['agreement']))==2
    p=CalculationProgram(compile_inputs(c,{'orders':orders,'collection':ds['collection']},{},{},period='202701'),
                         {'population':scope['population'],'metrics':metrics,'funding':{'total':'commission','payable':'commission','alloc':'commission','destinations':{},'labels':{'total':'提成','alloc':'可分配'},'summary_digits':2,'rules':[]}},'2027-01')
    assert p.basis()['pool']==D(1200)


def test_source_coverage_cannot_skip_new_rule_rows():
    c=Catalog([]);c.sheets['S1']=Sheet('S1','novel.xlsx','policy',[('name','value'),('新指标','测试规则'),('结算','测试规则2')])
    inventory={'sheets':{'S1':{'kind':'rule','reason':'制度','rule_ranges':[]}},'unreadable':{}}
    units=rule_units(c,inventory);assert set(units)=={'S1R1','S1R2','S1R3'}
    inventory['sheets']['S1']['rule_ranges']=[[2,2]]
    assert set(rule_units(c,inventory))=={'S1R1','S1R2','S1R3'}
    with pytest.raises(ProgramError,match='逐原文'):validate_clause_chunk(units,{'units':{}})
    with pytest.raises(ProgramError,match='每张真实表'):validate_source_inventory(c,{'sheets':{},'unreadable':{}})


def test_mixed_ledger_side_note_is_addressed_by_actual_cell_not_every_record():
    from bonus_agent.adaptive_rules import source_index, explicit_formulas
    c=Catalog([]);c.sheets['S1']=Sheet('S1','orders.xlsx','orders',[
        ('month','customer','model','price','key','存在未交付的订单，整个订单暂停奖金发放。'),
        (202701,'A1','ABC12+DEF34',120,'202701A1ABC12+DEF34',None),
        (202702,'B8','ABC56+DEF78',150,'202702B8ABC56+DEF78',None)])
    profile=source_index(c)['sheets'][0]
    assert profile['sparse_columns']['F']=={'nonempty_count':1,'cells':[{'cell':'F1','text':'存在未交付的订单，整个订单暂停奖金发放。'}]}
    inv={'sheets':{'S1':{'kind':'mixed','reason':'原始订单及侧栏规则','rule_ranges':[],'rule_cells':['F1']}},'unreadable':{}}
    units=rule_units(c,inv);assert set(units)=={'S1CF1'} and units['S1CF1']['text']==profile['sparse_columns']['F']['cells'][0]['text']
    assert explicit_formulas('202701 | A1 | ABC12+DEF34 | 120 | 202701A1ABC12+DEF34')==[]
    assert explicit_formulas('202701 | A1 | ABC12+DEF34*2 | 未结算，未支付 | 120 | 202701A1ABC12+DEF34*2')==[]
    assert explicit_formulas('净额 | 收入-成本')==['收入-成本']
    assert explicit_formulas('公式 | 1 | 2 | amount2-cost1')==['amount2-cost1']
    assert explicit_formulas('1 | type | 2 | amount2-cost1')==['amount2-cost1']
    inv['sheets']['S1']['rule_cells']=['F2']
    with pytest.raises(ProgramError,match='实际为空'):validate_source_inventory(c,inv)


def test_model_cannot_reclassify_a_record_composite_key_as_formula():
    raw='202701 | A1 | ABC12+DEF34 | 120 | 202701A1ABC12+DEF34'
    u={'S1R2':{'file':'orders.xlsx','where':'orders!2','text':raw}}
    c={'quote':'202701A1ABC12+DEF34','meaning':'实际拼接主键','level':'source','operation':'binding','kind':'formula','formula':'202701A1ABC12+DEF34'}
    ob,_=validate_clause_chunk(u,{'units':{'S1R2':{'disposition':'operative','reason':'实际字段','clauses':[c]}}})
    assert ob['S1R2:1']['formula'] is None


def test_phase_without_actual_business_rules_is_skipped_by_program():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,_empty_fragment
    def prohibited_request(*args,**kwargs):raise AssertionError('empty stage must not call model')
    compiler=AdaptiveCompiler(None,'2027-01',prohibited_request,lambda *a:None,{})
    for phase in ('project_policy','coefficient_policy','hold_policy'):
        assert compiler._compile_phase(phase,{}, {},{}, {},{},_empty_fragment())==_empty_fragment()


def test_explicit_direct_flow_can_bind_unique_terminal_formula_without_inventing_pool():
    from bonus_agent.adaptive_compiler import direct_funding_contract
    rules={'R1':{'phase':'project_policy','quote':'单笔服务奖金=ROUND(服务金额×费率,2)','formula':'ROUND(服务金额*费率,2)'},
           'R2':{'phase':'roster','operation':'assignment','quote':'每笔服务只归属于一名人员，不设奖金池，不进行权重分配。','formula':None}}
    metrics={'base':{'label':'服务金额','expr':100,'owner':'project_policy','type':'number','rules':['R1']},
             'rate':{'label':'费率','expr':{'num':'0.2'},'owner':'project_policy','type':'number','rules':['R1']},
             'award':{'label':'单笔服务奖金','expr':op('round',op('mul',ref('base'),ref('rate')),2),'owner':'project_policy','type':'number','rules':['R1']}}
    combined={'metrics':metrics,'formula_bindings':{'R1':{'target':'award','symbols':{'服务金额':ref('base'),'费率':ref('rate')}}}}
    funding,proof=direct_funding_contract({},rules,combined)
    assert funding['total']==funding['payable']==funding['alloc']=='award' and funding['destinations']=={} and funding['summary_digits']==2
    assert set(proof['dependencies'])=={'award','base','rate'}
    assert direct_funding_contract({'hold-rule':{}},rules,combined) is None
    broken=deepcopy(combined);broken['metrics']['other']={'label':'另外奖金','expr':7,'owner':'project_policy','type':'number','rules':['R1']}
    assert direct_funding_contract({},rules,broken) is None
    assert direct_funding_contract({}, {'R1':rules['R1']},combined) is None


def test_final_review_sees_full_small_population_and_real_identity_rule():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.commission_chain import _settlement_counterexample_issue
    source={'file':'identity-policy.docx','where':'1'}
    rule={'quote':'人员姓名允许重名，必须按唯一员工编号区分。','source':source}
    basis={'projects':{'A':{'alloc':D(10)},'B':{'alloc':D(20)}},'funding':{},'rule_coverage':{'R1:1':{'clause':rule}}}
    rows=[{'project':p,'role_id':'direct','destination':'person','share':D(1),'person_id':i,'name':'同名人员','raw':a} for p,i,a in [('A','0001',D(10)),('B','0002',D(20))]]
    people=[{'id':r['person_id'],'name':r['name'],'destination':'person','attributed':r['raw'],'entitled':r['raw'],'amount':r['raw'],'destinations':{}} for r in rows]
    settlement={'rows':rows,'people':people,'rounding':{'when':'none','digits':2},'rule_coverage':{},'checks':{'projects':2},
                'person_basis':{'funding':{}},'person_plan':{'identity_key':'employee_id','program':{'population':{'dataset':'staff'}}},'funding_bridge':{'approved_basis':D(30)}}
    payload,prompt=AdaptiveCompiler(None,'2027-01',None,None,{}).settlement_review(basis,settlement)
    assert payload['review_scope']['full_project_population_in_payload'] and len(payload['complete_projects'])==2
    assert payload['review_scope']['full_person_population_in_payload'] and len(payload['personal_examples'])==2
    assert payload['identity_source_rules']['R1:1']['quote']==rule['quote']
    assert payload['identity_checks']['unique_ids']==2 and payload['identity_checks']['same_display_name_distinct_ids']=={'同名人员':['0001','0002']}
    assert _settlement_counterexample_issue(payload,{'status':'REVISE','reason':'重名即冲突'})
    bad={'counterexample':{'rule_id':'R1:1','quote':'姓名不得重名','object':'0001','target':'name','actual':'甲','expected':'乙'}}
    assert _settlement_counterexample_issue(payload,bad)


def test_large_final_basis_review_keeps_actual_totals_sources_and_bounded_examples():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.commission_chain import _basis_counterexample_issue
    from bonus_agent.context import estimate_tokens
    rule={'quote':'每个订单原值按制度计算，允许负值。','source':{'file':'rules.md','where':'1'},'phase':'hold_policy'}
    metrics={'amount':{'label':'实际金额','expr':100,'type':'number','rules':['R']}}
    projects={str(i):{'key':str(i),'key_values':{'id':str(i)},'metrics':{'amount':D(i-10)},'total':D(i-10),
        'payable':D(i-10),'alloc':D(i-10),'destinations':{},'round_delta':D(0),'sources':['raw.xlsx!'+str(i)]} for i in range(500)}
    basis={'funding':{'total':'amount','payable':'amount','alloc':'amount','destinations':{}},'projects':projects,
        'totals':{'实际金额':sum(x['total'] for x in projects.values())},
        'sums':{'alloc':sum(x['alloc'] for x in projects.values())},
        'checks':{'projects':500,'funding_checks':500,'arithmetic_checks':500,'excluded':['raw.xlsx!'+str(i) for i in range(10000)]},
        'rule_coverage':{'R':{'clause':rule,'components':[{'phase':'hold_policy','path':['metrics',str(i)]} for i in range(1000)]}},
        'data_bindings':{'orders':{'included':500,'grain':{'kind':'detail'}}},
        'indicator_confidence':{'amount':{'min_score':70,'risk_projects':1,'examples':[{'project':'12','score':70,'reasons':['实际空值证据']}]}}}
    state={'adaptive_basis_contract':{'parts':{'hold_policy':{'metrics':metrics}},'clause_proposals':{}}}
    payload,prompt=AdaptiveCompiler(None,'2027-01',None,None,state).basis_review(basis)
    assert len(payload['project_examples'])<=8 and not payload['review_scope']['full_project_population_in_payload']
    assert {'0','499','12'}<={p['key'] for p in payload['project_examples']}
    assert payload['totals']==basis['totals'] and payload['checks']['excluded']['count']==10000
    assert payload['rule_coverage']['R']['component_count']==1000 and len(payload['rule_coverage']['R'].get('components',[]))<=2
    assert payload['rule_coverage']['R']['quote']==rule['quote']
    assert all(p['metric_values']=={mid:projects[p['key']]['metrics'][payload['metric_directory'][mid]] for mid in payload['example_metric_ids']} for p in payload['project_examples'])
    assert estimate_tokens(payload)<15000 and len(basis['checks']['excluded'])==10000
    assert _basis_counterexample_issue(payload,{'status':'REVISE','reason':'通常不允许负数'})
    valid={'counterexample':{'rule_id':'R','quote':rule['quote'],'object':'0','target':'amount','actual':-10,'expected':-9}}
    assert not _basis_counterexample_issue(payload,valid)
    assert _basis_counterexample_issue(payload,{'counterexample':{**valid['counterexample'],'quote':'原文不存在'}})


def test_explicit_global_layout_and_unit_are_not_optional_context():
    raw='各数据表第 3 行为表头，第 4 行起为数据；金额单位统一为万元。'
    units={'R1':{'file':'new-layout.md','where':'第2行','text':raw}}
    with pytest.raises(ProgramError,match='物理绑定'):
        validate_clause_chunk(units,{'units':{'R1':{'disposition':'context','reason':'文件说明','clauses':[]}}})
    proposal={'units':{'R1':{'disposition':'operative','reason':'实际布局','clauses':[{'quote':'各数据表第 3 行为表头，第 4 行起为数据','meaning':'实际行范围','phase':'scope_mapping','kind':'policy'}]}}}
    with pytest.raises(ProgramError,match='万元'):
        validate_clause_chunk(units,proposal)
    proposal['units']['R1']['clauses'].append({'quote':'金额单位统一为万元','meaning':'人民币万元','phase':'scope_mapping','kind':'policy'})
    ob,_=validate_clause_chunk(units,proposal)
    assert {a['kind'] for c in ob.values() for a in c.get('binding_assertions',[])}=={'header_row','data_start','money_unit'}


def test_report_display_unit_is_not_a_raw_amount_conversion():
    raw='输入数据金额单位统一为元；输出汇总表的金额单位统一为万元，以便展示。'
    units={'R1':{'file':'report-rule.md','where':'第2行','text':raw}}
    proposal={'units':{'R1':{'disposition':'operative','reason':'输入与报表各自单位','clauses':[
        {'quote':'输入数据金额单位统一为元','meaning':'原始元','phase':'scope_mapping','kind':'policy'},
        {'quote':'输出汇总表的金额单位统一为万元，以便展示','meaning':'报表万元展示','phase':'export','kind':'output'}]}}}
    ob,_=validate_clause_chunk(units,proposal)
    assert [a['value'] for c in ob.values() for a in c.get('binding_assertions',[])]==['raw']


def test_input_unit_clause_inherits_actual_source_paragraph_domain():
    text='所有业务表的第1行为表头，第2行起为数据；金额单位均为人民币元。'
    units={'U':{'file':'layout.docx','where':'1','text':text}}
    decision={'disposition':'operative','reason':'实际布局及金额单位','clauses':[
        {'quote':'所有业务表的第1行为表头，第2行起为数据','meaning':'表头和数据行','kind':'validation','level':'source','operation':'validation'},
        {'quote':'金额单位均为人民币元','meaning':'真实计量单位','kind':'policy','level':'source','operation':'parameter'}]}
    ob,_=validate_clause_chunk(units,{'units':{'U':decision}})
    assert ob['U:2']['phase']=='reference_mapping' and ob['U:2']['operation']=='binding'
    assert ob['U:2']['binding_assertions']==[{'kind':'money_unit','value':'raw','source':'金额单位均为人民币元'}]


def test_literal_formula_boundary_does_not_absorb_following_explanation():
    # Counterexample from the actual V5 independent model run, generalized
    # to any balanced function and trailing prose.
    from bonus_agent.adaptive_rules import explicit_formulas
    text='预发合计 = 所有预发记录之和；本次实发 = max(应得提成 − 预发合计, 0)。超预发登记 = max(预发合计 − 应得提成, 0)，只登记，不产生负数发放。'
    assert explicit_formulas(text)==['max(应得提成-预发合计,0)','max(预发合计-应得提成,0)']
    unit={'R1':{'file':'doc','where':'row','text':text}}
    clauses=[{'quote':'预发合计 = 所有预发记录之和','meaning':'实际预发汇总','phase':'roster','kind':'formula','formula':'sum(预发记录)'},
             {'quote':'本次实发 = max(应得提成 − 预发合计, 0)','meaning':'实发','phase':'roster','kind':'formula','formula':'MAX(应得提成-预发合计,0)'},
             {'quote':'超预发登记 = max(预发合计 − 应得提成, 0)','meaning':'超发','phase':'roster','kind':'formula','formula':'MAX(预发合计-应得提成,0)'}]
    obligations,_=validate_clause_chunk(unit,{'units':{'R1':{'disposition':'operative','reason':'实际规则','clauses':clauses}}})
    assert obligations['R1:1']['kind']=='policy' and obligations['R1:1']['formula'] is None
    assert obligations['R1:3']['formula']=='max(预发合计-应得提成,0)'


def test_category_footnotes_and_identifier_predicates_are_not_arithmetic():
    from bonus_agent.adaptive_rules import explicit_formulas,matrix_header
    assert explicit_formulas('| 新类别 | 旧类别*')==[]
    assert matrix_header(['','新类别','旧类别*'],[['负责人',25,15],['其他',35,40]])
    assert not matrix_header(['','金额×费率','另项'],[['负责人',25,15]])
    assert explicit_formulas('区域指定 | 当区域=GROUP-A,按另一个区域归类')==[]
    assert explicit_formulas('每个合同一行（合同=月份+客户编号+产品编码）')==[]
    assert explicit_formulas('项目编号=月份+客户编号+产品编码')==[]
    assert explicit_formulas('计算金额=销售额×(费率-0.05)')==['销售额*(费率-0.05)']
    assert explicit_formulas('净额 | 收入-成本')==['收入-成本']
    # A model-proposed formula cannot reintroduce the false conditional RHS.
    u={'R1':{'file':'rules.txt','where':'1','text':'区域指定 | 当区域=GROUP-A,按另一个区域归类'}}
    c={'quote':u['R1']['text'],'meaning':'实际区域映射','level':'primary','operation':'adjustment','kind':'formula','formula':'GROUP-A'}
    ob,_=validate_clause_chunk(u,{'units':{'R1':{'disposition':'operative','reason':'条件规则','clauses':[c]}}})
    assert ob['R1:1']['formula'] is None and ob['R1:1']['kind']=='policy'


def test_source_line_recovers_verbatim_mixed_script_without_fuzzy_inference():
    text='类别说明\n如負責人直接负责的客户，分配40%。\n其他条件使用60%。'
    u={'R1':{'file':'rules.pptx','where':'1','text':text}}
    c={'quote':'如负责人直接負責的客戶，分配40%。','meaning':'责任人归属','level':'person','operation':'assignment','kind':'policy'}
    proposal={'units':{'R1':{'disposition':'operative','reason':'原件规则','clauses':[c]}}}
    with pytest.raises(ProgramError,match='实际连续文字') as exc:validate_clause_chunk(u,proposal)
    assert exc.value.details['source_lines']['2']=='如負責人直接负责的客户，分配40%。'
    c.pop('quote');c['source_line']=2
    ob,_=validate_clause_chunk(u,proposal);assert ob['R1:1']['quote']==text.splitlines()[1]
    c['quote']='其他条件使用60%。'
    with pytest.raises(ProgramError,match='实际连续文字'):validate_clause_chunk(u,proposal)
    c.pop('quote');c['source_line']=4
    with pytest.raises(ProgramError,match='有效行号'):validate_clause_chunk(u,proposal)
    c['source_line']=2;c['kind']='parameter'
    with pytest.raises(ProgramError,match='kind=.*parameter'):validate_clause_chunk(u,proposal)


def test_source_lines_alias_uses_only_actual_continuous_lines_and_rejects_conflict():
    text='说明\n如負責人直接负责的客户，分配40%。\n其他条件使用60%。'
    units={'U1':{'file':'rules.pptx','where':'1','text':text}}
    clause={'source_lines':[2],'meaning':'人员归属','level':'person','operation':'assignment','kind':'policy'}
    q={'units':{'U1':{'disposition':'operative','reason':'真实制度','clauses':[clause]}}}
    ob,_=validate_clause_chunk(units,q)
    assert ob['U1:1']['quote']==text.splitlines()[1] and clause['source_line']==[2] and 'source_lines' not in clause
    conflict=deepcopy(q);conflict['units']['U1']['clauses'][0]['source_lines']=[3]
    with pytest.raises(ProgramError,match='不同实际行号'):validate_clause_chunk(units,conflict)
    wrong=deepcopy(q);wrong['units']['U1']['clauses'][0].pop('source_line');wrong['units']['U1']['clauses'][0]['source_lines']=[1,3]
    with pytest.raises(ProgramError,match='有效行号'):validate_clause_chunk(units,wrong)


def test_failed_rule_response_splits_actual_source_batches_without_repeating_accepted_units():
    from bonus_agent.adaptive_compiler import reviewed_rule_batches
    from bonus_agent.llm import LLMError
    units={f'U{i}':{'file':'policy.md','where':str(i),'text':f'标题 {i}'} for i in range(8)}
    accepted=[];calls=[];events=[]
    def batch(chunk):
        calls.append(list(chunk))
        if len(chunk)>2:raise LLMError('模型输出的 JSON 不完整或解析失败（位置 1844）')
        proposal={'units':{k:{'disposition':'context','reason':'实际标题','clauses':[]} for k in chunk}}
        validate_clause_chunk(chunk,proposal);accepted.extend(chunk);return proposal
    result=list(reviewed_rule_batches(units,batch,lambda *a:events.append(a)))
    assert accepted==list(units) and len(set(accepted))==8
    assert len(result)==4 and len(events)==3 and len(calls)==7
    assert all(e[0]=='adaptive/rules/source_batch_split' for e in events)
    def material(chunk):raise ProgramError('真实材料缺失',owner='scope_mapping',kind='material')
    with pytest.raises(ProgramError,match='材料缺失'):list(reviewed_rule_batches(units,material,lambda *a:pytest.fail('material must not split')))
    with pytest.raises(LLMError):list(reviewed_rule_batches({'U0':units['U0']},lambda ch:(_ for _ in ()).throw(LLMError('finish_reason=length')),lambda *a:pytest.fail('single unit must not loop')))


def test_merged_sources_explicitly_preserve_physically_missing_nullable_fields():
    cat=Catalog([])
    cat.sheets={'S1':Sheet('S1','early.xlsx','data',[('单号','金额'),('001',100)]),
                'S2':Sheet('S2','late.xlsx','data',[('单号','金额','回款状态'),('002',50,'未回款')])}
    ds={'sales':{'label':'多来源销售','fields':{'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False},'paid':{'kind':'text','nullable':True,'label':'回款状态'}},
                  'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','amount':'B'}},
                             {'sheet':'S2','header_row':1,'columns':{'id':'A','amount':'B','paid':'C'}}],
                  'grain':{'kind':'unique','keys':['id'],'duplicates':'error','rules':[]},'rules':[]}}
    with pytest.raises(ProgramError,match='未绑定.*paid'):read_datasets(cat,ds,period='2027Q1')
    absence={'reason':'早期原件实际没有回款状态列','rules':[]}
    ds['sales']['sources'][0]['absent_fields']={'paid':absence}
    actual,diag=read_datasets(cat,ds,period='2027Q1')
    assert [r.values['paid'] for r in actual['sales'].rows]==[None,'未回款'] and diag['sales']['null_counts']['paid']==1
    wrong=deepcopy(ds);wrong['sales']['sources'][1]['columns'].pop('paid');wrong['sales']['sources'][1]['absent_fields']={'paid':absence}
    with pytest.raises(ProgramError,match='实际存在已知表头'):read_datasets(cat,wrong,period='2027Q1')
    wrong=deepcopy(ds);wrong['sales']['fields']['paid']['nullable']=False
    with pytest.raises(ProgramError,match='必须可空'):read_datasets(cat,wrong,period='2027Q1')
    wrong=deepcopy(ds);wrong['sales']['fields']['computed_status']={'kind':'bool','nullable':True}
    for src in wrong['sales']['sources']:
        src.setdefault('absent_fields',{})['computed_status']={'reason':'由金额派生，无物理列','rules':[]}
    with pytest.raises(ProgramError,match='在所有来源均声明缺列'):read_datasets(cat,wrong,period='2027Q1')


def test_actual_financial_authority_routes_by_confirmed_owner_not_model_guess():
    raw='本批风险快照按相同来源，客户月平均出货累计至项目实际月份。'
    u={'Rnew':{'file':'财务正式规则修订','where':'v1','text':raw,'authority':{'owner':'coefficient_policy'}}}
    c={'quote':raw,'meaning':'实际项目月平均','kind':'policy','level':'source','operation':'parameter'}
    r={'units':{'Rnew':{'disposition':'operative','reason':'真实本批财务确认','clauses':[c]}}}
    out,_=validate_clause_chunk(u,r)
    assert out['Rnew:1']['phase']=='coefficient_policy' and out['Rnew:1']['level']=='primary'
    # Formal routing does not excuse unsupported monetary/source formulas.
    u['Rnew']['authority']['owner']='reference_mapping';u['Rnew']['text']='总额=数量×费率';c['quote']=u['Rnew']['text'];c['kind']='formula'
    with pytest.raises(ProgramError,match='不能仅绑定数据源'):validate_clause_chunk(u,r)


def test_secondary_roster_scope_is_not_primary_population_and_reference_closure_is_structural():
    from bonus_agent.adaptive_rules import primary_population_invariants
    u={'R1':{'file':'rules','where':'1','text':'分配名单只取实际核算月的记录。'},
       'R2':{'file':'rules','where':'2','text':'参考数据中有、但订单中不存在的记录不参与核算。'}}
    p={'units':{k:{'disposition':'operative','reason':'实际业务义务','clauses':[{'quote':v['text'],'meaning':v['text'],'level':'source','operation':'population','kind':'policy'}]} for k,v in u.items()}}
    ob,_=validate_clause_chunk(u,p)
    assert ob['R1:1']['phase']=='roster' and ob['R1:1']['operation']=='binding'
    assert primary_population_invariants(ob)==['R2:1']


def test_metric_parameter_and_role_share_policies_are_not_physical_bindings():
    examples=[
        ('合同质量系数使用质量对应的系数表。','primary','binding','coefficient_policy'),
        ('每个订单按规则去参考数据里取对应系数。','source','binding','coefficient_policy'),
        ('阶梯提成按合同的计算基数算。','primary','binding','project_policy'),
        ('奖励点数确认，以每笔交易的销售额为依据。','source','binding','project_policy'),
        ('角色份额未标单位时默认按百分数；表头明示单位时按明示值。','source','parameter','roster'),
        ('按原表字段名关联客户编码。','source','binding','reference_mapping')]
    for text,level,operation,phase in examples:
        u={'R1':{'file':'policy','where':'row','text':text}}
        c={'quote':text,'meaning':text,'kind':'policy','level':level,'operation':operation}
        ob,_=validate_clause_chunk(u,{'units':{'R1':{'disposition':'operative','reason':'实际原文','clauses':[c]}}})
        assert ob['R1:1']['phase']==phase,(text,ob)
    text='销售额阶梯(RMB/月) | 新合同 | 旧合同'
    u={'T1R1':{'file':'policy','where':'P1','text':text,'table':'T1','row':1}}
    c={'quote':text,'meaning':'区间单位','kind':'table','level':'source','operation':'parameter'}
    ob,_=validate_clause_chunk(u,{'units':{'T1R1':{'disposition':'operative','reason':'实际制度参数','clauses':[c]}}})
    assert ob['T1R1:1']['phase']=='project_policy'


@settings(max_examples=45,deadline=None)
@given(st.sampled_from(['role','factor','tier']), st.sampled_from(['policy','table','validation']),
       st.sampled_from(['parameter','binding','validation']), st.sampled_from(['source','primary','person']),
       st.integers(min_value=1,max_value=99))
def test_native_parameter_row_owner_is_invariant_to_model_spelling_and_numeric_values(shape,kind,operation,level,amount):
    """Physical table purpose, not a model's arbitrary enum, owns parameters."""
    cases={
        'role':('渠道角色分成比例',['','签约','续约'],f'区域代理 | {amount} | {100-amount}','roster'),
        'factor':('年度激励',['质量区间','质量係數'],f'80%以上 | {amount/100:.2f}','coefficient_policy'),
        'tier':('合同激励',['合同金额阶梯','首次费率','续约费率'],f'500万元以上 | {amount/100:.2f}% | 0.02%','project_policy'),
    }
    title,headers,text,phase=cases[shape]
    unit={'file':'new_policy.docx','where':'P9.T2.R5','text':text,'table':'arbitrary','row':5,'title':title,'table_header':headers}
    clause={'quote':text,'meaning':'实际原文制度参数','kind':kind,'level':level,'operation':operation}
    proposal={'units':{'table-row':{'disposition':'operative','reason':'确有制度数值','clauses':[clause]}}}
    ob,_=validate_clause_chunk({'table-row':unit},proposal)
    assert ob['table-row:1']['phase']==phase
    # Normalization must be idempotent across checkpoint revalidation.
    again,_=validate_clause_chunk({'table-row':unit},proposal)
    assert again==ob


def test_conditional_role_rate_cells_are_operative_person_parameters():
    unit={'file':'policy.pptx','where':'P3.T2.R3','text':'服务负责人 | 40 直营\n30 渠道 | 35 直营\n25 渠道',
          'table':'T2','row':3,'title':'合同岗位分成比例','table_header':['','新合同','旧合同']}
    clause={'quote':unit['text'],'meaning':'实际条件角色费率','kind':'table','level':'primary','operation':'parameter'}
    proposal={'units':{'r':{'disposition':'operative','reason':'原文条件数值','clauses':[clause]}}}
    ob,_=validate_clause_chunk({'r':unit},proposal)
    assert ob['r:1']['phase']=='roster' and ob['r:1']['level']=='person'
    with pytest.raises(ProgramError,match='实际费率/比例/系数行'):
        validate_clause_chunk({'r':unit},{'units':{'r':{'disposition':'context','reason':'误将条件数字当说明','clauses':[]}}})


def test_interval_matrix_header_is_structure_not_a_parameter_obligation():
    from bonus_agent.adaptive_rules import matrix_header
    assert matrix_header(['','<70%','70-90%（含）','90%+'],[['每个区域','0.5','0.8','1.0']])
    assert not matrix_header(['','0.5','0.8','1.0'],[['每个区域','0.7','0.9','1.2']])


def test_calculated_classification_and_fixed_coefficient_are_not_reference_bindings():
    for text,op,phase in [
        ('首次交付满12个月的新合同转为老合同。','validation','project_policy'),
        ('按照新客户奖励标准执行（首次发货9个月为界限）。','binding','project_policy'),
        ('如合同未进入年度计划，该合同达成系数固定为1.25。','parameter','coefficient_policy'),
        ('部分指标需要参考第三方质量数据确定系数。','binding','coefficient_policy'),
        ('按原表字段名关联客户编码。','binding','reference_mapping'),
    ]:
        unit={'file':'rules','where':'1','text':text}
        clause={'quote':text,'meaning':text,'kind':'policy','level':'source','operation':op}
        ob,_=validate_clause_chunk({'R1':unit},{'units':{'R1':{'disposition':'operative','reason':'原文','clauses':[clause]}}})
        assert ob['R1:1']['phase']==phase


def test_source_level_cannot_own_actual_calculation_or_recipient_percentages():
    examples=[
        ('所有奖励点数以各合同当月销售额为依据。','calculation','project_policy'),
        ('技术团队人员包括设计(30%)、支持(70%)。','parameter','roster'),
    ]
    for text,operation,phase in examples:
        u={'R1':{'file':'policy','where':'1','text':text}}
        c={'quote':text,'meaning':'实际条例','kind':'policy','level':'source','operation':operation}
        ob,_=validate_clause_chunk(u,{'units':{'R1':{'disposition':'operative','reason':'实际规则','clauses':[c]}}})
        assert ob['R1:1']['phase']==phase


def test_authority_document_preamble_is_context_but_actual_formula_never_is():
    c=Catalog([])
    c._block('confirmations.md','第1行','本文件记录本批已取得的真实财务确认。适用于2027-01~2027-03。材料说明中的待确认事项，以下列已经确认的内容为准；原仅适用1月的舍入说明，现已由财务确认扩展为下列全期口径。其他制度规则继续按原材料处理。')
    c._block('confirmations.md','第2行','正常可分配=奖金总额-履约暂扣')
    u=rule_units(c,{'sheets':{},'unreadable':{}})
    assert u['R1']['administrative_preamble'] is True
    assert not u['R2'].get('administrative_preamble')
    p={'units':{'R1':{'disposition':'operative','reason':'错误转成执行义务','clauses':[{'quote':u['R1']['text'],'meaning':'资料元数据','kind':'policy','level':'source','operation':'parameter'}]},
                'R2':{'disposition':'operative','reason':'实际金额公式','clauses':[{'quote':u['R2']['text'],'meaning':'实际公式','kind':'formula','level':'primary','operation':'funding'}]}}}
    ob,dec=validate_clause_chunk(u,p)
    assert set(ob)=={'R2:1'} and dec['R1']['disposition']=='context'


def test_document_title_and_denomination_are_not_computation_parameters():
    from bonus_agent.adaptive_rules import independent_source_units
    c=Catalog([])
    c._block('new_policy.docx','1','2027年5月服务部门月度奖金制度')
    c._block('new_policy.docx','2','RULE-202705-B | 测试专用虚构材料 | 金额单位均为人民币元、税前')
    c._block('new_policy.docx','3','计奖周期为2027年5月1日至5月31日，包含首尾两天。')
    c._block('new_policy.docx','4','原始输入表金额单位为万元。')
    units=rule_units(c,{'sheets':{},'unreadable':{}})
    def proposal(uid,disposition,operation):
        return {'disposition':disposition,'reason':'按原文说明','clauses':[{'quote':units[uid]['text'],'meaning':'实际来源','kind':'policy','level':'source','operation':operation}]}
    # Both response variants were previously capable of blocking extraction:
    # a redundant context clause, and a document declaration as a parameter.
    p={'units':{'R1':proposal('R1','context','population'),
                'R2':proposal('R2','context','parameter'),
                'R3':proposal('R3','operative','parameter'),
                'R4':proposal('R4','operative','parameter')}}
    ob,dec=validate_clause_chunk(units,p)
    assert dec['R1']['disposition']=='context' and 'R1:1' not in ob
    assert dec['R2']['disposition']=='output' and ob['R2:1']['phase']=='export'
    assert ob['R2:1']['quote']=='金额单位均为人民币元、税前'
    assert ob['R3:1']['phase']=='scope_mapping' and ob['R3:1']['operation']=='population'
    assert ob['R4:1']['phase']=='reference_mapping'
    assert ob['R4:1']['binding_assertions'][0]['value']=='wan'
    assert set(independent_source_units(units))=={'R3','R4'}


def test_document_metadata_routing_never_discards_mixed_business_rules():
    c=Catalog([])
    c._block('new_policy.docx','1','奖金一律按收入的百分之十计奖制度')
    c._block('new_policy.docx','2','金额单位为人民币元、税前。最终奖金=收入×0.1')
    c._block('new_policy.docx','3','RULE-202705-B | 金额单位为万元')
    units=rule_units(c,{'sheets':{},'unreadable':{}})
    assert not any(units['R1'].get(k) for k in ('document_title','structural_header','administrative_preamble'))
    assert not units['R2'].get('report_declaration') and not units['R3'].get('report_declaration')
    p={'units':{'R2':{'disposition':'operative','reason':'分别识别口径和计算','clauses':[
        {'quote':'金额单位为人民币元、税前。','meaning':'实际金额口径','kind':'policy','level':'source','operation':'parameter'},
        {'quote':'最终奖金=收入×0.1','meaning':'实际计算','kind':'formula','level':'primary','operation':'funding'}]}}}
    ob,_=validate_clause_chunk({'R2':units['R2']},p)
    assert ob['R2:1']['phase']=='export'
    assert ob['R2:2']['phase']=='hold_policy' and ob['R2:2']['formula']


def test_verified_material_index_heading_and_cross_reference_are_not_rate_rules():
    from pathlib import Path
    from bonus_agent.adaptive_rules import independent_source_units
    c=Catalog([])
    # Catalog.paths denotes the actual loaded inputs, not filenames guessed
    # from the model response. No answers or expected amounts are involved.
    c.paths=[Path('policy.docx'),Path('standards.pdf'),Path('transactions.xlsx')]
    c._block('policy.docx','1','# 一 员工与数据关系')
    c._block('policy.docx','2','| 必备输入 | 所载必要内容 |\n| --- | --- |\n| standards.pdf | 难度系数、岗位标准 |\n| transactions.xlsx | 人员与业务明细 |')
    c._block('policy.docx','3','人员须满足出勤天数大于0。两项参数见PDF。无资格人员应发金额为0。')
    units=rule_units(c,{'sheets':{},'unreadable':{}})
    p={'units':{'R1':{'disposition':'context','reason':'标题','clauses':[{'quote':units['R1']['text'],'meaning':'标题','kind':'policy','level':'source','operation':'population'}]},
                'R2':{'disposition':'operative','reason':'材料清单','clauses':[{'quote':'| standards.pdf | 难度系数、岗位标准 |','meaning':'来源目录','kind':'policy','level':'source','operation':'parameter'}]},
                'R3':{'disposition':'operative','reason':'实际条件','clauses':[{'quote':'人员须满足出勤天数大于0。','meaning':'真实资格条件','kind':'policy','level':'primary','operation':'validation'},
                    {'quote':'两项参数见PDF。','meaning':'参数来源','kind':'policy','level':'source','operation':'parameter'},
                    {'quote':'无资格人员应发金额为0。','meaning':'真实发放要求','kind':'policy','level':'person','operation':'funding'}]}}}
    ob,dec=validate_clause_chunk(units,p)
    assert set(ob)=={'R3:1','R3:2','R3:3'}
    assert ob['R3:2']['phase']=='export' and ob['R3:2']['kind']=='output'
    assert dec['R1']['disposition']==dec['R2']['disposition']=='context'
    assert dec['R2']['source']['verified_material_index']==['standards.pdf','transactions.xlsx']
    assert dec['R3']['source']['document_citations']==[{'quote':'两项参数见PDF。','file':'standards.pdf'}]
    assert set(independent_source_units(units))=={'R3'}


def test_material_metadata_never_hides_unverified_sources_or_actual_directives():
    from pathlib import Path
    c=Catalog([]);c.paths=[Path('policy.docx'),Path('actual.pdf'),Path('another.pdf')]
    c._block('policy.docx','1','# 一  每笔奖金按10%计算')
    c._block('policy.docx','2','| 必备输入 | 所载必要内容 |\n| --- | --- |\n| absent.pdf | 计奖参数 |')
    c._block('policy.docx','3','| 必备输入 | 所载必要内容 |\n| --- | --- |\n| actual.pdf | 奖金=收入×0.2 |')
    c._block('policy.docx','4','参数见PDF。')
    c._block('policy.docx','5','按PDF规则将奖金乘0.5。')
    u=rule_units(c,{'sheets':{},'unreadable':{}})
    assert not u['R1'].get('structural_header')
    assert not u['R2'].get('verified_material_index') and not u['R3'].get('verified_material_index')
    assert not u['R4'].get('document_citations') and not u['R5'].get('document_citations')


def test_source_role_dictionary_workflow_preparation_and_amount_basis_have_distinct_owners():
    from bonus_agent.adaptive_rules import administrative_preamble,explicit_role_dictionary_line,explicit_reward_aggregate_basis,explicit_roster_collection,validate_clause_chunk
    duty='客户经理（客户沟通、业务协调）';raw='业务团队结构\n'+duty+'\n销售代表（订单跟进）'
    assert explicit_role_dictionary_line(duty,raw)
    assert not explicit_role_dictionary_line(duty,raw+'\n团队主管（奖金10%）')
    assert administrative_preamble('1. 获取奖金核算规则文件，了解计算规则')
    assert not administrative_preamble('1. 获取奖金核算规则文件，了解计算规则。每人奖金乘0.5。')
    base='各项奖金计算，均以合同在单个部门产生的月收入为依据。';collect='根据已核算底稿，按区域收集订单奖金分配名单'
    assert explicit_reward_aggregate_basis(base) and explicit_roster_collection(collect)
    actual={'R1':{'file':'policy.pdf','where':'1','text':raw},'R2':{'file':'policy.pdf','where':'2','text':base},'R3':{'file':'guide.md','where':'3','text':collect}}
    def clause(quote):return {'quote':quote,'meaning':quote,'kind':'policy','level':'source','operation':'population'}
    proposals={'units':{rid:{'disposition':'operative','reason':'模型误把全部规则放入主集合','clauses':cs} for rid,cs in [('R1',[clause(duty),clause('销售代表（订单跟进）')]),('R2',[clause(base)]),('R3',[clause(collect)])]}}
    ob,_=validate_clause_chunk(actual,proposals)
    assert {rid:v['phase'] for rid,v in ob.items()}=={'R1:1':'roster','R1:2':'roster','R2:1':'project_policy','R3:1':'roster'}


def test_renamed_material_index_requires_actual_sheet_bijection_and_excluded_reference(tmp_path):
    from pathlib import Path
    from openpyxl import Workbook
    from bonus_agent.adaptive_rules import verified_material_index,verified_material_version_declaration
    workbook=tmp_path/'transactions-new.xlsx'
    wb=Workbook();wb.active.title='订单明细';wb.active.append(['订单号']);sh=wb.create_sheet('回款记录');sh.append(['回款编号']);wb.save(workbook);wb.close()
    c=Catalog([workbook]);c.paths.append(Path('policy.docx'))
    index={'file':'policy.docx','text':'| 必备输入 | 所载必要内容 |\n| --- | --- |\n| policy.docx | 核算口径 |\n| transactions.xlsx | 订单与回款两张业务表 |'}
    evidence=verified_material_index(index,c,with_evidence=True)
    assert evidence[1]['file']==workbook.name and evidence[1]['actual_sheet_subjects']=={'订单':'订单明细','回款':'回款记录'}
    declaration={'file':'policy.docx','text':'两份材料共同构成完整且唯一的生效版本，均适用本周期；没有后续补充或待定参数。expected.xlsx仅供验收人员核对，不能作为智能体的输入。'}
    names_=[e['file'] for e in evidence]
    assert verified_material_version_declaration(declaration,c,names_)['confirmed_absent_reference_files']==['expected.xlsx']
    assert verified_material_index({**index,'text':index['text'].replace('订单与回款','订单与发货')},c) is None
    assert verified_material_index({**index,'text':index['text'].replace('两张','三张')},c) is None
    assert verified_material_version_declaration({**declaration,'text':declaration['text']+'奖金乘0.5。'},c,names_) is None
    c.paths.append(Path('transactions-other.xlsx'))
    assert verified_material_index(index,c) is None
    c.paths.pop();c.paths.append(Path('expected.xlsx'))
    assert verified_material_version_declaration(declaration,c,names_+['expected.xlsx']) is None


def test_metric_outline_resolves_exact_precompiled_schedule_not_fake_metrics():
    from bonus_agent.adaptive_compiler import validate_metric_outline
    rules={'old_header':{'phase':'project_policy','quote':'区间与费率'},'old_rate':{'phase':'project_policy','quote':'0至10: 0.1'},
           'new':{'phase':'project_policy','quote':'按实际指标查表取得奖金系数'},'base':{'phase':'project_policy','quote':'计算基础指标'}}
    remaining={k:rules[k] for k in ('new','base')};old=['old_header','old_rate']
    schedules={'verified_rate':{'rules':old,'table':'actual_table'}}
    plan={'groups':[{'id':'base','purpose':'实际基础指标','rules':['base'],'metrics':{'x':'基数'}},
                    {'id':'lookup','purpose':'实际查表','rules':['new'],'metrics':{'k':'系数'},'depends_on':['base','old_rate'],'existing_metric_refs':old}]}
    changes=validate_metric_outline(plan,remaining,rules,owner='project_policy',locked_rules=old,existing_schedules=schedules)
    assert plan['groups'][1]['existing_metric_refs']==[] and plan['groups'][1]['existing_schedule_refs']==['verified_rate']
    assert plan['groups'][1]['depends_on']==['base'] and plan['groups'][1]['rules']==['new']
    assert any(c.get('actual_schedule_refs') for c in changes)
    broken=deepcopy(plan);broken['groups'][1]['existing_metric_refs']=['not_compiled']
    with pytest.raises(ProgramError,match='既没有已核验结果'):validate_metric_outline(broken,remaining,rules,owner='project_policy',existing_schedules=schedules)
    ambiguous=deepcopy(plan);ambiguous['groups'][1]['existing_metric_refs']=['old_rate']
    with pytest.raises(ProgramError,match='既没有已核验结果'):validate_metric_outline(ambiguous,remaining,rules,owner='project_policy',existing_schedules={**schedules,'another_rate':{'rules':['old_rate']}})


def test_multi_record_row_predicates_reopen_only_false_scalar_outputs():
    from bonus_agent.adaptive_compiler import MetricDependencyQueue,inline_actual_row_metrics
    datasets={'people':{'fields':{'id':{}}},'jobs':{'fields':{'job_status':{}}},'quality':{'fields':{'review_completed':{}}}}
    rules={k:{'phase':'project_policy','quote':k} for k in ('a','b','c','d')}
    pred=op('eq',fld('job_status'),'完成');qc=op('eq',fld('review_completed'),True)
    fragment={'metrics':{'job_flag':{'expr':pred,'rules':['a']},'qc_flag':{'expr':qc,'rules':['b']},
                         'n':{'expr':query('jobs','count',where=deepcopy(pred)),'rules':['c']},
                         'q':{'expr':query('quality','count',where=deepcopy(qc)),'rules':['d']}},
              'checks':[],'formula_bindings':{},'parameters':{},'schedules':{}}
    group={'id':'actual','purpose':'真实记录筛选和数量','rules':list(rules),'metrics':{k:k for k in fragment['metrics']},'depends_on':[]}
    later={'id':'later','purpose':'后续金额','rules':[],'metrics':{},'depends_on':['actual']}
    queue=MetricDependencyQueue([group,later],'project_policy');assert queue.next()==group
    proof=queue.record_scope_conflict(group,fragment,datasets,'people');assert proof['producer']==proof['consumer']=='actual'
    merged=queue.merge_record_scope(group,proof);assert set(merged['metrics'])=={'n','q'} and set(merged['rules'])==set(rules)
    assert queue.dependencies['later']=={merged['id']};assert queue.next()==merged
    exact=deepcopy(fragment);changes=inline_actual_row_metrics(exact,datasets,'people',set(merged['metrics']),rules)
    assert len(changes)==2 and set(exact['metrics'])=={'n','q'}
    assert set(exact['metrics']['n']['rules'])=={'a','c'} and set(exact['metrics']['q']['rules'])=={'b','d'}
    unused=deepcopy(fragment);unused['metrics']['q']['expr']['query'].pop('where')
    assert inline_actual_row_metrics(unused,datasets,'people',set(merged['metrics']),rules)==[]
    assert 'qc_flag' in unused['metrics']


def test_direct_primary_parameter_and_eligible_missing_record_routing():
    from bonus_agent.adaptive_primary import DIRECT
    examples=[
        ('符合计奖资格的员工若缺本期有效审核记录，必须报缺失，不得自动填0。','validation','project_policy'),
        ('本制度明确规定的岗位标准和质量系数是必需参数，不能从原始业务数据推测。','validation','project_policy'),
        ('每条有效审核记录的差错扣款为30元。','parameter','project_policy'),
        ('原始输入表金额单位为万元。','parameter','reference_mapping'),
        ('员工编号必须唯一。','validation','reference_mapping'),
    ]
    for text,operation,phase in examples:
        u={'R1':{'file':'rules.docx','where':'3','text':text,'primary_grain':DIRECT}}
        clause={'quote':text,'meaning':text,'kind':'policy','level':'source','operation':operation}
        ob,_=validate_clause_chunk(u,{'units':{'R1':{'disposition':'operative','reason':'原文','clauses':[clause]}}})
        assert ob['R1:1']['phase']==phase,(text,ob)


def test_source_alias_and_unmodified_raw_records_have_real_binding_receipts():
    from copy import deepcopy
    from bonus_agent.adaptive_compiler import apply_actual_source_rule_links
    c=Catalog([]);c.sheets={'S1':Sheet('S1','transactions.xlsx','记录表',[('编号','金额'),('A',2),('B',0)])}
    def quote(text,source='rules.docx'):
        return {'quote':text,'source':{'file':source,'where':'2'},'phase':'reference_mapping','level':'source','operation':'binding'}
    rules={'R1:1':quote('| 记录表 | 编号唯一 | 金额 |'),
           'T1R2:1':quote('记录表 | 编号唯一 | 金额'),
           'R2:1':{**quote('原始数据不应被删除或补造；本批含正常排除记录。'),'operation':'validation'},
           'R3:1':quote('记录表 | 编号唯一 | 金额','different.docx')}
    dataset={'label':'实际记录','fields':{'record_id':{'kind':'id','nullable':False,'rules':['R1:1']},'amount':{'kind':'money','nullable':False,'rules':['R1:1']}},
             'sources':[{'sheet':'S1','header_row':1,'columns':{'record_id':'A','amount':'B'}}],
             'grain':{'kind':'unique','keys':['record_id'],'duplicates':'error','rules':['R1:1']},'rules':['R1:1']}
    scope={'datasets':{'transactions':deepcopy(dataset)},'population':{'dataset':'transactions','keys':['record_id'],'where':True,'rules':[]}}
    ds=scope['datasets']['transactions']
    changes=apply_actual_source_rule_links(c,scope,scope['datasets'],rules)
    assert changes and 'T1R2:1' in ds['fields']['record_id']['rules'] and 'T1R2:1' in ds['grain']['rules']
    assert 'R2:1' in ds['rules'] and 'R3:1' not in ds['rules']
    assert apply_actual_source_rule_links(c,scope,scope['datasets'],rules)==[]
    # No automatic preservation receipt if binding actually drops physical rows.
    scope['datasets']['transactions']=deepcopy(dataset)
    scope['datasets']['transactions']['sources'][0]['skip']=[{'column':'A','values':['B'],'reason':'excluded','rules':[]}]
    apply_actual_source_rule_links(c,scope,scope['datasets'],rules)
    assert 'R2:1' not in scope['datasets']['transactions']['rules']


def test_pure_worked_example_is_not_an_executable_policy():
    c=Catalog([])
    c._block('rules.docx','2','例如4单的阶梯额为2×10+2×20=60元。此例仅说明阶梯，尚未计算质量扣减。')
    c._block('rules.docx','3','例如4单金额为60元。所有人员必须按实际有效单量计件。')
    u=rule_units(c,{'sheets':{},'unreadable':{}})
    v={'units':{'R1':{'disposition':'operative','reason':'模型误将例子当金额规则','clauses':[{'quote':u['R1']['text'],'meaning':'示例','kind':'policy','level':'primary','operation':'calculation'}]}}}
    ob,d=validate_clause_chunk({'R1':u['R1']},v)
    assert ob=={} and d['R1']['disposition']=='context' and d['R1']['source']['illustrative_example']
    assert not u['R2'].get('illustrative_example')


def test_single_month_in_period_protocol_variants_preserve_actual_window():
    from bonus_core.engine.adaptive import canonical_expression
    field={'field':'event_date'};expected=op('in_period',field)
    variants=[op('in_period',field,'month'),op('in_period',field,'month',{'period':'month'})]
    for v in variants:
        assert canonical_expression(v,'2027-05')==expected
        assert canonical_expression(v,'2027-04~2027-05')==v


def test_formula_coverage_supports_real_row_subtrees_not_invented_primary_metrics():
    from bonus_agent.adaptive_rules import coverage
    factor=op('if',op('eq',fld('category'),'A'),param('factor_a'),param('factor_b'))
    expr=query('records','sum',op('mul',factor,fld('points')),match={'employee_id':key('employee_id')},empty='zero')
    rules={'R1':{'id':'R1','quote':'逐条积分=类别系数×原始积分','phase':'project_policy','formula':'类别系数*原始积分'}}
    metric={'label':'实际积分合计','expr':expr,'type':'number','rules':['R1']}
    binding={'target':'points_sum','path':['query','value'],'symbols':{'类别系数':{'path':['args',0]},'原始积分':{'path':['args',1]}}}
    components={'project_policy':{'metrics':{'points_sum':metric}}}
    params={'factor_a':D('1.25'),'factor_b':D('0.75')}
    assert coverage(rules,components,phases=['project_policy'],metrics={'points_sum':metric},parameters=params,keys=['employee_id'],formula_bindings={'R1':binding})
    absolute={'target':'points_sum','path':['query','value'],'symbols':{'类别系数':{'path':['query','value','args',0]},'原始积分':{'path':['query','value','args',1]}}}
    assert coverage(rules,components,phases=['project_policy'],metrics={'points_sum':metric},parameters=params,keys=['employee_id'],formula_bindings={'R1':absolute})
    people=Dataset({'employee_id':{'kind':'id','nullable':False}},(Record({'employee_id':'E1'},'people!2'),Record({'employee_id':'E2'},'people!3')))
    fields={k:{'kind':t,'nullable':False} for k,t in {'employee_id':'id','category':'text','points':'number'}.items()}
    records=Dataset(fields,tuple(Record({'employee_id':e,'category':c,'points':D(n)},f'rows!{i}') for i,(e,c,n) in enumerate([('E1','A',2),('E1','B',4),('E2','B',8)],2)))
    program=CalculationProgram(Inputs({'people':people,'records':records},params),{'population':{'dataset':'people','keys':['employee_id'],'where':True,'rules':[]},
        'metrics':{'points_sum':metric},'funding':{'total':'points_sum','payable':'points_sum','alloc':'points_sum','destinations':{},'labels':{'total':'总额','alloc':'应发'},'summary_digits':2,'rules':['R1']}},'2027-05')
    basis=program.basis()
    assert sorted(p['metrics']['points_sum'] for p in basis['projects'].values())==[D('5.50'),D('6.00')] and basis['pool']==D('11.50')
    # A symbol cannot point to the entire formula, or use a record path
    # outside the actual query value, or make both factors the same source.
    from copy import deepcopy
    for change in ('whole','wrong_scope','same_factor'):
        b=deepcopy(binding)
        if change=='whole':b['symbols']['类别系数']={'path':[]}
        elif change=='wrong_scope':b['path']=[]
        else:b['symbols']['原始积分']={'path':['args',0]}
        with pytest.raises(ProgramError):coverage(rules,components,phases=['project_policy'],metrics={'points_sum':metric},parameters=params,keys=['employee_id'],formula_bindings={'R1':b})


def test_metric_outline_declared_dependency_order_and_cycle_detection():
    from bonus_agent.adaptive_compiler import validate_metric_outline
    from copy import deepcopy
    rules={k:{'quote':k,'phase':'project_policy'} for k in ('a','b')}
    plan={'groups':[{'id':'derived','purpose':'汇总','rules':['b'],'metrics':{'sum':'汇总'},'depends_on':['base']},
                    {'id':'base','purpose':'基础因素','rules':['a'],'metrics':{'base':'基础'},'depends_on':[]}]}
    assert validate_metric_outline(plan,rules,rules,owner='project_policy')
    assert [g['id'] for g in plan['groups']]==['base','derived']
    cycle=deepcopy(plan);cycle['groups'][0]['depends_on']=['derived']
    with pytest.raises(ProgramError,match='循环依赖'):validate_metric_outline(cycle,rules,rules,owner='project_policy')


def test_actual_forward_metric_reference_defers_only_its_uncompiled_group():
    from bonus_agent.adaptive_compiler import MetricDependencyQueue
    groups=[{'id':'eligibility','metrics':{'eligible':'资格'},'depends_on':[]},
            {'id':'records','metrics':{'number':'数量'},'depends_on':['eligibility']},
            {'id':'factor','metrics':{'employment_factor':'用工系数'},'depends_on':[]}]
    q=MetricDependencyQueue(groups,'project_policy')
    first=q.next();assert first['id']=='eligibility'
    draft={'metrics':{'eligible':{'expr':op('gt',ref('employment_factor'),0)}},'checks':[]}
    deps=q.missing_dependencies(draft,{'metrics':{}})
    assert deps=={'employment_factor':'factor'}
    draft['metrics']['employment_factor']={'expr':1}
    assert q.missing_dependencies(draft,{'metrics':{}})==deps
    q.defer(first,deps);assert q.next()['id']=='factor'
    assert q.next()['id']=='eligibility' and q.next()['id']=='records' and not q.pending
    q=MetricDependencyQueue(groups,'project_policy');first=q.next();q.defer(first,deps);factor=q.next()
    q.defer(factor,{'eligible':'eligibility'})
    with pytest.raises(ProgramError,match='循环依赖'):q.next()


def test_record_local_factor_group_is_merged_with_its_actual_aggregate_consumer():
    from bonus_agent.adaptive_compiler import MetricDependencyQueue
    groups=[{'id':'record_factors','rules':['r1','r2'],'purpose':'明细系数','metrics':{'factor':'逐条系数','limit':'每条上限'},'depends_on':[]},
            {'id':'sum_records','rules':['r3','r4'],'purpose':'人员汇总','metrics':{'row_points':'每条记录积分','total_points':'人员积分合计'},'depends_on':['record_factors']},
            {'id':'amount','rules':['r5'],'purpose':'金额','metrics':{'amount':'奖金'},'depends_on':['sum_records']}]
    q=MetricDependencyQueue(groups,'project_policy');producer=q.next()
    fragment={'metrics':{'factor':{'expr':op('if',op('eq',fld('category'),'A'),param('a'),param('b'))},'limit':{'expr':fld('duration')}},'checks':[]}
    data={'people':{'fields':{'id':{}}},'events':{'fields':{'id':{},'category':{},'duration':{}}}}
    proof=q.record_scope_conflict(producer,fragment,data,'people')
    assert proof and proof['dataset']=='events' and proof['consumer']=='sum_records'
    merged=q.merge_record_scope(producer,proof)
    assert set(merged['rules'])=={'r1','r2','r3','r4'} and set(merged['metrics'])=={'total_points'}
    assert q.next()['id']==merged['id'] and q.next()['id']=='amount'
    # Actual row fields cannot be guessed when more than one real dataset matches.
    q=MetricDependencyQueue(groups,'project_policy');producer=q.next();data['other']=data['events']
    assert q.record_scope_conflict(producer,fragment,data,'people') is None


def test_independent_record_field_is_routed_to_its_real_calculation_not_unique_scalar():
    from bonus_agent.adaptive_compiler import MetricDependencyQueue,bind_actual_record_field_consumers
    cat=Catalog([]);cat.sheets={'S1':Sheet('S1','events.xlsx','events',[('记录号','人员','测量值','处理类别'),('e1','p1',95,'A'),('e2','p1',95,'B')])}
    datasets={'people':{'fields':{'person':{}},'grain':{'keys':['person']}},
              'events':{'fields':{'record':{},'person':{},'score':{},'category':{}},'grain':{'kind':'unique','keys':['record']},
                        'sources':[{'sheet':'S1','header_row':1,'columns':{'record':'A','person':'B','score':'C','category':'D'}}]}}
    rules={'r1':{'quote':'按记录号逐条计入。'},'r2':{'quote':'测量值与处理类别是两个独立字段，不能按测量值推断或改写处理类别。'},
           'r3':{'quote':'测量值按实际记录数量计算平均。'},'r4':{'quote':'每条记录按处理类别查表计算扣款并汇总。'},'r5':{'quote':'按月合成奖金。'}}
    groups=[{'id':'records','purpose':'记录口径','rules':['r1','r2'],'metrics':{'n':{'label':'逐条计数'},'s':{'label':'逐条记录的测量值合计'},'category':{'label':'逐条记录处理类别原值'}},'depends_on':[]},
            {'id':'average','purpose':'平均值','rules':['r3'],'metrics':{'avg':'测量平均'},'depends_on':['records']},
            {'id':'deduction','purpose':'扣款','rules':['r4'],'metrics':{'d':'各条记录扣款合计'},'depends_on':['records']},
            {'id':'final','purpose':'金额','rules':['r5'],'metrics':{'pay':'应发'},'depends_on':['average','deduction']}]
    queue=MetricDependencyQueue(deepcopy(groups),'project_policy');producer=queue.next()
    proof=queue.planned_record_field_conflict(producer,cat,datasets,'people',rules)
    assert proof['consumer']=='deduction' and proof['actual_fields']==['category']
    merged=queue.merge_record_scope(producer,proof)
    assert set(merged['metrics'])=={'n','s','d'} and set(merged['rules'])=={'r1','r2','r4'}
    assert queue.next()['id']==merged['id'] and queue.next()['id']=='average' and queue.next()['id']=='final'
    metric=lambda expr,rids:{'expr':expr,'rules':rids}
    match={'person':key('person')}
    fragment={'metrics':{'n':metric(query('events','count',match=match),['r1']),
                         's':metric(query('events','sum',fld('score'),match=match),['r1']),
                         'category':metric(query('events','unique',fld('category'),match=match),['r1','r2']),
                         'd':metric(query('events','sum',op('if',op('eq',fld('category'),'A'),0,20),match=match),['r4'])},
              'checks':[],'formula_bindings':{}}
    bad=deepcopy(fragment);bad['metrics']['d']['expr']=query('events','sum',op('if',op('ge',fld('score'),90),0,20),match=match)
    with pytest.raises(ProgramError,match='没有在实际明细查询中使用该字段'):bind_actual_record_field_consumers(bad,merged)
    assert bind_actual_record_field_consumers(fragment,merged)[0]['consuming_metrics']==['d']
    assert 'category' not in fragment['metrics'] and 'r2' in fragment['metrics']['d']['rules']
    # A genuine person-level value, an ambiguous consuming rule, and absence
    # of source authority must not be silently transformed.
    for change in ('not_record','ambiguous','not_authorized'):
        gs=deepcopy(groups);rs=deepcopy(rules)
        if change=='not_record':gs[0]['metrics']['category']['label']='人员唯一处理类别'
        if change=='ambiguous':rs['r3']['quote']='按处理类别汇总测量值。'
        if change=='not_authorized':rs['r2']['quote']='处理类别请参阅原表。'
        q=MetricDependencyQueue(gs,'project_policy');g=q.next()
        assert q.planned_record_field_conflict(g,cat,datasets,'people',rs) is None


def test_row_helpers_are_inlined_only_inside_matching_actual_query_and_keep_formula_paths():
    from bonus_agent.adaptive_compiler import inline_actual_row_metrics
    from copy import deepcopy
    data={'people':{'fields':{'id':{}}},'events':{'fields':{'id':{},'category':{},'duration':{}}}}
    f={'metrics':{'limit':{'expr':op('if',op('eq',fld('category'),'A'),param('la'),param('lb')),'rules':['r1']},
                  'factor':{'expr':op('if',op('le',fld('duration'),ref('limit')),param('fast'),param('slow')),'rules':['r2']},
                  'points':{'expr':query('events','sum',op('mul',ref('factor'),fld('duration')),match={'id':key('id')},empty='zero'),'rules':['r3']}},
       'parameters':{},'schedules':{},'checks':[],
       'formula_bindings':{'r3':{'target':'points','path':['query','value'],'symbols':{'系数':ref('factor'),'时长':{'path':['args',1]}}}}}
    rules={'r1':{'quote':'按实际类别取标准','phase':'project_policy'},'r2':{'quote':'按实耗时比较标准取系数','phase':'project_policy'},'r3':{'formula':'系数*时长','quote':'每条积分=系数×时长','phase':'project_policy'}}
    bad=deepcopy(f);bad['metrics']['points']['expr']=ref('factor')
    assert inline_actual_row_metrics(bad,data,'people',{'points'},rules)==[] and 'factor' in bad['metrics']
    evidence=inline_actual_row_metrics(f,data,'people',{'points'},rules)
    assert len(evidence)==2 and set(f['metrics'])=={'points'} and set(f['metrics']['points']['rules'])=={'r1','r2','r3'}
    assert f['formula_bindings']['r3']['symbols']['系数']=={'path':['args',0]}
    assert coverage(rules,{'project_policy':f},phases=['project_policy'],required_ids=['r3'],metrics=f['metrics'],parameters={'la':2,'lb':3,'fast':1,'slow':D('.5')},keys=['id'],formula_bindings=f['formula_bindings'])


def test_explicit_same_record_mean_inherits_verified_missing_predicates_and_zero_denominator():
    from bonus_agent.adaptive_compiler import inherit_explicit_same_record_membership
    rule={'formula':'S/N','quote':'设N为合格记录数，S为合格记录积分合计，A=S/N；N为0时A取0。','phase':'project_policy'}
    rules={'R1':rule};status=op('eq',fld('status'),'有效');period=op('in_period',fld('day'))
    count=query('events','count_distinct',fld('event_id'),where=op('and',status,period),match={'id':key('id')},empty='zero')
    available={'metrics':{'n':{'expr':count}}};summed=query('events','sum',fld('points'),where=status,match={'id':key('id')},empty='zero')
    f={'metrics':{'s':{'expr':summed,'rules':[]},'mean':{'expr':op('if',op('eq',ref('n'),0),0,op('div',ref('s'),ref('n'))),'rules':['R1']}},
       'formula_bindings':{'R1':{'target':'mean','symbols':{'S':ref('s'),'N':ref('n')}}}}
    datasets={'events':{'grain':{'kind':'unique','keys':['event_id'],'duplicates':'error'}}}
    proof=inherit_explicit_same_record_membership(f,available,rules,datasets)
    assert proof and f['metrics']['s']['expr']['query']['where']==count['query']['where']
    assert coverage(rules,{'project_policy':f},phases=['project_policy'],metrics={**available['metrics'],**f['metrics']},keys=['id'],formula_bindings=f['formula_bindings'])
    f['metrics']['mean']['expr']=op('div',ref('s'),ref('n'))
    with pytest.raises(ProgramError,match='零|为0'):coverage(rules,{'project_policy':f},phases=['project_policy'],metrics={**available['metrics'],**f['metrics']},keys=['id'],formula_bindings=f['formula_bindings'])


def test_parameter_provenance_requires_actual_used_source_not_unrelated_check():
    from bonus_agent.adaptive_compiler import bind_actual_parameter_provenance
    from bonus_agent.commission_sources import ParameterTable
    c=Catalog([]);c.tables={'T1':ParameterTable('T1','policy.pptx',1,1,'参数表',[['类别','系数'],['A','1.2']])}
    rules={'R1':{'quote':'本页系数是明确标准，不能从业务数据推测。','phase':'project_policy','source':{'file':'policy.pptx','where':'第1页'},'parameter_provenance':True}}
    f={'metrics':{'actual':{'expr':param('factor'),'rules':[]}},'parameters':{'factor':{'source':{'table':'T1','row':2,'column':2},'kind':'number','unit':'raw','rules':[]}},'schedules':{},'checks':[{'expr':True,'rules':['R1']}]}
    with pytest.raises(ProgramError,match='尚未进入'):coverage(rules,{'project_policy':f},phases=['project_policy'],validate_literals=False)
    proof=bind_actual_parameter_provenance(c,f,rules)
    assert proof['R1'][0]['id']=='factor' and f['parameters']['factor']['rules']==['R1']
    assert coverage(rules,{'project_policy':f},phases=['project_policy'],validate_literals=False)
    f['metrics']['actual']['expr']=1
    with pytest.raises(ProgramError,match='没有与该来源匹配'):bind_actual_parameter_provenance(c,f,rules)


def test_money_flow_obligations_cannot_precede_coefficients_or_person_allocation():
    for text,level,operation,phase in [
        ('奖金总额 | 合同净收入×合同费率×质量系数','primary','calculation','hold_policy'),
        ('履约暂扣=奖金总额×暂扣率','primary','calculation','hold_policy'),
        ('正常可分配=奖金总额-履约暂扣','primary','calculation','hold_policy'),
        ('存在欠款的合同剩余金额整笔记为客户欠款暂扣，正常分配为0。','primary','assignment','hold_policy'),
        ('有欠款的合同剩余部分（奖金总额-质量暂扣）整笔记为欠款暂扣，正常分配为0。','primary','calculation','hold_policy'),
        ('两类暂扣分开记；清偿后分别补发。','primary','assignment','hold_policy'),
        ('每个合同正常可分配金额先四舍五入到两位。','primary','calculation','hold_policy'),
        ('员工按编号汇总正常可分配份额后四舍五入到两位。','person','calculation','roster'),
        ('合同金额=数量×单价','primary','calculation','project_policy'),
        ('按原表字段名关联客户编码。','source','binding','reference_mapping'),
    ]:
        u={'R1':{'file':'rules','where':'1','text':text}}
        clause={'quote':text,'meaning':text,'kind':'policy','level':level,'operation':operation}
        ob,_=validate_clause_chunk(u,{'units':{'R1':{'disposition':'operative','reason':'原文','clauses':[clause]}}})
        assert ob['R1:1']['phase']==phase,(text,ob)


def test_reference_only_records_are_not_required_reverse_foreign_keys():
    from bonus_agent.adaptive_compiler import normalize_reference_relationships
    from bonus_agent.adaptive_sources import check_relationships
    scope={'population':{'dataset':'orders'}}
    reference={'datasets':{'budget':{'purpose':'lookup','relationships':[{'fields':['region'],'target':'orders','target_fields':['region'],'cardinality':'at_least_one','rules':['R1']}]}}}
    ob={'R1':{'phase':'scope_mapping','operation':'population','quote':'参考表中有但订单中不存在的对象不参与核算。'}}
    changes=normalize_reference_relationships(scope,reference,ob)
    assert len(changes)==1 and reference['datasets']['budget']['relationships'][0]['cardinality']=='optional_many'
    datasets={'orders':Dataset({'region':{}},(Record({'region':'A'},'sale1'),Record({'region':'A'},'sale2'))),
              'budget':Dataset({'region':{}},(Record({'region':'A'},'budget1'),Record({'region':'B'},'budget2')))}
    proof=check_relationships(datasets,reference['datasets'])
    assert proof['budget:0']['matched']==1 and proof['budget:0']['optional_missing']==1
    with pytest.raises(ProgramError,match='缺少明确允许'):normalize_reference_relationships(scope,reference,{})


@pytest.mark.parametrize('quote',[
    '参考数据里有、但销售单里没有的客户或金额，不参与核算，不影响结果。',
    '参考表中有但订单中不存在的对象不参与核算。',
    '辅助资料中存在、而主数据中未包含的记录，不纳入计算。',
])
def test_explicit_reference_population_boundary_cannot_be_lost_as_context(quote):
    from bonus_agent.adaptive_rules import primary_population_invariants
    from bonus_agent.adaptive_compiler import normalize_reference_relationships
    units={'U':{'file':'actual_rules.md','where':'第2行','text':quote}}
    model={'units':{'U':{'disposition':'context','reason':'误认为背景说明','clauses':[]}}}
    rules,_=validate_clause_chunk(units,model)
    assert primary_population_invariants(rules)==['U:1']
    assert rules['U:1']['quote']==quote
    ref={'datasets':{'budget':{'purpose':'lookup','relationships':[{'fields':['id'],'target':'main','target_fields':['id'],'cardinality':'at_least_one','rules':[]}]}}}
    normalize_reference_relationships({'population':{'dataset':'main'}},ref,rules)
    assert ref['datasets']['budget']['relationships'][0]['cardinality']=='optional_many'


def test_explicit_primary_marker_filter_is_not_a_reference_row_value_constraint():
    text='本批销售明细中「剔除」列值为「剔除」的行不参与核算；「判断」列值为「剔除」的行不参与核算。判断列中的数值本身不是剔除标记。'
    unit={'file':'rules','where':'1','text':text}
    rules,_=validate_clause_chunk({'R':unit},{'units':{'R':{'disposition':'operative','reason':'实际筛选',
        'clauses':[{'quote':text,'meaning':text,'kind':'validation','level':'source','operation':'validation'}]}}})
    assert rules['R:1']['phase']=='scope_mapping' and rules['R:1']['operation']=='population'


def test_literal_file_month_partitions_use_all_actual_physical_rows_and_not_project_unique_keys():
    from bonus_agent.adaptive_compiler import normalize_reference_checks,validate_primary_source_month_partitions
    quote='两份交易明细文件覆盖互不重叠的月份：2–3月、4–5月。原始表头和全部物理行保留；不要重复导入相同交易数据。'
    unit={'file':'source_rules.md','where':'第3行','text':quote}
    rules,_=validate_clause_chunk({'R':unit},{'units':{'R':{'disposition':'context','reason':'误认背景','clauses':[]}}})
    assert rules['R:1']['phase']=='scope_mapping' and rules['R:1']['operation']=='validation'
    c=Catalog([]);c.sheets={
        'S1':Sheet('S1','north.csv','north',[('期段','对象','销售额'),('202702','a',100),('202702','a',-50),('202703','b',23)]),
        'S2':Sheet('S2','south.csv','south',[('期段','对象','销售额'),('202704','a',40),('202705','c',0)])}
    ds={'label':'真实明细','fields':{'period':{'kind':'month','nullable':False},'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}},
        'sources':[{'sheet':sid,'header_row':1,'columns':{'period':'A','id':'B','amount':'C'}} for sid in c.sheets],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    scope={'datasets':{'transactions':ds},'population':{'dataset':'transactions','keys':['period','id'],'where':op('ne',fld('amount'),0),'rules':[]}}
    proof=validate_primary_source_month_partitions(c,scope,rules)['R:1']
    assert proof['declared_partitions']==[[2,3],[4,5]]
    assert proof['actual_files']['north.csv']['raw_rows']==3 and proof['actual_files']['south.csv']['raw_rows']==2
    # Repeated object keys represent legitimate details, not duplicate imports.
    pseudo={'id':'duplicate_project','expr':op('all',op('unique',{'dataset':'transactions','keys':['period','id']})),'message':'模型误用项目键','rules':['R:1']}
    other={'id':'unrelated','expr':op('gt',ref('amount'),0),'message':'独立条件','rules':['X']}
    reference={'datasets':{},'checks':[pseudo,other]};rules['X']={'quote':'另一个真实金额条件。'}
    evidence=normalize_reference_checks(scope,reference,rules,catalog=c)
    assert reference['checks']==[other] and evidence[0]['proof']['kind']=='physical_source_month_partitions'
    # The raw zero-value row is not included in the amount population, but
    # moving it to an overlapping month still violates the original file rule.
    c.sheets['S2'].rows[-1]=('202703','c',0)
    with pytest.raises(ProgramError,match='互斥文件月段'):
        validate_primary_source_month_partitions(c,scope,rules)


def test_actual_reference_boundary_overrides_incidental_business_label_not_mandatory_foreign_key():
    from bonus_agent.adaptive_compiler import normalize_reference_relationships
    text='参考表中有但订单中不存在的记录不参与核算。'
    unit={'file':'rules','where':'1','text':text}
    ob,_=validate_clause_chunk({'R1':unit},{'units':{'R1':{'disposition':'operative','reason':'实际边界',
        'clauses':[{'quote':text,'meaning':text,'kind':'validation','level':'primary','operation':'validation'}]}}})
    assert ob['R1:1']['phase']=='scope_mapping'
    ob.update({'R2':{'quote':'辅助参考数据只与订单明细匹配。'},'R3':{'quote':'每笔付款记录必须对应一个有效订单。'}})
    scope={'population':{'dataset':'orders'}}
    def ds(rules):
        return {'purpose':'business','relationships':[{'fields':['contract'],'target':'orders','target_fields':['contract'],'cardinality':'exactly_one','rules':rules}]}
    ref={'datasets':{'support_data':ds(['R2']),'payment_data':ds(['R2','R3'])}}
    normalize_reference_relationships(scope,ref,ob)
    assert ref['datasets']['support_data']['relationships'][0]['cardinality']=='optional_many'
    assert ref['datasets']['payment_data']['relationships'][0]['cardinality']=='exactly_one'


def test_reference_structural_single_key_and_redundant_count_use_actual_checks_only():
    from bonus_agent.adaptive_compiler import normalize_reference_checks
    scope={'population':{'dataset':'orders'},'datasets':{'orders':{'fields':{'customer':{}},'grain':{'kind':'detail','keys':[]}}}}
    lookup={'purpose':'lookup','fields':{'customer':{}},
        'grain':{'kind':'unique','keys':['customer'],'duplicates':'error','rules':['U']},'rules':[],
        'relationships':[{'fields':['customer'],'target':'orders','target_fields':['customer'],'cardinality':'optional_many','rules':['M']}]}
    unique=op('eq',op('count',op('distinct',fld('customer'))),op('count'))
    weaker=op('ge',op('count',op('matched',{'dataset':'lookup'})),0)
    v={'datasets':{'lookup':lookup},'checks':[
        {'id':'single','expr':unique,'message':'唯一键','rules':['U']},
        {'id':'repeat','expr':weaker,'message':'已关联的记录','rules':['M']},
        {'id':'unproven','expr':weaker,'message':'另一个不存在的约束','rules':['X']}]}
    proof=normalize_reference_checks(scope,v,{'U':{'quote':'实际唯一键'},'M':{'quote':'实际关联'},'X':{'quote':'另一约束'}})
    assert {x['check']['id'] for x in proof}=={'single','repeat'}
    assert [x['id'] for x in v['checks']]==['unproven']


def test_reference_not_null_and_unique_aliases_require_actual_typed_source_evidence():
    from bonus_agent.adaptive_compiler import normalize_reference_checks
    lookup={'fields':{'month':{'nullable':False},'customer':{'nullable':False},'rate':{'nullable':True}},
            'grain':{'kind':'unique','keys':['month','customer'],'duplicates':'error','rules':['K']},'rules':['K']}
    scope={'population':{'dataset':'main'},'datasets':{'main':{'fields':{},'grain':{'kind':'detail','keys':[]}}}}
    def check(id,expr,rules):return {'id':id,'expr':expr,'message':id,'rules':rules}
    refspec={'datasets':{'lookup':lookup},'checks':[
        check('required',op('and',op('not_null',fld('lookup.month')),op('not_null',fld('lookup.customer'))),['K']),
        check('unique',op('unique',{'dataset':'lookup','fields':['month','customer']}),['K']),
        check('unique_keys_alias',op('unique',{'dataset':'lookup','keys':['month','customer']}),['K']),
        check('optional',op('not_null',fld('lookup.rate')),['K']),
        check('partial',op('unique',{'dataset':'lookup','fields':['customer']}),['K']),
        check('wrong_rule',op('not_null',fld('lookup.customer')),['X'])]}
    ob={'K':{'quote':'实际唯一键'},'X':{'quote':'其他实际规则'}}
    evidence=normalize_reference_checks(scope,refspec,ob)
    assert {x['check']['id']:x['proof']['kind'] for x in evidence}=={'required':'physical_required_fields','unique':'physical_unique_grain','unique_keys_alias':'physical_unique_grain'}
    assert {x['id'] for x in refspec['checks']}=={'optional','partial','wrong_rule'}
    frozen=deepcopy(refspec)
    normalize_reference_checks(scope,refspec,ob);assert frozen==refspec


def test_reference_numeric_domain_is_not_inferred_from_ratio_type_or_null_policy():
    from bonus_agent.adaptive_compiler import normalize_unbacked_reference_domains
    from bonus_core.engine.adaptive import canonical_expression
    scope={'datasets':{'main':{'fields':{'id':{'kind':'id'}}}}}
    spec={'kind':'ratio','nullable':True,'label':'实际质量率','minimum':-100,'maximum':100,'rules':['R']}
    lookup={'fields':{'rate':spec},'grain':{'keys':[]},'rules':['R']}
    check={'id':'guessed','expr':op('and',op('gte',fld('lookup.rate'),-100),op('lte',fld('lookup.rate'),100)),
           'message':'猜测合理范围','rules':['R']}
    v={'datasets':{'lookup':lookup},'checks':[deepcopy(check)]}
    rules={'R':{'phase':'reference_mapping','quote':'实际质量率空值保留为空，不自动替换成零。'}}
    original=deepcopy(v)
    removed=normalize_unbacked_reference_domains(scope,v,rules)
    assert {x['kind'] for x in removed}=={'unbacked_field_bounds','unbacked_numeric_check'}
    assert v['checks']==[] and v['datasets']['lookup']['fields']['rate']=={'kind':'ratio','nullable':True,'label':'实际质量率','rules':['R']}
    # A genuine explicit raw-data bound must survive even if the model
    # incorrectly cites a different original rule in the candidate check.
    rules['B']={'phase':'reference_mapping','quote':'实际质量率取值范围为-20%至120%。'}
    v=deepcopy(original)
    assert normalize_unbacked_reference_domains(scope,v,rules)==[] and v==original
    assert canonical_expression(op('gte',fld('rate'),0),'2027-01')==op('ge',fld('rate'),0)
    assert canonical_expression(op('lte',fld('rate'),1),'2027-01')==op('le',fld('rate'),1)


def test_redundant_structural_check_normalization_requires_exact_typed_evidence():
    from bonus_agent.adaptive_compiler import normalize_reference_relationships,normalize_reference_checks
    scope={'population':{'dataset':'orders'},'datasets':{'orders':{'fields':{'id':{}},'grain':{'kind':'detail','keys':[]}}}}
    lookup={'purpose':'lookup','fields':{'id':{},'quality':{'nullable':True,'rules':['R3']}},
         'sources':[{'columns':{'id':'A','quality':'B'}}],
         'grain':{'kind':'unique','keys':['id'],'duplicates':'error','rules':['R2']},'rules':[],
         'relationships':[{'fields':['id'],'target':'orders','target_fields':['id'],'cardinality':'at_least_one','rules':['R1']}]}
    missing=op('count',op('filter',{'dataset':'lookup'},op('is_missing',fld('quality'))))
    fk=op('eq',op('count',op('filter',{'dataset':'lookup'},op('not',op('exists',{'dataset':'orders','where':op('eq',fld('orders.id'),fld('lookup.id'))})))),0)
    unique=op('eq',op('count',op('distinct',op('tuple',fld('id')))),op('count'))
    checks=[{'id':'fk','expr':fk,'message':'原关联缺失','rules':['R1']},
            {'id':'unique','expr':unique,'message':'不重复','rules':['R2']},
            {'id':'null','expr':op('eq',missing,missing),'message':'空值保留','rules':['R3']},
            {'id':'real','expr':op('gt',ref('computed'),0),'message':'实际业务计算条件','rules':['R2']}]
    v={'datasets':{'lookup':lookup},'checks':checks}
    ob={'R1':{'phase':'scope_mapping','operation':'population','quote':'参考表中有但订单中不存在的对象不参与核算。'},'R2':{'quote':'唯一编号'},'R3':{'quote':'空值保留为空，不替换为零。'}}
    normalize_reference_relationships(scope,v,ob)
    proofs=normalize_reference_checks(scope,v,ob)
    assert {x['proof']['kind'] for x in proofs}=={'physical_relationship','physical_unique_grain','physical_null_preservation'}
    assert [x['id'] for x in v['checks']]==['real']
    frozen=deepcopy(v);normalize_reference_checks(scope,v,ob);assert frozen==v
    # A different field relation is not silently treated as the validated one.
    changed=deepcopy(frozen);changed['datasets']['lookup']['relationships'][0]['target_fields']=['other']
    normalize_reference_checks(scope,changed,ob)
    assert 'fk' in [x['id'] for x in changed['checks']]


def test_literal_join_pair_uses_real_duplicate_header_occurrence():
    from bonus_agent.adaptive_compiler import normalize_reference_relationships
    c=Catalog([]);c.sheets={
        'S1':Sheet('S1','orders.xlsx','orders',[('简称','名称','简称'),('old','legal','actual')]),
        'S2':Sheet('S2','budget.xlsx','budget',[('名称','预算'),('actual',100)])}
    main={'sources':[{'sheet':'S1','header_row':1,'columns':{'old_alias':'A','legal_name':'B','current_alias':'C'}}]}
    lookup={'purpose':'lookup','sources':[{'sheet':'S2','header_row':1,'columns':{'label':'A','budget':'B'}}],
            'relationships':[{'fields':['label'],'target':'orders','target_fields':['legal_name'],'cardinality':'at_least_one','rules':['R2']}]}
    scope={'population':{'dataset':'orders'},'datasets':{'orders':main}}
    v={'datasets':{'budget':lookup}}
    rules={'R1':{'phase':'scope_mapping','operation':'population','quote':'参考表中有但订单中不存在的对象不参与核算。'},
           'R2':{'quote':'对应月份，简称2与名称，按实际金额和预算计算。'}}
    changes=normalize_reference_relationships(scope,v,rules,catalog=c)
    assert lookup['relationships'][0]['target_fields']==['current_alias']
    assert lookup['relationships'][0]['cardinality']=='optional_many'
    assert any(ch.get('field')=='label' and ch['target_field']=='current_alias' for ch in changes)


def test_explicit_duplicate_key_occurrence_prevents_review_from_swapping_columns():
    from bonus_agent.adaptive_compiler import normalize_primary_key_occurrences
    c=Catalog([]);c.sheets['S1']=Sheet('S1','orders.xlsx','orders',[('简称','编号','简称'),('old','1','actual')])
    fields={'group_key':{'kind':'text'},'raw_alias':{'kind':'text'},'id':{'kind':'id'}}
    mapping={'datasets':{'main':{'fields':fields,'sources':[{'sheet':'S1','header_row':1,'columns':{'group_key':'A','raw_alias':'C','id':'B'}}]}},
             'population':{'dataset':'main','keys':['id','group_key'],'where':True,'rules':['KEY']}}
    rules={'KEY':{'quote':'编号、简称2两列相同的行归为一个项目。','phase':'scope_mapping'},
           'SOURCE':{'quote':'两个同名简称列都保留；「简称2」对应后一个简称列。','phase':'reference_mapping'}}
    before=deepcopy(mapping)
    assert not normalize_primary_key_occurrences(c,mapping,{'KEY':rules['KEY']}) and mapping==before
    changes=normalize_primary_key_occurrences(c,mapping,rules)
    assert mapping['datasets']['main']['sources'][0]['columns']=={'group_key':'C','raw_alias':'A','id':'B'}
    assert changes and set(changes[0]['rules'])=={'KEY','SOURCE'}
    assert not normalize_primary_key_occurrences(c,mapping,rules)  # idempotent, no repeated swapping


def test_native_interval_schedules_are_compiled_by_actual_axis_not_copied_rates():
    from bonus_agent.commission_sources import ParameterTable
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,native_interval_layouts,normalize_calculation_phases
    from bonus_agent.adaptive_sources import read_schedules
    c=Catalog([]);c.tables['T1']=ParameterTable('T1','rate.pptx',1,1,'交易额阶梯提成',
        [['金额区间','新合同','老合同'],['100元以下','1%','0.5%'],['100元以上','2%','1%']])
    c.tables['T2']=ParameterTable('T2','rate.pptx',2,1,'质量毛利率系数',
        [['毛利率范围','质量系数'],['10%以下','0.7'],['10%以上','1.2']])
    tables=native_interval_layouts(c)
    assert set(tables)=={'T1','T2'} and len(tables['T1']['forms'])==2
    units={'T1R2':{'table':'T1','row':2,'text':'100元以下 | 1% | 0.5%'},
           'R1':{'text':'按超额累进方式计算阶梯提成，负基数按阶梯照算。'},
           'T2R2':{'table':'T2','row':2,'text':'10%以下 | 0.7'},
           'R2':{'text':'奖金总额 | 阶梯金额×质量系数'}}
    ob={'T1R2:1':{'unit':'T1R2','quote':units['T1R2']['text'],'meaning':'真实费率','phase':'project_policy','level':'primary','operation':'parameter'},
        'R1:1':{'unit':'R1','quote':units['R1']['text'],'meaning':'累计规则','phase':'project_policy','level':'primary','operation':'calculation'},
        'T2R2:1':{'unit':'T2R2','quote':units['T2R2']['text'],'meaning':'系数','phase':'project_policy','level':'primary','operation':'parameter'},
        'R2:1':{'unit':'R2','quote':units['R2']['text'],'meaning':'总额','phase':'project_policy','level':'primary','operation':'calculation'}}
    for rid,r in ob.items():r['kind']='table' if rid.startswith('T') else 'policy'
    normalize_calculation_phases(c,units,ob)
    assert ob['T2R2:1']['phase']=='coefficient_policy' and ob['R2:1']['phase']=='hold_policy'
    def request(name,data,prompt,validate,**kw):
        raise AssertionError('已审核的明确累进口径与物理格无需再请求模型')
    compiler=AdaptiveCompiler(c,'2027-01',request,lambda *a:None,{})
    fragment,covered=compiler._compile_native_schedules('project_policy',{k:v for k,v in ob.items() if v['phase']=='project_policy'},units)
    assert covered=={'T1R2:1'} and len(fragment['schedules'])==2
    schedules,_=read_schedules(c,fragment['schedules'])
    assert all(s.method=='progressive' and s.negative=='signed' for s in schedules.values())
    assert schedules['interval_T1_c2'].steps==((D(0),D('.01'),True),(D(100),D('.02'),True))
    assert compiler.state['receipts']['adaptive/project_policy/schedule/T1']['reviewer']=='程序'


def test_named_factor_table_is_whole_lookup_even_inside_a_progressive_amount_phase():
    from bonus_agent.commission_sources import ParameterTable
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_sources import read_schedules
    c=Catalog([]);c.tables['T1']=ParameterTable('T1','factors.docx',None,1,'检测系数按完整精度判档',
        [['检测分数','检测系数'],['X≥95','1.2'],['80≤X<95','1.0'],['X<80','0.5']])
    units={'U':{'table':'T1','row':2,'text':'X≥95 | 1.2'},'P':{'text':'任务金额按超额累进方式计算。'}}
    rules={'r1':{'unit':'U','quote':units['U']['text'],'meaning':'系数','kind':'table','phase':'project_policy'},
           'r2':{'unit':'P','quote':units['P']['text'],'meaning':'累进金额','kind':'policy','phase':'project_policy'}}
    def request(task,data,prompt,validate,**kw):
        assert data['program_contract']['method']=='whole'
        sid,=data['required_schedule_ids'];value={'schedules':{sid:{'bound_unit':'raw','rate_unit':'percent','method':'progressive','negative':'error','below':'first','includes':[True]*3,'rules':[]}}}
        validate(value);return value
    fragment,covered=AdaptiveCompiler(c,'2027-01',request,lambda *a:None,{})._compile_native_schedules('project_policy',rules,units)
    schedules,_=read_schedules(c,fragment['schedules'])
    schedule,=schedules.values();assert covered=={'r1'} and schedule.method=='whole'
    assert schedule.steps==((D(0),D('.5'),True),(D(80),D(1),True),(D(95),D('1.2'),True))


def test_actual_detail_attribute_uniqueness_is_not_amount_aggregation():
    from bonus_agent.adaptive_compiler import source_attributes,source_aggregates,_compile_prefix,_empty_fragment
    c=Catalog([]);c.sheets['S1']=Sheet('S1','detail.xlsx','detail',[('合同','币种','汇率','金额','记录'),('A','USD',7,100,'x'),('A','USD',7,120,'y'),('B','RMB',1,200,'z')])
    ds={'label':'原始明细','fields':{'id':{'kind':'id','nullable':False},'currency':{'kind':'text','nullable':False},'fx':{'kind':'number','nullable':False},'amount':{'kind':'money','nullable':False},'row_id':{'kind':'id','nullable':False}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','currency':'B','fx':'C','amount':'D','row_id':'E'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    scope={'datasets':{'detail':ds},'population':{'dataset':'detail','keys':['id'],'where':True,'rules':[]}}
    p=_compile_prefix(c,scope['datasets'],scope['population'],_empty_fragment(),'2027-01',calculate=False)
    attrs=source_attributes(scope,p)
    assert set(attrs)=={'source:detail:currency','source:detail:fx'}
    assert all(v['expr']['query']['duplicates']=='identical' for v in attrs.values())
    sums=source_aggregates(c,scope,{'R1':{'phase':'scope_mapping','quote':'先合计每个合同的金额。'}})
    assert set(sums)=={'source_sum:detail:amount'} and sums['source_sum:detail:amount']['expr']['query']['aggregate']=='sum'
    assert source_aggregates(c,scope,{'R1':{'phase':'scope_mapping','quote':'每个合同的金额从原件读取。'}})=={}


def test_actual_roster_share_content_overrides_conservative_text_type():
    from bonus_agent.adaptive_role_matrix import recognize_native_recipients
    c=Catalog([]);c.sheets['S1']=Sheet('S1','orders.xlsx','orders',[
        ('合同编号','金额'),('A',100),('B',100),('C',100),('D',100)])
    c.sheets['S2']=Sheet('S2','roster.xlsx','roster',[
        ('合同编号','设计组','角色分配比例'),('A','甲',.5),('B','乙','乙60%，丙40%'),('C','丁',None),('D',None,None)])
    def dataset(sheet,fields,columns):
        return {'label':sheet,'fields':fields,'sources':[{'sheet':sheet,'header_row':1,'columns':columns}],
                'grain':{'kind':'unique','keys':['id'],'duplicates':'error','rules':[]},'rules':[]}
    data={'orders':dataset('S1',{'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}},{'id':'A','amount':'B'}),
          'roster':dataset('S2',{'id':{'kind':'id','nullable':False},'name':{'kind':'text','nullable':True},
                               'share':{'kind':'text','nullable':True}},{'id':'A','name':'B','share':'C'})}
    rules={'D':{'quote':'名单分配比例为空值时，指定该角色分配比例为100%'},
           'P':{'quote':'角色为空时，记录为角色未分配。'},'M':{'quote':'按项目匹配角色名单。'}}
    pop={'dataset':'orders','keys':['id'],'where':True,'rules':[]}
    metrics={'base':{'label':'合计','expr':query('$project','sum',fld('amount')),'rules':[]}}
    plan={'population':pop,'metrics':metrics,'funding':{'total':'base','payable':'base','alloc':'base','destinations':{},
           'labels':{'total':'总额','alloc':'分配'},'summary_digits':2,'rules':[]}}
    p=CalculationProgram(compile_inputs(c,data,{}, {},period='202701'),plan,'2027-01')
    b=p.basis();matrix={'rows':{'design':{'source_label':'设计组'}}}
    recognised=recognize_native_recipients(c,matrix,rules,data,b)
    spec=recognised['design']['recipients'];assert spec['text_share']=='share' and spec['pairs']==[{'name':'name','share':'share'}]
    roster={'roles':{'design':{'label':'设计组','rate':1,'rules':[],'recipients':spec}},
            'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]}
    result=p.settlement(roster,b)
    assert {r['name']:r['amount'] for r in result['people']}=={'甲':D(50),'乙':D(60),'丙':D(40),'丁':D(100),'设计组未分配':D(150)}
    c.sheets['S2'].rows[2]=('B','乙','80%')
    scalar=recognize_native_recipients(c,matrix,rules,data,b)['design']['recipients']
    assert 'text_share' not in scalar and scalar['pairs'][0]['share']=='share'
    # A numeric share for a multi-person row is not assigned to the first
    # person by guessing. The ordinary factual clarification path is needed.
    c.sheets['S2'].rows=[('合同编号','设计组1','设计组2','角色分配比例'),('A','甲','乙',.5)]
    data['roster']['fields']['other']={'kind':'text','nullable':True}
    data['roster']['sources'][0]['columns']={'id':'A','name':'B','other':'C','share':'D'}
    assert recognize_native_recipients(c,matrix,rules,data,b) is None


def test_real_month_customer_product_sum_covers_source_without_recreating_amount():
    from bonus_agent.adaptive_compiler import (source_aggregates,source_primary_aggregate_contract,
        _empty_fragment,_compile_prefix)
    c=Catalog([]);c.sheets['S1']=Sheet('S1','orders.xlsx','detail',[
        ('月份','客户号','商品编号','销售金额(本位币)','行号'),
        ('202701','A','X',100,'1'),('202701','A','X',-180,'2'),('202702','A','X',20,'3')])
    ds={'label':'明细','fields':{'month':{'kind':'month','nullable':False},'client':{'kind':'id','nullable':False},
        'product':{'kind':'text','nullable':False},'amount':{'kind':'money','nullable':False},'line':{'kind':'id','nullable':False}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','client':'B','product':'C','amount':'D','line':'E'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    scope={'datasets':{'orders':ds},'population':{'dataset':'orders','keys':['month','client','product'],'where':True,'rules':[]}}
    rules={'R1':{'phase':'project_policy','quote':'先合计每个项目的销售额（计算基数）'},
           'R2':{'phase':'project_policy','quote':'1、所有奖励点数确认，均以商品在单个客户产生的月销售额为依据。'},
           'R3':{'phase':'project_policy','quote':'先合计每个项目的销售额，并且排除所有负数。'}}
    src=source_aggregates(c,scope,rules)
    metrics,proof=source_primary_aggregate_contract(c,scope,rules,src)
    assert set(proof)=={'R1','R2'} and len(metrics)==1
    mid=next(iter(metrics));assert metrics[mid]['expr']==ref('source_sum:orders:amount')
    fragment=_empty_fragment();fragment['metrics']={**src,**metrics}
    p=_compile_prefix(c,scope['datasets'],scope['population'],fragment,'2027-01~2027-02')
    assert {r['key_values']['month']:r['metrics'][mid] for r in p.basis()['projects'].values()}=={'202701':D(-80),'202702':D(20)}
    coverage(rules,{'project_policy':{'metrics':metrics}},phases=['project_policy'],required_ids=['R1','R2'])
    wrong=deepcopy(scope);wrong['population']['keys'].append('line')
    assert set(source_primary_aggregate_contract(c,wrong,rules,src)[1])=={'R1'}


def test_check_normalization_keeps_actual_sign_rules_and_removes_invented_checks():
    from bonus_agent.adaptive_compiler import normalize_unbacked_sign_checks
    rules={'sum':{'quote':'先合计每个订单的金额。'},'signed':{'quote':'基数为负数时照算，不记为0。'},
           'limit':{'quote':'有效交易的工时必须大于等于0。'},'range':{'quote':'成交比例不超过100%。'}}
    metrics={'fake':{'expr':op('ge',ref('amount'),0),'rules':['sum']},
             'actual':{'expr':op('ge',ref('hours'),0),'rules':['limit']}}
    fragment={'metrics':metrics,'formula_bindings':{},'checks':[
        {'id':'invented','expr':ref('fake'),'rules':['sum']},
        {'id':'wrong_signed','expr':op('ge',ref('amount'),0),'rules':['signed']},
        {'id':'real_limit','expr':ref('actual'),'rules':['limit']},
        {'id':'other','expr':op('le',ref('ratio'),1),'rules':['range']}]}
    removed,unused=normalize_unbacked_sign_checks(fragment,rules)
    assert {x['id'] for x in removed}=={'invented','wrong_signed'} and unused=={'fake'}
    assert [x['id'] for x in fragment['checks']]==['real_limit','other'] and set(metrics)=={'actual'}
    assert normalize_unbacked_sign_checks(fragment,rules)==([],set())


def test_guarded_invented_sign_checks_are_not_financial_constraints():
    from bonus_agent.adaptive_compiler import normalize_unbacked_sign_checks
    rules={'formula':{'quote':'本次可分配奖金=奖金总额-冻结奖金。'},
           'signed':{'quote':'负基数仍按同一公式计算，保留符号。'},
           'real_bound':{'quote':'已通过审批的工时不得为负。'},
           'balance':{'quote':'冻结奖金与正常奖金之和等于奖金总额。'}}
    available={'frozen':{'type':'bool','expr':False,'rules':[]},
               'net':{'type':'number','label':'本次可分配奖金','rules':['formula']},
               'hours':{'type':'number','label':'已通过审批的工时','rules':['real_bound']}}
    def check(i,expr,rs):return {'id':i,'expr':expr,'rules':rs,'message':i}
    sign=op('ge',ref('net'),0)
    fragment={'metrics':{},'formula_bindings':{},'checks':[
        check('guarded',op('or',ref('frozen'),sign),['formula']),
        check('conditional',op('if',ref('frozen'),True,sign),['signed']),
        check('legitimate',op('or',ref('frozen'),op('ge',ref('hours'),0)),['formula']),
        check('conservation',op('or',ref('frozen'),op('eq',ref('net'),10)),['balance']),
        check('combined_obligation',op('and',sign,op('eq',ref('net'),10)),['formula']),
        check('unknown_guard',op('or',ref('not_bound'),sign),['formula'])]}
    removed,_=normalize_unbacked_sign_checks(fragment,rules,available_metrics=available)
    assert {x['id'] for x in removed}=={'guarded','conditional'}
    assert {x['id'] for x in fragment['checks']}=={'legitimate','conservation','combined_obligation','unknown_guard'}
    assert normalize_unbacked_sign_checks(fragment,rules,available_metrics=available)==([],set())


def _diagnostic_program(rows):
    from bonus_core.engine.adaptive import Context
    fields={'id':{'kind':'id','nullable':False},'active':{'kind':'bool','nullable':False},'amount':{'kind':'money','nullable':True}}
    lookup=Dataset(fields,tuple(Record({'id':'A' if match else 'B', 'active':active,'amount':D(value) if value is not None else None},f'lookup.xlsx/Sheet1!{i+2}') for i,(match,active,value) in enumerate(rows)))
    primary=Dataset({'id':fields['id']},(Record({'id':'A'},'main.xlsx/Sheet1!2'),))
    plan={'population':{'dataset':'main','keys':['id'],'where':True,'rules':[]},
          'metrics':{'amount':{'label':'项目金额','expr':-10,'rules':[],'owner':'hold_policy','type':'number'}},
          'funding':{'total':'amount','payable':'amount','alloc':'amount','destinations':{},'labels':{'total':'总额','alloc':'分配'},'summary_digits':2,'rules':[]}}
    return CalculationProgram(Inputs({'main':primary,'lookup':lookup}),plan,'2027-03'),Context(keys={'id':'A'}),plan


@given(st.lists(st.tuples(st.booleans(),st.booleans(),st.one_of(st.none(),st.integers(-100,100))),max_size=18))
@example([])
@example([(False,True,9)])
@example([(True,False,9)])
@example([(True,True,None)])
@settings(max_examples=60,deadline=None)
def test_lookup_error_observation_matches_independent_physical_row_counts(rows):
    p,ctx,_=_diagnostic_program(rows)
    q=query('lookup','sum',fld('amount'),match={'id':key('id')},where=op('eq',fld('active'),True),empty='error',nulls='ignore')['query']
    matching=[r for r in rows if r[0]];selected=[r for r in matching if r[1]];values=[D(r[2]) for r in selected if r[2] is not None]
    if values:
        assert p.query(q,ctx)==sum(values,D(0));return
    with pytest.raises(ProgramError,match='没有可用匹配行') as caught:p.query(q,ctx)
    d=caught.value.details
    assert d['failure_code']=='lookup_empty' and d['source_row_count']==len(rows)
    assert d['matched_before_filter']==len(matching) and d['selected_row_count']==len(selected)
    assert d['usable_value_count']==0 and d['null_value_count']==len(selected)
    assert d['match_values']=={'id':'A'}
    assert d['empty_reason']==('empty_source' if not rows else 'no_key_match' if not matching else 'filtered_out' if not selected else 'all_values_null')


def test_failed_check_preserves_actual_expression_and_values_for_repair():
    p,_,plan=_diagnostic_program([])
    plan['checks']=[{'id':'sign','expr':op('ge',ref('amount'),0),'message':'金额非负','rules':['R'],'owner':'hold_policy'}]
    with pytest.raises(ProgramError,match='金额非负') as caught:CalculationProgram(p.inputs,plan,'2027-03').basis()
    d=caught.value.details
    assert d['failure_code']=='check_failed' and d['check_expression']==plan['checks'][0]['expr']
    assert d['evaluated']=={'decimal':False,'exact':False}
    assert d['referenced_metrics']['amount']['value']==D(-10) and d['object_key']=={'id':'A'}


def test_allocation_formula_and_pending_pool_are_person_stage_even_if_model_routes_primary():
    from bonus_agent.adaptive_rules import route_clause
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    q1='各岗位金额按已到分的合同分配金额乘制度岗位比例及个人份额，保留计算原值。'
    q2='合同金额包含待分配份额，不能把扣除待分配后的人员池当成合同总金额。'
    units={};ob={}
    for uid,q,kind in [('U1',q1,'policy'),('U2',q2,'validation')]:
        source={'text':q,'file':'policy.md','where':'line'};units[uid]=source
        clause={'unit':uid,'quote':q,'kind':kind,'level':'primary','operation':'calculation','phase':'project_policy'}
        assert route_clause(clause,source,None)=='roster'
        assert clause['level']=='person'
        ob[uid]={**clause,'level':'primary','phase':'project_policy','operation':'calculation'}
    normalize_calculation_phases(Catalog([]),units,ob)
    assert ob['U1']['phase']==ob['U2']['phase']=='roster'
    assert ob['U1']['operation']=='calculation' and ob['U2']['operation']=='validation'


def test_mixed_source_compounds_are_canonical_independent_of_model_sentence_grouping():
    from bonus_agent.adaptive_rules import explicit_closed_debt_membership
    from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
    debt='1. 本批2027年上半年按财务完整清单累计回顾。以月份、客户号、商品编号三键匹配欠款清单；清单内订单冻结，未列订单不冻结。其他暂扣仍按现行规则。'
    report='保留逐合同分配金额的核算明细及按人员汇总的最终金额。未提供具体岗位人员名单的份额单列为“岗位待分配”，与实名人员实发区分。合同金额包含对应待分配份额，不能把扣除待分配后的人员池当成合同总金额。'
    authority='- 全部考核系数均以业务订单表为准：每个订单按规则从参考表中取对应的系数。'
    units={u:{'text':q,'file':'confirmed.md','where':u} for u,q in [('D',debt),('P',report),('A',authority)]}
    def draft(q,level,operation,kind,disposition):
        return {'disposition':disposition,'reason':'模型合并段落',
                'clauses':[{'quote':q,'meaning':q,'level':level,'operation':operation,'kind':kind}]}
    original={'D':draft(debt,'source','population','policy','operative'),
              'P':draft(report,'report','report','output','output'),
              'A':draft(authority,'primary','parameter','policy','operative')}
    canonical,ob,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,original)
    assert [(rid,r['phase']) for rid,r in ob.items()]==[
        ('D:1','reference_mapping'),('D:2','coefficient_policy'),('D:3','hold_policy'),
        ('P:1','export'),('P:2','roster'),('P:3','roster'),
        ('A:1','reference_mapping'),('A:2','coefficient_policy')]
    assert canonical['P']['disposition']=='operative'
    assert all(r['quote'] in units[r['unit']]['text'] for r in ob.values())
    assert explicit_closed_debt_membership(ob['D:2']['quote'],debt)
    assert not explicit_closed_debt_membership(ob['D:2']['quote']+'，未到期豁免',debt)
    again,again_ob,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,deepcopy(canonical))
    assert again==canonical and again_ob==ob


@pytest.mark.parametrize('entity,key',[('订单','订单编号'),('合同','合同号'),('项目','客户号')])
def test_complete_debt_membership_proves_condition_route_not_a_money_coefficient(entity,key):
    from bonus_agent.adaptive_rules import verified_closed_debt_membership_routes,verified_recipient_route_overwrites
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    raw=f'1. 本批按财务完整清单累计回顾。以月份、{key}两键匹配欠款清单；清单内{entity}冻结，未列{entity}不冻结。其他暂扣仍按现行规则。'
    source={'text':raw,'file':'actual_policy.md','where':'5'};units={'D':source}
    proof=verified_closed_debt_membership_routes(units)['D'][0]
    assert proof['quote']==f'清单内{entity}冻结，未列{entity}不冻结'
    assert proof['phase']=='coefficient_policy' and proof['operation']=='adjustment' and proof['downstream_phase']=='hold_policy'
    assert proof['value_type']=='bool' and proof['does_not_change_money']
    before={'units':{'D':{'disposition':'operative','reason':'原件匹配及冻结','clauses':[{'quote':raw,'meaning':raw,'level':'source','operation':'binding','kind':'policy'}]}}}
    preflight_rule_candidate(units,before);request=deepcopy(before)
    clause=next(c for c in request['units']['D']['clauses'] if c['quote']==proof['quote']);clause.update(phase='hold_policy',operation='funding')
    effective=deepcopy(request);preflight_rule_candidate(units,effective)
    conflict=verified_recipient_route_overwrites(units,{'D':[proof]},before,request,effective)
    assert len(conflict)==1 and conflict[0]['requested']['phase']=='hold_policy' and conflict[0]['effective']['phase']=='coefficient_policy'
    assert not verified_closed_debt_membership_routes({'D':{**source,'text':raw+' 未到期欠款豁免冻结。'}})


@pytest.mark.parametrize('anchor,months,entity',[('量产',18,'项目'),('首次发货',6,'客户'),('签约',30,'合同')])
def test_proved_pure_category_route_is_readonly_but_actual_rule_content_remains_reviewable(anchor,months,entity):
    from bonus_agent.adaptive_rules import verified_derived_classification_routes,derived_classification_review_fields,verified_recipient_route_overwrites
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    from bonus_agent.adaptive_source_semantics import source_rule_review_instructions
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    from bonus_agent.commission_chain import reviewed_candidate
    from bonus_agent.adaptive_audit import review_evidence,VERSION
    from bonus_agent.recovery import fingerprint
    q=f'{anchor}后{months}个月的新{entity}会转为老{entity}'
    first='保留原始业务编号。';raw=first+'\n'+q
    source={'file':'actual_policy.pptx','where':'第2页','text':raw};units={'U':source}
    proofs=verified_derived_classification_routes(units);assert len(proofs['U'])==1
    proof=proofs['U'][0];assert proof['quote']==q and proof['phase']=='project_policy' and proof['operation']=='validation' and proof['value_type']=='category'
    assert 'program_verified_classification_routes' in source_rule_review_instructions({'units':units,'program_verified_classification_routes':proofs})
    draft={'units':{'U':{'disposition':'operative','reason':'实际原文分类和字段保留','clauses':[
        {'quote':first,'meaning':first,'level':'source','operation':'binding','kind':'policy'},
        {'quote':q,'meaning':q,'level':'primary','operation':'adjustment','kind':'policy'}]}}}
    preflight_rule_candidate(units,draft);actual=draft['units']['U']['clauses'][1];assert actual['operation']=='validation' and actual['phase']=='project_policy'
    fields=derived_classification_review_fields(units,draft);assert len(fields)==3 and fields[0]['path'][:4]==['units','U','clauses',1]
    view,projection=project_program_owned_review(draft,fields,owner='scope_mapping');assert projection['full_candidate_digest']==fingerprint(draft)
    assert view['units']['U']['clauses'][0]==draft['units']['U']['clauses'][0] and not {'phase','operation','level'}&view['units']['U']['clauses'][1].keys()
    assert view['units']['U']['clauses'][1]['quote']==q
    base=['units','U','clauses'];review=lambda p:{'status':'REVISE','reason':'actual source','patches':[p]}
    for patch in ({'op':'set','path':base+[1,'operation'],'value':'adjustment'},
                  {'op':'remove','path':base+[0]}, {'op':'remove','path':base+[1]},
                  {'op':'set','path':base+[1,'quote'],'value':first}):
        with pytest.raises(ProgramError):validate_projected_review_patch(review(patch),projection,owner='scope_mapping',task='actual',candidate=draft)
    editable=review({'op':'set','path':base+[1,'meaning'],'value':q+'，按实际制度确定分类'})
    validate_projected_review_patch(editable,projection,owner='scope_mapping',task='actual',candidate=draft)
    updated=reviewed_candidate('adaptive/rules/actual',draft,editable,{'units':units},owner='scope_mapping',adaptive=True)
    preflight_rule_candidate(units,updated);assert updated['units']['U']['clauses'][1]['operation']=='validation'
    response={'status':'PASS','reason':'核对实际期限、类别和程序证明的路由'}
    event={'node':'actual/独立复核','status':'PASS','result':response,'review_base':draft,'review_base_digest':fingerprint(draft),
        'request':{'semantic_review_policy':VERSION,'thinking':True,'actual_review_projection':projection,'simulated':True}}
    assert review_evidence([event],'actual',response,candidate=draft)['reviewed_full_candidate_digest']==fingerprint(draft)
    for suffix in ('，扣减奖金100元','，这类合同不参与核算','，特定产品除外','，费率改为1%'):
        bad={'U':{**source,'text':q+suffix}};assert not verified_derived_classification_routes(bad)
    assert not verified_derived_classification_routes({'U':{**source,'text':'示例：'+q}})
    assert not verified_derived_classification_routes({'U':{**source,'authority':{'owner':'coefficient_policy'}}})


@pytest.mark.parametrize('group,shares',[('售后支持人员',('35','65')),('设计成员',('12.5','87.5')),('技术角色',('20','80'))])
def test_category_standard_and_named_recipient_composition_use_proved_independent_routes(group,shares):
    from bonus_agent.adaptive_rules import (verified_derived_classification_routes,explicit_recipient_composition,verified_recipient_composition_routes,verified_rule_route_review_fields)
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    note='按照新订单的奖励标准执行（新客户标准也按照首次签约6个月为界限）'
    composition=f'{group}包括服务({shares[0]}%)、技术({shares[1]}%)'
    units={'R':{'text':'备注：\n'+note,'file':'actual_policy.pptx','where':'第6页'},
           'M':{'text':composition,'file':'actual_policy.pptx','where':'第3页'}}
    proof=verified_derived_classification_routes(units);assert 'R' in proof and 'M' not in proof
    future=next(p for p in proof['R'] if p['quote']==note);assert future['value_type']=='category_and_standard_applicability' and '冲突' in future['explanation']
    v=explicit_recipient_composition(composition);assert v['sum_percent']=='100' and [p['component'] for p in v['components']]==['服务','技术']
    assert not explicit_recipient_composition(f'{group}包括服务(30%)、技术(30%)')
    assert not explicit_recipient_composition(f'{group}包括服务(50%)、服务(50%)')
    assert not explicit_recipient_composition(composition+'，另外变更项目提成率')
    assert not verified_derived_classification_routes({'R':{**units['R'],'text':note+'，扣减奖金20元'}})
    assert not verified_derived_classification_routes({'R':{**units['R'],'text':note.replace('执行','执行，额外奖励3%')}})
    def row(q,kind,level='primary',operation='parameter'):
        return {'disposition':'operative','reason':'真实原文','clauses':[{'quote':q,'meaning':q,'kind':kind,'level':level,'operation':operation}]}
    draft={'units':{'R':row(note,'policy'),'M':row(composition,'table')}}
    preflight_rule_candidate(units,draft)
    assert draft['units']['R']['clauses'][0]['operation']=='validation'
    assert draft['units']['M']['clauses'][0]['phase']=='roster' and draft['units']['M']['clauses'][0]['operation']=='parameter'
    old={'units':{'R':row(note,'policy'),'M':row(composition,'table','person','adjustment')}}
    preflight_rule_candidate(units,old);assert old['units']['M']['clauses'][0]['operation']=='adjustment'
    assert verified_recipient_composition_routes(units,old)['M'][0]['operation']=='adjustment'
    fields=verified_rule_route_review_fields(units,draft);assert len(fields)==6
    editable,projection=project_program_owned_review(draft,fields)
    for uid in ('M','R'):
        assert 'operation' not in editable['units'][uid]['clauses'][0]
        with pytest.raises(ProgramError):validate_projected_review_patch({'status':'REVISE','patches':[{'op':'set','path':['units',uid,'clauses',0,'operation'],'value':'funding'}]},projection,owner='scope_mapping',task='actual',candidate=draft)
    assert editable['units']['M']['clauses'][0]['quote']==composition  # percentages remain visible and reviewable


def test_all_program_proved_source_effect_routes_use_same_readonly_review_protocol():
    from bonus_agent.adaptive_compiler import preflight_rule_candidate,source_semantic_recognizers
    from bonus_agent.adaptive_rules import verified_rule_route_review_fields
    from bonus_agent.adaptive_source_semantics import actual_source_effect_witness
    from bonus_agent.adaptive_review_packets import project_program_owned_review
    raw='先合计每个项目的销售金额，再按项目算阶梯提成和各项系数'
    units={'S':{'text':raw,'file':'rule.md','where':'第4行'}}
    draft={'units':{'S':{'disposition':'operative','reason':'实际原文','clauses':[{'quote':raw,'meaning':raw,'kind':'policy','level':'source','operation':'binding'}]}}}
    preflight_rule_candidate(units,draft);witness=actual_source_effect_witness(units,source_semantic_recognizers());assert witness['S']
    fields=verified_rule_route_review_fields(units,draft,source_effects=witness)
    assert fields and {p['path'][-1] for p in fields}=={'phase','level','operation','kind','meaning'}
    assert all(p['source']['route_kind']=='canonical_source_effect' for p in fields)
    view,_=project_program_owned_review(draft,fields);assert view['units']['S']['clauses'][0]['quote']==draft['units']['S']['clauses'][0]['quote']
    assert 'meaning' not in view['units']['S']['clauses'][0]
    editable=deepcopy(draft);editable['units']['S']['clauses'][0]['meaning']='尚未被原文独立证明的另一个说明'
    assert not any(p['path'][-1]=='meaning' for p in verified_rule_route_review_fields(units,editable,source_effects=witness))


@pytest.mark.parametrize('name,limit',[('分配名单','只取核算月的行'),('发放人员名单','仅取本期行'),('归属名册','筛选当期对应行')])
def test_actual_route_equivalence_uses_real_normalizer_not_a_hardcoded_failed_rule(name,limit):
    from bonus_agent.adaptive_rules import actual_normalized_rule_route,verified_rule_route_review_fields,route_clause
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    raw=f'{name}{limit}。';source={'text':raw,'file':'guide.md','where':'第3行'};units={'A':source}
    draft={'units':{'A':{'disposition':'operative','reason':'真实名单范围','clauses':[{'quote':raw,'meaning':raw,'kind':'policy','level':'source','operation':'population'}]}}}
    preflight_rule_candidate(units,draft);cl=draft['units']['A']['clauses'][0]
    assert (cl['phase'],cl['level'],cl['operation'])==('roster','person','binding')
    proof=actual_normalized_rule_route(source,cl);assert proof and {'level':'source','operation':'population'} in proof['equivalent_actual_input_routes']
    assert proof['quote']==raw and proof['route_kind']=='actual_normalized_route_equivalence'
    # The proof is the result of re-running the actual routing for every
    # advertised equivalent input pair, not a claim to an untested result.
    for trial in proof['equivalent_actual_input_routes']:
        probe={**cl,**trial};route_clause(probe,source,cl.get('formula'));assert all(probe[k]==cl[k] for k in ('level','operation','phase'))
    fields=verified_rule_route_review_fields(units,draft);view,projection=project_program_owned_review(draft,fields)
    assert view['units']['A']['clauses'][0]['quote']==raw and len(fields)==3
    with pytest.raises(ProgramError):validate_projected_review_patch({'status':'REVISE','patches':[{'op':'set','path':['units','A','clauses',0,'operation'],'value':'population'}]},projection,owner='scope_mapping',task='actual',candidate=draft)
    # A different real source clause which has no proved normalization
    # remains editable. Nor does a proven auxiliary filter become a primary
    # sales filter because their surface syntax is similar.
    plain={'quote':'按实际业务资料判断质量情况','meaning':'真实含义','kind':'policy','phase':'project_policy','level':'primary','operation':'calculation'}
    assert actual_normalized_rule_route({'text':plain['quote'],'file':'x','where':'1'},plain) is None
    assert not actual_normalized_rule_route({'text':'另一份规则','file':'x','where':'1'},cl)
    sales={**cl,'quote':'销售明细只取核算月的行。','phase':'scope_mapping','level':'source','operation':'population'}
    other={'text':sales['quote'],'file':'sales.md','where':'1'};p=actual_normalized_rule_route(other,sales)
    if p:assert p['phase']=='scope_mapping' and p['level']=='source'


@pytest.mark.parametrize('action',['验收','出货','回款'])
def test_review_projection_preserves_both_complete_literal_assignments(action):
    from bonus_agent.adaptive_source_semantics import source_effect_review_witness,complete_source_assignment_evidence,effective_source_review_semantics
    from bonus_agent.adaptive_compiler import preflight_rule_candidate,source_semantic_recognizers,canonicalize_reviewed_rule_proposals
    from bonus_agent.adaptive_source_semantics import actual_source_effect_witness
    raw=f'冻结金额 | 订单存在未{action}，冻结金额=订单奖金；订单全部已{action}，冻结金额=订单奖金*(1-质量系数)'
    units={'U':{'file':'actual_rules.xlsx','where':'Sheet1!5','text':raw}}
    witness=actual_source_effect_witness(units,source_semantic_recognizers());saved=deepcopy(witness)
    data=complete_source_assignment_evidence(units)['U'];assert data['condition_relationship']=='complementary' and len(data['branches'])==2
    assert data['branches'][0]['expression']=='订单奖金'
    review=source_effect_review_witness(witness);assert witness==saved
    if witness.get('U'):
        effect=next(e for e in review['U'] if e.get('complete_formula_contract'))
        assert effect['complete_formula_contract']['branches']==data['branches'] and 'formula' not in effect
    draft={'units':{'U':{'disposition':'operative','reason':'保留真实两个条件','clauses':[{'quote':raw,'meaning':raw,'level':'primary','operation':'funding','kind':'formula'}]}}}
    preflight_rule_candidate(units,draft);effective=effective_source_review_semantics(units,draft)['U'][0]
    assert effective['complete_formula_contract']['branches']==data['branches'] and effective['canonical_formula_field_is_not_full_contract']
    assert effective['formula_field_matches_original_assignment'] and effective['compiled_as_one_conditional_contract']
    _,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,draft['units']);assert rules['U:1']['paired_formula']['expressions']==[v['expression'] for v in data['branches']]
    wrong={**units['U'],'text':raw.replace('全部已'+action,'部分已'+action)}
    assert complete_source_assignment_evidence({'U':wrong})['U']['condition_relationship']=='not_proven'
    ambiguous=deepcopy(draft);ambiguous['units']['U']['clauses'][0]['quote']=wrong['text']
    assert not effective_source_review_semantics({'U':wrong},ambiguous)['U'][0]['compiled_as_one_conditional_contract']
    assert not complete_source_assignment_evidence({'U':{**units['U'],'title':'计算示例'}})


@pytest.mark.parametrize('entity,action',[('项目','回款'),('合同','验收'),('订单','出货')])
def test_source_review_focus_distinguishes_funding_action_from_membership_predicate(entity,action):
    from bonus_agent.adaptive_rules import verified_primary_funding_action_routes,verified_closed_debt_membership_routes,verified_recipient_route_overwrites
    from bonus_agent.adaptive_source_semantics import source_rule_review_instructions
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    raw=f'{entity}存在未{action}，整个{entity}冻结奖金发放';u={'A':{'text':raw,'file':'actual_rules.xlsx','where':'L1'}}
    proof=verified_primary_funding_action_routes(u)['A'][0]
    assert proof['phase']=='hold_policy' and proof['operation']=='funding' and proof['route_kind']=='primary_funding_action'
    assert not verified_closed_debt_membership_routes(u)
    draft={'units':{'A':{'disposition':'operative','reason':'实际冻结动作','clauses':[{'quote':raw,'meaning':raw,'level':'primary','operation':'funding','kind':'policy'}]}}}
    preflight_rule_candidate(u,draft);request=deepcopy(draft);request['units']['A']['clauses'][0].update(operation='adjustment',phase='coefficient_policy')
    out=deepcopy(request);preflight_rule_candidate(u,out)
    assert verified_recipient_route_overwrites(u,{'A':[proof]},draft,request,out)
    guidance=source_rule_review_instructions({'units':u,'program_verified_primary_funding_actions':{'A':[proof]}})
    assert 'program_verified_primary_funding_actions' in guidance and 'program_verified_funding_conditions' not in guidance
    assert 'program_verified_complete_formula_sources' not in guidance and 'program_verified_recipient_destinations' not in guidance
    debt=f'以月份、编号匹配欠款清单；清单内{entity}冻结，未列{entity}不冻结。'
    sources={'D':{'text':debt,'file':'debt.md','where':'1'}}
    assert not verified_primary_funding_action_routes(sources)
    predicate=verified_closed_debt_membership_routes(sources)
    assert predicate and 'program_verified_funding_conditions' in source_rule_review_instructions({'units':sources,'program_verified_funding_conditions':predicate})
    assert 'program_verified_primary_funding_actions' not in source_rule_review_instructions({'units':sources,'program_verified_funding_conditions':predicate})
    assert not verified_primary_funding_action_routes({'R':{'text':'某角色未分配金额计入事业部奖金包','file':'policy','where':'1'}})


def test_report_field_context_is_separately_owned_source_not_an_extra_quote():
    from bonus_agent.adaptive_rules import mark_contiguous_report_fields
    from bonus_agent.adaptive_source_semantics import source_rule_review_projection,source_rule_review_instructions
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    h='2. 计算列（每列都写成 Excel 公式，引用本行单元格和参数表）：';f='订单应得金额、质量暂扣、实际应发金额。'
    units={'header':{'file':'report.md','where':'第8行','text':h},'field':{'file':'report.md','where':'第9行','text':f}}
    mark_contiguous_report_fields(units);assert units['field']['report_field_list']['text']==h
    draft=deepcopy(units);visible,links=source_rule_review_projection(units,{'field':units['field']},{})
    assert visible['field']['text']==f and 'text' not in visible['field']['report_field_list'] and units==draft
    link=links['field'];assert link['owned_quote']==f and link['linked_source_unit']=='header' and link['linked_source_quote']==h
    assert link['linked_source_status']=='separate_source_requires_review' and link['linked_source_is_not_owned_quote']
    guidance=source_rule_review_instructions({'units':visible,'program_verified_report_field_contexts':links})
    assert 'program_verified_report_field_contexts' in guidance and '不复制' in guidance
    candidate={'units':{'field':{'disposition':'output','reason':'包含上下文标题','clauses':[{'quote':h,'meaning':h,'kind':'output','level':'report','operation':'report'},{'quote':f,'meaning':f,'kind':'output','level':'report','operation':'report'}]}}}
    preflight_rule_candidate({'field':units['field']},candidate)
    assert [c['quote'] for c in candidate['units']['field']['clauses']]==[f]
    ambiguous={**units,'duplicate':deepcopy(units['header'])};_,bad=source_rule_review_projection(ambiguous,{'field':units['field']},{})
    assert not bad


def test_native_table_context_links_are_exact_shared_and_page_scoped():
    from bonus_agent.adaptive_source_semantics import native_source_context_links,select_native_context_links,source_rule_review_instructions
    note='无本期目标的客户，客户任务系数固定为1';title='目标达成系数 | '+note;f='policy.pptx'
    unit=lambda row,text:{'file':f,'where':f'{f}/P7.T1.R{row}.C1','table':'T','row':row,'title':title,'table_header':['类别','低','高'],'text':text}
    units={'heading':{'file':f,'where':'第7页','text':note},'different_page':{'file':f,'where':'第8页','text':note},
           'header':unit(1,'类别 | 低 | 高'),'a':unit(2,'区域任务 | 0.5 | 1.1'),'b':unit(3,'客户任务 | 0.6 | 1.2')}
    chunk={k:units[k] for k in ('a','b')};original=deepcopy(units)
    links=native_source_context_links(units,chunk,{})
    assert units==original and set(links['sources'])=={'heading','header'} and set(links['rows'])=={'a','b'}
    assert all(x['owned_quote']==units[uid]['text'] and set(x['context_source_ids'])=={'heading','header'} for uid,x in links['rows'].items())
    assert links['sources']['heading']['linked_source_quote']==note and links['sources']['heading']['linked_source_is_not_owned_quote']
    assert links['sources']['heading']['linked_source_status']=='separate_source_requires_review'
    selected=select_native_context_links(links,{'b'});assert list(selected['rows'])==['b'] and set(selected['sources'])=={'heading','header'}
    assert 'program_verified_native_source_contexts' in source_rule_review_instructions({'units':{'b':units['b']},'program_verified_native_source_contexts':selected})
    assert not select_native_context_links(links,{'not_present'})
    # Ambiguous same-page context without reader IDs must not be labelled as
    # owned by one guessed source. Real reader IDs resolve the identity.
    duplicate={**units,'another_heading':deepcopy(units['heading'])}
    assert set(native_source_context_links(duplicate,chunk)['sources'])=={'header'}
    assert set(native_source_context_links(duplicate,chunk,title_sources={'T':[('heading',note)]})['sources'])=={'heading','header'}
    wrong_scope={**units,'heading':{**units['heading'],'file':'unrelated.pptx'}}
    assert set(native_source_context_links(wrong_scope,chunk,title_sources={'T':[('heading',note)]})['sources'])=={'header'}
    superseded={**units,'heading':{**units['heading'],'active_text':'新口径','superseded_entirely':True}}
    assert set(native_source_context_links(superseded,chunk,title_sources={'T':[('heading',note)]})['sources'])=={'header'}


def test_native_context_receipt_must_match_current_source_and_real_review():
    from bonus_agent.adaptive_source_semantics import native_source_context_links
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.recovery import fingerprint
    note='无年度任务的对象按规定的系数计算';source={'file':'a.pptx','where':'第3页','text':note}
    row={'file':'a.pptx','where':'a.pptx/P3.T2.R2.C1','table':'Q','row':2,'title':note,'text':'类别 | 0.7 | 1.05'}
    units={'p':source,'r':row};chunk={'r':row};receipt={'status':'PASS','semantic_review':{'semantic_review_policy':VERSION,'thinking':True,'decision':'PASS','response_digest':'actual-receipt'}}
    proof={'digest':fingerprint(source),'task':'adaptive/source-test','receipt':receipt,'proposal':{'disposition':'operative','clauses':[{'quote':note,'level':'primary','operation':'adjustment','phase':'coefficient_policy','kind':'policy'}]}}
    def status(p):return native_source_context_links(units,chunk,{'p':p})['sources']['p']
    approved=status(proof)
    assert approved['linked_source_status']=='separate_source_already_independently_reviewed' and approved['linked_source_accepted_clauses']==proof['proposal']['clauses']
    for invalid in ({**proof,'digest':'different-source'},
        {**proof,'receipt':{**receipt,'status':'REVISE'}},
        {**proof,'receipt':{**receipt,'semantic_review':{**receipt['semantic_review'],'simulated':True}}},
        {**proof,'proposal':{'disposition':'operative','clauses':[{'quote':'并不存在的条款'}]}}):
        link=status(invalid)
        assert link['linked_source_status']=='separate_source_requires_review' and 'linked_source_receipt' not in link


def test_native_table_row_scope_proves_already_reviewed_and_pending_siblings_without_expanding_packet():
    from types import SimpleNamespace
    from bonus_agent.adaptive_source_semantics import native_table_row_scope,select_native_table_row_scope,source_rule_review_instructions
    from bonus_agent.adaptive_rules import unit_chunks
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.commission_chain import validate_review_protocol
    from bonus_agent.recovery import fingerprint
    def row(t,n,content):return {'file':'policy.pptx','where':f'policy.pptx/P2.{t}.R{n}.C1','table':t,'row':n,'title':'实际制度表','text':content}
    p={'file':'policy.pptx','where':'第2页','text':'真实同页说明'}
    units={'prose':p,'H':{**row('T',1,'类别 | 比例'),'structural_header':True},'a':row('T',2,'销售 | 30%'),
           'b':row('T',3,'服务 | 20%'),'c':row('T',4,'研发 | 50%'),'other':row('U',2,'维护 | 10%')}
    receipt={'status':'PASS','semantic_review':{'semantic_review_policy':VERSION,'thinking':True,'decision':'PASS','response_digest':'actual-receipt'}}
    def selected(uid):return {'disposition':'operative','reason':'真实费率','clauses':[{'quote':units[uid]['text'],'meaning':'实际费率','kind':'table','phase':'roster','level':'person','operation':'parameter'}]}
    proofs={'a':{'digest':fingerprint(units['a']),'task':'adaptive/rules/old','receipt':receipt,'proposal':selected('a')}}
    tables={'T':SimpleNamespace(rows=[['类别','比例'],['销售','30%'],['服务','20%'],['研发','50%']])}
    owned={'b':units['b']};snapshot=deepcopy(units)
    scope=native_table_row_scope(units,owned,proofs,tables=tables);t=scope['T']
    assert units==snapshot and t['full_physical_directory_proved'] and not t['complete_current_table_owned'] and t['owned_unit_ids']==['b']
    status={r['unit']:r['status'] for r in t['actual_row_directory']}
    assert status=={'H':'structural_header','a':'separate_row_already_independently_reviewed','b':'owned_current_packet','c':'separate_row_pending_independent_review'}
    assert next(x for x in t['actual_row_directory'] if x['unit']=='a')['actual_review_receipt']['receipt_digest']==fingerprint(receipt)
    wrong=deepcopy(proofs);wrong['a']['digest']='foreign';assert native_table_row_scope(units,owned,wrong,tables=tables)['T']['actual_row_directory'][1]['status']=='separate_row_pending_independent_review'
    medium=native_table_row_scope(units,{'b':units['b'],'c':units['c']},proofs,tables=tables,max_preview_rows=2)
    sub=select_native_table_row_scope(medium,{'b'});assert sub['T']['owned_unit_ids']==['b']
    assert next(x for x in sub['T']['actual_row_directory'] if x['unit']=='c')['status']=='separate_row_current_batch_not_this_review'
    assert 'actual_row_quote' not in sub['T']['actual_row_directory'][1] and sub['T']['full_physical_directory_proved']
    data={'units':owned,'program_verified_native_table_row_scope':scope};assert 'program_verified_native_table_row_scope' in source_rule_review_instructions(data)
    draft={'units':{'b':selected('b')}}
    for foreign in ('a','c'):
        patch={'status':'REVISE','reason':'模型误认为全表缺行','patches':[{'op':'set','path':['units',foreign],'value':selected(foreign)}]}
        with pytest.raises(ProgramError,match='当前片实际原文') as exc:validate_review_protocol('adaptive/rules/current',draft,patch,data,owner='scope_mapping',require_reason=True)
        assert exc.value.details['cause']['actual_separate_native_rows'][foreign]['status']==status[foreign]
    replace={'status':'REVISE','reason':'跨片重复','replacement':{'units':{'a':selected('a')}}}
    with pytest.raises(ProgramError,match='当前片实际原文'):validate_review_protocol('adaptive/rules/current',draft,replace,data,owner='scope_mapping')
    valid={'status':'REVISE','reason':'真实当前行解释','patches':[{'op':'set','path':['units','b','clauses',0,'meaning'],'value':'实际服务占比20%'}]}
    validate_review_protocol('adaptive/rules/current',draft,valid,data,owner='scope_mapping')
    assert [list(x) for x in unit_chunks(units,max_units=8,max_chars=10000)]==[['prose'],['H','a','b','c'],['other']]
    assert [list(x) for x in unit_chunks(units,max_units=2,max_chars=10000)]==[['prose'],['H','a'],['b','c'],['other']]
    # A large actual table remains bounded in the prompt, while the program
    # proves its full directory. A non-header first row is a real pending
    # obligation, not automatically structural context.
    many={f'R{i}':row('B',i,f'类别{i} | 1%') for i in range(1,401)}
    large=native_table_row_scope(many,{'R200':many['R200']},tables={'B':SimpleNamespace(rows=[[f'类别{i}','1%'] for i in range(1,401)])})['B']
    assert large['full_physical_directory_proved'] and large['physical_nonempty_row_count']==400 and not large['directory_has_all_rows_in_payload']
    assert large['row_ownership_counts']['separate_row_pending_independent_review']==399 and len(large['actual_row_directory'])<=5
    assert next(r for r in large['actual_row_directory'] if r['unit']=='R1')['status']=='separate_row_pending_independent_review'


@settings(max_examples=25,deadline=None)
@given(st.integers(2,20),st.integers(1,8))
def test_physical_sheet_identity_normalizes_only_unique_real_source(width,extra):
    from openpyxl.utils import get_column_letter
    from bonus_agent.adaptive_sources import normalize_dataset_source_identities
    from bonus_agent.adaptive_compiler import _binding_context
    cat=Catalog([]);headers=tuple(f'字段{i}' for i in range(width))
    cat.sheets={'S1':Sheet('S1','a.xlsx','sheet1',[headers,(1,)*width]),
                'S2':Sheet('S2','b.xlsx','Sheet1',[headers,(2,)*width]),
                'S3':Sheet('S3','c.xlsx','Sheet1',[headers[:-1],(3,)*(width-1)]),
                'S4':Sheet('S4','d.xlsx','明细',[headers,(4,)*width])}
    make=lambda name:{'sheet':name,'header_row':1,'columns':{'first':'A','last':get_column_letter(width)}}
    sources=[make('sheet1'),make('Sheet1'),make('明细')];ds={'orders':{'sources':sources}};snapshot=deepcopy(ds)
    proof=normalize_dataset_source_identities(cat,ds)
    assert [s['sheet'] for s in sources]==['S1','S2','S4'] and [p['actual_sheet'] for p in proof]==['S1','S2','S4']
    assert proof[1]['resolution']=='exact_physical_name_and_unique_column_layout' and proof[1]['excluded_same_name_sources'][0]['id']=='S3'
    assert all(a['columns']==b['columns'] for a,b in zip(sources,snapshot['orders']['sources']))
    assert normalize_dataset_source_identities(cat,ds)==[]
    profile=_binding_context(cat,{'sheets':{k:{'kind':'data'} for k in cat.sheets}},'basis')
    assert all(p['id']==p['contract_sheet_value'] and 'sheet' not in p and p['physical_sheet_name']==cat.sheets[p['id']].name for p in profile)
    # A second equally compatible same-named workbook is not a guessable
    # source. Exact unique file qualification separately proves identity.
    cat.sheets['SX']=Sheet('SX','extra.xlsx','Sheet1',[headers+tuple(f'额外{i}' for i in range(extra)),(9,)*(width+extra)])
    ambiguous={'orders':{'sources':[make('Sheet1')]}}
    with pytest.raises(ProgramError) as exc:normalize_dataset_source_identities(cat,ambiguous)
    assert exc.value.details['failure_code']=='physical_sheet_identity' and {s['id'] for s in exc.value.details['compatible_physical_sources']}=={'S2','SX'}
    assert ambiguous['orders']['sources'][0]['sheet']=='Sheet1'
    qualified={'orders':{'sources':[{**make('Sheet1'),'file':'b.xlsx'}]}}
    normalize_dataset_source_identities(cat,qualified);assert qualified['orders']['sources'][0]['sheet']=='S2' and 'file' not in qualified['orders']['sources'][0]
    wrong={'orders':{'sources':[{**make('S2'),'file':'extra.xlsx'}]}}
    with pytest.raises(ProgramError):normalize_dataset_source_identities(cat,wrong)
    wrong_case={'orders':{'sources':[make('SHEET1')]}}
    with pytest.raises(ProgramError):normalize_dataset_source_identities(cat,wrong_case)


def test_physical_sheet_identity_is_canonical_for_parameter_and_schedule_cells():
    from bonus_agent.adaptive_sources import read_parameters,read_schedules
    cat=Catalog([]);cat.sheets={'S1':Sheet('S1','params.xlsx','费率',[('档位','比例'),('100元以下','5%'),('100元以上','8%')])}
    p={'rate':{'source':{'sheet':'params.xlsx/费率','row':2,'column':'B'},'kind':'ratio','unit':'percent','rules':[]}}
    values,_=read_parameters(cat,p);assert values['rate']==D('.05') and p['rate']['source']['sheet']=='S1'
    specs={'tier':{'layout':{'sheet':'费率','orientation':'rows','rows':[2,3],'band_column':1,'rate_column':2},
        'bound_unit':'raw','rate_unit':'percent','method':'progressive','negative':'signed','below':'first','includes':[True,True],'rules':[]}}
    tables,_=read_schedules(cat,specs);assert specs['tier']['layout']['sheet']=='S1' and tables['tier'].steps[1][1]==D('.08')


def test_progressive_policy_rejects_whole_rate_times_base():
    from bonus_agent.adaptive_compiler import verify_progressive_amounts
    rules={'R1':{'quote':'实际阶梯金额按超额累进计算。'}}
    schedules={'actual':{'method':'progressive','rules':['R1']}}
    bad={'amount':{'expr':op('mul',ref('base'),{'tier':{'schedule':'actual','value':ref('base'),'output':'rate'}}),'rules':['R1']},
         'base':{'expr':100,'rules':[]}}
    with pytest.raises(ProgramError,match='不能仅取整档费率'):verify_progressive_amounts(bad,schedules,rules,financial_ids={'amount','base'})
    good=deepcopy(bad);good['amount']['expr']={'tier':{'schedule':'actual','value':ref('base'),'output':'amount'}}
    verify_progressive_amounts(good,schedules,rules,financial_ids={'amount','base'})


def test_category_tiers_require_exact_observed_category_match():
    from bonus_core.engine.adaptive import Schedule
    c,ds,params,plan,_=fixture()
    inputs=compile_inputs(c,ds,params,{},period='202701')
    inputs.schedules={'north':Schedule(((D(0),D('.1'),True),),method='progressive'),
                      'south':Schedule(((D(0),D('.2'),True),),method='progressive')}
    selection={'tier':{'selectors':[key('office')],
                        'cases':[{'values':['N'],'schedule':'north'},{'values':['S'],'schedule':'south'}],
                        'value':ref('sales_net'),'output':'amount'}}
    plan['metrics']['gross']['expr']=selection
    p=CalculationProgram(inputs,deepcopy(plan),'2027-01');b=p.basis()
    amounts={v['key_values']['office']:v['total'] for v in b['projects'].values()}
    assert amounts=={'N':D('120'),'S':D('160')}
    broken=deepcopy(plan);broken['metrics']['gross']['expr']['tier']['cases'][0]['values']=['North office table']
    with pytest.raises(ProgramError,match='分类阶梯未覆盖实际取值'):
        CalculationProgram(inputs,broken,'2027-01').basis()
    broken=deepcopy(plan);broken['metrics']['gross']['expr']['tier']['cases'][1]['values']=['N']
    with pytest.raises(ProgramError,match='分类阶梯.*重复'):
        CalculationProgram(inputs,broken,'2027-01')


def test_regional_progressive_policy_requires_explicit_dispatch_not_fallback():
    from bonus_agent.adaptive_compiler import verify_progressive_amounts
    rules={'R1':{'quote':'按区域对应超额累进阶梯比例计算'}}
    schedules={s:{'method':'progressive','layout':{'table':s},'rules':['R1']} for s in ('A','B')}
    tier=lambda s:{'tier':{'schedule':s,'value':ref('base'),'output':'amount'}}
    bad={'base':{'expr':100,'rules':[]},'amount':{'expr':op('if',op('eq',key('office'),'North office table'),tier('A'),tier('B')),'rules':['R1']}}
    with pytest.raises(ProgramError,match='显式分类阶梯'):
        verify_progressive_amounts(bad,schedules,rules,financial_ids={'amount','base'})
    good=deepcopy(bad);good['amount']['expr']={'tier':{'selectors':[key('office')],'cases':[{'values':['N'],'schedule':'A'},{'values':['S'],'schedule':'B'}],'value':ref('base'),'output':'amount'}}
    verify_progressive_amounts(good,schedules,rules,financial_ids={'amount','base'})
    missing=deepcopy(good);missing['amount']['expr']['tier']['cases'].pop()
    with pytest.raises(ProgramError,match='显式分类阶梯') as failure:
        verify_progressive_amounts(missing,schedules,rules,financial_ids={'amount','base'})
    assert failure.value.details['dispatch_evidence']==[{'metric':'amount','selected_tables':['A'],
        'missing_tables':['B'],'explicit_selectors':True,'missing_classification_metrics':[]}]
    rules['R1']['quote']='按区域对应超额累进阶梯比例计算'
    recoded=deepcopy(good)
    recoded['source_category:orders:office']={'label':'区域（原文归类）','expr':key('office'),'rules':[]}
    with pytest.raises(ProgramError,match='显式分类阶梯') as failure:
        verify_progressive_amounts(recoded,schedules,rules,financial_ids={'amount','base'})
    assert failure.value.details['dispatch_evidence'][0]['missing_classification_metrics']==['source_category:orders:office']
    recoded['amount']['expr']['tier']['selectors']=[ref('source_category:orders:office')]
    verify_progressive_amounts(recoded,schedules,rules,financial_ids={'amount','base'})


@pytest.mark.parametrize('quote_form',['{rule}','分组规定 | {rule}','3. {rule}','分类政策 | 2、 {rule}'])
def test_literal_category_reassignment_uses_physical_field_and_exact_literal(quote_form):
    from bonus_agent.adaptive_compiler import literal_category_rules,_compile_prefix,_empty_fragment
    c,ds,params,plan,_=fixture()
    # Actual field names differ from the semantic IDs of the contract.
    for sheet in ('S1','S2'):
        src=c.sheets[sheet];i=0 if sheet=='S1' else 1
        src.rows[i]=tuple({'Office':'部门','Agreement':'客户','Contract':'客户'}.get(x,x) for x in src.rows[i])
    scope={'datasets':{'orders':ds['orders']},'population':plan['population']}
    rules={'R1':{'phase':'project_policy','quote':quote_form.format(rule='当部门=N，客户不等于0008，归类部门为A')}}
    metrics,covered=literal_category_rules(c,scope,rules,{})
    assert covered=={'R1'}
    f=_empty_fragment();f['metrics'].update(metrics)
    p=_compile_prefix(c,scope['datasets'],scope['population'],f,'2027-01')
    assert {v['key_values']['agreement']:v['metrics']['source_category:orders:office'] for v in p.basis()['projects'].values()}=={'0007':'A','0008':'S'}
    rules['R2']={'phase':'project_policy','quote':'当部门=N，归类部门为B'}
    assert literal_category_rules(c,scope,rules,{})==({},set())


@given(label=st.text(alphabet='归类指定适用范围区域部门合同分组政策0123456789',min_size=1,max_size=25),
       delimiter=st.sampled_from(['，',',','、']),identifier=st.text(alphabet='ABC012(）',min_size=1,max_size=20))
@settings(max_examples=40)
def test_category_rule_quote_granularity_preserves_exact_business_values(label,delimiter,identifier):
    from bonus_agent.adaptive_compiler import _literal_category_clause
    rule=f'当部门=N{delimiter}客户不等于{identifier}，归类部门为A'
    expected=(f'部门=N{delimiter}客户不等于{identifier}','部门','A')
    assert _literal_category_clause(rule)==expected
    assert _literal_category_clause(f'{label} | {rule}')==expected
    assert _literal_category_clause(f'示例 | {rule}') is None
    assert _literal_category_clause(f'{label} | {rule} | 另有规定') is None


def test_explicit_category_uses_original_identifier_punctuation_not_model_transcription():
    from bonus_agent.adaptive_compiler import literal_category_rules,_compile_prefix,_empty_fragment
    c,ds,_,plan,_=fixture()
    c.sheets['S1'].rows=[('客户','部门','Period','Net'),('合同(甲）','N','202701',100),('合同(甲)','N','202701',200)]
    c.sheets['S2'].rows=[('January transactions',),('Revenue','Period','部门','客户'),(50,'202701','N','合同(甲）')]
    scope={'datasets':{'orders':ds['orders']},'population':plan['population']}
    r={'R8':{'phase':'project_policy','quote':'所属类别 | 当部门=N，客户不等于合同(甲），归类部门为A'}}
    metrics,covered=literal_category_rules(c,scope,r,{})
    assert covered=={'R8'}
    f=_empty_fragment();f['metrics'].update(metrics)
    p=_compile_prefix(c,scope['datasets'],scope['population'],f,'2027-01')
    assert {x['key_values']['agreement']:x['metrics']['source_category:orders:office'] for x in p.basis()['projects'].values()}=={'合同(甲）':'N','合同(甲)':'A'}


def test_explicit_unassigned_role_funds_are_not_project_withholding():
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    units={'U1':{'text':'角色没分完的金额归入事业奖金池，按角色单独列出未分配金额。'},
        'U2':{'text':'服务支持 部分单独列出金额，记为“服务支持未分配”单独保留；'},
        'U3':{'text':'报表显示各角色分配金额。'},
        'U4':{'text':'每项目扣减后正常分配金额。'}}
    roles={f'{uid}:1':{'unit':uid,'quote':u['text'],'phase':'hold_policy','level':'primary','operation':'funding','formula':None} for uid,u in units.items()}
    roles['U3:1'].update(phase='export',level='report',operation='report')
    normalize_calculation_phases(Catalog([]),units,roles)
    assert [(roles[f'U{i}:1']['phase'],roles[f'U{i}:1']['level']) for i in (1,2)]==[('roster','person'),('roster','person')]
    assert roles['U3:1']['phase']=='export' and roles['U4:1']['phase']=='hold_policy'


@pytest.mark.parametrize('initial_level,initial_operation,kind',[
    ('primary','validation','validation'),('primary','calculation','policy'),
    ('source','validation','validation'),('report','report','output')])
def test_person_rounding_reconciliation_never_requires_unconfirmed_person_inputs_in_project_stage(initial_level,initial_operation,kind):
    from bonus_agent.adaptive_rules import explicit_person_rounding_clause
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    text='若逐人舍入后合计与理论分配总额存在差额，单列舍入对账，不擅自转加到人员。'
    unit={'file':'policy.md','where':'line','text':text}
    assert explicit_person_rounding_clause(text)
    proposal={'units':{'U':{'disposition':'operative','reason':'实际舍入差额规则',
        'clauses':[{'quote':text,'meaning':text,'level':initial_level,'operation':initial_operation,'kind':kind}]}}}
    rules,_=validate_clause_chunk({'U':unit},proposal)
    normalize_calculation_phases(Catalog([]),{'U':unit},rules)
    assert rules['U:1']['phase']=='roster' and rules['U:1']['level']=='person'
    assert not explicit_person_rounding_clause('每个项目的正常可分配金额先保留到分，之后才进行角色分配。')
    assert explicit_person_rounding_clause('按实际人员身份累计原值再四舍五入到两位。')


def test_review_exposes_the_same_operands_as_compilation_without_editing_source():
    from bonus_agent.adaptive_compiler import preflight_rule_candidate, canonicalize_reviewed_rule_proposals
    from bonus_agent.adaptive_recovery import effective_repair_conflicts
    from bonus_agent.commission_chain import apply_review_patches
    texts = {'U': '「折让+退款」= 销售额×折让率（补充制度第 5 条）',
             'V': '可用金额 = 销售额 − 折让+退款。',
             'W': '其他金额 = 销售额 − 服务费+补贴。'}
    units = {uid: {'text': text, 'file': 'rules.md', 'where': uid} for uid, text in texts.items()}
    before = {'units': {uid: {'disposition': 'operative', 'reason': '金额计算', 'clauses': [
        {'quote': text, 'meaning': text, 'kind': 'formula', 'level': 'primary', 'operation': 'funding'}
    ]} for uid, text in texts.items()}}
    patches = []
    for uid, expected in [('U', '销售额*折让率'), ('V', '销售额-(折让+退款)')]:
        patches.append({'op': 'set', 'path': ['units', uid, 'clauses', 0, 'formula'], 'value': expected})
    requested = apply_review_patches(before, patches, owner='scope_mapping')
    effective = deepcopy(requested)
    preflight_rule_candidate(units, effective)
    assert not effective_repair_conflicts(before, requested, effective)
    first = deepcopy(effective)
    preflight_rule_candidate(units, effective)
    assert first == effective
    assert effective['units']['W']['clauses'][0]['formula'] == '销售额-服务费+补贴'
    _, rules, _ = canonicalize_reviewed_rule_proposals(Catalog([]), units, effective['units'])
    assert rules['V:1']['defined_formula_symbols'] == {'折让+退款': 'U:1'}
    assert all(rules[uid+':1']['quote'] == text for uid, text in texts.items())
    wrong = deepcopy(effective)
    wrong['units']['V']['clauses'][0]['formula'] = '销售额+折让+退款'
    checked = deepcopy(wrong)
    preflight_rule_candidate(units, checked)
    assert effective_repair_conflicts(effective, wrong, checked)[0]['requested'] == '销售额+折让+退款'


def test_compound_source_amount_name_and_literal_citation_are_not_new_operands():
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    units={'R1':{'text':'每个项目都先算「减值+返还」=基数×(1−比率)（补充规则说明第13行）'},
           'R2':{'text':'可分配=基数−减值+返还'}}
    ob={'R1:1':{'unit':'R1','quote':units['R1']['text'],'formula':'基数*(1-比率)(补充规则说明第13行)','phase':'hold_policy'},
        'R2:1':{'unit':'R2','quote':units['R2']['text'],'formula':'基数-减值+返还','phase':'hold_policy'}}
    normalize_calculation_phases(Catalog([]),units,ob)
    assert ob['R2:1']['defined_formula_symbols']=={'减值+返还':'R1:1'}
    assert parse_literal_formula(ob['R1:1']['formula'],{'基数':ref('base'),'比率':ref('rate')})==op('mul',ref('base'),op('sub',{'num':'1'},ref('rate')))
    metrics={k:{'label':k,'expr':v,'rules':r} for k,v,r in [('base',100,[]),('rate',{'num':'.5'},[]),('combined',op('mul',ref('base'),op('sub',1,ref('rate'))),['R1:1']),('pay',op('sub',ref('base'),ref('combined')),['R2:1'])]}
    bindings={'R1:1':{'target':'combined','symbols':{'基数':ref('base'),'比率':ref('rate')}},'R2:1':{'target':'pay','symbols':{'基数':ref('base'),'减值+返还':ref('combined')}}}
    coverage(ob,{'hold_policy':{'metrics':metrics}},phases=['hold_policy'],formula_bindings=bindings,metrics=metrics)
    bindings['R2:1']['symbols']={'基数':ref('base'),'减值':ref('combined'),'返还':ref('rate')}
    metrics['pay']['expr']=op('add',op('sub',ref('base'),ref('combined')),ref('rate'))
    with pytest.raises(ProgramError,match='定义为一个完整金额指标'):
        coverage(ob,{'hold_policy':{'metrics':metrics}},phases=['hold_policy'],formula_bindings=bindings,metrics=metrics)


def test_named_intermediate_cannot_hide_inside_later_cap_and_round_or_bypass_eligibility():
    from bonus_agent.adaptive_rules import annotate_named_formula_dependencies
    rules={'a':{'unit':'U1','phase':'project_policy','quote':'| 1 | 折算后Y=X×E。 |','formula':'X*E'},
           'duplicate':{'unit':'U2','phase':'project_policy','quote':'1 | 折算后Y=X×E。','formula':'X*E'},
           'final':{'unit':'U3','phase':'hold_policy','quote':'有资格者最终应发=ROUND(min(max(Y,0),C),2)。无资格者最终应发直接为0。','formula':'ROUND(min(max(Y,0),C),2)'},
           'qualify':{'unit':'U4','phase':'project_policy','quote':'满足实际计奖条件才具有计奖资格。'}}
    annotate_named_formula_dependencies(rules)
    assert rules['a']['named_intermediate']['source_condition'] is False and rules['final']['defined_formula_symbols']=={'Y':'a'}
    mid=op('mul',ref('x'),ref('e'));exact_final=op('round',op('min',op('max',ref('y'),0),ref('cap')),2)
    metrics={k:{'label':k,'expr':v,'rules':r,'type':t} for k,v,r,t in [('x',1234,[],'number'),('e',1,[],'number'),('cap',1000,[],'number'),('eligible',True,['qualify'],'bool'),('y',mid,['a','duplicate'],'number'),('pay',op('if',ref('eligible'),exact_final,0),['final'],'number')]}
    bindings={rid:{'target':'y','symbols':{'X':ref('x'),'E':ref('e')}} for rid in ('a','duplicate')}
    bindings['final']={'target':'pay','symbols':{'Y':ref('y'),'C':ref('cap')}}
    def verify(m,b):return coverage(rules,{'project_policy':{'metrics':{k:v for k,v in m.items() if k!='pay'}},'hold_policy':{'metrics':{'pay':m['pay']}}},phases=['project_policy','hold_policy'],formula_bindings=b,metrics=m)
    assert verify(metrics,bindings)
    bad=deepcopy(metrics);wrong=deepcopy(bindings)
    bad['y']['expr']=op('round',op('min',op('max',mid,0),ref('cap')),2)
    for rid in ('a','duplicate'):wrong[rid]['path']=['args',0,'args',0,'args',0]
    with pytest.raises(ProgramError,match='完整中间值'):verify(bad,wrong)
    bad=deepcopy(metrics);bad['pay']['expr']=exact_final
    with pytest.raises(ProgramError,match='无资格者为0'):verify(bad,deepcopy(bindings))
    bad=deepcopy(metrics);wrong=deepcopy(bindings);bad['another_y']=deepcopy(bad['y']);wrong['duplicate']['target']='another_y'
    with pytest.raises(ProgramError,match='同一实际中间量'):verify(bad,wrong)


def test_native_final_only_binds_actual_symbols_and_compiles_original_literal_constants():
    from bonus_agent.adaptive_compiler import native_eligible_final_source,build_native_eligible_final
    from bonus_agent.adaptive_rules import annotate_named_formula_dependencies
    quote='有资格者最终应发=ROUND(min(max(Y,0),C),2)。无资格者最终应发直接为0。'
    rules={'q':{'quote':'满足实际计奖条件才具有计奖资格。'},'y':{'quote':'中间Y=X×E。','formula':'X*E','unit':'U1'},
           'f1':{'quote':quote,'formula':'ROUND(min(max(Y,0),C),2)','unit':'U2'},'f2':{'quote':quote,'formula':'ROUND(min(max(Y,0),C),2)','unit':'U3'}}
    annotate_named_formula_dependencies(rules);source=native_eligible_final_source({k:rules[k] for k in ('f1','f2')});assert source and len(source['rules'])==2
    available={'metrics':{'eligible':{'type':'bool','rules':['q']},'y':{'type':'number','rules':['y']},'cap':{'type':'number','rules':[]}},'parameters':{}}
    b={'symbols':{'Y':ref('y'),'C':ref('cap'),'0':param('fabricated_zero'),'2':param('fabricated_digits')},'eligibility':ref('eligible')}
    fragment=build_native_eligible_final(source,b,available,rules);target=source['target']
    assert fragment['parameters']=={} and set(b['symbols'])=={'Y','C'}
    assert fragment['metrics'][target]['expr']==op('if',ref('eligible'),op('round',op('min',op('max',ref('y'),{'num':'0'}),ref('cap')),{'num':'2'}),{'num':'0'})
    assert all(v['target']==target for v in fragment['formula_bindings'].values())
    with pytest.raises(ProgramError,match='资格'):build_native_eligible_final(source,{'symbols':b['symbols'],'eligibility':'cap'},available,rules)
    assert native_eligible_final_source({'f':{'quote':'有资格者最终应发=Y。','formula':'Y'}}) is None


def test_native_terminal_policy_requires_actual_unscaled_cap_and_all_object_checks():
    from types import SimpleNamespace
    from bonus_agent.adaptive_compiler import native_final_policy_evidence,native_direct_final_funding
    source={'target':'final','rules':['f'],'literal':'ROUND(min(max(Y,0),C),2)'}
    rules={'f':{'quote':'最终应发按实际公式。','formula':source['literal']},'cap':{'quote':'实际岗位上限1000元。'},
           'limit':{'quote':'上限作用于折算后的最终金额，不按出勤再次折算上限。'},
           'verify':{'quote':'不允许仅凭整批合计相等判定通过。','operation':'validation'}}
    m={'y':{'expr':1234,'rules':[]},'cap':{'expr':1000,'rules':['cap']},'eligible':{'expr':True,'rules':[]},
       'final':{'expr':op('if',ref('eligible'),op('round',op('min',op('max',ref('y'),0),ref('cap')),2),0),'rules':['f','limit','verify']}}
    compiled={'metrics':m,'parameters':{},'schedules':{},'formula_bindings':{'f':{'target':'final'}}}
    program=SimpleNamespace(_basis={'checks':{'projects':2,'arithmetic_checks':8}},inputs=SimpleNamespace(parameters={}),metrics=m)
    direct={'no_pool':[{'quote':'不设奖金池。'}]};selected={k:rules[k] for k in ('limit','verify')}
    proof=native_final_policy_evidence(source,compiled,program,selected,rules,direct)
    assert set(proof)=={'limit','verify'} and proof['verify']['proof']['arithmetic_checks']==8
    funding,_=native_direct_final_funding(source,compiled,{'f':rules['f'],**selected},direct);assert funding['alloc']==funding['total']=='final'
    assert native_direct_final_funding(source,compiled,{'f':rules['f'],'unproved':{}},direct) is None
    m['cap']['expr']=op('mul',1000,{'num':'.5'});program._basis['checks']['arithmetic_checks']=1
    assert native_final_policy_evidence(source,compiled,program,selected,rules,direct)=={}


def test_excel_readback_empty_text_is_blank_but_missing_money_is_not_zero(tmp_path):
    import xlsxwriter
    from openpyxl import load_workbook
    from bonus_agent.adaptive_export import _equal,_money_equal
    file=tmp_path/'report.xlsx'
    with xlsxwriter.Workbook(file) as book:
        sheet=book.add_worksheet();sheet.write(0,0,'');sheet.write(0,1,0);sheet.write(0,2,'reason')
    wb=load_workbook(file,read_only=True,data_only=True)
    try:a,zero,reason=next(wb.active.values)
    finally:wb.close()
    assert _equal(a,'') and _equal(a,None) and _equal(reason,'reason')
    assert not _equal(a,D(0)) and not _money_equal(a,D(0),2) and not _equal(zero,'')


def test_project_scope_query_alias_does_not_infer_whole_external_table():
    c,ds,params,plan,_=fixture()
    q=query('$project','sum',fld('revenue'))
    del q['query']['match'];plan['metrics']['sales_net']['expr']=q
    params['commission']['label']='实际单元格费率，仅描述'
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),deepcopy(plan),'2027-01')
    assert sorted(v['metrics']['sales_net'] for v in p.basis()['projects'].values())==[D(800),D(1200)]
    q['query']['dataset']='orders'
    with pytest.raises(ProgramError,match='match'):
        CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01')


def test_retain_reviewed_metric_groups_only_on_exact_financial_version():
    from bonus_agent.adaptive_compiler import retained_metric_groups,_empty_fragment
    from bonus_agent.commission_chain import source_binding_epoch
    from bonus_agent.recovery import fingerprint
    candidate=_empty_fragment();candidate['metrics']['qty']={'label':'实际数量','expr':1,'rules':['R1']}
    task='adaptive/project_policy/group/quantity'
    state={'revision_id':'v1','files':{'actual.xlsx':'hash'},'period':'202701','active_rules':[{'id':'r1'}],'specs':{},'receipts':{}}
    proof={'status':'PASS','reviewer':'independent','output':fingerprint(candidate)}
    state['prior_accepted_specs']={task:{'spec':candidate,'receipt':proof}}
    state['prior_binding_epoch']=source_binding_epoch(state)
    assert len(retained_metric_groups(state,'project_policy',{'R1':{}}))==1
    state['revision_id']='v2'
    assert retained_metric_groups(state,'project_policy',{'R1':{}})==[]
    state['revision_id']='v1';state['prior_accepted_specs'][task]['spec']['metrics']['qty']['expr']=2
    assert retained_metric_groups(state,'project_policy',{'R1':{}})==[]


def test_retained_group_does_not_keep_old_metrics_whose_actual_rule_moved_to_final_stage():
    from bonus_agent.adaptive_compiler import retained_metric_groups,_empty_fragment
    from bonus_agent.recovery import fingerprint
    fragment=_empty_fragment();fragment['metrics']={'factor':{'label':'实际系数','expr':1,'rules':['r1']},'premature_final':{'label':'旧封顶值','expr':ref('factor'),'rules':['r2']}}
    task='adaptive/project_policy/group/factor';receipt={'status':'PASS','reviewer':'fixture-pro','output':fingerprint(fragment)}
    state={'specs':{task:fragment},'receipts':{task:receipt}}
    rules={'r1':{'phase':'project_policy'},'r2':{'phase':'hold_policy'}}
    retained=retained_metric_groups(state,'project_policy',{'r1':rules['r1']},rules)
    assert len(retained)==1 and set(retained[0][2]['metrics'])=={'factor'}
    assert retained[0][1]['reassigned_components']['metrics']==['premature_final'] and 'premature_final' in fragment['metrics']
    fragment['metrics']['factor']['expr']=ref('premature_final');receipt['output']=fingerprint(fragment)
    assert retained_metric_groups(state,'project_policy',{'r1':rules['r1']},rules)==[]


def test_small_remaining_calculation_compiles_without_replanning_accepted_metrics():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,_empty_fragment
    from bonus_agent.recovery import fingerprint
    c,ds,_,plan,_=fixture();scope={'datasets':{'orders':ds['orders']},'population':plan['population']}
    units={'R1':{'text':'净销售额按合同合计','file':'policy.md','where':'第1行'},
           'R2':{'text':'奖励基数使用净销售额','file':'policy.md','where':'第2行'}}
    rules={rid:{'unit':rid,'quote':u['text'],'meaning':u['text'],'phase':'project_policy','kind':'policy','operation':'calculation'} for rid,u in units.items()}
    old=_empty_fragment();old['metrics']['sales_net']={**plan['metrics']['sales_net'],'rules':['R1']}
    task='adaptive/project_policy/group/base';state={'specs':{task:old},'receipts':{task:{'status':'PASS','reviewer':'independent','output':fingerprint(old)}}}
    obsolete=_empty_fragment();obsolete['metrics']['old_sales']={**old['metrics']['sales_net'],'expr':0}
    stale='adaptive/project_policy/group/obsolete_base';state['specs'][stale]=obsolete;state['receipts'][stale]={'status':'PASS','reviewer':'independent','output':fingerprint(obsolete)}
    calls=[]
    def request(name,data,prompt,validate,**kwargs):
        calls.append(name)
        assert '/group/remaining_' in name and '/outline' not in name
        assert set(data['rules'])=={'R2'} and 'sales_net' in data['available_metrics']
        v=_empty_fragment();v['metrics']['reward_basis']={'label':'奖励基数','expr':ref('sales_net'),'type':'number','rules':['R2']}
        missing=deepcopy(v);missing['metrics']['reward_basis']['rules']=[]
        with pytest.raises(ProgramError):validate(missing)
        validate(v);return v
    compiler=AdaptiveCompiler(c,'2027-01',request,lambda *args:None,state)
    result=compiler._compile_phase('project_policy',rules,rules,units,scope['datasets'],scope,_empty_fragment())
    assert len(calls)==1 and set(result['metrics'])=={'sales_net','reward_basis'}
    assert result['metrics']['sales_net']==old['metrics']['sales_net']


@pytest.mark.parametrize('failure_kind',['coverage','material','contract_after_replan'])
def test_actual_failed_metric_plan_reopens_only_local_output_contract_not_business_material(failure_kind):
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,_empty_fragment
    c,ds,_,plan,_=fixture();scope={'datasets':{'orders':ds['orders']},'population':plan['population']}
    units={'R1':{'text':'净销售额按合同合计','file':'policy.md','where':'第1行'},
           'R2':{'text':'奖励金额按净销售额核算','file':'policy.md','where':'第2行'}}
    rules={rid:{'unit':rid,'quote':u['text'],'meaning':u['text'],'phase':'project_policy','kind':'policy','operation':'calculation'} for rid,u in units.items()}
    calls=[];events=[]
    def request(name,data,prompt,validate,**kwargs):
        calls.append(name)
        if name.endswith('/outline'):
            v={'groups':[{'id':'base','purpose':'先真实基数','rules':['R1'],'metrics':{'sales_net':'净额'}},
                         {'id':'mistaken_plan','purpose':'误将金额只允许文字分类','rules':['R2'],'metrics':{'category_only':'类别'}}]}
        elif name.endswith('/group/base'):
            v=_empty_fragment();v['metrics']['sales_net']={**plan['metrics']['sales_net'],'rules':['R1']}
        elif name.endswith('/group/mistaken_plan'):
            raise ProgramError('计划输出不能表达实际金额' if failure_kind=='coverage' else '实际原始证明材料缺少',
                owner='project_policy',kind='material' if failure_kind=='material' else 'coverage',rules=['R2'],details={'local_attempts_exhausted':True})
        else:
            assert '/group/replan_' in name
            assert data['group']['metrics']=={} and data['group']['rules']==['R2']
            assert 'sales_net' in data['available_metrics']
            assert data['replan_evidence']['old_group']['metrics']=={'category_only':'类别'}
            if failure_kind=='contract_after_replan':
                raise ProgramError('实际合同仍不可能满足错误层级',owner='project_policy',kind='contract',details={'local_attempts_exhausted':True})
            v=_empty_fragment();v['metrics']['actual_reward']={'label':'实际奖励金额','type':'number','expr':ref('sales_net'),'rules':['R2']}
        validate(v);return v
    compiler=AdaptiveCompiler(c,'2027-01',request,lambda *args:events.append(args),{'specs':{},'receipts':{}})
    if failure_kind=='material':
        with pytest.raises(ProgramError,match='材料缺少'):
            compiler._compile_phase('project_policy',rules,rules,units,scope['datasets'],scope,_empty_fragment())
        assert not any('replan' in x for x in calls)
    elif failure_kind=='contract_after_replan':
        with pytest.raises(ProgramError) as failed:
            compiler._compile_phase('project_policy',rules,rules,units,scope['datasets'],scope,_empty_fragment())
        assert failed.value.details['ownership_candidates']==['R2']
        assert failed.value.details['failed_group']['rules']==['R2']
        assert calls.count('adaptive/project_policy/group/base')==1
    else:
        result=compiler._compile_phase('project_policy',rules,rules,units,scope['datasets'],scope,_empty_fragment())
        assert set(result['metrics'])=={'sales_net','actual_reward'}
        assert calls.count('adaptive/project_policy/group/base')==1
        assert len([x for x in calls if '/group/replan_' in x])==1
        assert any('local_replan' in x[0] and x[1] for x in events)


def test_ownership_repair_retains_a_verified_effect_through_revalidation():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler, canonicalize_reviewed_rule_proposals
    from bonus_agent.adaptive_recovery import effective_repair_conflicts
    from bonus_agent.commission_chain import apply_review_patches
    text = '供应商预算表只排除空白占位，缺失金额保持为空。'
    units = {'U': {'file': 'policy.md', 'where': '8', 'text': text}}
    proposals = {'U': {'disposition': 'operative', 'reason': '行范围', 'clauses': [
        {'quote': text, 'meaning': text, 'kind': 'policy', 'level': 'source', 'operation': 'population'}
    ]}}
    catalog = Catalog([])
    canonical, rules, _ = canonicalize_reviewed_rule_proposals(catalog, units, proposals)
    def ask(name, data, prompt, validate, **kwargs):
        before = {'assignments': {'U:1': {'level': 'source', 'operation': 'binding', 'reason': '仅参考表'}}}
        validate(before)
        patch = {'op': 'set', 'path': ['assignments', 'U:1', 'effect'], 'value': 'reference_binding'}
        requested = apply_review_patches(before, [patch], owner='scope_mapping')
        actual = deepcopy(requested)
        validate(actual)
        assert not effective_repair_conflicts(before, requested, actual)
        with pytest.raises(ProgramError, match='不一致'):
            validate(apply_review_patches(before, [dict(patch, value='funding')], owner='scope_mapping'))
        return actual
    state = {'identity': 'testing'}
    compiler = AdaptiveCompiler(catalog, '2027-02', ask, lambda *args: None, state)
    compiler._rule_ownership_context = (units, canonical, rules, 'answers')
    error = ProgramError('行范围错误', owner='scope_mapping', kind='coverage', details={'missing': ['U:1']})
    assert compiler.repair_rule_ownership(error)['U:1']['new_phase'] == 'reference_mapping'
    assert state['adaptive_rule_route_overrides']['U:1']['assignment']['effect'] == 'reference_binding'


def test_exhausted_actual_metric_group_can_reassess_rule_responsibility_without_changing_source():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,canonicalize_reviewed_rule_proposals
    from bonus_agent.recovery import fingerprint
    units={'U1':{'file':'policy.md','where':'1','text':'净销售额等于逐合同明细之和。'}}
    proposals={'U1':{'disposition':'operative','reason':'实际指标',
        'clauses':[{'quote':units['U1']['text'],'meaning':'实际净额','level':'primary','operation':'binding','kind':'policy'}]}}
    c=Catalog([]);canonical,obligations,_=canonicalize_reviewed_rule_proposals(c,units,proposals)
    rid='U1:1';old=obligations[rid]['phase'];assert old=='reference_mapping'
    calls=[];state={'identity':'test','specs':{},'receipts':{}}
    def request(name,data,prompt,validate,**kwargs):
        calls.append(name);assert set(data['missing_rules'])=={rid}
        v={'assignments':{rid:{'level':'primary','operation':'calculation','reason':'原文实际合同金额运算'}}}
        validate(v);state['specs'][name]=v;state['receipts'][name]={'status':'PASS','reviewer':'test-independent','output':fingerprint(v)}
        return v
    compiler=AdaptiveCompiler(c,'2027-01',request,lambda *a:None,state)
    compiler._rule_ownership_context=(units,canonical,obligations,'answers')
    err=ProgramError('真实合同编译耗尽',owner=old,kind='contract',details={'local_attempts_exhausted':True,'ownership_candidates':[rid]})
    moved=compiler.repair_rule_ownership(err)
    assert moved[rid]['new_phase']=='project_policy'
    assert compiler.repair_rule_ownership(err)=={} and len(calls)==1


def test_standalone_literal_amount_cannot_gain_unstated_freeze_round_or_sign_constraint():
    from bonus_agent.adaptive_compiler import materialize_literal_group,_empty_fragment
    quote='奖励总额 | 净额*费率';rules={'R':{'unit':'U','phase':'hold_policy','kind':'formula','operation':'funding','quote':quote,'formula':'净额*费率'}}
    units={'U':{'text':quote}};group={'rules':['R'],'metrics':{'total':'总额'}}
    v=_empty_fragment();v['metrics']={'total':{'label':'错误冻结金额','expr':op('if',ref('blocked'),0,op('round',op('mul',ref('net'),param('rate')),2)),'rules':['R'],'type':'number'},'fake_check':{'label':'非负','expr':op('ge',ref('total'),0),'type':'bool','rules':['R']}}
    v['formula_bindings']={'R':{'target':'total','symbols':{'净额':ref('net'),'费率':param('rate')},'path':['args',2,'args',0]}}
    v['checks']=[{'id':'nonnegative','expr':ref('fake_check'),'rules':['R'],'message':'无原文的检查'}]
    assert materialize_literal_group(v,group,rules,units)=='total'
    assert v['metrics']=={'total':{'label':'奖励总额','expr':op('mul',ref('net'),param('rate')),'rules':['R'],'type':'number'}} and v['checks']==[]
    assert v['formula_bindings']['R']['path']==[]
    rules['R']['quote']='如果未收款，奖励为0；否则净额*费率'
    assert materialize_literal_group(v,group,rules,units) is None


def test_complete_conditional_formula_compiles_actual_headers_and_both_branches():
    from bonus_agent.adaptive_compiler import (source_attributes,source_aggregates,source_conditional_formulas,
        _compile_prefix,_empty_fragment,_merge_fragment,materialize_literal_group)
    from bonus_agent.adaptive_rules import conditional_literal_definition
    c=Catalog([]);c.sheets['S1']=Sheet('S1','orders.xlsx','detail',[
        ('订单','交易币别','牌价','净额(本位币)'),
        ('A','EUR',4,100),('A','EUR',4,150),('B','CAD',None,-80)])
    ds={'label':'真实明细','fields':{'id':{'kind':'id','nullable':False},'currency':{'kind':'text','nullable':False},
        'rate':{'kind':'number','nullable':True},'amount':{'kind':'money','nullable':False}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','currency':'B','rate':'C','amount':'D'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    scope={'datasets':{'detail':ds},'population':{'dataset':'detail','keys':['id'],'where':True,'rules':[]}}
    quote='交易币属于EUR，计奖基数=净额/牌价*(牌价-0.12)，否则直接使用净额'
    rules={'R1':{'phase':'scope_mapping','quote':'合计每个订单的净额。'},
        'R2':{'unit':'U2','phase':'project_policy','kind':'formula','operation':'calculation',
              'quote':quote,'formula':'净额/牌价*(牌价-0.12)'}}
    p=_compile_prefix(c,scope['datasets'],scope['population'],_empty_fragment(),'2027-01',calculate=False)
    available={**source_attributes(scope,p),**source_aggregates(c,scope,rules)}
    f,proof=source_conditional_formulas(c,scope,rules,available)
    assert set(proof)=={'R2'} and len(f['metrics'])==1
    # A real source often states the raw sum and later calculation phases in
    # one sentence. The word 系数 must not move the prerequisite into that
    # later phase, or the exact conditional formula loses its raw operand.
    from bonus_agent.adaptive_rules import explicit_rule_effect
    mixed=deepcopy(rules);mixed['R1']['quote']='先合计每个订单的净额，再按订单计算奖金和各项系数'
    mixed['R1']['phase']=explicit_rule_effect(mixed['R1']['quote'])['phase']
    mixed_available={**source_attributes(scope,p),**source_aggregates(c,scope,mixed)}
    mixed_fragment,mixed_proof=source_conditional_formulas(c,scope,mixed,mixed_available)
    assert mixed['R1']['phase']=='project_policy' and set(mixed_proof)=={'R2'} and mixed_fragment==f
    mid=next(iter(f['metrics']));assert f['formula_bindings']['R2']['symbols']=={
        '交易币':ref('source:detail:currency'),'净额':ref('source_sum:detail:amount'),'牌价':ref('source:detail:rate')}
    combined=_empty_fragment();combined['metrics']=available;_merge_fragment(combined,f,'project_policy')
    b=_compile_prefix(c,scope['datasets'],scope['population'],combined,'2027-01').basis()
    assert {x['key_values']['id']:x['metrics'][mid] for x in b['projects'].values()}=={'A':D('242.5'),'B':D('-80')}
    binding=f['formula_bindings'];coverage(rules,{'project_policy':f},phases=['project_policy'],
        formula_bindings=binding,metrics=combined['metrics'],keys=['id'])
    # Accept a correctly stored old true-branch binding, but verify the
    # entire original condition and otherwise branch rather than just its RHS.
    legacy=deepcopy(binding);legacy['R2']['symbols'].pop('交易币');legacy['R2']['path']=['args',1]
    coverage(rules,{'project_policy':f},phases=['project_policy'],formula_bindings=legacy,metrics=combined['metrics'],keys=['id'])
    for wrong in (op('if',op('eq',ref('source:detail:currency'),'USD'),f['metrics'][mid]['expr']['args'][1],ref('source_sum:detail:amount')),
                  op('if',f['metrics'][mid]['expr']['args'][0],f['metrics'][mid]['expr']['args'][1],0)):
        bad=deepcopy(combined['metrics']);bad[mid]['expr']=wrong
        with pytest.raises(ProgramError,match='公式覆盖失败'):
            coverage(rules,{'project_policy':f},phases=['project_policy'],formula_bindings=binding,metrics=bad,keys=['id'])
    v=deepcopy(f);v['parameters']['invented_fallback']={'source':{'block':'U2','quote':'牌价','value':1}}
    v['metrics'][mid]['expr']['args'][1]=op('coalesce',v['metrics'][mid]['expr']['args'][1],param('invented_fallback'))
    assert materialize_literal_group(v,{'rules':['R2'],'metrics':{mid:'基数'}},rules,{'U2':{'text':quote}})==mid
    assert v['metrics'][mid]['expr']==f['metrics'][mid]['expr'] and not v['parameters']
    assert conditional_literal_definition({**rules['R2'],'quote':quote+'，特殊订单另行处理'}) is None
    assert source_conditional_formulas(c,scope,rules,{k:x for k,x in available.items() if not k.endswith(':rate')})==(_empty_fragment(),{})
    # Removing a unit suffix is only an alias, never authority to pick one
    # of two real columns with different currency units.
    c.sheets['S1']=Sheet('S1','orders.xlsx','detail',[
        ('订单','交易币别','牌价','净额(本位币)','净额(原币)'),
        ('A','EUR',4,100,25),('A','EUR',4,150,37.5),('B','CAD',None,-80,-80)])
    ds['fields']['other_amount']={'kind':'money','nullable':False}
    ds['sources'][0]['columns']['other_amount']='E'
    assert source_conditional_formulas(c,scope,rules,available)==(_empty_fragment(),{})


@given(st.integers(-100000,100000),st.integers(1,1000),st.integers(0,100),st.booleans())
@settings(max_examples=25,deadline=None)
def test_conditional_formula_property_signed_amounts_and_source_constants(amount,rate,offset,convert):
    from bonus_agent.adaptive_rules import conditional_literal_definition,compile_conditional_literal
    quote=f'币种为ABC，计奖额=原始额/比值*(比值-{offset})，否则取原始额'
    definition=conditional_literal_definition({'quote':quote,'formula':f'原始额/比值*(比值-{offset})'})
    assert definition and definition['selector']=='币种'
    expr=compile_conditional_literal(definition,{'币种':ref('currency'),'原始额':ref('amount'),'比值':ref('rate')})
    c,ds,params,plan,_=fixture()
    plan['metrics']={'currency':{'label':'币种','expr':'ABC' if convert else 'XYZ','rules':[]},
        'amount':{'label':'原始额','expr':amount,'rules':[]},'rate':{'label':'比值','expr':rate,'rules':[]},
        'out':{'label':'计算额','expr':expr,'rules':[]}}
    plan['funding']={'total':'out','payable':'out','alloc':'out','destinations':{},
        'labels':{'total':'总额','alloc':'可分配'},'summary_digits':2,'rules':[]}
    b=CalculationProgram(compile_inputs(c,ds,{}, {},period='202701'),plan,'2027-01').basis()
    expected=F(amount,rate)*(rate-offset) if convert else F(amount)
    for project in b['projects'].values():
        assert abs(F(project['metrics']['out'])-expected)<=F(1,10**21)*max(1,abs(expected))


def test_explicit_period_average_uses_activity_months_and_never_future_months():
    from bonus_agent.adaptive_compiler import source_period_averages,_compile_prefix,_empty_fragment
    c=Catalog([]);c.sheets['S1']=Sheet('S1','detail.xlsx','detail',[('月份','客户','金额'),('202701','A',100),('202702','A',-20),('202703','A',0),('202703','B',50)])
    ds={'label':'真实明细','fields':{'month':{'kind':'month','nullable':False},'customer':{'kind':'text','nullable':False},'amount':{'kind':'money','nullable':False}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','customer':'B','amount':'C'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    scope={'datasets':{'detail':ds},'population':{'dataset':'detail','keys':['month','customer'],'where':op('ne',fld('amount'),0),'rules':[]}}
    rules={'R1':{'phase':'scope_mapping','quote':'先合计每个项目的金额。'},
           'R2':{'phase':'coefficient_policy','quote':'月平均出货：该客户本年1月到本月出货金额合计除以实际有出货的月份数。'},
           'R3':{'phase':'coefficient_policy','quote':'对应客户，计算库存金额与客户月平均金额之比。'}}
    period='2027-01~2027-03'
    p=_compile_prefix(c,scope['datasets'],scope['population'],_empty_fragment(),period,calculate=False)
    metrics,covered=source_period_averages(c,scope,rules,period,p)
    assert covered=={'R2'} and len(metrics)==1
    mid=next(iter(metrics));fragment=_empty_fragment();fragment['metrics']=metrics
    b=_compile_prefix(c,scope['datasets'],scope['population'],fragment,period).basis()
    assert {tuple(x['key_values'].values()):x['metrics'][mid] for x in b['projects'].values()}=={('202701','A'):D(100),('202702','A'):D(40),('202703','B'):D(50)}
    assert source_period_averages(c,scope,rules,'2027-02~2027-03',p)==({},set())
    # A reviewed paragraph can be split into the positive definition and
    # its explicit prohibition. The latter must not prompt another formula
    # in an earlier calculation stage, nor require a different numeric value
    # from the full-period average when both happen to be equal.
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    split={rid:{**r,'unit':rid,'level':'source' if rid=='R1' else 'primary','operation':'population' if rid=='R1' else 'calculation','kind':'policy'} for rid,r in rules.items()}
    split['R4']={'unit':'U','phase':'project_policy','level':'primary','operation':'calculation','kind':'policy',
                 'quote':'客户月平均出货按现行规则从本年1月累计至各订单所属月份，再除该客户实际有出货的月份数。'}
    split['R5']={'unit':'U','phase':'project_policy','level':'primary','operation':'validation','kind':'validation',
                 'quote':'不得用整个1–3月平均替代订单月。'}
    split['R6']={**split['R5'],'unit':'unrelated'}
    units={r['unit']:{'text':r['quote']} for r in split.values()}
    units['U']['text']=split['R4']['quote']+split['R5']['quote']
    normalize_calculation_phases(c,units,split)
    assert split['R4']['phase']==split['R5']['phase']=='coefficient_policy'
    assert split['R6']['phase']=='project_policy'
    metrics,covered=source_period_averages(c,scope,split,period,p)
    assert covered=={'R2','R4','R5'} and {'R4','R5'}<=set(metrics[mid]['rules'])
    fragment['metrics']=metrics
    b=_compile_prefix(c,scope['datasets'],scope['population'],fragment,period).basis()
    assert {tuple(x['key_values'].values()):x['metrics'][mid] for x in b['projects'].values()}=={('202701','A'):D(100),('202702','A'):D(40),('202703','B'):D(50)}
    # Equally valid extraction: the model keeps both sentences in one
    # clause. The executable obligation must be independent of segmentation.
    combined=deepcopy(split)
    combined['R4']['quote']+=combined.pop('R5')['quote']
    combined_metrics,combined_covered=source_period_averages(c,scope,combined,period,p)
    assert combined_covered=={'R2','R4'}
    assert combined_metrics[mid]['expr']==metrics[mid]['expr']
    # Do not silently treat an extra calculation policy in the same clause
    # as covered merely because a real average definition is also present.
    combined['R4']['quote']+='不足三个月时，分母取三个月。'
    _,unsafe_covered=source_period_averages(c,scope,combined,period,p)
    assert 'R4' not in unsafe_covered
    # A real typed month field accepts the aligned period-date anchor.
    fragment['metrics']['count']={'label':'活动月份数','expr':{'query':{'dataset':'$population','aggregate':'count_distinct','match':{'customer':key('customer')},'where':op('ge',fld('month'),{'period':'year_start'}),'value':fld('month'),'empty':'zero','nulls':'error'}},'rules':[]}
    _compile_prefix(c,scope['datasets'],scope['population'],fragment,period)


def test_chinese_rounding_precision_is_source_numeric_evidence_but_not_a_rate():
    from bonus_agent.adaptive_sources import read_literal
    from bonus_agent.adaptive_rules import validate_numeric_literals
    c=Catalog([]);text='每个订单正常可分配金额先四舍五入到两位（元）。'
    c.blocks['R1']={'file':'rules.md','where':'第2行','text':text}
    assert read_literal(c,{'block':'R1','quote':'先四舍五入到两位（元）','value':2})[0]==2
    with pytest.raises(ProgramError):read_literal(c,{'block':'R1','quote':'先四舍五入到两位（元）','value':3})
    obligations={'R1':{'quote':text}}
    validate_numeric_literals(op('round',ref('payable'),2),['R1'],obligations,owner='hold_policy')
    with pytest.raises(ProgramError):validate_numeric_literals(op('mul',ref('payable'),2),['R1'],obligations,owner='hold_policy')


def test_reference_snapshot_scope_is_not_a_filter_on_primary_orders():
    from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
    quotes = {
        'U1': '本批2027年1–3月现有滞销库存和逾期应收快照用于1–3月全部订单；',
        'U2': '对应客户，滞销库存金额/客户的月平均金额，查不到滞销库存金额时，匹配系数指定1',
        'U3': '对应客户，逾期应收款金额/客户的月平均金额，查不到逾期应收款金额时，匹配系数指定1',
        'U4': '本批2027年1–3月现有订单明细快照用于1–3月全部订单；',
        'U5': '现有滞销库存和未知指标快照用于全部订单；',
    }
    units = {u:{'file':'policy.md','where':f'第{i}行','text':q} for i,(u,q) in enumerate(quotes.items(),1)}
    proposals = {u:{'disposition':'operative','reason':'原文义务','clauses':[
        {'quote':q,'meaning':q,'kind':'policy','level':'primary' if u in ('U2','U3') else 'source',
         'operation':'adjustment' if u in ('U2','U3') else 'population'}]} for u,q in quotes.items()}
    canonical,rules,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,proposals)
    assert rules['U1:1']['phase']=='coefficient_policy'
    assert canonical['U1']['clauses'][0]['quote']==quotes['U1']
    assert rules['U4:1']['phase']==rules['U5:1']['phase']=='scope_mapping'
    assert len(rules)==5


def test_explicit_primary_month_key_enforces_selected_period_without_losing_history():
    """A model's omitted time predicate must not override the selected period."""
    ds=Dataset({'month':{'kind':'month'},'customer':{'kind':'text'},'amount':{'kind':'money'}},tuple(
        Record({'month':m,'customer':'A','amount':D(v)},f'sales!{i}')
        for i,(m,v) in enumerate([('202701',100),('202702',200),('202703',300),('202704',500)],2)))
    plan={'population':{'dataset':'sales','keys':['month','customer'],'where':op('ne',fld('amount'),0),'rules':[]},
          'metrics':{'current':{'label':'本期金额','expr':query('$project','sum',fld('amount')),'rules':[]},
                     'history':{'label':'历史累计','expr':query('sales','sum',fld('amount'),match={'customer':key('customer')},where=op('le',fld('month'),key('month'))),'rules':[]}},
          'funding':{'total':'current','payable':'current','alloc':'current','destinations':{},'labels':{'total':'总额','alloc':'可分配'},'summary_digits':2,'rules':[]}}
    p=CalculationProgram(Inputs({'sales':ds}),plan,'2027-03')
    basis=p.basis()
    assert len(basis['projects'])==1 and len(p.sales.rows)==4
    obj=next(iter(basis['projects'].values()))
    assert obj['key_values']['month']=='202703'
    assert obj['metrics']['current']==D(300) and obj['metrics']['history']==D(600)
    assert len(CalculationProgram(Inputs({'sales':ds}),plan,'2027Q1').basis()['projects'])==3
    # A distinctly declared accounting basis is not replaced with a cohort key.
    from datetime import date
    cohort=Dataset({**ds.fields,'receipt_date':{'kind':'date'}},(Record({'month':'202701','customer':'A','amount':D(500),'receipt_date':date(2027,3,2)},'receipt!2'),))
    explicit=deepcopy(plan);explicit['population']['where']=op('in_period',fld('receipt_date'))
    assert len(CalculationProgram(Inputs({'sales':cohort}),explicit,'2027-03').basis()['projects'])==1


def test_explicit_reference_amounts_use_known_group_scope_signed_ratio_missing_and_complete_identity():
    from bonus_agent.commission_sources import ParameterTable
    from bonus_agent.adaptive_compiler import (source_reference_adjustments,_compile_prefix,_empty_fragment,
        reference_ratio_families,native_progressive_contract,build_native_progressive_fragment)
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','sales.xlsx','sales',[('日期','客户','订单','销售金额'),
        ('202701','X','a',100),('202701','Y','b',50),('202701','Z','c',25)])
    c.sheets['S2']=Sheet('S2','滞销库存金额.xlsx','snapshot',[('客户','账户','库存金额'),
        ('X','x1',100),('X','x2',50),('Y','y1',0)])
    c.sheets['S3']=Sheet('S3','欠款冻结清单.xlsx','list',[('月份','客户','订单'),('202701','X','a')])
    c.sheets['S4']=Sheet('S4','质量率.xlsx','ratio',[('月份','客户','订单','实际质量率'),
        ('202701','X','a',0),('202701','Y','b',None),('202701','Z','c','25%')])
    c.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'库存金额VS客户月平均金额',
        [['比例','库存系数'],['100%以下','0.5'],['100%以上','0.8']])
    c.tables['T2']=ParameterTable('T2','policy.pptx',2,1,'质量参考系数',
        [['实际质量率范围','质量系数'],['10%以下','0.4'],['10%以上','0.9']])
    def dataset(label,sheet,kinds,keys=()):
        fields={k:{'kind':v,'nullable':k=='quality'} for k,v in kinds.items()}
        return {'label':label,'purpose':'lookup' if keys else 'business','fields':fields,
            'sources':[{'sheet':sheet,'header_row':1,'columns':{k:chr(65+i) for i,k in enumerate(kinds)}}],
            'grain':{'kind':'unique' if keys else 'detail','keys':list(keys),'duplicates':'error','rules':[]},'rules':[]}
    ds={'sales':dataset('销售明细','S1',{'month':'month','customer':'text','order':'id','amount':'money'}),
        'snapshot':dataset('滞销库存金额','S2',{'client':'text','account':'id','inventory':'money'},('client','account')),
        'freeze':dataset('欠款冻结清单','S3',{'m':'month','client':'text','id':'id'},('m','client','id')),
        'quality':dataset('实际质量率','S4',{'m':'month','client':'text','id':'id','quality':'ratio'},('m','client','id'))}
    scope={'datasets':{'sales':ds['sales']},'population':{'dataset':'sales','keys':['month','customer','order'],'where':True,'rules':[]}}
    shared=dict(dataset='$population',match={'customer':key('customer')},empty='zero',nulls='error')
    hm='source_period_average:sales:customer:month:amount'
    hist={hm:{'label':'按客户实际月平均金额','expr':op('div',{'query':{**shared,'aggregate':'sum','value':fld('amount')}},
        {'query':{**shared,'aggregate':'count_distinct','value':fld('month')}}),'type':'number','owner':'coefficient_policy','rules':['H']}}
    rules={'R1':{'unit':'U1','phase':'coefficient_policy','quote':'对应客户，滞销库存金额/客户的月平均金额，查不到滞销库存金额时，匹配系数指定1'},
        'R2':{'unit':'U2','phase':'coefficient_policy','quote':'欠款订单匹配到底稿，做标记不发'},
        'R3':{'unit':'U3','phase':'hold_policy','quote':'以完整订单键匹配欠款清单；清单内订单冻结，未列订单不冻结。'},
        'R4':{'unit':'U4','phase':'coefficient_policy','quote':'按订单准确匹配质量率，查不到质量率时，匹配系数指定1'}}
    units={r['unit']:{'text':r['quote']} for r in rules.values()};units['U1']['text']='库存比例 | '+rules['R1']['quote']
    schedules={'s':{'layout':{'table':'T1','orientation':'rows','rows':[2,3],'band_column':1,'rate_column':2},
                   'bound_unit':'percent','rate_unit':'raw','method':'whole','negative':'signed','below':'first','includes':[True,True],'rules':['R1']}}
    metrics,covered,proof=source_reference_adjustments(c,scope,ds,units,rules,hist,schedules)
    assert covered=={'R1','R2'} and len(metrics)==5 and 'project_ratio:R4' in proof
    # A reference amount, its ratio and its evaluated coefficient are three
    # different obligations. Only the actual latter producer closes this rule.
    from bonus_agent.adaptive_compiler import reference_amount_factor_requirements,reference_amount_factor_outputs
    required=reference_amount_factor_requirements(c,rules,schedules,scope,ds,hist)
    assert set(required)=={'R1'}
    amt,rat,fac=proof['R1']['metrics']
    graph={**hist,**metrics}
    assert set(reference_amount_factor_outputs(required['R1'],graph))=={fac}
    assert reference_amount_factor_outputs(required['R1'],{k:v for k,v in graph.items() if k!=fac})=={}
    for change in ('table','fallback','guard','source','denominator','null'):
        wrong=deepcopy(graph)
        if change=='table':wrong[fac]['expr']['args'][2]['tier']['schedule']='different_table'
        if change=='fallback':wrong[fac]['expr']['args'][1]={'num':'0'}
        if change=='guard':wrong[fac]['expr']['args'][0]=op('is_missing',{'ref':hm})
        if change=='source':wrong[amt]['expr']['query']['dataset']='freeze'
        if change=='denominator':wrong[rat]['expr']['args'][2]['args'][1]={'num':'100'}
        if change=='null':wrong[amt]['expr']['query']['empty']='zero'
        assert reference_amount_factor_outputs(required['R1'],wrong)=={},change
    # An independently reviewed detail view with two different accounts for
    # one customer is NOT a malformed unique-customer table. Sum its actual
    # physical records without changing the view or inferring a key.
    details=deepcopy(ds);details['snapshot']['grain']={'kind':'detail','keys':[],'duplicates':'identical','rules':[]}
    assert 'R1' not in source_reference_adjustments(c,scope,details,units,rules,hist,schedules,period='2027-01')[1]
    original_details=deepcopy(details)
    dmetrics,dcovered,dproof=source_reference_adjustments(c,scope,details,units,rules,hist,schedules,period='2027-01',distinct_detail_snapshots=True)
    assert details==original_details and 'R1' in dcovered and dmetrics==metrics
    witness=dproof['R1']['distinct_detail_snapshot']
    assert witness['actual_rows']==3 and witness['actual_groups']==2 and witness['actual_groups_with_multiple_distinct_records']==1
    assert witness['physical_identity_fields']==['client','account']
    dfrag=_empty_fragment();dfrag['metrics']={**hist,**dmetrics};dfrag['schedules']=schedules
    evaluated=_compile_prefix(c,details,scope['population'],dfrag,'2027-01').basis()['projects']
    assert {r['key_values']['customer']:r['metrics'][fac] for r in evaluated.values()}=={'X':D('.8'),'Y':D('.5'),'Z':D(1)}
    def not_proved(data):
        assert 'R1' not in source_reference_adjustments(c,scope,data,units,rules,hist,schedules,period='2027-01',distinct_detail_snapshots=True)[1]
    original_sheet=c.sheets['S2']
    for rows in ([('客户','账户','库存金额'),('X','x1',100),('X','x1',100)],
                 [('客户','账户','库存金额'),('X','x1',100),('X','x1',50)],
                 [('客户','并非账户的备注','库存金额'),('X','x1',100),('X','x2',50)],
                 [('客户','账户','库存金额','快照月份'),('X','x1',100,'202701'),('X','x2',50,'202702')]):
        c.sheets['S2']=Sheet('S2','滞销库存金额.xlsx','snapshot',rows)
        # An id-typed but physically nonidentifying field must not act as a key.
        if rows[0][1]=='并非账户的备注':
            c.sheets['S2']=Sheet('S2','滞销库存金额.xlsx','snapshot',[('客户','备注','库存金额'),*rows[1:]])
        not_proved(deepcopy(details))
    c.sheets['S2']=original_sheet
    without_identity=deepcopy(details);without_identity['snapshot']['fields'].pop('account');without_identity['snapshot']['sources'][0]['columns'].pop('account')
    not_proved(without_identity)
    # A real native coefficient-table caption is not a second project-level
    # check. Its exact physical page and uniquely matching amount definition
    # prove that it is the same ratio axis and actual downstream computation.
    from bonus_agent.adaptive_compiler import normalize_calculation_phases
    caption='库存金额VS客户月平均金额'
    caption_unit={'file':'policy.pptx','where':'第1页','text':caption}
    caption_rule={'unit':'UC','phase':'project_policy','level':'primary','operation':'validation','kind':'validation','quote':caption}
    with_caption={**rules,'RC':deepcopy(caption_rule)};with_units={**units,'UC':caption_unit}
    normalize_calculation_phases(c,with_units,with_caption)
    assert with_caption['RC']['phase']=='coefficient_policy'
    cap_metrics,cap_covered,cap_proof=source_reference_adjustments(c,scope,ds,with_units,with_caption,hist,schedules)
    assert 'RC' in cap_covered and len(cap_metrics)==len(metrics)
    assert 'RC' in cap_metrics[cap_proof['R1']['metrics'][1]]['rules']
    assert 'RC' in cap_metrics[cap_proof['R1']['metrics'][2]]['rules']
    # Similar words on another page, additional constraints, or ambiguous
    # complete definitions cannot be treated as proven aliases.
    unrelated={**with_units,'UC':dict(caption_unit,where='第7页')};bad_rules={**rules,'RC':deepcopy(caption_rule)}
    normalize_calculation_phases(c,unrelated,bad_rules);assert bad_rules['RC']['phase']=='project_policy'
    extra=caption+'，比例不得超过120%。';extra_rules={**rules,'RC':dict(caption_rule,quote=extra)}
    normalize_calculation_phases(c,{**with_units,'UC':dict(caption_unit,text=extra)},extra_rules);assert extra_rules['RC']['phase']=='project_policy'
    # An explicitly ambiguous second source-amount definition must retain its
    # own unresolved obligation rather than silently choose a matching title.
    ambiguous={**rules,'Rother':dict(rules['R1'],unit='Uother'),'RC':deepcopy(caption_rule)}
    normalize_calculation_phases(c,{**with_units,'Uother':units['U1']},ambiguous);assert ambiguous['RC']['phase']=='project_policy'
    # A split snapshot-applicability sentence is its own real obligation,
    # not a missing population filter. It must be linked to the actual
    # non-periodic reference amount query, without borrowing a history ID.
    snapshot_clause={'unit':'US','phase':'coefficient_policy','quote':'现有滞销库存快照用于全部订单；'}
    snapshot_rules={**rules,'RS':snapshot_clause}
    snapshot_units={**units,'US':{'text':snapshot_clause['quote']}}
    snapshot_metrics,snapshot_covered,snapshot_proof=source_reference_adjustments(c,scope,ds,snapshot_units,snapshot_rules,hist,schedules)
    assert 'RS' in snapshot_covered
    assert all('RS' in snapshot_metrics[mid]['rules'] for mid in snapshot_proof['R1']['metrics'])
    incomplete={**snapshot_rules,'RS':{**snapshot_clause,'quote':'现有滞销库存和未知指标快照用于全部订单；'}}
    assert 'RS' not in source_reference_adjustments(c,scope,ds,snapshot_units,incomplete,hist,schedules)[1]
    dated={**snapshot_rules,'RS':{**snapshot_clause,'quote':'本次2027年1–3月现有滞销库存快照用于1–3月全部订单；'}}
    assert 'RS' in source_reference_adjustments(c,scope,ds,snapshot_units,dated,hist,schedules,period='2027-03')[1]
    assert 'RS' not in source_reference_adjustments(c,scope,ds,snapshot_units,dated,hist,schedules,period='2027-04')[1]
    amount,ratio,factor=proof['R1']['metrics'];flag=proof['membership']['metric'];quality=proof['project_ratio:R4']['metric']
    frag=_empty_fragment();frag['metrics']={**hist,**metrics};frag['schedules']=schedules
    p=_compile_prefix(c,ds,scope['population'],frag,'2027-01')
    values={v['key_values']['customer']:tuple(v['metrics'][mid] for mid in (amount,ratio,factor,flag,quality)) for v in p.basis()['projects'].values()}
    assert values=={'X':(D(150),D('1.5'),D('.8'),True,D(0)),
        'Y':(D(0),D(0),D('.5'),False,None),'Z':(None,None,D(1),False,D('.25'))}
    quality_schedule={'layout':{'table':'T2','orientation':'rows','rows':[2,3],'band_column':1,'rate_column':2},
        'bound_unit':'percent','rate_unit':'raw','method':'whole','negative':'signed','below':'first','includes':[True,True],'rules':['R4']}
    frag['schedules']['quality_schedule']=quality_schedule
    family=reference_ratio_families(c,rules,proof,frag['schedules'])[0]
    related={**rules,'T':{'phase':'coefficient_policy','quote':'该类别的质量系数使用对应质量系数表。'}}
    assert 'T' in reference_ratio_families(c,related,proof,frag['schedules'])[0]['rules']
    native=native_progressive_contract(c,family,frag,rules)
    assert native['required_base']==quality and native['output']=='rate'
    compiled=build_native_progressive_fragment(family,{'base_metric':quality,'selectors':[],'cases':[{'values':[],'schedule':'quality_schedule'}]},
        frag,{},native,owner='coefficient_policy')
    md=next(iter(compiled['metrics']));frag['metrics'].update(compiled['metrics'])
    p=_compile_prefix(c,ds,scope['population'],frag,'2027-01')
    assert {v['key_values']['customer']:v['metrics'][md] for v in p.basis()['projects'].values()}=={'X':D('.4'),'Y':D(1),'Z':D('.9')}
    from bonus_agent.adaptive_compiler import source_reference_selection_checks,apply_actual_source_rule_links
    declaration={'A':{'phase':'reference_mapping','quote':'全部考核系数均以业务订单表为准'},
                 'C':{'phase':'coefficient_policy','quote':'每个订单按规则从参考表中取对应的系数'}}
    authority_scope=deepcopy(scope)
    assert apply_actual_source_rule_links(c,authority_scope,authority_scope['datasets'],declaration)
    assert 'A' in authority_scope['datasets']['sales']['rules']
    checks,selection=source_reference_selection_checks(scope,ds,declaration,frag['metrics'])
    assert set(selection['actual_factors'])=={factor,md}
    frag['checks'].extend(checks)
    assert len(_compile_prefix(c,ds,scope['population'],frag,'2027-01').basis()['projects'])==3
    assert source_reference_selection_checks(scope,ds,declaration,{'fake':{'label':'系数','expr':1,'owner':'coefficient_policy','type':'number'}})==([], {})
    unclear={**rules,'E':{'quote':'尾款未到期的订单不冻结。','phase':'hold_policy'}}
    no_flag=source_reference_adjustments(c,scope,ds,units,unclear,hist,schedules)[2]
    assert 'membership' not in no_flag
    from bonus_agent.adaptive_compiler import apply_actual_source_rule_links
    split_rules={**rules,'R3':{**rules['R3'],'phase':'coefficient_policy','quote':'清单内订单冻结，未列订单不冻结'},
                 'B':{'phase':'reference_mapping','quote':'以月份、客户、订单三键匹配欠款清单'}}
    split_metrics,split_covered,split_proof=source_reference_adjustments(c,scope,ds,units,split_rules,hist,schedules)
    assert 'R3' in split_covered and split_proof['membership']['match']==proof['membership']['match']
    assert apply_actual_source_rule_links(c,scope,{'freeze':ds['freeze']},split_rules)
    assert 'B' in ds['freeze']['rules']
    # The requested grouping field may differ from the unique row key. The
    # source node that happens to bind the reference must own its evidence.
    ds['snapshot']['grain']['keys']=['account']
    linkrules={**rules,
        'F':{'quote':'滞销库存金额按“客户”与销售单的客户匹配。','phase':'reference_mapping','operation':'binding'},
        'C':{'quote':'参考表中有但订单中不存在的对象不参与核算。','phase':'scope_mapping','operation':'population'},
        'P':{'quote':'项目的客户按当月销售单的「客户」列取。','phase':'reference_mapping','operation':'binding'},
        'G':{'quote':'参考数据（库存等）只跟销售单匹配，参考表之间不互相匹配。','phase':'reference_mapping','operation':'binding'}}
    early=deepcopy(scope);early['datasets']['snapshot']=deepcopy(ds['snapshot'])
    assert apply_actual_source_rule_links(c,early,early['datasets'],linkrules)
    rel=early['datasets']['snapshot']['relationships'][0]
    assert rel['fields']==['client'] and rel['target_fields']==['customer'] and rel['cardinality']=='optional_many'
    assert 'F' in rel['rules'] and 'P' in early['datasets']['sales']['fields']['customer']['rules']
    assert 'G' in early['datasets']['snapshot']['rules']
    assert apply_actual_source_rule_links(c,early,early['datasets'],linkrules)==[]
    proof2=coverage(linkrules,{'scope_mapping':early,'reference_mapping':{'datasets':{}}},phases=['reference_mapping'],validate_literals=False)
    assert set(proof2)=={'F','P','G'} and all(x['components'] for x in proof2.values())
    later={'snapshot':deepcopy(ds['snapshot'])}
    assert apply_actual_source_rule_links(c,scope,later,linkrules)
    assert later['snapshot']['relationships']==early['datasets']['snapshot']['relationships']
    native_metrics,_,native_proof=source_reference_adjustments(c,scope,ds,units,rules,hist,schedules)
    assert native_proof['R1']['metrics']==proof['R1']['metrics'] and native_metrics[amount]==metrics[amount]


def test_explicit_group_budget_uses_full_month_category_and_bound_reference_not_project_scope():
    from bonus_agent.commission_sources import ParameterTable
    from bonus_agent.adaptive_compiler import source_group_budget_coefficients,source_attributes,_compile_prefix,_empty_fragment
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','sales.xlsx','sales',[('日期','订单','门店','销售金额'),('202701','A','North',80),('202701','B','North',40),('202701','C','S',60),('202701','D','W',40)])
    c.sheets['S2']=Sheet('S2','budget.xlsx','budget',[('统计月份','计划门店','预算金额'),('202701','north',200),('202701','S',0)])
    c.tables['T1']=ParameterTable('T1','policy.pptx',1,1,'预算达成任务系数',[['','100%以下','100%以上'],['门店任务','0.5','1.2']])
    def fields(**kinds):return {k:{'kind':v,'nullable':False} for k,v in kinds.items()}
    sale={'label':'原始销售','fields':fields(month='month',order='id',shop='text',amount='money'),'sources':[{'sheet':'S1','header_row':1,'columns':{'month':'A','order':'B','shop':'C','amount':'D'}}],'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    budget={'label':'实际门店预算','fields':fields(plan_month='month',plan_store='text',plan_value='money'),'sources':[{'sheet':'S2','header_row':1,'columns':{'plan_month':'A','plan_store':'B','plan_value':'C'}}],'grain':{'kind':'unique','keys':['plan_month','plan_store'],'duplicates':'error','rules':['R1']},'rules':['R1'],'relationships':[{'fields':['plan_month','plan_store'],'target':'sales','target_fields':['month','shop'],'cardinality':'optional_many','rules':['R1']}]}
    pop={'dataset':'sales','keys':['month','order'],'where':True,'rules':[]};scope={'datasets':{'sales':sale},'population':pop};ds={'sales':sale,'budget':budget}
    quote='对应月份，门店与计划门店，求和销售额/预算数，查不到预算时，匹配系数指定1'
    units={'S':{'text':'门店达成比例 | '+quote},'Z':{'text':'达成率查不到预算、当月预算为0时，该项系数指定为1。'}}
    rules={'R1':{'unit':'S','phase':'coefficient_policy','quote':quote},'R2':{'unit':'Z','phase':'coefficient_policy','quote':units['Z']['text']}}
    schedules={'s':{'layout':{'table':'T1','orientation':'columns','columns':[2,3],'band_row':1,'rate_row':2},'method':'whole','negative':'signed','below':'first','bound_unit':'percent','rate_unit':'raw','includes':[True,True],'rules':['R1']}}
    probe=_compile_prefix(c,scope['datasets'],pop,_empty_fragment(),'2027-01',calculate=False,allow_unbound=True);attrs=source_attributes(scope,probe)
    metrics,covered,proof=source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedules,'2027-01',probe)
    assert covered=={'R1','R2'}
    assert len(proof['R1']['casefold_evidence'])==1
    total,denom,ratio,factor=proof['R1']['metrics']
    f=_empty_fragment();f['metrics']={**attrs,**metrics};f['schedules']=schedules
    p=_compile_prefix(c,ds,pop,f,'2027-01');b=p.basis()
    actual={v['key_values']['order']:(v['metrics'][total],v['metrics'][denom],v['metrics'][ratio],v['metrics'][factor]) for v in b['projects'].values()}
    assert actual=={'A':(D(120),D(200),D('.6'),D('.5')),'B':(D(120),D(200),D('.6'),D('.5')),'C':(D(60),D(0),None,D(1)),'D':(D(40),None,None,D(1))}
    missing=deepcopy(ds);missing['budget']['relationships']=[]
    # A missing reverse FK does not mean the explicitly described optional
    # lookup is ambiguous. Its witnessed unique physical grain is sufficient.
    whole_row=deepcopy(rules);whole_row['R1']['quote']=units['S']['text']
    inferred,covered2,proof2=source_group_budget_coefficients(c,scope,missing,units,whole_row,attrs,schedules,'2027-01',probe)
    assert inferred==metrics and covered2==covered
    assert proof2['R1']['derived_reference_relation']['target_fields']==['month','shop']
    unproved=deepcopy(missing);unproved['budget']['rules']=[];unproved['budget']['grain']['rules']=[]
    # An actual uniquely matched budget column is source evidence even
    # without a model purpose or redundant rule citation.
    assert source_group_budget_coefficients(c,scope,unproved,units,whole_row,attrs,schedules,'2027-01',probe)[0]==metrics
    old_header=c.sheets['S2'].rows[0]
    c.sheets['S2'].rows[0]=('统计月份','计划门店','目标额')
    assert source_group_budget_coefficients(c,scope,unproved,units,whole_row,attrs,schedules,'2027-01',probe)==({},set(),{})
    c.sheets['S2'].rows[0]=old_header
    # A reviewed generic relation can still use the wrong primary field.
    # The explicit original column pair and actual unique budget grain
    # repair the binding itself, even when the model omitted its rule ID.
    from bonus_agent.adaptive_compiler import normalize_reference_relationships
    wrong=deepcopy(unproved);wrong['budget']['purpose']='business'
    wrong['budget']['relationships']=[{'fields':['plan_month','plan_store'],'target':'sales','target_fields':['month','order'],
        'cardinality':'optional_many','rules':['C']}]
    witnessed={**whole_row,'C':{'phase':'scope_mapping','operation':'population','quote':'参考表中有但订单中不存在的对象不参与核算。'}}
    ref={'datasets':{'budget':wrong['budget']},'checks':[]}
    repairs=normalize_reference_relationships(scope,ref,witnessed,catalog=c)
    assert any(x.get('new_target_fields')==['month','shop'] for x in repairs)
    assert wrong['budget']['relationships'][0]['target_fields']==['month','shop']
    assert 'R1' in wrong['budget']['relationships'][0]['rules']
    assert normalize_reference_relationships(scope,ref,witnessed,catalog=c)==[]
    assert source_group_budget_coefficients(c,scope,wrong,units,witnessed,attrs,schedules,'2027-01',probe)[0]==metrics
    ambiguous=deepcopy(missing);ambiguous['budget']['grain']['keys'].append('extra')
    ambiguous['budget']['fields']['extra']={'kind':'month','nullable':False}
    assert source_group_budget_coefficients(c,scope,ambiguous,units,whole_row,attrs,schedules,'2027-01',probe)==({},set(),{})
    c.sheets['S2'].rows.append(('202701','NORTH',200))
    with pytest.raises(ProgramError,match='不同实际关联键'):
        source_group_budget_coefficients(c,scope,ds,units,rules,attrs,schedules,'2027-01',probe)


def test_metric_group_literal_domain_keeps_prose_calculation_under_real_graph_review():
    from bonus_agent.adaptive_compiler import metric_group_formula_domain
    from bonus_agent.adaptive_review_packets import project_program_owned_review
    from bonus_agent.recovery import fingerprint
    rules={'R':{'quote':'对应月份、门店，求和销售额/预算数，查不到预算时系数指定1','formula':None},
           'F':{'quote':'本期奖励额 | 实际净额*费率','formula':'实际净额*费率'}}
    proof,fields=metric_group_formula_domain({'rules':['R']},rules)
    assert not proof['actual_literal_rules'] and proof['actual_prose_rules']=={'R':rules['R']['quote']}
    # Not a permission to omit the actual metric calculation: only a
    # technically inapplicable binding collection is removed from edits.
    candidate={'metrics':{'ratio':{'expr':{'op':'div','args':[{'ref':'actual_group'},{'ref':'actual_budget'}]}}},'formula_bindings':{}}
    visible,projection=project_program_owned_review(candidate,fields)
    assert visible=={'metrics':candidate['metrics']} and projection['full_candidate_digest']==fingerprint(candidate)
    mixed,editable=metric_group_formula_domain({'rules':['R','F']},rules)
    assert not editable and 'F' in mixed['actual_literal_rules']


def test_query_cache_preserves_exact_arithmetic_and_actual_trace_per_context():
    from bonus_core.engine.adaptive import Context
    c,ds,parameters,plan,_=fixture()
    p=CalculationProgram(compile_inputs(c,ds,parameters,{},period='2027-01'),plan,'2027-01')
    p.prepare_population()
    q={'dataset':'$population','aggregate':'sum','match':{'office':{'key':'office'}},'value':{'field':'revenue'},'empty':'zero','nulls':'error'}
    a=Context(keys={'office':'N','irrelevant':'p1'},trace=[]);b=Context(keys={'office':'N','irrelevant':'p2'},trace=[])
    first=p.query(q,a);size=len(p._query_cache)
    assert p.query(q,b)==first and len(p._query_cache)==size and a.trace==b.trace
    p.query(q,Context(keys={'office':'N'},trace=None),exact=True)
    assert len(p._query_cache)>size
    assert p.query(q,Context(keys={'office':'S'}))!=first
    p.prepare_population();assert not p._query_cache



def test_filter_reuses_decisions_only_within_a_query_and_keeps_every_source(monkeypatch):
    from bonus_core.engine.adaptive import Context
    c,ds,params,plan,_=fixture()
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='2027-01'),plan,'2027-01')
    p._population_rows=tuple(Record({'month':m,'amount':D(i+1)},f'row{i}')
                             for i,m in enumerate(['202612','202701','202702','202701']*50))
    period=key('cutoff')
    predicate=op('and',op('eq',op('year',fld('month')),op('year',period)),op('le',fld('month'),period))
    q=query('$population','sum',fld('amount'),where=predicate,empty='zero')['query']
    run=p.eval
    hits=[]
    def counting(expr,ctx,*,exact=False):
        if expr is predicate:
            hits.append((ctx.keys['cutoff'],exact))
        return run(expr,ctx,exact=exact)
    monkeypatch.setattr(p,'eval',counting)
    for cutoff,exact in [('202701',False),('202702',False),('202701',True)]:
        ctx=Context(keys={'cutoff':cutoff},trace=[])
        selected=[r for r in p._population_rows if '202701'<=r.values['month']<=cutoff]
        value=p.query(q,ctx,exact=exact)
        assert value==sum(r.values['amount'] for r in selected)
        assert isinstance(value,F if exact else D)
        assert ctx.trace[-1]['rows']==[r.source for r in selected]
        assert [item['value'] for item in ctx.trace[-1]['items']]==[r.values['amount'] for r in selected]
        assert hits.count((cutoff,exact))==3


def test_filter_cache_never_hides_types_signed_zero_or_late_row_errors():
    from bonus_core.engine.adaptive import Context
    c,ds,params,plan,_=fixture()
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='2027-01'),plan,'2027-01')
    def select(values,where):
        ctx=Context(project_rows=tuple(Record({'x':x},str(i)) for i,x in enumerate(values)))
        return [r.values['x'] for r,_ in p.selected_rows(
            {'dataset':'$project','match':{},'where':where},ctx)]
    assert select([True]*40+[1],op('eq',fld('x'),True))==[True]*40
    assert len(select([D('0')]*40+[D('-0')],op('eq',op('concat',fld('x'),'!'),'0!')))==40
    assert len(select([D('1.00')]*40+[D('1')],op('eq',op('concat',fld('x'),'!'),'1.00!')))==40
    with pytest.raises(ProgramError,match='分母为零'):
        select([2]*40+[0],op('gt',op('div',1,fld('x')),0))


@settings(max_examples=35,deadline=None)
@given(st.lists(st.tuples(st.integers(-3,3),st.one_of(st.none(),st.text(max_size=3))),min_size=20,max_size=90))
def test_filter_decisions_match_uncached_lazy_selection(values):
    from bonus_core.engine.adaptive import Context
    p=object.__new__(CalculationProgram)
    ctx=Context(project_rows=tuple(Record({'n':x,'text':v},str(i)) for i,(x,v) in enumerate(values)))
    where=op('and',op('ne',fld('n'),0),op('gt',op('div',1,fld('n')),0),
             op('not',op('is_missing',fld('text'))),op('ne',op('casefold',fld('text')),'a'))
    for exact in (True,False):
        expect=[r.source for r in ctx.project_rows if p.eval(where,Context(row=r),exact=exact)]
        found=[r.source for r,_ in p.selected_rows({'dataset':'$project','match':{},'where':where},ctx,exact=exact)]
        assert found==expect


def test_literal_exclusion_and_nonzero_counterexample_on_real_source_coordinates():
    from bonus_agent.adaptive_compiler import apply_literal_source_exclusions,validate_explicit_zero_exclusion,_compile_prefix,_empty_fragment
    c=Catalog([]);c.sheets={
        'S1':Sheet('S1','early.xlsx','data',[('单号','结算额(元)','过滤状态'),('a',100,None),('b',-30,None),('c',70,'排除'),('d',0,None)]),
        'S2':Sheet('S2','late.xlsx','data',[('单号','结算额(元)','判断'),('e',20,20),('f',15,'排除')])}
    ds={'label':'明细','fields':{'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}},
        'sources':[{'sheet':s,'header_row':1,'columns':{'id':'A','amount':'B'}} for s in c.sheets],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    scope={'datasets':{'orders':ds},'population':{'dataset':'orders','keys':['id'],'where':op('ne',fld('amount'),0),'rules':['R0']}}
    rules={'R0':{'quote':'结算额为0，不计算。','phase':'scope_mapping'},
           'R1':{'quote':'「过滤状态」列值为「排除」的行不参与核算；「判断」列值为「排除」的行不参与核算。','phase':'scope_mapping'}}
    assert apply_literal_source_exclusions(c,scope,rules)==['R1','R1']
    before=deepcopy(scope);apply_literal_source_exclusions(c,scope,rules);assert scope==before
    p=_compile_prefix(c,scope['datasets'],scope['population'],_empty_fragment(),'2027-01')
    validate_explicit_zero_exclusion(c,scope,rules,p)
    assert {r.values['id'] for r in p._population_rows}=={'a','b','e'}
    scope['population']['where']=op('ne',fld('amount'),op('abs',fld('amount')))
    p=_compile_prefix(c,scope['datasets'],scope['population'],_empty_fragment(),'2027-01')
    with pytest.raises(ProgramError,match='不等价于非零'):validate_explicit_zero_exclusion(c,scope,rules,p)


def test_review_patch_is_atomic_and_bound_to_exact_reviewed_candidate():
    from bonus_agent.commission_chain import apply_review_patches,archived_candidates
    from bonus_agent.recovery import fingerprint
    base={'datasets':{'orders':{'sources':[{'sheet':'S1','columns':{'id':'A'}}]}},'population':{'rules':['R1']}}
    patches=[{'op':'set','path':['datasets','orders','sources',0,'columns','amount'],'value':'B'}]
    merged=apply_review_patches(base,patches,owner='scope_mapping')
    assert merged['datasets']['orders']['sources'][0]['sheet']=='S1' and 'amount' not in base['datasets']['orders']['sources'][0]['columns']
    with pytest.raises(ProgramError,match='无法定位'):apply_review_patches(base,patches+[{'op':'remove','path':['missing','field']}],owner='scope_mapping')
    assert 'amount' not in base['datasets']['orders']['sources'][0]['columns']
    actual={'status':'REVISE','patches':patches}
    pairs=archived_candidates([{'node':'x/解析','status':'PASS','result':{'older':True}},
        {'node':'x/独立复核','result':actual,'review_base':base,'review_base_digest':fingerprint(base)}],'x')
    assert pairs==[(base,actual)]
    nested={'schedules':{'rate':{'includes':[False,False]}}}
    assert apply_review_patches(nested,[{'op':'set','path':['rate','includes',0],'value':True}],owner='project_policy')['schedules']['rate']['includes']==[True,False]
    ambiguous={'a':{'rate':{'includes':[False]}},'b':{'rate':{'includes':[False]}}}
    with pytest.raises(ProgramError,match='无法定位'):apply_review_patches(ambiguous,[{'op':'set','path':['rate','includes',0],'value':True}],owner='project_policy')


def test_native_interval_rate_rules_cannot_be_only_data_binding():
    text='100-500万 | 0.2% | 0.3%'
    u={'T1R2':{'file':'policy.pptx','where':'P2','text':text,'table':'T1','row':2,'title':'制度参数'}}
    c={'quote':text,'meaning':'实际制度档费率','kind':'table','level':'source','operation':'parameter'}
    p={'units':{'T1R2':{'disposition':'operative','reason':'实际制度参数','clauses':[c]}}}
    with pytest.raises(ProgramError,match='不能仅归source'):validate_clause_chunk(u,p)
    # Ambiguous purpose still fails closed. A literal, unambiguous original
    # title can now normalize the erroneous model enum without extra calls.
    u['T1R2']['title']='阶梯费率'
    ob,_=validate_clause_chunk(u,p);assert ob['T1R2:1']['phase']=='project_policy'
    assert ob['T1R2:1']['level']=='primary'


def test_explicit_patch_can_create_optional_nested_dict_but_not_invent_array_or_root():
    from bonus_agent.commission_chain import apply_review_patches
    base={'datasets':{'orders':{'sources':[{'columns':{'status':'B','amount':'C'}}]}}}
    path=['datasets','orders','sources',0]
    patches=[{'op':'remove','path':path+['columns','status']},
             {'op':'set','path':path+['absent_fields','status'],'value':{'reason':'真实证据','rules':[]}}]
    result=apply_review_patches(base,patches,owner='scope_mapping')
    assert result['datasets']['orders']['sources'][0]['absent_fields']['status']['reason']=='真实证据'
    assert base['datasets']['orders']['sources'][0]['columns']['status']=='B'
    with pytest.raises(ProgramError,match='无法定位'):
        apply_review_patches(base,[{'op':'set','path':path+['new_list',2,'value'],'value':1}],owner='scope_mapping')
    with pytest.raises(ProgramError,match='无法定位'):
        apply_review_patches(base,[{'op':'set','path':['unknown_root','field'],'value':1}],owner='scope_mapping')


def test_actual_person_grain_cannot_route_to_primary_formula():
    text='人员应得：先按员工编号汇总。应得金额=ROUND(订单合计×人员表计奖系数,2)。'
    unit={'R1':{'file':'policy','where':'line','text':text}}
    c={'quote':text,'meaning':'人员汇总再计奖','kind':'formula','level':'primary','operation':'adjustment'}
    response={'units':{'R1':{'disposition':'operative','reason':'真实规则','clauses':[c]}}}
    with pytest.raises(ProgramError,match='人员归属/汇总层'):validate_clause_chunk(unit,response)
    c.update(level='person',operation='calculation')
    actual,_=validate_clause_chunk(unit,response);assert actual['R1:1']['phase']=='roster'


def test_source_parameter_usage_and_exact_percent_literal():
    from bonus_agent.adaptive_sources import read_literal
    from bonus_agent.adaptive_rules import verify_parameter_usage
    c=Catalog([]);c._block('x.md','line','提成比例为1%。')
    with pytest.raises(ProgramError,match='不在精确引用'):read_literal(c,{'block':'R1','quote':'提成比例为1%','value':'1'})
    assert read_literal(c,{'block':'R1','quote':'提成比例为1%','value':'1%'})[0]=='1%'
    obligations={'R1:1':{'phase':'project_policy'}};params={'rate':{'rules':['R1:1']}}
    with pytest.raises(ProgramError,match='没有进入实际计算'):verify_parameter_usage(params,{},ref('base'),obligations,owner='project_policy')
    verify_parameter_usage(params,{},op('mul',ref('base'),param('rate')),obligations,owner='project_policy')


def test_source_decimal_trailing_zero_equivalence_never_strips_percent_or_magnitudes():
    from bonus_agent.adaptive_sources import read_literal
    c=Catalog([]);c._block('rules.docx','1','每次扣8.00元。系数为8.00%。')
    assert read_literal(c,{'block':'R1','quote':'每次扣8.00元','value':8})[0]==8
    assert read_literal(c,{'block':'R1','quote':'系数为8.00%','value':'8%'})[0]=='8%'
    for val in (80,D('.8'),'8%','8万'):
        with pytest.raises(ProgramError):read_literal(c,{'block':'R1','quote':'每次扣8.00元','value':val})
    with pytest.raises(ProgramError):read_literal(c,{'block':'R1','quote':'系数为8.00%','value':8})


def test_duplicate_local_parameter_names_are_scoped_without_reusing_unrelated_sources():
    from bonus_agent.adaptive_compiler import namespace_local_parameter_collisions
    from copy import deepcopy
    old={'source':{'table':'T1','row':2,'column':2},'kind':'number','unit':'raw','rules':['r1']}
    local={'source':{'table':'T2','row':3,'column':2},'kind':'number','unit':'raw','rules':['r2']}
    available={'parameters':{'rate':deepcopy(old)},'schedules':{}}
    fragment={'parameters':{'rate':deepcopy(local)},'schedules':{},'metrics':{'amount':{'expr':op('mul',ref('base'),param('rate'))}},'checks':[],'formula_bindings':{'r2':{'target':'amount','symbols':{'率':param('rate')}}}}
    proof=namespace_local_parameter_collisions(fragment,available);new=proof[0]['actual_scoped_id']
    assert set(fragment['parameters'])=={new} and fragment['parameters'][new]==local and available['parameters']['rate']==old
    assert fragment['metrics']['amount']['expr']['args'][1]==param(new) and fragment['formula_bindings']['r2']['symbols']['率']==param(new)


def test_literal_function_token_precedes_single_letter_symbol_and_exact_guarded_path_recovers():
    from bonus_agent.adaptive_rules import parse_literal_formula
    symbols={'B':ref('base'),'A':ref('factor'),'R':ref('deduction')}
    expected=parse_literal_formula('max(ROUND(B*A-R*8,2),0)',symbols)
    assert expected['op']=='max' and expected['args'][0]['op']=='round'
    expr=op('if',op('eq',ref('count'),0),0,op('max',op('round',op('sub',op('mul',ref('base'),ref('factor')),op('mul',ref('deduction'),8)),2),0))
    rules={'R1:1':{'unit':'R1','formula':'max(ROUND(B*A-R*8,2),0)','quote':'奖金P=max(ROUND(B×A−R×8,2),0)。','phase':'project_policy'},
           'R1:2':{'unit':'R1','quote':'N=0时P=0。','phase':'project_policy'}}
    metrics={k:{'expr':0,'rules':[]} for k in ('base','factor','deduction','count')};metrics['pay']={'expr':expr,'rules':['R1:1','R1:2']}
    binding={'target':'pay','symbols':symbols,'path':['args',1,'args',0]}
    assert coverage(rules,{'project_policy':{'metrics':metrics}},phases=['project_policy'],metrics=metrics,formula_bindings={'R1:1':binding})
    assert binding['path']==['args',2]


def test_truncated_nonempty_source_range_cannot_silently_pass():
    c,ds,params,plan,_=fixture();ds['orders']['sources'][0]['end_row']=2
    with pytest.raises(ProgramError,match='未交代实际数据范围'):read_datasets(c,{'orders':ds['orders']},period='202701')
    ds['orders']['sources'][0]['excluded_ranges']=[{'start':3,'end':3,'reason':'明确排除的辅助记录','rules':['R1:1']}]
    _,proof=read_datasets(c,{'orders':ds['orders']},period='202701');assert any(x['where'].endswith('!3') for x in proof['orders']['excluded'])


def test_quarter_is_not_silently_replaced_by_its_last_month():
    from bonus_agent.commission_revision import select_versions,RevisionError
    ds=Dataset({'month':{},'key':{},'amount':{}},tuple(Record({'month':m,'key':'x','amount':D(v)},'data!'+str(i)) for i,(m,v) in enumerate([('202701',1),('202702',2),('202703',3),('202704',99)],2)))
    metrics={'sum':{'label':'期间合计','expr':query('$project','sum',fld('amount')),'rules':[]}}
    plan={'population':{'dataset':'source','keys':['key'],'where':op('in_period',fld('month')),'rules':[]},'metrics':metrics,
          'funding':{'total':'sum','payable':'sum','alloc':'sum','destinations':{},'labels':{'total':'总额','alloc':'归属'},'summary_digits':2,'rules':[]}}
    assert CalculationProgram(Inputs({'source':ds}),plan,'2027Q1').basis()['pool']==6
    first={'id':'first','field':'x','from':'202701','to':None};second={'id':'second','field':'x','from':'202703','to':None}
    assert select_versions([first],'2027Q1')==[first]
    with pytest.raises(RevisionError,match='跨越不同'):select_versions([first,second],'2027Q1')


def test_runtime_diagnostic_contains_rule_metric_object_and_source():
    c,ds,params,plan,_=fixture()
    plan['metrics']['collect_factor']['rules']=['R91:1']
    c.sheets['S3'].rows.pop(2)
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='202701'),plan,'2027-01')
    with pytest.raises(ProgramError) as exc:p.basis()
    d=exc.value.diagnostic()
    assert d['owner']=='coefficient_policy' and d['metric']=='collect_factor' and d['dataset']=='collection'
    assert '0008' in d['key'] and d['rules']==['R91:1']


def test_person_layer_preserves_zero_employee_and_applies_offset_after_aggregation():
    from bonus_agent.adaptive_sources import check_relationships
    c,ds,params,plan,roster=fixture()
    inputs=compile_inputs(c,ds,params,{},period='202701')
    p=CalculationProgram(inputs,plan,'2027-01');basis=p.basis();allocation=p.settlement(roster,basis)
    def records(items):
        fields={k:{} for k in items[0]};return Dataset(fields,tuple(Record(r,f'person-data!{i+2}') for i,r in enumerate(items)))
    inputs.datasets['employees']=records([{'id':'A001','name':'同名甲','factor':D('.5')},{'id':'B001','name':'同名甲','factor':D(1)},{'id':'C000','name':'零奖金','factor':D(1)}])
    inputs.datasets['prepaid']=records([{'id':'A001','amount':D(40)},{'id':'B001','amount':D(10)},{'id':'C000','amount':D(5)}])
    def metric(expr):return {'label':'test','expr':expr,'rules':[],'owner':'roster'}
    metrics={
        'name':metric(query('$project','unique',fld('name'))),
        'factor':metric(query('$project','unique',fld('factor'))),
        'attributed':metric(query('approved_contributions','sum',fld('raw'),match={'person_id':key('id')},empty='zero')),
        'due':metric(op('round',op('mul',ref('attributed'),ref('factor')),2)),
        'prepaid':metric(query('prepaid','sum',fld('amount'),match={'id':key('id')},empty='zero')),
        'applied':metric(op('min',ref('due'),ref('prepaid'))),
        'over':metric(op('max',op('sub',ref('prepaid'),ref('due')),0)),
        'paid':metric(op('max',op('sub',ref('due'),ref('prepaid')),0)),
    }
    person={'program':{'population':{'dataset':'employees','keys':['id'],'where':True,'rules':[]},'metrics':metrics,
             'funding':{'total':'due','payable':'paid','alloc':'paid','destinations':{'applied':'已预发抵扣'},'labels':{'total':'应得','alloc':'实发'},'summary_digits':2,'rules':[]}},
            'identity_key':'id','name_metric':'name','attributed_metric':'attributed','contribution_amount':'raw','rules':[]}
    result=apply_person_program(inputs,basis,allocation,person,'2027-01')
    people={x['id']:x for x in result['people'] if x['destination']=='person'}
    assert people['A001']['entitled']==D('32.64') and people['A001']['amount']==0 and people['A001']['metrics']['over']==D('7.36')
    assert people['B001']['amount']==D('20.72')
    assert people['C000']['amount']==0 and people['C000']['attributed']==0 and people['C000']['metrics']['over']==5
    bridge=result['funding_bridge']
    assert basis['pool']==bridge['paid']+bridge['pending']+bridge['rule_adjustment']+sum(bridge['deductions'].values())+bridge['residual']
    # An identifier-only attribution is not a claim that the person is named
    # by that identifier; actual source names must still agree when present.
    identity_only=deepcopy(allocation)
    for row in identity_only['rows']:
        if row['destination']=='person' and row['person_id']=='A001':row.update(name='A001',name_is_identity=True)
    completed=apply_person_program(inputs,basis,identity_only,person,'2027-01')
    assert all(r['name']=='同名甲' and r['original_identity_display']=='A001' for r in completed['rows'] if r['person_id']=='A001')
    for row in identity_only['rows']:
        if row['person_id']=='A001':row.pop('name_is_identity',None)
    with pytest.raises(ProgramError,match='姓名.*不一致'):
        apply_person_program(inputs,basis,identity_only,person,'2027-01')
    # An extra/orphan source row can never simply disappear from joins.
    inputs.datasets['orphan']=records([{'id':'missing','amount':D(1)}])
    with pytest.raises(ProgramError,match='实际匹配 0 行'):
        check_relationships(inputs.datasets,{'orphan':{'relationships':[{'fields':['id'],'target':'employees','target_fields':['id'],'cardinality':'exactly_one','rules':[]}]}})


def test_person_layer_uses_exact_source_contribution_instead_of_decimal_display():
    # A pool of 0.14 is divided into 28 equal contributions. The Decimal
    # display of 0.14 * (1/28) can lie below 0.005; its actual value is exactly
    # 0.005. Reconstructing the rational path from that display loses a cent
    # per person when the next independent layer rounds.
    fields=lambda *ids:{k:{} for k in ids}
    identities=[str(i) for i in range(28)]
    staff=Dataset(fields('id','name'),tuple(Record({'id':i,'name':i},'staff!'+i) for i in identities))
    inputs=Inputs({'work':Dataset(fields('id','amount'),(Record({'id':'X','amount':D('.14')},'work!2'),)), 'staff':staff})
    def metric(expr):return {'label':'test','expr':expr,'rules':[]}
    main={'population':{'dataset':'work','keys':['id'],'where':True,'rules':[]},
          'metrics':{'amount':metric(query('$project','sum',fld('amount')))},
          'funding':{'total':'amount','payable':'amount','alloc':'amount','destinations':{},'labels':{'total':'总额','alloc':'归属'},'summary_digits':2,'rules':[]}}
    p=CalculationProgram(inputs,main,'2027-01');b=p.basis()
    roster={'roles':{'team':{'label':'成员','rate':1,'rules':[],'recipients':{'kind':'rows','dataset':'staff','match':{},'pairs':[{'id':'id','name':'name'}],
              'missing_share':'equal','missing':'error','duplicates':'error','rules':[]}}},'rounding':{'when':'none','digits':2,'rules':[]},'rules':[]}
    allocation=p.settlement(roster,b,exact_records=True)
    assert [r['exact_raw'] for r in allocation['rows']]==[[1,200]]*28
    assert all(r['raw']<D('.005') for r in allocation['rows'])
    person={'program':{'population':{'dataset':'staff','keys':['id'],'where':True,'rules':[]},'metrics':{
                'name':metric(query('$project','unique',fld('name'))),
                'attributed':metric(query('approved_contributions','sum',fld('raw'),match={'person_id':key('id')})),
                'paid':metric(op('round',ref('attributed'),2))},
             'funding':{'total':'attributed','payable':'attributed','alloc':'paid','destinations':{},'labels':{'total':'应得','alloc':'实发'},'summary_digits':2,'rules':[]}},
            'identity_key':'id','name_metric':'name','attributed_metric':'attributed','contribution_amount':'raw','rules':[]}
    result=apply_person_program(inputs,b,allocation,person,'2027-01')
    assert {r['id']:r['amount'] for r in result['people']}=={ident:D('.01') for ident in identities}
    assert result['funding_bridge']['personal_round_delta']==D('.14')
    damaged=deepcopy(allocation);damaged['rows'][0]['exact_raw']=[1,100]
    with pytest.raises(ProgramError,match='精确归属'):apply_person_program(inputs,b,damaged,person,'2027-01')


@settings(max_examples=100,deadline=None)
@given(numerator=st.integers(-10**8,10**8),denominator=st.integers(1,10000),digits=st.integers(0,8),mode=st.sampled_from(['none','after_sum','per_record']))
def test_person_contribution_relation_retains_rational_and_rounds_only_actual_record_policy(numerator,denominator,digits,mode):
    from decimal import localcontext
    from bonus_core.engine.adaptive import personal_program_inputs
    value=F(numerator,denominator)
    with localcontext() as ctx:
        ctx.prec=40;raw=D(value.numerator)/D(value.denominator)
    row={'project':'X','role_id':'group','person_id':'A','name':'A','destination':'person','raw':raw,'exact_raw':[value.numerator,value.denominator]}
    ds=personal_program_inputs(Inputs({}),{'rows':[row],'rounding':{'when':mode,'digits':digits}}).datasets['approved_contributions']
    r=ds.rows[0].values;assert r['raw']==value
    q,remainder=divmod(abs(value.numerator)*10**digits,value.denominator)
    expected=F((-1 if numerator<0 else 1)*(q+int(2*remainder>=value.denominator)),10**digits)
    assert r['rounded_record']==(expected if mode=='per_record' else value)


@settings(max_examples=60,deadline=None)
@given(cents=st.integers(min_value=-10000000,max_value=10000000),share=st.integers(min_value=0,max_value=100))
def test_parameterized_money_and_split_agree_with_independent_fraction(cents,share):
    d=D(cents)/100
    source=Dataset({'contract':{},'money':{}},(Record({'contract':'a','money':d},'synthetic!2'),))
    plan={'population':{'dataset':'x','keys':['contract'],'where':True,'rules':[]},
          'metrics':{'raw':{'label':'raw','expr':query('$project','sum',fld('money')),'rules':[]},
                     'paid':{'label':'paid','expr':op('round',ref('raw'),2),'rules':[]}},
          'funding':{'total':'raw','payable':'raw','alloc':'paid','destinations':{},'labels':{'total':'total','alloc':'alloc'},'summary_digits':2,'rules':[]}}
    p=CalculationProgram(Inputs({'x':source}),plan,'2027-01');b=p.basis()
    rate=D(share)/100
    r={'roles':{'customA':{'label':'A','rate':{'num':str(rate)},'rules':[],'recipients':{'kind':'pending','label':'A','rules':[]}},
                'customB':{'label':'B','rate':{'num':str(1-rate)},'rules':[],'recipients':{'kind':'pending','label':'B','rules':[]}}},
        'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]}
    s=p.settlement(r,b)
    assert F(s['rows'][0]['raw'])==F(cents,100)*F(share,100)
    assert F(s['rows'][1]['raw'])==F(cents,100)*F(100-share,100)
    assert s['pending']+s['residual']==D(cents)/100
