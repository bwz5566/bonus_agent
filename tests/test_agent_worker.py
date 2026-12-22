"""The chat ends after bonus_start. A different process must finish the work."""

import asyncio
import json

import pytest

from bonus_agent.agent_worker import Driver, Journal, Pause


def test_review_wait_reconnect_paging_and_approval(tmp_path):
    class Server:
        current = "FAILED"
        calls = []
        resumed = 0
        reviews = 0
        submitted = 0
        authored = 0

        async def call(self, name, **args):
            self.calls.append(name)
            assert args["case_id"] == "abc987"
            if name == "bonus_status":
                return dict(
                    case_id="abc987",
                    controller="external",
                    status=self.current,
                    task=dict(run_id="live"),
                    version="v1",
                    budget={"remaining": 50000},
                )
            if name == "bonus_diagnose":
                return dict(error="未及时收到外部 Agent 的节点答复，已暂停。")
            if name == "bonus_resume":
                self.resumed += 1
                self.current = "RUNNING"
                return dict(accepted=True, run_id="live")
            if name == "bonus_next_node":
                assert args["run_id"] == "live"
                self.reviews += 1
                if self.reviews < 4:
                    return dict(status="RUNNING")
                body = json.dumps(dict(requirements="check", packet={"input": 1}))
                off = args.get("offset", 0)
                assert not off or args["node_id"] == "n"
                self.current = "AWAITING_AGENT"
                return dict(
                    case_id="abc987",
                    status=self.current,
                    node="group",
                    node_id="n",
                    run_id="live",
                    offset=off,
                    json_part=body[off : off + 25],
                    next_offset=25 if not off else None,
                )
            if name == "bonus_submit_node":
                self.submitted += 1
                if self.submitted == 1:
                    raise ConnectionError("dropped before delivery")
                self.current = "AWAITING_TOTAL_CONFIRMATION"
                raise ConnectionError("lost receipt")
            raise AssertionError(name)

    server = Server()

    async def author(node, read):
        assert node["packet"]["input"] == 1
        server.authored += 1
        return {"candidate": "one"}

    async def attempt():
        with Journal(tmp_path, "abc987", 10000) as log:
            return await Driver(server.call, author, log, poll=0).run(resume=True)

    for _ in range(2):
        with pytest.raises(ConnectionError):
            asyncio.run(attempt())
    assert asyncio.run(attempt())["status"] == "AWAITING_TOTAL_CONFIRMATION"
    assert server.resumed == server.authored == 1
    assert server.submitted == 2
    assert "bonus_start" not in server.calls


def test_prevent_replay_and_overbudget(tmp_path):
    with Journal(tmp_path, "x", 100) as log:
        with pytest.raises(Pause):
            with Journal(tmp_path, "x", 100):
                pass
        log.reserve(70)
        log.settle(60)
        with pytest.raises(Pause):
            log.reserve(41)
        log.reserve(30)
    with Journal(tmp_path, "x", 100) as log:
        with pytest.raises(Pause):
            log.reserve(1)


@pytest.mark.parametrize(
    "status", ["STOPPED", "NEEDS_CONFIRMATION", "AWAITING_TOTAL_CONFIRMATION", "FAILED", "NEEDS_RECHECK"]
)
def test_never_overrule_human_or_restart_failure(tmp_path, status):
    async def call(name, **args):
        if name == "bonus_diagnose":
            return {"error": "数据未通过"}
        assert name == "bonus_status"
        return {"controller": "external", "status": status, "task": {}}

    with Journal(tmp_path, "x", 100) as log:
        result = asyncio.run(Driver(call, None, log).run(resume=True))
    assert result["status"] == status


@pytest.mark.parametrize("options,changes", [
    ({}, {}), ({"start": True}, {}), ({"follow": True}, {}),
    ({"resume": True}, {"version": ""}),
    ({"resume": True}, {"task": {"cancelled": True}}),
    ({"resume": True}, {"pending": 1}),
    ({"resume": True}, {"launch_blocked": True}),
    ({"resume": True}, {"recheck": {"kind": "program_update", "id": "bad"}}),
    ({"resume": True}, {"recheck": {"kind": "missing_approval", "id": "b" * 64}}),
])
def test_recheck_requires_explicit_resume_and_current_server_action(tmp_path, options, changes):
    async def call(name, **args):
        assert name == "bonus_status"
        status = dict(controller="external", status="NEEDS_RECHECK", version="v1",
                      recheck={"kind": "program_update", "id": "a" * 64})
        return {**status, **changes}

    with Journal(tmp_path, "x", 100) as log:
        result = asyncio.run(Driver(call, None, log).run(**options))
        assert "launch" not in log.data
    assert result["status"] == "NEEDS_RECHECK"


