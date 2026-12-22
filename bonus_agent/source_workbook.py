"""Physical spreadsheet cells, used bounds and demand-verified formulas.

The physical view never substitutes a cached Excel result for a formula.
Unknown values are explicit, nonnumeric cells, not blanks. Discovery and
previews do not evaluate them. An actual column/parameter/condition read
resolves the cell and its local dependency chain, or reports its origin.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from functools import lru_cache
import operator
import re
from pathlib import Path
from xml.etree.ElementTree import iterparse, ParseError, fromstring
from zipfile import ZipFile, BadZipFile
import hashlib
import posixpath

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries
from openpyxl.utils.exceptions import InvalidFileException

from bonus_agent.source_formula import CheckedFormulaBook, _cache_equal
from bonus_core.report.xlcalc import Unsupported, XlErr

# Dense coordinates remain individually addressable. Reject an actual huge
# bounding rectangle with evidence rather than exhausting memory, allocating
# a million empty rows, or silently omitting a distant nonempty cell.
MAX_WORKBOOK_RECT_CELLS=8_000_000


@dataclass(frozen=True)
class FormulaCell:
    sheet: str
    coordinate: str
    formula: str
    cached: object = field(default=None, repr=False, compare=False)

    def __str__(self):
        return f'【公式值待核验：{self.formula}】'


@dataclass(frozen=True)
class ExcelErrorCell:
    coordinate: str
    error: str

    def __str__(self):
        return f'【Excel错误值：{self.error}】'


# A number format may contain separate numeric and text sections. Never
# evaluate the visible (possibly rounded) rendering as the physical number.
_FORMAT_TOKENS = re.compile(r'"[^"]*"|\\.|_.|\*.|\[[^\]]*\]|General|.', re.I | re.S)
_CONDITION = re.compile(r'\[(<>|<=|>=|<|>|=)\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\]')
_COMPARISONS = {'<':operator.lt, '<=':operator.le, '=':operator.eq,
                '<>':operator.ne, '>=':operator.ge, '>':operator.gt}


def _source_format(fmt):
    return fmt if fmt and (fmt.startswith('0') or '%' in fmt or '％' in fmt or '‰' in fmt) else None


@lru_cache(maxsize=512)
def _numeric_sections(fmt):
    """Split on active semicolons only. Do not execute arbitrary format expressions."""
    parts = [[]]
    for token in _FORMAT_TOKENS.findall(fmt):
        if token == ';':
            if len(parts) == 3:
                break  # the fourth part applies only to text
            parts.append([])
        else:
            parts[-1].append(token)
    sections = []
    for tokens in parts:
        comparisons = [t for t in tokens if t.startswith(('[<', '[>', '[='))]
        condition = _CONDITION.fullmatch(comparisons[0]) if len(comparisons) == 1 else None
        if comparisons and not condition:
            raise ValueError('条件格式的区间不明确')
        test = (_COMPARISONS[condition[1]], Decimal(condition[2])) if condition else None
        marks = []
        adjacent = False
        numeric = []
        for t in tokens:
            if t.startswith(('[', '_', '*')):
                continue  # colour, condition, alignment, filler
            if t == '%':
                marks.append('native')
                continue
            if t.startswith(('"', '\\')) or t in ('‰', '％'):
                label = (t[1:-1] if t.startswith('"') else t[1:] if t.startswith('\\') else t).strip()
                if adjacent and label in ('%', '％', '‰'):
                    marks.append('‰' if label == '‰' else '%')
                elif label:
                    adjacent = False  # literal prose such as "已达100%"
                continue
            if t.isspace():
                continue
            numeric.append(t)
            adjacent = t in ('#','0','?',',','.') or t.lower() == 'general'
        # A grouping comma between figures is not a scaling comma.
        scale = re.search(r',+(?:\.|$)', ''.join(numeric).rstrip(')'))
        sections.append((test, tuple(marks), bool(scale)))
    return tuple(sections)


def _active_format(sections, value):
    if any(test for test, *_ in sections):
        for i, (test, marks, scale) in enumerate(sections):
            if test is None and any(t for t, *_ in sections[i+1:]):
                raise ValueError('条件和默认数字格式的先后顺序不明确')
            if test is None or test[0](value, test[1]):
                return marks, scale
        raise ValueError('数值不在任何格式区间内')
    choice = 2 if len(sections) == 3 and value == 0 else int(len(sections) > 1 and value < 0)
    return sections[choice][1:]


def rate_literal(value, fmt):
    """Return a lossless explicit unit for a numeric cell, or None for ordinary numbers."""
    if not fmt or not ('%' in fmt or '％' in fmt or '‰' in fmt):
        return None
    if len(fmt) > 1024:
        raise ValueError('数字格式过长')
    number = Decimal(str(value))
    marks, scale = _active_format(_numeric_sections(fmt), number)
    if not marks:
        return None
    if len(marks) != 1 or scale:
        raise ValueError('同一格包含多个单位或同时设置了缩放')
    if marks[0] == 'native':
        # Preserve the previous string precision for ordinary Excel rates.
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(number.as_tuple().digits) + 3)
            return format(number * 100, 'f') + '%'
    return format(number, 'f') + marks[0]


def unresolved(value):
    return isinstance(value, (FormulaCell, ExcelErrorCell))


def actual_unverified_cell(catalog,location):
    """Program-only physical observation of an unresolved dependency."""
    if not catalog or not location:return None
    for sheet in catalog.sheets.values():
        prefix=f'{sheet.file}/{sheet.name}!'
        if not location.startswith(prefix):continue
        coordinate=location[len(prefix):]
        try:r,c=coordinate_to_tuple(coordinate);value=sheet._physical(r,c)
        except (ValueError,TypeError,KeyError,IndexError):return None
        if unresolved(value):
            return {'file':location,'quote':str(value),'ok':True,'kind':'program_observation'}
    return None


def _tag(element):
    return element.tag.rsplit('}', 1)[-1]


def sheet_layout(archive, member):
    """Only physically populated cells determine data bounds, not formatting.

    Do not lose row/column coordinates or merge metadata. Empty gaps inside
    the actual used rectangle remain addressable. A styled cell at row
    1,048,576 does not force a million empty records into the catalogue.
    """
    last_row = last_col = formula_count = occupied = 0
    merges = []
    with archive.open(member.lstrip('/')) as stream:
        for _, element in iterparse(stream, events=('end',)):
            tag = _tag(element)
            if tag == 'c':
                children = {_tag(c): c for c in element}
                formula = 'f' in children
                populated = formula or ('v' in children and children['v'].text is not None)
                if 'is' in children:
                    populated |= any(t.text for t in children['is'].iter() if _tag(t) == 't')
                if populated:
                    r, c = coordinate_to_tuple(element.attrib['r'])
                    last_row, last_col = max(last_row, r), max(last_col, c)
                    formula_count += formula
                    occupied += 1
                element.clear()
            elif tag == 'mergeCell':
                merges.append(range_boundaries(element.attrib['ref']))
                element.clear()
            elif tag == 'row':
                element.clear()
    return last_row, last_col, tuple(merges), formula_count, occupied


class FormulaResolver:
    """One local, immutable physical workbook; evaluate only demanded cells."""

    def __init__(self, path, evidence):
        self.path = Path(path)
        self.identity = self._stat()
        self.evidence = evidence
        self.cells = {}
        self.values = {}
        self._book = None
        self._proof_cursor=0

    def _stat(self):
        stat = self.path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    def require_same_source(self):
        if self._stat() != self.identity:
            from bonus_core.engine.adaptive import ProgramError
            raise ProgramError(
                f'《{self.path.name}》在读取期间发生了变化。请等文件保存完成后重新读取，避免把两版数据合在一起。',
                owner='scope_mapping', kind='material', location=self.path.name,
                details={'failure_code': 'source_changed_during_read'})

    def add(self, ref):
        self.cells[(ref.sheet, ref.coordinate)] = ref
        return ref

    def _open(self):
        if self._stat() != self.identity:
            raise Unsupported('材料在本次读取过程中发生变化；必须重新盘点原件')
        if self._book is None:
            self._book = CheckedFormulaBook(load_workbook(self.path, data_only=False, keep_links=False))
            if self._stat() != self.identity:
                raise Unsupported('材料在公式核验时发生变化')
        return self._book

    def resolve(self, ref):
        from bonus_core.engine.adaptive import ProgramError
        key = (ref.sheet, ref.coordinate)
        loc = f'{self.path.name}/{ref.sheet}!{ref.coordinate}'
        try:
            if key in self.values:
                if self._stat()!=self.identity:raise Unsupported('材料在核验期间发生变化；重新读取本批原件')
                return self.values[key]
            book = self._open()
            actual = book.wb[ref.sheet][ref.coordinate]
            if actual.data_type != 'f' or (actual.value if isinstance(actual.value, str) else type(actual.value).__name__) != ref.formula:
                raise Unsupported('公式原件与盘点记录不一致')
            value = book.value(*key)
            # Retain evidence for actual formula dependencies as well as the
            # requested result. Never record a partially evaluated error as
            # a verified result, including failures caught inside IF branches.
            for dep in book.computed_formulas[self._proof_cursor:]:
                computed=book.memo[dep]
                if dep not in self.cells or dep in self.values:
                    continue
                if isinstance(computed, XlErr) or not isinstance(computed, (str, bool, int, float)):
                    continue
                if isinstance(computed, float):
                    computed = float(format(computed, '.15g'))
                cell = self.cells[dep]
                self.values[dep] = computed
                self.evidence.append({'location': f'{self.path.name}/{cell.sheet}!{cell.coordinate}',
                                      'formula': cell.formula, 'recomputed': computed, 'cached': cell.cached,
                                      'status': 'CACHE_MATCH' if _cache_equal(cell.cached, computed) else 'RECOMPUTED_FROM_ORIGINAL_FORMULA'})
            self._proof_cursor=len(book.computed_formulas)
            if key not in self.values or isinstance(value, XlErr):
                raise Unsupported(value.code if isinstance(value, XlErr) else '公式结果没有可用的唯一值')
            return self.values[key]
        except (Unsupported, ValueError, TypeError, ArithmeticError, IndexError, RecursionError, KeyError) as exc:
            raise ProgramError(f'{loc} 是当前实际取数依赖；公式 {ref.formula} 无法按现有算子独立核验：{exc}。不能使用可能过期的缓存值；请核对真实依赖或补充已核对原件。',
                               owner='scope_mapping', kind='material', location=loc,
                               details={'failure_code': 'unverified_excel_formula', 'formula': ref.formula, 'why': str(exc),
                                        'demanded_cell': loc, 'dependency_scope': 'actual_read'}) from exc


def _physical_annotations(archive,ws,annotations,issues):
    """Read actual worksheet annotations by OOXML relationships, not names.

    Read-only cell iteration does not expose comments or drawing objects.
    Preserve literal notes as independent source units; explicitly report
    non-cell structures that this reader cannot safely unfold.
    """
    sheet_path=ws._worksheet_path.lstrip('/')
    folder,name=posixpath.split(sheet_path)
    rel_name=posixpath.join(folder,'_rels',name+'.rels')
    if rel_name not in archive.namelist():return
    for rel in fromstring(archive.read(rel_name)):
        kind=rel.get('Type','').rsplit('/',1)[-1]
        if kind not in ('comments','threadedComment','threadedComments','drawing','oleObject','control'):continue
        target=rel.get('Target','')
        part=posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join(folder,target))
        where=f'{ws.title}/{kind}/{part}'
        if rel.get('TargetMode')=='External' or part not in archive.namelist():
            issues.append({'where':where,'reason':'Excel附属内容引用缺少可读取的实际原件','digest':hashlib.sha256(target.encode()).hexdigest()});continue
        payload=archive.read(part)
        if kind=='comments':
            for item in fromstring(payload).iter():
                if _tag(item)!='comment':continue
                raw=''.join(t.text or '' for t in item.iter() if _tag(t)=='t')
                if raw.strip():
                    coordinate=item.get('ref')
                    if not coordinate:
                        issues.append({'where':where,'reason':'Excel批注缺少实际单元格位置','digest':hashlib.sha256(payload).hexdigest()})
                    else:annotations.append((f'{ws.title}!{coordinate}（批注）',raw))
        else:
            issues.append({'where':where,'reason':'Excel含未展开的实际图示、嵌入对象或新式批注；请提供相应可核对的文字/表格或图像原件',
                           'digest':hashlib.sha256(payload).hexdigest()})


def read_physical_workbook(path,evidence,*,annotations=None,issues=None):
    from bonus_core.engine.adaptive import ProgramError
    try:yield from _read_physical_workbook(path,evidence,annotations=annotations,issues=issues)
    except ProgramError:raise
    except (BadZipFile,InvalidFileException,ParseError,KeyError,ValueError,OSError) as exc:
        name=Path(path).name
        raise ProgramError(f'《{name}》无法完整读取 Excel 原件（{type(exc).__name__}）：{exc}。请核对文件可正常打开、未加密且格式正确；未猜测缺失数据。',
            owner='scope_mapping',kind='material',location=name,details={'failure_code':'source_file_read','file':name,'error_type':type(exc).__name__}) from exc


# For large literal sheets the ordinary read-only path can scan the same XML
# three times (dimension search, layout, values). The optimization below is
# private to this read. It never caches material or changes openpyxl globally.
_LITERAL_MIN_BYTES = 256 * 1024


def _physical_book(path):
    """Let openpyxl handle workbook metadata, omit its redundant size probe.

    Only construct these sheets when the package has ordinary worksheets
    without auxiliary relationships. All consumers supply explicit bounds.
    """
    from openpyxl.reader.excel import ExcelReader
    from openpyxl.worksheet._read_only import ReadOnlyWorksheet
    from openpyxl.packaging.relationship import get_rels_path

    class MeasuredSheet(ReadOnlyWorksheet):
        def _get_size(self):
            # Dimensions are optional and often stale. Data bounds are
            # measured below, including when the sheet uses the legacy path.
            pass

    class Reader(ExcelReader):
        def read_worksheets(self):
            entries = list(self.parser.find_sheets())
            if (not entries or any(not rel.Type.endswith('/worksheet')
                    or rel.target not in self.valid_files
                    or get_rels_path(rel.target) in self.valid_files for _, rel in entries)
                    or all(self.archive.getinfo(rel.target).file_size < _LITERAL_MIN_BYTES
                           for _, rel in entries)):
                return super().read_worksheets()
            for sheet, rel in entries:
                ws = MeasuredSheet(self.wb, sheet.name, rel.target, self.shared_strings)
                ws.sheet_state = sheet.state
                self.wb._sheets.append(ws)

    reader = Reader(path, read_only=True, keep_links=False)
    try:
        reader.read()
        return reader.wb
    except BaseException:
        reader.archive.close()
        raise


class _NeedsLayout(Exception):
    """Discard an incomplete literal view and use the full physical reader."""


def _literal_sheet(archive, ws, remaining):
    """Collect ordinary typed rows and their true bounds in a single scan.

    A formula, unsupported cell, rich inline string or noncanonical order
    returns the whole sheet to the existing reader. Never mix partial rows or
    a cached formula value into the literal view.
    """
    try:
        from openpyxl.cell.read_only import ReadOnlyCell
        from openpyxl.worksheet._reader import WorkSheetParser
        from openpyxl.xml.constants import SHEET_MAIN_NS
    except ImportError:
        return None

    ns = '{' + SHEET_MAIN_NS + '}'
    cell_tag, inline_tag, text_tag, value_tag = (ns + t for t in ('c', 'is', 't', 'v'))
    formats, styles = {}, {}

    class LiteralParser(WorkSheetParser):
        width = last_row = occupied = 0

        def parse_row(self, row):
            r = int(row.get('r', '0'))
            if r <= self.last_row or r > 1048576 or r * self.width > remaining:
                raise _NeedsLayout
            self.last_row = r
            values = []
            previous = 0
            for cell in row:
                if cell.tag != cell_tag or len(cell) > 1:
                    raise _NeedsLayout
                rr, col = coordinate_to_tuple(cell.attrib['r'])
                if rr != r or col <= previous or col > 16384 or r * col > remaining:
                    raise _NeedsLayout
                previous = col
                child = cell[0] if len(cell) else None
                kind = cell.get('t', 'n')
                if child is None:
                    if kind not in ('n', 'inlineStr'):
                        raise _NeedsLayout
                    value = None
                    style = int(cell.get('s', 0))
                elif (kind == 'inlineStr' and child.tag == inline_tag and len(child) == 1
                      and child[0].tag == text_tag and not len(child[0]) and child[0].text):
                    value = child[0].text
                    style = int(cell.get('s', 0))
                elif (kind in ('n', 's', 'str', 'b', 'd', 'e') and child.tag == value_tag
                        and not len(child) and child.text):
                    # Preserve openpyxl's date epoch, elapsed times, number
                    # coercion, shared strings and Excel error semantics.
                    parsed = self.parse_cell(cell)
                    style, value = parsed['style_id'], parsed['value']
                    if parsed['data_type'] == 'e':
                        value = ExcelErrorCell(cell.attrib['r'], str(value))
                else:
                    raise _NeedsLayout
                if style not in styles:
                    fmt = ReadOnlyCell(ws, r, col, value, style_id=style).number_format
                    styles[style] = _source_format(fmt)
                if styles[style]:
                    formats[r, col] = styles[style]
                # An explicitly styled blank may be an interior cell or
                # extend beyond the data. Only actual contents grow the grid.
                if child is None:
                    continue
                self.occupied += 1
                if col > len(values) + 1:
                    values.extend([None] * (col - len(values) - 1))
                values.append(value)
            self.width = max(self.width, len(values))
            return r, tuple(values)

    book = ws.parent
    rows = []
    try:
        with archive.open(ws._worksheet_path.lstrip('/')) as stream:
            parser = LiteralParser(stream, ws._shared_strings, epoch=book.epoch,
                                   date_formats=book._date_formats, timedelta_formats=book._timedelta_formats)
            for r, values in parser.parse():
                if values:
                    rows.extend([()] * (r - len(rows) - 1))
                    rows.append(values)
        if not parser.occupied:
            return None
        merged = parser.merged_cells
        merges = tuple(range_boundaries(m.ref) for m in merged.mergeCell) if merged else ()
    except (_NeedsLayout, KeyError, TypeError, AttributeError, ValueError, IndexError, OverflowError):
        # Unsupported shapes and library variations must still pass the
        # original full validation, including formula and capacity checks.
        return None
    width = parser.width
    for k in [k for k in formats if k[0] > len(rows) or k[1] > width]:
        del formats[k]
    blank = (None,) * width
    for i, values in enumerate(rows):
        if len(values) != width:
            rows[i] = values + blank[len(values):] if values else blank
    return (len(rows), width, merges, 0, parser.occupied), rows, formats


def open_bounded_workbook(path):
    """Open formula-mode worksheets for readers that supply explicit row and column bounds."""
    import openpyxl
    # This adapter uses the 3.1 reader protocol. Keep the original path
    # for other library versions and never alter shared reader classes.
    streaming = openpyxl.__version__.startswith('3.1.')
    if streaming:
        try:
            raw = _physical_book(path)
        except (ImportError, AttributeError, TypeError):
            streaming = False
    if not streaming:
        raw = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    return raw, streaming


def _read_physical_workbook(path, evidence,*,annotations=None,issues=None):
    """Yield physical sheets with unresolved formula/error markers.

    Formula-mode values are authoritative for literal cells. The data-only
    view is optional comparison evidence and is never written into a raw row
    for a formula. Formula evaluation uses the original local file later.
    """
    resolver = FormulaResolver(path, evidence)
    raw, streaming = open_bounded_workbook(path)
    cached = None
    try:
        resolver.require_same_source()
        with ZipFile(path) as z:
            layouts, collected = {}, {}
            remaining = MAX_WORKBOOK_RECT_CELLS
            for ws in raw.worksheets:
                member = ws._worksheet_path.lstrip('/')
                data = None
                if streaming and remaining > 0 and z.getinfo(member).file_size >= _LITERAL_MIN_BYTES:
                    data = _literal_sheet(z, ws, remaining)
                if data is not None:
                    layout, rows, formats = data
                    collected[ws.title] = rows, formats
                else:
                    layout = sheet_layout(z, member)
                layouts[ws.title] = layout
                remaining -= layout[0] * layout[1]
            if annotations is not None and issues is not None:
                for ws in raw.worksheets:_physical_annotations(z,ws,annotations,issues)
        resolver.require_same_source()
        rectangles=sum(v[0]*v[1] for v in layouts.values())
        if rectangles>MAX_WORKBOOK_RECT_CELLS:
            from bonus_core.engine.adaptive import ProgramError
            name,(nr,nc,_,_,occupied)=max(layouts.items(),key=lambda kv:kv[1][0]*kv[1][1])
            loc=f'{Path(path).name}/{name}'
            raise ProgramError(f'《{loc}》实际非空单元格分布到第{nr}行、第{nc}列；整份工作簿需要保留{rectangles:,}个地址，超过当前读取容量。请核对是否有表外远端内容，或按真实业务表拆分原件；不会擅自丢掉远端数据。',
                owner='scope_mapping',kind='material',location=loc,details={'failure_code':'source_rectangle_limit','rows':nr,'columns':nc,'occupied_cells':occupied,'workbook_rectangular_cells':rectangles,'limit':MAX_WORKBOOK_RECT_CELLS})
        if any(layout[3] for layout in layouts.values()):
            cached = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        for ws in raw.worksheets:
            last_row, last_col, merges, formula_count, _ = layouts[ws.title]
            if not last_row or not last_col:
                continue
            if ws.title in collected:
                rows, formats = collected.pop(ws.title)
                resolver.require_same_source()
                yield ws.title, rows, formats, merges, resolver
                continue
            rows, formats = [], {}
            cache_rows = iter(cached[ws.title].iter_rows(max_row=last_row, max_col=last_col)) if formula_count else None
            for r, cells in enumerate(ws.iter_rows(max_row=last_row, max_col=last_col), 1):
                cache_cells = next(cache_rows) if cache_rows is not None else None
                values = []
                for j, cell in enumerate(cells, 1):
                    value = cell.value
                    if cell.data_type == 'f':
                        expr = value if isinstance(value, str) else type(value).__name__
                        value = resolver.add(FormulaCell(ws.title, cell.coordinate, expr, cache_cells[j-1].value))
                    elif cell.data_type == 'e':
                        value = ExcelErrorCell(cell.coordinate, str(value))
                    values.append(value)
                    fmt = getattr(cell, 'number_format', None)
                    if kept := _source_format(fmt):
                        formats[r, j] = kept
                rows.append(tuple(values))
            resolver.require_same_source()
            yield ws.title, rows, formats, merges, resolver
        resolver.require_same_source()
    finally:
        raw.close()
        if cached is not None:
            cached.close()
