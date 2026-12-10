from copy import deepcopy
from decimal import Decimal

import pytest
from hypothesis import given, strategies as st, settings

from bonus_agent.adaptive_compiler import (
    prepared_rule_units, canonicalize_reviewed_rule_proposals, answer_owner_overrides)
from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.adaptive_role_matrix import (
    recognize_role_matrix, infer_matrix_binding, compile_matrix_binding)
from bonus_agent.commission_sources import Catalog, ParameterTable
from bonus_agent.adaptive_sources import read_parameters
from bonus_core.engine.adaptive import ProgramError


def inputs(alias='旧任务', physical='延续任务', answer=None, change=None):
    cat=Catalog([])
    for i, title in enumerate(('东区 项目角色分配比例', '西区 项目角色分配比例'),1):
        cat.tables['T'+str(i)]=ParameterTable('T'+str(i),'policy.pptx',i,1,title,
            [['角色','起始任务',physical],['实施岗','30','20' if i==1 else '40'],
             ['支持岗','70','80' if i==1 else '60']])
    cat.blocks.update({
        'R1':{'file':'policy.md','where':'第1行','text':'| 制度表标题 | 适用行 | 适用列 | 裸数默认单位 |'},
        'R2':{'file':'policy.md','where':'第2行','text':'| --- | --- | --- | --- |'},
        'R3':{'file':'policy.md','where':'第3行','text':f'| 东区 项目角色分配比例 | 实施岗、支持岗 | 起始任务、{alias}、{physical} | % |'},
        'R4':{'file':'policy.md','where':'第4行','text':f'| 西区 项目角色分配比例 | 实施岗、支持岗 | 起始任务、{physical} | % |'}})
    q={'id':'q-alias','text':'确认实际角色表类别','related':'scope_mapping','decision_owner':'scope_mapping',
       'answer':answer or f'以原生表实际列头为准，将“{alias}”视为“{physical}”同一列读取',
       'decision_type':'binding','decision_key':'test-decision','scope_fingerprint':'batch',
       'evidence':[{'file':'policy.md / 第3行','quote':cat.blocks['R3']['text'],'ok':True,'kind':'original_quote'}]}
    if change=='different_row':q['evidence'][0]['file']='policy.md / 第4行'
    if change=='incomplete_quote':q['evidence'][0]['quote']=alias
    if change=='missing_target':q['answer']=f'将“{alias}”视为“缺列”同一列读取'
    if change=='wrong_scope':q['scope_fingerprint']='other'
    if change=='duplicate_table':cat.tables['T2'].title=cat.tables['T1'].title
    if change=='contrary_answer':q['answer']=f'“{alias}”和“{physical}”不是同一列，应另行补表'
    if change=='extra_instruction':q['answer']+='，费率翻倍'
    if change=='physical_alias_exists':
        cat.tables['T1'].rows[0][1]=alias
    if change=='extra_category':
        cat.blocks['R3']['text']=cat.blocks['R3']['text'].replace(' | % |','、另一个类别 | % |')
        q['evidence'][0]['quote']=cat.blocks['R3']['text']
    questions=[q]
    if change=='conflicting_answers':
        r=deepcopy(q);r['id']='q-other';r['decision_key']='other'
        r['answer']=f'将“{alias}”视为“起始任务”同一列读取';questions.append(r)
    attach_question_authority(cat,questions,'batch')
    return cat,questions


def compile_actual(cat, *, old=False):
    kw={'semantic_version':'actual_source_effects_v15'} if old else {}
    units,_=prepared_rule_units(cat,{'sheets':{},'unreadable':{}},'2028-04',**kw)
    chosen={k:v for k,v in units.items() if k in ('R3','R4','T1R2','T1R3','T2R2','T2R3') or k.startswith('Rans_')}
    proposals={k:{'disposition':'operative','reason':'实际原文',
        'clauses':[{'quote':v['text'],'meaning':'实际列/制度角色率','kind':'policy' if k.startswith('Rans_') else 'table',
                   'level':'source','operation':'binding'}]} for k,v in chosen.items()}
    return chosen,canonicalize_reviewed_rule_proposals(cat,chosen,proposals,**kw)[1]


