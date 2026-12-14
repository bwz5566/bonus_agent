from copy import deepcopy

import pytest
from hypothesis import given, strategies as st

from bonus_agent import award_scope as scope
from bonus_core.engine.adaptive import ProgramError


def packet():
    return {'T3': {'file': '制度.docx', 'where': '表3', 'table': 'T3',
                   'members': {'T3R1': '级别 | 金额', 'T3R2': '甲 | 8', 'T3R3': '乙 | 3'},
                   'adjacent_context': [{'group': 'R9', 'where': '段落9', 'context_only': '另一个奖励'}]}}


def decision(**evidence):
    return {'groups': {'T3': dict(relation='target', award='奖金', reason='表内金额适用于该奖', **evidence)}}


def test_bind_local_member_before_review_without_exposing_adjacent_id():
    groups = packet()
    public = scope.scope_request_groups(groups)
    assert 'group' not in public['T3']['adjacent_context'][0]
    assert public['T3']['adjacent_context'][0]['context_only'] == '另一个奖励'
    result = decision(quote_unit='T3R2')
    scope.prepare_decisions(groups, '奖金', result)
    assert result == decision(quote='甲 | 8')
    assert groups == packet()
    assert scope.validate_decisions(groups, '奖金', result) == result
    with pytest.raises(ProgramError):
        scope.validate_decisions(groups, '奖金', decision(quote_unit='T3R2'))


@pytest.mark.parametrize('bad', [dict(quote_unit='R9'), dict(quote_unit=[]),
    dict(quote_unit=['T3R1','T3R3']), dict(quote_unit='T3R1,R9'),
    dict(quote_unit='T3R2,T3R1'), dict(quote_unit='T3R1,T3R1'), dict(quote_unit='T3R1,'),
    dict(quote_unit='T3R2', quote='甲 | 800'), dict(quote='级别 | 金额\n乙 | 3'),
    dict(quote='甲 | 8\n另一个奖励'), dict(quote='甲 | 8\n乙 | 30'), dict(quote='乙 | 3\n甲 | 8')])
def test_no_guessing_unsupported_evidence(bad):
    result = decision(**bad)
    before = deepcopy(result)
    with pytest.raises(ProgramError):
        scope.prepare_decisions(packet(), '奖金', result)
    assert result == before


@pytest.mark.parametrize('units', ['T3R1,T3R2,T3R3', 'T3R1， T3R2，T3R3', ['T3R1','T3R2','T3R3']])
def test_real_contiguous_member_references_are_materialized_before_review(units):
    groups = packet()
    result = decision(quote_unit=units)
    scope.prepare_decisions(groups,'奖金',result)
    assert result == decision(quote='级别 | 金额\n甲 | 8\n乙 | 3')
    assert scope.validate_decisions(groups,'奖金',result)
    del groups['T3']['table']
    with pytest.raises(ProgramError):
        scope.prepare_decisions(groups,'奖金',decision(quote_unit=units))


@given(st.lists(st.text(alphabet='月份级别金额01234 |', min_size=2, max_size=12)
                .filter(lambda x: x == x.strip()), min_size=2, max_size=9))
def test_whole_consecutive_rows_are_replayable_and_idempotent(rows):
    groups = packet()
    groups['T3']['members'] = {f'L{i}': row for i, row in enumerate(rows)}
    result = decision(quote='\n'.join(rows))
    scope.prepare_decisions(groups, '奖金', result)
    frozen = deepcopy(result)
    scope.prepare_decisions(groups, '奖金', result)
    assert frozen == result
    assert scope.validate_decisions(groups, '奖金', frozen) == frozen
    with pytest.raises(ProgramError):
        scope.prepare_decisions(groups, '奖金', decision(quote='\n'.join(rows) + '伪造'))


def test_a_bad_group_does_not_partially_update_the_draft():
    groups = packet()
    groups['T4'] = dict(file='制度.docx', where='表4', members={'T4R1': '第二项'})
    result = decision(quote_unit='T3R2')
    result['groups']['T4'] = decision(quote_unit='T3R1')['groups']['T3']
    before = deepcopy(result)
    with pytest.raises(ProgramError) as caught:
        scope.prepare_decisions(groups, '奖金', result)
    assert '表4' in str(caught.value)
    assert caught.value.details['example'] == {'quote_unit':'T4R1'}
    assert before == result


