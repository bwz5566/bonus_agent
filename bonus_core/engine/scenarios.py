"""Small, side-effect free what-if operations. Never grant a settlement receipt."""

import re
from fractions import Fraction

from bonus_core.engine.amounts import rounded_total


def number(text):
    if not isinstance(text, str) or not re.fullmatch(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,20})?", text):
        raise ValueError("请提供十进制数字文本，金额不带百分号或单位。")
    return Fraction(text)


def precision(digits):
    if type(digits) is not int or not 0 <= digits <= 12:
        raise ValueError("请明确 0 到 12 位小数的试算精度。")
    return digits


def reconcile(values, expected, digits, line_digits=None):
    if not 1 <= len(values) <= 10000:
        raise ValueError("请为本次试算提供 1 到 10000 条明细。")
    digits = precision(digits)
    if line_digits is not None:
        precision(line_digits)
    actual = rounded_total(map(number, values), digits=digits, line_digits=line_digits)
    target = rounded_total([number(expected)], digits=digits)
    delta = rounded_total([actual, -Fraction(target)], digits=digits)
    return dict(
        trial=True,
        amount=str(actual),
        expected=str(target),
        difference=str(delta),
        matches=actual == target,
        digits=digits,
        line_digits=line_digits,
    )


def simulate(amount, rates, digits):
    base = number(amount)
    if not 1 <= len(rates) <= 50:
        raise ValueError("请指定 1 到 50 个待比较的比例。")
    rows = {}
    for name, rate in rates.items():
        if not name.strip() or len(name) > 100 or not rate.endswith("%"):
            raise ValueError("请明确每种方案的名称和百分比，例如 25%。")
        total = rounded_total([base * number(rate[:-1]) / 100], digits=precision(digits))
        rows[name] = dict(rate=rate, amount=str(total))
    return dict(trial=True, base=amount, scenarios=rows, digits=digits)
