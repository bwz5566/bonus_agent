"""Verify original spreadsheet formula values without trusting Excel caches.

Only a bounded, local, explicitly implemented Excel subset is supported.
Unsupported, volatile, external, array and error results are material
blockers only when actually consumed, never converted into zero or a cached
amount. No workbook is edited. Physical discovery lives in source_workbook.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime

from openpyxl.styles.numbers import is_date_format
from openpyxl.utils.cell import range_boundaries
from bonus_core.report.xlcalc import Book, Unsupported, XlErr, _Parser, _split_ref


class CheckedFormulaBook(Book):
    """Restrict the report evaluator to verified input operations and limits."""
    ARITY={'SUM':(1,255),'MIN':(1,255),'MAX':(1,255),'ROUND':(2,2),'ABS':(1,1),'IF':(2,3),'NOT':(1,1)}

    def __init__(self,wb):
        super().__init__(wb);self.computed_formulas=[]

    def value(self,sheet,coord):
        if len(self.busy)>=80:raise Unsupported('公式引用链过深；需要提供已核对值')
        if sheet not in self.wb.sheetnames:raise Unsupported('引用不存在或外部工作簿')
        cell=self.wb[sheet][coord]
        if cell.data_type=='e':raise Unsupported('源单元格是 Excel 错误值')
        if cell.data_type=='f' and not isinstance(cell.value,str):raise Unsupported('数组、数据表或其他非普通公式')
        if isinstance(cell.value,(date,datetime)) or is_date_format(cell.number_format):
            raise Unsupported('日期型公式或日期引用需要明确的 Excel 日期计算值')
        if isinstance(cell.value,str) and cell.value.startswith('=') and cell.data_type!='f':return cell.value
        key=(sheet,coord);new_formula=cell.data_type=='f' and key not in self.memo
        result=super().value(sheet,coord)
        if new_formula:self.computed_formulas.append(key)
        return result

    def _check(self,e,sheet,depth=0):
        if depth>80:raise Unsupported('公式表达式嵌套过深')
        kind=e[0]
        if kind=='ref':
            s,r=_split_ref(e[1],sheet)
            if s not in self.wb.sheetnames or '[' in s or ']' in s:raise Unsupported('外部工作簿或不存在的工作表引用')
            a,b,c,d=range_boundaries(r)
            if not (1<=a<=c<=16384 and 1<=b<=d<=1048576) or (c-a+1)*(d-b+1)>100000:
                raise Unsupported('公式引用范围无法安全完整核对')
        elif kind=='bin':
            if e[1] not in ('+','-','*','/','&','=','<>','<','>','<=','>='):raise Unsupported(f'尚未核验算子 {e[1]}')
            self._check(e[2],sheet,depth+1);self._check(e[3],sheet,depth+1)
        elif kind=='neg':self._check(e[1],sheet,depth+1)
        elif kind=='fn':
            n=e[1];args=e[2];bound=self.ARITY.get(n)
            if not bound or not bound[0]<=len(args)<=bound[1]:raise Unsupported(f'尚不支持或参数不合法的 Excel 函数 {n}')
            for child in args:self._check(child,sheet,depth+1)
        elif kind=='num' and not math.isfinite(e[1]):raise Unsupported('非有限数值')

    def formula(self,src,sheet):
        if len(src)>12000:raise Unsupported('单个 Excel 公式过长')
        parser=_Parser(src);e=parser.expr()
        if parser.peek()[0]!='end':raise Unsupported('公式未完整解析')
        self._check(e,sheet)
        value=self.ev(e,sheet)
        if isinstance(value,float) and not math.isfinite(value):raise Unsupported('计算结果不是有限数值')
        if isinstance(value,(list,XlErr)) or value is None:raise Unsupported('公式没有可用的唯一值')
        return value


def _cache_equal(cached,recomputed):
    if type(cached) is bool or type(recomputed) is bool:return type(cached) is type(recomputed) and cached==recomputed
    if isinstance(cached,(int,float)) and isinstance(recomputed,(int,float)):
        return format(cached,'.15g')==format(recomputed,'.15g')
    return type(cached) is type(recomputed) and cached==recomputed
