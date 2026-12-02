import json
from pathlib import Path

import pytest
import yaml

from bonus_agent.extract_rules import check_quotes, extract
from bonus_agent.llm import FakeLLM, LLMError, parse_json
from bonus_agent.parsing.docs import parse_any
from bonus_core.dsl.models import RuleSet
from evals.run_eval import fake_llm_for, load_case, main as eval_main, run_one

ROOT = Path(__file__).parent.parent
CASE = ROOT / "evals" / "cases" / "sales_q3"
RULES = RuleSet.load(ROOT / "examples" / "sales_q3" / "rules.yaml")


def test_parse_json_tolerant():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('好的，结果如下：{"a": {"b": "}"}} 以上') == {"a": {"b": "}"}}
    with pytest.raises(LLMError):
        parse_json("没有 JSON")


def test_parse_case_documents():
    blocks = [b for f in ("激励方案.docx", "系数表.pptx") for b in parse_any(CASE / f).blocks]
    kinds = [b.kind for b in blocks]
    assert kinds.count("image") == 2 and "table" in kinds
    assert any("1千万" in b.text for b in blocks)


def _answer(**override):
    base = {
        "tables": {"t": {"kind": "tier", "mode": "whole", "steps": [[0, 0], [10000000, 0.1]],
                         "sources": [{"doc": "激励方案.docx", "quote": "以部门本季度合同销售额合计为基数"}]}},
        "variables": {"total": {"scope": "global", "expr": "sum(sales_amount)"}},
        "pool": {"expr": "tier(t, total)"},
        "allocation": [{"level": "小组", "key": "group_id", "weight": "group_score"},
                       {"level": "个人", "key": "employee_id", "parent_key": "group_id", "weight": "share(seniority)"}],
        "payout": [],
        "questions": [{"text": "净利润是全额还是超额？", "options": ["全额", "超额"]}],
    }
    base.update(override)
    return json.dumps(base, ensure_ascii=False)


def test_extract_repairs_invalid_output():
    bad = _answer(pool={"expr": "tier(t, total) + unknown_name"})
    llm = FakeLLM(["图片转写", "图片转写", bad, _answer()])
    res = extract(llm, [CASE / "激励方案.docx", CASE / "系数表.pptx"], RULES.datasets)
    assert res.ok and res.attempts == 2
    assert "unknown_name" in json.dumps(llm.calls[-1][-1]["content"], ensure_ascii=False)
    assert res.quote_hits == 1 and res.quote_total == 1
    assert len(res.transcripts) == 2


def test_hallucinated_quote_is_flagged():
    ans = _answer(tables={"t": {"kind": "tier", "mode": "whole", "steps": [[0, 0], [10000000, 0.1]],
                                "sources": [{"doc": "激励方案.docx", "quote": "文档里根本没有这句话"}]}})
    res = extract(FakeLLM(["转写", "转写", ans]), [CASE / "激励方案.docx", CASE / "系数表.pptx"], RULES.datasets)
    assert res.quote_hits == 0 and any(i.code == "quote_not_found" for i in res.issues)


def test_eval_pipeline_with_fake_model(tmp_path):
    case = load_case(CASE)
    row = run_one(fake_llm_for(case), case, "two_step")
    assert row["ok"] and row["check_score"] == 1.0 and row["leaf_match_rate"] == 1.0
    assert eval_main(["--fake", "--out", str(tmp_path)]) == 0
    assert list(tmp_path.glob("*.md"))


