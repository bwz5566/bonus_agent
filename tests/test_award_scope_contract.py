"""An independent award scope is a complete, versioned original-source proof."""
from copy import deepcopy

import pytest
from docx import Document

from bonus_agent.adaptive_audit import VERSION as DEEP
from bonus_agent.adaptive_rules import rule_units
from bonus_agent.award_scope import (VERSION, apply_scope, group_manifest,
                                     restore_catalog, validate_decisions, compile_scope)
from bonus_agent.commission_sources import Catalog, ChainError
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def source(tmp_path):
    doc = Document(); wrapper = doc.add_table(rows=1, cols=1).cell(0, 0)
    wrapper.paragraphs[0].text = '甲奖适用于已经批准的员工。'
    wrapper.add_paragraph('乙奖另按下表核定，不与甲奖共享奖金池。')
    wrapper.add_paragraph('乙奖：每名员工独立计算，整批合计在个人金额确定后求和。')
    wrapper.add_paragraph('乙奖：本制度不设奖金池、不跨员工分配。')
    wrapper.add_paragraph('乙奖：最终应得即本次税前应发。')
    t = wrapper.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = '乙奖等级', '乙奖金额'
    t.cell(1, 0).text, t.cell(1, 1).text = '优', '8439'
    p = tmp_path / 'combined.docx'; doc.save(p)
    c = Catalog([p]); inventory = {'sheets': {}, 'unreadable': {}}
    units = rule_units(c, inventory); groups = group_manifest(c, units)
    decisions = {}
    for gid, g in groups.items():
        quote = next(iter(g['members'].values()))
        other = bool(g.get('table')) or quote.startswith('乙奖')
        decisions[gid] = {'relation': 'other' if other else 'target', 'award': '乙奖' if other else '甲奖',
                          'quote': quote, 'reason': '实际独立乙奖，不适用甲奖' if other else '甲奖资格原文'}
    # Simulate the real independent-review protocol, not a production review.
    receipt = {'status': 'PASS', 'reviewer': 'fixture-pro', 'output': fingerprint({'groups': decisions}),
               'semantic_review': {'semantic_review_policy': DEEP, 'thinking': True, 'reasoning_effort': 'high',
                                   'decision': 'PASS', 'response_digest': 'fixture', 'simulated': True}}
    scope = {'version': VERSION, 'target': '甲奖', 'source_digest': fingerprint(groups), 'groups': decisions,
             'locations': {k: {'file': g['file'], 'where': g['where'], 'units': list(g['members'])} for k, g in groups.items()},
             'reviews': [{'groups': list(groups), 'source_digest': fingerprint(groups), 'receipt': receipt}]}
    return c, inventory, units, groups, scope


def test_scope_removes_parameter_source_and_duplicate_rendering(tmp_path):
    cat, inventory, units, groups, scope = source(tmp_path)
    tid = next(k for k, g in groups.items() if g.get('table'))
    assert any(uid.startswith('R') for uid in groups[tid]['members'])
    assert any(uid.startswith(tid + 'R') for uid in groups[tid]['members'])
    active = apply_scope(cat, units, scope)
    assert all('8439' not in u['text'] for u in active.values())
    with pytest.raises(ChainError):cat.table(tid)
    assert all('8439' not in u['text'] for u in rule_units(cat, inventory).values())
    restore_catalog(cat)
    full = rule_units(cat, inventory)
    assert fingerprint(group_manifest(cat, full)) == scope['source_digest']
    assert cat.table(tid).cell(2, 2) == '8439'
    assert set(apply_scope(cat, full, scope)) == set(active)


def test_excluded_direct_person_award_cannot_change_selected_award_grain(tmp_path):
    cat, inventory, units, _, scope = source(tmp_path)
    assert any(u.get('primary_grain') for u in units.values()), 'the unrestricted policy actually contains a direct-person definition'
    active = apply_scope(cat, units, scope)
    assert all(not u.get('primary_grain') and not u.get('direct_handoff_quote') for u in active.values())
    assert all(not u.get('primary_grain') for u in rule_units(cat, inventory).values())


