"""Adversarial business contracts. No model calls, archived workbooks or case IDs."""

from __future__ import annotations

import asyncio
import hashlib
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bonus_agent.calculation_bands import amount_steps, limits, margin_formula
from bonus_agent.calculation_cli import manifest, run
from bonus_agent.calculation_matrix import (
    assembled,
    dimension_contract,
    lock_columns,
    resolve_option,
    verify_axis,
)
from bonus_agent.calculation_run import NeedEvidence
from bonus_agent.calculation_row_rules import CategoryCoverage
from bonus_agent.calculation_session import Meter, SessionStop
from bonus_agent.calculation_tariffs import (
    check_categories, check_repair_expression, composite_labels, output_labels, repair_categories, regions,
)
from bonus_agent.calculation_workflow import Journal, Workflow
from bonus_core.calculator.excel_projection import ProjectionLimit, literal


def tables():
    return {
        "west": dict(
            headings=["第1页 West 事业部"],
            columns=["在岗*", "离岗"],
            rows=[["柜员", "70", "80"], ["店长", "30", "20"]],
            file="a",
            page=1,
        ),
        "east": dict(
            headings=["第2页 East 事业部"],
            columns=["离岗", "在岗*"],
            rows=[["柜员", "85", "65"], ["店长", "15", "35"]],
            file="a",
            page=2,
        ),
    }


def test_omitted_department_cannot_collapse_both_schedules():
    matrices = tables()
    dims = {"off": ["是否离岗", "M.hours==0", [True, False]], "place": ["大区", "... ", ["East-2", "West-1"]]}
    assert set(dimension_contract(dims, matrices, ["off"])) == {"place", "off"}
    assert set(dimension_contract(dims, matrices, ["place"])) == {"place", "off"}
    g = {"one": {"place": "East-2", "off": False}}
    axis = dict(field="off", true="离岗", false="在岗*")
    with pytest.raises(NeedEvidence, match="部门"):
        lock_columns(g, matrices, {"map": {"one": {"table": "west"}}}, axis)
    selection = dict(
        map={"one": {"table": "east", "column": 1}},
        tables={"east": {"roles": {"柜员": 1, "店长": 2}, "unit": "percent"}},
    )
    chosen = lock_columns(g, matrices, selection, axis)
    _, rows = assembled(g, chosen, matrices, ["柜员", "店长"])
    assert [r["rate"] for r in rows] == ["0.65", "0.35"]
    assert selection["map"]["one"]["column"] == 1


@pytest.mark.parametrize("value,opt,expected", [("沿海事业处", None, 2), ("内陆部", 2, 1), ("非沿海区", 2, 1)])
def test_cell_options_are_classes_not_rates(value, opt, expected):
    groups = {"a": {"area": "沿海事业处"}, "b": {"area": "内陆部"}}
    assert resolve_option("16 非沿海区 17.8 沿海区", {"area": value}, opt, groups) == expected
    assert resolve_option("16 甲 17.8 乙", {"area": value}, None, groups) is None


@pytest.mark.parametrize("side", ["axis_meaning", "axis_counterexample"])
def test_abstention_rechecks_only_one_direction_without_revealing_other(side):
    calls = []

    class Model:
        async def request(self, node, prompt, data, **opts):
            calls.append(node)
            if node == side:
                if calls.count(node) == 1:
                    return {"other": True}
                assert "independent proof" not in str(data)
                assert data["original_tables"][0]["page"] == 1
                example = data["comparison_examples"]["off"]
                assert [c["matched"] for c in example["cases"]] == [False, True, True]
                assert example["hypothetical_result_of"] == "M.absent + M.leave"
            if node == "axis_meaning":
                return {"reason": "independent proof", "field": "off", "true": "离岗", "false": "在岗*"}
            return {"proof": "independent proof", "field": "off", "columns": {"离岗": True, "在岗*": False}}

    axis = asyncio.run(verify_axis(
        Model(), {"scope": {"period": "2031Q2"}, "documents": {}, "sheets": {}},
        {"off": ["是否离岗", "M.absent + M.leave >= 7", [True, False]]},
        {"g": {"off": True}}, tables(), ["柜员", "店长"], lambda *_: None))
    assert axis["false"] == "在岗*"
    assert calls == ["axis_meaning", "axis_counterexample", side]


