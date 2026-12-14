"""场景：场景包查找、输入模板检查、场景记忆、编制时交给智能体的场景信息、发布规则版本（含验收）、按版本计算，以及网页上的三种用法。
所有数据都是仓库里的合成样例（evals/cases/syn_acceptance），不含任何公司的规则。"""
import json
import shutil
import sys
from pathlib import Path

import openpyxl
import pytest
import yaml

from bonus_agent.scenarios import BUILTIN, Registry, ScenarioError, load_scenario
from bonus_agent.scenarios import releases as rl
from bonus_agent.scenarios.context import prepare
from bonus_agent.scenarios.inputs import check_inputs, template_text
from bonus_agent.scenarios.memory import ScenarioMemory, answer_text

CASE = Path(__file__).parent.parent / "evals" / "cases" / "syn_acceptance"
sys.path.insert(0, str(CASE))
import run_case  # noqa: E402

EXPECTED = CASE / "expected" / "05_期望奖金结果.xlsx"

INPUTS = [
    {"name": "员工", "columns": [{"name": "employee_id", "aliases": ["工号"]}, {"name": "group_id"},
                                {"name": "join_date", "type": "date"}]},
    {"name": "销售明细", "aliases": ["销售"], "columns": [
        {"name": "sales_id", "nonblank": True}, {"name": "sales_amount", "type": "number"},
        {"name": "cost_amount", "type": "number"}]},
    {"name": "预算", "required": False, "columns": [{"name": "budget", "type": "number"}]},
]


def make_pack(root: Path, sid="demo_quarter", acceptance=True, **extra) -> Path:
    d = root / sid
    (d / "acceptance").mkdir(parents=True)
    # This fixture deliberately exercises pre-existing free-author templates.
    # New formal author cases are separately tested on the adaptive route.
    spec = {"id": sid, "name": "季度奖金（示例）", "description": "合成样例的季度、过程、年度奖金", "execution":"generic", "inputs": INPUTS, **extra}
    if acceptance:
        shutil.copy(run_case.XLSX, d / "acceptance" / "业务输入.xlsx")
        shutil.copy(EXPECTED, d / "acceptance" / "期望结果.xlsx")
        spec["acceptance"] = [{"id": "样例", "data": ["acceptance/业务输入.xlsx"], "expected": "acceptance/期望结果.xlsx"}]
    (d / "scenario.yaml").write_text(yaml.safe_dump(spec, allow_unicode=True), encoding="utf-8")
    (d / "guide.md").write_text("# 示例场景说明\n\n季度奖按销售净额计提。\n", encoding="utf-8")
    return d


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.delenv("BONUS_SCENARIO_DIRS", raising=False)
    monkeypatch.delenv("BONUS_SCENARIO_HOME", raising=False)
    make_pack(tmp_path / "scen")
    return Registry([tmp_path / "scen"])


# ---------------- 场景包 ----------------
def test_builtin_skeletons_have_no_rules():
    ids = {sc.id for sc in Registry(home="/nonexistent").list()}
    assert {"sales_commission", "eng_dev_bonus", "annual_bonus"} <= ids
    for d in BUILTIN.iterdir():
        sc = load_scenario(d)
        assert not sc.guide_text() and not sc.inputs and not sc.acceptance     # 仓库里不放公司的规则


def test_local_pack_overrides_builtin_and_home_is_local(tmp_path, monkeypatch):
    monkeypatch.delenv("BONUS_SCENARIO_DIRS", raising=False)
    monkeypatch.delenv("BONUS_SCENARIO_HOME", raising=False)
    make_pack(tmp_path / "scen", "sales_commission", acceptance=False)
    reg = Registry([tmp_path / "scen"])
    sc = reg.get("sales_commission")
    assert sc.dir == (tmp_path / "scen" / "sales_commission").resolve() and sc.inputs
    assert reg.home == tmp_path / "scen" and reg.data_dir("sales_commission") == tmp_path / "scen" / "sales_commission"
    monkeypatch.setenv("BONUS_SCENARIO_DIRS", str(tmp_path / "env"))
    make_pack(tmp_path / "env", "sales_commission", acceptance=False, name="环境变量里的")
    assert Registry([tmp_path / "scen"]).get("sales_commission").name == "环境变量里的"     # 环境变量的目录最先


