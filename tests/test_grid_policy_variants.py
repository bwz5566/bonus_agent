from decimal import Decimal
from types import SimpleNamespace

import pytest

from bonus_agent import commission_grid as grid, commission_grid_review as review
from bonus_core.engine.commission import tier_amount, tier_check


def material(*lines):
    return SimpleNamespace(blocks={f'R{i}':dict(file='本期办法.md',where=str(i),text=line)
                                   for i,line in enumerate(lines,1)})


def test_current_evidence_controls_whole_vs_progressive_and_negative():
    original = material('阶梯提成 | 按区域对应超额累进阶梯比例计算',
                        '计算基数为负数时，按阶梯照算（得出负的提成），不记为 0。')
    changed = material('阶梯提成 | 按区域对应全额阶梯比例计算', '计算基数为负数时，提成按0计算。', '等于下界归本档')
    steps = [(Decimal(0),Decimal('0.1'),True),(Decimal(100),Decimal('0.2'),True)]
    for cat,method,negative,expected in [(original,'progressive','signed',[10,12,-1]),(changed,'whole','zero',[20,22,0])]:
        evidence = grid.tier_evidence(cat,dict(method=method,negative=negative))
        assert evidence['tier']['id']=='R1' and evidence['negative']['id']=='R2'
        for amount, value in zip([100,110,-10], expected):
            assert tier_amount(Decimal(amount),steps,method,negative)==value
            assert tier_check(Decimal(amount),steps,method,negative)==value
    with pytest.raises(grid.Unsupported):
        grid.tier_evidence(changed,dict(method='progressive',negative='signed'))


@pytest.mark.parametrize('extra', [
    '按超额累进阶梯计算', '等于上界归本档', '计算基数为负数时，按阶梯照算。'])
def test_contradictory_financial_terms_cannot_be_bound_by_first_match(extra):
    cat = material('阶梯提成按全额阶梯计算', '计算基数为负数时，提成记为0。', '等于下界归本档', extra)
    with pytest.raises(grid.SourceOutsideGrid,match='本期办法.md'):
        grid.tier_evidence(cat,dict(method='whole',negative='zero'))


def test_no_assumed_boundary_for_whole_amount_or_negated_zero():
    cat = material('阶梯提成按全额阶梯计算','计算基数为负数时，提成按0计算。')
    with pytest.raises(grid.SourceOutsideGrid,match='端点'):
        grid.tier_evidence(cat,dict(method='whole',negative='zero'))
    cat = material('阶梯提成按超额累进阶梯计算','计算基数为负数时，提成不按0计算。')
    with pytest.raises(grid.SourceOutsideGrid):
        grid.tier_evidence(cat,dict(method='progressive',negative='zero'))


def test_an_unsupported_source_is_rerouted_without_coaching_model_into_old_answer():
    calls = []
    def ask(*args, **kwargs):
        calls.append(1)
        return dict(method='whole',negative='zero')
    state=dict(identity='demo',business_scope={},receipts={},events=[])
    compiler=review.GridCompiler(None,'202701',state,({}, {}, [], {}, {}),ask,
        SimpleNamespace(name='flash'),SimpleNamespace(name='pro'),lambda *a:None,lambda *a:pytest.fail())
    with pytest.raises(grid.Unsupported):
        compiler.build('project_policy',({},'仅限本批'),lambda d:grid.rule(material('全新表述'), '缺少的声明'))
    assert len(calls)==1 and not state['receipts']