def test_incomplete_reverse_review_gets_one_targeted_retry_and_conflict_fails():
    class AI:
        def __init__(self, wrong=False):
            self.calls = []
            self.wrong = wrong

        async def request(self, node, prompt, data, **kw):
            self.calls.append(node)
            if node == "axis_meaning":
                return {"reason": "r", "field": "off", "true": "离岗", "false": "在岗*"}
            if len(self.calls) == 2:
                return {"proof": "p", "field": "off", "columns": {"离岗": True}}
            return {"proof": "p", "field": "off", "columns": {"离岗": not self.wrong, "在岗*": self.wrong}}

    def evaluate(ai):
        return asyncio.run(
            verify_axis(
                ai,
                {"scope": {}, "documents": {}, "sheets": {}},
                {"off": ["是否离岗"]},
                {"g": {"off": True}},
                tables(),
                ["柜员", "店长"],
                lambda *_: None,
            )
        )

    ai = AI()
    assert evaluate(ai)["false"] == "在岗*"
    assert ai.calls == ["axis_meaning", "axis_counterexample", "axis_counterexample"]
    with pytest.raises(NeedEvidence):
        evaluate(AI(True))


def test_flattening_two_class_axes_is_rejected_and_literal_prefix_is_restored():
    selectors = {"A": {"category": ["高级", "内部短期"]}, "B": {"category": ["高级", "外部短期"]}}
    config = {
        "staff": ["是否内部", "M.kind=='staff'"],
        "vendor": ["是否外部", "M.kind=='external'"],
        "stage": ["周期", "iff(M.days<5,'短期','长期')"],
    }
    conditions = {"A": "M.level == '高级' and M.stage=='短期'", "B": 'M.level=="高级" and M.stage == "短期"'}
    with pytest.raises(NeedEvidence, match="完全相同"):
        check_categories(conditions)
    fixed = composite_labels(selectors, conditions, config)
    check_categories(fixed)
    assert "M.staff" in fixed["A"] and "M.vendor" in fixed["B"]


@pytest.mark.parametrize("status,duration", [("内部", "短期"), ("夜班", "加急"), ("Remote", "Gold")])
def test_predicate_tokens_are_not_classification_outputs(status, duration):
    full = status + duration
    metrics = {
        "flag": ["是否" + status, "M.shift == 'X'"],
        "label": ["渠道", f'iff(M.term == "{duration}", "{full}", iff(M.flag, "长约", None))'],
    }
    selectors = {"a": {"category": ["3", full]}}
    original = {"a": f"M.level == '3' and M.label == '{full}'"}
    assert output_labels(metrics["label"][1]) == {full, "长约"}
    assert composite_labels(selectors, original, metrics) == original
    short = {"a": f"M.level == '3' and M.label == '{duration}'"}
    assert composite_labels(selectors, short, metrics) == original
    assert output_labels("concat(iff(M.day,'早','晚'),'班')") == {"早班", "晚班"}


@pytest.mark.parametrize("expr", ["q('d','unique',F.item)", "M.label", "iff(M.ok,'内部短期','短期')"])
def test_unknown_and_mixed_return_types_do_not_authorize_splitting(expr):
    dims = {"a": {"category": ["一级", "内部短期"]}}
    raw = {"a": "M.level == '一级' and M.term == '内部短期'"}
    metrics = {"flag": ["是否内部", "M.staff"], "term": ["周期", expr]}
    assert composite_labels(dims, raw, metrics) == raw


