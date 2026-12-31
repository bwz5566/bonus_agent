"""Cross-entry and state integrity tests using no provider."""

import asyncio
from types import SimpleNamespace
import pytest
from tools import bonus_gpt as host
from bonus_agent.mcp import python_client as client
from bonus_agent.calculation_session import SessionStop


def stub():
    return dict(
        engine="python",
        requested_model="deepseek-flash",
        allocation=False,
        bank={},
        history=[host.message("user", "verify")],
        inputs=dict(files={}, revision="one"),
        cells={},
        notes={},
        known={},
        steps=[],
        events=[],
        status="ready",
    )


def test_revision_bound_model_and_isolated_route():
    s = stub()
    args = SimpleNamespace(model=s["requested_model"], review_model="deepseek-v4-pro")
    client.bind_models(host, s, args, new=True)
    assert client.current_model(s) == "deepseek-flash"
    s["preview"] = dict(next_section="rules", preview_id="v")
    assert client.current_model(s) == "deepseek-v4-pro"
    assert "saved_python" not in str(client.request(host, s, client.current_model(s), 1000000))
    args.review_model = "deepseek-flash"
    with pytest.raises(SessionStop):
        client.bind_models(host, s, args)
    args.review_model = None
    client.bind_models(host, s, args)
    assert client.current_model(s) == "deepseek-v4-pro"
    args.review_model = "gpt-other"
    with pytest.raises(SessionStop):
        client.bind_models(host, stub(), args, new=True)


def test_one_writer_fails_closed_and_releases(tmp_path):
    with host.exclusive_case(tmp_path):
        with pytest.raises(SessionStop):
            with host.exclusive_case(tmp_path):
                pytest.fail("second writer entered")
    with host.exclusive_case(tmp_path):
        assert True


def test_correction_requires_current_fingerprint_and_retires_old_answer():
    s = stub()
    s.update(
        known={"a": {"answer": "outdated"}},
        bank={"a": {"answer": "outdated"}},
        preview={"next_section": "coverage"},
        review_workspace={"code": "old"},
        notes={"old": "obsolete"},
        outcomes={"old": {"step": 1}},
        excel_sample=[1],
    )
    old = client.decision_id(s)
    with pytest.raises(SessionStop):
        client.correct(s, "a", "new", "wrong")
    client.correct(s, "a", "new", old)
    assert client.decision_id(s) != old
    assert s["known"]["a"]["answer"] == "new"
    assert not s.get("preview") and not s.get("review_workspace") and not s.get("excel_sample")
    assert s["revisions"][-1]["previous"]["answer"] == "outdated"
    assert not s.get("outcomes")
    assert "outdated" not in str(client.request(host, s, "deepseek-flash", 999999))
    s["verified"] = {"result_id": "locked"}
    with pytest.raises(SessionStop):
        client.correct(s, "a", "next", client.decision_id(s))


def test_failure_memory_scoped_to_repair_and_never_blind_recount():
    from bonus_agent.mcp.python_memory import record, scope

    s = stub()
    for _ in range(2):
        record(
            s,
            "calc",
            "x=bad",
            dict(status="invalid", error="IndexError: list index out of range"),
            scope(s),
            "derive",
            "failed",
        )
    repair = client.request(host, s, "deepseek-flash", 800000)
    assert "IndexError" in str(repair) and "失败记录" in str(repair)
    s["preview"] = dict(next_section="rules", preview_id="v")
    blind = client.request(host, s, "deepseek-flash", 800000)
    assert "x=bad" not in str(blind) and "IndexError" not in str(blind)


def test_exact_money_needs_matching_zeros_destinations_roles_and_keys():
    from copy import deepcopy
    from bonus_agent.mcp.acceptance import compare

    trial = dict(
        projects=[dict(key="abc", amount=11)],
        total=11,
        rounding="after_sum",
        shares=[
            dict(key="abc", name="X", role="draft", amount=11),
            dict(key="abc", name="Y", role="service", amount=0),
        ],
    )
    assert compare(trial, trial, True)["exact"]
    for key, value in (("role", "a"), ("name", "W"), ("pending", True)):
        other = deepcopy(trial)
        other["shares"][0][key] = value
        result = compare(trial, other, True)
        assert result["amounts"]["exact"] and not result["shares"]["exact"] and not result["exact"]
    trim = deepcopy(trial)
    trim["shares"].pop()
    assert not compare(trial, trim, True)["exact"]
    wrong = deepcopy(trial)
    wrong["projects"][0]["key"] = "new-key"
    for s in wrong["shares"]:
        s["key"] = "new-key"
    assert not compare(trial, wrong, True)["amounts"]["exact"]


