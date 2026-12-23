"""Adversarial business contracts. No model calls, archived workbooks or case IDs."""

from __future__ import annotations

import asyncio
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
from bonus_agent.calculation_session import Meter, SessionStop
from bonus_agent.calculation_tariffs import check_categories, composite_labels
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
