"""No provider access. Exercise review framing, billing and recoverable interruptions."""

from decimal import Decimal
import asyncio
import json
import os
from types import SimpleNamespace
import httpx
import pytest
from tools import bonus_gpt as host
from bonus_agent.mcp.python_book import reconcile
from bonus_agent.mcp.python_client import request, save_interruption, restart_section
from bonus_agent.mcp.python_review import controls


def sample():
    return dict(
        projects=[dict(key="L", amount="1.005"), dict(key="R", amount="-0.005"), dict(key="W", amount="2")],
        shares=[
            dict(key="L", amount="1.005", role="printing", name="A"),
            dict(key="R", amount="-0.005", role="returns", name="A"),
            dict(key="W", amount="2", role="fund", name="A", pending=True),
        ],
        rounding="after_sum",
        total=3,
    )


@pytest.mark.parametrize("fault", ["head", "identity", "pending", "gap", "salary", "line"])
def test_independent_controls_reject_corrupted_rollups(fault):
    raw = sample()
    totals = reconcile(raw, True)
    proof = controls(raw, totals)
    assert proof["destinations"] == 2
    assert proof["named"] == 1 and proof["pending"] == 2 and proof["residual"] == 0
    if fault == "head":
        totals["total"] += Decimal("0.01")
    elif fault == "identity":
        totals["people"][1]["name"] = "B"
    elif fault == "pending":
        totals["pending"] -= Decimal("0.01")
    elif fault == "gap":
        totals["residual"] = Decimal("0.01")
    elif fault == "salary":
        totals["people"][0]["amount"] += Decimal("0.01")
    else:
        raw["shares"][0]["amount"] = "1.00"
    with pytest.raises(ValueError):
        controls(raw, totals)


def state():
    return dict(
        engine="python",
        allocation=True,
        requested_model="deepseek-flash",
        status="review_pending",
        preview=dict(next_section="rules", preview_id="v", passed=["coverage"], review_id="first"),
        known={},
        notes={},
        inputs=dict(files={}),
        history=[host.message("user", "work order")],
        steps=[],
        cells={"a": "huge_cell_to_omit"},
        bank={},
    )


def test_review_context_and_budget_fit():
    s = state()
    req = request(host, s, s["requested_model"], 1000000)
    assert req["max_output_tokens"] == 128000 and "huge_cell_to_omit" not in str(req)
    assert "只查金额规则" in req["instructions"] and "只查分配" not in req["instructions"]
    assert request(host, dict(s, preview=None), s["requested_model"], 1000000)["max_output_tokens"] == 96000
    assert request(host, s, "other", 1000000)["max_output_tokens"] == 12000
    r = host.fit_python_output(req, 40000, True)
    assert 4096 <= r["max_output_tokens"] < 40000
    wire = host.dump(dict(r, input=host.deepseek_input(r["input"]))).encode()
    assert len(wire) + host.Meter.ENVELOPE_TOKENS + r["max_output_tokens"] <= 40000
    assert host.fit_python_output(req, 900000, False, 240000)["max_output_tokens"] == 240000
    with pytest.raises(host.SessionStop):
        host.fit_python_output(req, 900000, False, 500000)
    with pytest.raises(host.ReservationTooLarge):
        host.fit_python_output(req, 1024, True)


