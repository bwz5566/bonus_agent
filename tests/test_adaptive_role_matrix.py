from decimal import Decimal as D
from copy import deepcopy

import pytest
from hypothesis import given, strategies as st, settings

from bonus_agent.commission_sources import Catalog, ParameterTable
from bonus_agent.adaptive_role_matrix import recognize_role_matrix,compile_matrix_binding,validate_matrix_scope,normalize_matrix_scope,contingent_candidate,infer_matrix_binding
from bonus_agent.adaptive_sources import read_parameters
from bonus_core.engine.adaptive import ProgramError


def source(a,b):
    # Rates are independently generated in tenths of a percentage point.
    text=lambda n:str(D(n)/10)
    table=ParameterTable('T7','policy.pptx',4,1,'技术部门归属比例',[
        ['', '初始', '持续'],
        ['设计组',f'{text(a)} 东区\n{text(b)} 西区','25%'],
        ['支持组',f'{text(1000-a)} 东区\n{text(1000-b)} 西区','75%']])
    cat=Catalog([]);cat.tables['T7']=table
    units={'A':{'table':'T7','row':2},'B':{'table':'T7','row':3},'P':{}}
    rules={'a':{'unit':'A','quote':'设计组实际比例'},'b':{'unit':'B','quote':'支持组实际比例'},
           'p':{'unit':'P','quote':'角色比例未标单位时默认按百分数'}}
    return cat,units,rules


def eval_tree(expr,metrics,params):
    if not isinstance(expr,dict):return expr
    if 'param' in expr:return params[expr['param']]
    if 'ref' in expr:return metrics[expr['ref']]
    op=expr['op'];args=expr['args']
    if op=='if':return eval_tree(args[1] if eval_tree(args[0],metrics,params) else args[2],metrics,params)
    values=[eval_tree(a,metrics,params) for a in args]
    return {'eq':lambda:values[0]==values[1],'and':lambda:all(values),'or':lambda:any(values)}[op]()


@given(a=st.integers(0,1000),b=st.integers(0,1000))
@settings(max_examples=40,deadline=None)
def test_native_matrix_exact_percent_and_route_property(a,b):
    cat,units,rules=source(a,b)
    matrix=recognize_role_matrix(cat,units,rules);assert matrix
    assert len(matrix['rows'])==2 and len(matrix['vectors'])==3
    projects={str(i):{'key_values':{},'metrics':{'status':status,'area':area}}
              for i,(status,area) in enumerate([('初始','东区'),('初始','西区'),('持续','东区'),('持续','西区')])}
    basis={'projects':projects}
    vectors={(v['category'],v['branch']):k for k,v in matrix['vectors'].items()}
    binding={'selectors':['ref:status','ref:area'],'cases':[{'values':[p['metrics']['status'],p['metrics']['area']],
        'vector':vectors[(p['metrics']['status'],p['metrics']['area'] if p['metrics']['status']=='初始' else '')]} for p in projects.values()]}
    rates,parameters=compile_matrix_binding(matrix,basis,binding)
    actual,_=read_parameters(cat,parameters,owner='roster')
    design=next(k for k,v in matrix['rows'].items() if v['source_label']=='设计组')
    for p in projects.values():
        m=p['metrics'];expected=D(a if m['area']=='东区' else b)/1000 if m['status']=='初始' else D('.25')
        rv={k:eval_tree(v['rate'],m,actual) for k,v in rates.items()}
        assert rv[design]==expected and sum(rv.values())==1
    broken=deepcopy(binding);broken['cases'].pop()
    with pytest.raises(ProgramError,match='未准确覆盖'):
        compile_matrix_binding(matrix,basis,broken)
    inferred=infer_matrix_binding(matrix,basis);assert inferred is not None
    wrong=deepcopy(binding);wrong['cases'][0]['vector']=vectors[('初始','西区')]
    with pytest.raises(ProgramError,match='类别/分支原文不一致'):
        compile_matrix_binding(matrix,basis,wrong)
    cat.tables['T7'].rows[2][2]='74.9%'
    assert recognize_role_matrix(cat,units,rules) is None


