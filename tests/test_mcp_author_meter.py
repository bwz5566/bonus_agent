"""Author metering through the actual MCP, case runner and web UI, with no network."""
import hashlib
import json

import pytest

pytest.importorskip("mcp.server.mcpserver")
from fastapi.testclient import TestClient
from tests.test_mcp_author import Script, setup_case, start
from tests.test_mcp_service import PW, Peer

LEDGER = "a1" * 16
WORKER = "b2" * 16
LIMIT = 1_000_000
TOOL = "bonus_author_usage"


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, key = setup_case(tmp_path, Script("direct"), max_tokens=LIMIT)
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        http.post("/login", data={"username": "ops", "password": PW}, follow_redirects=False)
        try:
            yield Peer(http, key), app.state
        finally:
            for job in list(app.state.runner.jobs.values()):
                if job.thread and job.thread.is_alive():
                    job.cancel = True
                    job.thread.join(30)
                    assert not job.thread.is_alive()


def _legacy(peer, state):
    created = peer.call("bonus_create_case", request_id="legacy", name="历史试制", controller="external",
                        scenario="other_bonus", period="2027-01", award_target="试制奖")
    cid = created["case_id"]
    params = dict(case_id=cid, ledger_id=LEDGER, sequence=0, stage="sync",
                  version=created["version"], used=1200, reserved=0)
    peer.call(TOOL, error=True, **params)  # No service ledger yet.
    ledger = state.store.dir(cid) / ".model_budget" / "usage.json"
    ledger.parent.mkdir(exist_ok=True)
    ledger.write_text(json.dumps(dict(version=1, actual_used_tokens=2400, inflight_reserved_tokens=0,
                                      unconfirmed_reserved_tokens=0)), encoding="utf8")
    return params, ledger


def test_versioned_migration_is_idempotent_private_and_revocable(service):
    peer, state = service
    sync, path = _legacy(peer, state)
    cid = sync["case_id"]
    raw = path.read_bytes()
    for bad in (dict(used=0), dict(sequence=1), dict(reserved=1), dict(version="old"), dict(node_id="wrong")):
        peer.call(TOOL, error=True, **dict(sync, **bad))
    assert not path.with_name("author.json").exists()
    receipt = peer.call(TOOL, **sync)
    assert receipt["accepted"] and peer.call(TOOL, **sync) == receipt
    for bad in (dict(used=1500), dict(ledger_id="d" * 32)):
        peer.call(TOOL, error=True, **dict(sync, **bad))
    status = peer.call("bonus_status", case_id=cid)
    assert status["version"] == sync["version"] and status["author_meter_version"] == 1
    budget = status["budget"]
    assert budget["author_meter"] == receipt["author_meter"]
    assert receipt["author_meter"]["ledger_fingerprint"] == hashlib.sha256(LEDGER.encode()).hexdigest()
    assert LEDGER not in str(status) and LEDGER not in str(receipt)
    assert budget["remaining"] == LIMIT - 2400
    assert budget["combined"] == dict(actual_used_tokens=3600, reserved_tokens=0,
                                      remaining=LIMIT - 3600, includes_chat=False)
    page = peer.http.get(f"/cases/{cid}").text
    assert "编制与核算合计已用 3,600 tokens" in page and "合计剩余 996,400" in page
    assert "编制 1,200" in page and "核算服务 2,400" in page and "不含聊天用量" in page
    csrf = state.store.csrf(peer.http.cookies["bonus_session"])
    result = peer.http.post(f"/cases/{cid}/agent-access", data=dict(csrf=csrf, grant="0"), follow_redirects=False)
    assert result.status_code == 303
    assert "未获本案访问权限" in peer.call(TOOL, error=True, **sync)
    assert path.read_bytes() == raw and not state.runner.jobs


@pytest.fixture
def claimed(service, tmp_path):
    peer, state = service
    run = start(peer, tmp_path)
    job = state.runner.jobs[run["case_id"]]
    job.external.wait_for_node(30)
    pending = job.external.wait_status()
    assert pending and not pending["node_claimed"]
    keys = dict(**run, worker_id=WORKER, node_id=pending["node_id"])
    reserve = dict(**keys, ledger_id=LEDGER, sequence=1, stage="reserve", used=0, reserved=2000)
    peer.call(TOOL, error=True, **reserve)
    node = peer.call("bonus_next_node", **run, worker_id=WORKER)
    assert node["node_id"] == keys["node_id"]
    return peer, state, keys, node, reserve


