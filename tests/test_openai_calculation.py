import asyncio
import json

import httpx
import pytest

from bonus_agent.calculation_openai import OpenAISession
from bonus_agent.calculation_session import Meter, SessionStop, ReplyFormatError


@pytest.fixture
def ai(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = {"providers": {"openai": {"api_key": "fake"}}}
    return OpenAISession(Meter(tmp_path / "fees.sqlite", 100000), "local", config)


def test_routes_and_usage(ai, monkeypatch):
    bodies = []

    async def post(self, url, *, headers, content):
        assert url == "https://api.openai.com/v1/responses"
        bodies.append(json.loads(content))
        return httpx.Response(200, json=dict(
            id="resp", status="completed", usage={"input_tokens": 40, "output_tokens": 10, "total_tokens": 50},
            output=[{"type": "reasoning"}, {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": '{"supported":true,"proof":"x","objections":[]}'}]}]
        ))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for review in [False, True]:
        assert asyncio.run(ai.request_once("project_contract", "review", {}, review=review))["supported"]
    assert [b["model"] for b in bodies] == ["gpt-6.2-sol", "gpt-6.3-astra"]
    assert all(b["store"] is False and b["text"]["format"]["strict"] for b in bodies)
    assert ai.meter.summary() == dict(calls=2, used=100, reserved=0)


@pytest.mark.parametrize("kind", ["no_usage", "length", "refusal", "duplicate"])
def test_no_silent_approval(ai, monkeypatch, kind):
    async def post(self, *args, **kwargs):
        return httpx.Response(200, json=dict(
            id="resp", status="incomplete" if kind == "length" else "completed",
            incomplete_details={"reason":"max_output_tokens"} if kind=="length" else None,
            usage=None if kind == "no_usage" else {"input_tokens": 20, "output_tokens": 5},
            output=[{"type":"message","role":"assistant","content":[
                {"type":"refusal" if kind == "refusal" else "output_text",
                 "text": '{"ok":false,"ok":true}' if kind == "duplicate" else '{"ok":true}'}]}]))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(ReplyFormatError if kind in {"length","duplicate"} else SessionStop):
        asyncio.run(ai.request_once("any", "check", {}))
    assert ai.meter.summary()["calls"] == 1
    assert bool(ai.meter.summary()["reserved"]) == (kind == "no_usage")


def test_host_locked(ai):
    with pytest.raises(SessionStop):
        OpenAISession(ai.meter, "other", {"providers":{"openai":{
            "api_key":"fake","base_url":"https://example.org"}}})


def test_conflicting_completion_status_rejected():
    from bonus_agent.calculation_openai import extract
    with pytest.raises(SessionStop, match="未完成"):
        extract(dict(status="completed",incomplete_details={"reason":"max_output_tokens"},
                     output=[dict(type="message",role="assistant",phase="final_answer",
                                  content=[{"type":"output_text","text":'{"ok":true}'}])]))