def test_scoped_commission_isolates_memory_and_rules_without_renaming_original_sources(tmp_path,monkeypatch):
    from bonus_agent.scenarios.context import prepare_author_case
    from bonus_agent.scenarios.scope import scope_note
    monkeypatch.delenv("BONUS_SCENARIO_DIRS",raising=False);monkeypatch.delenv("BONUS_SCENARIO_HOME",raising=False)
    root=tmp_path/'scenarios';pack=make_pack(root,'sales_commission',acceptance=False,execution='adaptive',
        name='提成奖金计算',organization_scope='第三事業群',award_name='提成奖')
    registry=Registry([root]);sc=registry.get('sales_commission')
    assert sc.name=='提成奖金计算' and sc.display_name=='第三事业群提成奖'
    legacy=registry.data_dir(sc.id);(legacy/'adaptive_memory.json').write_text('legacy memory not scoped','utf8')
    current=tmp_path/'实际制度.md';current.write_text('# 第三事业群激励制度\n不同部门的提成规则各自定义。\n其他事业群的示例不能作为本案规则。','utf8')
    scene=prepare_author_case(registry,sc.id,[current],tmp_path/'new',period='2027-01',use_memory=True)
    assert scene.business_scope=={'organization':'第三事业群','award':'提成奖','mode':'configured'}
    assert scene.files[0].name=='场景说明（提成奖金计算）.md' # material/confirmation identity is unchanged
    assert scene.memory_store==registry.state_dir(sc.id)/'adaptive_memory.json' and scene.memory_store.parent!=legacy
    assert scene.rule_store.parent.parent==registry.state_dir(sc.id) and not scene.memory_store.exists()
    assert '不得把一个部门的规则默认扩展' in scope_note(scene.business_scope)
    # Changing a shared scene's configured organization creates a different
    # state namespace; it never inherits the previous organization's memory.
    old_namespace=registry.state_dir(sc.id)
    metadata=yaml.safe_load((pack/'scenario.yaml').read_text('utf8'));metadata['organization_scope']='第二事业群'
    (pack/'scenario.yaml').write_text(yaml.safe_dump(metadata,allow_unicode=True),'utf8')
    assert registry.state_dir(sc.id)!=old_namespace
    assert not registry.state_dir(sc.id).exists()


def test_explicit_other_group_material_cannot_use_configured_third_group_guides(tmp_path,monkeypatch):
    from bonus_agent.scenarios.context import prepare_author_case
    monkeypatch.delenv("BONUS_SCENARIO_DIRS",raising=False);monkeypatch.delenv("BONUS_SCENARIO_HOME",raising=False)
    root=tmp_path/'scenarios';make_pack(root,'sales_commission',acceptance=False,execution='adaptive',
        organization_scope='第三事业群',award_name='提成奖')
    registry=Registry([root]);other=tmp_path/'真实规则.md';other.write_text('# 第二事業群提成制度\n按交付件数计奖。','utf8')
    with pytest.raises(ScenarioError,match='第二事业群'):
        prepare_author_case(registry,'sales_commission',[other],tmp_path/'wrong',period='2027-01')
    assert not (registry.data_dir('sales_commission')/'staged').exists()
    with pytest.raises(ScenarioError,match='仅适用'):
        prepare_author_case(registry,'sales_commission',[],tmp_path/'wrong2',organization_scope='第二事业群')
    independent=prepare_author_case(registry,'department_commission',[other],tmp_path/'proper',period='2027-01',
        organization_scope='第二事业群/工程部',use_memory=True)
    assert independent.business_scope=={'organization':'第二事业群/工程部','award':'提成奖','mode':'independent'}
    assert independent.files==[] and independent.supplements==[] and independent.rule_store is None
    assert independent.memory_store is None and not independent.use_memory
    inferred=prepare_author_case(registry,'department_commission',[other],tmp_path/'inferred',period='2027-01')
    assert inferred.business_scope['organization']=='第二事业群'
    with pytest.raises(ScenarioError,match='填写本案实际'):
        prepare_author_case(registry,'department_commission',[],tmp_path/'unknown')


