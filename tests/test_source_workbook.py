"""Single-pass reading must preserve the original financial source view."""
from datetime import datetime, timedelta
from zipfile import ZipFile

import openpyxl
import pytest
import xlsxwriter
from openpyxl.comments import Comment
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from bonus_agent import source_workbook as sw
from bonus_core.engine.adaptive import ProgramError


def _read(path):
    annotations, issues, evidence = [], [], []
    views = []
    for name, rows, formats, merges, resolver in sw.read_physical_workbook(
            path, evidence, annotations=annotations, issues=issues):
        formulas = [(pos, ref.formula, ref.cached) for pos, ref in resolver.cells.items()]
        views.append((name, repr(rows), formats, merges, formulas))
    return views, annotations, issues, evidence


def _comparison(path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(sw, '_LITERAL_MIN_BYTES', 10**12, raising=False)
        m.setattr(sw, '_physical_book', lambda p: openpyxl.load_workbook(
            p, read_only=True, keep_links=False), raising=False)
        expected = _read(path)
    monkeypatch.setattr(sw, '_LITERAL_MIN_BYTES', 0, raising=False)
    assert _read(path) == expected
    return expected


def _edit_sheet(path, change):
    new = path.with_name('edited.xlsx')
    with ZipFile(path) as src, ZipFile(new, 'w') as target:
        for part in src.infolist():
            data = src.read(part)
            if part.filename == 'xl/worksheets/sheet1.xml':
                changed = change(data)
                assert changed != data
                data = changed
            target.writestr(part, data)
    return new


def _flat_file(path):
    book = openpyxl.Workbook(write_only=True)
    book.epoch = CALENDAR_MAC_1904
    sheet = book.create_sheet('Data')
    sheet.append(['Code', 'Period', 'Rate', 'Note'])
    sheet.append(['  0001  ', datetime(2027, 4, 1), .0125, ' & < > 中文\n'])
    sheet.append([])
    sheet.append([None, True, 0, 'zero', timedelta(hours=30)])
    sheet.append(['#N/A', False, -4.125])
    book.save(path)


def test_dimensionless_flat_worksheet_read_once_without_shared_state(tmp_path, monkeypatch):
    p = tmp_path / 'a.xlsx'
    _flat_file(p)
    expected = _comparison(p, monkeypatch)
    with ZipFile(p) as z:
        assert b'<dimension' not in z.read('xl/worksheets/sheet1.xml')
    opens = []
    original = ZipFile.open

    def record(archive, name, *args, **kwargs):
        if name == 'xl/worksheets/sheet1.xml':
            opens.append(name)
        return original(archive, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, 'open', record)
    assert _read(p) == expected
    assert len(opens) == 1
    updated = _edit_sheet(p, lambda x: x.replace(b'0001', b'0009'))
    assert '0009' in _read(updated)[0][0][1]


def test_shared_string_styles_dates_and_errors_keep_types_and_formats(tmp_path, monkeypatch):
    p = tmp_path / 'source.xlsx'
    with xlsxwriter.Workbook(str(p)) as wb:
        ws = wb.add_worksheet()
        ws.write_row(0, 0, ['ID', 'Rate', 'Day', 'Raw'])
        ws.write(1, 0, 23, wb.add_format({'num_format':'00000'}))
        ws.write(1, 1, 0.5, wb.add_format({'num_format':'0.0%'}))
        ws.write_datetime(1, 2, datetime(2027, 3, 19), wb.add_format({'num_format':'yyyy-mm-dd'}))
        ws.write(1, 3, '005')
        ws.write(3, 0, '  Q + U  ')
        ws.write(5, 3, False)
    expected = _comparison(p, monkeypatch)
    assert expected[0][0][2] == {(2, 1):'00000', (2, 2):'0.0%'}
    assert 'datetime.datetime' in expected[0][0][1] and "'005'" in expected[0][0][1]


def test_late_formula_keeps_dependency_and_stale_cache(tmp_path, monkeypatch):
    p = tmp_path / 'formula.xlsx'
    wb = openpyxl.Workbook()
    wb.active.append(['ID', 'Base', 'Total'])
    for j in range(30):
        wb.active.append([j, 10, 10])
    wb.active.append([31, 20, '=B32*2'])
    wb.create_sheet('Second').append(['other'])
    wb.save(p)
    p = _edit_sheet(p, lambda x:x.replace(b'</f><v></v>', b'</f><v>1</v>'))
    _comparison(p, monkeypatch)
    evidence = []
    _, rows, _, _, resolver = next(iter(sw.read_physical_workbook(p, evidence)))
    ref = rows[31][2]
    assert isinstance(ref, sw.FormulaCell) and ref.cached == 1 and evidence == []
    assert resolver.resolve(ref) == 40 and evidence[0]['status'] == 'RECOMPUTED_FROM_ORIGINAL_FORMULA'


def test_sparse_merge_notes_and_formatting_at_sheet_edge(tmp_path, monkeypatch):
    p = tmp_path / 'sparse.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws['B2'] = 'name'
    ws.merge_cells('B2:D2')
    ws['B2'].comment = Comment('read this', 'a')
    ws['D4'] = 0
    ws['C3'].number_format = '0%'
    ws['XFD1048576'].number_format = '0%'
    wb.save(p)
    views, annotations, _, _ = _comparison(p, monkeypatch)
    assert views[0][2] == {(3, 3): '0%'} and views[0][3] == ((2, 2, 4, 2),)
    assert annotations[0][1] == 'read this'


@pytest.mark.parametrize('end', ('F7', 'AA12'))
def test_styled_gaps_use_value_bounds_and_preserve_interior_formats(tmp_path, monkeypatch, end):
    p = tmp_path / 'styled.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws['A1'] = 'Code'
    ws['B2'].number_format = '00000'
    ws['D2'].number_format = '0.00%'
    ws['G4'] = 0
    ws[end].number_format = '0%'
    wb.save(p)
    views, _, _, _ = _comparison(p, monkeypatch)
    assert views[0][2] == {(2, 2):'00000', (2, 4):'0.00%'}
    monkeypatch.setattr(sw, 'sheet_layout', lambda *_:pytest.fail('scanned the same literal sheet twice'))
    _, rows, _, _, _ = list(sw.read_physical_workbook(p, []))[0]
    assert len(rows) == 4 and len(rows[0]) == 7 and rows[1] == (None,) * 7 and rows[-1][-1] == 0


def test_unsupported_reader_protocol_uses_complete_openpyxl_path(tmp_path, monkeypatch):
    p = tmp_path / 'compatibility.xlsx'
    _flat_file(p)
    before = _comparison(p, monkeypatch)
    monkeypatch.setattr(openpyxl, '__version__', 'future')
    monkeypatch.setattr(sw, '_physical_book', lambda *_:pytest.fail('unsupported protocol'))
    monkeypatch.setattr(sw, '_literal_sheet', lambda *_:pytest.fail('unsupported protocol'))
    assert _read(p) == before


def test_missing_dimensions_and_local_named_ranges_are_preserved(tmp_path, monkeypatch):
    p = tmp_path / 'multisheet.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws['D3'] = '  007  '
    ws.merge_cells('D3:G4')
    ws['G7'] = 5.55
    ws.print_area = 'A1:G7'
    other = wb.create_sheet('hidden data')
    other.sheet_state = 'hidden'
    other.append([1, 'second'])
    wb.save(p)
    p = _edit_sheet(p, lambda x:x.replace(b'<dimension ref="D3:G7"/>', b''))
    views, _, _, _ = _comparison(p, monkeypatch)
    assert views[0][3] == ((4, 3, 7, 4),) and len(views)==2


def test_rich_text_and_inline_escapes_are_not_flattened_by_shortcut(tmp_path, monkeypatch):
    p = tmp_path / 'rich.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws['A1'] = 'prefix'
    ws['B2'] = 'rich'
    ws['C3'] = ' tail '
    wb.save(p)
    p = _edit_sheet(p, lambda data:data.replace(
        b'<t>rich</t>', b'<r><t>left</t></r><r><t>right</t></r>'))
    views, _, _, _ = _comparison(p, monkeypatch)
    assert 'leftright' in views[0][1] and ' tail ' in views[0][1]


def test_in_place_source_change_during_read_never_returns_a_partial_batch(tmp_path, monkeypatch):
    import os

    p = tmp_path / 'changing.xlsx'
    _flat_file(p)
    monkeypatch.setattr(sw, '_LITERAL_MIN_BYTES', 0)
    original = sw._literal_sheet

    def update_timestamp(*args):
        data = original(*args)
        st = p.stat()
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))
        return data

    monkeypatch.setattr(sw, '_literal_sheet', update_timestamp)
    with pytest.raises(ProgramError) as exc:
        next(sw.read_physical_workbook(p, []))
    assert exc.value.details['failure_code'] == 'source_changed_during_read'
    assert exc.value.location == p.name