def test_secrets_file_and_model_groups(tmp_path, monkeypatch):
    from bonus_agent.llm import LLM, load_config, resolve_models
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    (tmp_path / "models.yaml").write_text((ROOT / "bonus_agent" / "config" / "models.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "secrets.yaml").write_text("providers:\n  dashscope:\n    api_key: sk-from-file\n", encoding="utf-8")
    cfg = load_config(tmp_path / "models.yaml")
    llm = LLM.from_config("qwen3.6-35b-a3b", cfg)
    assert llm.api_key == "sk-from-file" and llm.extra_body == {"enable_thinking": False}
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-from-env")
    assert LLM.from_config("qwen3.5-27b", cfg).api_key == "sk-from-env"
    assert resolve_models(None, cfg) == resolve_models("candidates", cfg) == cfg["candidates"]
    assert resolve_models("candidates,open", cfg) == cfg["groups"]["open"]
    assert resolve_models("reference,qwen3.6-27b", cfg) == ["qwen3-vl-plus", "qwen3.6-flash", "qwen3.6-27b"]
    with pytest.raises(LLMError):
        resolve_models("no-such-model", cfg)


ANNUAL = ROOT / "evals" / "cases" / "annual_2026"
GRADE_IMG = "| 绩效等级 | 绩效系数 |\n| A | 1.5 |\n| B | 1.2 |\n| C | 1.0 |\n| D | 0.5 |"   # 年终奖方案里绩效系数表图片的转写


def test_annual_reference_golden():
    from bonus_core.golden import run_golden
    rs = RuleSet.load(ANNUAL / "rules.yaml")
    assert all(r.passed for r in run_golden(rs))


def test_auto_end_to_end_and_rerun(tmp_path):
    import openpyxl
    import yaml as _yaml
    from bonus_agent.auto import run_auto
    from bonus_core.cli import main as bonus_main

    case = load_case(ANNUAL)
    ar = run_auto(fake_llm_for(case), [ANNUAL], tmp_path)   # 传文件夹，自动区分规则和数据
    assert ar.ok, ar.error
    assert ar.result.pool == case.ref_result.pool
    wb = openpyxl.load_workbook(ar.outputs["excel"])
    assert {"待确认问题", "智能体规划", "汇总"} <= set(wb.sheetnames)
    qs = _yaml.safe_load(ar.outputs["questions"].read_text(encoding="utf-8"))
    assert qs and qs[0]["answer"] is None
    # 输出的规则和映射可以直接用计算引擎复算
    out = tmp_path / "rerun.xlsx"
    assert bonus_main(["run", "--rules", str(ar.outputs["rules"]), "--mapping", str(ar.outputs["mapping"]),
                       "--out", str(out), str(ANNUAL / "年度数据.xlsx")]) == 0
    # 带答复重跑：答复进入提示词
    qs[0]["answer"] = 1
    llm = fake_llm_for(case)
    run_auto(llm, [ANNUAL], tmp_path / "2", answers=qs)
    assert any("财务已确认" in json.dumps(m, ensure_ascii=False) for c in llm.calls for m in c)


def test_plan_errors_are_repaired():
    from bonus_agent.auto import build_inventory, collect_files, make_plan
    from evals.run_eval import fake_plan
    case = load_case(ANNUAL)
    good = fake_plan(case)
    bad = json.loads(json.dumps(good, ensure_ascii=False))
    bad["datasets"]["员工"]["fields"]["monthly_salary"]["column"] = "工资"          # 不存在的列
    bad["datasets"]["员工"]["fields"]["name"]["type"] = "money"                    # 类型与数据不符
    bad["datasets"]["员工"]["fields"]["months"]["column"] = "本年在职 月数"         # 空格差异，应自动更正
    inv = build_inventory(collect_files([ANNUAL]))
    llm = FakeLLM([json.dumps(bad, ensure_ascii=False), json.dumps(good, ensure_ascii=False)])
    po = make_plan(llm, inv)
    assert po.attempts == 2 and not po.errors
    feedback = llm.calls[1][-1]["content"]
    assert "工资" in feedback and "name" in feedback and "本年在职 月数" not in feedback


def test_collect_files_skips_program_and_output_dirs(tmp_path):
    from bonus_agent.auto import TooManyFiles, collect_files
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "x.xlsx").write_bytes(b"")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "result.xlsx").write_bytes(b"")
    (tmp_path / "~$temp.docx").write_bytes(b"")
    (tmp_path / "方案.docx").write_bytes(b"")
    (tmp_path / "说明.exe").write_text("x")
    assert [f.name for f in collect_files([tmp_path], exclude=[tmp_path / "out"])] == ["方案.docx"]
    for i in range(5):
        (tmp_path / f"{i}.png").write_bytes(b"")
    with pytest.raises(TooManyFiles):
        collect_files([tmp_path], max_files=3)


def test_plan_accepts_month_labels_as_dates():
    from bonus_agent.auto import build_inventory, collect_files, make_plan
    from evals.run_eval import fake_plan
    plan = fake_plan(load_case(ANNUAL))
    plan["datasets"]["月度利润"]["fields"]["month"]["type"] = "date"   # 数据是 "2026-01" 这样的年月
    po = make_plan(FakeLLM([json.dumps(plan, ensure_ascii=False)]), build_inventory(collect_files([ANNUAL])))
    assert not po.errors, po.errors


def _agent_case():
    from evals.run_eval import fake_agent_script
    case = load_case(ANNUAL)
    return case, fake_agent_script(case)


