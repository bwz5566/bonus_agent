from copy import deepcopy

from hypothesis import given, strategies as st
import pytest

from bonus_agent.adaptive_compiler import preflight_rule_candidate
from bonus_agent.adaptive_rules import (independently_split_policy_spans,
                                        reconcile_independent_source_candidate,
                                        validate_independent_obligations)
from bonus_core.engine.adaptive import ProgramError


def clause(quote, *, level='person', operation='assignment', kind='policy', **extra):
    return {'quote':quote,'meaning':quote,'level':level,'operation':operation,'kind':kind,**extra}


def report(quote):
    return clause(quote,level='report',operation='report',kind='output')


def unit(text,**extra):
    return {'file':'different_policy.md','where':'actual row','text':text,**extra}


def selected(*clauses):
    return {'disposition':'operative','reason':'实际独立义务','clauses':list(clauses)}


def packet(value):
    return {'units':{'U':value}}


@given(st.text(alphabet='ABCDEFGHIJKLMNOPQRSTUVWXYZ',min_size=1,max_size=8),
       st.sampled_from(['；',';','。','.','！','!']),
       st.sampled_from(['','- ','* ']))
def test_independent_duties_keep_the_actual_source_grain(label,sep,bullet):
    a=f'名单尚未确认时保留{label}类角色的金额'
    b=f'报表中单列{label}类暂存金额'
    actual=bullet+a+sep+b+'。'
    source=unit(actual);units={'U':source}
    candidate=packet(selected(clause(actual)))
    independent=packet(selected(clause(a),report(b)))
    preflight_rule_candidate(units,candidate);preflight_rule_candidate(units,independent)
    before=deepcopy(candidate);audit_before=deepcopy(independent)
    with pytest.raises(ProgramError) as ex:
        validate_independent_obligations(units,candidate,independent)
    assert ex.value.details['failure_code']=='independent_obligation_grain'
    repaired,changes=reconcile_independent_source_candidate(units,candidate,independent,preflight_rule_candidate)
    assert changes[0]['repair_kind']=='independent_obligation_grain'
    assert candidate==before and independent==audit_before
    assert repaired['units']['U']['clauses']==independent['units']['U']['clauses']
    validate_independent_obligations(units,repaired,independent)
    assert reconcile_independent_source_candidate(units,repaired,independent,preflight_rule_candidate) is None


def test_repair_only_the_conflated_policy_and_keep_other_compiler_obligation():
    a='未派送的奖励余额挂账';b='打印余额所属队组';c='未领取的奖励继续保留至下月'
    source=unit(f'{a}；{b}。{c}。');units={'U':source}
    candidate=packet(selected(clause(f'{a}；{b}'),clause(c)))
    independent=packet(selected(clause(a),report(b)))
    preflight_rule_candidate(units,candidate);preflight_rule_candidate(units,independent)
    remainder=deepcopy(candidate['units']['U']['clauses'][1])
    repaired,changes=reconcile_independent_source_candidate(units,candidate,independent,preflight_rule_candidate)
    assert len(changes)==1 and len(repaired['units']['U']['clauses'])==3
    assert repaired['units']['U']['clauses'][-1]==remainder
    validate_independent_obligations(units,repaired,independent)


def test_same_phase_duties_can_be_separate_and_have_each_actual_condition():
    a='无名单的值暂记团队公共账户';b='团队提交已审核人员清单之后按已备案的份额再归属'
    actual=a+'；'+b+'。';source=unit(actual);units={'U':source}
    candidate=packet(selected(clause(actual)))
    independent=packet(selected(clause(a),clause(b)))
    preflight_rule_candidate(units,candidate);preflight_rule_candidate(units,independent)
    repaired,_=reconcile_independent_source_candidate(units,candidate,independent,preflight_rule_candidate)
    assert [c['quote'] for c in repaired['units']['U']['clauses']]==[a,b]


@pytest.mark.parametrize('reason,actual,compiled,audited',[
    ('unknown extra subject','甲组余额归库；报表列示甲组余额；等待下月审批',
     ['甲组余额归库；报表列示甲组余额；等待下月审批'],['甲组余额归库','报表列示甲组余额']),
    ('repeat source phrase','余额归库；报表列示；余额归库',
     ['余额归库；报表列示；余额归库'],['余额归库','报表列示']),
    ('overlapping original quotes','余额归库；报表列示余额',
     ['余额归库；报表列示余额'],['余额归库；报表','报表列示余额']),
    ('already assigned separately','余额归库；报表列示余额',
     ['余额归库；报表列示余额','报表列示余额'],['余额归库','报表列示余额']),
    ('unsafely divided condition','如果名单确认，奖励归属本人',
     ['如果名单确认，奖励归属本人'],['如果名单确认','奖励归属本人']),
    ('conditional alternative','名单确认后奖励归属本人；否则奖励暂存',
     ['名单确认后奖励归属本人；否则奖励暂存'],['名单确认后奖励归属本人','否则奖励暂存']),
    ('percentage unit cannot disappear','剩余份额按25%；报表列示余额',
     ['剩余份额按25%；报表列示余额'],['剩余份额按25','报表列示余额']),
    ('minus sign cannot disappear','-25元转入余额；单列实际金额',
     ['-25元转入余额；单列实际金额'],['25元转入余额','单列实际金额']),
    ('literal formula stays intact','提成金额=销售额*费率；报表列示余额',
     ['提成金额=销售额*费率；报表列示余额'],['提成金额=销售额*费率','报表列示余额']),
])
def test_do_not_synthesize_a_split_if_source_or_other_execution_evidence_would_be_lost(reason,actual,compiled,audited):
    assert independently_split_policy_spans(unit(actual),selected(*(clause(q) for q in compiled)),
                                              selected(*(clause(q) for q in audited)))==[],reason


def test_no_rewrite_of_financial_override_or_native_rate_rows():
    a='团队余额归库';b='报表列示金额';raw=a+'；'+b
    for flags in ({'authority':{'owner':'roster'}},{'table':True},{'superseded_entirely':True}):
        assert independently_split_policy_spans(unit(raw,**flags),selected(clause(raw)),selected(clause(a),report(b)))==[]