def test_generated_mixed_literal_tables_match_full_reader(tmp_path, monkeypatch):
    from hypothesis import given, settings, strategies as st

    cell = st.one_of(st.none(), st.booleans(), st.integers(-10000000, 10000000),
                     st.decimals(-900, 900, places=6), st.dates(datetime(1905, 1, 1).date()),
                     st.sampled_from(['001号', '#DIV/0!', ' €  ', '百分比%', '０19', 'X<&>Y', 'a\nb']))
    @settings(max_examples=20, derandomize=True, deadline=None, database=None)
    @given(st.lists(st.lists(cell, min_size=1, max_size=8), min_size=1, max_size=12))
    def check(rows):
        p = tmp_path / 'table.xlsx'
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['header'])
        for row in rows:
            ws.append(row)
        ws['C2'].number_format = '0.00%'
        ws['H4'].number_format = '00000'
        wb.save(p)
        _comparison(p, monkeypatch)
    check()


def test_many_small_sheets_still_share_the_rectangle_limit(tmp_path, monkeypatch):
    p = tmp_path / 'total.xlsx'
    wb = openpyxl.Workbook()
    wb.active['E5'] = 'First'
    wb.create_sheet('B')['E6'] = 1
    wb.save(p)
    monkeypatch.setattr(sw, '_LITERAL_MIN_BYTES', 0, raising=False)
    monkeypatch.setattr(sw, 'MAX_WORKBOOK_RECT_CELLS', 50)
    with pytest.raises(ProgramError) as ex:
        _read(p)
    assert ex.value.details['workbook_rectangular_cells'] == 55


