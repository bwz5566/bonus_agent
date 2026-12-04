"""Read explicit month axes from actual physical table titles.

A label describes a month only when it contains one unambiguous calendar
month. Pivot prefixes are not part of the calendar value. Multi-month or
cumulative titles are not ordinary monthly measures; the source contract
must describe their different semantics explicitly.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime

from bonus_core.data.period import Period


@dataclass(frozen=True)
class MonthHeading:
    month: int | None
    year: int | None = None
    ambiguous: bool = False

    def value(self, period):
        if self.ambiguous or self.month is None:
            raise ValueError('标题不是一个明确的独立月份（可能为累计、期间区间或多个日期）')
        selected=period if isinstance(period,Period) else Period.parse(period)
        year=self.year
        if year is None:
            if selected is None or selected.start.year!=selected.end.year:
                raise ValueError('月份列没有年份且当前期间跨年；需提供实际年份来源')
            year=selected.start.year
        return f'{year:04d}{self.month:02d}'


_CHINESE=re.compile(r'(?<!\d)(?:(\d{4})\s*年\s*)?(1[0-2]|0?[1-9])\s*月')
_YEAR_MONTH=re.compile(r'(?<!\d)(\d{4})\s*[-/.]\s*(1[0-2]|0?[1-9])(?!\d|[-/.]\s*\d)')


def month_heading(value):
    if isinstance(value,(date,datetime)):
        return MonthHeading(value.month,value.year)
    text=unicodedata.normalize('NFKC',str(value if value is not None else '')).strip()
    if m:=re.fullmatch(r'(\d{4})(0[1-9]|1[0-2])',text):
        return MonthHeading(int(m[2]),int(m[1]))
    invalid=[int(m) for m in re.findall(r'(?<!\d)(\d{1,2})\s*月',text) if not 1<=int(m)<=12]
    if invalid or re.fullmatch(r'(?:19|20)\d{2}[-/.]?\d{2}',text) and not any(p.search(text) for p in (_CHINESE,_YEAR_MONTH)):
        return MonthHeading(None,ambiguous=True)
    hits=[]
    for pattern in (_CHINESE,_YEAR_MONTH):
        for m in pattern.finditer(text):hits.append((int(m[1]) if m[1] else None,int(m[2])))
    if not hits:return None
    # A month range can abbreviate its first month ("1-9月"). Do not
    # interpret it as the final month. Period/quarter/cumulative labels
    # describe a different amount grain, not a monthly column.
    if re.search(r'(?<!\d)\d{1,2}\s*[-~–—至到]\s*\d{1,2}\s*月|累计|累計|截至|截止|全年|季度|同期',text):
        return MonthHeading(None,ambiguous=True)
    months={m for _,m in hits};years={y for y,_ in hits if y is not None}
    years.update(int(m) for m in re.findall(r'(?<!\d)(\d{4})\s*年',text))
    if len(months)!=1 or len(years)>1:return MonthHeading(None,ambiguous=True)
    return MonthHeading(next(iter(months)),next(iter(years),None))