def test_organization_scope_normalizes_group_variants_and_respects_explicit_departments(tmp_path):
    from bonus_agent.scenarios.scope import normalize_organization,validate_organization_materials
    assert normalize_organization('第３事業群 / 工程部')=='第三事业群/工程部'
    shared=tmp_path/'第三事业群与第四事业群联合提成制度.md'
    shared.write_text('# 第3事业群与第四事业群联合提成制度\n共同适用条款与专属条款均单独列示。','utf8')
    validate_organization_materials('第三事业群',[shared])
    wrong=tmp_path/'部门制度.md';wrong.write_text('# 第三事业群提成奖\n适用范围：第三事业群/生产部\n本期奖金按实际制度核算。','utf8')
    validate_organization_materials('第三事业群',[wrong])  # broad group must retain department conditions
    with pytest.raises(ValueError,match='生产部'):
        validate_organization_materials('第三事业群/工程部',[wrong])
    with pytest.raises(ValueError,match='生产部'):
        validate_organization_materials('工程部',[wrong])
    validate_organization_materials('第3事业群/生产部',[wrong])
    separate=tmp_path/'另一事业群制度.md';separate.write_text('# 第三事业群与第四事业群联合制度\n适用范围：第四事业群','utf8')
    with pytest.raises(ValueError,match='第四事业群'):
        validate_organization_materials('第三事业群',[separate])


def test_business_scope_keeps_unlabelled_current_supporting_materials_but_not_other_orgs(tmp_path):
    from bonus_agent.scenarios.scope import validate_organization_materials,scope_note,scope_record
    table_note=tmp_path/'本批取数说明.md';table_note.write_text('预算数据按月份列与实际区域关联。缺失值保留为空。','utf8')
    assert validate_organization_materials('第三事业群',[table_note])==[]
    note=scope_note(scope_record('第三事业群','提成奖','configured'))
    assert '没有组织标注不等于另一组织的制度' in note and '不得把一个部门的规则默认扩展' in note and '跨案复用必须核对' in note
    foreign=tmp_path/'第四事业群提成制度.md';foreign.write_text('# 第四事业群提成制度\n本期按人员核算。','utf8')
    with pytest.raises(ValueError,match='第四事业群'):
        validate_organization_materials('第三事业群',[table_note,foreign])


def test_organization_scope_is_bound_to_review_and_financial_contract_identity():
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.adaptive_source_semantics import source_rule_review_instructions
    from bonus_agent.commission_chain import ADAPTIVE_MODE,source_binding_epoch,basis_contract_digest
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.scenarios.scope import scope_record
    first=scope_record('第三事业群','提成奖','configured');second=scope_record('第二事业群','提成奖','configured')
    state={'mode':ADAPTIVE_MODE,'files':{},'period':'202701','business_scope':first}
    other={**state,'business_scope':second}
    assert source_binding_epoch(state)!=source_binding_epoch(other)
    assert basis_contract_digest(state)!=basis_contract_digest(other)
    seen={}
    def request(task,data,prompt,validate,**kwargs):
        seen.update(data=data,prompt=prompt,kwargs=kwargs);return {}
    compiler=AdaptiveCompiler(Catalog([]),'202701',request,lambda *args:None,state)
    compiler.ask('adaptive/rules/current','scope_mapping',{'units':{}},'只抽取当前原文',lambda v:None)
    assert seen['data']['business_scope']==first and '第三事业群' in seen['prompt']
    assert '不同部门' in source_rule_review_instructions(seen['data'])


