"""Run a correction, the approval gate, and delivery through the real MCP service.

No business files, provider credentials or remote model requests are used.
"""
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("mcp.server.mcpserver")
from bonus_agent import case as cs, commission_revision as revision
from bonus_agent.agent_worker import Driver, Journal
from bonus_agent.llm import LLM
from tests.test_author_thinking import provider
from tests.test_mcp_author import Peer, Script, TestClient, setup_case, start


def _check_program_upgrade(peer, call, author, log, out, previous, monkeypatch):
    from bonus_agent import commission_chain as chain

    cid = previous["case_id"]
    frozen = cs.load_case(out)
    state = revision.state_of(frozen)
    last = frozen["rounds"][-1]
    monkeypatch.setattr(chain, "execution_profile", lambda *_: "a" * 64)
    changed = peer.call("bonus_status", case_id=cid)
    assert changed["status"] == "NEEDS_RECHECK"
    assert changed.get("recheck", {}).get("kind") == "program_update", changed["next_action"]
    rid = changed["recheck"]["id"]
    assert "approval" not in changed
    # Same case version, different server release. Do not start a stale action.
    with monkeypatch.context() as other:
        other.setattr(chain, "execution_profile", lambda *_: "b" * 64)
        assert peer.call("bonus_status", case_id=cid)["recheck"]["id"] != rid
        peer.call("bonus_resume", case_id=cid, version=changed["version"], recheck_id=rid, error=True)
    for item in (Path(last["source_inputs"][0]["path"]), out / "总额预核算.xlsx", out / "questions.yaml"):
        raw = item.read_bytes()
        item.write_bytes(raw + b" ")
        damaged = peer.call("bonus_status", case_id=cid)
        assert damaged["status"] == "NEEDS_RECHECK" and "recheck" not in damaged
        assert "程序已更新" not in damaged["next_action"]
        peer.call("bonus_resume", case_id=cid, version=damaged["version"], recheck_id=rid, error=True)
        item.write_bytes(raw)
    extra = out.parent / "materials" / "补充口径.txt"
    extra.write_text("新材料", encoding="utf8")
    assert "recheck" not in peer.call("bonus_status", case_id=cid)
    extra.unlink()
    for path, edit in (
        (out / "commission_checkpoint.json", {"attempt_round": 99}),
        # Independent awards always disable memory. Change an effective setting.
        (out.parent / "meta.json", {"organization_scope": "另一部门"}),
        (out.parent / ".model_budget" / "usage.json", {"unconfirmed_reserved_tokens": 500}),
    ):
        raw = path.read_bytes()
        path.write_text(json.dumps({**json.loads(raw), **edit}), encoding="utf8")
        paused = peer.call("bonus_status", case_id=cid)
        assert paused["status"] == "NEEDS_RECHECK" and "recheck" not in paused, path.name
        if path.name == "usage.json":
            assert paused["launch_blocked"] and "500" in paused["next_action"]
        peer.call("bonus_resume", case_id=cid, version=paused["version"], recheck_id=rid, error=True)
        path.write_bytes(raw)
    assert peer.call("bonus_status", case_id=cid)["round"] == previous["round"]
    updated = asyncio.run(Driver(call, author, log, poll=0).run(resume=True))
    assert updated["status"] == "AWAITING_TOTAL_CONFIRMATION", updated.get("error")
    assert updated["round"] == previous["round"] + 1
    assert updated["budget"]["combined"] == previous["budget"]["combined"]
    current = cs.load_case(out)
    latest = revision.state_of(current)
    assert latest["profile"] == "a" * 64
    assert latest["basis_digest"] == state["basis_digest"] and latest["receipts"] == state["receipts"]
    assert not current.get("total_confirmations") and not latest.get("approval")
    assert not (out / "result.xlsx").exists()
    peer.call("bonus_resume", case_id=cid, version=updated["version"], recheck_id=rid, error=True)
    return updated, latest