def test_noncurrent_event_cannot_replace_current_assignment():
    cat,units,rules=source(100,200);matrix=recognize_role_matrix(cat,units,rules)
    rules['assign']={'unit':'S','quote':'按项目绑定实际姓名份额'}
    rules['future']={'unit':'F','quote':'若以后追回账款，按另行确认金额补发'}
    assert contingent_candidate(rules['future']) and not contingent_candidate(rules['assign'])
    roles={k:{'label':v['source_label'],'rules':['assign']} for k,v in matrix['rows'].items()}
    deferred={'trigger_quote':'若以后追回账款','missing_fact':'实际追回记录和此前扣留金额','checked_datasets':['roster'],
              'reason':'当前只分配已确认资金池'}
    scope={'roles':roles,'global_rules':[],'deferred':{'future':deferred},'person_program_required':False}
    assert validate_matrix_scope(matrix,rules,{'roster':{}},scope)[0]['rules']==['future']
    bad=deepcopy(scope);bad['deferred']['assign']={**deferred,'trigger_quote':'按项目绑定实际姓名份额'}
    with pytest.raises(ProgramError,match='不能将当前有效'):
        validate_matrix_scope(matrix,rules,{'roster':{}},bad)
    bad=deepcopy(scope);bad['person_program_required']=True
    with pytest.raises(ProgramError,match='额外人员计奖'):
        validate_matrix_scope(matrix,rules,{'roster':{}},bad)
    source_scope=deepcopy(scope)
    source_scope['global_rules']=['assign','upstream','assign']
    source_scope['deferred']['future']['checked_datasets']=['S9']
    source_scope['deferred']['future'].pop('trigger_quote')
    records=normalize_matrix_scope(matrix,rules,{'roster':{'sources':[{'sheet':'S9'}]}},source_scope,{'upstream'})
    assert source_scope['global_rules']==['assign']
    assert records[0]['checked_datasets']==['roster'] and records[0]['trigger_quote']==rules['future']['quote']
    source_scope['deferred']['future']['checked_datasets']=['fake-sheet']
    with pytest.raises(ProgramError,match='不存在的来源'):
        normalize_matrix_scope(matrix,rules,{'roster':{'sources':[{'sheet':'S9'}]}},source_scope,{'upstream'})
@pytest.mark.parametrize('quote', [
    '人员按月汇总后四舍五入到两位，再累计各月。',
    '每月先按员工编号累计后四舍五入到分，季度合计。',
    '财务要求按人员累计后四舍五入到分，不执行该规则。',
    '员工奖金汇总后四舍五入到分或每笔四舍五入到分。',
    '只有销售部适用，员工按姓名汇总后四舍五入到两位。',
    '按人员汇总后四舍五入到分的做法已经废止。',
    '若本月回款达标，员工按姓名汇总后四舍五入到分。',
    '个人提成按人员累计后四舍五入到两位，仅作报表显示。',
    '员工汇总后四舍五入，费率保留两位。',
    '本次按人员汇总后四舍五入到两位，待分配金额逐条四舍五入到分。',
    '不得按人员汇总后四舍五入到两位。',
    '按员工汇总后不需要四舍五入至分。',
    '上月按人员汇总后四舍五入到两位，本期另行通知。',
    '例如按人累计后四舍五入到两位，仅作演示。',
    '按姓名汇总后四舍五入到两位，仅供参考。',
    '员工按编号汇总后四舍五入到两位吗？',
    '每个项目汇总后四舍五入至分，角色金额保留原值。',
    '每笔订单四舍五入至分，随后计算个人提成。',
    '各待分配项按各自汇总值到分。',
    '个人奖金逐笔四舍五入到两位，或按人员汇总后四舍五入到两位。',
    '员工按工号累计后先保留原值。项目销售额四舍五入到两位。',
    '员工累计金额仅在报表展示时四舍五入到两位。',
    '人员汇总后四舍五入到分，个人明细每笔四舍五入到分。',
])
def test_rounding_shortcut_requires_affirmative_recipient_rule(quote):
    from bonus_agent.adaptive_role_matrix import infer_person_rounding
    assert infer_person_rounding({'r':{'unit':'U','quote':quote}}) is None