def test_bad_packs_and_ids_are_reported(tmp_path, reg):
    with pytest.raises(ScenarioError, match="没有场景 nope"):
        reg.get("nope")
    with pytest.raises(ScenarioError):
        reg.get("../etc")
    d = tmp_path / "scen" / "wrong"
    d.mkdir()
    (d / "scenario.yaml").write_text("id: other\nname: x\n", encoding="utf-8")
    with pytest.raises(ScenarioError, match="目录名"):
        reg.get("wrong")
    (d / "scenario.yaml").write_text("id: wrong\nname: x\nformula: 1\n", encoding="utf-8")
    with pytest.raises(ScenarioError, match="formula"):          # 不认识的字段直接报错
        reg.get("wrong")
    sc = make_pack(tmp_path / "s2", "with_bad_case", acceptance=False)
    assert reg.get("demo_quarter").file("acceptance/业务输入.xlsx").exists()
    with pytest.raises(ScenarioError, match="越界"):
        load_scenario(sc).file("../../x")


# ---------------- 输入模板 ----------------
def _book(path: Path, sheets: dict[str, list[list]]) -> Path:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.save(path)
    return path


def test_input_template_passes_on_conforming_data(reg):
    rep = check_inputs(reg.get("demo_quarter"), [run_case.XLSX])
    assert rep.ok, rep.text()
    assert set(rep.found) == {"员工", "销售明细"} and "预算" not in rep.found
    assert any("可以不提供" in f.text for f in rep.findings)          # 可选表没给：只提醒
    assert any("不在输入模板里" in f.text for f in rep.findings)
    assert "列：employee_id（文字）" in template_text(reg.get("demo_quarter"))


def test_input_template_reports_missing_tables_columns_and_bad_values(tmp_path, reg):
    f = _book(tmp_path / "本期.xlsx", {
        "人员": [["工号", "group_id"], ["E1", "G1"], ["E2", "G1"]],                          # 按列名认出“员工”；缺 join_date
        "销售": [["sales_id", "sales_amount", "cost_amount"], ["S1", "1,000", 3], [None, "待定", 2], ["S3", 5, 1]],
    })
    rep = check_inputs(reg.get("demo_quarter"), [f])
    text = rep.text()
    assert not rep.ok
    assert "员工：缺少列「join_date」" in text
    assert "sales_amount」应为数字，有 1 行不是：第 3 行「待定」" in text     # 千分位逗号算数字
    assert "sales_id」必须填写，有 1 行为空（第 3 行）" in text
    assert "人员" in rep.found["员工"] and "employee_id" not in text.split("缺少列")[-1]   # 别名“工号”认得


def test_input_template_missing_required_table(tmp_path, reg):
    f = _book(tmp_path / "x.xlsx", {"别的": [["a", "b"], [1, 2]]})
    rep = check_inputs(reg.get("demo_quarter"), [f])
    assert [x.table for x in rep.errors] == ["员工", "销售明细"]


# ---------------- 场景记忆 ----------------
def test_memory_keeps_latest_answer_per_question(tmp_path):
    mem = ScenarioMemory(tmp_path / "memory.yaml")
    qs = [{"id": "q1", "text": "汇率用哪天的？", "options": ["月末", "月初"], "answer": 0},
          {"id": "q2", "text": "负数怎么办？", "answer": "照常冲减"},
          {"id": "q3", "text": "撤回的", "answer": "x", "withdrawn": "不需要了"},
          {"id": "q4", "text": "没答的", "answer": None}]
    assert mem.add_questions(qs, version="v1", source="案卷甲", by="财务甲") == 2
    assert [x["answer"] for x in mem.items()] == ["月末", "照常冲减"]
    mem.add_questions([{"text": "汇率用哪天的？ ", "answer": "月初"}], version="v2")
    items = mem.items()
    assert len(items) == 2 and items[0]["answer"] == "月初" and items[0]["version"] == "v2"
    assert "答：月初（v2）" in mem.brief()
    assert mem.remove([items[0]["id"]]) == 1 and len(mem.items()) == 1
    assert answer_text({"answer": "1", "options": ["a", "b"]}) == "b"


