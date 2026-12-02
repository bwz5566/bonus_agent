from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_diagnostics import describe_adaptive_failure,model_repair_plan,semantic_failure_identity
from bonus_agent.commission_chain import _adaptive_failure_context,workflow_manifest,ADAPTIVE_MODE,canonical_business_question
from bonus_agent.failure import explain,to_text


def actual_query_diagnostic(reason):
    return {'identified':'risk_amount/sum 没有可用匹配行','owner':'coefficient_policy','kind':'data','dataset':'risk_amount',
            'metric':'ratio','key':'["202701","A"]','rules':['U:1'],
            'details':{'failure_code':'lookup_empty','empty_reason':reason,'source_row_count':12,
                       'matched_before_filter':0 if reason=='no_key_match' else 3,'selected_row_count':3 if reason=='all_values_null' else 0,
                       'usable_value_count':0,'null_value_count':3 if reason=='all_values_null' else 0,'match_values':{'contract':'A'}}}


@pytest.mark.parametrize('reason,plain', [('no_key_match','没有找到相同'),('filtered_out','全部排除'),('all_values_null','全部为空')])
def test_actual_missing_query_failure_is_explained_from_observations(reason,plain):
    d=actual_query_diagnostic(reason)
    state={'adaptive_rule_sources':{'U':{'file':'口径.md','where':'第12行','text':'按合同找风险金额，查不到时按原文缺值规则。'}},
           'specs':{'reference_mapping':{'datasets':{'risk_amount':{'label':'风险金额参考表'}}}}}
    context=_adaptive_failure_context(d,state,workflow_manifest(ADAPTIVE_MODE))
    message=to_text(d['identified'],diagnosis=context)
    assert plain in message and '12 条' in message and 'contract=A' in message
    assert '风险金额参考表' in message and '口径.md' in message and '第12行' in message
    assert '为什么会出现问题' in message and '程序应如何处理' in message and '不能据此判定材料缺失' in message
    assert '怎么继续：' not in message and explain(d['identified'],diagnosis=context)['ask']==''
    card=model_repair_plan(json.dumps(d));assert card['failure_code']=='lookup_empty' and '关联' in card['repair_steps'][0]


def test_legacy_missing_lookup_does_not_invent_counts():
    error='risk_amount/sum 没有可用匹配行'
    old={'item':'参考表 / 合同A','identified':'已定位口径原文','missing':error,'impact':'尚未核算','failure_kind':'data'}
    text=to_text(error,diagnosis=old)
    assert '旧日志未记录' in text and '程序应如何处理' in text and '已绑定记录' not in text
    assert explain(error,diagnosis=old)['detail']==error


def test_failure_identifies_actual_workbook_sheet_and_physical_header():
    from types import SimpleNamespace
    from bonus_agent.commission_sources import Sheet
    d=actual_query_diagnostic('no_key_match')
    d['details']['query']={'value':{'field':'amount'},'match':{'contract':{'key':'agreement'}}}
    state={'source_manifest':{'S1':{'file':'风险明细.xlsx','coordinate':'应收','kind':'sheet'}},
           'specs':{'reference_mapping':{'datasets':{'risk_amount':{'label':'风险金额参考表',
               'sources':[{'sheet':'S1','header_row':1,'columns':{'contract':'B','amount':'C'}}]}}}}}
    catalog=SimpleNamespace(sheets={'S1':Sheet('S1','风险明细.xlsx','应收',[('项目','合同编号','风险金额')])})
    text=_adaptive_failure_context(d,state,workflow_manifest(ADAPTIVE_MODE),catalog=catalog)['identified']
    assert '《风险明细.xlsx》/应收' in text and 'B1（合同编号）' in text and 'C1（风险金额）' in text


def test_signed_check_failure_shows_observed_values_without_claiming_source_wrong():
    diagnostic={'identified':'正常可分配奖金不应为负','kind':'check','owner':'hold_policy','rules':['U:1'],
                'details':{'failure_code':'check_failed','referenced_metrics':{'net':{'label':'正常可分配奖金','value':'-10.25'}}}}
    g=describe_adaptive_failure(diagnostic)
    assert g['category']=='program' and '-10.25' in g['facts'][0] and '不能仅凭' in g['problem']
    assert '原文没有规定' in g['repair']


