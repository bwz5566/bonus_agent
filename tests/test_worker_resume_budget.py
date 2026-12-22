"""Recovery must not turn an interrupted reviewer request into a second paid request."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from bonus_agent.agent_worker import Driver, Journal, Pause
from bonus_agent.case_service import CaseService


@pytest.mark.parametrize("held", ["inflight_reserved_tokens", "unconfirmed_reserved_tokens"])
@pytest.mark.parametrize("upgrade", [False, True])
def test_restart_requires_usage_resolution_before_resume(tmp_path, held, upgrade):
    """A killed server only has the persisted task and budget, with no live job."""
    cid = "123456abcdef"
    (tmp_path / "task.json").write_text('{"status":"running","run_id":"old"}', encoding="utf8")
    ledger = tmp_path / ".model_budget" / "usage.json"
    ledger.parent.mkdir()
    usage = dict(version=1, actual_used_tokens=100, inflight_reserved_tokens=0, unconfirmed_reserved_tokens=0)
    usage[held] = 1200
    ledger.write_text(json.dumps(usage), encoding="utf8")
    service = CaseService(
        SimpleNamespace(dir=lambda _: tmp_path),
        SimpleNamespace(registry=None, jobs={}, token_limit=lambda _: 10000),
    )
    calls = []

    async def call(name, **kw):
        calls.append(name)
        if name == "bonus_resume":
            expected = {"case_id": cid, "version": "v1"}
            if upgrade:
                expected["recheck_id"] = "a" * 64
            assert kw == expected
            return dict(accepted=True, run_id="new")
        assert name == "bonus_status"
        if "bonus_resume" in calls:
            return dict(controller="external", status="NEEDS_CONFIRMATION", task={"run_id": "new"})
        task = service.task(cid)
        assert task["status"] == "interrupted"
        return dict(
            controller="external",
            status="NEEDS_RECHECK" if upgrade else "INTERRUPTED",
            recheck={"kind": "program_update", "id": "a" * 64} if upgrade else None,
            version="v1",
            task=task,
            budget=service.budget(cid),
        )

    with Journal(tmp_path / "worker", cid, 10000) as journal:
        with pytest.raises(Pause, match="核对"):
            asyncio.run(Driver(call, None, journal).run(resume=True))
        assert calls == ["bonus_status"]
        assert "launch" not in journal.data and "recoveries" not in journal.data
        assert json.loads(ledger.read_text(encoding="utf8")) == usage

        # Simulate reconciliation by the server. The previous pause must not consume a retry.
        usage[held] = 0
        usage["actual_used_tokens"] += 900
        ledger.write_text(json.dumps(usage), encoding="utf8")
        result = asyncio.run(Driver(call, None, journal).run(resume=True))
        assert result["status"] == "NEEDS_CONFIRMATION"
        assert calls == ["bonus_status", "bonus_status", "bonus_resume", "bonus_status"]


@pytest.mark.parametrize("status", ["RUNNING", "AWAITING_AGENT"])
def test_resume_reconnects_to_live_job_with_reservations(tmp_path, status):
    calls = []

    async def call(name, **kw):
        calls.append(name)
        if name == "bonus_next_node":
            assert kw["run_id"] == "live"
            return dict(status="NEEDS_CONFIRMATION")
        assert name == "bonus_status"
        return dict(
            controller="external",
            status=status if len(calls) == 1 else "NEEDS_CONFIRMATION",
            task={"run_id": "live"},
            budget={"inflight_reserved_tokens": 1200, "unconfirmed_reserved_tokens": 800},
        )

    with Journal(tmp_path, "abc", 10000) as journal:
        result = asyncio.run(Driver(call, None, journal).run(resume=True))
        assert result["status"] == "NEEDS_CONFIRMATION"
        assert calls == ["bonus_status", "bonus_next_node", "bonus_status"]