@pytest.mark.parametrize("fail_again", [False, True])
def test_resume_old_boundary_and_only_retry_unfinished_section(tmp_path, fail_again):
    s = state()
    # Old single-pass checks at the very same history offset are not this review.
    s["interruptions"] = [
        dict(boundary=1, recoverable=True, ticket=i, limit=n) for i, n in enumerate((12000, 24000))
    ]
    args = SimpleNamespace(work=tmp_path, limit=1000000, model=s["requested_model"], allocation=True)
    ledger = host.Meter(tmp_path / "usage.sqlite", args.limit)
    calls = []

    def respond(http):
        body = json.loads(http.content)
        calls.append(body)
        cut = len(calls) == 1 or fail_again
        count = body["max_output_tokens"] if cut else 40
        return httpx.Response(
            200,
            json=dict(
                id=str(len(calls)),
                model=args.model,
                status="incomplete" if cut else "completed",
                incomplete_details={"reason": "max_output_tokens"} if cut else None,
                output=[dict(type="function_call", arguments="DO_NOT_EXECUTE" if cut else "{}")],
                usage=dict(input_tokens=300, output_tokens=count, total_tokens=count + 300),
            ),
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
            return await host.metered_turn(
                api,
                ledger,
                request(host, s, args.model, args.limit),
                "fake",
                args,
                s,
                dict(task="python", section="rules", preview_id="v", attempt=s.get("review_attempt", 0)),
                "default",
            )

    if fail_again:
        with pytest.raises(host.InterruptedTurn):
            asyncio.run(run())
        with pytest.raises(host.SessionStop):
            asyncio.run(run())
        st = json.loads((tmp_path / "chat.json").read_text("utf8"))
        assert st["status"] == "review_interrupted" and st["preview"]["review_id"] == "first"
        assert "DO_NOT_EXECUTE" not in str(st)
        restart_section(s)
        assert s["review_attempt"] == 1 and s["interruptions"] == st["interruptions"]
        with pytest.raises(host.SessionStop):
            restart_section(s)
    else:
        assert asyncio.run(run())["status"] == "completed"
    assert [c["max_output_tokens"] for c in calls] == [128000, 384000]
    assert "仅做当前复核项" in calls[1]["instructions"]
    assert ledger.summary() == dict(calls=2, used=128000 + 600 + (384000 if fail_again else 40), reserved=0)


def test_ambiguous_cost_overrides_retry_after_disconnect(tmp_path):
    s = state()
    args = SimpleNamespace(work=tmp_path, limit=1000000, model=s["requested_model"], allocation=True)
    ledger = host.Meter(tmp_path / "usage.sqlite", args.limit)
    ledger.reserve("direct", "tools", args.model, b'{"max_output_tokens": 100}')
    path = tmp_path / "chat.json"
    host.save(path, s)
    save_interruption(args, TimeoutError(), host.save)
    assert json.loads(path.read_bytes())["status"] == "usage_unresolved"
    assert ledger.summary()["reserved"] > 0


@pytest.mark.parametrize("wrong", ["unknown", "other", "paid"])
def test_cannot_retry_different_section_or_unknown_charge(wrong):
    s = state()
    s["interruptions"] = [
        dict(boundary=1, recoverable=True, section="rules", preview_id="v") for _ in range(2)
    ]
    if wrong == "unknown":
        s["interruptions"][1]["recoverable"] = False
    elif wrong == "other":
        s["preview"]["next_section"] = "allocation"
    else:
        s["paid_turn"] = []
    with pytest.raises(host.SessionStop):
        restart_section(s)


def test_different_rounding_in_controls():
    raw = sample()
    raw["projects"][1]["amount"] = "0.005"
    raw["shares"][1]["amount"] = "0.005"
    raw["total"] = "3.01"
    raw["rounding"] = "line"
    proof = controls(raw, reconcile(raw, True))
    assert proof["named"] == Decimal("1.02") and proof["residual"] == Decimal("-0.01")


wasi = pytest.mark.skipif(not os.getenv("BONUS_PYTHON_WASI"), reason="requires pinned WASI Python")


@wasi
def test_reading_headers_cannot_certify_balanced_wrong_amounts():
    from bonus_agent.mcp.python_review import review

    # Equal and opposite errors leave both row count and total unchanged.
    raw = {"jobs": {"sheets": {"repairs": [["id", "qty"], ["u", 1], ["v", 2]]}}}
    wrong = dict(projects=[dict(key="u", amount=12), dict(key="v", amount=18)], total=30)
    shallow = """rows=table('jobs')
p=report['projects']
print(rows[0],p[0])
assert len(p)>0 and all('key' in r and 'amount' in r for r in p)"""
    got = review(None, "v", ["rules"], [], "rules", shallow, raw, {}, wrong)
    assert got["status"] == "invalid" and "expect" in got["error"]
    first = "rows=table('jobs')[1:];print(len(rows))"
    observed = review(None, "v", ["rules"], [], "rules", first, raw, {}, wrong)
    assert observed["status"] == "observed" and observed["output"].strip() == "2"
    assert "result_id" not in observed and "review_id" not in observed
    recount = """for key,qty in table('jobs')[1:]:
    expect(key, D(qty)*10)"""
    got = review(None, "v", ["rules"], [], "rules", recount, raw, {}, wrong)
    assert got["status"] == "invalid" and got["differences"]["changed"] == 2
    assert "u" in got["error"] and "v" in got["error"]


@wasi
@pytest.mark.parametrize(
    "script,term",
    [
        ("expect('u',1)", "原件"),
        ("table('jobs');expect('u',1); expect('u',1)", "重复"),
        ("table('jobs');expect('other',1)", "多出"),
        ("table('jobs');expect('u',1)", "缺少"),
        ("table('jobs');expect('u','NaN')", "finite"),
        ("table('jobs');expect('u',1);expect('v',0.001)", "0.001"),
    ],
)
def test_recount_requires_complete_raw_values(script, term):
    from bonus_agent.mcp.python_review import review

    docs = {"jobs": {"sheets": {"s": [["u", 1], ["v", 0]]}}}
    report = dict(projects=[dict(key="u", amount="1"), dict(key="v", amount="0")], total=1)
    bad = review(None, "v", ["rules"], [], "rules", script, docs, {}, report)
    assert bad["status"] == "invalid" and term in bad["error"]


def test_blind_prompt_hides_previous_results_even_on_script_error():
    s = state()
    s["preview"].update(total="secret-total", example_project={"key": "item-02", "amount": "secret-project"})
    s["steps"] = [
        dict(seq=1, cell="audit", code="old", feedback=dict(status="reviewed", output="secret-output"))
    ]
    s["outcomes"] = {"a": dict(step=1, output="Q")}
    s["notes"]["a"] = "secret-note"
    for error in (False, True):
        if error:
            s["steps"].append(
                dict(
                    seq=2,
                    cell="audit",
                    code="bad-recount",
                    feedback=dict(status="invalid", error="err", section="rules"),
                )
            )
        req = request(host, s, "deepseek-flash", 500000)
        assert "expect(key, amount)" in req["instructions"]
        assert "item-02" in str(req) and "secret-" not in str(req) and "huge_cell_to_omit" not in str(req)
        assert ("bad-recount" in str(req)) == error


@wasi
def test_allocation_checks_must_catch_a_changed_owner_and_single_unit():
    from bonus_agent.mcp.python_review import review

    docs = {"b": {"sheets": {"x": [["worker", "value"], ["River", "-1.005"]]}}}
    r = dict(shares=[dict(key="1", amount="-1.005", name="River", role="operator")], digits=3)
    setup = "n,a=table('b')[1]; row=report['shares'][0]; print(n); "

    def run(code):
        return review(None, "s", ["allocation"], [], "allocation", setup + code, docs, {}, r)

    assert "name" in run("assert D(a)==D(row['amount'])")["error"]
    assert "role" in run("assert n==row['name']")["error"]
    assert "amount" in run("assert n==row['name'] and row['role']=='operator'")["error"]
    ok = run("assert n==row['name'] and row['role']=='operator' and D(a)==D(row['amount'])")
    assert ok["status"] == "verified" and ok["checks"][0]["validation"]["detected"] == [
        "name",
        "role",
        "amount",
    ]
    assert r["shares"][0]["amount"] == "-1.005" and r["shares"][0]["name"] == "River"


def test_legacy_journal_and_incomplete_receipts_are_rejected():
    from bonus_agent.mcp.python_review import progress, POLICY
    from bonus_agent.mcp.python_client import _validated

    store = SimpleNamespace(_load=lambda *a: json.dumps(dict(preview_id="v", completed=[])))
    with pytest.raises(ValueError, match="升级"):
        progress(store, "v", ["coverage", "rules"], "old")
    preview = dict(project_count=2, review_policy=POLICY)
    digest = "a" * 64
    assert not _validated("rules", dict(compared=1, amounts_digest=digest), preview)
    assert not _validated("rules", dict(compared=2), preview)
    assert _validated("rules", dict(compared=2, amounts_digest=digest), preview)
    assert not _validated("allocation", dict(detected=["amount"]), preview)


@wasi
def test_fix_reopens_checks_and_releases_only_correct_version(tmp_path):
    from bonus_agent.mcp.calculator import Snapshots
    from bonus_agent.mcp.workpaper import workpaper
    from bonus_agent.mcp.python_book import notebook

    store = Snapshots(tmp_path, "returns")
    sid = store.import_bytes("tickets.csv", b"id,qty,unit\nA,2,4.5\nB,-1,2\nC,0,6")["source_id"]
    rev = workpaper(store, None, {"T": sid}, {}, False, None)["revision"]
    first = "report=dict(projects=[dict(key=k,amount=D(q)*D(p)+off) for (k,q,p),off in zip(table('T')[1:],[1,-1,0])],total=7)"
    cov = "assert {k for k,_,_ in table('T')[1:]}=={p['key'] for p in report['projects']}"
    rule = "for k,q,p in table('T')[1:]: expect(k,D(p)*D(q))"

    def run(v, code, review_id=None):
        return notebook(store, rev, v["notebook_id"], None, "", code, False, v["preview_id"], review_id)

    v1 = notebook(store, rev, None, {"core": first}, "", "", False)
    saved = run(v1, cov)["review_id"]
    rejected = run(v1, rule, saved)
    assert rejected["differences"]["changed"] == 2 and "result_id" not in rejected
    with pytest.raises(ValueError):
        store.export(v1["preview_id"], None)
    v2 = notebook(
        store, rev, v1["notebook_id"], {"core": first.replace("[1,-1,0]", "[0,0,0]")}, "", "", False
    )
    assert v2["passed"] == [] and v2["preview_id"] != v1["preview_id"]
    with pytest.raises(ValueError, match="版本"):
        run(v2, rule, saved)
    final = run(v2, rule, run(v2, cov)["review_id"])
    assert final["status"] == "verified" and final["validation"]["rules"]["compared"] == 3
    assert store.export(final["result_id"], None)["sha256"]
