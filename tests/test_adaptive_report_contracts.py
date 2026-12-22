"""Report-only counterexamples: approved money can be right while Excel is wrong."""
from copy import deepcopy
from decimal import Decimal as D

import pytest
from hypothesis import given, settings, strategies as st, example
from openpyxl import Workbook, load_workbook

from bonus_agent.adaptive_export import excel_expr, write_adaptive_workbook
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import CalculationProgram, Dataset, Inputs, Record, Schedule, ProgramError
from bonus_core.engine.commission import tier_amount, bracket
from bonus_agent.adaptive_report_eval import ReportFormulaBook as Book


def ref(v):return {'ref':v}
def op(name,*args):return {'op':name,'args':list(args)}
def unique(field):return {'query':{'dataset':'$project','aggregate':'unique','match':{},'value':{'field':field},'empty':'error','nulls':'error','duplicates':'error'}}
def metric(label,expr,kind='number'):return {'label':label,'expr':expr,'type':kind,'rules':[],'owner':'project_policy'}


def test_named_ratio_inside_reviewed_tier_is_a_read_only_report_column():
    from bonus_agent.adaptive_report_contract import derive_report_requirements,enforce_report_requirements
    from bonus_agent.adaptive_report_layout import report_plan,normalize_aliases,build_report_layout,display_value
    from bonus_agent.adaptive_export import validate_layout
    rid='calculation:1';out='report:1'
    rules={rid:{'quote':'退货比例 | 按店铺号，退货金额/店铺月平均金额，查不到退货金额时系数指定1','phase':'coefficient_policy'},
           out:{'quote':'计算列：退货比例、退货系数','phase':'export'}}
    quotient=op('div',ref('returns'),ref('monthly'))
    factor=op('if',op('is_missing',ref('returns')),1,{'tier':{'value':quotient,'schedule':'real','output':'rate'}})
    ms={'returns':{**metric('退货金额（按店铺号匹配）',0),'rules':[rid]},
        'monthly':{**metric('店铺月平均销售金额',200),'rules':[rid]},
        'factor':{**metric('退货系数',factor),'rules':[rid]}}
    basis={'key_fields':['shop'],'metric_fields':{k:v['label'] for k,v in ms.items()},'projects':{}}
    original=deepcopy(ms)
    requirements=derive_report_requirements(rules,basis,None,ms,{},'2027-01')
    proof,=requirements['display_subexpressions']
    assert proof['label']=='退货比例' and proof['consumer']=='factor' and proof['calculation_rule']==rid
    plan=report_plan({out:rules[out]},verified_displays=requirements['display_subexpressions'])
    assert [c['label'] for c in plan['base']]==['退货系数']
    # The real failure shape: an amount was suggested, then removed. Both
    # forms must converge to the same actual executable display contract.
    for raw in ({'退货系数':ref('factor'),'退货比例':ref('returns')},{'退货系数':ref('factor')}):
        aliases=normalize_aliases({'aliases':raw},plan,basis,requirements=requirements)
        layout=build_report_layout(plan,{out:rules[out]},aliases,basis,None)
        enforce_report_requirements(layout,basis,None,requirements,ms,repair=True)
        validate_layout(layout,basis)
        enforce_report_requirements(layout,basis,None,requirements,ms,repair=False)
        col=next(c for c in layout['columns'] if c['label']=='退货比例')
        assert col['source']==proof['source']
        expr=layout['display_metrics'][col['source']['display']]['expr']
        assert display_value(expr,{'metrics':{'returns':D('25'),'monthly':D('200')}})==D('.125')
        assert display_value(expr,{'metrics':{'returns':D('-25'),'monthly':D('200')}})==D('-.125')
        assert display_value(expr,{'metrics':{'returns':None,'monthly':None}}) is None
        assert display_value(expr,{'metrics':{'returns':D('0'),'monthly':D('200')}})==0
        layout['display_metrics'][col['source']['display']]['expr']=ref('returns')
        with pytest.raises(ProgramError,match='未绑定'):
            enforce_report_requirements(layout,basis,None,requirements,ms,repair=False)
    assert original==ms
    # A differently defined actual ratio takes precedence, and two genuinely
    # distinct eligible formula paths must never be guessed between.
    other=deepcopy(ms);other['ratio']={**metric('退货比例',quotient),'rules':[rid]}
    other_b={**basis,'metric_fields':{k:v['label'] for k,v in other.items()}}
    assert 'display_subexpressions' not in derive_report_requirements(rules,other_b,None,other,{},'2027-01')
    other=deepcopy(ms);other['monthly2']={**metric('店铺月平均订单金额',300),'rules':[rid]}
    other['factor2']={**metric('另一系数',op('if',op('is_missing',ref('returns')),1,{'tier':{'value':op('div',ref('returns'),ref('monthly2')),'schedule':'other','output':'rate'}})),'rules':[rid]}
    other_b={**basis,'metric_fields':{k:v['label'] for k,v in other.items()}}
    assert 'display_subexpressions' not in derive_report_requirements(rules,other_b,None,other,{},'2027-01')
    # A later display-only formula may use the intermediate without
    # declaring a duplicate project ref or changing its missing-value rule.
    later={**rules,out:{'quote':'计算列：退货比例、退货系数、显示校验（退货比例×退货系数）','phase':'export'}}
    req=derive_report_requirements(later,basis,None,ms,{},'2027-01')
    plan=report_plan({out:later[out]},verified_displays=req['display_subexpressions'])
    layout=build_report_layout(plan,{out:later[out]},{'退货系数':ref('factor')},basis,None)
    validate_layout(layout,basis)
    derived=next(x['expr'] for x in layout['display_metrics'].values() if x['label']=='显示校验')
    assert display_value(derived,{'metrics':{'returns':D(25),'monthly':D(200),'factor':D('.8')}})==D('.1')