def test_agent_takes_over_real_server_when_chat_exits(tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    from tests.test_mcp_author import setup_case, start, TestClient, Peer, Script

    app, key = setup_case(tmp_path, Script("direct"))
    script = Script("direct")
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)

        async def call(name, **kw):
            return peer.call(name, **kw)

        async def author(node, read):
            if node["node"] == "award/goal":
                assert (await read(source="S1"))["items"][1]["values"][1] == 100
            return script.respond(node["node"], node["packet"]["input"])

        with Journal(tmp_path / "agent", run["case_id"], 50000) as journal:
            got = asyncio.run(Driver(call, author, journal, poll=0).run(expected_run=run["run_id"]))
            assert got["status"] == "AWAITING_TOTAL_CONFIRMATION"
            assert journal.data["submitted"] == 4


@pytest.mark.parametrize(
    "cause,reason", [("unknown", "usage_unknown"), ("limit", "budget"), ("model", "model"),
                     ("time", "window"), ("input", "context")]
)
def test_worker_notifies_only_its_pending_dispatch_node(tmp_path, cause, reason):
    from bonus_agent.llm import LLMError

    calls = []

    async def call(name, **kw):
        calls.append((name, kw))
        if name == "bonus_status":
            return dict(
                controller="external", agent_dispatch=True, status="AWAITING_AGENT", task={"run_id": "run"}
            )
        assert kw["worker_id"]
        if name == "bonus_next_node":
            return dict(
                run_id="run", node_id="n", node="n1", requirements="R", packet={}, status="AWAITING_AGENT"
            )
        assert name == "bonus_worker_pause"
        return dict(accepted=True)

    async def author(node, read):
        if cause == "limit":
            journal.reserve(1050)
        elif cause == "unknown":
            journal.reserve(42)
        elif cause == "time":
            from bonus_agent.node_author import NodeWindowError
            raise NodeWindowError("sensitive material")
        elif cause == "input":
            from bonus_agent.context import ContextBudgetError
            raise ContextBudgetError("sensitive material")
        raise LLMError("sensitive material")

    with Journal(tmp_path, "x", 100) as journal:
        with pytest.raises((LLMError, Pause)):
            asyncio.run(Driver(call, author, journal).run())
        assert calls[-1] == (
            "bonus_worker_pause",
            dict(
                case_id="x", run_id="run", worker_id=journal.data["worker_id"], node_id="n", reason=reason
            ),
        )


def test_feedback_keeps_expression_paths_but_never_filesystem_paths():
    from bonus_agent.agent_cases import _clean

    for path in ([], ["query", "value"], ["args", 0], ["datasets", "订单明细"]):
        assert _clean({"path": path}) == {"path": path}
    for path in ("/srv/payroll", ["C:\\payroll"], ["..", "report.xlsx"], ["home/user"], [False]):
        assert "path" not in _clean({"path": path})


def test_watcher_does_not_lose_a_new_run_while_returning_a_receipt(tmp_path, monkeypatch):
    from bonus_agent import agent_worker as mod
    from types import SimpleNamespace

    url = "http://127.0.0.1:8080/mcp"
    cid = "a" * 12
    folder = tmp_path / mod.digest(url)[:24]
    folder.mkdir()
    (folder / (cid + ".json")).write_text("{}", encoding="utf8")
    actions = []

    class End(Exception):
        pass

    class Queue:
        def __init__(self, url, **kw):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def call(self, name):
            assert name == "bonus_worker_jobs"
            if "attached" in actions:
                raise End
            return {"cases": [{"case_id": cid, "run_id": "new"}] if actions else []}

    async def returned(*args):
        actions.append("settling")
        await asyncio.sleep(0.06)
        actions.append("settled")

    async def run(_, case, run_id):
        assert case == cid and run_id == "new"
        actions.append("attached")
        return "OK"

    monkeypatch.setattr(mod, "MCPTransport", Queue)
    monkeypatch.setattr(mod, "_return_receipt", returned)
    monkeypatch.setattr(mod, "safe_session", run)
    args = SimpleNamespace(url=url, allow_lan=False, state_dir=tmp_path, poll=0.01)
    with pytest.raises(End):
        asyncio.run(asyncio.wait_for(mod.watch(args), 3))
    assert actions == ["settling", "settled", "attached"]


