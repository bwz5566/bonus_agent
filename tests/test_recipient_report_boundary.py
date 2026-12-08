from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import (
    AdaptiveCompiler, canonicalize_reviewed_rule_proposals, preflight_rule_candidate,
)
from bonus_agent.adaptive_rules import verified_rule_route_review_fields
from bonus_agent.commission_sources import Catalog
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


@pytest.mark.parametrize('quote,phase,level,operation,kind', [
    ('输出Excel-可分配提成金额 | 项目可分配提成金额', 'export', 'report', 'report', 'output'),
    ('输出报表-订单返利金额 | 订单可分配返利金额', 'export', 'report', 'report', 'output'),
    ('输出Excel-已分配提成 | 每人提成金额，每角色未分配金额', 'export', 'report', 'report', 'output'),
    ('若新人追回账款，按照追回奖金的提成，以一定比例奖励给新人，具体比例由Perry决策', 'roster', 'person', 'assignment', 'policy'),
    ('若新员工追回款项，按追回奖励金额，以10%奖励给新员工，比例由财务确认', 'roster', 'person', 'assignment', 'policy'),
    ('若巡检合格，按巡检奖励金额，以20%奖励给驻场技师，比例由财务确认', 'roster', 'person', 'assignment', 'policy'),
    ('若最终造成坏账，扣减业务员个人奖金（一事一议，事业部决策）', 'roster', 'person', 'adjustment', 'policy'),
    ('若发生严重违规，扣除员工个人提成100元', 'roster', 'person', 'adjustment', 'policy'),
    ('若发现重大失误，扣减陈某的个人奖金50元', 'roster', 'person', 'adjustment', 'policy'),
])
def test_actual_action_or_report_route_is_proved_before_funding(quote, phase, level, operation, kind):
    units = {'R': {'text': quote, 'file': 'new_policy.xlsx', 'where': '第1行'}}
    # The observed failure already came through independent source review:
    # the text was right, but the program let a recipient/report become a
    # pre-approval project funding obligation.
    draft = {'units': {'R': {'disposition': 'operative', 'reason': '完整原文', 'clauses': [
        {'quote': quote, 'meaning': quote, 'level': 'primary', 'operation': 'funding', 'kind': kind},
    ]}}}
    preflight_rule_candidate(units, draft)
    c = draft['units']['R']['clauses'][0]
    assert (c['phase'], c['level'], c['operation'], c['kind']) == (phase, level, operation, kind)
    assert c['quote'] == quote and c['meaning'] == quote
    fields = verified_rule_route_review_fields(units, draft)
    assert {f['path'][-1] for f in fields} >= {'phase', 'level', 'operation'}
    again = deepcopy(draft)
    preflight_rule_candidate(units, again)
    assert again == draft
    _, obligations, _ = canonicalize_reviewed_rule_proposals(Catalog([]), units, draft['units'])
    assert obligations['R:1']['phase'] == phase


def test_ownership_repair_accepts_actual_recipient_and_distinguishes_deduction():
    quotes = {
        'U1': '若新人追回款项，按追回奖金金额，以一定比例奖励给新人，具体比例由财务决定',
        'U2': '若最终形成坏账，扣减业务员个人奖金（一事一议，部门决定）',
    }
    units = {uid: {'file': 'policy.md', 'where': uid, 'text': quote} for uid, quote in quotes.items()}
    raw = {uid: {'disposition': 'operative', 'reason': '真实原文', 'clauses': [
        {'quote': quote, 'meaning': quote, 'level': 'primary', 'operation': 'funding', 'kind': 'policy'},
    ]} for uid, quote in quotes.items()}
    _, obligations, _ = canonicalize_reviewed_rule_proposals(Catalog([]), units, deepcopy(raw))
    # A persisted pre-fix route is the observed real repair input.
    for item in obligations.values():
        item.update(phase='hold_policy', level='primary', operation='funding')
    state = {'identity': 'actual-source', 'specs': {}, 'receipts': {}}
    calls = []

    def request(name, data, prompt, validate, **kwargs):
        calls.append(name)
        response = {'assignments': {rid: {'effect': 'recipient', 'reason': '真实个人奖惩原文'} for rid in obligations}}
        validate(response)
        assert response['assignments']['U1:1']['operation'] == 'assignment'
        assert response['assignments']['U2:1']['operation'] == 'adjustment'
        state['specs'][name] = response
        state['receipts'][name] = {'status': 'PASS', 'reviewer': 'test-independent', 'output': fingerprint(response)}
        return response

    compiler = AdaptiveCompiler(Catalog([]), '2027-01', request, lambda *a: None, state)
    compiler._rule_ownership_context = (units, raw, obligations, 'answers')
    failure = ProgramError('真实资金图外人员奖惩', owner='hold_policy', kind='coverage', details={'missing': list(obligations)})
    moved = compiler.repair_rule_ownership(failure)
    assert {rid: m['new_phase'] for rid, m in moved.items()} == {rid: 'roster' for rid in obligations}
    assert len(calls) == 1


def test_pure_named_output_cannot_be_discarded_and_combined_person_award_keeps_exemption():
    from bonus_agent.adaptive_rules import explicit_person_award_action, route_clause
    source = {'text': '输出Excel-可分配提成金额 | 项目可分配提成金额', 'file': 'policy.xlsx', 'where': 'Sheet1!5'}
    proposal = {'units': {'X': {'disposition': 'context', 'reason': '模型遗漏了输出字段', 'clauses': []}}}
    preflight_rule_candidate({'X': source}, proposal)
    assert proposal['units']['X']['clauses'][0]['phase'] == 'export'
    assert proposal['units']['X']['clauses'][0]['quote'] == source['text']
    q = '若中间有业务员更换，非新人责任，不做以上处罚；若新人追回账款，按照追回奖金的提成，以一定比例奖励给新人，具体比例由财务决策。'
    proof = explicit_person_award_action(q)
    assert proof and proof['preserved_exemptions'] and proof['operation']=='assignment'
    c = {'quote': q, 'meaning': q, 'kind': 'policy', 'level': 'primary', 'operation': 'funding'}
    route_clause(c, {'text': q, 'primary_grain': 'direct_recipient_primary'}, None)
    assert c['phase'] != 'roster'  # Independent direct-employee funding remains primary.


def test_ambiguous_or_additional_money_actions_are_not_proved_as_report_or_person_only():
    from bonus_agent.adaptive_rules import explicit_named_report_output, explicit_person_award_action

    for quote in (
        '输出Excel-可分配金额 | 项目金额*50%',
        '输出Excel-可分配金额 | 按项目净额计算奖金',
        '输出Excel-可分配金额 | 项目金额；另扣服务费',
        '计算可分配金额 | 项目可分配金额',
    ):
        assert not explicit_named_report_output(quote, {'text': quote})
    data = '输出Excel-可分配金额 | 项目可分配金额'
    assert not explicit_named_report_output(data, {'text': data+'；另扣手续费10元'})
    assert not explicit_named_report_output(data, {'text': data, 'authority': {'owner': 'hold_policy'}})
    for quote in (
        '若最终造成坏账，扣减项目奖金',
        '若新人追回账款，冻结原项目奖金',
        '若新人追回款项，先扣减项目总额，再奖励给新人',
        '若最终造成坏账，扣减业务员个人奖金；另扣项目服务费',
        '若发生违规，扣除项目总额，员工负责',
    ):
        assert not explicit_person_award_action(quote)
