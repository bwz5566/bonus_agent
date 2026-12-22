from bonus_agent.case_preflight import check_period_settings, settings_explanation
from bonus_agent.case_preflight import possible_reference_outputs


def test_reference_role_requires_real_output_headers_and_blocks_before_model(tmp_path):
    from types import SimpleNamespace
    import pytest
    from openpyxl import Workbook
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.commission_sources import ChainError
    from bonus_agent.llm import FakeLLM
    materials=tmp_path/'materials';materials.mkdir();path=materials/'虚构期望结果.xlsx'
    wb=Workbook();ws=wb.active;ws.title='人员汇总';ws.append(['员工编号','应发金额']);ws.append(['A',100]);wb.save(path);wb.close()
    evidence=possible_reference_outputs([path]);assert evidence and evidence[0]['evidence']
    other=materials/'参考答案-原表.xlsx';wb=Workbook();wb.active.append(['商品编号','数量']);wb.save(other);wb.close()
    assert not possible_reference_outputs([other])
    llm=FakeLLM([]);llm.checker_llm=FakeLLM([]);sc=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None)
    with pytest.raises(ChainError,match='本轮尚未发送模型请求'):
        run_agent(llm,[materials],tmp_path/'out',scenario=sc,period='2027-01')
    assert not llm.calls and not llm.checker_llm.calls


def test_direct_runner_uses_same_actual_period_preflight_as_web(tmp_path):
    from types import SimpleNamespace
    import pytest
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.commission_sources import ChainError
    from bonus_agent.llm import FakeLLM
    mats=tmp_path/'materials';mats.mkdir();(mats/'rules.md').write_text('核算期间：2027年1月至3月。',encoding='utf8')
    llm=FakeLLM([]);llm.checker_llm=FakeLLM([]);sc=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None,use_memory=True)
    report=check_period_settings(mats,{'period':'2027-01','scenario':'fictional','memory':True},require_period=True)
    with pytest.raises(ChainError) as exc:run_agent(llm,[mats],tmp_path/'out',scenario=sc,period='2027-01')
    assert report['signature'] in str(exc.value) and '操作设置问题' in str(exc.value)
    assert not llm.calls


def test_explicit_period_not_ledger_history_or_rule_validity(tmp_path):
    (tmp_path / '2027年1-12月历史.txt').write_text('数据覆盖2027年1–12月。制度适用于2027全年。示例：核算期间为2027-01。', encoding='utf-8')
    meta = {'period': '2027-03', 'scenario': 's', 'memory': False}
    assert check_period_settings(tmp_path, meta) is None
    path = tmp_path / '本次说明.md'
    path.write_text('原始数据保留历史。\n本批核算期间为2027年1–3月。', encoding='utf-8')
    report = check_period_settings(tmp_path, meta)
    assert report['declared'] == ['2027Q1'] and report['selected'] == '2027-03'
    assert report['sources'] == [{'file': path.name, 'where': '第2行', 'period': '2027Q1', 'quote': '本批核算期间为2027年1–3月'}]
    assert '历史计算依据' in settings_explanation(report)
    assert check_period_settings(tmp_path, {**meta, 'period': '2027Q1'}) is None
    assert check_period_settings(tmp_path, {**meta, 'period': '2027-01~2027-03'}) is None
    assert check_period_settings(tmp_path, {})['selected'] == ''


def test_conflicting_material_declarations_keep_both_actual_locations_and_rebind_confirmation(tmp_path):
    from openpyxl import Workbook
    p = tmp_path / '核算说明.xlsx'
    wb = Workbook()
    wb.active.title = '核算信息'
    wb.active.append(['核算期间', '2028-02'])
    wb.save(p)
    p2 = tmp_path / '说明.md'
    p2.write_text('核算期间：2028-01。', encoding='utf-8')
    meta = {'period': '2028-02', 'scenario': 's', 'memory': True}
    report = check_period_settings(tmp_path, meta)
    assert report['declared'] == ['2028-01', '2028-02']
    msg = settings_explanation(report)
    assert all(s in msg for s in ('核算说明.xlsx', '核算信息!A1', '说明.md', '第1行', '也不相同', '开启场景记忆'))
    # The confirmation is not transferable to modified inputs/settings.
    assert report['signature'] != check_period_settings(tmp_path, {**meta, 'memory': False})['signature']
    p2.write_text('核算期间：2028-01。\n新增口径说明。', encoding='utf-8')
    assert report['signature'] != check_period_settings(tmp_path, meta)['signature']


