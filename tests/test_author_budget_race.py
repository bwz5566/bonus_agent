"""A new author node must never spend the previous server review's balance."""
import asyncio
from contextlib import nullcontext
import json
from types import SimpleNamespace

import pytest

from bonus_agent.agent_cases import AgentCases
from bonus_agent.agent_worker import BudgetPause, Driver, Journal, Pause
from bonus_agent.case_service import CaseService
from bonus_agent.web import Job
from tests.test_node_author import NODE, make_author


def test_status_reads_budget_after_observing_pending_node(tmp_path):
    cid = "123456abcdef"
    ledger = tmp_path / ".model_budget" / "usage.json"
    ledger.parent.mkdir()

    def write_usage(actual, held):
        ledger.write_text(json.dumps(dict(version=1, actual_used_tokens=actual,
                                          inflight_reserved_tokens=held, unconfirmed_reserved_tokens=0)),
                          encoding="utf8")

    def wait_status():
        # The review settles and publishes its next node during this status read.
        write_usage(900, 0)
        return dict(run_id=NODE["run_id"], node_id=NODE["node_id"], node=NODE["node"])

    write_usage(100, 1200)
    job = Job(cid, "ops", run_id=NODE["run_id"], external=SimpleNamespace(wait_status=wait_status))
    store = SimpleNamespace(dir=lambda _: tmp_path, users=SimpleNamespace(load=lambda: {"ops": {"roles": ["editor"]}}),
                            meta=lambda _: dict(agent_user="ops", mode="author", controller="external"))
    runner = SimpleNamespace(registry=None, jobs={cid: job}, running=lambda _: True,
                             token_limit=lambda _: 10000, gate=lambda _: nullcontext())
    status = AgentCases(CaseService(store, runner), "ops").status(cid)
    assert status["status"] == "AWAITING_AGENT" and status["node_id"] == NODE["node_id"]
    assert status["budget"]["remaining"] == 9100
    assert status["budget"]["inflight_reserved_tokens"] == 0


@pytest.mark.parametrize("refreshed, error", [("enough", None), ("short", BudgetPause), ("inflight", Pause)])
def test_same_node_inflight_balance_is_refreshed_once_before_paying(tmp_path, monkeypatch, refreshed, error):
    tools = []

    async def call(name, **kwargs):
        tools.append(name)
        if name == "bonus_next_node":
            return dict(**NODE, status="AWAITING_AGENT")
        if name == "bonus_status":
            after_claim = "bonus_next_node" in tools
            held = 1200 if not after_claim or refreshed == "inflight" else 0
            room = 100 if after_claim and refreshed == "short" else 50000
            return dict(controller="external", task={"run_id": NODE["run_id"]},
                        status="STOPPED" if "bonus_submit_node" in tools else "AWAITING_AGENT",
                        node_id=NODE["node_id"], remaining_seconds=900,
                        budget=dict(remaining=room, inflight_reserved_tokens=held))
        assert name == "bonus_submit_node" and not error
        return dict(accepted=True, run_id=kwargs["run_id"], node_id=kwargs["node_id"])

    with Journal(tmp_path, "abc", 50000) as journal:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=journal.reserve, settle=journal.settle)
        run = Driver(call, author, journal, poll=0).run(follow=True)
        expected = ["bonus_status", "bonus_next_node", "bonus_status"]
        if error:
            with pytest.raises(error, match="在途" if refreshed == "inflight" else None):
                asyncio.run(run)
            assert not calls and journal.data["used"] == journal.data["reserved"] == 0
        else:
            assert asyncio.run(run)["status"] == "STOPPED"
            assert len(calls) == journal.data["submitted"] == 1
            expected.extend(["bonus_submit_node", "bonus_status"])
        assert tools == expected


def test_running_poll_can_observe_inflight_review_without_launching_work(tmp_path):
    tools = []

    async def call(name, **kwargs):
        tools.append(name)
        assert name in {"bonus_status", "bonus_next_node"}
        status = "RUNNING" if len(tools) <= 2 else "NEEDS_CONFIRMATION"
        return dict(controller="external", task={"run_id": NODE["run_id"]}, status=status,
                    budget={"inflight_reserved_tokens": 1200} if status == "RUNNING" else {})

    with Journal(tmp_path, "abc", 50000) as journal:
        result = asyncio.run(Driver(call, None, journal, poll=0).run(resume=True))
        assert result["status"] == "NEEDS_CONFIRMATION"
        assert tools == ["bonus_status", "bonus_next_node", "bonus_next_node", "bonus_status"]
        assert journal.data["used"] == journal.data["reserved"] == journal.data["submitted"] == 0
