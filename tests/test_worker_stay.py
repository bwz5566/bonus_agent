"""One authorized launch. Real user actions issue subsequent run IDs."""
import asyncio
import json
import secrets
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bonus_agent import agent_worker as worker
from bonus_agent.agent_transport import TransportError

CID = "abc123def456"


def status(name, run, **kw):
    return dict(case_id=CID, controller="external", task={"run_id": run}, status=name, **kw)


def test_unreadable_delivery_never_launches_or_retries_export(tmp_path):
    calls = []

    async def call(name, **kwargs):
        calls.append(name)
        assert name == "bonus_status"
        return status("OK", "run", version="v4", delivery={"status": "UNVERIFIED"},
                      next_action="服务无法读取结果，请核对服务账号权限。无需重新核算。")

    with worker.Journal(tmp_path, CID, 100) as journal:
        with pytest.raises(worker.Pause, match="服务无法读取结果"):
            asyncio.run(worker.Driver(call, None, journal, poll=0).run(resume=True))
        assert calls == ["bonus_status"] and journal.data["submitted"] == 0


@pytest.mark.parametrize("first", ["start", "resume"])
def test_stay_launches_once_and_only_observes_later_decisions(tmp_path, first):
    pending = "READY" if first == "start" else "READY_TO_RESUME"
    states = iter([status(pending, "old", version="v1"), status("NEEDS_CONFIRMATION", "a"),
                   status("READY_TO_RESUME", "a", version="v2"), status("AWAITING_AGENT", "b"),
                   status("AWAITING_TOTAL_CONFIRMATION", "b"), status("APPROVED", "b", version="v3"),
                   status("OK", "c", version="v4")])
    actions = []

    async def call(name, **kw):
        if name == "bonus_status":
            return next(states)
        actions.append(name)
        if name == "bonus_" + first:
            assert kw["version"] == "v1"
            return {"accepted": True, "run_id": "a"}
        if name == "bonus_next_node":
            assert kw["run_id"] == "b"
            return dict(status="AWAITING_AGENT", run_id="b", node_id="n", node="formula",
                        requirements="rates", packet={})
        if name == "bonus_submit_node":
            return dict(accepted=True, run_id="b", node_id="n")
        assert name in {"bonus_result", "bonus_export"} and kw["version"] == "v4"
        return dict(version="v4", status="OK", download_url="/summary", sha256="verified")

    async def author(node, read):
        return {"proposal": "fresh"}

    with worker.Journal(tmp_path, CID, 100) as journal:
        out = asyncio.run(worker.Driver(call, author, journal, poll=0).run(**{first: True}, stay=True))
        assert out["sha256"] == "verified"
        assert actions == ["bonus_"+first, "bonus_next_node", "bonus_submit_node", "bonus_result", "bonus_export"]


@pytest.mark.parametrize("launch", ["lost_receipt", "lost_after_decision", "active_on_attach",
                                    "single_launch", "before_launch"])
def test_reconnect_cannot_launch_again_even_on_a_new_resumable_version(tmp_path, monkeypatch, launch):
    actions = []
    states = [status("READY_TO_RESUME", "orig", version="v1")]
    if launch == "before_launch":
        states = [status("FAILED", "orig", version="v1")]
    elif launch not in ("lost_receipt", "single_launch"):
        if launch == "active_on_attach":
            states.clear()
        states.extend([status("NEEDS_CONFIRMATION", "new", version="v2"), None])
    states.extend([status("READY_TO_RESUME", "new", version="v3"), status("STOPPED", "last")])

    class Stub:
        def __init__(self, url, **kw):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call(self, name, **kw):
            if name == "bonus_status":
                st = states.pop(0)
                if st:
                    return st
                raise TransportError("interrupted", retryable=True)
            if name == "bonus_diagnose" and launch == "before_launch":
                raise TransportError("lost diagnosis", retryable=True)
            assert name == "bonus_resume"
            actions.append(kw["version"])
            if launch in ("lost_receipt", "single_launch"):
                raise TransportError("interrupted", retryable=True)
            return dict(accepted=True, run_id="new")

    async def skip(_):
        pass

    monkeypatch.setattr(worker, "MCPTransport", Stub)
    monkeypatch.setattr(worker, "build_author", lambda *a: None)
    monkeypatch.setattr(worker.asyncio, "sleep", skip)
    args = SimpleNamespace(url="local", allow_lan=False, state_dir=tmp_path, author_limit=100,
                           start=False, resume=True, watch=False, follow=False, stay=launch != "single_launch", poll=1)
    if launch == "before_launch":
        with pytest.raises(worker.Pause, match="版本已改变"):
            asyncio.run(worker.client_session(args, CID))
        assert actions == []
        return
    expected = "READY_TO_RESUME" if launch == "single_launch" else "STOPPED"
    assert asyncio.run(worker.client_session(args, CID)) == expected
    assert actions == ([] if launch == "active_on_attach" else ["v1"])


