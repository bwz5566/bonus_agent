"""Default Web+MCP tests. Real HTTP tool calls, no provider credentials."""

import base64
import hashlib
import io
import secrets

import pytest

pytest.importorskip("mcp.server")
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from bonus_agent.web import create_app, Store
from tests.test_mcp_service import PW, Peer


@pytest.fixture
def calc(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    monkeypatch.delenv("BONUS_PYTHON_WASI", raising=False)
    monkeypatch.delenv("BONUS_PUBLIC_WEB_URL", raising=False)
    store = Store(tmp_path)
    store.users.add("ops", PW, ["editor", "approver"])
    token = secrets.token_urlsafe(40)
    app = create_app(
        tmp_path, lambda: pytest.fail("unexpected model call"), mcp_user="ops", mcp_token=token
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        peer = Peer(client, token)
        peer.route = "/mcp"
        yield peer


def test_default_is_a_calculator(calc):
    tools = calc.rpc("tools/list")["tools"]
    assert {t["name"] for t in tools} == {
        "bonus_capabilities",
        "bonus_plan",
        "bonus_source",
        "bonus_draft",
        "bonus_rollup",
        "bonus_import",
        "bonus_inspect",
        "bonus_calculate",
        "bonus_check_claims",
        "bonus_allocate",
        "bonus_read",
        "bonus_trace",
        "bonus_export",
        "amount_reconcile",
        "bonus_simulate",
    }
    assert calc.http.post("/internal/cases/mcp").status_code == 404
    assert calc.http.post("/mcp").status_code == 401
    assert (
        calc.http.post("/mcp", headers={**calc.headers, "Origin": "https://example.org"}).status_code == 403
    )
    assert calc.call("amount_reconcile", values=["2.005", "-1"], expected="1.01", digits=2)["matches"]
    assert (
        calc.call("bonus_simulate", amount="1", rates={"A": "25%"}, digits=2)["scenarios"]["A"]["amount"]
        == "0.25"
    )
    for action in (
        "bonus_start",
        "bonus_next_node",
        "bonus_submit_node",
        "bonus_create_case",
        "bonus_answer",
        "bonus_review",
        "bonus_worker_jobs",
    ):
        assert calc.call(action, error=True)
    assert calc.call("bonus_calculate", plan={"scenario": "specific"})["status"] == "invalid"
    cap = calc.call("bonus_capabilities")
    assert cap["preferred_tool"] == "bonus_calculate" and "python" not in cap
    assert not cap["model_calls"] and "days_between" in cap["operators"]
    result = calc.call("bonus_calculate", plan=cap["example"])
    assert result["status"] == "calculated" and result["reviewed"] is False
    split_result = calc.call(
        "bonus_allocate", basis_id=result["result_id"], allocation=cap["allocation_example"]
    )
    assert split_result["distribution"]["checks"]["people"] == 1


def test_missing_rate_identifies_original_row_and_missing_dependency(calc):
    source = calc.call("bonus_import", name="hours.csv",
                       content_base64=base64.b64encode(b"time\n0\n\n8\n").decode())
    contract = dict(
        period="2030Q4",
        tables={"t": dict(source_id=source["source_id"], sheet="CSV", fields={"time": "number"})},
        population=dict(dataset="t", keys=["$row"], where=True),
        metrics={
            "time": {"query": dict(dataset="$project", aggregate="sum", value={"field": "time"},
                                  match={}, empty="error", nulls="error")},
            "rate": dict(op="if", args=[dict(op="eq", args=[{"ref": "time"}, 0]), 0, None]),
            "pay": dict(op="mul", args=[{"ref":"time"}, {"ref":"rate"}]),
        },
        amount="pay", digits=2,
    )
    r = calc.call("bonus_calculate", plan=contract)
    assert r["status"] == "invalid" and r["error"]["metric"] == "pay"
    assert r["error"]["location"] == "hours.csv/CSV!4"
    assert r["error"]["details"]["null_metrics"] == ["rate"]
    assert "result_id" not in r


def test_web_bridge_is_explicit_and_credentials_are_separate(tmp_path):
    Store(tmp_path).users.add("ops", PW, ["editor"])
    token = secrets.token_urlsafe(40)
    other = secrets.token_urlsafe(40)
    opt = {"mcp_user": "ops", "mcp_token": token}
    with pytest.raises(ValueError):
        create_app(tmp_path, lambda: None, legacy_case_token=token, **opt)
    app = create_app(tmp_path, lambda: None, legacy_case_token=other, **opt)
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        assert client.post("/internal/cases/mcp", headers=Peer(client, token).headers).status_code == 401
        assert client.post("/mcp", headers=Peer(client, other).headers).status_code == 401
        peer = Peer(client, token)
        peer.route = "/mcp"
        assert "bonus_start" not in {t["name"] for t in peer.rpc("tools/list")["tools"]}
        assert client.post("/integrations/openwebui/decision").status_code == 404


def op(name, *args):
    return dict(op=name, args=list(args))


def query(dataset, agg, field, **kw):
    return {
        "query": {
            "dataset": dataset,
            "aggregate": agg,
            "value": {"field": field},
            "match": {},
            "empty": "error",
            "nulls": "error",
            **kw,
        }
    }


def lab_plan():
    # Nothing to do with sales, hospitals or fixed role columns.
    return {
        "period": "2031Q2",
        "tables": {
            "events": {
                "fields": {"team": "text", "date": "date", "points": "number"},
                "rows": [
                    {"team": "X", "date": "2031-04-12", "points": "3.5"},
                    {"team": "X", "date": "2031-06-30", "points": "0.5"},
                    {"team": "Y", "date": "2031-05-05", "points": "5"},
                    {"team": "Y", "date": "2031-07-01", "points": "8"},
                ],
            },
            "rates": {
                "fields": {"group": "text", "per": "money"},
                "rows": [{"group": "X", "per": "12.00"}, {"group": "Y", "per": "10"}],
            },
        },
        "population": {"dataset": "events", "keys": ["team"], "where": op("in_period", {"field": "date"})},
        "metrics": {
            "n": query("$project", "sum", "points"),
            "pay": op(
                "mul",
                {"ref": "n"},
                query("rates", "unique", "per", duplicates="error", match={"group": {"key": "team"}}),
            ),
        },
        "amount": "pay",
        "digits": 2,
    }


def split(a="70%", b="30%"):
    return {
        "tables": {
            "split": {
                "fields": {"dept": "text", "who": "text", "portion": "ratio"},
                "rows": [
                    {"dept": "X", "who": "=2+1", "portion": a},
                    {"dept": "X", "who": "B", "portion": b},
                    {"dept": "Y", "who": "B", "portion": "100%"},
                ],
            }
        },
        "roles": {
            "operator": {
                "rate": 1,
                "recipients": {
                    "kind": "rows",
                    "dataset": "split",
                    "match": {"dept": {"key": "team"}},
                    "pairs": [{"name": "who", "share": "portion"}],
                    "missing_share": "error",
                    "missing": "error",
                    "duplicates": "error",
                },
            }
        },
        "rounding": {"when": "after_sum", "digits": 2},
    }


def test_agent_corrects_only_distribution_and_exports(calc):
    plan = lab_plan()
    basis = calc.call("bonus_calculate", plan=plan)
    assert basis["status"] == "calculated", basis
    assert basis["total"] == "98.00" and basis["checks"]["excluded"] == 1
    basis_id = basis["result_id"]
    assert calc.call("bonus_calculate", plan=plan)["result_id"] == basis_id
    bad = calc.call("bonus_allocate", basis_id=basis_id, allocation=split("90%"))
    assert bad["status"] == "invalid" and bad["stage"] == "allocation" and bad["basis_id"] == basis_id
    assert bad["error"]["key"] == '["X"]' and "100%" in bad["error"]["message"]
    assert calc.call("bonus_read", result_id=basis_id)["total"] == "98.00"
    good = calc.call("bonus_allocate", basis_id=basis_id, allocation=split())
    assert good["status"] == "calculated" and good["basis_id"] == basis_id
    assert good["result_id"] != basis_id
    rid = good["result_id"]
    names = calc.call("bonus_read", result_id=rid, view="people")["items"]
    assert {p["name"]: p["amount"] for p in names} == {"=2+1": "33.60", "B": "64.40"}
    trace = calc.call("bonus_trace", result_id=rid, key='["X"]', metric="pay")
    assert "rates" in str(trace) and "events" in str(trace)
    export = calc.call("bonus_export", result_id=rid)
    assert export["reviewed"] is False and export["result_id"] == rid
    assert "download_url" not in export and "download_link" not in export
    assert "BONUS_PUBLIC_WEB_URL" in export["download_hint"]
    assert calc.http.get(export["download_path"], follow_redirects=False).status_code == 303
    calc.http.post("/login", data={"username": "ops", "password": PW})
    data = calc.http.get(export["download_path"]).content
    assert hashlib.sha256(data).hexdigest() == export["sha256"]
    assert data == base64.b64decode(calc.call("bonus_export", result_id=rid, offset=0)["content_base64"])
    wb = load_workbook(io.BytesIO(data))
    assert {"汇总", "对象明细", "分配明细", "人员汇总", "计算方案"} <= set(wb.sheetnames)
    assert any(cell.data_type == "f" for row in wb["汇总"] for cell in row)
    assert any(c.value == "=2+1" and c.data_type == "s" for row in wb["人员汇总"] for c in row)
    wb.close()
    assert calc.call("bonus_read", result_id="../users.yaml")["status"] == "invalid"