def test_exact_adjacent_echo_never_chooses_out_of_packet_policy():
    groups = packet()
    result = decision(quote_unit='T3R2')
    result['groups']['R9'] = dict(relation='shared', award='其他', reason='说明', quote='另一个奖励')
    invalid = deepcopy(result)
    invalid['groups']['R9']['quote'] = '改过的奖励'
    with pytest.raises(ProgramError):
        scope.prepare_decisions(groups, '奖金', invalid)
    with pytest.raises(ProgramError):
        scope.prepare_decisions(groups, '奖金', {'groups': {'R9': result['groups']['R9']}})
    scope.prepare_decisions(groups, '奖金', result)
    assert result == decision(quote='甲 | 8')


def checklist(texts, file='确认.docx'):
    from types import SimpleNamespace
    units = {f'R{i}': dict(file=file, where=str(i), text=t) for i,t in enumerate(texts, 1)}
    cat = SimpleNamespace(tables={}, sheets={}, blocks=deepcopy(units))
    return scope.group_manifest(cat, units)


def test_checked_alternative_is_visible_across_packet_boundary_and_changes_with_source():
    groups = checklist(['请确认：', '☐ 每笔取整', '☑ 汇总取整'])
    assert groups['R2']['choice']['selected_text'] == '☑ 汇总取整'
    assert groups['R3']['choice']['checked']
    one = {'R2': groups['R2']}
    result = {'groups': {'R2': dict(relation='shared', award='奖金', quote_unit='R2', reason='处理规则')}}
    invalid = {'groups': {'R2': dict(relation='shared', award='奖金', quote='☐ 每笔取整', reason='处理规则')}}
    with pytest.raises(ProgramError, match='未勾选'):
        scope.validate_decisions(one, '奖金', invalid)
    scope.prepare_decisions(one, '奖金', result)
    assert result['groups']['R2']['relation'] == 'context'
    assert '☑ 汇总取整' in result['groups']['R2']['reason']
    assert scope.validate_decisions(one, '奖金', result)
    swapped = checklist(['请确认：', '☑ 每笔取整', '☐ 汇总取整'])
    with pytest.raises(ProgramError, match='已勾选'):
        scope.validate_decisions({'R2':swapped['R2']}, '奖金', {'groups': {'R2':dict(result['groups']['R2'], quote='☑ 每笔取整')}})


@pytest.mark.parametrize('texts', [
    ['未完成事项', '☐ 补材料', '☑ 已审批'],
    ['请确认：', '☐ 甲', '☐ 乙'], ['请确认：', '☑ 甲', '☑ 乙'],
    ['请确认：', '☑ 甲', '标题', '☐ 乙'], ['请确认：', '☑ 甲 ☐ 乙', '☐ 丙'],
])
def test_no_interpretation_of_ambiguous_or_disjoint_choices(texts):
    assert not any('choice' in g for g in checklist(texts).values())


def test_review_limits_separate_dense_decisions_without_losing_groups():
    groups = checklist(['请确认：', '☐ 每笔取整', '☑ 汇总取整'] * 10)
    packets = list(scope.scope_work_packets(groups))
    assert all(not large and len(packet) <= 8 for packet, large in packets)
    assert [k for packet, _ in packets for k in packet] == list(groups)
    assert all('adjacent_context' not in scope.scope_request_groups(groups)[k] for k in groups)
    prose = checklist(['正文'] * 20)
    assert len(list(scope.scope_work_packets(prose))) == 1


def test_blank_prompt_is_context_but_actual_written_correction_remains():
    texts = ['请确认：', '其他评级口径：在此填写（如无可留空）', '其他字段／调整：在此填写',
             '其他评级口径：按合同签订日', '其他上限：在此填写，未填时按300元',
             '请确认：新项目单价为5元', '奖金上限5000元：在此填写']
    groups = checklist(texts)
    result = {'groups':{k:dict(relation='shared', award='奖金', reason='判断', quote_unit=k) for k in groups}}
    scope.prepare_decisions(groups, '奖金', result)
    assert [v['relation'] for v in result['groups'].values()] == ['context']*3 + ['shared']*4
    assert scope.validate_decisions(groups,'奖金',result)


def test_choice_set_stays_together_at_a_review_boundary():
    groups = checklist(['普通文字']*6 + ['请确认：','☑ 按单','☐ 按人','☐ 按区域'])
    packets = list(scope.scope_work_packets(groups))
    part = next(p for p,_ in packets if 'R8' in p)
    assert set(part) >= {'R8','R9','R10'}
    assert [k for p,_ in packets for k in p] == list(groups)
    assert 'selected_text' not in scope.scope_request_groups(part)['R9']['choice']