@pytest.mark.parametrize("incomplete", [False, True])
def test_watch_rediscovers_disconnected_but_not_declined_job(monkeypatch, incomplete):
    from bonus_agent import agent_worker as mod
    from types import SimpleNamespace
    from collections import Counter

    seen = Counter()

    class End(Exception):
        pass

    class ListJobs:
        cycles = 0

        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call(self, name):
            assert name == "bonus_worker_jobs"
            ListJobs.cycles += 1
            if ListJobs.cycles > 4:
                raise End
            if incomplete and ListJobs.cycles == 2:
                # A missing file cannot count as withdrawal of this run,
                # otherwise the paused job is launched again on the next poll.
                return {"cases": [], "incomplete": True}
            return {"cases": [{"case_id": cid, "run_id": "r"} for cid in ("lost", "stopped")]}

    async def session(args, cid, run_id):
        seen[cid] += 1
        return "TRANSPORT_RETRY" if cid == "lost" and seen[cid] == 1 else "PAUSED"

    monkeypatch.setattr(mod, "MCPTransport", ListJobs)
    monkeypatch.setattr(mod, "safe_session", session)
    with pytest.raises(End):
        asyncio.run(mod.watch(SimpleNamespace(url="", allow_lan=False, poll=0.01)))
    assert seen == {"lost": 2, "stopped": 1}


@pytest.mark.parametrize("kind", ["legacy", "bad_end", "gap", "digest", "corrupt"])
def test_page_offsets_are_in_server_coordinates(tmp_path, kind):
    import hashlib

    raw = json.dumps({"requirements": "x", "packet": {"note": "v" * 24200}}, separators=(",", ":"))
    identity = dict(run_id="r", node_id="n", node="binding")

    def page(offset):
        part = raw[offset : offset + 24000]
        data = dict(
            **identity,
            offset=offset,
            json_part=part,
            next_offset=offset + 24000 if offset + 24000 < len(raw) else None,
        )
        if kind in {"digest", "corrupt"}:
            data["packet_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
            if kind == "corrupt" and offset:
                data["json_part"] = "b" + part[1:]
        elif offset == 0:
            data["json_part"] = part[:100] + ("（本地文件）" if kind != "gap" else "") + part[187:]
        elif kind == "bad_end" and offset < 24000:
            data["json_part"] = "q" + part[1:]
        return data

    async def call(name, **kw):
        assert name == "bonus_next_node"
        return page(kw["offset"])

    with Journal(tmp_path, "x", 100) as log:
        driver = Driver(call, None, log)
        if kind in {"legacy", "digest"}:
            packet = asyncio.run(driver.packet("r", page(0)))
            assert ("（本地文件）" in packet["packet"]["note"]) == (kind == "legacy")
        else:
            with pytest.raises(Pause):
                asyncio.run(driver.packet("r", page(0)))


def test_worker_shutdown_even_if_library_consumes_cancel(monkeypatch):
    from bonus_agent import agent_worker as mod
    from types import SimpleNamespace

    class Fake:
        queries = 0

        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def call(self, name):
            Fake.queries += 1
            if Fake.queries > 1:
                raise AssertionError("worker polled again after stop")
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return {"cases": []}

    async def exercise():
        task = asyncio.create_task(mod.watch(SimpleNamespace(url="", allow_lan=False, poll=0)))
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert Fake.queries == 1

    monkeypatch.setattr(mod, "MCPTransport", Fake)
    asyncio.run(exercise())


def test_real_mcp_masks_before_pagination(monkeypatch, tmp_path):
    """The JSON escape sequence in a quoted label must not eat a page."""
    pytest.importorskip("mcp.server.mcpserver")
    from bonus_agent.external_author import NodeChannel
    from tests.test_mcp_author import setup_case, start, TestClient, Peer, Script
    from bonus_agent.agent_cases import _clean

    orig = NodeChannel.request
    synthetic = {
        "quote": 'A:"performance" ' + "x" * 33000,
        "api_key": "never on wire",
        "file_details": "/home/private-data/never on wire",
        "expr": {"path": ["args", 1]},
    }

    def large(self, node, requirements, packet, remaining):
        return orig(self, node, "compile", synthetic, remaining)

    monkeypatch.setattr(NodeChannel, "request", large)
    app, key = setup_case(tmp_path, Script("direct"))
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)

        async def call(name, **kw):
            return peer.call(name, **kw)

        try:
            for _ in range(12):
                page = peer.call("bonus_next_node", **run)
                if page["status"] != "RUNNING":
                    break
            assert page["offset"] == 0 and page["packet_sha256"]
            assert page["next_offset"] == len(page["json_part"])
            assert "never on wire" not in page["json_part"]
            with Journal(tmp_path / "log", run["case_id"], 1000) as journal:
                data = asyncio.run(Driver(call, None, journal).packet(run["run_id"], page))
            assert data["packet"] == _clean(synthetic)
            assert data["packet"]["quote"] == synthetic["quote"]
            assert "never on wire" not in str(data)
        finally:
            peer.call("bonus_stop", **run)
            app.state.runner.jobs[run["case_id"]].thread.join(10)