def test_agent_native_end_to_end(tmp_path):
    import openpyxl
    from bonus_agent.agent import run_agent
    case, script = _agent_case()
    # 模型先犯错再自己修正：列名写错、没试算就 finish
    bad = json.loads(json.dumps(next(s for s in script if s["tool"] == "define_dataset"), ensure_ascii=False))
    first_field = next(iter(bad["args"]["fields"]))
    bad["args"]["fields"][first_field]["column"] = "不存在的列"
    i = script.index(next(s for s in script if s["tool"] == "define_dataset"))
    script = script[:i] + [bad] + script[i:]
    j = next(k for k, s in enumerate(script) if s["tool"] == "trial_run")
    script = script[:j] + [{"tool": "finish", "args": {"summary": "x"}}] + script[j:]
    script.insert(j + 2, {"tool": "evaluate", "args": {"expr": "sum(net_profit)"}})
    script.insert(j + 3, {"tool": "explain", "args": {"id": "个人:E2001"}})
    steps = []
    llm = FakeLLM(script)
    llm.images = GRADE_IMG
    ar = run_agent(llm, [ANNUAL], tmp_path, on_step=lambda n, s: steps.append(s))
    # 第 1 轮：对全额 / 超额提了问题，等财务答复，不出结果
    assert ar.status == "NEEDS_CONFIRMATION" and not ar.results and ar.draft_results, ar.error
    assert not (tmp_path / "result.xlsx").exists() and (tmp_path / "待确认问题.xlsx").exists()
    failed = [s for s in steps if not s.ok]
    assert [s.tool for s in failed] == ["define_dataset", "finish"]
    # 财务在 questions.yaml 填答复后，用同一个目录再跑：从上一轮接着做，只需试算和完成
    q = yaml.safe_load((tmp_path / "questions.yaml").read_text(encoding="utf-8"))
    q[0]["answer"] = 0
    (tmp_path / "questions.yaml").write_text(yaml.safe_dump(q, allow_unicode=True), encoding="utf-8")
    llm2 = FakeLLM([{"tool": "trial_run"}, {"tool": "finish", "args": {"summary": "x", "ignored": script[-1]["args"].get("ignored", [])}}])
    ar = run_agent(llm2, [ANNUAL], tmp_path)
    assert ar.ok and ar.status == "OK" and ar.round == 2, ar.error
    task = llm2.calls[0][1]["content"]
    assert "第 2 轮" in task and "全额累进" in task and "没有变化的材料不必重读" in task
    assert ar.result.pool == case.ref_result.pool
    assert "不存在的列" in failed[0].result and "trial_run" in failed[1].result
    ev = next(s for s in steps if s.tool == "evaluate")
    assert "35,877,700.00" in ev.result or "35877700" in ev.result.replace(",", "")
    assert "权重" in next(s for s in steps if s.tool == "explain").result
    wb = openpyxl.load_workbook(ar.outputs["excel"])
    assert {"待确认问题", "智能体规划", "智能体工作记录"} <= set(wb.sheetnames)
    assert ar.recheck.startswith("一致"), ar.recheck            # 从写出的文件复算，逐分一致


def test_agent_json_mode_and_state_in_every_turn():
    from bonus_agent.agent import run_agent
    case, script = _agent_case()
    texts = [json.dumps({"thought": "", "tool": s["tool"], "args": s.get("args", {})}, ensure_ascii=False) for s in script]
    llm = FakeLLM(["这不是 JSON"] + texts)
    llm.tool_mode, llm.images = "json", GRADE_IMG
    q = next(s["args"] for s in script if s["tool"] == "ask_question")      # 财务已答复过同一个问题
    ar = run_agent(llm, [ANNUAL], answers=[{"text": q["text"], "options": q["options"], "answer": 0}])
    assert ar.ok, ar.error
    agent_calls = [c for c in llm.calls if "材料包" in json.dumps(c, ensure_ascii=False)]
    assert all("【当前工作区状态】" in c[-1]["content"] for c in agent_calls)
    assert "格式不对" in json.dumps(agent_calls[1], ensure_ascii=False)


def test_agent_history_shrink_keeps_prefix_until_needed():
    from bonus_agent.agent import _shrink, _size
    h = []
    for i in range(30):
        h += [{"role": "assistant", "content": "", "tool_calls": [
                  {"id": str(i), "type": "function", "function": {"name": "set_rules", "arguments": "{" + "a" * 800 + "}"}}]},
              {"role": "tool", "tool_call_id": str(i), "content": f"结果{i}" + "x" * 1000}]
    small = [dict(m) for m in h[:4]]
    assert not _shrink(small, 100000) and small == h[:4]     # 未超限：不动，前缀保持不变
    assert _shrink(h, 40000)
    assert h[0]["role"] == "assistant" and _size(h) <= 20000
    assert h[-1]["content"].endswith("x" * 100)              # 最近的结果保留全文
    assert sum("已省略" in m.get("content", "") for m in h) > 0


def test_explicit_cache_markers():
    from bonus_agent.llm import LLM
    llm = LLM("m", "m", "", "", cache="explicit")
    out = llm._prepare([{"role": "user", "content": "任务", "_cache": True}, {"role": "user", "content": "状态"}])
    assert out[0]["content"][0]["cache_control"] == {"type": "ephemeral"} and out[1]["content"] == "状态"
    plain = LLM("m", "m", "", "")._prepare([{"role": "user", "content": "任务", "_cache": True}])
    assert plain == [{"role": "user", "content": "任务"}]