def test_same_size_and_timestamp_do_not_authorize_an_old_period(tmp_path):
    import os
    path = tmp_path / '说明.md'
    meta = {'period': '2026-09'}
    path.write_text('核算期间：2026-09。', encoding='utf8')
    marker = path.stat()
    assert check_period_settings(tmp_path, meta) is None
    path.write_text('核算期间：2026-08。', encoding='utf8')
    os.utime(path, ns=(marker.st_atime_ns, marker.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (marker.st_size, marker.st_mtime_ns)
    report = check_period_settings(tmp_path, meta)
    assert report and report['declared'] == ['2026-08']
    assert '2026-08' in report['sources'][0]['quote']


def test_cached_period_evidence_is_isolated_and_transient_errors_do_not_stick(tmp_path, monkeypatch):
    from bonus_agent import case_preflight as pf
    path = tmp_path / '指引.md'
    path.write_text('核算期间：2026-08。', encoding='utf8')
    real = pf.parse_any
    calls = []

    def read(p):
        calls.append(p)
        if len(calls) == 1:
            raise PermissionError('temporary')
        return real(p)

    monkeypatch.setattr(pf, 'parse_any', read)
    meta = {'period': '2026-09'}
    assert check_period_settings(tmp_path, meta) is None
    report = check_period_settings(tmp_path, meta)
    assert report and report['declared'] == ['2026-08']
    report['sources'][0]['period'] = '2026-09'
    assert check_period_settings(tmp_path, meta)['declared'] == ['2026-08']
    assert len(calls) == 2


def test_replaced_material_cannot_poison_its_previous_declaration(tmp_path, monkeypatch):
    from bonus_agent import case_preflight as pf
    path = tmp_path / '口径.md'
    path.write_text('核算期间：2026-08。', encoding='utf8')
    meta = {'period': '2026-09'}
    real = pf.parse_any
    calls = []

    def read(p):
        calls.append(p)
        doc = real(p)
        if len(calls) == 1:
            p.write_text('核算期间：2026-07。', encoding='utf8')
        return doc

    monkeypatch.setattr(pf, 'parse_any', read)
    assert check_period_settings(tmp_path, meta)['declared'] == ['2026-07']
    assert len(calls) == 2
    path.write_text('核算期间：2026-08。', encoding='utf8')
    assert check_period_settings(tmp_path, meta)['declared'] == ['2026-08']


def test_period_cannot_reference_different_caller_supplied_inputs(tmp_path):
    import pytest
    from bonus_agent import case_preflight as pf
    path = tmp_path / '制度.md'
    path.write_text('核算期间：2026-08。', encoding='utf8')
    with pytest.raises(ValueError, match='原件记录不一致'):
        pf.check_period_files([path], {'period': '2026-09'}, hashes={path.name: '0' * 64})
    missing = tmp_path / '另一个文件.md'
    with pytest.raises(pf.PeriodMaterialChanged, match='已不在原位置'):
        pf.check_period_files([missing], {'period': '2026-09'}, hashes={missing.name: '0' * 64})


def test_bounded_period_reader_ignores_bad_dimensions_and_cached_formulas(tmp_path, monkeypatch):
    from zipfile import ZipFile
    from openpyxl import Workbook
    from bonus_agent import source_workbook as sw
    from bonus_agent.case_preflight import check_period_files
    original = tmp_path / '说明.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = '口径'
    sheet['A1'] = '销售明细'
    sheet['B2'], sheet['C2'] = '核算期间', '2028-02'
    sheet['D2'], sheet['E2'] = '核算期间', '="2028-05"'
    sheet['AN8'] = '本批计算期间为2028-03。'
    sheet['AO8'], sheet['A9'] = '结算期间为2028-04。', '核算期间为2028-06。'
    book.save(original)
    bad = tmp_path / '错标范围.xlsx'
    with ZipFile(original) as src, ZipFile(bad, 'w') as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == 'xl/worksheets/sheet1.xml':
                assert b'A1:AO9' in data
                data = data.replace(b'A1:AO9', b'A1:A1').replace(b'</f><v></v>', b'</f><v>202805</v>')
            dst.writestr(name, data)
    meta = {'period':'2028-01'}
    monkeypatch.setattr(sw, '_LITERAL_MIN_BYTES', 1)
    found = check_period_files([bad], meta)
    assert found['declared'] == ['2028-02', '2028-03']
    assert [r['where'] for r in found['sources']] == ['口径!B2:C2', '口径!AN8']
    def unsupported(_):
        raise AttributeError('old reader')
    monkeypatch.setattr(sw, '_physical_book', unsupported)
    assert check_period_files([original], meta)['declared'] == found['declared']


def test_continuous_changes_never_get_a_period_confirmation(tmp_path, monkeypatch):
    import pytest
    from bonus_agent import case_preflight as pf
    source = tmp_path / "规则.md"
    source.write_text("核算期间：2028-03。", encoding="utf8")
    reader = pf.parse_any
    def changing(path):
        doc = reader(path)
        with path.open('a', encoding='utf8') as f:
            f.write(' ')
        return doc
    monkeypatch.setattr(pf, "parse_any", changing)
    with pytest.raises(pf.PeriodMaterialChanged, match="文件保存完成") as problem:
        check_period_settings(tmp_path, {"period": "2028-01"})
    assert problem.value.owner == "scope_mapping"


def test_unreadable_files_do_not_create_an_invented_period_conflict(tmp_path):
    (tmp_path / '旧损坏.xlsx').write_bytes(b'not a workbook')
    assert check_period_settings(tmp_path, {'period': '2028-01'}) is None


def test_required_period_without_a_material_declaration_still_needs_settings(tmp_path):
    (tmp_path / '制度.md').write_text('按实际销售金额计算。', encoding='utf-8')
    report = check_period_settings(tmp_path, {}, require_period=True)
    assert report['selected'] == '' and report['declared'] == []
    text = settings_explanation(report)
    assert '尚未填写核算期间' in text and '材料中未找到明确的本次核算期间' in text
    assert check_period_settings(tmp_path, {'period': '2028-04'}, require_period=True) is None
