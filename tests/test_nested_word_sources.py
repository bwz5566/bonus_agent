"""Real nested Word structures must not turn into incomplete rule sources."""
from pathlib import Path

from docx import Document
from hypothesis import given, settings, strategies as st
import pytest

from bonus_agent.commission_sources import Catalog
from bonus_agent.parsing.docs import parse_docx


def write_wrapped_policy(path, values):
    doc = Document()
    doc.add_paragraph('制度正文')
    outer = doc.add_table(rows=1, cols=1)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = '第一部分：资格条件'
    for i, value in enumerate(values):
        cell.add_paragraph(f'第{i+1}组独立标准')
        table = cell.add_table(rows=3, cols=3)
        table.cell(0, 0).text = '类别'
        table.cell(0, 1).text = '条件'
        table.cell(0, 2).text = '金额（元）'
        table.cell(1, 0).merge(table.cell(2, 0)).text = f'类型{i}'
        table.cell(1, 1).text = '普通'
        table.cell(2, 1).text = '特殊'
        table.cell(1, 2).text = str(value)
        table.cell(2, 2).text = str(value + 1)
    cell.add_paragraph('末尾：全部结果须审批')
    doc.save(path)


def test_layout_wrapper_keeps_each_nested_table_and_text_in_order(tmp_path):
    path = tmp_path / 'rules.docx'
    write_wrapped_policy(path, [137, 283])
    parsed = parse_docx(path)
    tables = [b for b in parsed.blocks if b.kind == 'table']
    assert len(tables) == 2
    assert tables[0].cells == [['类别', '条件', '金额（元）'], ['类型0', '普通', '137'], ['类型0', '特殊', '138']]
    assert [b.text for b in parsed.blocks if b.kind == 'text'] == [
        '制度正文', '第一部分：资格条件', '第1组独立标准', '第2组独立标准', '末尾：全部结果须审批']
    assert parsed.blocks.index(tables[0]) < parsed.blocks.index(tables[1])
    cat = Catalog([path])
    assert len(cat.tables) == 2
    first, second = cat.tables.values()
    assert first.cell(2, 3) == '137' and second.cell(3, 3) == '284'
    assert first.location(2, 3) != second.location(2, 3)
    assert '表' in first.location(2, 3) and '行' in first.location(2, 3)


@given(st.lists(st.integers(min_value=0, max_value=1000000), min_size=1, max_size=5))
@settings(max_examples=15, deadline=None)
def test_nested_native_amounts_roundtrip(values):
    # A fresh document per example; no learned rate or layout business names.
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'nested.docx'
        write_wrapped_policy(path, values)
        cat = Catalog([path])
        actual = [(int(t.cell(2, 3)), int(t.cell(3, 3))) for t in cat.tables.values()]
        assert actual == [(v, v + 1) for v in values]
        assert len({t.location(2, 3) for t in cat.tables.values()}) == len(values)


def test_multicell_nested_table_preserves_outer_rows_without_duplication(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=2, cols=2)
    outer.cell(0, 0).text = '分组'
    outer.cell(0, 1).text = '规则'
    outer.cell(1, 0).text = '甲'
    c = outer.cell(1, 1)
    c.text = '独立规定'
    child = c.add_table(rows=2, cols=2)
    child.cell(0, 0).text, child.cell(0, 1).text = '档位', '固定金额'
    child.cell(1, 0).text, child.cell(1, 1).text = 'A', '321'
    p = tmp_path / 'multi.docx'; doc.save(p)
    cat = Catalog([p]); tables = list(cat.tables.values())
    assert len(tables) == 2
    assert tables[0].cell(2, 1) == '甲' and tables[0].cell(2, 2).strip() == '独立规定'
    assert tables[1].cell(2, 2) == '321'


def test_ordinary_word_coordinates_remain_compatible(tmp_path):
    doc = Document(); doc.add_paragraph('旧合同兼容')
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = '甲', '乙'
    table.cell(1, 0).text, table.cell(1, 1).text = '丙', '0.25'
    p = tmp_path / 'simple.docx'; doc.save(p)
    cat = Catalog([p]); t = cat.tables['T1']
    assert cat.blocks['R1'] == {'file': p.name, 'where': '1', 'text': '旧合同兼容'}
    assert t.location(2, 2) == f'{p.name}/P2.T2.R2.C2'
    assert t.cell(2, 2) == '0.25'
