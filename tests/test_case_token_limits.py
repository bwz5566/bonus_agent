"""Finite, case-specific limits share the usual Web/MCP balance. No remote calls."""
import pytest

from bonus_agent.web import create_app

CASE = "abcdef123456"


def test_individual_cli_and_environment_limits_are_explicit_only(tmp_path, monkeypatch):
    from bonus_agent.cli import main

    opts = {}
    monkeypatch.setattr("bonus_agent.web.serve", lambda *a, **kw: opts.update(kw))
    monkeypatch.setenv("BONUS_CASE_TOKEN_LIMITS", CASE + "=5000, a1234567890b=300")
    assert main(["serve", "--data", str(tmp_path), "--case-token-limit", "111111111111=6000"]) == 0
    assert opts["max_tokens"] == 8_000_000
    app = create_app(tmp_path, lambda: pytest.fail("no model"), max_tokens=opts["max_tokens"],
                     case_token_limits=opts["case_token_limits"], unlimited_case_tokens=["222222222222"])
    limit = app.state.runner.token_limit
    assert limit(CASE) == 5000 and limit("a1234567890b") == 300 and limit("111111111111") == 6000
    assert limit("222222222222") is None and limit("333333333333") == 8_000_000
    monkeypatch.delenv("BONUS_CASE_TOKEN_LIMITS")
    opts.clear()
    assert main(["serve", "--data", str(tmp_path)]) == 0 and "case_token_limits" not in opts


@pytest.mark.parametrize("bad", ["", "ABC=3000", CASE+"=0", CASE+"=1e3", CASE+"=-1", CASE+"=5000.0",
                                 CASE+"=30万", CASE+"=123=4", None])
def test_invalid_cap_is_not_silently_interpreted_as_unlimited(tmp_path, bad):
    with pytest.raises(ValueError, match="正整数"):
        create_app(tmp_path, lambda: None, case_token_limits=[bad])


@pytest.mark.parametrize("unlimited", [True, False])
def test_conflicting_limits_are_rejected(tmp_path, unlimited):
    cap = CASE + "=25000"
    with pytest.raises(ValueError, match="冲突"):
        create_app(tmp_path, lambda: None, case_token_limits=[cap] if unlimited else [cap, CASE+"=500"],
                   unlimited_case_tokens=[CASE] if unlimited else [])


def test_restart_uses_original_meter_and_aggregate_limit(tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    from fastapi.testclient import TestClient
    from tests.test_mcp_author import Script, setup_case
    from tests.test_mcp_author_meter import _legacy, TOOL
    from tests.test_mcp_service import PW, Peer
    from bonus_agent.llm import FakeLLM, RunBudgetError
    from bonus_agent.recovery import RunBudget

    app, key = setup_case(tmp_path, Script("direct"), max_tokens=3800)
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        sync, ledger = _legacy(peer, app.state)
        cid = sync["case_id"]
        peer.call(TOOL, **sync)
        assert peer.call("bonus_status", case_id=cid)["budget"]["combined"]["remaining"] == 200
    author = ledger.with_name("author.json")
    original = ledger.read_bytes(), author.read_bytes()
    for cap, left in [(4500, 900), (3500, 0), (None, 200)]:
        app = create_app(tmp_path, lambda: pytest.fail("no model"), max_tokens=3800, mcp_user="ops",
                         mcp_token=key+"-calc", legacy_case_token=key, case_token_limits=[f"{cid}={cap}"] if cap else [])
        with TestClient(app, base_url="http://127.0.0.1:8080") as http:
            current = Peer(http, key).call("bonus_status", case_id=cid)
            assert current["version"] == sync["version"]
            budget = current["budget"]
            assert budget["limit"] == (cap or 3800) and budget["combined"]["remaining"] == left
            assert app.state.runner.token_limit(CASE) == 3800
            http.post("/login", data={"username": "ops", "password": PW}, follow_redirects=False)
            page = http.get(f"/cases/{cid}").text
            assert f"合计剩余 {left:,}" in page
            assert ("本案卷单独设置了累计上限" in page) == bool(cap)
            assert original == (ledger.read_bytes(), author.read_bytes())
            assert not app.state.runner.jobs
    bound = RunBudget.for_case(ledger, ledger.parent.parent / "out", 0, 3800, max_seconds=0)
    llm = FakeLLM([], name="no-provider")
    with pytest.raises(RunBudgetError):
        bound.reserve(llm, 200, 1)
    # A rejected request closes that window. Resume by loading the existing ledger.
    with pytest.raises(RunBudgetError):
        bound.reserve(llm, 199, 1)
    bound = RunBudget.for_case(ledger, ledger.parent.parent / "out", 0, 3800, max_seconds=0)
    reservation = bound.reserve(llm, 199, 1)
    assert bound.snapshot()["combined_remaining_tokens"] == 0
    bound.settle(reservation, sent=False)
    assert bound.snapshot()["combined_remaining_tokens"] == 200 and llm.usage.calls == 0