def _rate_book(tmp_path, observations):
    from bonus_agent.commission_sources import Catalog
    path = tmp_path / '样例.xlsx'
    book = openpyxl.Workbook()
    tab = book.active
    tab.title = '取值'
    tab.append(['基数', '数据'])
    for index, (value, fmt) in enumerate(observations, 2):
        tab.append([1000, value])
        tab[f'B{index}'].number_format = fmt
    book.save(path)
    catalog = Catalog([path])
    return catalog, next(iter(catalog.sheets.values()))


def _read_as_column(catalog, sheet, kind='number', default='raw'):
    from bonus_agent.adaptive_sources import read_datasets
    ds = dict(label='明细', rules=['r'], fields=dict(v=dict(kind=kind, nullable=False, unit=default)),
              grain=dict(kind='detail', keys=[], duplicates='error'),
              sources=[dict(sheet=sheet.id, header_row=1, columns={'v':'B'})])
    datasets, _ = read_datasets(catalog, dict(items=ds), period='2027-03')
    return [r.values['v'] for r in datasets['items'].rows]


def _read_as_award(catalog, sheet, kind):
    from bonus_agent.award_sources import bind
    data = bind(catalog, {sheet.id:dict(header=1, columns={'B':['数据', kind]})})
    return [r.values['B'] for r in data.datasets[sheet.id].rows]