@pytest.mark.parametrize('alias,physical',[('旧任务','延续任务'),('老批次','老批次*')])
def test_confirmed_alias_moves_to_exact_role_consumer_not_asking_stage(alias,physical):
    cat,questions=inputs(alias,physical)
    units,rules=compile_actual(cat)
    rid='Rans_q-alias:1';rule=rules[rid]
    assert rule['phase']=='roster'  # Current bug: scope_mapping forces an unexecutable rule.
    assert (rule['level'],rule['operation'])==('person','parameter')
    assert answer_owner_overrides(questions,rules)=={'q-alias':'roster'}
    assert units['Rans_q-alias']['authority']['owner']=='scope_mapping'
    assert questions[0]['decision_owner']=='scope_mapping'
    matrix=recognize_role_matrix(cat,units,rules);assert matrix
    assert rid in matrix['rule_ids']
    assert {p['source']['table'] for p in matrix['parameters'].values() if rid in p['rules']}=={'T1'}
    assert {p['source']['column'] for p in matrix['parameters'].values() if rid in p['rules']}=={3}
    basis={'projects':{'a':{'key_values':{},'metrics':{'dept':'东区','category':alias}},
                       'b':{'key_values':{},'metrics':{'dept':'西区','category':physical}},
                       'c':{'key_values':{},'metrics':{'dept':'东区','category':'起始任务'}}}}
    binding=infer_matrix_binding(matrix,basis);assert binding
    rates,params=compile_matrix_binding(matrix,basis,binding)
    actual,_=read_parameters(cat,params,owner='roster')
    assert Decimal('0.2') in actual.values() and Decimal('0.4') in actual.values()
    broken=deepcopy(binding);v=next(v for v in broken['cases'] if alias in v['values'])
    v['vector']=next(k for k,x in matrix['vectors'].items() if x['table']=='T1' and x['column']==2)
    with pytest.raises(ProgramError,match='类别/分支原文不一致'):compile_matrix_binding(matrix,basis,broken)
    _,old_rules=compile_actual(cat,old=True)
    assert old_rules[rid]['phase']=='scope_mapping'


@pytest.mark.parametrize('change',['different_row','incomplete_quote','missing_target','wrong_scope',
    'duplicate_table','contrary_answer','extra_instruction','physical_alias_exists','extra_category','conflicting_answers'])
def test_alias_does_not_override_actual_different_columns_or_unproved_scope(change):
    cat,_=inputs(change=change)
    units,_=prepared_rule_units(cat,{'sheets':{},'unreadable':{}},'2028-04')
    for uid,u in units.items():
        if uid.startswith('Rans_'):assert not u.get('role_category_alias_authority')


@given(suffix=st.text(alphabet='ABCDEF0123456789',min_size=1,max_size=10),
       punctuation=st.sampled_from(['','。','.']))
@settings(max_examples=20,deadline=None)
def test_arbitrary_exact_alias_does_not_change_role_rates(suffix,punctuation):
    alias='过去类别'+suffix;physical='现用类别'+suffix
    cat,_=inputs(alias,physical,answer=f'“{alias}”就是“{physical}”，按“{physical}”列读取，候选适用范围合并为“起始任务、{physical}”'+punctuation)
    units,rules=compile_actual(cat);matrix=recognize_role_matrix(cat,units,rules)
    assert matrix is not None
    rid='Rans_q-alias:1'
    proof=matrix['category_alias_proofs'][rid]
    assert proof['alias']==alias and proof['target']==physical and proof['table']=='T1'
    values,_=read_parameters(cat,matrix['parameters'],owner='roster')
    assert values and sum(values.values())==4
    assert {values[name] for name,p in matrix['parameters'].items() if rid in p['rules']}=={Decimal('.2'),Decimal('.8')}


def test_physical_columns_that_differ_only_by_marker_remain_distinct():
    cat,_=inputs('旧任务','续行*')
    # The real table also has a distinct unmarked column. The explicit
    # decision must not make both rates synonymous via lexical star stripping.
    cat.tables['T1'].rows[0][1]='续行'
    cat.blocks['R3']['text']=cat.blocks['R3']['text'].replace('起始任务','续行')
    cat.blocks['Rans_q-alias']['authority']['evidence'][0]['quote']=cat.blocks['R3']['text']
    units,rules=compile_actual(cat);matrix=recognize_role_matrix(cat,units,rules)
    assert matrix
    basis={'projects':{'a':{'key_values':{},'metrics':{'dept':'东区','category':'旧任务'}},
                       'b':{'key_values':{},'metrics':{'dept':'东区','category':'续行'}},
                       'c':{'key_values':{},'metrics':{'dept':'西区','category':'续行*'}}}}
    binding=infer_matrix_binding(matrix,basis);assert binding
    columns={tuple(c['values']):matrix['vectors'][c['vector']]['column'] for c in binding['cases']}
    assert next(v for k,v in columns.items() if '旧任务' in k)==3
    assert next(v for k,v in columns.items() if '续行' in k)==2
