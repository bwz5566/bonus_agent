"""Rounding order belongs to a calculation, never to a department name."""
from decimal import Decimal, localcontext
from fractions import Fraction
from types import SimpleNamespace

import pytest

from bonus_core.engine.amounts import rounded_total, verify_amounts
from bonus_agent.source_quality import review_program, SourceDecisionRequired, KEEP


@pytest.mark.parametrize('sign', [1, -1])
def test_order_is_explicit_and_never_uses_float_rounding(sign):
    amounts = [Fraction(sign, 600)] * 3
    assert rounded_total(amounts, digits=2) == Decimal(sign) / 100
    assert rounded_total(amounts, digits=2, line_digits=2) == 0
    assert rounded_total(['0.005', '0.005'], digits=2) == Decimal('0.01')
    assert rounded_total(['0.005', '0.005'], digits=2, line_digits=2) == Decimal('0.02')
    with localcontext() as ctx:
        ctx.prec = 3
        assert rounded_total(['999999.995', '-0.01'], digits=2) == Decimal('999999.99')


def test_precision_and_wrong_values():
    assert verify_amounts(['-.0005', '1'], '1.000', digits=3) == Decimal('1.000')
    assert rounded_total([], digits=0) == 0
    with pytest.raises(ValueError, match='1.02.*1.01'):
        verify_amounts(['1.02'], '1.01', digits=2)
    with pytest.raises(ValueError):
        rounded_total([True], digits=2)


def test_projected_source_decision_is_rechecked_on_replay():
    catalog = SimpleNamespace(sheets={}, quality_scope='abc', quality_questions=[])
    rows = [SimpleNamespace(source=f'Data!B{n}', values={'a': 2, 'ROW': n}) for n in [3,4]]
    program = SimpleNamespace(_population_rows=rows)
    basis = {'projects':{'x':{'alloc':4}}, 'pool':4, 'totals':{'pay':4}}
    state = {'question_scope':'abc', 'questions':[]}
    with pytest.raises(SourceDecisionRequired) as pending:
        review_program(catalog,program,basis,state)
    question = pending.value.question
    assert question['options']==[KEEP]
    state['questions'].append(dict(question,answer=KEEP))
    proof = review_program(catalog,program,basis,state)
    with pytest.raises(ValueError,match='答复缺失'):
        review_program(catalog,program,basis,saved=proof)
    catalog.quality_questions = state['questions']
    assert proof == review_program(catalog,program,basis,saved=proof)


def test_exact_rational_half_cent_in_the_award_flow():
    from tests.test_award_plan_properties import material, plan
    from bonus_core.engine.award_plan import build, calculate
    from bonus_agent.source_quality import _money
    data = material([('原值','分母'),(1,600),(1,600),(1,600)],
                    {'A':['原值','number'],'B':['分母','number']})
    spec = plan('S1.A / S1.B')
    p = build(data,spec,'202702',{'R1'})
    basis = calculate(p,spec)
    assert _money((p,basis)) == (Decimal('0.01'),2)
    next(iter(basis['projects'].values()))['alloc'] += Decimal(1)
    with pytest.raises(ValueError, match='原公式'):
        _money((p,basis))


def test_missing_reference_points_to_real_file_row_and_keys():
    from tests.test_award_plan_properties import plan
    from bonus_core.engine.award_plan import build, calculate
    from bonus_agent.award_sources import bind
    from bonus_agent.commission_sources import Sheet
    data=bind(SimpleNamespace(sheets={
        'S1':Sheet('S1','订单.xlsx','销售',[('客户',),('甲',)]),
        'S2':Sheet('S2','奖励档.xlsx','标准',[('类别','适用率'),('乙',7)])},tables={}),{
            'S1':dict(header=1,columns={'A':['客户','text']}),
            'S2':dict(header=1,columns={'A':['类别','text'],'B':['适用率','number']})})
    spec=plan('get(S2.B, A=S1.A)')
    with pytest.raises(ValueError) as lookup:
        calculate(build(data,spec,'202702',{'R1'}),spec)
    msg=str(lookup.value)
    assert all(x in msg for x in ['订单.xlsx/销售!2','奖励档.xlsx/标准','类别=甲']), msg