def test_claim_and_balance_gate_submission_until_exact_settlement(claimed):
    peer, _, keys, node, reserve = claimed
    cid = keys["case_id"]
    response = Script("direct").respond(node["node"], node["packet"]["input"])
    for bad in (dict(worker_id="f" * 32), dict(node_id="wrong"), dict(run_id="wrong"), dict(reserved=LIMIT + 1)):
        peer.call(TOOL, error=True, **dict(reserve, **bad))
    path = f"/cases/{cid}"
    first = peer.http.get(path + "/progress").json()
    assert not first["fields"]["balance"]
    assert "不含外部编制和聊天用量" in first["fields"]["tokens"]
    receipt = peer.call(TOOL, **reserve)
    assert receipt["accepted"] and peer.call(TOOL, **reserve) == receipt
    peer.call(TOOL, error=True, **dict(reserve, sequence=2))
    peer.call("bonus_submit_node", error=True, **keys, response=response)
    status = peer.call("bonus_status", case_id=cid)
    assert status["node_id"] == keys["node_id"] and status["status"] == "AWAITING_AGENT"
    budget = status["budget"]
    assert budget["combined"]["reserved_tokens"] == 2000
    assert budget["combined"]["remaining"] == budget["remaining"] - 2000
    page = peer.http.get(path).text
    pending = peer.http.get(path + "/progress", params={"seen": first["cursor"]}).json()
    assert "log" not in pending and "data-progress='balance'" in page
    assert "预留 2,000" in page and "预留 2,000" in pending["fields"]["balance"]
    assert "不含外部编制和聊天用量" not in pending["fields"]["tokens"]
    for private in (LEDGER, receipt["author_meter"]["ledger_fingerprint"]):
        assert private not in page and private not in str(pending)
    settle = dict(reserve, stage="settle", reserved=0, used=340)
    for bad in (dict(node_id="wrong"), dict(run_id="wrong"), dict(sequence=2), dict(ledger_id="d" * 32)):
        peer.call(TOOL, error=True, **dict(settle, **bad))
    assert peer.call("bonus_status", case_id=cid)["budget"] == budget
    settled = peer.call(TOOL, **settle)
    assert settled["node_active"] is True
    assert settled["accepted"] and peer.call(TOOL, **settle) == settled
    peer.call(TOOL, error=True, **dict(settle, used=341))
    peer.call(TOOL, error=True, **reserve)
    after = peer.call("bonus_status", case_id=cid)["budget"]
    assert after["author_meter"]["used"] == 340 and after["combined"]["reserved_tokens"] == 0
    assert after["combined"]["remaining"] == budget["remaining"] - 340
    latest = peer.http.get(path + "/progress", params={"seen": pending["cursor"]}).json()
    assert "log" not in latest
    assert "预留 0" in latest["fields"]["balance"] and "编制 340" in latest["fields"]["balance"]
    assert f"合计剩余 {after['combined']['remaining']:,}" in latest["fields"]["balance"]
    assert peer.call("bonus_submit_node", **keys, response=response)["accepted"]
    peer.call("bonus_submit_node", error=True, **keys, response=response)


def test_late_settlement_only_clears_its_own_reservation_without_resuming(claimed):
    peer, state, keys, _, reserve = claimed
    cid = keys["case_id"]
    other, path = _legacy(peer, state)
    assert peer.call(TOOL, **reserve)["accepted"]
    assert peer.call("bonus_stop", case_id=cid, run_id=keys["run_id"])["stopping"]
    job = state.runner.jobs[cid]
    job.thread.join(30)
    assert not job.thread.is_alive()
    stopped = peer.call("bonus_status", case_id=cid)
    assert "预留 2,000" in peer.http.get(f"/cases/{cid}").text
    peer.call("bonus_resume", case_id=cid, version=stopped["version"], error=True)
    csrf = state.store.csrf(peer.http.cookies["bonus_session"])
    response = peer.http.post(f"/cases/{cid}/run", data={"csrf": csrf}, follow_redirects=False)
    assert response.status_code == 409 and "未结算" in response.text
    assert state.runner.jobs[cid] is job
    assert stopped["status"] == "STOPPED" and "未结算" in stopped["next_action"]
    assert "从已保存的进度继续核算" not in peer.http.get(f"/cases/{cid}").text
    settle = dict(reserve, stage="settle", reserved=0, used=270)
    peer.call(TOOL, error=True, **dict(settle, case_id=other["case_id"]))
    assert not path.with_name("author.json").exists()
    assert peer.call("bonus_status", case_id=cid)["budget"]["combined"]["reserved_tokens"] == 2000
    settled = peer.call(TOOL, **settle)
    assert settled["accepted"] and settled["node_active"] is False
    assert peer.call(TOOL, **settle) == settled
    after = peer.call("bonus_status", case_id=cid)
    assert after["status"] == stopped["status"] and after["task"]["run_id"] == keys["run_id"]
    assert "bonus_resume" in after["next_action"]
    assert state.runner.jobs[cid] is job and not job.thread.is_alive()
    assert after["budget"]["combined"]["reserved_tokens"] == 0
    assert after["budget"]["combined"]["remaining"] == after["budget"]["remaining"] - 270
    page = peer.http.get(f"/cases/{cid}").text
    assert "编制 270" in page and "预留 0" in page
    assert "从已保存的进度继续核算" in page
    assert f"合计剩余 {after['budget']['combined']['remaining']:,}" in page


