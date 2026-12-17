"""Deterministic, signed amount aggregation, with no file or model dependencies."""
from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from typing import Iterable

Value = Decimal | Fraction | int | str


def _value(number: Value) -> Fraction:
    if isinstance(number, bool):
        raise ValueError('不能用真假值代替金额。')
    return number if isinstance(number, Fraction) else Fraction(str(number))


def _units(value: Fraction, digits: int) -> int:
    """Nearest integer in the requested unit. Halfway rounds away from zero."""
    if type(digits) is not int or digits < 0:
        raise ValueError('请明确金额保留的小数位数。')
    count = int(abs(value) * 10**digits + Fraction(1, 2))
    return -count if value < 0 else count


def rounded_total(values: Iterable[Value], *, digits: int, line_digits: int | None = None) -> Decimal:
    """Aggregate at full precision unless the policy also rounds each input.

    Call once per authorized group, e.g. all projects for one employee. No
    default scale, currency conversion, absolute values or residual allocation.
    """
    amount = Fraction(0)
    for item in values:
        value = _value(item)
        if line_digits is not None:
            value = Fraction(_units(value, line_digits), 10**line_digits)
        amount += value
    # Tuple or string construction avoids the ambient Decimal precision limit.
    return Decimal(f'{_units(amount, digits)}e-{digits}')


def verify_amounts(objects: Iterable[Value], expected: Value, *, digits: int) -> Decimal:
    actual = rounded_total(objects, digits=digits)
    target = rounded_total([expected], digits=digits)
    if actual != target:
        raise ValueError(f'逐笔金额汇总为 {actual}，本版可分配金额为 {target}，两者不一致，请核对明细和舍入规则。')
    return actual