def _approved_upgrade(peer, out, cid, confirmed, monkeypatch):
    """Switch releases after the synthetic approval and before the first person step."""
    from bonus_agent import commission_chain as chain
    monkeypatch.setattr(chain, "execution_profile", lambda *_: "c" * 64)
    changed = peer.call("bonus_status", case_id=cid)
    assert changed["status"] == "NEEDS_RECHECK"
    assert changed.get("recheck", {}).get("kind") == "program_update", changed["next_action"]
    assert changed["recheck_stage"] == "after_confirmation" and "已确认" in changed["next_action"]
    assert "approval" not in changed and "preview_totals" not in changed
    assert changed["budget"]["combined"] == confirmed["budget"]["combined"]
    assert changed["version"] == confirmed["version"]
    token = changed["recheck"]["id"]
    peer.call("bonus_resume", case_id=cid, version=changed["version"], error=True)
    with monkeypatch.context() as upgrade:
        upgrade.setattr(chain, "execution_profile", lambda *_: "d" * 64)
        peer.call("bonus_resume", case_id=cid, version=changed["version"], recheck_id=token, error=True)
    saved = out / cs.CASE_FILE
    original = saved.read_bytes()
    for field, value in (("round", 99), ("scheme", "another"), ("contract", "missing"), ("by", "")):
        modified = json.loads(original)
        modified["total_confirmations"][-1][field] = value
        saved.write_text(json.dumps(modified), encoding="utf8")
        status = peer.call("bonus_status", case_id=cid)
        assert "recheck" not in status and status["status"] == "NEEDS_RECHECK", field
        peer.call("bonus_resume", case_id=cid, version=status["version"], recheck_id=token, error=True)
        saved.write_bytes(original)
    for path in (out / "总额预核算.xlsx", out / "commission_checkpoint.json"):
        raw = path.read_bytes()
        path.write_bytes(b"{}")
        status = peer.call("bonus_status", case_id=cid)
        assert "recheck" not in status and status["status"] == "NEEDS_RECHECK"
        peer.call("bonus_resume", case_id=cid, version=status["version"], recheck_id=token, error=True)
        path.write_bytes(raw)
    assert not (out / "result.xlsx").exists()
    assert peer.call("bonus_status", case_id=cid)["recheck"]["id"] == token


