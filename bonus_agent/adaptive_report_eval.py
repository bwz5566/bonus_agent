"""Independent report evaluation and shared verification of generated workbooks.

Keep this extra function subset out of the source workbook parser: adding a
display capability must not change how the frozen financial inputs are read.
"""
from datetime import date,datetime
from decimal import Decimal,ROUND_UP
import re
from xml.etree.ElementTree import XMLParser, ParseError
from zipfile import BadZipFile
from openpyxl.utils.datetime import from_excel
from bonus_core.engine.adaptive import ProgramError
from bonus_core.report.xlcalc import Book,Unsupported,XlErr,_num,_text


class ReportFormulaBook(Book):
    def _aggregate_array(self, expr, sheet):
        """Array math actually emitted for decimal SUM and AVERAGE."""
        from bonus_core.report.xlcalc import _round
        op, name = expr[:2]
        if op == 'ref':
            cells = self.ev(expr, sheet)
            return [_num(c) for c in cells] if isinstance(cells,list) else [_num(cells)]
        if op == 'fn' and name == 'ROUND':
            values, digits = expr[2]
            n = int(_num(self.ev(digits, sheet)))
            return [_round(x, n) for x in self._aggregate_array(values, sheet)]
        if op == 'fn' and name == 'TRUNC':
            return [int(x) for x in self._aggregate_array(expr[2][0], sheet)]
        if op == 'fn' and name == 'ABS':
            return [abs(x) for x in self._aggregate_array(expr[2][0], sheet)]
        if op == 'bin' and name == '*':
            coefficient = _num(self.ev(expr[3], sheet))
            return [x * coefficient for x in self._aggregate_array(expr[2], sheet)]
        if op == 'bin' and name == '-':
            left = self._aggregate_array(expr[2], sheet)
            right = self._aggregate_array(expr[3], sheet)
            return [a - b for a,b in zip(left,right,strict=True)]
        raise Unsupported('报表求和遇到不支持的数组表达式')

    def call(self,fn,args,sheet):
        if fn == 'SUMPRODUCT' and len(args)==1 and (args[0][:2] == ('bin','-') or
                args[0][0]=='fn' and args[0][1] in ('ROUND','ABS','TRUNC')):
            return sum(self._aggregate_array(args[0], sheet))
        if fn in ('COUNT','AVERAGE') and len(args)==1 and args[0][0]=='ref':
            values = self.ev(args[0],sheet)
            if not isinstance(values,list):
                values = [values]
            if fn == 'COUNT':
                return float(sum(type(v) in (int,float) for v in values))
            for v in values:
                if isinstance(v,XlErr):
                    raise v
            numbers = [v for v in values if type(v) in (int,float)]
            if not numbers:
                raise XlErr('#DIV/0!')
            return sum(numbers)/len(numbers)
        if fn not in ('AND','OR','ISTEXT','ISNUMBER','ISLOGICAL','ISBLANK','TYPE','EXACT',
                      'LEN','LEFT','RIGHT','VALUE','YEAR','MONTH','TEXT','ROUNDUP'):
            return super().call(fn,args,sheet)
        vals=[self.ev(a,sheet) for a in args]
        if fn in ('AND','OR'):
            logical=[bool(_num(v)) for v in vals]
            return all(logical) if fn=='AND' else any(logical)
        if fn=='ISTEXT':return isinstance(vals[0],str)
        if fn=='ISNUMBER':return isinstance(vals[0],(int,float)) and not isinstance(vals[0],bool)
        if fn=='ISLOGICAL':return isinstance(vals[0],bool)
        if fn=='ISBLANK':return vals[0] is None
        if fn=='TYPE':
            v=vals[0]
            return 16.0 if isinstance(v,XlErr) else 4.0 if isinstance(v,bool) else 2.0 if isinstance(v,str) else 1.0
        if fn=='EXACT':return _text(vals[0])==_text(vals[1])
        if fn=='LEN':return float(len(_text(vals[0])))
        if fn in ('LEFT','RIGHT'):
            v=_text(vals[0]);n=int(_num(vals[1])) if len(vals)>1 else 1
            if n<0:raise XlErr('#VALUE!')
            return v[:n] if fn=='LEFT' else v[-n:] if n else ''
        if fn=='VALUE':
            try:return float(_text(vals[0]).strip())
            except (TypeError,ValueError):raise XlErr('#VALUE!')
        if fn in ('YEAR','MONTH','TEXT'):
            try:
                d=from_excel(_num(vals[0]))
                if not isinstance(d,(date,datetime)):raise ValueError()
            except (TypeError,ValueError,OverflowError):raise XlErr('#VALUE!')
            if fn=='YEAR':return float(d.year)
            if fn=='MONTH':return float(d.month)
            if str(vals[1]).lower()=='yyyymm':return d.strftime('%Y%m')
            raise Unsupported('仅支持当前报表的年月格式 TEXT(...,"yyyymm")')
        if fn=='ROUNDUP':
            return float(Decimal(format(_num(vals[0]),'.15g')).quantize(Decimal(1).scaleb(-int(_num(vals[1]))),ROUND_UP))
        raise Unsupported(fn)


