"""Source recognition must distinguish documentary punctuation from arithmetic."""
from copy import deepcopy

import pytest
from hypothesis import given, strategies as st

from bonus_agent.adaptive_compiler import preflight_rule_candidate
from bonus_agent.adaptive_rules import explicit_formulas, matrix_header, validate_clause_chunk
from bonus_agent.adaptive_source_recovery import audit_failure_signature
from bonus_agent.adaptive_source_semantics import source_rule_review_instructions
from bonus_agent.source_lists import acquisition_list, annotate_acquisitions, document_literal
from bonus_core.engine.adaptive import ProgramError


ROW = '获取材料 | 获取上季度账务资料：结清状态+渠道客户-发货单，运费，渠道清单'


def source(text, **extra):
    return {'text': text, 'file': '操作指南.xlsx', 'where': '工作表第3行', **extra}


def proposal(quote, formula=None):
    clause = {'kind': 'policy', 'level': 'source', 'operation': 'binding',
              'meaning': '按本批资料关联记录', 'quote': quote}
    if formula:
        clause.update(kind='formula', formula=formula)
    return {'units': {'U': {'disposition': 'operative', 'reason': '明确资料来源', 'clauses': [clause]}}}


@pytest.mark.parametrize('quote', [ROW, '获取上季度账务资料', '结清状态+渠道客户-发货单'])
def test_review_restores_all_documents_from_whole_verified_row(quote):
    units = {'U': source(ROW), 'S': source('本次核算范围：2031年4–6月，仅统计本季。')}
    annotate_acquisitions(units, '2031Q2')
    scope = units['U']['input_checklist']['accounting_scope']
    assert (scope['unit'], scope['start'], scope['end']) == ('S', '2031-04-01', '2031-06-30')
    assert 'input_checklist' in source_rule_review_instructions({'units': units})
    raw = proposal(quote, '结清状态+渠道客户-发货单')
    preflight_rule_candidate({'U': units['U']}, raw)
    obligations, _ = validate_clause_chunk({'U': units['U']}, raw)
    c = obligations['U:1']
    assert c['quote'] == ROW and c['formula'] is None
    assert (c['level'], c['operation']) == ('source', 'binding')
    assert '2031-04-01' in c['meaning'] and '渠道清单' in c['meaning']
    assert explicit_formulas(ROW) == []
    before = deepcopy(raw)
    preflight_rule_candidate({'U': units['U']}, raw)
    assert raw == before


def test_invented_quote_stays_blocked_and_stale_or_excluded_scope_is_ignored():
    units = {'U': source(ROW), 'S': source('范围：2031Q2'), 'X': source('期间：2031Q3')}
    annotate_acquisitions(units, '2031Q2')
    assert 'accounting_scope' not in units['U']['input_checklist']
    units['X']['superseded_entirely'] = True
    annotate_acquisitions(units, '2031Q2')
    assert units['U']['input_checklist']['accounting_scope']['unit'] == 'S'
    annotate_acquisitions(units, '2031Q1')
    assert 'accounting_scope' not in units['U']['input_checklist']
    with pytest.raises(ProgramError, match='引文'):
        validate_clause_chunk({'U': units['U']}, proposal('额外批准加奖'))
    units['U']['active_text'] = '奖励额=基数*比例'
    annotate_acquisitions(units, '2031Q2')
    assert 'input_checklist' not in units['U']
    assert 'input_checklist' not in source_rule_review_instructions({'units': units})


@pytest.mark.parametrize('raw', [
    '数据来源 | 销售额-折扣', '获取数据 | 单价*数量', '获取数据 | 回款额+销售额-成本',
    '获取数据 | 原始资料：净额+交易表，订单', '获取数据 | 发货单+订单表，奖金=销售额*比例',
    '获取数据 | 交易表+费用表\n奖励=基数*系数', '数据来源 | 销售表+库存表，剔除退货单',
    '计算公式 | 奖金表+提成表', '数据来源 | 合计=上期-本期', '取数 | 交易表+10',
    '获取材料 | 订单表-失效订单表', '取数说明 | 本季订单+新增订单-上季订单',
])
def test_intake_label_never_overrides_values_conditions_or_equations(raw):
    assert acquisition_list(raw) is None
    if '剔除' not in raw:
        assert explicit_formulas(raw)