def test_legacy_handoff_uses_post_review_budget_before_first_request(tmp_path, monkeypatch):
    from bonus_agent.agent_worker import BudgetPause
    from tests.test_node_author import NODE, make_author

    tools = []

    async def call(name, **kw):
        tools.append(name)
        if name == "bonus_status":
            ready = "bonus_next_node" in tools
            return dict(controller="external", task={"run_id": NODE["run_id"]},
                        status="AWAITING_AGENT" if ready else "RUNNING",
                        node_id=NODE["node_id"] if ready else None,
                        budget={"remaining": 100 if ready else 50000})
        if name == "bonus_next_node":
            return dict(**NODE, status="AWAITING_AGENT")
        pytest.fail("stale balance allowed a paid turn and submission")

    with Journal(tmp_path, "abc", 50000) as log:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=log.reserve, settle=log.settle)
        with pytest.raises(BudgetPause):
            asyncio.run(Driver(call, author, log, poll=0).run(follow=True))
        assert not calls and not log.data["reserved"] and not log.data["used"]
        assert tools == ["bonus_status", "bonus_next_node", "bonus_status"]


def test_budget_snapshot_limits_reservations_without_exposing_candidate(tmp_path):
    from bonus_agent.agent_worker import BudgetPause

    with Journal(tmp_path, "abc", 3000000) as log:
        log.save(used=2625347, candidate={"private": "private-data"}, worker_id="private-id")
        log.available = 2810053
        info = log.snapshot()
        assert info["author_remaining"] == 374653
        assert info["server_remaining"] == 2810053
        assert info["author_reservable"] == 184706
        assert "private" not in json.dumps(info)
        with pytest.raises(BudgetPause):
            log.reserve(184707)
        log.reserve(184706)
        assert log.snapshot()["author_reservable"] == 0
        log.settle(None)
        assert log.snapshot()["author_reserved"] == 184706
        with pytest.raises(Pause):
            log.reserve(1)
        log.settle(100)
        assert log.snapshot()["author_reservable"] == 184606
        log.available = None
        assert log.snapshot()["author_reservable"] == 374553


@pytest.mark.parametrize("budget", [{"remaining": 50000}, {"limit": None}])
def test_same_pending_budget_needs_no_extra_poll(tmp_path, monkeypatch, budget):
    from tests.test_node_author import NODE, make_author

    tools = []

    async def call(name, **kw):
        tools.append(name)
        if name == "bonus_status":
            terminal = "bonus_submit_node" in tools
            return dict(controller="external", task={"run_id": NODE["run_id"]},
                        status="STOPPED" if terminal else "AWAITING_AGENT",
                        node_id=NODE["node_id"], budget=budget)
        if name == "bonus_next_node":
            return dict(**NODE, status="AWAITING_AGENT")
        assert name == "bonus_submit_node"
        return dict(accepted=True, node_id=kw["node_id"], run_id=kw["run_id"])

    with Journal(tmp_path, "abc", 50000) as log:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=log.reserve, settle=log.settle)
        assert asyncio.run(Driver(call, author, log, poll=0).run(follow=True))["status"] == "STOPPED"
        assert len(calls) == 1 and log.data["submitted"] == 1
        assert tools == ["bonus_status", "bonus_next_node", "bonus_submit_node", "bonus_status"]


