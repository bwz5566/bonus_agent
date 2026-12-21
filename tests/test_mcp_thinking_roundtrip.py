"""Run a correction, the approval gate, and delivery through the real MCP service.

No business files, provider credentials or remote model requests are used.
"""
import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("mcp.server.mcpserver")
from bonus_agent import case as cs, commission_revision as revision
from bonus_agent.agent_worker import Driver, Journal
from bonus_agent.llm import LLM
from tests.test_author_thinking import provider
from tests.test_mcp_author import Peer, Script, TestClient, setup_case, start


@pytest.mark.parametrize("mode,formula_models", [
    ("repair", ["fast", "deep"]),
    ("adaptive", ["deep", "deep"]),
])
def test_worker_reacts_to_actual_award_counterexample_then_delivers(
    tmp_path, monkeypatch, mode, formula_models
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
            assert peer.call("bonus_status",case_id=cid)["status"] == "NEEDS_RECHECK"
            saved.write_bytes(original)
            source = next(iter(json.loads(original)["rounds"][-1]["source_inputs"]))
            from pathlib import Path
            path = Path(source["path"])
            raw = path.read_bytes()
            path.write_bytes(raw + b" ")
            assert peer.call("bonus_status",case_id=cid)["status"] == "NEEDS_RECHECK"
            path.write_bytes(raw)
            final = asyncio.run(Driver(call, author, log, poll=0).run(resume=True))
            assert final["status"] == "OK", final.get("error")
            assert final["sha256"] == cs.sha256(out/"result.xlsx")
            items = peer.call("bonus_result", case_id=cid, version=final["version"], view="people")["items"]
            assert {x["name"]: Decimal(x["amount"]) for x in items} == {"甲":12,"乙":-3}
            assert log.data["used"] == 100 and len(attempts) == 4
            assert final["budget"]["combined"]["actual_used_tokens"] == final["budget"]["actual_used_tokens"] + 100
            assert "settlement_review" in reviewer.calls and "basis_review" in reviewer.calls