def test_technical_and_vague_questions_are_not_financial_decisions():
    with pytest.raises(ValueError,match='程序表达式'):canonical_business_question('DSL 里面的 field 如何编写？')
    with pytest.raises(ValueError,match='不能只写'):canonical_business_question({'text':'这一项如何算？','identified':'无法判断','missing':'材料不足','impact':'未知'})
    q=canonical_business_question({'text':'实际工时超过制度表最高档，是否按最高档计算？','identified':'某个实际订单工时105','missing':'制度最高档100之后的适用比例','impact':'影响该订单计奖金额'})
    assert '最高档' in q['missing']


def test_same_actual_problem_identity_ignores_candidate_names_and_attempt_numbers():
    d=actual_query_diagnostic('no_key_match');changed=deepcopy(d);changed['metric']='renamed_by_model';changed['details']['attempt']=2
    assert semantic_failure_identity(d)==semantic_failure_identity(changed)
    changed['details']['match_values']['contract']='B'
    assert semantic_failure_identity(d)!=semantic_failure_identity(changed)


def test_different_actual_checks_or_missing_fields_are_not_the_same_failure():
    d={'identified':'金额不符合条件','owner':'hold_policy','kind':'check','metric':'check1','key':'A','rules':['R1:1'],
       'details':{'check_expression':{'op':'ge','args':[{'ref':'amount'},0]},
                  'referenced_metrics':{'amount':{'label':'本期金额','value':'-1'}}}}
    changed=deepcopy(d);changed['metric']='model_renamed_check'
    changed['details']['check_expression']['args'][0]['ref']='renamed'
    changed['details']['referenced_metrics']['renamed']=changed['details']['referenced_metrics'].pop('amount')
    assert semantic_failure_identity(d)==semantic_failure_identity(changed)
    changed['details']['check_expression']['op']='gt'
    assert semantic_failure_identity(d)!=semantic_failure_identity(changed)
    d={'identified':"field 引用不存在 'price'",'owner':'project_policy','kind':'binding','rules':['R1:1']}
    changed={**d,'identified':"field 引用不存在 'quantity'"}
    assert semantic_failure_identity(d)!=semantic_failure_identity(changed)


def test_partial_observations_and_explicit_precision_are_reported_without_guessing():
    d={'identified':'风险金额没有可用匹配行','owner':'coefficient_policy','kind':'data',
       'details':{'source_row_count':12}}
    g=describe_adaptive_failure(d)
    assert '已绑定记录 12 条' in g['facts'][0] and '按关联找到 0 条' not in g['facts'][0]
    d={'identified':"R:1 所选参数 '2' 不在精确引用中",'owner':'hold_policy','kind':'coverage','rules':['R:1']}
    state={'adaptive_rule_sources':{'R':{'file':'规则.docx','where':'第5段','text':'项目正常可分配金额四舍五入到两位小数。'}}}
    context=_adaptive_failure_context(d,state,workflow_manifest(ADAPTIVE_MODE))
    assert '材料已明确舍入精度 2 位' in context['missing']
    assert '中文' in context['cause'] and '后续汇总' in context['repair']


def test_request_budget_unknown_and_time_admission_are_distinct():
    unknown=explain('模型请求用量未确认（服务未返回完整有效 usage，或请求结果未知）；已保留 1000 tokens 估算额度，停止自动接续，不能把未知用量当作零')
    time=explain('作业请求时间事前拦截：剩余 22.0 秒，模型 pro 要求至少 240 秒；未发出请求')
    assert '可能已经收到' in unknown['title'] and '不要反复重发' in unknown['advice']
    assert '没有发送' in time['title'] and '无须更改材料' in time['advice']


def test_cross_period_failures_explain_real_scope_and_avoid_repeated_deductions():
    d={'identified':'实际多月被过滤为最后一月','owner':'scope_mapping','kind':'coverage','details':{
        'failure_code':'population_period_scope','actual_period':'2027Q1','last_month':'202703','required_full_period_witness':{'R1':'仅本核算期交易参与。'}}}
    g=describe_adaptive_failure(d)
    assert '2027Q1' in g['cause'] and '202703' in g['cause'] and '漏掉' in g['problem']
    assert any('仅本核算期交易参与' in f for f in g['facts'])
    d={'identified':'两区间预发源不同','owner':'roster','kind':'coverage','details':{'failure_code':'segment_person_source_conflict',
        'actual_input_conflicts':[{'dataset':'advances','previous_source':'原件!A2','current_source':'原件!A3'}]}}
    g=describe_adaptive_failure(d)
    assert '多扣或漏扣' in g['problem'] and any('原件!A2' in f for f in g['facts'])
    assert any('150元' in s and '少发30元' in s for s in g['repair_steps'])
