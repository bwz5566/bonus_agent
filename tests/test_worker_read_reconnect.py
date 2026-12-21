"""A dropped source lookup must not restart a paid model conversation."""

import asyncio

import pytest

from bonus_agent.agent_transport import TransportError
from bonus_agent.agent_worker import Driver, Journal, Pause


@pytest.mark.parametrize(
    "fault",
    ["source", "status", "stopped", "replaced", "unconfirmed", "cancelled", "outage", "refused"],
)
def test_paid_lookup_survives_only_the_same_pending_node(tmp_path, monkeypatch, fault):
    events = []
    node = dict(status="AWAITING_AGENT", run_id="r", node_id="n", node="mapping",
                packet={}, requirements="test")

    async def sleep(delay):
        assert 0 < delay <= 16

    async def call(name, **kw):
        events.append(name)
        assert kw["case_id"] == "abc"
        if name == "bonus_status":
            if "bonus_submit_node" in events:
                return dict(status="NEEDS_CONFIRMATION", controller="external", task={"run_id": "r"})
            current = dict(status="AWAITING_AGENT", controller="external", task={"run_id": "r"}, node_id="n")
            if "bonus_read_source" in events:
                if fault == "status" and events.count(name) == 2:
                    raise TransportError("dropped", retryable=True)
                if fault == "stopped":
                    current["status"] = "STOPPED"
                if fault == "replaced":
                    current["task"]["run_id"] = "replacement"
                if fault == "cancelled":
                    current["task"]["cancelled"] = True
                if fault == "unconfirmed":
                    current["budget"] = {"unconfirmed_reserved_tokens": 31}
            return current
        if name == "bonus_next_node":
            return node
        assert kw["run_id"] == "r" and kw["node_id"] == "n"
        if name == "bonus_read_source":
            assert kw["source"] == "S1" and kw["start"] == 7
            if fault == "refused":
                raise TransportError("rejected", tool_error=True)
            if events.count(name) == 1 or fault == "outage":
                raise TransportError("lost", retryable=True)
            return {"text": "ok"}
        assert name == "bonus_submit_node" and kw["response"] == {"result": "ok"}
        return dict(accepted=True, run_id="r", node_id="n")

    async def author(packet, read):
        events.append("paid")
        journal.reserve(20)
        journal.settle(11)
        row = await read(source="S1", start=7)
        return {"result": row["text"]}

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with Journal(tmp_path, "abc", 100) as journal:
        work = Driver(call, author, journal).run()
        if fault in {"source", "status"}:
            assert asyncio.run(work)["status"] == "NEEDS_CONFIRMATION"
            assert events.count("bonus_submit_node") == 1 and events.count("bonus_read_source") == 2
        elif fault == "stopped":
            assert asyncio.run(work)["status"] == "STOPPED"
        elif fault in {"refused", "outage"}:
            with pytest.raises(TransportError) as exc:
                asyncio.run(work)
            assert not exc.value.retryable
            assert events.count("bonus_read_source") == (1 if fault == "refused" else 6)
        else:
            with pytest.raises(Pause):
                asyncio.run(work)
        assert journal.data["used"] == 11 and events.count("paid") == 1
        if fault not in {"source", "status"}:
            assert "bonus_submit_node" not in events
            if fault != "outage":
                assert events.count("bonus_read_source") == 1
