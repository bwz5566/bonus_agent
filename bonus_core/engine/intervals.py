"""Read and validate literal interval bounds before compiling lower-bound tables.

The amount engine uses efficient lower-bound lookup. It must not infer that a
gap in a source table is covered by the preceding rate, or silently discard an
upper bound. This adapter retains both endpoints, including the source units.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal as D
from bonus_core.data.numeric import UNIT_SUFFIX, RATIO_UNITS, scale_decimal


@dataclass(frozen=True)
class Interval:
    label: str
    lower: D | None
    upper: D | None
    include_lower: bool | None = None
    include_upper: bool | None = None
    symbol: str | None = None


_NUM = r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:%|‰|万元|亿元|万|亿|元)?'
_SYMBOL = r'(?:[^\W\d]|_)\w*'
_CMP = r'(?:<=|>=|<|>)'
_REVERSE_CMP = {'<': '>', '<=': '>=', '>': '<', '>=': '<='}
_MARK = r'\((?:不?含)(?:' + _NUM + r')?\)'
_PART = re.compile(r'([+-]?(?:\d+(?:\.\d+)?|\.\d+))(%|‰|万元|亿元|万|亿|元)?\Z')


def _text(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value)).translate(
        str.maketrans({'萬':'万','億':'亿','於':'于','–':'-','—':'-','−':'-',
                       '～':'~','至':'~','到':'~','≤':'<=' ,'≥':'>='})))


def _parts(text):
    m = _PART.fullmatch(text)
    if m is None:
        raise ValueError(f'区间端点不是单个带单位的有限数字：{text!r}')
    return D(m[1]), m[2]


def _value(text, percent, default_unit=None):
    n, unit = _parts(text)
    unit = unit or default_unit or ('%' if percent else '元')
    if unit not in UNIT_SUFFIX or (UNIT_SUFFIX[unit] in RATIO_UNITS) != percent:
        raise ValueError(f'区间端点 {text!r} 的单位与指标不一致')
    return scale_decimal(n, UNIT_SUFFIX[unit])


def _marker(mark, a, b, default_side, *, percent, unit):
    if not mark:
        return None, None
    text = mark[1:-1]
    included = not text.startswith('不含')
    numeric = text[2:] if not included else text[1:]
    if numeric:
        end = _value(numeric, percent, unit)
        if a == end and b != end:
            side = 'lower'
        elif b == end and a != end:
            side = 'upper'
        else:
            raise ValueError(f'端点标记 {mark} 与区间两端 {a}/{b} 不符')
    else:
        side = default_side
    return (included, None) if side == 'lower' else (None, included)


def _merge_flags(*flags):
    present = {x for x in flags if x is not None}
    if len(present) > 1:
        raise ValueError('同一区间端点同时标记包含与不包含')
    return next(iter(present), None)


def resolve_inclusions(intervals, proposed, *, default_shared=None, continuous_amount=False):
    """Resolve sorted physical interval flags from one source policy.

    Explicit adjacent marks win. A continuous progressive amount may use a
    stable convention only when the actual source is silent; a confirmed
    convention still matters to rate/category consumers.
    """
    rows=sorted(intervals,key=lambda x:(x.lower is not None,x.lower if x.lower is not None else D(0)))
    requested=list(proposed) if isinstance(proposed,list) and len(proposed)==len(rows) else [None]*len(rows)
    for i,row in enumerate(rows):
        flags=[x for x in (row.include_lower,not rows[i-1].include_upper if i and rows[i-1].include_upper is not None else None) if x is not None]
        if flags and any(x!=flags[0] for x in flags):
            raise ValueError('原始制度区间对同一端点给出了冲突的明确归属')
        if flags:requested[i]=flags[0]
        elif i and default_shared is not None:requested[i]=default_shared
        elif continuous_amount:requested[i]=True
    if any(type(x) is not bool for x in requested):
        raise ValueError('原文未确定的整档端点必须由实际制度或财务确认决定')
    return requested


def parse_interval(label, *, percent=False, unit=None) -> Interval:
    """Parse ranges, comparison prefixes, suffixes, and explicit inclusion.

    An unmarked “以下/以上” or dash does not decide a shared endpoint. The
    surrounding evidence/confirmation must supply its ownership. A qualifier
    such as ``<25%(含)`` expressly includes the stated upper endpoint.
    """
    text = _text(label)
    bracket = re.fullmatch(r'([\[(])(' + _NUM + r'),(' + _NUM + r')([\])])', text)
    if bracket:
        a, b = bracket[2], bracket[3]
        av = _value(a, percent, _parts(b)[1] or unit)
        bv = _value(b, percent, _parts(a)[1] or unit)
        return Interval(str(label), av, bv, bracket[1]=='[', bracket[4]==']')
    text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', text)
    # Actual source tables also express intervals around a named axis, e.g.
    # 85 <= Q < 95, Q >= 95, or 95 > Q >= 85. Preserve the literal symbol
    # and the explicit endpoint flags, rather than removing arbitrary text or
    # guessing inclusivity. A compound expression is not a single axis.
    chain = re.fullmatch(r'(' + _NUM + r')(' + _CMP + r')(' + _SYMBOL + r')(' + _CMP + r')(' + _NUM + r')', text)
    if chain:
        a, left, symbol, right, b = chain.groups()
        first, second = _REVERSE_CMP[left], right
        if first[0] == second[0]:
            raise ValueError(f'区间 {label!r} 没有分别约束同一指标的下界与上界')
        av, bv = _value(a, percent, _parts(b)[1] or unit), _value(b, percent, _parts(a)[1] or unit)
        lo, hi, il, iu = (av,bv,'=' in first,'=' in second) if first[0]=='>' else (bv,av,'=' in second,'=' in first)
        if lo >= hi:
            raise ValueError(f'区间 {label!r} 的上界必须大于下界 {lo}')
        return Interval(str(label),lo,hi,il,iu,symbol)
    right_bound = re.fullmatch(r'(' + _SYMBOL + r')(' + _CMP + r')(' + _NUM + r')',text)
    left_bound = re.fullmatch(r'(' + _NUM + r')(' + _CMP + r')(' + _SYMBOL + r')',text)
    if right_bound or left_bound:
        if right_bound:
            symbol, op, raw = right_bound.groups()
        else:
            raw, op, symbol = left_bound.groups();op = _REVERSE_CMP[op]
        end = _value(raw,percent,unit)
        return (Interval(str(label),None,end,None,'=' in op,symbol) if op[0]=='<'
                else Interval(str(label),end,None,'=' in op,None,symbol))
    band = re.fullmatch(r'(' + _NUM + r')(' + _MARK + r')?[-~](' + _NUM + r')(' + _MARK + r')?', text)
    if band:
        a, b = band[1], band[3]
        au, bu = _parts(a)[1], _parts(b)[1]
        lo, hi = _value(a, percent, bu or unit), _value(b, percent, au or unit)
        l1, h1 = _marker(band[2], lo, hi, 'lower', percent=percent, unit=au or bu or unit)
        l2, h2 = _marker(band[4], lo, hi, 'upper', percent=percent, unit=bu or au or unit)
        return Interval(str(label), lo, hi, _merge_flags(l1,l2), _merge_flags(h1,h2))
    prefix = re.fullmatch(r'(<=|>=|<|>|小于|低于|不足|不满|不超过|不高于|大于|超过|不低于|至少)(' + _NUM + r')(' + _MARK + r')?', text)
    suffix = re.fullmatch(r'(' + _NUM + r')(' + _MARK + r')?(以下|以内|以上|及以上|及以下|\+)(' + _MARK + r')?', text)
    if prefix:
        op, raw, mark = prefix.groups()
        is_upper = op in ('<=','<','小于','低于','不足','不满','不超过','不高于')
        inclusive = op in ('<=','>=','不超过','不高于','不低于','至少')
        end = _value(raw, percent, unit)
        lo, hi = (None, end) if is_upper else (end, None)
        l, h = _marker(mark, lo, hi, 'upper' if is_upper else 'lower', percent=percent, unit=_parts(raw)[1] or unit)
        return Interval(str(label), lo, hi, l if is_upper or l is not None else inclusive,
                        h if not is_upper or h is not None else inclusive)
    if suffix:
        raw, mark1, op, mark2 = suffix.groups()
        is_upper = op in ('以下','以内','及以下')
        end = _value(raw, percent, unit)
        lo, hi = (None, end) if is_upper else (end, None)
        l1, h1 = _marker(mark1, lo, hi, 'upper' if is_upper else 'lower', percent=percent, unit=_parts(raw)[1] or unit)
        l2, h2 = _marker(mark2, lo, hi, 'upper' if is_upper else 'lower', percent=percent, unit=_parts(raw)[1] or unit)
        flag = True if op.startswith('及') else None
        return Interval(str(label), lo, hi, _merge_flags(l1, l2, None if is_upper else flag),
                        _merge_flags(h1, h2, flag if is_upper else None))
    raise ValueError(f'无法确定原文区间的两个端点：{label!r}；请提供明确上下界或阈值表')


def ordered_intervals(intervals, includes, *, start=D(0), require_unbounded=True):
    """Validate a continuous schedule, including textual upper bounds.

    ``includes`` is the resolved lower-inclusivity list in ascending order.
    The first below-zero band is handled separately by the amount/rate policy.
    Returns the sorted source indices and their mathematical lower bounds.
    """
    symbols = {interval.symbol for interval in intervals if interval.symbol is not None}
    if len(symbols)>1:
        raise ValueError(f'同一阶梯表使用了不同区间指标 {sorted(symbols)}，不能拼成单一阶梯')
    order = sorted(range(len(intervals)), key=lambda i: (intervals[i].lower is not None,
                    intervals[i].lower if intervals[i].lower is not None else D(0)))
    if not order:
        raise ValueError('制度区间为空')
    if len(includes) != len(order) or any(type(i) is not bool for i in includes):
        raise ValueError(f'逐档端点归属数 {len(includes)} 与原文档数 {len(order)} 不符')
    rows = [intervals[i] for i in order]
    if rows[0].lower not in (None, start):
        raise ValueError(f'首档 {rows[0].label!r} 不覆盖计算起点 {start}')
    bounds = []
    for i, row in enumerate(rows):
        lower = start if row.lower is None else row.lower
        if row.upper is not None and row.upper <= lower:
            raise ValueError(f'{row.label!r} 的上界必须大于下界 {lower}')
        bounds.append(lower)
        if i == 0:
            if row.lower is not None and row.include_lower is not None and includes[i] != row.include_lower:
                raise ValueError(f'{row.label!r} 的首档下界包含标记冲突')
            continue
        prev = rows[i-1]
        if row.lower is None or prev.upper is None or prev.upper > lower:
            raise ValueError(f'档位重叠：{prev.label!r} 与 {row.label!r}')
        if prev.upper < lower:
            raise ValueError(f'档位缺口：{prev.label!r} 的上界 {prev.upper} 至 {row.label!r} 的下界 {lower}')
        if row.include_lower is not None and includes[i] != row.include_lower:
            raise ValueError(f'{row.label!r} 已明确下界是否包含，不能改写')
        if prev.include_upper is not None and includes[i] == prev.include_upper:
            raise ValueError(f'{prev.label!r} 已明确{"含上界" if prev.include_upper else "不含上界"}，与下档端点冲突')
    if require_unbounded and rows[-1].upper is not None:
        raise ValueError(f'末档 {rows[-1].label!r} 未覆盖 {rows[-1].upper} 以上；不能默认沿用末档')
    return order, bounds