@pytest.fixture
def coverage(tmp_path):
    path = tmp_path / "schedule.csv"
    path.write_bytes(b"n\n2\n\n3\n6\n")
    inv = dict(scope=dict(period="2031Q1"), sheets={"a": dict(
        name=path.name, sheet="CSV", sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )})
    binding = dict(primary="clock", keys=["$row"], tables=dict(clock=dict(source="a", fields={"n": [1, "number"]})))
    base = dict(where="F.n > 0", metrics={
        "days": ["天数", "q('$project','unique',F.n)", "登记"],
        "internal": ["是否内部", "M.days < 3", "内部条件"],
        "term": ["阶段", "iff(M.days < 4, '短期', '长期')", "周期规则"],
    })
    return CategoryCoverage([path], inv, binding, base, "days")


def test_change_can_never_trade_an_earlier_match_for_another_row(coverage):
    reports = []
    old = {"A": "M.days <= 3", "B": "M.days > 3"}
    worse = {"A": "M.days < 3", "B": "M.days > 3"}
    assert coverage.choose(old, worse, None, reports.append) == old
    assert reports[-1]["decision"] == "rollback" and reports[-1]["lost"] == 1
    assert reports[-1]["examples"][0].endswith("!4")
    swapped = {"B": "M.days <= 3", "A": "M.days > 3"}
    assert coverage.choose(old, swapped, None, reports.append) == old
    assert reports[-1]["changed"] == 3
    with pytest.raises(NeedEvidence, match="1 行丢失"):
        coverage.choose({"A": "M.days <= 3"}, {"A": "M.days >= 3"}, None, reports.append)


def test_proved_overlap_repair_and_explicit_zero(coverage):
    old = {"A": "M.term == '短期'", "B": "M.term == '短期'"}
    new = {"A": "M.internal", "B": "not M.internal"}
    reports = []
    assert coverage.choose(old, new, "M.days > 3", reports.append) == new
    assert reports[-1]["fixed"] == 2
    assert coverage.gaps("iff(M.days > 3, 0, None)", new)["missing"] == 2


@pytest.mark.parametrize("text", [
    "True", "M.internal", "M.days == 2", "M.term == '长期'", "M.term == '短期'",
    "M.term == '短期' and M.other", "M.term == '短期' or True",
])
def test_repairs_cannot_borrow_another_label_or_drop_an_axis(text, coverage):
    selectors = {"A": {"category": ["内部短期"]}, "B": {"category": ["外部长期"]}}
    metrics = dict(coverage.draft["metrics"], other=["是否外部", "not M.internal"])
    with pytest.raises(NeedEvidence):
        check_repair_expression(text, metrics, selectors, "A")
    check_repair_expression("M.internal and M.term == '短期'", metrics, selectors, "A")


def test_collapsed_groups_do_not_authorize_cross_table_changes(coverage):
    old = {"A": "M.days < 3", "B": "M.days >= 3"}
    new = {"A": "M.days > 3", "B": "M.days <= 3"}
    reports = []
    assert coverage.choose(old, new, None, reports.append,
                           collapsed={"A": ("first", "同名"), "B": ("second", "同名")}) == old
    assert reports[-1]["changed"] == 2


def test_review_can_only_repair_the_classification_and_preserves_exemptions(coverage, tmp_path):
    class AI:
        async def request(self, node, prompt, packet, **opts):
            assert node == "line_axes" and opts["review"] is True
            assert len(packet["examples"]) == 1
            return {"categories": {"C1": "M.term == '短期'"}, "proof": "第一档只要求短期"}

    tables = {"G": dict(rates=[2], body=[["短期", "标准", "5%"]], source="等级表")}
    selectors, detail = regions(tables)
    rule = dict(categories={"C1": "M.internal"}, columns={"G": 3}, bands={"G": {"1": "True"}})
    original = dict(rule=rule, source="费率表")
    gaps = coverage.gaps("iff(M.internal, 0.05, iff(M.days>3,0,None))", rule["categories"])
    new = asyncio.run(repair_categories(
        AI(), Journal(tmp_path), 0, {"name":"工时奖"}, selectors, tables, detail,
        coverage.draft["metrics"], coverage, original, "M.days>3", gaps,
    ))
    assert new["expression"].startswith("iff(M.days>3,0,")
    assert new["cells"][0]["raw"] == "5%"
    assert coverage.gaps(new["expression"], new["rule"]["categories"])["missing"] == 0
    assert original["rule"]["categories"] == {"C1": "M.internal"}


