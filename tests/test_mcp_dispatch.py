"""The worker can discover active, authorized external runs without enumerating cases."""

import pytest

pytest.importorskip("mcp.server.mcpserver")
from fastapi.testclient import TestClient
from bonus_agent.web import Job
from tests.test_mcp_author import Peer, Script, setup_case, start
from tests.test_mcp_service import PW

pytestmark = [pytest.mark.verify, pytest.mark.reread, pytest.mark.evidence]


def test_dispatch_defaults_only_new_mcp_cases_and_preserves_idempotency(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, token = setup_case(tmp_path, Script("direct"))
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, token)
        def create(request, **kw):
            return peer.call("bonus_create_case", request_id=request, name="demo",
                             scenario="other_bonus", award_target="示例", period="2026-09", **kw)
        new = create("new")
        assert new["controller"] == "external" and new["agent_dispatch"]
        explicit = create("old", controller="internal")
        assert explicit["controller"] == "internal" and "agent_dispatch" not in explicit
        assert create("old")["case_id"] == explicit["case_id"]
        assert "该请求编号" in create("old", controller="external", error=True)
        assert create("new")["case_id"] == new["case_id"]
        assert peer.call("bonus_worker_jobs") == {"cases": []}


@pytest.mark.parametrize("dispatch", [False, True])
def test_worker_discovery_and_chat_handoff(tmp_path, monkeypatch, dispatch):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1" if dispatch else "0")
    app, token = setup_case(tmp_path, Script("direct"))
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, token)
        names = {item["name"] for item in peer.rpc("tools/list")["tools"]}
        assert ("bonus_worker_jobs" in names) is dispatch
        assert ("bonus_worker_pause" in names) is dispatch
        if dispatch:
            assert peer.call("bonus_worker_jobs") == {"cases": []}
        run = start(peer, tmp_path)
        cid = run["case_id"]
        try:
            for _ in range(10):
                slot = peer.call("bonus_next_node", **run, **({"worker_id": "a" * 32} if dispatch else {}))
                if slot["status"] != "RUNNING":
                    break
            assert slot["status"] == "AWAITING_AGENT"
            st = peer.call("bonus_status", case_id=cid)
            assert st["status"] == "AWAITING_AGENT"
            assert st.get("agent_dispatch", False) is dispatch
            url = f"/cases/{cid}"
            http.post("/login", data={"username": "ops", "password": PW}, follow_redirects=False)
            live = http.get(url).text
            progress = http.get(url + "/progress")
            assert progress.headers["cache-control"] == "no-store"
            fields = progress.json()["fields"]
            assert token not in live and token not in progress.text
            assert "本步等待还剩" in fields["title"] and "本步等待还剩" in live
            assert st["node_claimed"] and st["remaining_seconds"] > 0
            assert "已领取" in fields["message"] and "已领取" in st["progress"]
            assert fields["message"] in live
            if dispatch:
                assert "常驻 Agent" in fields["message"] and "原聊天中继续" not in live
                assert "核算服务的用量" in live
            else:
                assert "原聊天中继续" in live and "常驻 Agent" not in live
            if dispatch:
                assert "不要" in st["next_action"]
                assert st["worker_attached"]
                assert "常驻" in peer.call("bonus_next_node", **run, error=True)
                assert "已有" in peer.call("bonus_next_node", **run, worker_id="b" * 32, error=True)
                assert "常驻" in peer.call(
                    "bonus_submit_node", **run, node_id=slot["node_id"], response={"x": 1}, error=True
                )
                assert peer.call("bonus_next_node", **run, worker_id="a" * 32)["node_id"] == slot["node_id"]
                assert "原聊天中继续" not in st["progress"]
                assert peer.call("bonus_worker_jobs") == {"cases": [run]}
                assert peer.call("bonus_status", case_id=cid)["node_id"] == slot["node_id"]
            else:
                assert "bonus_next_node" in st["next_action"]
        finally:
            peer.call("bonus_stop", **run)
            app.state.runner.jobs[cid].thread.join(15)
        page = http.get(url).text
        if dispatch:
            assert "常驻 Agent" in page and "请在原对话中继续" not in page
            assert peer.call("bonus_worker_jobs") == {"cases": []}
        else:
            assert "请在原对话中继续" in page