@pytest.mark.parametrize("fault", ["cancelled", "missing_id", "missing_balance", "unknown", "bad_balance"])
def test_no_paid_call_when_handoff_cannot_be_verified(tmp_path, monkeypatch, fault):
    from tests.test_node_author import NODE, make_author

    tools = []

    async def call(name, **kw):
        tools.append(name)
        if name == "bonus_next_node":
            return dict(**NODE, status="AWAITING_AGENT")
        assert name == "bonus_status"
        state = dict(controller="external", task={"run_id": NODE["run_id"]},
                     status="RUNNING", budget={"remaining": 50000})
        if "bonus_next_node" in tools:
            state.update(status="AWAITING_AGENT", node_id=NODE["node_id"])
            if fault == "missing_id":
                state.pop("node_id")
            if fault == "cancelled":
                state["task"]["cancelled"] = True
            if fault == "missing_balance":
                state.pop("budget")
            if fault == "unknown":
                state["budget"]["unconfirmed_reserved_tokens"] = 10
            if fault == "bad_balance":
                state["budget"]["remaining"] = True
        return state

    with Journal(tmp_path, "abc", 50000) as log:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=log.reserve, settle=log.settle)
        with pytest.raises(Pause):
            asyncio.run(Driver(call, author, log, poll=0).run(follow=True))
        assert not calls and log.data["reserved"] == log.data["used"] == 0
        assert tools == ["bonus_status", "bonus_next_node", "bonus_status"]


def test_budget_refresh_lifts_explicit_unlimited_server_and_keeps_author_cap(tmp_path):
    with Journal(tmp_path, "abc", 100) as log:
        log.save(used=70)
        log.observe_budget({"limit": 140, "remaining": 80, "actual_used_tokens": 40,
                            "inflight_reserved_tokens": 20})
        assert log.snapshot()["author_reservable"] == 10
        log.observe_budget({"limit": None, "actual_used_tokens": 60})
        assert log.snapshot()["server_remaining"] is None
        assert log.snapshot()["author_reservable"] == 30
        with pytest.raises(Pause):
            log.reserve(31)
        log.reserve(30)
        assert log.snapshot()["author_reservable"] == 0


@pytest.mark.parametrize("ledger_ready", [True, False])
def test_first_claim_refreshes_finite_limit_before_ledger_visible(tmp_path, monkeypatch, ledger_ready):
    from tests.test_node_author import NODE, make_author

    tools = []

    async def call(name, **kw):
        tools.append(name)
        if name == "bonus_status":
            budget = {"limit": 50000}
            if ledger_ready and "bonus_next_node" in tools:
                budget.update(remaining=50000, actual_used_tokens=0)
            terminal = "bonus_submit_node" in tools
            return dict(controller="external", task={"run_id": NODE["run_id"]},
                        status="STOPPED" if terminal else "AWAITING_AGENT",
                        node_id=NODE["node_id"], budget=budget)
        if name == "bonus_next_node":
            return dict(**NODE, status="AWAITING_AGENT")
        assert name == "bonus_submit_node"
        return dict(accepted=True, node_id=kw["node_id"], run_id=kw["run_id"])

    with Journal(tmp_path, "abc", 50000) as log:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=log.reserve, settle=log.settle)
        run = Driver(call, author, log, poll=0).run(follow=True)
        if ledger_ready:
            assert asyncio.run(run)["status"] == "STOPPED"
            assert len(calls) == log.data["submitted"] == 1
        else:
            with pytest.raises(Pause, match="剩余额度"):
                asyncio.run(run)
            assert not calls and not log.data["reserved"] and not log.data["submitted"]
        assert tools[:3] == ["bonus_status", "bonus_next_node", "bonus_status"]