def test_only_confirmed_percentage_occurrences_are_selectable():
    from bonus_agent.calculation_tariffs import confirmed_percentages
    answer = ("计算 30% 方案\n模型建议 50%\n「工时」问题 123456789abc 经办人答复："
              "夜班 2％，特勤 2%，免奖 0%，排除 -7%、120% 和裸数 17。")
    values = confirmed_percentages({"scope":{"answer":answer}})
    assert [x["value"] for x in values.values()] == ["0.02","0.02","0"]
    assert values["U1"]["offset"] != values["U2"]["offset"]


@pytest.mark.parametrize("mode",["normal","unknown","wrong_card","reopen"])
def test_operator_supplement_only_fills_missing_not_existing_or_zero(coverage,tmp_path,mode):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_contracts import InvalidReply
    from bonus_agent.calculation_expression import expression
    calls=[]
    class Agent:
        agent_led=True
        async def request(self,node,prompt,packet,**opts):
            calls.append(node)
            if node=="line_axes":
                return dict(question="原表没有外部短期这一档。")
            assert node=="supplemental_rates" and opts["review"]
            if "correction" in packet and mode=="unknown":
                return dict(assignments={"X1":dict(rate_id="U8",why="坚持不存在的来源")},proof="不通过")
            assert list(packet["slots"])==["X1"]
            slot=packet["slots"]["X1"]
            assert slot["values"]=={"internal":False,"term":"短期"} and slot["count"]==1
            assert slot["bands"]==[["3天及以上"]]
            return dict(assignments={"X1":dict(rate_id="U8" if mode=="unknown" else "U1",
                                               why="经办人确认外部短期")},proof="工时奖")
    answer="「工时」问题 123456789abc 经办人答复：外部短期三天起给 1.75%。"
    h=Workflow(None,Agent(),tmp_path/"calc",list(coverage.files.values()),dict(answer=answer))
    spec=h.identify()
    selectors={"C1":dict(category=["内部短期"],table="T",bands={"1":["3天及以上"]})}
    rule=dict(categories={"C1":"M.internal and M.term == '短期'"},bands={"T":{"1":"M.days >= 3"}})
    bound=dict(expression="iff(M.internal,0.05,iff(M.days>3,0,None))",rule=rule,source="时长表")
    gaps=coverage.gaps(bound["expression"],rule["categories"])
    h.j.capture("rate-coverage-0",gaps)
    def attempt():
        return asyncio.run(repair_categories(h.model,h.j,0,dict(name="工时奖"),selectors,{}, {},
                          coverage.draft["metrics"],coverage,bound,None,gaps))
    if mode in ("reopen","wrong_card"):
        with pytest.raises(WaitingForUser) as e:
            attempt()
        card=e.value.card
        assert calls==["line_axes"]
    coverage.inv["scope"]["answer"]=answer
    if mode in ("reopen","wrong_card"):
        async def inventory():
            return coverage.inv
        asyncio.run(h.j.step("inventory",spec,inventory))
        h.j.put("classified",{})
        h.recheck_sources(card["issue_id"])
        if mode=="wrong_card":
            selectors["C1"]["category"]=["不同档位"]
            with pytest.raises(WaitingForUser):
                attempt()
            assert h.j.read("interaction")==card and calls==["line_axes"]
            return
    if mode=="unknown":
        with pytest.raises((InvalidReply,NeedEvidence,WaitingForUser)):
            attempt()
        assert not h.j.has("confirmed-rates-check-0")
        return
    new=attempt()
    program,rows=coverage.population
    assert [program.eval(expression(new["expression"]),ctx) for _,ctx in rows]==[
        Decimal("0.05"),Decimal("0.0175"),Decimal("0")]
    assert h.j.read("confirmed-rates-check-0")["unchanged"]==2
    assert attempt()==new and calls.count("supplemental_rates")==1
    if mode=="reopen":
        assert h.j.read("archived-"+card["issue_id"])==card and not h.j.has("interaction")
        from bonus_agent.calculation_tariffs import select_physical_rate
        task=dict(scope=coverage.inv["scope"],channel="第二项",
                  columns={"day":dict(allowed_columns={"2":"晚班"})},
                  choices={"x":dict(table="day",bands={"8":[]})})
        class Second:
            async def request(self,node,prompt,packet,**kwargs):
                calls.append(node)
                assert node=="line_rate"
                if "rate_sources" not in packet:
                    return dict(question="缺少补充费率表，是否可以按答复匹配？")
                sources=packet["rate_sources"]
                assert sources["entries"]["U1"]["literal"]=="1.75%"
                assert sources["previous_question"].endswith("按答复匹配？")
                return dict(columns={"day":2},categories={"x":"M.internal"},bands={"day":{"8":"True"}},proof="原表")
        h.model.model=Second()
        with pytest.raises(WaitingForUser) as e2:
            asyncio.run(h.model.request("line_rate","选表",task,review=True,maximum=4100))
        h.j.put("line_sources",{})
        h.recheck_sources(e2.value.card["issue_id"])
        assert attempt()==new and h.model.checking_rates()
        with pytest.raises(WaitingForUser):
            asyncio.run(select_physical_rate(h.model,h.j,1,"选表",dict(task,channel="其他")))
        assert h.model.checking_rates()
        rule2=asyncio.run(select_physical_rate(h.model,h.j,1,"选表",task))
        assert rule2["columns"]=={"day":2} and not h.j.has("interaction")
        assert calls==["line_axes","supplemental_rates","line_rate","line_rate"]