def test_discovery_filters_unshared_internal_and_finished_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, token = setup_case(tmp_path, Script("direct"))
    store = app.state.store
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, token)
        for kind in ("internal", "revoked", "other", "stopped", "done", "failed", "no_channel"):
            st = peer.call(
                "bonus_create_case",
                name="测试",
                scenario="sales_commission",
                controller="internal" if kind == "internal" else "external",
                period="2026-09",
                request_id=kind,
            )
            cid = st["case_id"]
            meta = store.meta(cid)
            if kind in ("revoked", "other"):
                meta["agent_user"] = "" if kind == "revoked" else "someone-else"
                store.save_meta(cid, meta)
            job = Job(cid, "test")
            job.cancel = kind == "stopped"
            if kind in ("done", "failed"):
                job.status = kind
            if kind != "no_channel":
                job.external = object()
            app.state.runner.jobs[cid] = job
        assert peer.call("bonus_worker_jobs") == {"cases": []}


def test_incomplete_worker_queue_omits_unreadable_job_and_keeps_the_other(tmp_path, monkeypatch):
    from tests.test_mcp_service import _deny_reads
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, token = setup_case(tmp_path, Script("direct"))
    runs = []
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, token)
        for request in ("first", "next"):
            meta = peer.call("bonus_create_case", name=request, scenario="sales_commission",
                             period="2026-09", request_id=request, controller="external")
            cid = meta["case_id"]
            job = Job(cid, "test")
            job.external = object()
            app.state.runner.jobs[cid] = job
            runs.append(dict(case_id=cid, run_id=job.run_id))
        with monkeypatch.context() as patch:
            _deny_reads(patch, app.state.store.dir(runs[0]['case_id'])/'meta.json', 5)
            assert peer.call("bonus_worker_jobs") == {"cases": runs[1:], "incomplete": True}
        assert peer.call("bonus_worker_jobs") == {"cases": sorted(runs, key=lambda r:r["case_id"])}


def test_dispatch_timeout_keeps_resume_signal_and_reports_actual_handoff():
    from types import SimpleNamespace
    from threading import BoundedSemaphore
    from bonus_agent.external_author import NodeChannel
    from bonus_agent.llm import RunBudgetError
    from bonus_agent.web import current_failure_context

    slots = BoundedSemaphore(1)
    runner = SimpleNamespace(
        slots=slots, agent=SimpleNamespace(agent_dispatch=True), _progress=lambda *a: None
    )
    channel = NodeChannel(runner, Job("a" * 12, "ops"), timeout=0)
    with slots, pytest.raises(RunBudgetError, match="未及时收到外部 Agent 的节点答复") as exc:
        channel.request("adaptive/rules/a", "读取本组", {"api_key": "never-shown"}, None)
    assert "常驻 Agent" in str(exc.value) and "never-shown" not in str(exc.value)
    old = dict(status="FAILED", error="未及时收到外部 Agent 的节点答复，已暂停。请在原聊天中查询进度。")
    failure = current_failure_context(old, {}, dispatch=True)
    assert "常驻 Agent" in failure["advice"] and "重试" in failure["advice"]
    assert "原聊天" not in failure["advice"]
    assert "外部 Agent" in failure["title"]
    assert channel.wait_remaining() is None


def test_only_attached_worker_can_pause_current_node(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, token = setup_case(tmp_path, Script("direct"))
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, token)
        run = start(peer, tmp_path)
        cid = run["case_id"]
        job = app.state.runner.jobs[cid]
        try:
            with job.external.condition:
                assert job.external.condition.wait_for(lambda: job.external.pending, timeout=25)
            st = peer.call("bonus_status", case_id=cid)
            assert st["status"] == "AWAITING_AGENT" and not st["worker_attached"]
            assert not st["node_claimed"] and "尚未领取" in st["progress"]
            assert st["remaining_seconds"] > 0 and st["waiting_seconds"] >= 0
            assert not peer.call("bonus_status", case_id=cid)["node_claimed"]
            args = dict(**run, node_id=st["node_id"], worker_id="a" * 32, reason="usage_unknown")
            assert "尚未领取" in peer.call("bonus_worker_pause", error=True, **args)
            node = peer.call("bonus_next_node", **run, worker_id=args["worker_id"])
            assert node["node_id"] == args["node_id"]
            for change in (
                {"node_id": "expired"},
                {"run_id": "wrong"},
                {"worker_id": "b" * 32},
                {"reason": "transport"},
                {"reason": "arbitrary credential or data"},
            ):
                peer.call("bonus_worker_pause", error=True, **{**args, **change})
                assert peer.call("bonus_status", case_id=cid)["node_id"] == st["node_id"]
            receipt = peer.call("bonus_worker_pause", **args)
            assert receipt["accepted"] and receipt["paused"] and receipt["reason"] == "usage_unknown"
            assert receipt["node_id"] == args["node_id"] and receipt["run_id"] == run["run_id"]
            job.thread.join(15)
            assert not job.thread.is_alive() and not job.cancel
            failure = peer.call("bonus_diagnose", case_id=cid)
            assert failure["status"] == "FAILED"
            assert "未及时收到" not in failure["error"]
            assert "usage_unknown" in failure["error"]
            assert "用量" in failure["failure"]["advice"]
            assert "arbitrary credential" not in str(failure)
            peer.call("bonus_worker_pause", error=True, **args)
            assert peer.call("bonus_worker_jobs") == {"cases": []}
        finally:
            if job.thread.is_alive():
                peer.call("bonus_stop", **run)
                job.thread.join(15)