@pytest.mark.parametrize('quote,when', [
    ('财务本次确认：先按人员汇总，再四舍五入到两位。','after_sum'),
    ('每条角色金额保留原值，员工汇总后四舍五入保留两位。','after_sum'),
    ('员工个人份额每笔四舍五入到分再汇总，汇总后不再四舍五入。','per_record'),
    ('按每位员工逐笔四舍五入保留两位，按编号汇总后不再舍入。','per_record'),
    ('个人提成先逐笔四舍五入到两位，汇总后不再四舍五入到两位。','per_record'),
    ('人员与待分配金额分别按其汇总值保留到分。','after_sum'),
])
def test_rounding_shortcut_keeps_precision_and_timing_in_same_instruction(quote,when):
    from bonus_agent.adaptive_role_matrix import infer_person_rounding
    assert infer_person_rounding({'r':{'unit':'U','quote':quote}})=={'when':when,'digits':2,'rules':['r']}


def test_rounding_shortcut_does_not_mix_conflicting_rules_or_import_example_precision():
    from bonus_agent.adaptive_role_matrix import infer_person_rounding
    rules={'a':{'quote':'员工按编号汇总后四舍五入至分。'},'b':{'quote':'个人收入每笔四舍五入到两位。'}}
    assert infer_person_rounding(rules) is None
    rules['b']['quote']='示例：员工奖金每笔四舍五入到三位。'
    assert infer_person_rounding(rules)=={'when':'after_sum','digits':2,'rules':['a']}


def test_person_and_pending_rounding_share_confirmed_after_sum_precision():
    from bonus_agent.adaptive_role_matrix import infer_person_rounding
    rules={'p':{'unit':'U','quote':'按实际人员身份汇总全部角色原值后四舍五入到两位。'},
           'pending':{'unit':'U','quote':'各待分配项按各自汇总值到分，舍入差额单列。'}}
    assert infer_person_rounding(rules)=={'when':'after_sum','digits':2,'rules':['p','pending']}


def test_dynamic_native_scope_review_hides_only_derived_bookkeeping_and_allows_real_event_decisions():
    from bonus_agent.adaptive_role_matrix import matrix_scope_review_fields
    from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
    from bonus_agent.commission_chain import apply_review_patches
    cat,units,rules=source(100,200);matrix=recognize_role_matrix(cat,units,rules)
    rules['current']={'unit':'C','quote':'本批按人员累计后四舍五入到两位。'}
    rules['future']={'unit':'F','quote':'若以后实际追回账款，按另行确认金额补发'}
    data={'roster':{'sources':[{'sheet':'S1'}]}}
    scope={'roles':{k:{'label':v['source_label']} for k,v in matrix['rows'].items()},'deferred':{'future':{'missing_fact':'缺实际追回记录和决定','reason':'当前未触发'}},'person_program_required':False}
    normalize_matrix_scope(matrix,rules,data,scope)
    fields=matrix_scope_review_fields(matrix,rules,data,scope)
    view,projection=project_program_owned_review(scope,fields,owner='roster')
    assert set(view)=={'roles','deferred','person_program_required'} and all(set(x)=={'label'} for x in view['roles'].values())
    assert scope['global_rules']==['current'] and fields[0]['source']['coverage_only_not_period_or_rate_applicability']
    attempted={'status':'REVISE','patches':[{'op':'remove','path':['global_rules']}]}
    with pytest.raises(ProgramError,match='只读证据'):validate_projected_review_patch(attempted,projection,owner='roster',task='scope',candidate=scope)
    # A genuine changed event decision remains editable. Its actual current
    # consequence is recalculated, not blocked by a frozen old index value.
    changed={'status':'REVISE','patches':[{'op':'remove','path':['deferred','future']},{'op':'set','path':['person_program_required'],'value':True}]}
    validate_projected_review_patch(changed,projection,owner='roster',task='scope',candidate=scope)
    effective=apply_review_patches(scope,changed['patches'],owner='roster');normalize_matrix_scope(matrix,rules,data,effective)
    new=matrix_scope_review_fields(matrix,rules,data,effective)
    assert new[0]['value']==['current','future'] and fields[0]['value']==['current']
