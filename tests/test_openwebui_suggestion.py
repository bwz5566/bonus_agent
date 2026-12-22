"""Signed Open WebUI interactions with synthetic cases and no external calls."""

import asyncio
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
        mcp_user="ops", mcp_token=key, decision_token=secret, decision_user="owner",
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

        yield SimpleNamespace(cid=cid, root=store.dir(cid), cases=app.state.agent_cases,
                              preview=preview, suggest=suggest, create=create, act=act)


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
