"""Reference isolation is source-backed, reversible and never deletes originals."""
from pathlib import Path
from hashlib import sha256

import pytest
from openpyxl import Workbook,load_workbook

from bonus_agent.material_roles import (reference_file_report,isolate_reference_material,
    active_material_paths,material_role_report,validate_role_inputs,confirm_changed_input,role_source_digest)


def mixed(root):
    root.mkdir(parents=True,exist_ok=True)
    p=root/'参考答案-混合材料.xlsx'
    w=Workbook();s=w.active;s.title='提成奖核算底稿'
    s.append(['订单号','原始销售额','计奖基数','额外结果'])
    s.append(['A',100,'=B2*2',200])
    s=w.create_sheet('人员汇总');s.append(['员工','应发金额']);s.append(['甲',200])
    s=w.create_sheet('历史交易');s.append(['月份','订单编号','金额']);s.append(['2026-01','H',25])
    w.save(p);w.close();return p


def test_confirmed_raw_view_preserves_physical_literals_and_excludes_actual_answer(tmp_path):
    p=mixed(tmp_path/'materials');before=p.read_bytes();report=reference_file_report(p)
    original_digest=role_source_digest(tmp_path,material_role_report(tmp_path))
    assert report and report['sha256']==sha256(before).hexdigest()
    rows=report['raw_candidates']
    assert {x['column'] for x in rows if x['sheet']=='提成奖核算底稿'}=={'A','B'}
    assert not [x for x in rows if x['sheet']=='人员汇总']
    record=isolate_reference_material(tmp_path,report,'raw_view',[x['id'] for x in rows],by='本地测试财务')
    active=active_material_paths(tmp_path)
    assert [x.name for x in active]==[record['derived_file']]
    assert p.read_bytes()==before and (tmp_path/record['reference_archive']).read_bytes()==before
    w=load_workbook(active[0],data_only=False)
    try:
        assert w.sheetnames==['提成奖核算底稿','历史交易']
        assert w['提成奖核算底稿']['A2'].value=='A' and w['提成奖核算底稿']['B2'].value==100
        assert w['提成奖核算底稿']['C2'].value is None and w['提成奖核算底稿']['D2'].value is None
        assert not any(c.data_type=='f' for s in w for row in s for c in row)
    finally:w.close()
    assert not material_role_report(tmp_path)['reports']
    assert role_source_digest(tmp_path,material_role_report(tmp_path))==original_digest
    validate_role_inputs(tmp_path,active)
    with pytest.raises(ValueError,match='隔离'):validate_role_inputs(tmp_path,[p])


def test_local_reference_archive_cannot_be_explicit_agent_input(tmp_path):
    from types import SimpleNamespace
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.commission_sources import ChainError
    from bonus_agent.llm import FakeLLM
    p=mixed(tmp_path/'materials')
    record=isolate_reference_material(tmp_path,reference_file_report(p),'reference_only',[],by='finance')
    archive=tmp_path/record['reference_archive']
    llm=FakeLLM([]);llm.checker_llm=FakeLLM([])
    sc=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    with pytest.raises(ChainError,match='尚未发送模型请求'):
        run_agent(llm,[archive],tmp_path/'out',scenario=sc,period='2026-09')
    assert not llm.calls and not llm.checker_llm.calls


def test_changed_view_does_not_reuse_stale_role_or_old_approval(tmp_path):
    p=mixed(tmp_path/'materials');r=reference_file_report(p)
    first=isolate_reference_material(tmp_path,r,'raw_view',[r['raw_candidates'][0]['id']],by='finance')
    old=tmp_path/'materials'/first['derived_file'];old.write_bytes(b'changed view')
    state=material_role_report(tmp_path)
    assert state['stale'] and old not in active_material_paths(tmp_path)
    with pytest.raises(ValueError,match='变化'):validate_role_inputs(tmp_path,[old])
    second=isolate_reference_material(tmp_path,r,'raw_view',[r['raw_candidates'][0]['id']],by='finance')
    assert old.exists() and p.exists() and first['derived_file']!=second['derived_file']
    assert not material_role_report(tmp_path)['stale']
    assert [x.name for x in active_material_paths(tmp_path)]==[second['derived_file']]


def test_reference_only_keeps_original_and_does_not_confuse_historical_paid_table(tmp_path):
    p=mixed(tmp_path/'materials')
    ordinary=tmp_path/'materials'/'历史支付台账.xlsx';w=Workbook();w.active.title='人员汇总'
    w.active.append(['编号','实发金额']);w.active.append(['A',100]);w.save(ordinary);w.close()
    assert reference_file_report(ordinary) is None
    report=reference_file_report(p)
    old_digest=role_source_digest(tmp_path,material_role_report(tmp_path))
    with pytest.raises(ValueError):isolate_reference_material(tmp_path,report,'raw_view',['invented'],by='finance')
    record=isolate_reference_material(tmp_path,report,'reference_only',[],by='finance')
    assert p.is_file() and record['model_access']=='none'
    assert active_material_paths(tmp_path)==[ordinary]
    # A corrected business-only original requires a new explicit decision.
    w=Workbook();w.active.append(['原始订单','金额']);w.active.append(['A',100]);w.save(p);w.close()
    stale=material_role_report(tmp_path)['stale'];assert len(stale)==1
    assert role_source_digest(tmp_path,material_role_report(tmp_path))!=old_digest
    from bonus_agent.recovery import fingerprint
    confirm_changed_input(tmp_path,p.name,'raw_original',fingerprint(stale[0]),by='finance')
    assert not material_role_report(tmp_path)['stale'] and p in active_material_paths(tmp_path)


def test_incomplete_confirmation_record_blocks_use(tmp_path):
    p=mixed(tmp_path/'materials')
    records=tmp_path/'material_view_records';records.mkdir();(records/'broken.json').write_text('{',encoding='utf8')
    assert material_role_report(tmp_path)['errors']
    with pytest.raises(ValueError,match='记录'):validate_role_inputs(tmp_path,[p])