# Parse only workbooks just written by this process, never uploaded materials.
# The producer writes simple formulas with an explicit coordinate and cache.
# A single pass over worksheet XML sees both views, including formulas in a
# previously literal-only sheet. Building a second ReadOnlyCell for every
# source text and every query would dominate readback of the largest reports.
_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?')
_MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
_ROW, _CELL, _FORMULA, _VALUE = (_MAIN + tag for tag in ('row', 'c', 'f', 'v'))


def _cache_matches(expected, kind, raw):
    if expected == '':
        return kind in ('n', 'str') and raw == ''
    if isinstance(expected, bool):
        return kind == 'b' and raw == ('1' if expected else '0')
    if isinstance(expected, str):
        return kind == 'str' and raw == expected
    if kind != 'n' or not _NUMBER.fullmatch(raw):
        return False
    try:
        value = Decimal(raw)
        return value.is_finite() and value == Decimal(str(expected))
    except ArithmeticError:
        return False


class _WrittenFormulas:
    """Streaming XML target for the simple cells produced by XlsxWriter."""

    def __init__(self, title, planned):
        self.title = title
        self.planned = planned
        self.row = self.address = self.reading = None
        self.last_row = 0

    def error(self, reason, *, cache=False):
        loc = self.title + ('!' + self.address if self.address else '')
        code = 'report_formula_cache_mismatch' if cache else 'report_formula_mismatch'
        raise ProgramError(f'Excel {loc} {reason}，已保留原报表。', owner='export',
                           kind='check', location=loc, details={'failure_code': code})

    def doctype(self, *args):
        self.error('出现了生成器不会写入的文档类型声明')

    def start(self, tag, attrs):
        if self.reading is not None:
            self.error('公式或保存值中出现嵌套标签')
        if tag == _ROW:
            row = attrs.get('r', '')
            if self.row or not row.isdecimal() or len(row) > 7 or not self.last_row < int(row) <= 1048576:
                self.error('行号缺失、重复或错序')
            self.row, self.last_row, self.column = row, int(row), ''
        elif tag == _CELL:
            address = attrs.get('r', '')
            if self.address or not self.row or not address.endswith(self.row):
                self.error('单元格位置与实际行号不一致')
            self.address = address
            col = address[:-len(self.row)]
            if not col.isascii() or not col.isalpha() or not col.isupper() or not (
                    (len(self.column), self.column) < (len(col), col) <= (3, 'XFD')):
                self.error('单元格位置缺失、重复或错序')
            self.column, self.kind = col, attrs.get('t', 'n')
            self.expected = self.planned.pop(address, None)
            self.formula = self.cached = None
        elif tag == _FORMULA:
            if not self.address or not self.expected or attrs or self.formula is not None:
                self.error('出现了未计划、重复或格式异常的公式')
            self.reading, self.parts = tag, []
        elif tag == _VALUE and self.address and self.expected:
            if self.formula is None or self.cached is not None:
                self.error('缺少公式或保存值重复')
            self.reading, self.parts = tag, []

    def data(self, value):
        if self.reading is not None:
            self.parts.append(value)

    def end(self, tag):
        if self.reading == tag:
            if tag == _FORMULA:
                self.formula = '=' + ''.join(self.parts)
            else:
                self.cached = ''.join(self.parts)
            self.reading = None
        elif tag == _CELL:
            if self.expected:
                expr, cache = self.expected
                if self.formula != expr:
                    self.error('公式或引用位置与核验计划不一致')
                if self.cached is None or not _cache_matches(cache, self.kind, self.cached):
                    self.error('公式保存值或数据类型与核算结果不一致', cache=True)
            self.address = None
        elif tag == _ROW:
            self.row = None

    def close(self):
        if self.planned:
            self.address = next(iter(self.planned))
            self.error('缺少已计划的公式')


def check_written_formulas(book, plans, expected_sheets):
    """Consume the plan only after the normal financial readback succeeds."""
    if [s.title for s in book.worksheets] != expected_sheets or plans.keys() - set(expected_sheets):
        raise ProgramError('Excel 工作表清单发生变化，已保留原报表。', owner='export', kind='check',
                           details={'failure_code': 'report_formula_mismatch'})
    checked = 0
    for sheet in book.worksheets:
        planned = plans.get(sheet.title, {})
        count = len(planned)
        reader = _WrittenFormulas(sheet.title, planned)
        parser = XMLParser(target=reader)
        # Use the same read-only workbook and resolved worksheet relationships
        # as the financial checks. Do not assume sheet indexes match filenames.
        try:
            if not callable(getattr(sheet, '_get_source', None)):
                reader.error('当前表格读取组件无法打开工作表明细')
            with sheet._get_source() as stream:
                while chunk := stream.read(256 * 1024):
                    parser.feed(chunk)
            parser.close()
        except (OSError, ParseError, KeyError, BadZipFile):
            reader.error('工作表数据不完整，无法核对公式')
        checked += count
    return checked