def test_ledger_status_and_unknown_usage_permit_no_retry(tmp_path):
    import httpx

    db = tmp_path / "usage.sqlite"
    meter = host.Meter(db, 1000000)
    args = SimpleNamespace(work=tmp_path, limit=1000000)
    request = dict(model="gpt-stub", input=[], max_output_tokens=400)

    class API:
        calls = 0

        async def post(self, *a, **kw):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ConnectTimeout("offline")
            if self.calls == 3:
                raise httpx.ReadTimeout("unknown billing state")
            return httpx.Response(
                200,
                json=dict(
                    status="completed",
                    id="ok",
                    output=[],
                    usage=dict(input_tokens=30, output_tokens=20, total_tokens=50),
                ),
            )

    api = API()
    trace = dict(task="python")

    def run():
        return asyncio.run(host.metered_turn(api, meter, request, "stub", args, {}, trace, "default"))

    assert run()["id"] == "ok" and trace["reconnected"]
    assert host.Meter.inspect(db)["remaining"] == 999950
    with pytest.raises(SessionStop, match="用量"):
        run()
    assert api.calls == 3 and host.Meter.inspect(db)["reserved"] > 0
    with pytest.raises(SessionStop, match="未回执"):
        run()
    assert api.calls == 3


def test_no_old_signoff_even_when_keys_match():
    s = stub()
    p = dict(
        share_count=0,
        review_policy=client.POLICY,
        preview_id="new",
        audit_domains={"coverage": "first", "rules": "second"},
        next_section="coverage",
    )
    s.update(
        preview=p,
        recheck=["coverage"],
        review_scripts=dict(
            coverage=dict(preview_id="old", binding=client._script_scope(s, p, "coverage"), code="check()")
        ),
    )
    assert client._recheck(s)["name"] == "bonus_python"
    p["audit_domains"]["coverage"] = "updated"
    assert client._recheck(s) is None
    p["next_section"] = "rules"
    s.update(
        recheck=["rules"],
        review_scripts=dict(
            rules=dict(preview_id="old", binding=client._script_scope(s, p, "rules"), code="check()")
        ),
    )
    assert client._recheck(s) is None


def test_reply_correction_keeps_original_out_of_context():
    s = stub()
    s["history"].extend([host.message("assistant", "Which day?"), host.message("user", "outdated")])
    s.update(
        discussions=[dict(at=1, reply_at=2, revision="one")],
        preview=dict(preview_id="v"),
        review_scripts={"coverage": "old"},
        recheck=["coverage"],
    )
    old = client.decision_id(s)
    client.amend_reply(s, 1, "today", old, client.decision_id)
    assert s["history"][2]["content"] == "outdated" and s["discussions"][0]["reply_at"] == 3
    assert not s.get("preview") and not s.get("review_scripts") and not s.get("recheck")
    payload = str(client.request(host, s, s["requested_model"], 1000000))
    assert "outdated" not in payload and "today" in payload
    with pytest.raises(SessionStop):
        client.amend_reply(s, 1, "yesterday", old, client.decision_id)


def test_local_retry_isolated_to_a_single_cpu_starved_guest(monkeypatch):
    from bonus_agent.mcp import python_runtime as runtime

    assert runtime._starved(.2, True, b"")
    assert not runtime._starved(20, True, b"")
    assert not runtime._starved(.2, False, b"")
    assert not runtime._starved(.2, True, b"partial")
    attempts = []

    def busy(payload):
        attempts.append(payload)
        raise runtime._Starved("busy")

    monkeypatch.setattr(runtime, "_vm", SimpleNamespace(evaluate=busy))
    with pytest.raises(runtime._Starved):
        runtime.evaluate(probe="same input")
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    attempts.clear()

    def invalid(payload):
        attempts.append(payload)
        raise ValueError("bad code")

    monkeypatch.setattr(runtime, "_vm", SimpleNamespace(evaluate=invalid))
    with pytest.raises(ValueError, match="bad code"):
        runtime.evaluate(probe="invalid")
    assert len(attempts) == 1