def test_inline_funding_stage_cannot_be_confused_with_post_hold_payable():
    from bonus_agent.adaptive_report_contract import derive_report_requirements,enforce_report_requirements
    from bonus_agent.adaptive_report_layout import report_plan,normalize_aliases,build_report_layout,display_value
    from bonus_agent.adaptive_export import validate_layout
    gross='g';first='quality';second='debt';payable='payable';alloc='alloc'
    balance=op('sub',ref(gross),ref(first));flag=ref('blocked')
    # The intermediate is physically executed in two alternative branches,
    # not stored as its own metric. The funding label has a generic object
    # prefix and a genuine rounding annotation.
    ms={'g':metric('奖励总金额',120),'quality':metric('质量暂扣',20),'blocked':metric('欠款标记',True,'bool'),
        'debt':metric('客户欠款暂扣',op('if',flag,balance,0)),
        'payable':metric('正常分配',op('if',flag,0,balance)),
        'alloc':metric('订单分配金额（正常分配保留到分）',op('round',ref(payable),2))}
    basis={'key_fields':['order'],'metric_fields':{k:v['label'] for k,v in ms.items()},
        'funding':{'total':gross,'payable':payable,'alloc':alloc,'destinations':{first:'质量暂扣',second:'客户欠款暂扣'},
                   'labels':{'total':'奖励总金额','alloc':ms[alloc]['label']}},
        'projects':{'A':{'key_values':{'order':'A'},'metrics':{'g':D(120),'quality':D(20),'blocked':True,'debt':D(100),'payable':D(0),'alloc':D(0)}},
                    'B':{'key_values':{'order':'B'},'metrics':{'g':D(-80),'quality':D(-5),'blocked':False,'debt':D(0),'payable':D(-75),'alloc':D(-75)}}}}
    rules={'report':{'quote':'奖励总额、质量暂扣、应发奖励总额、欠款不发放、分配金额。','phase':'export','source':{'file':'report.md','where':'第3行'}}}
    original=deepcopy(ms);req=derive_report_requirements(rules,basis,None,ms,{},'2027-01')
    proof,=req['display_subexpressions'];assert proof['kind']=='verified_inline_funding_balance' and proof['consumer']==second
    assert proof['metric']['expr']==balance and proof['label']=='应发奖励总额'
    assert next(b for b in req['bindings'] if b['label']=='分配金额')['source']==ref(alloc)
    plan=report_plan(rules,verified_displays=req['display_subexpressions'])
    aliases=normalize_aliases({'aliases':{'应发奖励总额':ref(payable)}},plan,basis,requirements=req)
    layout=build_report_layout(plan,rules,aliases,basis,None)
    enforce_report_requirements(layout,basis,None,req,ms,repair=True);validate_layout(layout,basis)
    assert [display_value(proof['metric']['expr'],p) for p in basis['projects'].values()]==[D(100),D(-75)]
    assert original==ms
    conflict={**rules,'other':{'quote':'应发奖励总额=正常分配','phase':'hold_policy'}}
    assert 'display_subexpressions' not in derive_report_requirements(conflict,basis,None,ms,{},'2027-01')


