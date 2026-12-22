"""Single numeric/unit boundary shared by source, rule and interval readers.

Unit **selection** belongs to a source-backed contract (a field, table or
policy). Unit **scaling** belongs here. A literal may have one explicit
unit, which replaces, rather than multiplies, the declared default.
Canonical Decimal values downstream are not reinterpreted as source units.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from types import MappingProxyType
import re
import unicodedata


UNIT_SCALE = MappingProxyType({'raw': Decimal(1), 'percent': Decimal('.01'),
                               'permille': Decimal('.001'), 'wan': Decimal(10000),
                               'yi': Decimal(100000000)})
UNIT_SUFFIX = MappingProxyType({'万元': 'wan', '亿元': 'yi', '%': 'percent',
                                '‰': 'permille', '万': 'wan', '亿': 'yi', '元': 'raw'})
UNITS = frozenset(UNIT_SCALE)
RATIO_UNITS = frozenset(('percent', 'permille'))

_STATED_RATE = re.compile(r'(?<![\d.+\-−负])(?<!\d,)([0-9]{1,30}(?:\.[0-9]{1,30})?|\.[0-9]{1,30})\s*([%‰])(?![%‰])')


def normalized_field_unit(field: dict) -> str | None:
    """The unit applied by an award binding, independent of the cell's magnitude."""
    if field.get('unit'):
        return field['unit']
    if field.get('kind') in ('percent', 'percent_points'):
        return 'percent'
    return None


def states_rate(text: str, rate: Decimal, *, quote: str | None = None) -> bool:
    """Find an explicit rate in a cited span, using boundaries from the whole source."""
    return next(rate_spans(text, rate, quote=quote), None) is not None


def rate_spans(text: str, rate: Decimal, *, quote: str | None = None):
    """Identify physical occurrences so two fees cannot cite one figure twice."""
    if not isinstance(text, str) or (quote is not None and (not quote or quote not in text)):
        return
    text = unicodedata.normalize('NFKC', text)
    excerpt = unicodedata.normalize('NFKC', quote) if quote else None

    def covered(match):
        # A PDF/slide extraction can separate a sign or part of the number by
        # spaces. Check the original line before testing the reviewer's excerpt.
        pos = match.start()
        while pos and text[pos-1] in ' \t':
            pos -= 1
        if pos and text[pos-1] in '+-−负':
            return False
        if pos and (text[match.start()].isdigit() or text[match.start()] == '.'):
            if text[pos-1].isdigit() and pos != match.start() and (
                    pos == 1 or not text[pos-2].isalnum() or text[pos-2].isdigit()):
                return False
            if pos > 1 and text[pos-2].isdigit() and text[pos-1] in '.eE':
                return False
        if excerpt is None:
            return True
        start = max(0, match.end() - len(excerpt))
        return text.find(excerpt, start, match.start() + len(excerpt)) >= 0

    for match in _STATED_RATE.finditer(text):
        number, suffix = match.groups()
        if covered(match) and scale_decimal(Decimal(number), UNIT_SUFFIX[suffix]) == rate:
            yield match.span()
    word = {UNIT_SCALE['percent']: '百分之一', UNIT_SCALE['permille']: '千分之一'}.get(rate)
    if word:
        for match in re.finditer(r'(?<![负千百十万])' + word + r'(?![零一二三四五六七八九十百千万点])', text):
            if covered(match):
                yield match.span()

_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z')
_GROUPED = re.compile(r'[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?\Z')


@dataclass(frozen=True)
class NumericValue:
    """A raw observation and its one resolved numeric interpretation."""
    original: object
    kind: str
    declared_unit: str
    unit: str
    explicit_unit: bool
    value: Decimal


def finite_decimal(value) -> Decimal:
    """Read a scalar, without interpreting any unit suffix."""
    if isinstance(value, bool):
        raise ValueError('布尔值不能作为数字')
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, float)):
        result = Decimal(str(value))
    elif isinstance(value, str):
        text = unicodedata.normalize('NFKC', value).strip()
        if ',' in text:
            if not _GROUPED.fullmatch(text):
                raise ValueError(f'千分位分隔符位置无效：{value!r}')
            text = text.replace(',', '')
        if not _NUMBER.fullmatch(text):
            raise ValueError(f'无法转换为单一数字：{value!r}')
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f'无法转换为单一数字：{value!r}') from exc
    else:
        raise ValueError(f'无法转换为数字：{value!r}')
    if not result.is_finite():
        raise ValueError('规则参数必须是有限数字')
    return result


def scale_decimal(value: Decimal, unit: str, *, quotient_representation=False) -> Decimal:
    """Apply a *resolved* unit to a scalar once, without rounding its digits.

    Historical role tables serialized division results (e.g. 100/100 ->
    '1') instead of source-precision multiplication ('1.00'). That optional
    representation changes neither the mathematical factor nor unit policy.
    It preserves old frozen contract fingerprints across the migration.
    """
    if unit not in UNIT_SCALE:
        raise ValueError(f'未知数值单位 {unit!r}')
    n = finite_decimal(value)
    if unit == 'raw':
        return n
    factor = UNIT_SCALE[unit]
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(n.as_tuple().digits) + len(factor.as_tuple().digits) + 4)
        if quotient_representation and unit in RATIO_UNITS:
            # Decimal('1E+2') and Decimal(100) divide to the same value
            # but may differ in the historical serialized trailing zeros.
            return n / Decimal(int(Decimal(1) / factor))
        return n * factor


def normalize_number(value, *, kind='number', unit='raw', quotient_representation=False) -> NumericValue:
    """Resolve one explicit suffix or one declared unit and record both.

    Not a natural-language unit classifier: neither magnitude nor a target
    amount establishes the input unit. A caller must supply the actual
    approved default. A residual unit (``25%%``/``2万%``) is a bad scalar,
    not a second conversion. Money and ratio dimensions cannot be mixed.
    """
    if kind not in ('number', 'money', 'ratio') or unit not in UNITS:
        raise ValueError(f'未知字段类型或单位 {kind}/{unit}')
    raw, resolved, explicit = value, unit, False
    suffix = None
    if isinstance(value, str):
        raw = unicodedata.normalize('NFKC', value).translate(str.maketrans({'萬': '万', '億': '亿'})).strip()
        suffix = next((s for s in UNIT_SUFFIX if raw.endswith(s)), None)
        if suffix is not None:
            explicit, resolved = True, UNIT_SUFFIX[suffix]
            raw = raw[:-len(suffix)].strip()
    if (kind == 'money' and resolved in RATIO_UNITS or
            kind == 'ratio' and (resolved in ('wan', 'yi') or suffix == '元')):
        raise ValueError('数值单位与指标类型不符')
    return NumericValue(value, kind, unit, resolved, explicit, scale_decimal(finite_decimal(raw), resolved,quotient_representation=quotient_representation))
