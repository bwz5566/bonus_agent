"""Report-only answer scope is not a new main-population or funding rule."""
from copy import deepcopy
from hypothesis import given, strategies as st
import pytest

from bonus_agent.adaptive_questions import (annotate_readonly_report_answers,proven_readonly_report_answer,
    execution_authority_owner,answer_route_flexible)
from bonus_agent.adaptive_rules import validate_clause_chunk,verified_rule_route_review_fields,mark_contiguous_report_fields
from bonus_agent.adaptive_compiler import preflight_rule_candidate
from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
from bonus_core.engine.adaptive import ProgramError


def raw_answer(a='物流属性',b='实际换算比',*,answer=None,question_location='output.md / 第2行'):
    answer=answer or f'仅用于最终报表原始列展示，使用业务表的{a}与{b}。按已核验参加本期核算的实际对象原始行读取，保留实际原值，不改变已核算金额或舍入口径。'
    units={'heading':{'file':'output.md','where':'第1行','text':'输出核算报表'},
           'raw':{'file':'output.md','where':'第2行','text':f'1. 原始列：业务号、{a}、{b}、计奖基数。'},
           'answer':{'file':'本批实际财务答复','where':'q-new','text':answer,
              'question_execution_route_version':'reviewed_answer_clause_v1',
              'authority':{'kind':'question_answer','id':'q-new','owner':'export','scope':'batch-A',
                  'value':answer,'question':f'报表的{a}、{b}取什么物理列？',
                  'evidence':[{'ok':True,'kind':'original_quote','file':question_location,'quote':f'{a}、{b}'}]}}}
    mark_contiguous_report_fields(units);annotate_readonly_report_answers(units);return units


@given(st.sampled_from(['物流属性','付款渠道','交易种类','部门编码','有效类别']),
       st.sampled_from(['换算因子','单价','地区','合同币种','原始权重']))
def test_explicit_raw_report_reply_has_one_actual_export_obligation(a,b):
    units=raw_answer(a,b);source=units['answer'];proof=proven_readonly_report_answer(source)
    assert proof and proof['source_evidence'][0]['fields']==[a,b]
    assert execution_authority_owner(source)=='export' and not answer_route_flexible(source)
    # Reproduce the exact shape that caused the real upstream ownership loop:
    # the reviewer labels a display binding as a source/population rule.
    candidate={'units':{'answer':{'disposition':'output','reason':'模型误拆分',
        'clauses':[{'quote':source['text'],'meaning':source['text'],'kind':'policy','level':'source','operation':'population'}]}}}
    preflight_rule_candidate({'answer':source},candidate)
    obligation,_=validate_clause_chunk({'answer':source},candidate)
    rule,=obligation.values()
    assert (rule['phase'],rule['level'],rule['operation'],rule['kind'])==('export','report','report','output')
    assert rule['quote']==source['text']
    fields=verified_rule_route_review_fields({'answer':source},candidate)
    assert {tuple(f['path']) for f in fields}=={('units','answer',k) for k in ('reason','clauses','disposition')}
    view,projection=project_program_owned_review(candidate,fields)
    assert view['units']['answer']=={}
    with pytest.raises(ProgramError):
        validate_projected_review_patch({'status':'REVISE','patches':[{'op':'set','path':['units','answer','clauses'],'value':[]}]},
            projection,owner='scope_mapping',task='actual_report_reply',candidate=candidate)


@pytest.mark.parametrize('mode',['bad_quote','bad_location','no_scope','different_owner','mixed_money','wrong_value','no_explicit_boundary','nonraw_column'])
def test_never_freeze_genuine_financial_or_unproved_answers(mode):
    u=raw_answer()
    a=u['answer'];auth=a['authority']
    if mode=='bad_quote':auth['evidence'][0]['quote']='无关指标'
    elif mode=='bad_location':auth['evidence'][0]['file']='other.md / 第2行'
    elif mode=='no_scope':auth['scope']=''
    elif mode=='different_owner':auth['owner']='reference_mapping'
    elif mode=='mixed_money':a['text']+='重新计算奖金，按25%扣减。';auth['value']=a['text']
    elif mode=='wrong_value':auth['value']='另一个答复'
    elif mode=='no_explicit_boundary':a['text']='计算本期金额时使用物流属性与实际换算比。';auth['value']=a['text']
    elif mode=='nonraw_column':u['raw']['text']=u['raw']['text'].replace('原始列','计算列')
    annotate_readonly_report_answers(u)
    assert not proven_readonly_report_answer(a)


def test_changed_actual_answer_cannot_reuse_proof():
    units=raw_answer();a=deepcopy(units['answer']);assert proven_readonly_report_answer(a)
    a['text']+='重新计算金额。';a['authority']['value']=a['text']
    assert not proven_readonly_report_answer(a)