@pytest.mark.parametrize("mode,formula_models,upgrade", [
    ("repair", ["fast", "deep"], "none"),
    ("adaptive", ["deep", "deep"], "before"),
    ("repair", ["fast", "deep"], "after"),
])
def test_worker_reacts_to_actual_award_counterexample_then_delivers(
    tmp_path, monkeypatch, mode, formula_models, upgrade
):
    reviewer = Script("direct")
    app, key = setup_case(tmp_path, reviewer)
    writer = Script("direct")
    attempts = []
    from bonus_agent.author_meter import read_meter

    def create(**kwargs):
        current = read_meter(usage_path)
        assert current and current["stage"] == "reserve" and current["reserved"] > 0
        assert current["used"] == len(attempts) * 25
        packet = json.loads(kwargs["messages"][1]["content"])
        node, data = packet["current_node"], packet["input"]
        attempts.append((node, kwargs["model"], bool(data.get("correct"))))
        # The first formula divides by zero. Only a real server counterexample
        # makes the scripted author change its formula to ten percent.
        answer = writer.respond(node, data)
        return Obj(usage=Obj(prompt_tokens=20, completion_tokens=5, total_tokens=25),
                   choices=[Obj(message=Obj(content=json.dumps(answer)), finish_reason="stop")])

    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)
        cid = run["case_id"]
        usage_path = app.state.store.dir(cid) / ".model_budget" / "author.json"

        async def call(name, **kw):
            return peer.call(name, **kw)

        with Journal(tmp_path / "agent", cid, 200000) as log:
            author, _ = provider(monkeypatch, log, mode=mode)
            monkeypatch.setattr(LLM, "_client", lambda *_: Obj(
                chat=Obj(completions=Obj(create=create)), close=lambda: None))
            result = asyncio.run(Driver(call, author, log, poll=0).run(expected_run=run["run_id"]))
            assert result["status"] == "AWAITING_TOTAL_CONFIRMATION", result.get("error")
            out = app.state.store.dir(cid) / "out"
            state = revision.state_of(cs.load_case(out))
            assert Decimal(state["basis_view"]["pool"]) == 9 and not (out/"result.xlsx").exists()
            assert [n for n, _, _ in attempts] == ["award/goal","award/binding","award/formula","award/formula"]
            assert [used for _, _, used in attempts] == [False, False, False, True]
            assert [m for _, m, _ in attempts] == ["fast","fast", *formula_models]
            assert log.data["used"] == 100 and not log.data["reserved"]
            budget = result["budget"]
            assert budget["author_meter"]["used"] == 100 and budget["author_meter"]["sequence"] == 4
            assert budget["combined"]["actual_used_tokens"] == budget["actual_used_tokens"] + 100
            assert budget["combined"]["reserved_tokens"] == 0
            assert not log.data["owe_settlement"]
            if upgrade == "before":
                result, state = _check_program_upgrade(peer, call, author, log, out, result, monkeypatch)
            # A separate, synthetic user acts for this temporary test only.
            cs.confirm_totals(out, "其他奖·试制奖", revision.receipt_token(state), "虚构验收")
            confirmed = peer.call("bonus_status", case_id=cid)
            assert confirmed["status"] == "APPROVED" and "approval" not in confirmed
            assert "bonus_resume" in confirmed["next_action"]
            assert confirmed["version"] != result["version"]
            peer.call("bonus_resume", case_id=cid, version=result["version"], error=True)
            saved = out / cs.CASE_FILE
            original = saved.read_bytes()
            invalid = json.loads(original)
            invalid["total_confirmations"] = []
            saved.write_text(json.dumps(invalid), encoding="utf8")
            damaged = peer.call("bonus_status",case_id=cid)
            assert damaged["status"] == "NEEDS_RECHECK" and "recheck" not in damaged
            saved.write_bytes(original)
            source = next(iter(json.loads(original)["rounds"][-1]["source_inputs"]))
            path = Path(source["path"])
            raw = path.read_bytes()
            path.write_bytes(raw + b" ")
            assert peer.call("bonus_status",case_id=cid)["status"] == "NEEDS_RECHECK"
            path.write_bytes(raw)
            if upgrade == "after":
                _approved_upgrade(peer, out, cid, confirmed, monkeypatch)
            prior_reviews = reviewer.calls.count("basis_review")
            final = asyncio.run(Driver(call, author, log, poll=0).run(resume=True))
            assert final["status"] == "OK", final.get("error")
            assert final["sha256"] == cs.sha256(out/"result.xlsx")
            items = peer.call("bonus_result", case_id=cid, version=final["version"], view="people")["items"]
            assert {x["name"]: Decimal(x["amount"]) for x in items} == {"甲":12,"乙":-3}
            assert log.data["used"] == 100 and len(attempts) == 4
            assert final["budget"]["combined"]["actual_used_tokens"] == final["budget"]["actual_used_tokens"] + 100
            assert "settlement_review" in reviewer.calls and "basis_review" in reviewer.calls
            assert reviewer.calls.count("basis_review") == prior_reviews
            current = cs.load_case(out)
            assert current["total_confirmations"] == json.loads(original)["total_confirmations"]
            assert len(current["total_confirmations"]) == 1
            if upgrade == "after":
                from bonus_agent.recovery import fingerprint
                approved = revision.state_of(current)
                assert approved["profile"] == "c" * 64
                assert approved["approval"]["original_record_digest"] == fingerprint(current["total_confirmations"][0])