@pytest.mark.parametrize("field", ["inflight_reserved_tokens", "unconfirmed_reserved_tokens"])
def test_review_without_receipt_cannot_spawn_a_doomed_external_run(claimed, field):
    peer, state, keys, _, _ = claimed
    cid = keys["case_id"]
    peer.call("bonus_stop", case_id=cid, run_id=keys["run_id"])
    job = state.runner.jobs[cid]
    job.thread.join(30)
    assert not job.thread.is_alive()
    folder = state.store.dir(cid)
    ledger = folder / ".model_budget" / "usage.json"
    usage = json.loads(ledger.read_bytes())
    usage[field] = 1200
    ledger.write_text(json.dumps(usage), encoding="utf8")
    original = ledger.read_bytes(), (folder / "task.json").read_bytes()
    st = peer.call("bonus_status", case_id=cid)
    assert st["status"] == "STOPPED"
    message = peer.call("bonus_resume", case_id=cid, version=st["version"], error=True)
    for text in (message, st["next_action"], peer.http.get(f"/cases/{cid}").text):
        assert "1,200" in text and "核算服务" in text and "账单" in text
        assert "从已保存的进度继续核算" not in text
    csrf = state.store.csrf(peer.http.cookies["bonus_session"])
    resp = peer.http.post(f"/cases/{cid}/run", data={"csrf": csrf}, follow_redirects=False)
    assert resp.status_code == 409 and "核算服务" in resp.text
    assert (ledger.read_bytes(), (folder / "task.json").read_bytes()) == original
    assert state.runner.jobs[cid] is job and peer.call("bonus_worker_jobs") == {"cases": []}
    # A genuine usage receipt settles the service, not the author counter.
    usage[field] = 0
    usage["actual_used_tokens"] += 913
    ledger.write_text(json.dumps(usage), encoding="utf8")
    ready = peer.call("bonus_status", case_id=cid)
    assert "bonus_resume" in ready["next_action"] and not job.thread.is_alive()
    assert peer.call("bonus_resume", case_id=cid, version=ready["version"])["accepted"]


@pytest.mark.parametrize("fault", ["lost", "ack", "no_usage", "mismatch", "preparing"])
def test_watch_reconciles_only_proven_receipts_after_a_stop(claimed, tmp_path, monkeypatch, fault):
    import asyncio
    from types import SimpleNamespace
    from bonus_agent import agent_worker as worker

    peer, state, keys, _, reserve = claimed
    cid = keys["case_id"]
    peer.call(TOOL, **reserve)
    peer.call("bonus_stop", case_id=cid, run_id=keys["run_id"])
    job = state.runner.jobs[cid]
    job.thread.join(30)
    assert not job.thread.is_alive() and peer.call("bonus_worker_jobs") == {"cases": []}
    url = "http://127.0.0.1:8080/mcp"
    args = SimpleNamespace(url=url, state_dir=tmp_path / "worker", author_limit=LIMIT, allow_lan=False, poll=0.01)
    folder = args.state_dir / worker.digest(url)[:24]
    request = {k: v for k, v in reserve.items() if k not in ("case_id", "worker_id")}
    if fault == "ack":
        peer.call(TOOL, **dict(reserve, stage="settle", reserved=0, used=270))
    unknown = fault in ("no_usage", "preparing")
    local = request if unknown else dict(request, stage="settle", used=270, reserved=0)
    if fault == "mismatch":
        local = dict(local, sequence=2)
    with worker.Journal(folder, cid, LIMIT) as log:
        log.save(meter=local, reserved=local["reserved"], used=local["used"],
                 preparing=fault == "preparing", owe_settlement=not unknown)
        before = log.file.read_bytes()
    calls = []

    class Local:
        def __init__(self, url, **kwargs):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def call(self, name, **kwargs):
            assert name in ("bonus_status", "bonus_worker_jobs", TOOL)
            if name == TOOL:
                assert kwargs["stage"] == "settle"
                calls.append(kwargs["used"])
            return peer.call(name, **kwargs)

    monkeypatch.setattr(worker, "MCPTransport", Local)
    monkeypatch.setattr(worker, "build_author", lambda *_: pytest.fail("receipt replay must not call a model"))

    async def restart():
        daemon = asyncio.create_task(worker.watch(args))
        try:
            for _ in range(40):
                await asyncio.sleep(0.015)
                if calls or daemon.done():
                    break
        finally:
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)
        if not daemon.cancelled():
            daemon.result()

    asyncio.run(restart())
    current = peer.call("bonus_status", case_id=cid)
    assert current["status"] == "STOPPED" and current["task"]["run_id"] == keys["run_id"]
    meter = current["budget"]["author_meter"]
    if fault in ("no_usage", "mismatch"):
        assert calls == [] and meter["reserved"] == 2000
        assert log.file.read_bytes() == before
    else:
        amount = 0 if fault == "preparing" else 270
        assert meter["reserved"] == 0 and meter["used"] == amount
        assert not log.read()["owe_settlement"] and not log.read()["reserved"]
        assert calls == [amount]
        asyncio.run(restart())
        assert calls == [amount]
    assert state.runner.jobs[cid] is job and not job.thread.is_alive()