def test_worker_pause_cannot_replace_a_submitted_candidate():
    import time
    from types import SimpleNamespace
    from bonus_agent.external_author import NodeChannel

    audit = []
    runner = SimpleNamespace(
        agent=SimpleNamespace(agent_dispatch=True),
        store=SimpleNamespace(audit=lambda *a, **kw: audit.append(kw)),
    )
    channel = NodeChannel(runner, Job("c" * 12, "test"))
    channel.pending = (
        {"run_id": channel.job.run_id, "node_id": "first", "node": "rules"},
        {},
        "",
        time.monotonic() + 30,
    )
    channel.submit("first", {"ok": True})
    with pytest.raises(ValueError):
        channel.pause("first", "budget")
    assert channel.response == {"ok": True}
    assert len(audit) == 1


@pytest.mark.parametrize("reason", ["budget", "model", "repeated", "protocol", "usage_unknown", "window", "context", "source_recheck"])
def test_worker_pause_reason_has_actionable_diagnosis(reason):
    from bonus_agent.external_author import worker_pause_message
    from bonus_agent.web import current_failure_context

    message = worker_pause_message(reason)
    failure = current_failure_context(dict(status="FAILED", error=message), {}, dispatch=True)
    assert failure["failure_code"] == "worker_" + reason
    assert failure["advice"] and failure["cause"]
    assert "超时" not in failure["title"]
    with pytest.raises(ValueError):
        worker_pause_message("untrusted free text")


def test_read_when_node_appears_between_last_poll_and_status():
    """A status snapshot never substitutes for a complete next_node response."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from bonus_agent.agent_cases import AgentCases

    identity = dict(node_id="p", run_id="run", node="settlement")
    channel = Mock()
    full = dict(**identity, packet={"input": "evidence"}, requirements="confirm", next_offset=None)
    channel.read.side_effect = [None, full]
    job = SimpleNamespace(run_id="run", external=channel)
    runner = SimpleNamespace(jobs={"cid": job}, running=lambda cid: True)
    cases = object.__new__(AgentCases)
    cases.agent_dispatch = False
    cases.service = SimpleNamespace(gate=lambda cid: nullcontext(), runner=runner)
    cases._access = lambda cid: {"controller": "external"}
    cases._status = lambda *args: dict(case_id="cid", status="AWAITING_AGENT", **identity)
    with patch("time.monotonic", side_effect=[0, 4]):
        result = cases.node("cid", "run", "read", node_id="", offset=0)
    assert result["packet"] == full["packet"]
    assert result["requirements"] == full["requirements"]


def test_claim_belongs_to_one_node_and_does_not_extend_the_deadline():
    import time
    from types import SimpleNamespace
    from bonus_agent.external_author import NodeChannel

    job = Job("b" * 12, "ops")
    channel = NodeChannel(SimpleNamespace(agent=SimpleNamespace(agent_dispatch=True)), job)
    deadline = time.monotonic() + 45
    for key in ("one", "two"):
        channel.pending = (dict(run_id=job.run_id, node_id=key, node="scope_mapping"), {}, "{}", deadline)
        assert not channel.wait_status()["node_claimed"]
        assert "销售" not in channel.wait_status()["progress"]  # No scenario assumptions.
        assert "核算范围" in channel.wait_status()["progress"]
        with pytest.raises(ValueError):
            channel.read("bad", claim=True)
        assert not channel.wait_status()["node_claimed"]
        assert channel.read("", claim=True)["node_id"] == key
        assert channel.wait_status()["node_claimed"]
        assert channel.pending[3] == deadline
    channel.response = {"done": True}
    assert channel.wait_status() is None