def test_rate_and_unit_boundaries_are_derived_from_table():
    grid = [["7-11万", "3%"], ["11万以上", "1.2%"], ["7万以下", "5%"]]
    steps = amount_steps(grid, 1)
    assert [(Decimal(a), Decimal(b)) for a, b, _ in steps] == [
        (0, Decimal(".05")),
        (70000, Decimal(".03")),
        (110000, Decimal(".012")),
    ]
    with pytest.raises(NeedEvidence):
        amount_steps(grid[:2], 1)
    assert limits(["<10%", "10%（含）-20%（含）", "20%+"]) == [("<", "0.1"), ("<=", "0.2")]
    with pytest.raises(NeedEvidence):
        limits(["<10%（含）", "10%（含）以上"])
    with pytest.raises(NeedEvidence):
        limits(["0-20%", "30%+"])
    assert ">=0.3" in margin_formula([["30%以上（含30%）", "1.5"], ["其他", "1"]], 1)


def test_no_unmetered_retries_or_shared_budget_overspend(tmp_path):
    path = tmp_path / "ledger.db"
    one, two = Meter(path, 4100), Meter(path, 4100)

    def reserve(s):
        return s.reserve("r", "a", "b", b'{"max_tokens":100}')

    call = reserve(one)
    with pytest.raises(SessionStop):
        reserve(two)
    one.finish(call, None, None, 1, not_sent=True)
    call = reserve(two)
    with pytest.raises(SessionStop):
        two.finish(call, None, None, 1)
    assert one.summary()["reserved"] > 0
    with pytest.raises(SessionStop):
        reserve(one)
    with pytest.raises(SessionStop):
        one.finish(call, {"prompt_tokens": 1, "completion_tokens": 1}, "", 1)
    with pytest.raises(SessionStop):
        Meter(path, 4101)


