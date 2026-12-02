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