def test_agent_stops_looping_and_paginates(monkeypatch):
    from bonus_agent.agent import run_agent
    same = {"tool": "read_sheet", "args": {"file": "年度数据.xlsx", "sheet": "员工花名册", "rows": 5}}
    import bonus_agent.agent as agent_mod
    monkeypatch.setattr(agent_mod, "PIN_SHEET_ROWS", 10)       # 花名册不整表附进材料包，才需要翻页
    llm = FakeLLM([{"tool": "note", "args": {"topic": "总包", "text": "净利润 8%"}}] + [same] * 10)
    ar = run_agent(llm, [ANNUAL], max_steps=30, reflect=0)
    assert not ar.ok and "卡住" in ar.error and "反复调用 read_sheet" in ar.error and len(ar.steps) == 5
    first = ar.steps[1].result
    assert "start_row=6" in first and "共 28 行" in first
    assert "已跳过" in ar.steps[2].result
    assert "净利润 8%" in llm.calls[-1][-1]["content"]       # 笔记每轮附在状态里


def test_agent_token_budget():
    from bonus_agent.agent import run_agent
    llm = FakeLLM([{"tool": "list_files"}])
    llm.usage.prompt_tokens = 2_000_000          # 之前几轮（自动接续时共用同一个模型对象）用掉的不算进本轮
    real = llm.chat_tools

    def costly(*a, **kw):
        llm.usage.prompt_tokens += 600_000
        return real(*a, **kw)
    llm.chat_tools = costly
    ar = run_agent(llm, [ANNUAL], max_tokens=1_000_000)
    assert not ar.ok and "tokens" in ar.error and len([s for s in ar.steps if not s.tool.startswith("（")]) == 2


def test_briefing_pins_short_docs_and_small_sheets():
    from bonus_agent.agent import Workspace
    from bonus_agent.auto import build_inventory, collect_files
    inp = ROOT / "evals" / "cases" / "syn_acceptance" / "inputs"
    ws = Workspace(FakeLLM(["（图片转写）毛利率 30% 以上系数 1.2"]), build_inventory(collect_files([inp])))
    ws.transcribe_all()
    pack = ws.briefing()
    # 规则文档、确认单、参数表整份附上；大的 JSON 和长数据表只附开头
    assert {"01_奖金制度.docx", "02_规则补充.pptx", "finance_answers.json", "毛利率系数图.png",
            "04_计算参数.xlsx/阶梯与系数"} <= ws.pinned
    assert "business_data.json" not in ws.pinned and "03_业务输入.xlsx/销售明细" not in ws.pinned
    assert "Q_OFFSET" in pack and "R_Q_TIER" in pack and "（图片转写）毛利率 30% 以上系数 1.2" in pack and len(pack) < 30000
    assert "材料包" in ws.read_document("01_奖金制度.docx")
    assert "材料包" in ws.read_sheet("04_计算参数.xlsx", "数值参数")
    assert "第7行" in ws.read_sheet("03_业务输入.xlsx", "销售明细", start_row=7, rows=3)


def test_text_only_model_and_vision_model():
    from bonus_agent.agent import ToolError, Workspace
    from bonus_agent.auto import build_inventory, collect_files
    from bonus_agent.llm import LLM, load_config
    cfg = load_config(ROOT / "bonus_agent" / "config" / "models.yaml")
    ds = LLM.from_config("deepseek-v4-pro", cfg)          # 只有文本，图片交给配置的看图模型
    assert ds.image_llm.name == "deepseek-flash" and ds.image_llm.usage is ds.usage
    assert ds.base_url.startswith("https://api.deepseek.com") and LLM.from_config("deepseek-flash", cfg).image_llm.name == "deepseek-flash"
    cfg["models"]["deepseek-v4-pro"]["vision"] = False
    assert LLM.from_config("deepseek-v4-pro", cfg).image_llm is None
    # 不能看图又没配看图模型：不转写，材料包里写明，view_image 让智能体去问财务
    text_only = FakeLLM([])
    text_only.vision = False
    ws = Workspace(text_only, build_inventory(collect_files([ROOT / "evals" / "cases" / "syn_acceptance" / "inputs"])))
    ws.transcribe_all()
    assert not text_only.calls and "当前模型不能看图" in ws.briefing()
    with pytest.raises(ToolError, match="ask_question"):
        ws.view_image("毛利率系数图.png")


def test_period_mismatch_between_pool_and_shared_weights():
    from bonus_agent.agent import Workspace
    from bonus_agent.auto import build_inventory
    ws = Workspace(FakeLLM([]), build_inventory([]))
    ws.drafts = {"共用": {"allocation": [{"level": "个人", "key": "employee_id",
                                         "weight": 'sum(score, where: period == "Q3")'}]},
                 "ANNUAL": {"pool": {"expr": 'sum(sales, where: between(d, "2026-01-01", "2026-12-31"))'}},
                 "QUARTER": {"pool": {"expr": 'q_sales'},
                             "variables": {"q_sales": {"expr": 'sum(sales, where: period == "Q3")'}}}}
    assert "allocation 来自共用部分" in ws._period_mismatch("ANNUAL")
    assert ws._period_mismatch("QUARTER") == ""          # 经变量引用也能看出同一期间


