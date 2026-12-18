"""Regression checks for an agent following one external case across user decisions."""

import asyncio
from types import SimpleNamespace

import pytest

from bonus_agent import agent_worker as worker
from bonus_agent.agent_transport import TransportError
from bonus_agent.llm import NODE_REQUEST_LIMITS
from tests.test_node_author import make_author


def state(run, status="AWAITING_AGENT", **kwargs):
    return dict(case_id="abc", controller="external", task={"run_id": run}, status=status, **kwargs)


def packet(run):
    return dict(
        run_id=run,
        node_id="id",
        node="node",
        requirements="请编制",
        packet={"input": run},
        status="AWAITING_AGENT",
    )


@pytest.mark.parametrize("handoff", ["between_status", "during_read", "during_submit"])
def test_follow_does_not_require_observing_human_state(tmp_path, handoff):
    current = "a"
    authored = []
    accepted = []

    async def call(name, **kw):
        nonlocal current
        if name == "bonus_status":
            return state(current, "STOPPED" if len(accepted) and accepted[-1] == "b" else "AWAITING_AGENT")
        if name == "bonus_next_node":
            if current == "a" and handoff == "during_read":
                current = "b"
                raise TransportError("请使用新的 run_id", tool_error=True)
            assert kw["run_id"] == current
            return packet(current)
        assert name == "bonus_submit_node"
        assert kw["response"] == {"candidate": current}
        if current == "a" and handoff == "during_submit":
            current = "b"
            raise TransportError("请使用新的 run_id", tool_error=True)
        assert kw["run_id"] == current
        accepted.append(current)
        current = "b"
        return dict(accepted=True, run_id=kw["run_id"], node_id="id")

    async def author(node, read):
        authored.append(node["run_id"])
        return {"candidate": node["packet"]["input"]}

    with worker.Journal(tmp_path, "abc", 100) as journal:
        st = asyncio.run(worker.Driver(call, author, journal, 0).run(follow=True))
        assert st["status"] == "STOPPED"
        assert journal.data["candidate"] is None
    assert authored == (["b"] if handoff == "during_read" else ["a", "b"])
    assert accepted == (["a", "b"] if handoff == "between_status" else ["b"])


def test_follow_same_run_rejection_is_not_a_retry(tmp_path):
    calls = []

    async def call(name, **kw):
        calls.append(name)
        if name == "bonus_status":
            return state("a")
        assert name == "bonus_next_node" and calls.count(name) == 1
        raise TransportError("拒绝", tool_error=True)

    with worker.Journal(tmp_path, "abc", 100) as journal, pytest.raises(TransportError):
        asyncio.run(worker.Driver(call, None, journal, 0).run(follow=True))


@pytest.mark.parametrize("broken", [False, True])
def test_transient_disconnects_reset_but_persistent_failure_stops(tmp_path, monkeypatch, broken):
    attempts = []

    class Transport:
        def __init__(self, url, **kwargs):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call(self, name, **kw):
            if name == "bonus_status" and broken:
                return state("a", "RUNNING")
            attempts.append(name)
            assert len(attempts) <= 15
            if broken or len(attempts) % 2 == 1 and len(attempts) < 15:
                raise TransportError("断开", retryable=True)
            return state("a", "STOPPED" if len(attempts) == 15 else "NEEDS_CONFIRMATION")

    async def skip(_):
        pass

    monkeypatch.setattr(worker.asyncio, "sleep", skip)
    monkeypatch.setattr(worker, "MCPTransport", Transport)
    monkeypatch.setattr(worker, "build_author", lambda *args: None)
    args = SimpleNamespace(
        url="local",
        allow_lan=False,
        state_dir=tmp_path,
        author_limit=100,
        start=False,
        resume=False,
        watch=False,
        follow=True,
        poll=1,
    )
    result = asyncio.run(worker.safe_session(args, "abc"))
    if broken:
        assert result == "TRANSPORT_RETRY"
        assert attempts == ["bonus_next_node"] * 6
    else:
        assert result == "STOPPED"
        assert len(attempts) == 15


def test_known_expiry_prevents_any_model_dispatch(tmp_path):
    async def call(name, **kw):
        if name == "bonus_status":
            return state("a", node_id="id", remaining_seconds=0)
        assert name == "bonus_next_node"
        return packet("a")

    async def forbidden(*args, **kw):
        pytest.fail("expired node must not invoke model")

    with worker.Journal(tmp_path, "abc", 100) as journal, pytest.raises(worker.Pause):
        asyncio.run(worker.Driver(call, forbidden, journal, 0).run(follow=True))


def test_invalid_candidate_rechecks_node_before_additional_cost(tmp_path, monkeypatch):
    author, calls, *_ = make_author(monkeypatch, "bad json", '{"valid":1}')
    statuses = iter([state("a", node_id="id"), state("a", "STOPPED")])

    async def call(name, **kw):
        if name == "bonus_status":
            return next(statuses)
        assert name == "bonus_next_node"
        return packet("a")

    with worker.Journal(tmp_path, "abc", 50000) as journal:
        out = asyncio.run(worker.Driver(call, author, journal, 0).run(follow=True))
        assert out["status"] == "STOPPED"
        assert len(calls) == 1


def test_deadline_caps_request_without_duplicate_poll(tmp_path, monkeypatch):
    author, calls, *_ = make_author(monkeypatch, '{"read_source":{"source":"R1"}}', '{"ok":true}')
    received = []
    original = author.llm.chat

    def record(*args, **kwargs):
        received.append(NODE_REQUEST_LIMITS.get()[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(author.llm, "chat", record)
    statuses = [state("a", node_id="id", remaining_seconds=120), state("a", "STOPPED")]
    tools = []

    async def call(name, **kw):
        tools.append(name)
        if name == "bonus_status":
            return statuses.pop(0)
        if name == "bonus_next_node":
            return packet("a")
        if name == "bonus_read_source":
            return {"text": "R1"}
        assert name == "bonus_submit_node"
        return dict(accepted=True, run_id="a", node_id="id")

    with worker.Journal(tmp_path, "abc", 50000) as journal:
        out = asyncio.run(worker.Driver(call, author, journal, 0).run(follow=True))
        assert out["status"] == "STOPPED"
    assert tools == [
        "bonus_status",
        "bonus_next_node",
        "bonus_read_source",
        "bonus_submit_node",
        "bonus_status",
    ]
    assert len(calls) == len(received) == 2
    assert all(0 < timeout <= 120 for timeout in received)
