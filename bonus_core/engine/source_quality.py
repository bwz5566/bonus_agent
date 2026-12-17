"""Source-level checks for a population already selected by a calculation.

This module owns no workbook, model, department or UI state. A repeated line
is evidence to investigate, never an instruction to pay or discard a row.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable


@dataclass(frozen=True)
class SourceLine:
    source: str
    # Compare the entire physical input, including columns unused by formulas.
    schema: tuple
    cells: tuple
    marker: str = ''
    comparable: bool = True


@dataclass(frozen=True)
class Finding:
    kind: str
    groups: tuple[tuple[str, ...], ...]
    marker: str = ''
    comparable: bool = True

    @property
    def candidates(self) -> tuple[str, ...]:
        start = 1 if self.kind == 'duplicate' else 0
        return tuple(src for group in self.groups for src in group[start:])


def unknown_marker(value, excluded) -> str:
    """A numeric control total is not a new disposition code."""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or value in excluded:
        return ''
    try:
        number = Decimal(value)
    except InvalidOperation:
        return value
    return '' if number.is_finite() else value


def _typed(value):
    if value is None or value == '':
        return None
    if type(value) in (int, float, Decimal):
        return ('number', Decimal(str(value)))
    # In particular keep leading zeros, booleans, case, punctuation and IDs.
    return (type(value).__name__, value)


def inspect_lines(rows: Iterable[SourceLine]) -> list[Finding]:
    """Group only included records. Review undefined statuses before duplicates."""
    by_row = defaultdict(list)
    markers = defaultdict(list)
    seen = set()
    for row in rows:
        if row.source in seen:
            raise ValueError(f'同一来源位置多次进入检查范围，无法按行选择。{row.source}')
        seen.add(row.source)
        if row.marker:
            markers[row.marker].append(row.source)
        values = tuple(map(_typed, row.cells))
        if values and any(x is not None for x in values):
            by_row[row.schema, values, row.comparable].append(row.source)
    issues = [Finding('marker', tuple((s,) for s in sorted(locations)), marker)
              for marker, locations in sorted(markers.items())]
    for comparable in (True, False):
        repeats = tuple(sorted(tuple(sorted(group, key=_source_order))
                               for (_, _, valid), group in by_row.items()
                               if valid == comparable and len(group) > 1))
        if repeats:
            issues.append(Finding('duplicate', repeats, comparable=comparable))
    return issues


def _source_order(location):
    table, _, number = location.rpartition('!')
    return (table, int(number) if number.isdecimal() else -1, location)