def test_agent_stops_only_on_same_failure_reason():
    """同一工具因为不同原因先后失败，是在往前改，不算卡住；同一个原因连续 3 次才停下。"""
    from bonus_agent.agent import run_agent
    cols = {"a": {"column": "b", "type": "id"}}
    calls = [{"tool": "define_dataset", "args": {"name": "x", "file": "无.xlsx", "sheet": "a", "fields": cols}},
             {"tool": "define_dataset", "args": {"name": "x", "file": "年度数据.xlsx", "sheet": "不存在", "fields": cols}},
             {"tool": "define_dataset", "args": {"name": "x"}},
             {"tool": "list_files"}]
    ar = run_agent(FakeLLM(calls), [ANNUAL], max_steps=4)
    assert len(ar.steps) == 4 and "卡住" not in ar.error
    ar = run_agent(FakeLLM([{"tool": "finish", "args": {"summary": "x"}}] * 4), [ANNUAL], max_steps=6, reflect=0)
    assert "卡住" in ar.error and len(ar.steps) == 3


def test_split_object_arguments_are_repaired_and_reported():
    """Q1：模型把 variables 里的几项写成 {"a": {...}}, {"b": {...}}，程序合成一个对象并告诉模型；后面还有内容的不悄悄丢掉。"""
    from bonus_agent.agent import _fix_arguments
    bad = ('{"scheme": "Q", "variables": {"q_sales": {"scope": "项目", "expr": "sum(x, where: between(d, \\"2026-07-01\\", '
           '\\"2026-09-30\\"))"}}, {"q_gm": {"scope": "项目", "expr": "1"}}, {"q3": {"scope": "项目", "expr": "2"}}}')
    fixed = json.loads(_fix_arguments(bad))
    assert list(fixed["variables"]) == ["q_sales", "q_gm", "q3"] and "自动修正" in fixed["_note"]
    lost = json.loads(_fix_arguments('{"a": {"x": 1}}, {"b" 2}'))
    assert "未执行" in lost["_invalid_json"] and "▲" in lost["_invalid_json"]


def test_next_round_is_told_why_last_round_stopped(tmp_path):
    from bonus_agent.agent import Workspace, _resume_task
    from bonus_agent.auto import build_inventory, collect_files
    from bonus_agent.failure import to_text,explain
    ws = Workspace(FakeLLM([]), build_inventory(collect_files([ANNUAL])))
    ws.round = 2
    err = "智能体卡住了，已停止以免继续消耗 tokens：set_rules 连续 3 次失败，最后一次：错误：参数不是合法 JSON（Expecting property name）"
    task = _resume_task(ws, {"status": "FAILED", "error": err}, {}, [])
    assert "上一轮没做完，停在这里" in task and "set_rules 分几次调用" in task
    text = to_text(err)
    assert "不需要你回答" in text and "点「重试」" not in text and "想请你确认" not in text
    assert "点「重试」" in explain(err)['advice']  # action panel owns operational guidance


def test_repeated_successful_write_is_not_kept_in_history():
    """Q11 第 2 轮：验算通过后模型把同一个 verify 原样又交了 3 次。重复的那步不留在历史里（免得照着重复），
    换成程序判断的下一步；仍原样重复就按原地打转停下。"""
    from bonus_agent.agent import run_agent
    same = {"thought": "记下总包口径", "tool": "note", "args": {"topic": "总包", "text": "净利润 8%"}}
    llm = FakeLLM([same] * 5)
    ar = run_agent(llm, [ANNUAL], max_steps=10, reflect=0)
    assert "卡住" in ar.error and "反复提交相同的 note" in ar.error and len(ar.steps) == 4
    assert ar.steps[0].result != ar.steps[1].result and "上一步已经生效" in ar.steps[1].result
    third = llm.calls[-2]                # 重复两次之后的请求：历史里只有第一次的调用，重复的换成了说明
    assert sum(1 for m in third if m["role"] == "assistant") == 1
    assert "没有任何变化" in third[-2]["content"] and "下一步（程序判断）" in third[-2]["content"]
    assert sum(1 for m in llm.calls[-1] if "没有任何变化" in str(m.get("content"))) == 2


def test_same_mistake_on_different_tables_is_not_stuck():
    """Q1：目标值表拆成部门、小组、个人三张，三张都错写了 key，各错一次，被当成“连续 3 次失败”停下。
    原因相同还要是同一个对象才算原地打转；同一张表连错 3 次仍停下。"""
    from bonus_agent.agent import run_agent
    bad = lambda n: {"tool": "define_dataset", "args": {"name": n, "file": "无.xlsx", "sheet": "a",   # noqa: E731
                                                        "fields": {"a": {"column": "b", "type": "id"}}}}
    ar = run_agent(FakeLLM([bad("部门目标"), bad("小组目标"), bad("个人目标"), {"tool": "list_files"}]), [ANNUAL], max_steps=4)
    assert len(ar.steps) == 4 and "卡住" not in (ar.error or "")
    ar = run_agent(FakeLLM([bad("部门目标")] * 4), [ANNUAL], max_steps=6, reflect=0)
    assert "卡住" in ar.error and len(ar.steps) == 3


