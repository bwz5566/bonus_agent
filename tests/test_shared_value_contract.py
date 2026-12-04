"""Public value semantics must not depend on the award or consuming stage."""
from decimal import Decimal as D
from fractions import Fraction

from hypothesis import given, settings, strategies as st
import pytest

from bonus_agent.adaptive_sources import convert_value
from bonus_core.engine.adaptive import ProgramError
from bonus_core.engine.intervals import parse_interval
from bonus_core.dsl.models import to_decimal
from bonus_core.dsl.models import FieldDef
from bonus_core.data.table import convert, to_date


@pytest.mark.parametrize('value,kind,unit', [
    ('25%%', 'ratio', 'percent'), ('20‰%', 'ratio', 'raw'),
    ('2万%', 'ratio', 'raw'), ('3亿元万', 'money', 'raw'),
    ('1,2', 'money', 'raw'), ('1,23,456', 'number', 'raw'),
])
def test_malformed_or_double_unit_is_not_a_valid_business_number(value, kind, unit):
    with pytest.raises(ProgramError):
        convert_value(value, {'kind': kind, 'unit': unit, 'nullable': False})


@settings(max_examples=80, deadline=None)
@given(st.integers(min_value=-10**9, max_value=10**9),
       st.sampled_from([('percent', '%', 100), ('permille', '‰', 1000)]),
       st.sampled_from(['raw', 'percent', 'permille']))
def test_one_explicit_ratio_unit_wins_over_default(n, u, default):
    unit, suffix, denominator = u
    raw = str(n) + suffix
    expected = Fraction(n, denominator)
    actual = convert_value(raw, {'kind': 'ratio', 'unit': default, 'nullable': False})
    implicit = convert_value(n, {'kind': 'ratio', 'unit': unit, 'nullable': False})
    assert Fraction(actual) == Fraction(implicit) == Fraction(to_decimal(raw)) == expected
    assert Fraction(parse_interval(f'>={raw}', percent=True).lower) == expected
    assert convert_value(n, {'kind': 'money', 'unit': 'raw', 'nullable': False}) == D(n)


@settings(max_examples=60, deadline=None)
@given(st.integers(min_value=-10**8, max_value=10**8),
       st.sampled_from([('wan', '万元', 10**4), ('yi', '亿元', 10**8)]))
def test_money_scaling_is_independent_of_declared_default(n, u):
    unit, suffix, factor = u
    expected = n * factor
    assert convert_value(f'{n:,}{suffix}', {'kind': 'money', 'unit': 'raw', 'nullable': False}) == expected
    assert convert_value(n, {'kind': 'money', 'unit': unit, 'nullable': False}) == expected
    assert convert_value(f'{n}{suffix}', {'kind': 'money', 'unit': unit, 'nullable': False}) == expected
    assert parse_interval(f'>={n}{suffix}').lower == expected
    with pytest.raises(ProgramError):
        convert_value(f'{n}{suffix}', {'kind': 'ratio', 'unit': 'raw', 'nullable': False})


def test_published_template_and_new_source_share_explicit_unit_semantics():
    # The declared column default applies only to naked amounts.
    spec=FieldDef(type='money',unit='万元')
    assert convert(3,spec)==D(30000)
    assert convert('3元',spec)==D(3)
    assert convert('3万元',spec)==D(30000)
    assert convert('￥ 1,200 元',FieldDef(type='money'))==D(1200)
    with pytest.raises(ValueError):convert('25%%',FieldDef(type='ratio'))
    with pytest.raises(ValueError):to_decimal('1,2')
    with pytest.raises(ValueError):to_date(202609.5)