def test_usage_counts_reported_or_component_sum_whichever_is_larger(tmp_path):
    m = Meter(tmp_path / "u", 10000)
    seq = m.reserve("a", "b", "c", b'{"max_tokens":1024}')
    assert m.finish(seq, {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 21}, "id", 0.1) == 30
    assert m.summary("a") == dict(calls=1, used=30, reserved=0)


def test_journal_rejects_modified_checkpoint_and_source(tmp_path):
    original = tmp_path / "a.md"
    original.write_text("v1")
    client = Workflow(None, None, tmp_path / "result", [original], {"period": "2030-05"})
    client.verify_sources()
    original.write_text("v2")
    with pytest.raises(NeedEvidence):
        client.verify_sources()

    async def build():
        return {"value": 1}

    j = client.j
    asyncio.run(j.step("node", {}, build))
    j.put("node", {"value": 2})
    with pytest.raises(NeedEvidence):
        asyncio.run(j.step("node", {}, build))


def test_cli_requires_bound_preview_without_reaching_allocation(tmp_path):
    work = Journal(tmp_path)
    host = SimpleNamespace(j=work, verify_sources=lambda: None)
    with pytest.raises(NeedEvidence):
        asyncio.run(run(host, "A"))
    work.put("awaiting-confirmation", dict(basis_id="A", sha256="bad"))
    (tmp_path / "basis").mkdir()
    (tmp_path / "basis" / "preview.xlsx").write_bytes(b"changed")
    with pytest.raises(NeedEvidence):
        asyncio.run(run(host, "A"))
    with pytest.raises(NeedEvidence):
        asyncio.run(run(host, "B"))
    assert not work.has("local-confirmation")


def test_manifest_is_a_local_allowlist(tmp_path):
    p = tmp_path / "test"
    p.mkdir()
    path = p / "input.json"
    (tmp_path / "adjacent.txt").write_text("private")
    (p / "data.md").write_text("rules")

    def read(f):
        path.write_text(json.dumps({"scope": {"period": "2030-05"}, "files": f}))
        return manifest(path)

    with pytest.raises(ValueError):
        read(["../adjacent.txt"])
    with pytest.raises(ValueError):
        read(["data.md", "data.md"])
    assert read(["data.md"])[0] == [p.resolve() / "data.md"]


def test_excel_literals_are_data_not_formula_fragments():
    assert literal('a"&A1&"b') == '"a""&A1&""b"'
    with pytest.raises(ProjectionLimit):
        literal("x" * 241)


def test_named_percentages_follow_their_role_after_reordering():
    from bonus_agent.calculation_distribution import apply_named_shares, named_shares

    schema = {
        "people": [
            dict(
                source="staff",
                columns={
                    "a": [4, "text", "顾问1"],
                    "b": [5, "text", "顾问2"],
                    "override": [6, "text", "分配比例"],
                },
            )
        ]
    }
    sample = ["甲80%，乙20%"]
    inv = dict(sheets={"staff": {"columns": [[6, "分配比例", 12, 1, sample]]}})
    parsed = named_shares(schema, inv)
    original = {"顾问": dict(dataset="people", pairs=[dict(name="a"), dict(name="b")])}
    assert apply_named_shares(original, parsed)["顾问"]["text_share"] == "override"
    assert "text_share" not in original["顾问"]
    original["顾问"]["text_share"] = "other"
    with pytest.raises(NeedEvidence):
        apply_named_shares(original, parsed)
    sample[0] = "80%"
    assert not named_shares(schema, inv)
    sample[0] = "处理中的金额"
    assert not named_shares(schema, inv)