def test_lan_model_service_bypasses_system_proxy():
    """内网模型服务直连，不走系统代理（Windows 上 httpx 会读系统代理，内网请求被转给代理就连不上）。"""
    from bonus_agent.llm import direct, openai_client
    assert direct("http://192.168.81.98:9705/v1") and direct("http://127.0.0.1:8000/v1") and direct("http://localhost:8000/v1")
    assert not direct("https://api.deepseek.com/v1")
    assert openai_client("http://10.0.0.5:8000/v1", "k", 5)._client._trust_env is False
    assert openai_client("https://api.deepseek.com/v1", "k", 5)._client._trust_env is True


def test_small_context_window_is_reported_before_running():
    """模型服务上下文太小（如 vLLM 的 max_model_len 只有几千）：开始前就说清楚要调多大，不在第一步报一句 400。"""
    from bonus_agent.agent import ToolError, run_agent
    llm = FakeLLM([{"tool": "finish", "args": {"summary": "x"}}])
    llm.ctx = 8000
    try:
        run_agent(llm, [ANNUAL])
        raise AssertionError("应当报错")
    except ToolError as e:
        assert "8000" in str(e) and "max-model-len" in str(e)
    assert not llm.calls


def test_phases_clear_history_but_keep_last_step(tmp_path):
    """分阶段：读懂材料 → 写规则并试算 → 独立验算 → 核对并结束。进入新阶段时清掉之前的对话（结论都在工作区里），
    只留刚完成的那一步（如试算结果要接着看）；状态里写明当前阶段和完成标准。"""
    from bonus_agent.agent import run_agent
    case, script = _agent_case()
    llm = FakeLLM(script)
    llm.images = GRADE_IMG
    ar = run_agent(llm, [ANNUAL], tmp_path)
    tools = [s.tool for s in ar.steps]
    marks = [s for s in ar.steps if s.tool == "（进入新阶段）"]
    assert len(marks) == 2 and "第 2/4 阶段：写规则并试算" in marks[0].result and "第 4/4 阶段" in marks[1].result
    assert tools.index("（进入新阶段）") == tools.index("record_clauses") + 1
    after = next(c for c in llm.calls if "进入第 2/4 阶段" in json.dumps(c, ensure_ascii=False))
    text = json.dumps(after, ensure_ascii=False)
    assert "record_clauses" in text                                                   # 刚完成的一步留着
    hist = json.dumps(after[2:-1], ensure_ascii=False)                                # 系统提示、任务之后，状态之前
    assert "read_document" not in hist and "record_facts" not in hist                # 之前读材料的对话清掉了
    assert "当前阶段 2/4：写规则并试算" in after[-1]["content"]
    first = next(c for c in llm.calls if "材料包" in json.dumps(c, ensure_ascii=False))
    assert "当前阶段 1/4：读懂材料" in first[-1]["content"]


def test_query_only_loop_is_nudged_then_stopped(tmp_path):
    """Q2：模型反复 evaluate / explain，每次参数不同（重复检测发现不了），工作区一直没有进展。
    连续 6 次只查询先提醒做决定，12 次算卡住（反思用完就停下报原因）。"""
    from bonus_agent.agent import run_agent, IDLE_WARN
    case, script = _agent_case()
    j = next(k for k, s in enumerate(script) if s["tool"] == "trial_run")
    probes = [{"tool": "evaluate", "args": {"expr": f"sum(net_profit) + {n}"}} for n in range(2 * IDLE_WARN)]
    llm = FakeLLM(script[:j + 1] + probes + script[j + 1:])
    llm.images = GRADE_IMG
    ar = run_agent(llm, [ANNUAL], tmp_path, reflect=0)
    ev = [s for s in ar.steps if s.tool == "evaluate"]
    assert "已经连续 6 次只查询" in ev[IDLE_WARN - 1].result and "已经连续" not in ev[IDLE_WARN - 2].result
    assert ar.status == "FAILED" and "只用 evaluate / explain 查询" in ar.error, ar.error


def test_calls_repeated_in_rotation_are_stuck(tmp_path):
    """Q7：试算后 4 个 verify 轮流原样提交（每次同样报“没有用到数据字段”），相邻两次不同，
    按“连续”计的检测都发现不了，跑了 430 次直到 tokens 用完。现在同一调用原样出现 3 次就算卡住，第 2 次先提醒。"""
    from bonus_agent.agent import run_agent
    case, script = _agent_case()
    j = next(k for k, s in enumerate(script) if s["tool"] == "trial_run")
    bad = [{"tool": "verify", "args": {"node": f"X{n}", "expr": f"{n} * 2"}} for n in range(3)]
    llm = FakeLLM(script[:j + 1] + bad * 4 + script[j + 1:])
    llm.images = GRADE_IMG
    ar = run_agent(llm, [ANNUAL], tmp_path, reflect=0)
    ver = [s for s in ar.steps if s.tool == "verify"]
    assert "原样再提交不会有变化" in ver[3].result and "原样再提交" not in ver[2].result
    assert ar.status == "FAILED" and ("原样提交了 3 次" in ar.error or "累计失败 3 次" in ar.error), ar.error
    assert len(ver) == 7


