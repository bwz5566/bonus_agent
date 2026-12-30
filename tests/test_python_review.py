"""No provider access. Exercise review framing, billing and recoverable interruptions."""

from decimal import Decimal
import asyncio
import json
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