def test_monthly_output_follows_typed_key_and_keeps_unrounded_people(tmp_path):
    from io import BytesIO
    from openpyxl import load_workbook
    from bonus_agent.calculation_run import NeedEvidence
    from bonus_agent.calculation_attestation import worksheet_summary
    from bonus_agent.mcp.calculator import Snapshots
    from bonus_core.calculator.excel_projection import month_key
    from tests.test_calculator_protocol import lab_plan, split

    snap = Snapshots(tmp_path, "demo")
    plan = lab_plan()
    source = plan["tables"]["events"]
    source["fields"]["cycle"] = {"kind": "month"}
    plan["population"]["keys"].append("cycle")
    for row in source["rows"]:
        row["cycle"] = row["date"][:7]
    assert month_key(plan, ["team", "cycle"]) == "cycle"
    assert month_key(plan, ["team"]) is None
    ambiguous = {**source, "fields": {**source["fields"], "team": "month"}}
    assert month_key(dict(plan, tables={"events": ambiguous}), ["team", "cycle"]) is None
    rec = snap.calculate(plan)
    rows = snap.read(rec["result_id"], "objects", 0, 10)["items"]
    final = snap.allocate(rec["result_id"], split())
    for item in (rec, final):
        data = snap.workbook(item["result_id"])[1]
        sheet = worksheet_summary(data, item, rows, 2, plan)
        assert [r[4] for r in sheet["periods"]["rows"]] == ["42.00", "50.00", "6.00", "98.00"]
        book = load_workbook(BytesIO(data), read_only=True, data_only=True)
        assert book.sheetnames[:2] == ["对象明细", "核算汇总"]
        assert book.active.title == "对象明细"
        if item is final:
            assert sheet["periods"]["allocation_header"]
            assert list(book["对象明细"].values)[1][-1] == 0
            ledger = list(book["核算汇总"].values)
            assert ledger[-2][2:7] == (42, 50, 6, 98, 98)
        book.close()
    rows[0]["alloc"] = "0"
    with pytest.raises(NeedEvidence, match="明细独立累加"):
        worksheet_summary(data, final, rows, 2, plan)


def test_review_reads_subtotals_from_same_export_and_recomputes_all_rows(tmp_path):
    from bonus_agent.calculation_run import NeedEvidence
    from bonus_agent.calculation_workflow import Workflow, Journal
    from bonus_agent.mcp.calculator import Snapshots
    from tests.test_calculator_protocol import lab_plan, op
    snap = Snapshots(tmp_path, "demo")
    plan = lab_plan()
    plan["metrics"]["flat"] = 3
    plan["metrics"]["sum"] = op("add", {"ref": "pay"}, {"ref": "flat"})
    plan["amount"] = "sum"
    receipt = snap.calculate(plan)
    rid = receipt["result_id"]
    rows = snap.read(rid, "objects", 0, 10)["items"]
    sha, content = snap.workbook(rid)
    t = Journal(tmp_path / "proof")
    t.put("export", dict(result_id=rid, sha256=sha))
    (t.root / "preview.xlsx").write_bytes(content)
    report = Workflow.report_evidence(t, receipt, rows, 2)
    assert report["sha256"] == sha and report["lines"] == 2
    assert [(x["metric"], x["amount"]) for x in report["metric_subtotals"]] == [
        ("pay", "98.00"), ("flat", "6.00")
    ]
    with pytest.raises(NeedEvidence, match="精度"):
        Workflow.report_evidence(t, receipt, rows, 3)
    rows[-1]["metrics"]["flat"] = "0"
    with pytest.raises(NeedEvidence, match="全量明细"):
        Workflow.report_evidence(t, receipt, rows, 2)
    (t.root / "preview.xlsx").write_bytes(b"wrong")
    with pytest.raises(NeedEvidence, match="回执"):
        Workflow.report_evidence(t, receipt, rows, 2)