# ---------------- 编制：交给智能体的场景信息 ----------------
def test_prepare_stages_guide_as_material_and_briefs_agent(tmp_path, reg):
    m = tmp_path / "材料"
    m.mkdir()
    shutil.copy(run_case.XLSX, m / "业务输入.xlsx")
    reg.memory("demo_quarter").add_questions([{"text": "季度奖按什么口径？", "answer": "按销售净额"}], version="v1")
    s = prepare(reg, "demo_quarter", [m])
    assert s.files and s.files[0].name == "场景说明（季度奖金（示例））.md" and "季度奖按销售净额计提" in s.files[0].read_text(encoding="utf-8")
    assert "【场景】季度奖金（示例）" in s.brief and "【输入模板】" in s.brief and "全部符合" not in s.brief
    assert "按输入模板检查：0 个错误" in s.brief and "【场景记忆】" in s.brief and "按销售净额" in s.brief
    assert "【场景记忆】" not in prepare(reg, "demo_quarter", [m], use_memory=False).brief


def test_confirmed_batch_is_citable_only_for_exact_materials_and_period(tmp_path, reg):
    from bonus_agent.case import fingerprint, sha256

    material = tmp_path / "业务输入.xlsx"
    shutil.copy(run_case.XLSX, material)
    sc = reg.get("demo_quarter")
    original = prepare(reg, sc.id, [material])
    confirmation = sc.dir / "本批确认.md"
    confirmation.write_text("本批财务确认：未分配金额单列。", encoding="utf-8")
    configuration = sc.dir / "scenario.yaml"
    spec = yaml.safe_load(configuration.read_text(encoding="utf-8"))
    spec.update(outputs="汇总金额与未分配金额分别列示。", confirmed_batches=[{
        "period": "2026-09", "material_hashes": fingerprint([material, *original.files]),
        "document": confirmation.name, "document_sha256": sha256(confirmation),
    }])
    configuration.write_text(yaml.safe_dump(spec, allow_unicode=True), encoding="utf-8")

    matched = prepare(reg, sc.id, [material], period="2026-09", use_memory=False)
    assert confirmation in matched.files and confirmation.name in matched.brief
    assert confirmation.read_text(encoding="utf-8") in matched.brief
    output = next(p for p in matched.files if p.name.startswith("场景输出要求"))
    assert spec["outputs"] in output.read_text(encoding="utf-8") and output.name in matched.brief
    assert {confirmation, output} <= set(matched.supplements)
    from bonus_agent.registered_confirmations import verify_registrations,restore_registrations
    from bonus_agent.commission_sources import Catalog
    from bonus_core.engine.adaptive import ProgramError
    actual_files=[material,*matched.files];actual_hashes=fingerprint(actual_files)
    checked=verify_registrations(matched.registered_confirmations,actual_hashes,[material.name],'202609',{})
    assert checked[confirmation.name]['material_hashes']==spec['confirmed_batches'][0]['material_hashes']
    assert checked[confirmation.name]['raw_material_names']==[material.name]
    catalog=Catalog(actual_files);catalog.registered_confirmation_proofs=checked;saved={'registered_confirmation_proofs':checked}
    assert restore_registrations(catalog,saved,'202609')==checked
    with pytest.raises(ProgramError):restore_registrations(catalog,saved,'202608')
    bad={confirmation.name:{**checked[confirmation.name],'document_sha256':'0'*64}}
    with pytest.raises(ProgramError):restore_registrations(catalog,{'registered_confirmation_proofs':bad},'202609')
    assert confirmation not in prepare(reg, sc.id, [material], period="2026-08").files
    assert not prepare(reg, sc.id, [material], period="2026-08").registered_confirmations
    assert confirmation not in prepare(reg, sc.id, [material]).files
    assert confirmation not in prepare(reg, sc.id, [material, confirmation], period="2026-09").files
    confirmation.write_text("已被修改", encoding="utf-8")
    with pytest.raises(ScenarioError, match="确认"):
        prepare(reg, sc.id, [material], period="2026-09")