@pytest.mark.parametrize('damage',['omit_group','fake_quote','shallow_review','version_changed','location_changed','review_missing','target_changed'])
def test_incomplete_or_stale_scope_cannot_be_used(tmp_path, damage):
    cat, _, units, groups, scope = source(tmp_path); gid = next(iter(groups))
    if damage == 'omit_group':scope['groups'].pop(gid)
    elif damage == 'fake_quote':scope['groups'][gid]['quote'] = '不存在的条款'
    elif damage == 'shallow_review':scope['reviews'][0]['receipt']['semantic_review']['thinking'] = False
    elif damage == 'version_changed':units[gid]['text'] += '规则已修订'
    elif damage == 'location_changed':scope['locations'][gid]['where'] = '虚构位置'
    elif damage == 'review_missing':scope['reviews'] = []
    elif damage == 'target_changed':scope['target'] = '另一个奖项'
    with pytest.raises(ProgramError):apply_scope(cat, units, scope)
    assert not hasattr(cat, '_award_scope_allowed')


def test_actual_authority_and_spreadsheet_rules_cannot_be_excluded():
    groups = {'U': {'file': 'rules', 'where': '1', 'members': {'U': '正式财务规则'}}}
    proposal = {'groups': {'U': {'relation': 'other', 'award': '乙', 'quote': '正式财务规则', 'reason': '其他奖'}}}
    for field in ('authority', 'spreadsheet'):
        g = deepcopy(groups); g['U'][field] = True
        with pytest.raises(ProgramError):validate_decisions(g, '甲', proposal)


def test_unknown_selected_award_is_a_specific_finance_question(tmp_path):
    from types import SimpleNamespace
    cat, _, units, _, _ = source(tmp_path)
    state={'receipts':{}}
    def ask(task, owner, packet, prompt, validate):
        result={'groups':{gid:{'relation':'other','award':'已识别的甲乙奖励','quote':next(iter(g['members'].values())),
                               'reason':'原件规定了不同的奖励对象'} for gid,g in packet['groups'].items()}}
        validate(result);state['receipts'][task]={'status':'PASS'};return result
    compiler=SimpleNamespace(catalog=cat,period='2027-01',state=state,ask=ask,event=lambda *a:None)
    with pytest.raises(ChainError) as caught:compile_scope(compiler,units,'材料没有的奖项')
    assert caught.value.finance and '材料没有的奖项' in str(caught.value) and caught.value.examples


def test_new_other_scope_never_injects_saved_shared_scene_rules(tmp_path):
    from bonus_agent.scenarios import Registry, ScenarioError
    from bonus_agent.scenarios.context import prepare_author_case
    reg = Registry(home=tmp_path/'scenes')
    with pytest.raises(ScenarioError, match='明确'):
        prepare_author_case(reg, 'other_bonus', [], tmp_path/'new', require_award=True)
    sc = prepare_author_case(reg, 'other_bonus', [], tmp_path/'new', award_target='任意独立奖项', use_memory=True)
    assert not sc.files and not sc.use_memory and not sc.memory_store and not sc.rule_store
    assert sc.award_target == '任意独立奖项' and sc.award_scheme != '提成奖'
    with pytest.raises(ScenarioError):prepare_author_case(reg, 'sales_commission', [], tmp_path/'new', award_target='其他奖')


def test_old_office_format_requires_real_conversion(tmp_path):
    from bonus_agent.auto import collect_files
    from bonus_agent.web import safe_name
    p = tmp_path/'rule.doc'; p.write_bytes(b'old office fixture')
    with pytest.raises(ValueError, match='另存为'):collect_files([p], strict_formats=True)
    with pytest.raises(ValueError, match='另存为'):safe_name(p.name)