def example_report(*,frozen=True,casefold=False,period='2027-11~2027-12'):
    """Different names/months, real typed selectors, two deductions and a real role allocation."""
    fields={k:{'kind':v,'nullable':False} for k,v in [('accounting_cycle','month'),('agreement','id'),
        ('amount','money'),('service','text'),('blocked','bool')]}
    records=[
        Record({'accounting_cycle':'202711','agreement':'A','amount':D('1000.01'),'service':'Retail','blocked':frozen},'orders!2'),
        Record({'accounting_cycle':'202711','agreement':'B','amount':D('2000.03'),'service':'Retail','blocked':False},'orders!3'),
        Record({'accounting_cycle':'202712','agreement':'C','amount':D('1200.01'),'service':'retail','blocked':False},'orders!4'),
    ]
    schedules={
        'small':Schedule(((D(0),D('.1'),True),(D(500),D('.2'),True)),method='progressive',negative='signed',below='first'),
        'large':Schedule(((D(0),D('.3'),True),),method='whole',negative='signed',below='first')}
    evidence={sid:{'kind':'schedule','method':s.method,'negative':s.negative,'below':s.below,'rules':[],
        'bands':[{'label':str(lo),'lower':lo,'rate':rate,'inclusive':inc,'band_source':'制度!A'+str(i+2),
                  'rate_source':'制度!B'+str(i+2),'rules':[]} for i,(lo,rate,inc) in enumerate(s.steps)]} for sid,s in schedules.items()}
    ms={
        'base':metric('合同基数',unique('amount')),'service':metric('业务类别',op('casefold',unique('service')) if casefold else unique('service'),'text'),
        'blocked':metric('欠付标记',unique('blocked'),'bool'),
        'gross':metric('奖金总金额',{'tier':{'value':ref('base'),'output':'amount','selectors':[ref('service')],
            'cases':[{'values':['Retail'],'schedule':'small'},{'values':['retail'],'schedule':'large'}]}}),
        'quality':metric('质检暂扣',op('mul',ref('gross'),{'num':'0.1'})),
        'intermediate':metric('无条件暂扣后余额',op('sub',ref('gross'),ref('quality'))),
        'arrears':metric('客户欠付暂扣',op('if',ref('blocked'),ref('intermediate'),0)),
        'payable':metric('本次可分配奖金（未舍入）',op('sub',ref('intermediate'),ref('arrears'))),
        'alloc':metric('可分配奖金',op('round',ref('payable'),2)),
    }
    pop={'dataset':'orders','keys':['accounting_cycle','agreement'],'where':op('in_period',{'field':'accounting_cycle'}),'rules':[]}
    funding={'total':'gross','payable':'payable','alloc':'alloc','destinations':{'quality':'质检暂扣','arrears':'客户欠付暂扣'},
        'labels':{'total':'奖金总金额','alloc':'可分配奖金'},'summary_digits':2,'rules':[]}
    program=CalculationProgram(Inputs({'orders':Dataset(fields,tuple(records))},schedules=schedules,parameter_evidence=evidence),
        {'population':pop,'metrics':ms,'funding':funding},period)
    basis=program.basis()
    roles={'a':{'label':'服务归属','rate':{'num':'.333'},'recipients':{'kind':'pending','label':'服务待分配','rules':[]},'rules':[]},
           'b':{'label':'支持归属','rate':{'num':'.667'},'recipients':{'kind':'pending','label':'支持待分配','rules':[]},'rules':[]}}
    roster={'roles':roles,'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]}
    settlement=program.settlement(roster,basis)
    texts=[
        '原始列：合同号、合同基数。',
        '计算列（每列都写成 Excel 公式）：',
        '业务类别、奖金总额（质检暂扣之前）、质检暂扣、应付款、欠付不发放、可分配奖金。',
        '核算汇总（按月；多个月时每月一块，再加合计）',
        '分配人员 | 分配金额：每个人一行，各待分配项分别列示。',
    ]
    proposals={f'R{i}':{'clauses':[{'quote':text,'phase':'export','kind':'output'}]} for i,text in enumerate(texts,1)}
    index={f'R{i}:1':{'unit':f'R{i}','quote':text,'phase':'export','source':{'file':'report.md','where':f'第{i}行'}} for i,text in enumerate(texts,1)}
    state={'adaptive_basis_contract':{'parts':{'scope_mapping':{'population':pop,'datasets':{'orders':{'fields':fields}}},
        'project_policy':{'metrics':ms}},'clause_proposals':proposals},'adaptive_rule_obligation_index':index,
        'adaptive_roster_contract':roster,'period':period,'profile':'fixture','basis_digest':fingerprint(basis),
        'identity':'fixture','receipts':{},'specs':{},'basis_revision':'','revision_id':''}
    aliases={'合同号':{'key':'agreement'},'合同基数':ref('base'),'业务类别':ref('service'),
        '奖金总额（质检暂扣之前）':ref('gross'),'质检暂扣':ref('quality'),
        '应付款':ref('payable'),'欠付不发放':ref('arrears'),'可分配奖金':ref('alloc')}
    layout={'columns':[{'label':k,'source':v,'rules':['R3:1']} for k,v in aliases.items()],
        'sections':{},'rules':list(index),'formula_bindings':{},'groups':[]}
    return basis,settlement,state,layout


def test_actual_report_binding_stage_not_amount_equality(tmp_path):
    b,s,state,layout=example_report()
    f=tmp_path/'result.xlsx';write_adaptive_workbook(f,b,s,state,layout=layout)
    w=load_workbook(f,data_only=True,read_only=True)
    try:
        rows=list(w['提成奖核算底稿'].values);h=rows[0]
        used=next(r for r in rows[1:] if r[h.index('合同号')]=='A')
        assert used[h.index('应付款')]==pytest.approx(float(next(p['metrics']['intermediate'] for p in b['projects'].values() if p['key_values']['agreement']=='A')))
        assert used[h.index('可分配奖金')]==0
    finally:w.close()


def test_month_blocks_and_cumulative_identity(tmp_path):
    b,s,state,layout=example_report()
    f=tmp_path/'result.xlsx';write_adaptive_workbook(f,b,s,state,layout=layout)
    w=load_workbook(f,data_only=True,read_only=True)
    try:
        values=list(w['核算汇总'].values)
        assert any('202711' in str(r[0]) for r in values)
        assert any('202712' in str(r[0]) for r in values)
        actual={r[2]:D(str(r[1])) for r in values if len(r)>3 and r[3]=='pending'}
        assert actual=={r['id']:r['amount'] for r in s['people']}
    finally:w.close()


def test_formula_requested_cannot_be_silently_materialized(tmp_path):
    b,s,state,layout=example_report()
    # A genuine program expression which Excel could not previously translate.
    # The output must contain an equivalent formula or give a real diagnosis,
    # never a success receipt for a silent materialized value.
    f=tmp_path/'result.xlsx';write_adaptive_workbook(f,b,s,state,layout=layout)
    w=load_workbook(f,data_only=False,read_only=True)
    try:
        rows=iter(w['提成奖核算底稿'].values);h=next(rows)
        for r in rows:assert r[h.index('奖金总额（质检暂扣之前）')].startswith('=')
    finally:w.close()


def test_static_unsupported_required_formula_stops_without_model_retry_or_amount_change(tmp_path):
    b,s,state,layout=example_report(casefold=True);before=fingerprint((b,s))
    f=tmp_path/'result.xlsx'
    with pytest.raises(ProgramError) as caught:write_adaptive_workbook(f,b,s,state,layout=layout)
    e=caught.value
    assert e.owner=='export' and e.details['failure_code']=='report_formula_unsupported'
    assert e.details['column']=='业务类别' and e.details['blocked_without_request']
    assert not f.exists() and fingerprint((b,s))==before


def test_intermediate_stage_proof_not_chosen_by_coincident_amounts():
    from bonus_agent.adaptive_report_contract import derive_report_requirements,report_rules_from_state,report_context,enforce_report_requirements
    b,s,state,layout=example_report(frozen=False);m,scope=report_context(state)
    assert all(p['metrics']['intermediate']==p['metrics']['payable'] for p in b['projects'].values())
    req=derive_report_requirements(report_rules_from_state(state),b,s,m,scope,state['period'])
    original=fingerprint((b,s));changes=enforce_report_requirements(layout,b,s,req,m)
    assert any(x['column']=='应付款' and x['after']==ref('intermediate') for x in changes)
    assert fingerprint((b,s))==original
    # A deliberately corrupted accepted display must fail the executable
    # report gate even when all of the displayed amounts happen to be equal.
    next(c for c in layout['columns'] if c['label']=='应付款')['source']=ref('payable')
    with pytest.raises(ProgramError,match='实际应有的业务阶段'):
        enforce_report_requirements(layout,b,s,req,m,repair=False)


def test_explicit_metric_label_for_final_payable_does_not_get_overwritten_by_position():
    from bonus_agent.adaptive_report_contract import derive_report_requirements,report_rules_from_state,report_context
    b,s,state,_=example_report();m,scope=report_context(state)
    # In a different financial policy this same phrase is explicitly the
    # final payable; that genuine definition outranks a display order.
    b['metric_fields']['payable']='应付款';m['payable']['label']='应付款'
    req=derive_report_requirements(report_rules_from_state(state),b,s,m,scope,state['period'])
    bound=next(x for x in req['bindings'] if x['label']=='应付款')
    assert bound['source']==ref('payable') and bound['kind']=='actual_metric_label'


def test_month_partition_includes_valid_empty_month_and_preserves_collection_precision():
    from bonus_agent.adaptive_report_contract import derive_report_requirements,report_rules_from_state,report_context,monthly_summary
    b,s,state,_=example_report(period='2027-10~2027-12');m,scope=report_context(state)
    req=derive_report_requirements(report_rules_from_state(state),b,s,m,scope,state['period'])
    groups=monthly_summary(b,s,req['monthly'],state['period'])
    assert [g['month'] for g in groups]==['202710','202711','202712']
    assert groups[0]['projects']==[] and groups[0]['recipients']==[]
    assert all(v['raw']==0 for v in groups[0]['funds'].values())
    for person in s['people']:
        raw=sum((x['amount'] for g in groups for x in g['recipients'] if x['id']==person['id'] and x['destination']==person['destination']),D(0))
        assert raw==person['raw']
    assert sum(len(g['projects']) for g in groups)==len(b['projects'])
    assert sum(len(x['rows']) for g in groups for x in g['recipients'])==len(s['rows'])


def test_report_local_candidate_repair_is_used_by_actual_compiler():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler,_empty_fragment
    from bonus_agent.adaptive_report_contract import report_rules_from_state
    from bonus_agent.commission_sources import Catalog
    b,s,state,layout=example_report()
    parts=state['adaptive_basis_contract']['parts']
    parts['project_policy']={**_empty_fragment(),**parts['project_policy']}
    parts['coefficient_policy']=_empty_fragment();parts['hold_policy']=_empty_fragment()
    # Give the two actual project key aliases explicitly; all other candidate
    # refs are real, but the model's intermediate balance is wrong.
    candidates={c['label']:c['source'] for c in layout['columns']};calls=[];events=[]
    def request(name,data,prompt,validator,**kw):
        calls.append(name);assert name=='adaptive/export/column_aliases'
        reply={'aliases':deepcopy(candidates)}
        validator(reply)
        assert reply['aliases']['应付款']==ref('intermediate')
        return reply
    compiler=AdaptiveCompiler(Catalog([]),state['period'],request,lambda *x:events.append(x),state)
    final=compiler.build_report(b,s,report_rules_from_state(state))
    assert calls==['adaptive/export/column_aliases']
    assert any(c['label']=='应付款' and c['source']==ref('intermediate') for c in final['columns'])
    assert final['report_requirements']['monthly']['months']==['202711','202712']
    assert any(e[0]=='adaptive/export/semantic_normalization' for e in events)


def test_actual_inline_formula_heading_preserves_all_named_fields():
    from bonus_agent.adaptive_report_layout import report_plan
    from bonus_agent.adaptive_report_contract import derive_report_requirements,report_context
    b,s,state,_=example_report();m,scope=report_context(state)
    rules={'R1:1':{'phase':'export','quote':'计算列（全部使用 Excel 公式）：业务类别、可分配奖金。'}}
    plan=report_plan(rules)
    assert plan and {x['label'] for x in plan['base']}=={'业务类别','可分配奖金'}
    requirements=derive_report_requirements(rules,b,s,m,scope,state['period'])
    assert {x['label'] for x in requirements['formula_columns']}=={'业务类别','可分配奖金'}


@settings(max_examples=60,deadline=None)
@given(rows=st.lists(st.tuples(st.integers(10,12),st.integers(-100000,100000)),min_size=1,max_size=12),
       thousandths=st.integers(0,1000),rounding=st.sampled_from(['after_sum','per_record','none']))
@example(rows=[(11,1),(12,1)],thousandths=500,rounding='after_sum')
def test_month_groups_partition_actual_contributions_without_changing_final_person_rounding(rows,thousandths,rounding):
    from bonus_agent.adaptive_report_contract import derive_report_requirements,monthly_summary
    from decimal import ROUND_HALF_UP
    fields={'when':{'kind':'month','nullable':False},'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}}
    records=tuple(Record({'when':f'2027{month:02d}','id':str(i),'amount':D(cents)/100},f'source!{i+1}') for i,(month,cents) in enumerate(rows))
    metrics={'amount':metric('计奖总额',unique('amount'))}
    funding={'total':'amount','payable':'amount','alloc':'amount','destinations':{},'labels':{'total':'计奖总额','alloc':'可分配'},'summary_digits':2,'rules':[]}
    pop={'dataset':'source','keys':['when','id'],'where':True,'rules':[]}
    program=CalculationProgram(Inputs({'source':Dataset(fields,records)}),{'population':pop,'metrics':metrics,'funding':funding},'2027-10~2027-12')
    b=program.basis();rate=D(thousandths)/1000
    roles={label:{'label':label,'rate':{'num':str(weight)},'recipients':{'kind':'pending','label':label,'rules':[]},'rules':[]} for label,weight in [('A',rate),('B',1-rate)]}
    s=program.settlement({'roles':roles,'rounding':{'when':rounding,'digits':2,'rules':[]},'rules':[]},b)
    rules={'r':{'phase':'export','quote':'核算汇总按月分别输出，另加全期合计。'}}
    req=derive_report_requirements(rules,b,s,metrics,{'population':pop,'datasets':{'source':{'fields':fields}}},'2027-10~2027-12')
    before=fingerprint((b,s));groups=monthly_summary(b,s,req['monthly'],'2027-10~2027-12')
    assert [g['month'] for g in groups]==['202710','202711','202712']
    assert {k for g in groups for k in g['projects']}==set(b['projects'])
    assert sum(len(g['projects']) for g in groups)==len(rows)
    for item in s['people']:
        raw=sum((x['amount'] for g in groups for x in g['recipients'] if x['id']==item['id']),D(0))
        expected=raw if rounding=='none' else raw.quantize(D('.01'),rounding=ROUND_HALF_UP)
        assert expected==item['amount']
    assert fingerprint((b,s))==before


def export_edge_cases(path):
    series = {
        "tenths": ["0.1"] * 1000,
        "cents": ["0.01"] * 10000,
        "below": ["99.9999999999"],
        "above": ["100.0000000001"],
        "mixed": ["5000000000.2", "99.9", "-5000000000.1"],
        "refund": ["-1.25", "101.25"],
        "precise": ["12345678.9012345", "-12345678.9012345", "99.999999999", "0.000000001"],
    }
    fields = {"contract": {"kind": "id"}, "amount": {"kind": "money"}}
    records = tuple(Record({"contract": code, "amount": D(x)}, f"list/{code}!{i}")
                    for code, items in series.items() for i, x in enumerate(items, 2))
    tables = {tag: Schedule(((D(0), D('0.1'), True), (D(100), D('0.2'), inc)),
                           method='whole', negative='signed', below='first')
              for tag, inc in [('lower', True), ('upper', False)]}
    proofs = {tag: {'kind':'schedule', 'method': t.method, 'negative':t.negative, 'below':t.below, 'rules':[],
                    'bands':[{'label':str(lo),'lower':lo,'rate':rate,'inclusive':inc,
                              'band_source':f'policy!A{i}','rate_source':f'policy!B{i}', 'rules':[]}
                             for i,(lo,rate,inc) in enumerate(t.steps,2)]}
              for tag,t in tables.items()}
    metrics = {
        'sum':metric('原始销售额', {'query': {'dataset':'$project','aggregate':'sum','match':{},
                      'value':{'field':'amount'},'empty':'error','nulls':'error'}}),
        'incl':metric('含下限的档位',{'tier':{'schedule':'lower','value':ref('sum'),'output':'rate'}}),
        'excl':metric('不含下限的档位',{'tier':{'schedule':'upper','value':ref('sum'),'output':'rate'}}),
        'case':metric('区分大小写',op('if',op('eq',{'key':'contract'},'TENTHS'),99,0)),
        'guard':metric('零分母保护',op('if',op('and',op('ne',ref('sum'),100),
                       op('gt',op('div',1,op('sub',ref('sum'),100)),1)),1,0)),
        'gross':metric('合计',op('add',op('mul',ref('incl'),1000),ref('case'))),
        'alloc':metric('可分配',op('round',ref('gross'),2)),
    }
    pop={'dataset':'lines','keys':['contract'],'where':True,'rules':[]}
    funding={'total':'gross','payable':'gross','alloc':'alloc','destinations':{},
             'labels':{'total':'合计','alloc':'可分配'},'summary_digits':2,'rules':[]}
    inputs=Inputs({'lines':Dataset(fields,records)},schedules=tables,parameter_evidence=proofs)
    program=CalculationProgram(inputs,{'population':pop,'metrics':metrics,'funding':funding},'2027-01')
    basis=program.basis()
    state={'adaptive_basis_contract':{'parts':{'scope_mapping':{'population':pop,'datasets':{'lines':{'fields':fields}}},
           'project_policy':{'metrics':metrics}},'clause_proposals':{}},
           'period':'2027-01','profile':'fixture','identity':'fixture','receipts':{},'specs':{},
           'basis_digest':fingerprint(basis)}
    proof=write_adaptive_workbook(path,basis,None,state)
    return proof, basis


def test_exported_amounts_recompute_at_true_decimal_boundaries(tmp_path):
    path = tmp_path / 'thresholds.xlsx'
    proof, basis = export_edge_cases(path)
    assert proof['program_value_count'] == 0
    # Replay from the actual formulas and their physical sources, without caches.
    wb = load_workbook(path, data_only=False)
    try:
        sheet = wb.worksheets[0]
        engine = Book(wb)
        for row in range(2, 2 + len(basis['projects'])):
            actual = [engine.value(sheet.title, f'{col}{row}') for col in 'CDEFGHI']
            expected = basis['projects'][sheet[f'A{row}'].value]['metrics']
            assert actual == [float(expected[key]) for key in ('sum','incl','excl','case','guard','gross','alloc')]
        # Recent Python releases compensate float sums, some supported Excel
        # releases do not. Check that the safe aggregation actually reached disk.
        assert proof['decimal_aggregates'] >= 3
        assert proof['split_aggregates'] == 1
        assert proof['formula_readback'] == proof['formula_count']
    finally:
        wb.close()


@pytest.mark.parametrize('letter', ['eq', 'ne', 'in'])
@pytest.mark.parametrize('left,right', [('Aa', 'aa'), ('aa', 'aa'), ('1', 1), (True, 1), (1, 1.0), (False, False)])
def test_exported_equality_obeys_case_and_value_kind(letter, left, right):
    w=Workbook()
    try:
        sh=w.active
        sh['A1']=left
        sh['B1']=right
        expr=op(letter,ref('a'),ref('b'))
        sh['C1']='='+excel_expr(expr,{('ref','a'):'A1',('ref','b'):'B1'},{},{},{},'2027-01')
        expected=type(left) is type(right) and left==right or type(left) is int and type(right) is float and left==right
        assert Book(w).value(sh.title,'C1') is (not expected if letter=='ne' else expected)
    finally:
        w.close()


@pytest.mark.parametrize('name,first', [('and',False),('or',True)])
def test_report_formula_does_not_execute_an_inapplicable_branch(name,first):
    expr=op(name,first,op('gt',op('div',1,0),0))
    w=Workbook()
    try:
        sh=w.active
        sh['A1']='='+excel_expr(expr,{},{},{},{},'2027-01')
        assert Book(w).value(sh.title,'A1') is first
    finally:
        w.close()


@pytest.mark.parametrize('target', ['核算汇总','计算查询'])
def test_export_refuses_a_changed_formula_even_with_a_correct_cache(tmp_path,monkeypatch,target):
    from xlsxwriter.worksheet import Worksheet
    write=Worksheet.write_formula
    changed=[]
    def inject(self,row,col,expr,*args,**kwargs):
        if self.name==target and not changed:
            changed.append((row,col))
            expr='=13+42'
        return write(self,row,col,expr,*args,**kwargs)
    monkeypatch.setattr(Worksheet,'write_formula',inject)
    basis,_,state,_=example_report()
    output=tmp_path/'previous.xlsx'
    output.write_bytes(b'previous approved file')
    with pytest.raises(ProgramError) as caught:
        write_adaptive_workbook(output,basis,None,state)
    assert changed and caught.value.owner=='export'
    assert caught.value.details['failure_code']=='report_formula_mismatch'
    assert target in str(caught.value)
    assert output.read_bytes()==b'previous approved file'


@pytest.mark.parametrize('damage', ['amount','boolean','case','blank','missing','literal_sheet'])
def test_full_query_and_literal_sheet_readback(tmp_path,monkeypatch,damage):
    """Correct project totals must not conceal an altered physical query."""
    from xlsxwriter.worksheet import Worksheet
    write,write_row=Worksheet.write_formula,Worksheet.write_row
    changed=[]

    def inject(self,row,col,expr,form=None,value=0):
        if self.name=='计算查询' and not changed:
            if damage=='amount' and type(value) is float:
                changed.append('D2')
                value+=100
            elif damage=='boolean' and type(value) is bool:
                changed.append('D6')
                value=int(value)
            elif damage=='case' and value=='Retail':
                changed.append('D4')
                value='retail'
            elif damage=='blank':
                changed.append('D2')
                value=''
            elif damage=='missing':
                changed.append('D2')
                return self.write(row,col,value,form)
        return write(self,row,col,expr,form,value)

    def add_formula(self,row,col,*args,**kwargs):
        result=write_row(self,row,col,*args,**kwargs)
        if damage=='literal_sheet' and self.name=='参数与来源' and row==1 and not changed:
            changed.append('I2')
            write(self,row,8,'=199+1',None,200)
        return result

    monkeypatch.setattr(Worksheet,'write_formula',inject)
    monkeypatch.setattr(Worksheet,'write_row',add_formula)
    basis,_,state,_=example_report()
    target=tmp_path/'previous.xlsx'
    target.write_bytes(b'last reviewed workbook')
    with pytest.raises(ProgramError) as error:
        write_adaptive_workbook(target,basis,None,state)
    expected_sheet='参数与来源' if damage=='literal_sheet' else '计算查询'
    assert changed and error.value.location==expected_sheet+'!'+changed[0]
    failure='report_formula_mismatch' if damage in ('missing','literal_sheet') else 'report_formula_cache_mismatch'
    assert error.value.details['failure_code']==failure and error.value.owner=='export'
    assert target.read_bytes()==b'last reviewed workbook'


def test_written_formulas_read_exact_text_and_types_in_small_chunks():
    from xml.etree.ElementTree import XMLParser
    from bonus_agent.adaptive_report_eval import _WrittenFormulas
    header='<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
    footer='</sheetData></worksheet>'
    formula='<c r="A7" t="str"><f>IF(B7&lt;2,"甲&amp;乙","")</f><v>甲&amp;乙</v></c>'
    row='<row r="7">'+formula+'<c r="B7"><f>2-1</f><v>1.0</v></c><c r="C7"><f>""</f><v></v></c></row>'
    def check(xml):
        planned={'A7':('=IF(B7<2,"甲&乙","")','甲&乙'),'B7':('=2-1',1),'C7':('=""','')}
        parser=XMLParser(target=_WrittenFormulas('明细',planned))
        for b in (header+xml+footer).encode():
            parser.feed(bytes([b]))
        parser.close()
        assert not planned
    check(row)
    for corrupt in (row+row, row.replace(formula,formula+formula), row.replace('B7"','B8"'),
                    row.replace('<v></v>','<v>0</v>'),row.replace('<v></v>',''),
                    row.replace('<v>1.0</v>','<v>1.0</v><v>1.0</v>'),row.replace('<v>1.0</v>','<v>NaN</v>'),
                    row.replace('r="B7"','r="B7" t="str"'),row.replace(formula,''),
                    row.replace('1.0</v>', '1.0_0</v>'), row.replace('1.0</v>', '１</v>')):
        with pytest.raises(ProgramError):
            check(corrupt)


@pytest.mark.parametrize('average', [False, True])
@pytest.mark.parametrize('numbers,method', [
    (['0.0100', '99.99', '-10.2'], 'scaled'),
    (['7', '8.00', '-4'], 'ordinary'),
    (['12345678.9012345', '-12345678.9', '4.123456789'], 'split'),
    (['0.000000000000000123', '0.000000000000000321'], 'split'),
])
def test_range_math_preserves_refunds_precision_and_free_edits(numbers, method, average):
    from bonus_core.report.xlcalc import decimal_range_formula
    amounts=list(map(D,numbers))
    formula,mode=decimal_range_formula(f'A1:A{len(amounts)}', amounts, average=average)
    assert mode==method
    wb=Workbook()
    try:
        sh=wb.active
        for i,value in enumerate(amounts,1):
            sh[f'A{i}']=float(value)
        sh['B1']='='+formula
        for edit in [False,True]:
            if edit:
                amounts[0]=D('0.0123456')
                sh['A1']=float(amounts[0])
            got=Book(wb).value(sh.title,'B1')
            expected=float(sum(amounts)/(len(amounts) if average else 1))
            assert got==pytest.approx(expected,rel=1e-13,abs=2e-9 if abs(expected)>1 else 1e-24)
    finally:
        wb.close()


def test_new_report_builder_cannot_reuse_a_receipt_with_stale_formula_rules(tmp_path,monkeypatch):
    from bonus_agent import adaptive_export as export
    _,_,state,_=example_report()
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    state.update(files={'orders.xlsx':fingerprint('source')}, mode=ADAPTIVE_MODE)
    state['receipts']['basis_review']={'status':'PASS'}
    path=tmp_path/'basis.xlsx'
    path.write_bytes(b'same bytes')
    proof={'format':export.FORMAT,'people':0}
    monkeypatch.setattr(export,'_formula_profile',lambda state:'first')
    state['basis_report_receipt']=export.basis_report_receipt(path,state,proof)
    assert export.can_reuse_basis_report(path,state)
    monkeypatch.setattr(export,'_formula_profile',lambda state:'second')
    assert not export.can_reuse_basis_report(path,state)
    state['basis_report_receipt'].pop('formula_profile')
    assert not export.can_reuse_basis_report(path,state)


def test_native_excel_recomputes_the_decimal_boundary_fixture(tmp_path):
    """Opt in on Windows with local Excel and pywin32. Never open a live case."""
    import os
    if os.environ.get('BONUS_TEST_EXCEL')!='1':
        pytest.skip('Set BONUS_TEST_EXCEL=1 for a separate local Excel instance')
    import win32com.client
    path=tmp_path/'synthetic.xlsx'
    _,basis=export_edge_cases(path)
    excel=win32com.client.DispatchEx('Excel.Application')
    try:
        excel.Visible=False
        excel.AutomationSecurity=3
        excel.DisplayAlerts=False
        excel.EnableEvents=False
        assert excel.Workbooks.Count==0
        w=excel.Workbooks.Open(str(path.resolve()),UpdateLinks=0,ReadOnly=True,AddToMru=False)
        try:
            assert w.ReadOnly and not w.LinkSources(1) and not w.Connections.Count
            excel.CalculateFullRebuild()
            assert excel.CalculationState==0
            data=w.Worksheets(1).Range(f"A2:I{1+len(basis['projects'])}").Value2
            assert len(data)==len(basis['projects'])
            for identity,_,*values in data:
                source=basis['projects'][identity]['metrics']
                assert values==[float(source[k]) for k in ('sum','incl','excl','case','guard','gross','alloc')]
        finally:
            w.Close(SaveChanges=False)
    finally:
        excel.Quit()


def test_unmatched_excel_route_is_error_not_default_schedule():
    from bonus_core.report.xlcalc import XlErr
    formula=excel_expr({'tier':{'selectors':[ref('category')],'cases':[{'values':['known'],'schedule':'A'}],
        'value':ref('amount'),'output':'amount'}},{('ref','category'):'A1',('ref','amount'):'B1'},{},
        {'A':{'bands':[('0','0.1',True)],'below':'first','negative':'signed','method':'whole'}},{},'2027-11')
    w=Workbook();s=w.active;s['A1']='unknown';s['B1']=100;s['C1']='='+formula
    try:assert Book(w).value(s.title,'C1')==XlErr('#N/A')
    finally:w.close()


def test_financial_formula_audit_checks_currency_precision_not_only_relative_error():
    from bonus_agent.adaptive_export import _verify_scalar_formula
    expected=D('1000000000000.00')
    with pytest.raises(ProgramError) as caught:
        _verify_scalar_formula('A1+0.01',expected,{"'S'!A1":expected},'S',{'label':'实际金额','rules':[]},'S!A2',money_digits=2)
    assert caught.value.details['failure_code']=='report_formula_mismatch'


def test_required_actual_output_fields_are_not_satisfied_by_citing_the_rule():
    from bonus_agent.adaptive_report_contract import derive_report_requirements,enforce_report_requirements,report_context
    b,s,state,layout=example_report();m,scope=report_context(state)
    rules={'X:1':{'phase':'export','quote':'项目字段：合同号、无法绑定的审核字段。'}}
    req=derive_report_requirements(rules,b,s,m,scope,state['period'])
    with pytest.raises(ProgramError) as caught:enforce_report_requirements(layout,b,s,req,m)
    assert caught.value.details['failure_code']=='report_output_missing'
    assert '无法绑定的审核字段' in caught.value.details['missing_columns']


def test_report_only_invalidation_preserves_executed_money_and_approval():
    from bonus_agent.adaptive_recovery import invalidate_for_repair
    state={'approval':{'status':'PASS','digest':'approved'},'basis_digest':'approved',
        'adaptive_basis_contract':{'parts':'actual'},'adaptive_roster_contract':{'actual':'roster'},
        'adaptive_output_contract':{'wrong':'old'},'adaptive_output_coverage':{'old':'coverage'},
        'adaptive_report_validation':{'status':'PASS'},'receipts':{'basis_review':{'status':'PASS'},'settlement_review':{'status':'PASS'},
        'adaptive/export/column_aliases':{'status':'PASS'}},'node_receipts':{'basis':{'status':'PASS'},'settlement':{'status':'PASS'},'export':{'status':'PASS'}}}
    original=deepcopy(state)
    invalidate_for_repair(state,{'export':['settlement_review']},'export',['adaptive/export/column_aliases'],
        {'owner':'export','kind':'binding','details':{'failure_code':'report_semantic_binding'}})
    for k in ('approval','basis_digest','adaptive_basis_contract','adaptive_roster_contract'):
        assert state[k]==original[k]
    assert state['receipts']['basis_review']==original['receipts']['basis_review']
    assert state['receipts']['settlement_review']==original['receipts']['settlement_review']
    assert 'adaptive_output_contract' not in state and 'adaptive_report_validation' not in state
    assert state['node_receipts']['basis']==original['node_receipts']['basis']


@settings(max_examples=70,deadline=None)
@given(base=st.integers(-10000,20000),boundary=st.integers(1,500),r1=st.integers(0,100),
       r2=st.integers(0,100),other=st.integers(0,100),selector=st.sampled_from(['Retail','retail',1,'1',True]),
       whole=st.booleans(),inclusive=st.booleans(),output=st.sampled_from(['rate','amount']))
@example(base=100,boundary=100,r1=20,r2=40,other=70,selector='Retail',whole=True,inclusive=False,output='rate')
def test_excel_routed_schedule_matches_engine(base,boundary,r1,r2,other,selector,whole,inclusive,output):
    values=['Retail','retail',1,'1',True]
    steps=((D(0),D(r1)/100,True),(D(boundary),D(r2)/100,inclusive))
    other_steps=((D(0),D(other)/100,True),)
    method='whole' if whole else 'progressive'
    schedules={'A':{'bands':[(str(lo),str(rate),inc) for lo,rate,inc in steps],'method':method,'below':'first','negative':'signed'},
               'B':{'bands':[(str(lo),str(rate),inc) for lo,rate,inc in other_steps],'method':'whole','below':'first','negative':'signed'}}
    cases=[{'values':[v],'schedule':'A' if type(v)is str and v=='Retail' or type(v)is int else 'B'} for v in values]
    expr={'tier':{'value':ref('amount'),'output':output,'selectors':[ref('class')],'cases':cases}}
    formula=excel_expr(expr,{('ref','amount'):'A1',('ref','class'):'B1'},{},schedules,{},'2027-11')
    w=Workbook();ws=w.active;ws['A1']=base;ws['B1']=selector;ws['C1']='='+formula
    try:
        actual=Book(w).value(ws.title,'C1')
        is_a=type(selector)is str and selector=='Retail' or type(selector)is int
        selected=steps if is_a else other_steps
        want=bracket(D(base),selected)[1] if output=='rate' else tier_amount(D(base),selected,method if is_a else 'whole','signed')
        assert actual==pytest.approx(float(want),abs=1e-8)
    finally:w.close()
