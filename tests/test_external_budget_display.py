"""Server usage is not a combined billing balance for an externally authored case."""
import json
from types import SimpleNamespace

import pytest

from bonus_agent.web import Job, display_chat_text, progress_snapshot, round_text, usage_text


USAGE = {
    "calls": 2,
    "prompt_tokens": 85,
    "completion_tokens": 15,
    "budget": {
        "scope": "case",
        "actual_used_tokens": 2400,
        "unconfirmed_reserved_tokens": 13,
        "remaining_tokens": 7587,
    },
}


@pytest.mark.parametrize("controller", ["external", "internal"])
def test_status_and_web_history_share_the_correct_budget_scope(tmp_path, controller):
    pytest.importorskip("mcp.server.mcpserver")
    from fastapi.testclient import TestClient
    from tests.test_mcp_author import Script, setup_case
    from tests.test_mcp_service import PW, Peer

    app, key = setup_case(tmp_path, Script("direct"), max_tokens=10000)
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        created = peer.call(
            "bonus_create_case", name="预算范围", controller=controller, scenario="other_bonus",
            period="2027-01", award_target="测试奖", request_id="test",
        )
        cid = created["case_id"]
        store = app.state.store
        ledger = store.dir(cid) / ".model_budget" / "usage.json"
        ledger.parent.mkdir(exist_ok=True)
        numbers = dict(actual_used_tokens=2400, unconfirmed_reserved_tokens=13, inflight_reserved_tokens=0)
        raw = json.dumps(dict(version=1, **numbers))
        ledger.write_text(raw, encoding="utf8")
        old = "第 1 轮已出结果，请核对。" + usage_text(USAGE)
        store.chat_add(cid, "agent", "智能体", old)
        status = peer.call("bonus_status", case_id=cid)
        assert status["version"] == created["version"]
        budget = status["budget"]
        expected = dict(limit=10000, remaining=7587, **numbers)
        assert {k: budget[k] for k in expected} == expected
        http.post("/login", data={"username": "ops", "password": PW}, follow_redirects=False)
        page = http.get(f"/cases/{cid}").text
        if controller == "external":
            assert budget["scope"] == "server_only"
            assert budget["includes_external_author"] is False and budget["includes_chat"] is False
            assert "不含外部编制和聊天" in budget["note"] and budget["note"] in page
            assert "核算服务累计已报告用量 2,400 tokens" in page and "核算服务剩余额度 7,587 tokens" in page
            assert "案卷累计已报告用量" not in page
        else:
            assert budget == expected
            assert "案卷累计已报告用量 2,400 tokens" in page and "剩余额度 7,587 tokens" in page
            assert "不含外部编制和聊天" not in page
        assert store.chat(cid)[-1]["text"] == old
        assert ledger.read_text(encoding="utf8") == raw


def test_external_round_note_and_legacy_failure_keep_numbers_without_rewriting_user_text():
    ar = SimpleNamespace(round=2, status="OK", ws=None, error="", usage=USAGE)
    old = round_text(ar)
    current = round_text(ar, external=True)
    assert display_chat_text({"role": "agent", "text": old}, [], external=True) == current
    assert display_chat_text({"role": "agent", "text": current}, [], external=True) == current
    assert display_chat_text({"role": "user", "text": old}, [], external=True) == old
    assert display_chat_text({"role": "agent", "text": old}, []) == old
    failure = {"role": "agent", "text": "第 2 轮没做完。旧说明" + usage_text(USAGE)}
    rounds = [{"n": 2, "error": "测试错误", "usage": USAGE}]
    shown = display_chat_text(failure, rounds, external=True)
    for text in (shown, current):
        assert "13 tokens 用量待确认" in text
        assert "核算服务剩余额度 7,587 tokens" in text
        assert text.count("不含外部编制和聊天") == 1
        assert "案卷累计已报告用量" not in text


def test_live_progress_labels_only_external_server_usage():
    job = Job("a" * 12, "editor", tokens=1500)
    user = {"roles": []}
    assert "核算服务" not in progress_snapshot(job, user)["fields"]["tokens"]
    job.external = SimpleNamespace(wait_status=lambda: None)
    text = progress_snapshot(job, user)["fields"]["tokens"]
    assert "核算服务" in text and "1,500" in text and "不含外部编制和聊天" in text