def test_question_answered_by_material_is_sent_back(tmp_path):
    """1103 回归 Q1：财务答复里写明了口径，模型却把两种理解拿去问财务。提问前先让交叉验证模型在材料里找原文：
    找到、而且原文逐字核对得上，就退回让智能体按原文处理；智能体再问一次就直接记录。编出来的原文不算数。"""
    import json
    from bonus_agent import reread as rr
    from bonus_agent.agent import run_agent
    case, script = _agent_case()
    llm = FakeLLM(script)
    llm.images = GRADE_IMG
    ws = run_agent(llm, [ANNUAL], tmp_path).ws
    body = rr.material(ws)
    line = next(x.strip() for x in body.splitlines() if len(x.strip()) >= 12 and not x.startswith("#"))
    n = len(ws.questions)
    llm.source = json.dumps({"answerable": True, "quote": line, "source": "材料", "answer": "按原文处理"}, ensure_ascii=False)
    out = ws.ask_question("这个口径按哪种理解？", options=["甲", "乙"])
    assert out.startswith("先别问财务") and line in out and len(ws.questions) == n
    assert ws.ask_question("这个口径按哪种理解？原文说的是另一件事", options=["甲", "乙"]).startswith("已记录问题")
    llm.source = json.dumps({"answerable": True, "quote": "材料里根本没有的一句话编出来的", "answer": "x"}, ensure_ascii=False)
    assert ws.ask_question("另一个问题？").startswith("已记录问题")
    assert any(str(m[0].get("content", "")).startswith("【查原文】") for m in llm.calls)


def test_answer_question_on_already_answered_question(tmp_path):
    """网页 Q6 第 2 轮：财务已在“问题”里答复，模型开头又调用 answer_question 想记一遍，被报“不能替财务回答”，
    以为答复没生效。已答复的问题现在直接告诉它答复内容、按答复改规则。"""
    from bonus_agent.agent import run_agent
    from bonus_agent.extract_rules import Question
    case, script = _agent_case()
    llm = FakeLLM(script)
    llm.images = GRADE_IMG
    ws = run_agent(llm, [ANNUAL], tmp_path).ws
    ws.questions.append(Question(id="q9", text="系数取多少？", answer="1.0", answered_by="张会计"))
    out = ws.answer_question(id="q9", answer="1.0")
    assert "已有财务答复：1.0" in out and "按这个答复修改规则" in out
    with pytest.raises(Exception, match="不能替财务回答"):
        ws.questions.append(Question(id="q10", text="另一个？"))
        ws.answer_question(id="q10", answer="2")


def test_answer_from_question_table_is_citable(tmp_path):
    """网页 Q6 第 2 轮：财务在“问题”里答了系数 1.0，模型按答复 record_facts（file 写「财务对话」），
    却报原文里找不到——问题表的答复不在可引用的来源里。现在答复和对话文字一样可以引用。"""
    from bonus_agent.agent import CHAT_SOURCE, run_agent
    from bonus_agent.extract_rules import Question
    case, script = _agent_case()
    llm = FakeLLM(script)
    llm.images = GRADE_IMG
    ws = run_agent(llm, [ANNUAL], tmp_path).ws
    ws.questions.append(Question(id="q9", text="操作岗的岗位系数是空的，取多少？", answer="1.0", answered_by="张会计"))
    out = ws.record_facts([{"name": "操作岗系数", "value": "1.0", "file": CHAT_SOURCE,
                            "quote": "q9 操作岗的岗位系数是空的，取多少？ → 1.0"}])    # 照抄任务里列答复的那一行
    assert out.startswith("已登记 1 条"), out
    assert CHAT_SOURCE in ws.list_files()


def test_revision_without_adjustment_is_rejected():
    """网页 Q6 第 3 轮：没有签批调整材料，模型仍建了 {"name": "R1", "adjust": []}，
    结果和 R0 一样，总结里还写“R1 为签批后最终核算”。set_rules 拒绝空修订，旧案卷里的空修订直接跳过。"""
    from bonus_agent.agent import _revisions
    with pytest.raises(ValueError, match="没有任何调整"):
        _revisions([{"name": "R1", "adjust": []}], strict=True)
    assert _revisions([{"name": "R1", "adjust": []}]) == []
    ok = [{"name": "R1", "adjust": [{"node": "团队:T01", "amount": 900000}]}]
    assert _revisions(ok, strict=True) == ok


