"""One case can cross real human decisions without letting a worker approve anything."""
import asyncio
import json

import pytest

from bonus_agent.agent_transport import TransportError
from bonus_agent.agent_worker import Driver, Journal, Pause


def status(state, run, **extra):
    return dict(case_id="abc", controller="external", task=dict(run_id=run), status=state, **extra)


def test_follow_waits_for_real_user_actions_and_verifies_export(tmp_path):
    states = iter([
        status("NEEDS_CONFIRMATION", "a"),
        status("NEEDS_CONFIRMATION", "a"),
        status("READY_TO_RESUME", "a"),
        status("AWAITING_AGENT", "b"),
        status("AWAITING_TOTAL_CONFIRMATION", "b"),
        status("APPROVED", "b"),
        status("AWAITING_AGENT", "c"),
        status("OK", "c", version="v"),
    ])
    submitted = []

    async def call(name, **kw):
        if name == "bonus_status":
            return next(states)
        if name == "bonus_next_node":
            return dict(run_id=kw["run_id"], node_id="one", node="step", packet={},
                        requirements="test", status="AWAITING_AGENT")
        if name == "bonus_submit_node":
            submitted.append(kw["run_id"])
            return dict(accepted=True, run_id=kw["run_id"], node_id="one")
        assert name in ("bonus_result", "bonus_export") and kw["version"] == "v"
        return dict(status="OK", version="v", sha256="abc", download_url="/download")

    async def author(node, read):
        return {"candidate": "valid"}

    with Journal(tmp_path, "abc", 100) as journal:
        out = asyncio.run(Driver(call, author, journal, poll=0).run(follow=True))
        assert out["status"] == "OK" and out["sha256"] == "abc"
        assert submitted == ["b", "c"] and journal.data["submitted"] == 2


@pytest.mark.parametrize("end", ["STOPPED", "FAILED", "INTERRUPTED", "NEEDS_RECHECK", "REVISION_PENDING"])
def test_follow_never_restarts_stopped_or_failed_jobs(tmp_path, end):
    states = iter([status("NEEDS_CONFIRMATION", "a"), status(end, "a")])

    async def call(name, **kw):
        assert name == "bonus_status"
        return next(states)

    with Journal(tmp_path, "abc", 100) as journal:
        assert asyncio.run(Driver(call, None, journal, poll=0).run(follow=True))["status"] == end


@pytest.mark.parametrize("other", [dict(controller="internal"), dict(agent_dispatch=True)])
def test_follow_does_not_compete_with_another_controller(tmp_path, other):
    async def call(name, **kwargs):
        assert name == "bonus_status"
        return dict(status("AWAITING_AGENT", "a"), **other)

    with Journal(tmp_path, "abc", 100) as journal, pytest.raises(Pause):
        asyncio.run(Driver(call, None, journal).run(follow=True))


@pytest.mark.parametrize("case", ["current", "new_node", "connection", "new_run", "stopped"])
def test_tool_refusal_only_pauses_the_current_pending_request(tmp_path, case):
    calls = []
    async def call(name, **kw):
        calls.append(name)
        if name == "bonus_status":
            return status("STOPPED" if case == "stopped" and len(calls)>1 else "AWAITING_AGENT",
                          "other" if case == "new_run" and len(calls)>1 else "r", agent_dispatch=True,
                          worker_attached=True, node_id="other" if case == "new_node" and len(calls)>1 else "n")
        if name == "bonus_next_node":
            return dict(run_id="r", node_id="n", node="binding", packet={}, requirements="test",
                        status="AWAITING_AGENT")
        if name == "bonus_read_source":
            raise TransportError("unavailable", retryable=case=="connection", tool_error=case!="connection")
        assert name == "bonus_worker_pause" and kw["reason"] == "protocol"
        return dict(accepted=True)

    async def author(node, read):
        await read(source="S1")

    with Journal(tmp_path, "abc", 100) as journal, pytest.raises(TransportError):
        asyncio.run(Driver(call, author, journal).run())
    assert calls.count("bonus_worker_pause") == int(case == "current")
    if case == "connection":
        assert calls[-1] == "bonus_read_source"


def test_worker_does_not_wait_twice_after_server_long_poll(tmp_path, monkeypatch):
    import types
    import bonus_agent.agent_worker as worker

    elapsed = [0.0]
    completions = [0]
    sleeps = []

    async def call(name, **kw):
        if name == "bonus_status":
            return status("STOPPED" if completions[0] >= 3 else "RUNNING", "run")
        assert name == "bonus_next_node"
        completions[0] += 1
        if completions[0] == 3:
            return status("STOPPED", "run")
        elapsed[0] += 3 if completions[0] == 1 else 0.5
        return status("RUNNING", "run")

    async def sleep(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds

    monkeypatch.setattr(worker, "time", types.SimpleNamespace(
        monotonic=lambda: elapsed[0], strftime=lambda _: "time"))
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with Journal(tmp_path, "abc", 100) as journal:
        assert asyncio.run(Driver(call, None, journal, poll=3).run())["status"] == "STOPPED"
    assert sleeps == [2.5] and elapsed[0] == 6


def test_watch_retires_replaced_run_before_picking_up_next(monkeypatch):
    from types import SimpleNamespace
    from bonus_agent import agent_worker as worker

    class Finished(Exception):
        pass

    class Jobs:
        count = 0

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call(self, name):
            Jobs.count += 1
            if Jobs.count > 8:
                raise Finished()
            return {"cases": [{"case_id": "abc", "run_id": "old" if Jobs.count == 1 else "next"}]}

    events = []
    async def session(args, cid, run):
        events.append("enter-" + run)
        if run == "old":
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.015)
                events.append("usage-recorded")
        return "OK"

    monkeypatch.setattr(worker, "MCPTransport", Jobs)
    monkeypatch.setattr(worker, "safe_session", session)
    with pytest.raises(Finished):
        asyncio.run(worker.watch(SimpleNamespace(url="", allow_lan=False, poll=0.01)))
    assert events == ["enter-old", "usage-recorded", "enter-next"]


@pytest.mark.parametrize("stage", ["reference_mapping", "scope_mapping", "adaptive/roster/mapping"])
def test_mapping_review_progress_distinguishes_correction_and_reuse(tmp_path, stage):
    from types import SimpleNamespace
    from bonus_agent.web import Job, Runner, progress_snapshot

    job = Job("case", "ops")
    def step(name, result):
        Runner._step(job, tmp_path, len(job.steps) + 1, SimpleNamespace(
            tool=stage + "/review_facets/structure_42/" + name, ok=True, result=json.dumps(result),
            args={"model_request_progress":{"used":9,"limit":40},
                  "mapping_review_progress":{"position":3,"total":8,"kind":"structure"}},
            tokens_in=12 if name=="独立复核" else 0, tokens_out=0, at="12:00:00"))
        return progress_snapshot(job, {"roles":[]})["fields"]["message"]

    message = step("独立复核", {"status":"REVISE","reason":"首发日期表引用了毛利率的条款"})
    assert "待修正" in job.steps[-1] and "✓" not in job.steps[-1]
    assert "3 / 8" in message and "首发日期" in message
    assert "3 / 8" in step("独立复核", {"status":"PASS"})
    assert "复用" in step("重验", {"receipt":"abc"})
    assert job.revisions == 1 and job.review_tokens == 24