@pytest.mark.parametrize("flags", ["--watch --check", "--watch --stay",
                                   f"--case {CID} --follow --stay", f"--case {CID} --stay",
                                   f"--case {CID} --resume --check"])
def test_invalid_cli_combinations_never_connect(monkeypatch, flags):
    monkeypatch.setattr("sys.argv", ["bonus-agent-worker", "--author-limit", "500", *flags.split()])
    monkeypatch.setattr(worker, "MCPTransport", lambda *a, **kw: pytest.fail("unexpected contact"))
    with pytest.raises(SystemExit) as exc:
        worker.main()
    assert exc.value.code == 2


def test_stay_refuses_shared_dispatch_or_implicit_launch(tmp_path):
    async def queue(name, **kw):
        assert name == "bonus_status"
        return status("READY_TO_RESUME", "old", version="version", agent_dispatch=True)

    with worker.Journal(tmp_path, CID, 100) as journal:
        driver = worker.Driver(queue, None, journal)
        for params in ({}, {"resume": True}, {"start": True, "resume": True}, {"follow": True}):
            with pytest.raises(worker.Pause):
                asyncio.run(driver.run(stay=True, **params))


@pytest.mark.parametrize("choice,rate", [("1", Decimal("0.1")), ("2", Decimal("0.2"))])
def test_single_worker_real_mcp_and_chat_to_people_and_download(tmp_path, monkeypatch, choice, rate):
    """Only the two models and user clicks are simulated. No real data or remote calls."""
    pytest.importorskip("mcp.server.mcpserver")
    import httpx
    from tests.test_mcp_author import TestClient, Peer, Rates, prepare_order, setup_case, plugin

    secret = secrets.token_urlsafe(40)
    app, key = setup_case(tmp_path, Rates(rate), decision_token=secret, decision_user="owner")
    client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(plugin.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    tool = plugin.Tools()
    tool.valves.server_url = "http://127.0.0.1:8080"
    tool.valves.decision_token = secret
    submitted, human, launched = [], [], []
    with TestClient(app, base_url=tool.valves.server_url) as http:
        peer = Peer(http, key)
        order = prepare_order(peer, tmp_path,
            "试制奖按每条明细的计奖额计奖，基础档10%，提高档20%，待选择。包含冲减，按分汇总。")
        cid = order["case_id"]
        script = Rates(rate)

        async def author(node, read):
            submitted.append((node["run_id"], node["node"]))
            return script.respond(node["node"], node["packet"]["input"])

        async def call(name, **kw):
            if name == "bonus_start":
                launched.append(kw["version"])
            assert name not in {"bonus_resume", "bonus_user_decision"}
            result = peer.call(name, **kw)
            if name == "bonus_status" and result["status"] in worker.HUMAN:
                replies = iter([choice, True] if result["status"] == "NEEDS_CONFIRMATION" else [True])

                async def click(payload):
                    return next(replies)

                response = await tool.bonus_user_decision(cid, {"id": "owner"}, click)
                human.append((result["status"], json.loads(response)["run_id"]))
            return result

        with worker.Journal(tmp_path / "one_worker", cid, 500000) as journal:
            driver = worker.Driver(call, author, journal, poll=0.01)
            done = asyncio.run(asyncio.wait_for(driver.run(start=True, stay=True), timeout=90))
            assert journal.data["submitted"] == len(submitted)
        assert launched == [order["version"]]
        assert [s for s,_ in human] == ["NEEDS_CONFIRMATION", "AWAITING_TOTAL_CONFIRMATION"]
        assert len(set(r for r,_ in submitted)) == 2 and submitted[-1][0] == human[0][1]
        assert done["status"] == "OK" and done["sha256"]
        result = peer.call("bonus_result", case_id=cid, view="people", version=done["version"])
        assert {row["name"]: Decimal(row["amount"]) for row in result["items"]} == {
            "甲": 120*rate, "乙": -30*rate}
        assert peer.call("bonus_export", case_id=cid, version=done["version"])["sha256"] == done["sha256"]