def test_stray_quotes_and_misplaced_params_are_repaired():
    """网页 Q6：原文里的英文双引号（审批状态为 "已确认"）抄进 quote 时没转义，record_clauses / set_rules 连续失败；
    checks 写进了 variables 的字符串后面、或写进了 variables 对象里面。这几种都由程序修正并告诉模型。"""
    from bonus_agent.agent import _coerce_args, _fix_arguments, _missing_args
    clauses = '[{"point": "只算已确认", "file": "规则.docx", "quote": "审批状态为"已确认"的记录才计提"}, {"point": "b", "file": "规则.docx", "quote": "c"}]'
    out = _coerce_args("record_clauses", {"clauses": clauses})
    assert out["clauses"][0]["quote"] == '审批状态为"已确认"的记录才计提' and len(out["clauses"]) == 2
    assert "双引号已转义" in out["_fixed"]
    whole = json.loads(_fix_arguments('{"facts": [{"name": "a", "value": "1", "file": "f", "quote": "为"否"的班组"}]}'))
    assert whole["facts"][0]["quote"] == '为"否"的班组'
    assert "_invalid_json" in json.loads(_fix_arguments('{"a": "x" "b": 1}'))     # 漏写逗号不当成引号问题
    v = '{"x": {"scope": "global", "expr": "1"}}, "checks": [{"id": "c1", "scope": "global", "expr": "x > 0"}]'
    out = _coerce_args("set_rules", {"variables": v})
    assert out["variables"] == {"x": {"scope": "global", "expr": "1"}} and out["checks"][0]["id"] == "c1"
    out = _coerce_args("set_rules", {"variables": {"x": {"expr": "1"}, "checks": [{"id": "c1", "expr": "x > 0"}]}})
    assert list(out["variables"]) == ["x"] and out["checks"][0]["id"] == "c1" and "挪到外面" in out["_fixed"]
    out = _coerce_args("set_rules", {"variables": {"pool": {"scope": "global", "expr": "1"}}})   # 真叫 pool 的变量不动
    assert "pool" in out["variables"] and "pool" not in out

    def record_facts(facts):
        pass
    with pytest.raises(TypeError) as e:
        record_facts(topic="a", text="b")
    assert "note" in _missing_args("record_facts", e.value)


def test_question_in_instruction_is_answered_first(tmp_path):
    """上一轮没做完时，财务在对话框里发的文字按说明接着做；说明里带了提问，智能体把回答记在「回答财务」，
    网页放在本轮回复的最前面（没算完也显示）。上一轮的回答不带到下一轮。"""
    from types import SimpleNamespace
    from bonus_agent.agent import ANSWER_NOTE, run_agent
    from bonus_agent.web import round_text
    case, script = _agent_case()
    llm = FakeLLM([{"tool": "note", "args": {"topic": ANSWER_NOTE, "text": "按材料第 2 条处理"}}] + script)
    llm.images = GRADE_IMG
    ar = run_agent(llm, [ANNUAL], tmp_path, instruction="这里用的是哪条规则？")
    assert any(ANSWER_NOTE in str(c) and "这里用的是哪条规则" in str(c) for c in llm.calls)
    assert round_text(ar).startswith("按材料第 2 条处理")
    assert not round_text(SimpleNamespace(error="", status="OK", round=1, ws=SimpleNamespace(summary="", notes={}))).startswith("\n")
    llm2 = FakeLLM([{"tool": "finish", "args": {"summary": "完成"}}])
    ar2 = run_agent(llm2, [ANNUAL], tmp_path)
    assert ANSWER_NOTE not in ar2.ws.notes


def test_redefine_dataset_without_fields_and_evaluate_text(tmp_path):
    """Q3 网页运行：模型只想把表改成明细表（改 key / link），没写 fields，连续 3 次因缺参数失败；
    又想用 evaluate 看一行的编号，返回“需要数字”连续 3 次。现在重新定义可以沿用上次的字段，evaluate 能看文字取值。"""
    from bonus_agent.agent import run_agent
    case, script = _agent_case()
    llm = FakeLLM(script)
    llm.images = GRADE_IMG
    ar = run_agent(llm, [ANNUAL], tmp_path)
    ws = ar.ws
    d = next(s["args"] for s in script if s["tool"] == "define_dataset")
    out = ws.define_dataset(name=d["name"], file=d["file"], sheet=d["sheet"], key=d.get("key"), link=d.get("link"))
    assert "沿用上一次" in out and set(ws.datasets[d["name"]].fields) == set(d["fields"])
    with pytest.raises(Exception, match="之前没有定义成功过"):
        ws.define_dataset(name="新表", file=d["file"], sheet=d["sheet"])
    level = next(n for n, x in ws.datasets.items() if x.key)
    node = next(k for k in ws.results[ws.schemes[0]]["R0"].nodes if k.startswith(level + ":"))
    key = ws.datasets[level].key
    assert node.split(":", 1)[1] in ws.evaluate(key, node=node)