def test_export_cache_respects_actual_type_per_branch_and_reference(tmp_path):
    from io import BytesIO
    import openpyxl
    from bonus_agent.mcp.calculator import Snapshots
    from tests.test_calculator_protocol import lab_plan, op

    snap = Snapshots(tmp_path, "demo")
    plan = lab_plan()
    plan["metrics"].update({
        "band": op("if", op("lt", {"ref": "n"}, 5), "2", {"num": "2"}),
        "alias": {"ref": "band"},
        "code": op("if", op("eq", {"ref": "band"}, "2"), "002", "001"),
    })
    rid = snap.calculate(plan)["result_id"]
    old = snap.root / "export-v4" / rid
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(snap._save("reports", b"old"), encoding="ascii")
    xlsx = snap.workbook(rid)[1]
    assert snap.download(rid, old.read_text("ascii")) == b"old"
    book = openpyxl.load_workbook(BytesIO(xlsx), data_only=True)
    rows = list(book["对象明细"].values)
    assert rows[1][-3:] == ("2", "2", "002")
    assert rows[2][-3:] == (2, 2, "001")
    book.close()


def test_long_decimal_total_stays_a_formula_and_query_cache_is_read_only(tmp_path):
    from io import BytesIO

    import openpyxl

    from bonus_agent.mcp.calculator import Snapshots
    from tests.test_calculator_protocol import lab_plan, op

    snap = Snapshots(tmp_path, "demo")
    plan = lab_plan()
    # Apply fractional coefficients with more than 15 significant digits.
    plan["metrics"]["gross"] = op("div", {"ref": "pay"}, 3)
    plan["amount"] = "gross"
    receipt = snap.calculate(plan)
    rid = receipt["result_id"]
    view = snap.read(rid, "objects", 0, 2)
    view["items"][0]["alloc"] = "wrong"
    assert snap.read(rid, "objects", 0, 2)["items"][0]["alloc"] != "wrong"
    xlsx = snap.workbook(rid)[1]
    wb = openpyxl.load_workbook(BytesIO(xlsx), data_only=False)
    assert wb["汇总"]["B7"].data_type == "f"
    wb.close()
    wb = openpyxl.load_workbook(BytesIO(xlsx), data_only=True)
    assert wb["汇总"]["B7"].value == 32.67
    wb.close()


@pytest.mark.parametrize("mode", ["connect", "read", "invalid_json"])
def test_provider_retries_only_when_safe(tmp_path, monkeypatch, mode):
    import httpx

    from bonus_agent.calculation_session import DeepSeekSession

    calls = []

    async def no_delay(*_):
        return None

    class Client:
        def __init__(self, **kw):
            assert not kw["follow_redirects"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, url, **kw):
            calls.append(url)
            if mode == "connect" and len(calls) == 1:
                raise httpx.ConnectTimeout("fail")
            if mode == "read":
                raise httpx.ReadTimeout("unknown cost")
            content = "{" if mode == "invalid_json" and len(calls) == 1 else '{"ok":true}'
            return httpx.Response(
                200,
                json={
                    "id": str(len(calls)),
                    "usage": {"prompt_tokens": 23, "completion_tokens": 9},
                    "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(asyncio, "sleep", no_delay)
    ai = object.__new__(DeepSeekSession)
    ai.models = [SimpleNamespace(model="example", api_key="unused")]
    ai.meter = Meter(tmp_path / "meter", 90000)
    ai.run = "demo"
    ai.stop = lambda: False
    ai.on_tick = lambda **_: None
    if mode == "read":
        with pytest.raises(SessionStop, match="预留"):
            asyncio.run(ai.request("n", "test", {}))
        assert len(calls) == 1 and ai.meter.summary()["reserved"] > 0
    else:
        assert asyncio.run(ai.request("n", "test", {}))["ok"]
        assert len(calls) == 2
        assert ai.meter.summary() == dict(calls=2, used=32 if mode == "connect" else 64, reserved=0)
