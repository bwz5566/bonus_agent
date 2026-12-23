"""Signed Open WebUI interactions with synthetic cases and no external calls."""

import asyncio
import hashlib
import json
import secrets
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("mcp.server.mcpserver")
from fastapi.testclient import TestClient

from bonus_agent import case as cs
from bonus_agent.web import Store, create_app, load_questions
from integrations import openwebui_bonus as plugin
from tests.test_mcp_service import PW, Peer, attach, new


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.users.add("ops", PW, ["editor", "approver"])
    key, secret = secrets.token_urlsafe(40), secrets.token_urlsafe(40)
    app = create_app(
        tmp_path, lambda: pytest.fail("unexpected model request"),
        mcp_user="ops", mcp_token=key+"-calc", legacy_case_token=key, decision_token=secret, decision_user="owner",
    )
    client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(plugin.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    tool = plugin.Tools()
    tool.valves.server_url = "http://127.0.0.1:8080"
    tool.valves.decision_token = secret
    with TestClient(app, base_url=tool.valves.server_url) as http:
        peer = Peer(http, key)

        def create(request):
            cid = attach(peer, new(peer, request))["case_id"]
            out = store.dir(cid) / "out"
            cs.save_case(out, {"rounds": [{"status": "NEEDS_CONFIRMATION", "n": 1}]})
            (out / "questions.yaml").write_text(json.dumps([
                {"id": "q1", "text": "使用哪个期间？", "options": ["按月", "按季度"]},
                {"id": "q2", "text": "使用哪份名单？", "options": ["本期名单", "年度名单"]},
            ], ensure_ascii=False), encoding="utf8")
            return cid

        cid = create("first")

        def preview(case=cid, uid="owner"):
            return asyncio.run(plugin._request(tool.valves, uid, case, "preview"))

        def suggest(text, qid="q1"):
            status = peer.call("bonus_status", case_id=cid)
            return peer.call("bonus_answer", case_id=cid, question_id=qid, version=status["version"], suggestion=text)

        def act(*replies):
            events, it = [], iter(replies)

            async def event(payload):
                events.append(payload)
                return next(it)

            result = asyncio.run(tool.bonus_user_decision(cid, {"id": "owner"}, event))
            return result, events

        yield SimpleNamespace(cid=cid, root=store.dir(cid), cases=app.state.agent_cases, tool=tool,
                              preview=preview, suggest=suggest, create=create, act=act)


def _drop_commit_response(monkeypatch, *, reached_server):
    real = httpx.ASGITransport.handle_async_request
    requests = []

    async def send(transport, request):
        if request.url.path != "/integrations/openwebui/decision":
            return await real(transport, request)
        action = json.loads(request.content)["action"]
        requests.append((action, hashlib.sha256(request.content).hexdigest()))
        if action != "commit":
            return await real(transport, request)
        if reached_server:
            response = await real(transport, request)
            assert response.status_code == 200
            await response.aclose()
        raise httpx.ReadTimeout("lost reply", request=request)

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", send)
    return requests


@pytest.mark.parametrize("delivered", [False, True])
def test_lost_answer_reply_only_reads_proof_of_that_request(bridge, monkeypatch, delivered):
    calls = _drop_commit_response(monkeypatch, reached_server=delivered)
    raw, events = bridge.act("2", True)
    assert [name for name, _ in calls] == ["preview", "commit", "outcome"]
    assert len(events) == 2
    data = json.loads(raw)
    assert data["request_effect"] == ("answer_saved" if delivered else "unknown")
    assert "重复" in data["message"] and "run_id" not in data
    assert bridge.preview()["question_id"] == ("q2" if delivered else "q1")
    assert not bridge.cases.service.runner.jobs
    audit = bridge.cases.store.audit_log(bridge.cid)
    assert sum(a.get("action") == "答复问题" for a in audit) == int(delivered)
    assert "按季度" not in raw
    if delivered:
        ref = calls[1][1]
        def query(cid, request_id, uid="owner"):
            return asyncio.run(plugin._request(bridge.tool.valves, uid, cid, "outcome", request_id=request_id))
        assert query(bridge.cid, ref)["request_effect"] == "answer_saved"
        assert query(bridge.create("unrelated"), ref)["request_effect"] == "unknown"
        assert query(bridge.cid, "c" * 64)["request_effect"] == "unknown"
        with pytest.raises(httpx.HTTPStatusError):
            query(bridge.cid, ref, "other")
        bridge.cases.share(bridge.cid, bridge.cases.actor(), False)
        with pytest.raises(httpx.HTTPStatusError):
            query(bridge.cid, ref)


def test_lost_launch_does_not_discard_or_repeat_saved_answer(bridge, monkeypatch):
    first, _ = bridge.act("2", True)
    assert json.loads(first)["pending"] == 1
    launches = []

    def unavailable(cid, *_):
        launches.append(cid)
        raise RuntimeError("private backend detail")

    monkeypatch.setattr(bridge.cases.service, "start", unavailable)
    raw, _ = bridge.act("1", True)
    result = json.loads(raw)
    assert result["request_effect"] == "answer_saved" and result["saved"]
    assert "运行编号" in result["message"] and "private" not in raw
    assert launches == [bridge.cid] and "run_id" not in result
    assert [q.get("answer") for q in load_questions(bridge.root / "out")] == ["按季度", "本期名单"]
    assert bridge.cases.status(bridge.cid)["status"] == "READY_TO_RESUME"
    again, events = bridge.act()
    assert json.loads(again)["reason"] == "answers_received" and not events and launches == [bridge.cid]


def test_changed_question_has_verified_reason_and_never_applies_old_choice(bridge, monkeypatch):
    path = bridge.root / "out" / "questions.yaml"
    async def click(event):
        if event["type"] == "input":
            return "2"
        path.write_text(path.read_text("utf8").replace("按季度", "按周"), encoding="utf8")
        return True

    def answer():
        return asyncio.run(bridge.tool.bonus_user_decision(bridge.cid, {"id": "owner"}, click))
    initial = path.read_bytes()
    notice = json.loads(answer())
    assert notice["request_effect"] == "not_applied" and notice["reason"] == "version_changed"
    assert "未保存" in notice["message"] and not load_questions(bridge.root / "out")[0].get("answer")
    path.write_bytes(initial)
    real = httpx.ASGITransport.handle_async_request

    async def alter(transport, request):
        response = await real(transport, request)
        if response.status_code == 409:
            return httpx.Response(409, headers=response.headers, json=dict(notice, message="伪造成功"))
        return response

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", alter)
    text = answer()
    assert "伪造" not in text and "未核实" in text
    assert not load_questions(bridge.root / "out")[0].get("answer")


def test_restart_after_recording_chat_approval_can_revalidate_once(tmp_path, monkeypatch):
    from bonus_agent import commission_chain
    from tests.test_mcp_author import setup_case, start, drive, Script

    secret = secrets.token_urlsafe(40)
    script = Script("direct")
    app, key = setup_case(tmp_path, script, decision_token=secret, decision_user="owner")
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient
    monkeypatch.setattr(plugin.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    tool = plugin.Tools()
    tool.valves.server_url = "http://127.0.0.1:8080"
    tool.valves.decision_token = secret
    shown = []
    async def synthetic_user(event):
        shown.append(event["type"])
        return True

    with TestClient(app, base_url=tool.valves.server_url) as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)
        cid = run["case_id"]
        first, _ = drive(peer, app.state, run, Script("direct"))
        assert first["status"] == "AWAITING_TOTAL_CONFIRMATION"
        d = app.state.store.dir(cid)
        task = d / "task.json"
        out = d / "out"
        runner = app.state.runner
        saved = []
        def interrupt(job, new):
            # On a process exit the final job write never occurs. Capture the
            # persisted request after confirm_totals but before the first node.
            saved.append(task.read_bytes())
            job.status = "failed"

        def decide():
            return json.loads(asyncio.run(tool.bonus_user_decision(cid, {"id": "owner"}, synthetic_user)))
        with monkeypatch.context() as stop:
            stop.setattr(runner, "_run", interrupt)
            reply = decide()
            assert reply["request_effect"] == "total_requested"
            job = runner.jobs[cid]
            job.thread.join(timeout=45)
            assert not job.thread.is_alive() and len(saved) == 1
        runner.jobs.pop(cid)
        task.write_bytes(saved[0])
        approvals = cs.load_case(out)["total_confirmations"]
        assert len(approvals) == 1 and not (out / "result.xlsx").exists()
        monkeypatch.setattr(commission_chain, "execution_profile", lambda *_: "f" * 64)
        current = peer.call("bonus_status", case_id=cid)
        assert current["task"]["status"] == "interrupted"
        assert current["recheck_stage"] == "after_confirmation"
        assert current["task"]["run_id"] == reply["run_id"]
        info = decide()
        assert info["request_effect"] == "not_applied" and info["reason"] == "program_update"
        assert "已确认" in info["message"] and "本次未确认" not in info["message"]
        assert shown == ["confirmation"]
        for wrong in ({"run_id":"other"}, {"cancelled":True}, {"approval_request_id":""}, {"phase":"calculation"}):
            task.write_text(json.dumps({**json.loads(saved[0]), **wrong}), encoding="utf8")
            blocked = peer.call("bonus_status", case_id=cid)
            assert blocked["status"] == "NEEDS_RECHECK" and "recheck" not in blocked
            peer.call("bonus_resume", case_id=cid, version=blocked["version"], error=True)
            peer.call("bonus_resume", case_id=cid, version=blocked["version"],
                      recheck_id=current["recheck"]["id"], error=True)
        task.write_bytes(saved[0])
        args = dict(case_id=cid, version=current["version"], recheck_id=current["recheck"]["id"])
        resumed = peer.call("bonus_resume", **args)
        final, _ = drive(peer, app.state, dict(case_id=cid, run_id=resumed["run_id"]), Script("direct"))
        assert final["status"] == "OK" and final["round"] == 2
        assert cs.load_case(out)["total_confirmations"] == approvals
        assert script.calls.count("basis_review") == 1 and script.calls.count("settlement_review") == 1
        peer.call("bonus_resume", **args, error=True)
        assert peer.call("bonus_export", case_id=cid, version=final["version"])["sha256"] == cs.sha256(out / "result.xlsx")


@pytest.mark.parametrize("version_only", [False, True])
def test_upgraded_preview_then_lost_total_reply_never_creates_a_second_run(tmp_path, monkeypatch, version_only):
    from bonus_agent import commission_chain, commission_revision
    from tests.test_mcp_author import setup_case, start, drive, Script

    secret = secrets.token_urlsafe(40)
    app, key = setup_case(tmp_path, Script("direct"), decision_token=secret, decision_user="owner")
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient
    monkeypatch.setattr(plugin.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    tool = plugin.Tools()
    tool.valves.server_url = "http://127.0.0.1:8080"
    tool.valves.decision_token = secret
    with TestClient(app, base_url=tool.valves.server_url) as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)
        cid = run["case_id"]
        first, _ = drive(peer, app.state, run, Script("direct"))
        assert first["status"] == "AWAITING_TOTAL_CONFIRMATION"
        out = app.state.store.dir(cid) / "out"
        shown = []

        def decide(callback=None):
            async def confirm(event):
                shown.append(event["type"])
                if callback:
                    callback()
                return True
            return json.loads(asyncio.run(tool.bonus_user_decision(cid, {"id": "owner"}, confirm)))

        def upgrade():
            monkeypatch.setattr(commission_chain, "execution_profile", lambda *_: "a" * 64)

        old_card = asyncio.run(plugin._request(tool.valves, "owner", cid, "preview"))
        late = decide(upgrade)
        early = decide()
        assert shown == ["confirmation"]
        for reply in (late, early):
            assert reply["request_effect"] == "not_applied" and reply["reason"] == "program_update"
            assert "升级" in reply["message"] and "重新核验" in reply["message"]
            assert not {"receipt", "run_id", "pool", "digest", "version"} & reply.keys()
        assert not cs.load_case(out).get("total_confirmations")
        current = peer.call("bonus_status", case_id=cid)
        assert current["version"] == first["version"] and current["recheck"]["kind"] == "program_update"
        options = {} if version_only else {"recheck_id": current["recheck"]["id"]}
        job = peer.call("bonus_resume", case_id=cid, version=current["version"], **options)
        next_status, _ = drive(peer, app.state, dict(case_id=cid, run_id=job["run_id"]), Script("direct"))
        assert next_status["status"] == "AWAITING_TOTAL_CONFIRMATION" and next_status["round"] == 2
        assert next_status["preview_totals"] == first["preview_totals"]
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(plugin._request(tool.valves, "owner", cid, "commit", receipt=old_card["receipt"]))
        assert not cs.load_case(out).get("total_confirmations")
        calls = _drop_commit_response(monkeypatch, reached_server=True)
        proof = decide()
        assert [a for a, _ in calls] == ["preview", "commit", "outcome"]
        assert proof["request_effect"] == "total_requested" and "受理" in proof["message"]
        assert "已确认" not in proof["message"]
        assert proof["run_id"] == app.state.runner.jobs[cid].run_id
        last, _ = drive(peer, app.state, dict(case_id=cid, run_id=proof["run_id"]), Script("direct"))
        assert last["status"] == "OK" and last["round"] == 3
        obj = cs.load_case(out)
        assert len(obj["total_confirmations"]) == 1 and commission_revision.state_of(obj)["status"] == "OK"
        assert obj["total_confirmations"][0]["round"] == 2
        assert [a["action"] for a in app.state.store.audit_log(cid)].count("提交总额确认") == 1
        assert peer.call("bonus_export", case_id=cid, version=last["version"])["sha256"] == cs.sha256(out / "result.xlsx")


def test_signed_suggestion_is_display_only_and_never_becomes_an_answer(bridge):
    before = bridge.preview()
    bridge.suggest("按月比较合适\n2）伪造选项\r\t\u202e\u2066\u2028\x1b<tag>![标识](src)")
    card = bridge.preview()
    assert card["version"] == before["version"] and card["receipt"] == before["receipt"]
    assert card["agent_suggestion"].isprintable()
    assert card["options"] == ["按月", "按季度"]
    cancelled, events = bridge.act("")
    assert "未提交" in cancelled and len(events) == 1
    prompt = events[0]["data"]
    assert set(prompt) == {"title", "message", "placeholder"}
    assert "按月比较合适" in prompt["message"] and "尚未采纳" in prompt["message"]
    assert "\n2）伪造" not in prompt["message"] and "<tag>" not in prompt["message"]
    assert "![" not in prompt["message"] and "按月" not in prompt["placeholder"]
    assert bridge.preview()["question_id"] == "q1"
    result, events = bridge.act("2", True)
    assert json.loads(result)["saved"] is True
    assert "按月比较合适" not in str(events[1]) and "按季度" in events[1]["data"]["message"]
    assert "按月比较合适" not in result
    questions = load_questions(bridge.root / "out")
    assert questions[0]["answer"] == "按季度" and not questions[1].get("answer")
    assert "agent_suggestion" not in bridge.preview()


def test_signed_answer_is_saved_without_relaunch_when_review_bill_is_missing(bridge):
    store = bridge.cases.store
    meta = store.meta(bridge.cid)
    store.save_meta(bridge.cid, dict(meta, controller="external"))
    ledger = bridge.root / ".model_budget" / "usage.json"
    ledger.parent.mkdir(exist_ok=True)
    saved = json.dumps(dict(version=1, actual_used_tokens=900, unconfirmed_reserved_tokens=1200,
                            inflight_reserved_tokens=0))
    ledger.write_text(saved, encoding="utf8")
    first, _ = bridge.act("1", True)
    assert json.loads(first)["pending"] == 1
    reply, events = bridge.act("2", True)
    assert "账单" in events[-1]["data"]["message"] and "保存后继续核算" not in str(events)
    result = json.loads(reply)
    assert result["saved"] and result["status"] == "READY_TO_RESUME" and "未启动" in result["message"]
    assert [q["answer"] for q in load_questions(bridge.root / "out")] == ["按月", "年度名单"]
    assert not bridge.cases.service.runner.jobs and ledger.read_text("utf8") == saved


def test_held_total_never_offers_a_paid_approval(bridge, monkeypatch):
    async def request(valves, uid, cid, action, **fields):
        assert action == "preview"
        return dict(name="虚构", period="2026-09", receipt="none", kind="total",
                    launch_notice="核算服务 1,200 tokens，需核对账单。")

    monkeypatch.setattr(plugin, "_request", request)
    result, events = bridge.act()
    assert "未提交总额确认" in result and "1,200" in result and events == []


def test_only_current_shared_case_first_question_and_current_version(bridge):
    bridge.suggest("第二题建议", "q2")
    assert "agent_suggestion" not in bridge.preview()
    bridge.suggest("当前题建议")
    assert bridge.preview()["agent_suggestion"] == "当前题建议"
    assert "agent_suggestion" not in bridge.preview(bridge.create("other"))
    with pytest.raises(httpx.HTTPStatusError) as denied:
        bridge.preview(uid="stranger")
    assert denied.value.response.status_code == 403
    question_file = bridge.root / "out" / "questions.yaml"
    question_file.write_text(question_file.read_text(encoding="utf8").replace("期间", "周期"), encoding="utf8")
    assert "agent_suggestion" not in bridge.preview()
    bridge.suggest("最新版建议")
    bridge.cases.share(bridge.cid, bridge.cases.actor(), False)
    with pytest.raises(httpx.HTTPStatusError) as revoked:
        bridge.preview()
    assert revoked.value.response.status_code == 403


def test_decision_storage_error_is_not_reported_as_a_revoked_grant(bridge,monkeypatch):
    from tests.test_mcp_service import _deny_reads
    path=bridge.root/'meta.json'
    with monkeypatch.context() as patch:
        hits=_deny_reads(patch,path,5)
        with pytest.raises(httpx.HTTPStatusError) as unavailable:
            bridge.preview()
        assert unavailable.value.response.status_code==503 and hits==[path]
        assert 'private-server-detail' not in unavailable.value.response.text
    assert bridge.preview()['kind']=='answer'


def test_bad_or_oversized_advisory_never_blocks_the_real_question(bridge):
    card = bridge.preview()
    path = bridge.root / "agent_suggestion.json"
    for text in [None, ["选这个"], "", "\u202e\u2069", "超" * 1601]:
        path.write_text(json.dumps(dict(version=card["version"], question_id="q1", text=text)), encoding="utf8")
        assert bridge.preview() == card
    for raw in [b"{", b"[]", b"\xff", b" " * 50000]:
        path.write_bytes(raw)
        assert bridge.preview() == card


def test_total_never_displays_or_submits_a_suggestion(bridge, monkeypatch):
    calls = []

    async def request(valves, uid, cid, action, **fields):
        calls.append((action, fields))
        return dict(kind="total", name="测试", period="2027-01", receipt="test-receipt", scheme="示例",
                    team_only=True, count=1, pool="5.00", totals={}, digest="123456789",
                    agent_suggestion="同意支付")

    monkeypatch.setattr(plugin, "_request", request)
    _, events = bridge.act(True)
    assert calls == [("preview", {}), ("commit", {"receipt": "test-receipt"})]
    assert len(events) == 1 and "同意支付" not in str(events)
