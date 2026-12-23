"""Different business grains, units and batches, without a scenario registry."""

from base64 import b64encode
from io import BytesIO
from decimal import Decimal
import subprocess
import sys

import pytest
from hypothesis import given, settings, strategies as st

pytest.importorskip("mcp.server")
from openpyxl import Workbook

from bonus_agent.mcp.calculator import Snapshots
from bonus_core.calculator.program import compute
from tests import test_calculator_protocol
from tests.test_calculator_protocol import lab_plan, op, query, split

calc = test_calculator_protocol.calc


def test_standalone_service_never_imports_agent_worker_web_or_providers(tmp_path):
    code = """from bonus_agent.mcp.server import create_app
import sys
app=create_app(sys.argv[1],"z"*42)
assert [r.path for r in app.routes]==['/mcp']
assert not any(x.startswith(('bonus_agent.llm','bonus_agent.agent_worker','bonus_agent.scenarios',
 'bonus_agent.case_service','bonus_agent.agent_cases','bonus_agent.commission','bonus_agent.web',
 'bonus_agent.calculation_agent','openai')) for x in sys.modules)
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path)], check=True, timeout=90)


def test_arbitrary_workbook_names_types_grouping_boundaries_and_trace(calc):
    book = Workbook()
    sh = book.active
    sh.title = "勤工助学"
    sh.append(["保留原始考勤"])
    sh.append(["校区", "工号", "折算比例", "入账月", "小时", "无关公式"])
    for row in [
        ["东", "001", 0.5, 203104, 40],
        ["东", "001", 0.5, 203105, 20],
        ["南", "002", 1, 203106, 20],
        ["南", "003", 1, 203103, 9],
    ]:
        sh.append(row + ["=1+2"])
        sh.cell(sh.max_row, 3).number_format = "0%"
    buf = BytesIO()
    book.save(buf)
    imp = calc.call("bonus_import", name="非销售.xlsx", content_base64=b64encode(buf.getvalue()).decode())
    sid = imp["source_id"]
    facts = calc.call("bonus_inspect", source_id=sid, sheet="勤工助学", group_by=[2])
    assert sum(r["count"] for r in facts["items"]) == 6
    assert any(r["examples"] == [3, 4] for r in facts["items"])
    fields = {
        "id": {"column": "工号", "kind": "id"},
        "month": {"column": 4, "kind": "month"},
        "hours": {"column": 5, "kind": "number"},
        "rate": {"column": 3, "kind": "ratio"},
    }
    plan = {
        "period": "2031Q2",
        "tables": {"t": {"fields": fields, "source_id": sid, "sheet": "勤工助学", "header": 2}},
        "population": {"dataset": "t", "keys": ["id"], "where": op("in_period", {"field": "month"})},
        "schedules": {
            "w": {
                "method": "progressive",
                "negative": "error",
                "steps": [
                    {"lower": 0, "inclusive": True, "rate": 10},
                    {"lower": 20, "inclusive": True, "rate": 15},
                ],
            }
        },
        "metrics": {
            "units": {
                "query": {
                    "dataset": "$project",
                    "aggregate": "sum",
                    "nulls": "error",
                    "empty": "error",
                    "value": op("mul", {"field": "hours"}, {"field": "rate"}),
                }
            },
            "fee": {"tier": {"schedule": "w", "value": {"ref": "units"}, "output": "amount"}},
        },
        "amount": "fee",
        "digits": 2,
    }
    first = calc.call("bonus_calculate", plan=plan)
    assert first["total"] == "550.00", first
    trace = calc.call("bonus_trace", result_id=first["result_id"], key='["001"]', metric="fee")
    assert "勤工助学!3" in str(trace) and "勤工助学!4" in str(trace)
    fields["rate"]["unit"] = "percent"
    assert "100" in calc.call("bonus_calculate", plan=plan)["error"]["message"]
    fields["rate"] = {"column": 6, "kind": "number"}
    issue = calc.call("bonus_calculate", plan=plan)
    assert "公式" in issue["error"]["message"] and "勤工助学!3" in issue["error"]["location"]


def test_reuse_prior_objects_for_employee_caps_and_new_rule(calc):
    # Policy change: a cap of 49 per research team rather than a plant's straight rate.
    a = calc.call("bonus_calculate", plan=lab_plan())
    plan = {
        "period": "2031Q2",
        "tables": {
            "previous": {
                "result_id": a["result_id"],
                "view": "objects",
                "fields": {"org": {"kind": "text", "column": "key.team"}, "alloc": "money"},
            }
        },
        "population": {"dataset": "previous", "keys": ["org"], "where": True},
        "metrics": {"base": query("$project", "sum", "alloc"), "pay": op("min", 49, {"ref": "base"})},
        "amount": "pay",
        "digits": 2,
    }
    assert calc.call("bonus_calculate", plan=plan)["total"] == "97.00"
    plan["metrics"]["pay"]["args"][0] = 20
    assert calc.call("bonus_calculate", plan=plan)["total"] == "40.00"
    assert calc.call("bonus_read", result_id=a["result_id"])["total"] == "98.00"


def test_shares_conflicting_personnel_and_positive_counterexample(calc):
    b = calc.call("bonus_calculate", plan=lab_plan())["result_id"]
    spec = {
        "tables": {
            "helpers": {
                "fields": {"g": "text", "a": "text", "b": "text", "percent": "text"},
                "rows": [
                    {"g": "X", "a": "A", "b": None, "percent": None},
                    {"g": "Y", "a": "A", "b": "B", "percent": "A 40%,B 60%"},
                ],
            }
        },
        "roles": {
            "mentor": {
                "rate": 1,
                "recipients": {
                    "kind": "columns",
                    "dataset": "helpers",
                    "match": {"g": {"key": "team"}},
                    "text_share": "percent",
                    "pairs": [{"name": "a"}, {"name": "b"}],
                    "missing_share": "single",
                    "default_share": 1,
                    "duplicates": "error",
                    "missing": "error",
                },
            }
        },
        "rounding": {"when": "after_sum", "digits": 2},
    }
    clean = calc.call("bonus_allocate", basis_id=b, allocation=spec)
    people = calc.call("bonus_read", result_id=clean["result_id"], view="people")["items"]
    assert {p["name"]: p["amount"] for p in people} == {"A": "68.00", "B": "30.00"}
    spec["tables"]["helpers"]["rows"][0]["b"] = "B"
    err = calc.call("bonus_allocate", basis_id=b, allocation=spec)
    assert err["basis_id"] == b and err["error"]["key"] == '["X"]'
    assert "不能猜测" in err["error"]["message"]
    assert calc.call("bonus_read", result_id=clean["result_id"], view="people")["items"] == people


def test_equal_weight_pool_rounding_and_negative_retention(calc):
    plan = lab_plan()
    plan["metrics"]["pay"] = op("div", {"ref": "n"}, query("$population", "sum", "points"))
    plan["metrics"]["raw"] = op("mul", {"ref": "pay"}, 100)
    plan["metrics"]["net"] = op("round", {"ref": "raw"}, 2)
    plan.update(gross="raw", net="raw", amount="net")
    assert calc.call("bonus_calculate", plan=plan)["total"] == "100.00"
    plan = lab_plan()
    plan["tables"]["events"]["rows"][1]["points"] = "-5"
    plan["metrics"]["retain"] = op("max", 0, op("mul", {"ref": "pay"}, {"num": "20%"}))
    plan["metrics"]["net"] = op("sub", {"ref": "pay"}, {"ref": "retain"})
    plan.update(gross="pay", net="net", amount="net", holds={"retain": "保留"})
    got = calc.call("bonus_calculate", plan=plan)
    assert got["total"] == "22.00" and Decimal(got["totals"]["保留"]) == 10
    plan["metrics"]["net"] = {"ref": "pay"}
    assert calc.call("bonus_calculate", plan=plan)["error"]["kind"] == "balance"


def test_missing_duplicate_unknown_operator_and_zero_denominator(calc):
    p = lab_plan()
    p["tables"]["rates"]["rows"].pop()
    result = calc.call("bonus_calculate", plan=p)
    assert result["error"]["details"]["failure_code"] == "lookup_empty"
    assert result["error"]["key"] == '["Y"]'
    p = lab_plan()
    p["tables"]["rates"]["rows"].append({"group": "X", "per": 14})
    assert calc.call("bonus_calculate", plan=p)["error"]["kind"] == "duplicate"
    p["metrics"]["pay"] = op("div", {"ref": "n"}, 0)
    fail = calc.call("bonus_calculate", plan=p)
    assert (
        fail["error"]["metric"] == "pay" and fail["error"]["details"]["failure_code"] == "zero_denominator"
    )
    p["metrics"]["pay"] = op("unregistered_function", 1)
    assert calc.call("bonus_calculate", plan=p)["error"]["kind"] == "unsupported"
    p["metrics"]["pay"] = {"num": "1e999999"}
    assert calc.call("bonus_calculate", plan=p)["status"] == "invalid"


def test_immutable_artifacts_and_account_isolation(tmp_path):
    a = Snapshots(tmp_path, "a")
    b = Snapshots(tmp_path, "b")
    rid = a.calculate(lab_plan())["result_id"]
    with pytest.raises(ValueError):
        b.read(rid, "summary", 0, 5)
    exported = a.export(rid, None, "")
    with pytest.raises(ValueError):
        b.download(rid, exported["sha256"])
    with pytest.raises(ValueError):
        a.download("a" * 64, exported["sha256"])
    (a.root / "results" / rid).write_bytes(b"{}")
    with pytest.raises(ValueError, match="摘要"):
        a.allocate(rid, split())


@given(st.lists(st.integers(-10000, 10000), min_size=1, max_size=18), st.integers(0, 100))
@settings(max_examples=80, deadline=None)
def test_percentage_and_half_up_rounding_against_exact_integers(values, rate):
    p = {
        "period": "2035",
        "tables": {
            "t": {
                "fields": {"group": "text", "amount": "money"},
                "rows": [{"group": "g", "amount": str(Decimal(v) / 100)} for v in values],
            }
        },
        "population": {"dataset": "t", "keys": ["group"], "where": True},
        "metrics": {
            "sum": query("$project", "sum", "amount"),
            "bonus": op("mul", {"ref": "sum"}, {"num": str(rate) + "%"}),
        },
        "amount": "bonus",
        "digits": 2,
    }
    _, basis = compute(p, None)
    units = sum(values) * rate
    expected = Decimal((abs(units) + 50) // 100 * (-1 if units < 0 else 1)) / 100
    assert basis["totals"]["可分配"] == expected