@pytest.mark.parametrize('formulas', [True, False])
def test_formats_read_same_rate_across_real_sources(tmp_path, monkeypatch, formulas):
    from decimal import Decimal as D
    from bonus_agent.adaptive_sources import read_parameters

    rows = [(.05,'0.00%'), (5,'0"%"'), (5,r'0\%'), ('5%','0%'), (5,'#,##0.0" ％"'),
            (.05,'[Red]0.0%'), (5,'0"%"_);(0"%")'), (5,'0"%"'), (.05,'0%')]
    if formulas:
        rows += [('=A2/200','0"%"'), ('=A2/20000','0.00%')]
    monkeypatch.setattr(sw, '_LITERAL_MIN_BYTES', 0)
    cat, sh = _rate_book(tmp_path, rows)
    # Formatting never changes the underlying number used by formula dependencies.
    assert sh.literal(3, 2) == 5 and sh.literal(2, 2) == .05
    assert sh.preview_cell(3, 2) == '5%'
    if formulas:
        assert '待核验' in sh.preview_cell(len(rows)+1, 2)
    target = [D('.05')] * len(rows)
    for unit in ('percent', 'raw'):
        params = {f'p{i}':dict(kind='ratio', unit=unit, rules=['r'],
                               source=dict(sheet=sh.id, row=i, column='B'))
                  for i in range(2,len(rows)+2)}
        values, proof = read_parameters(cat, params)
        assert proof['p3']['raw'] == '5%' and proof['p3']['source'].endswith('!B3')
        assert list(values.values()) == target
        assert _read_as_column(cat, sh, 'ratio', unit) == target
    for kind in ('percent', 'number', 'mixed'):
        assert _read_as_award(cat, sh, kind) == target
    with pytest.raises(ProgramError, match='100'):
        _read_as_award(cat, sh, 'percent_points')
    with pytest.raises(ProgramError, match='!B2'):
        _read_as_column(cat, sh, 'money')


@pytest.mark.parametrize('value,fmt,expected', [
    (5, '0"（已达100%）"', '5'), (5, '0"不含税;折扣10%"', '5'), (5, '0_%;[Red]0%', '5'),
    (5, '0*%', '5'), (5, '0;0%;0;@"%"', '5'), (5, r'0\;0;0%', '5'),
    (-5, '0.00%;[Red](0)', '-5'), (-5,'0;[Red](0"%")', '-.05'),
    (.05,'[<1]0.0%;0"%"', '.05'), (5,'[<1]0.0%;0"%"', '.05'),
    (5,'[Blue][>=10]0%;[Red][<0]0;0"%"', '.05'),
    (.05, '0%"（目标100%）"', '.05'), (50,'#,##0"‰"', '.05'),
    (50,r'#,##0\‰', '.05'), (50,'0‰', '.05'), ('5', '0.00%', '5'),
    ('5％', '0.00%', '.05'), (5, 'General', '5')
])
def test_numeric_format_respects_active_section_and_ignores_descriptions(tmp_path, value, fmt, expected):
    from decimal import Decimal as D
    cat, sh = _rate_book(tmp_path, [(value,fmt)])
    assert _read_as_column(cat, sh) == [D(expected)]
    assert _read_as_award(cat, sh, 'number') == [D(expected)]
    if expected in ('-5','5') and not isinstance(value, str):
        assert _read_as_column(cat, sh, 'money') == [D(expected)]


def test_number_format_preserves_units_and_raw_formula_dependencies(tmp_path):
    from decimal import Decimal as D, localcontext
    from bonus_agent.commission_sources import Sheet
    cat, sh = _rate_book(tmp_path, [(5,'0"%"'),('=B2*2','General'),('=B2/100','0.0%')])
    assert _read_as_column(cat, sh) == [D('.05'), D(10), D('.05')]
    # A three-digit context and two displayed decimals cannot change the basis.
    with localcontext() as ctx:
        ctx.prec = 3
        rate = D('.123456789012345678901234567890123')
        sh = Sheet('S','f','s',[(rate,)],{(1,1):'0.00%'})
        assert sh.literal(1,1,display=True) == '12.345678901234567890123456789012300%'


@pytest.mark.parametrize('fmt', ['0%%', '0.0%"%"', '0,%"税"', '0"‰"%'])
def test_unclear_format_blocks_only_demanded_cell_with_actionable_location(tmp_path, fmt):
    cat, sh = _rate_book(tmp_path, [(5,fmt)])
    sh.profile()
    assert sh.literal(2,2) == 5
    assert '待核验' in sh.preview_cell(2,2)
    for read in (_read_as_column, lambda c,s:_read_as_award(c,s,'number')):
        with pytest.raises(ProgramError) as ex:
            read(cat,sh)
        assert ex.value.location.endswith('取值!B2')
        assert ex.value.details['failure_code'] == 'source_number_format'
        assert ex.value.details['actual_format'] == fmt
        assert '5%' in str(ex.value)