@given(st.datetimes())
def test_full_worksheet_timestamp_is_a_value(dt):
    stamp = dt.isoformat(' ')
    assert document_literal(stamp.replace(' ', ''))
    assert explicit_formulas('对象 | 编号 | ' + stamp) == []
    assert explicit_formulas('有效天数 | 截止日期-登记日期') == ['截止日期-登记日期']


@pytest.mark.parametrize('value', [
    '来源 | 第123–145行', '说明 | 第8–12行 E列 06-20', '资料＝#规则清单-修订版.xlsx',
    '说明 | 初始表D8：2030-01-10 其他表第10–11行 E：2029-02-04',
    '结果 | 56,700件/月', '表单 | 签名/日期', '表单 | 填写复核意见／日期',
    '记录 | 成本表K41＝13.65% 对象23天／品类120天（旧类）',
])
def test_evidence_and_form_labels_are_not_calculations(value):
    assert explicit_formulas(value) == []


def test_date_fragment_does_not_reappear_as_a_formula():
    text = '概况 | 渠道 | 2035-09-12 00:00:00'
    clauses, _ = validate_clause_chunk({'U': source(text)}, proposal(text, '2035-09'))
    assert clauses['U:1']['formula'] is None


@pytest.mark.parametrize('expression', [
    '实际发货日期-客户首单日期', '销售额/数量', '销量+调增-调减', '基数*业务比例',
    '(收入+佣金)/费率*(费率-0.13)', 'A/B', '金额/人', '日期-2030-01-01',
])
def test_real_math_is_still_an_obligation(expression):
    assert explicit_formulas('计算结果 | ' + expression) == [expression]


def test_only_numerical_example_in_prose_is_separated():
    assert explicit_formulas('说明（计算公式为费率=基准值-0.02，比如费率=0.9-0.02=0.88）') == ['基准值-0.02']
    assert '金额*系数' in ''.join(explicit_formulas('说明（比例=原值-0.02，比如比例=0.9-0.02=0.88，奖励=金额*系数）'))


def test_named_axis_requires_real_percentage_matrix():
    rows = [['总监', '11%', '10%'], ['主管', '12%', '14%']]
    assert matrix_header(['角色', '国内', '海外/INT'], rows)
    assert not matrix_header(['角色', '国内', '海外/INT'], rows[:1])
    assert not matrix_header(['角色', '国内', '金额/USD'], rows)
    assert not matrix_header(['角色', '国内', '收入/数量'], rows)
    labels = ['角色', '国内', '海外/INT']
    unit = source(' | '.join(labels), table='T1', row=1, table_header=labels,
                  structural_header=matrix_header(labels, rows))
    candidate = {'units': {'U': {'disposition': 'context', 'reason': '列名', 'clauses': []}}}
    assert not validate_clause_chunk({'U': unit}, deepcopy(candidate))[0]
    for override in [{'row': 2}, {'structural_header': False}, {'active_text': '人均 | 总额/人数'}]:
        with pytest.raises(ProgramError, match='明确算式'):
            validate_clause_chunk({'U': {**unit, **override}}, deepcopy(candidate))


def test_audit_detects_same_unimplemented_equation_across_different_explanations():
    text = '结果 | 销售额-成本'
    with pytest.raises(ProgramError) as failure:
        validate_clause_chunk({'U': source(text)}, proposal(text))
    d = failure.value.diagnostic()
    assert d['details']['unresolved_source_formulas'] == ['销售额-成本']
    signature = audit_failure_signature(d, proposal(text))
    assert signature == audit_failure_signature(d, proposal('销售额'))
    for field, other in [('source_unit', 'V'), ('actual_source', '更正说明 | 销售额-成本'),
                         ('unresolved_source_formulas', ['销售额-退货'])]:
        changed = deepcopy(d)
        changed['details'][field] = other
        assert signature != audit_failure_signature(changed, proposal(text))