def test_playbook_goes_into_brief(tmp_path, reg):
    """场景目录里有 playbook.md（这类奖金固定的做法）：写进【做法】，并说明参数从材料读、和材料对不上以材料为准"""
    m = tmp_path / "材料"
    m.mkdir()
    shutil.copy(run_case.XLSX, m / "业务输入.xlsx")
    assert "【做法】" not in prepare(reg, "demo_quarter", [m]).brief
    sc = reg.get("demo_quarter")
    (sc.dir / "playbook.md").write_text("1. 明细汇总成对象\n2. 参考表按编号挂到对象上", encoding="utf-8")
    try:
        b = prepare(reg, "demo_quarter", [m]).brief
        assert "【做法】" in b and "参考表按编号挂到对象上" in b and "以材料为准" in b
    finally:
        (sc.dir / "playbook.md").unlink()


def test_agent_reads_scenario_guide_and_brief(tmp_path, reg):
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    m = tmp_path / "材料"
    m.mkdir()
    shutil.copy(run_case.XLSX, m / "业务输入.xlsx")
    llm = FakeLLM([json.dumps({"tool": "finish", "args": {"summary": "x"}})])
    llm.tool_mode = "json"
    run_agent(llm, [m], tmp_path / "out", scenario=prepare(reg, "demo_quarter", [m]), max_steps=2)
    task = next(x["content"] for x in llm.calls[0] if x["role"] == "user")
    assert "【场景】季度奖金（示例）" in task and "场景说明（季度奖金（示例））.md" in task and "季度奖按销售净额计提" in task


# ---------------- 发布与计算 ----------------
def confirmed_case(tmp_path) -> Path:
    from bonus_agent import review as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.case import confirm
    from bonus_agent.llm import FakeLLM
    from tests.test_syn_acceptance import _script
    out = tmp_path / "案卷"
    ar = run_agent(FakeLLM(_script()), [run_case.XLSX], out)
    assert ar.status == "OK"
    rv.mark(out, {r["key"]: (rv.OK, "") for r in rv.load(out)}, "财务甲")
    confirm(out, "财务甲", "样例", revisions=["QUARTER/R1", "QUARTER/R2"])
    return out


def test_publish_runs_acceptance_then_compute_reuses_version(tmp_path, reg):
    out = confirmed_case(tmp_path)
    qs = [{"id": "q1", "text": "过程奖按里程碑验收日期算吗？", "answer": "是"}]
    rel = rl.publish(reg, "demo_quarter", out / "template", "财务乙", "首版", source="案卷", questions=qs)
    assert rel.version == "v1" and rel.info["acceptance"][0]["ok"]
    assert (reg.data_dir("demo_quarter") / "releases" / "v1" / "release.yaml").exists()
    assert reg.memory("demo_quarter").items()[0]["answer"] == "是"
    v2 = rl.publish(reg, "demo_quarter", out / "template", "财务乙")
    assert v2.version == "v2"     # 只增不覆盖
    imp = v2.info["impact"][0]     # 和上一版比：同一套规则，验收数据上一分钱都不变
    assert imp["against"] == "v1" and imp["人员"]["changed"] == 0 and imp["对象"]["changed"] == 0 and imp["对象"]["total"] > 0
    assert [r.version for r in reg.releases("demo_quarter")] == ["v1", "v2"]
    # 计算：换了文件名的本期数据，按 v1 算（不调用大模型），与参考实现一致
    nxt = tmp_path / "本期" / "业务输入_10月.xlsx"
    nxt.parent.mkdir()
    shutil.copy(run_case.XLSX, nxt)
    c = rl.compute(reg, "demo_quarter", [nxt], tmp_path / "结果", "v1")
    ref = json.loads((CASE / "reference.json").read_text(encoding="utf-8"))
    assert run_case.diff_reference(c.results, ref) == [] and c.release.version == "v1"
    assert (tmp_path / "结果" / "run.json").exists() and "0 个错误" in (tmp_path / "结果" / "输入检查.txt").read_text(encoding="utf-8")
    assert rl.compute(reg, "demo_quarter", [nxt], tmp_path / "结果2").release.version == "v2"   # 不写版本用最新
    # 发布后的版本被改过：拒绝计算
    rules = next((reg.data_dir("demo_quarter") / "releases" / "v1").glob("rules_QUARTER.yaml"))
    rules.write_text("# 改过\n" + rules.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(Exception, match="被修改过"):
        rl.compute(reg, "demo_quarter", [nxt], tmp_path / "结果3", "v1")


def test_compute_blocks_on_input_errors(tmp_path, reg):
    out = confirmed_case(tmp_path)
    rl.publish(reg, "demo_quarter", out / "template", "财务乙")
    bad = _book(tmp_path / "坏.xlsx", {"员工": [["employee_id", "employee_name"], ["E1", "甲"]]})
    with pytest.raises(rl.InputError, match="缺少列「group_id」"):
        rl.compute(reg, "demo_quarter", [bad], tmp_path / "r")
    assert "错误" in (tmp_path / "r" / "输入检查.txt").read_text(encoding="utf-8")
    assert not list((tmp_path / "r").glob("result*.xlsx"))


def test_scoped_rule_publication_does_not_adopt_old_unscoped_template(tmp_path,reg):
    out=confirmed_case(tmp_path)
    pack=reg.get('demo_quarter').dir;config=pack/'scenario.yaml'
    original=yaml.safe_load(config.read_text('utf8'));original.update(organization_scope='第三事业群/工程部',award_name='季度奖')
    config.write_text(yaml.safe_dump(original,allow_unicode=True),'utf8')
    with pytest.raises(rl.PublishError,match='模板未证明属于'):
        rl.publish(reg,'demo_quarter',out/'template','财务乙')
    assert not reg.releases('demo_quarter')


def test_publish_refused_when_acceptance_fails(tmp_path, reg):
    out = confirmed_case(tmp_path)
    exp = reg.get("demo_quarter").file("acceptance/期望结果.xlsx")
    wb = openpyxl.load_workbook(exp)
    ws = wb["个人结果"]
    assert ws.cell(5, 8).value == "应得金额"
    ws.cell(6, 8).value = round(ws.cell(6, 8).value + 0.01, 2)       # 期望结果改掉一分钱
    wb.save(exp)
    with pytest.raises(rl.PublishError, match="验收没通过"):
        rl.publish(reg, "demo_quarter", out / "template", "财务乙")
    assert reg.releases("demo_quarter") == []
    with pytest.raises(ScenarioError, match="还没有发布"):
        rl.compute(reg, "demo_quarter", [run_case.XLSX], tmp_path / "r")


def test_cli_scenarios_publish_compute(tmp_path, reg, capsys):
    from bonus_agent.cli import main
    out = confirmed_case(tmp_path)
    sdir = str(tmp_path / "scen")
    assert main(["publish", "--scenario", "demo_quarter", "--out", str(out), "--by", "财务乙", "--scenario-dir", sdir]) == 0
    assert main(["scenarios", "--scenario-dir", sdir]) == 0
    assert "季度奖金（示例）（demo_quarter）：v1" in capsys.readouterr().out
    assert main(["compute", "--scenario", "demo_quarter", "--out", str(tmp_path / "r"), "--scenario-dir", sdir, str(run_case.XLSX)]) == 0
    assert list((tmp_path / "r").glob("result_*.xlsx"))
    assert main(["compute", "--scenario", "demo_quarter", "--version", "v9", "--out", str(tmp_path / "r2"),
                 "--scenario-dir", sdir, str(run_case.XLSX)]) == 1


# ---------------- 网页 ----------------
def test_web_scenario_author_publish_and_compute(tmp_path, monkeypatch):
    # Exercise the release lifecycle with an explicitly enabled synthetic pack.
    monkeypatch.setattr("bonus_agent.web.WEB_CASE_SCENARIOS", ("demo_quarter",))
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from bonus_agent.llm import FakeLLM
    from bonus_agent.web import create_app
    from tests.test_web import PW, post
    monkeypatch.delenv("BONUS_SCENARIO_DIRS", raising=False)
    monkeypatch.delenv("BONUS_SCENARIO_HOME", raising=False)
    data = tmp_path / "data"
    make_pack(data / "scenarios")
    app = create_app(data, lambda: FakeLLM([]))
    store = app.state.store
    store.users.add("alice", PW, ["editor"], "张会计")
    store.users.add("bob", PW, ["approver"], "李经理")
    c = TestClient(app)
    c.sids = {}
    # 计算模式要有已发布的版本
    assert post(c, store, "/cases", {"name": "10月", "scenario": "demo_quarter", "mode": "compute"}).status_code == 400
    r = post(c, store, "/cases", {"name": "9月编制", "scenario": "demo_quarter", "mode": "author", "memory": "1"})
    cid = r.headers["location"].split("/")[-1]
    assert store.meta(cid)["scenario"] == "demo_quarter" and store.meta(cid)["memory"] is True
    # 编制：用合成样例的确认案卷代替智能体的几轮（智能体流程在其他测试里）
    src = confirmed_case(tmp_path)
    shutil.rmtree(store.dir(cid) / "out")
    shutil.copytree(src, store.dir(cid) / "out")
    page = c.get(f"/cases/{cid}").text
    assert "季度奖金（示例） · 编制" in page and "发布规则版本" in page and "发布为场景的新规则版本" not in page   # 经办看不到发布按钮
    r = post(c, store, f"/cases/{cid}/publish", {"note": "9 月起"}, user="bob")
    assert r.status_code == 303 and "v1" in r.headers["location"], r.headers["location"]
    assert "已发布为规则版本 v1" in c.get(f"/cases/{cid}").text
    from urllib.parse import unquote
    assert "已经发布过" in unquote(post(c, store, f"/cases/{cid}/publish", user="bob").headers["location"])
    assert [x.version for x in app.state.registry.releases("demo_quarter")] == ["v1"]
    # 计算模式：新案卷、传本期数据、按 v1 算
    r = post(c, store, "/cases", {"name": "10月", "scenario": "demo_quarter", "mode": "compute"})
    cid2 = r.headers["location"].split("/")[-1]
    page = c.get(f"/cases/{cid2}").text
    assert "检查并计算" in page and "运行下一轮" not in page
    with pytest.raises(RuntimeError, match="不运行智能体"):                  # 计算案卷不运行智能体
        app.state.runner.start(cid2, "张会计")
    assert post(c, store, f"/cases/{cid2}/chat", {"text": "改一下系数"}).status_code == 409
    r = post(c, store, f"/cases/{cid2}/compute", {"version": "v1"},
             files=[("files", ("业务输入_10月.xlsx", run_case.XLSX.read_bytes()))])
    assert r.status_code == 303 and "已按 v1 算出" in unquote(r.headers["location"])
    page = c.get(f"/cases/{cid2}").text
    assert "按 v1 算完" in page and "result_QUARTER" in page
    r = post(c, store, f"/cases/{cid2}/compute", {"version": "v1"},
             files=[("files", ("坏.xlsx", _book(tmp_path / "坏.xlsx", {"员工": [["employee_id", "employee_name"], ["E1", "甲"]]}).read_bytes()))])
    assert "没有算出结果" in unquote(r.headers["location"])
    # 场景页：说明、模板、版本、记忆
    page = c.get("/scenarios/demo_quarter").text
    assert "季度奖按销售净额计提" in page and "v1" in page and "通过 样例" in page
    assert "demo_quarter" in c.get("/").text
    # 老案卷（没有场景）照常打开
    old = store.create("老案卷", "张会计")
    assert c.get(f"/cases/{old}").status_code == 200 and "通用" in c.get("/").text
