"""Simulated host events. The live MCP socket has separate integration tests."""

import asyncio
import base64
import hashlib
import json

import httpx
import pytest

from tools import bonus_gpt as host
from bonus_agent.mcp import planning


class Reader:
    async def call(self, name, **args):
        assert name == "bonus_draft"
        assert args["revision"] == "new"
        return dict(
            revision="new",
            files={},
            metric_labels={"x": "总金额"},
            draft={"sources": {"S": "ref"}, "metrics": {"x": ["总金额", "3", "工单"]}},
        )


def pair(cid, name, args, **response):
    return [
        dict(type="function_call", call_id=cid, name=name, arguments=host.dump(args)),
        dict(type="function_call_output", call_id=cid, output=host.dump(response)),
    ]


def events():
    return (
        [host.message("user", "算本季")]
        + pair("1", "bonus_draft", {"execute": True}, result_id="right", revision="new", status="calculated")
        + pair(
            "2",
            "bonus_draft",
            {"revision": "old", "show": ["sources"]},
            status="draft",
            revision="old",
            extra="a" * 33000,
        )
    )


def test_reading_history_cannot_move_latest_edit():
    history = events() + [host.message("assistant", "怎么算"), host.message("user", "每单")]
    for focus in (True, False):
        compressed = asyncio.run(planning.messages(Reader(), history, checkpoint=focus))
        assert "每单" in host.dump(compressed)
        assert "new" in host.dump(compressed) and "old" not in host.dump(compressed)
    assert len(host.dump(history)) > 33000


def test_delivery_cannot_fall_back_to_older_success():
    out = asyncio.run(planning.report_messages(Reader(), events()))
    assert json.loads(out[-1]["content"])["metric_labels"] == {"x": "总金额"}
    for update in (
        [host.message("user", "新规则")],
        pair("3", "bonus_draft", {"patch": {"amount": "other"}}, status="invalid"),
    ):
        with pytest.raises(host.SessionStop):
            asyncio.run(planning.report_messages(Reader(), events() + update))


def test_exact_receipt_and_unknown_stop(tmp_path):
    meter = host.Meter(tmp_path / "usage.sqlite", 40000)
    request = {"model": "sample", "max_output_tokens": 300}

    async def step(usage):
        data = dict(status="completed", id="rsp", usage=usage)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data))
        ) as api:
            return await host.complete(api, meter, request, "fake")

    asyncio.run(step(dict(input_tokens=42, output_tokens=3, total_tokens=45)))
    assert meter.summary() == dict(calls=1, used=45, reserved=0)
    with pytest.raises(host.SessionStop):
        asyncio.run(step({}))
    with pytest.raises(host.SessionStop):
        asyncio.run(step({}))
    assert meter.summary()["calls"] == 2 and meter.summary()["reserved"] > 0


@pytest.mark.parametrize(
    "model,provider,domain",
    [
        ("deepseek-flash", "deepseek", "api.deepseek.com"),
        ("deepseek-v4-pro", "deepseek", "api.deepseek.com"),
        ("gpt-6.2-sol", "openai", "api.openai.com"),
    ],
)
def test_native_provider_routing_and_usage(tmp_path, model, provider, domain):
    file = tmp_path / "config.yaml"
    file.write_text("providers:\n  openai: {api_key: openai_demo}\n  deepseek: {api_key: deepseek_demo}\n")
    meter = host.Meter(tmp_path / "usage.sqlite", 10000)

    def respond(req):
        assert str(req.url) == f"https://{domain}/v1/responses"
        assert req.headers["Authorization"] == "Bearer " + provider + "_demo"
        assert json.loads(req.content)["model"] == model
        return httpx.Response(
            200,
            json=dict(
                id="r1",
                status="completed",
                usage=dict(input_tokens=9, output_tokens=2, total_tokens=11),
                output=[dict(type="function_call", name="bonus_source")],
            ),
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
            return await host.complete(
                api,
                meter,
                dict(model=model, max_output_tokens=100),
                host.credential(file, host.provider_for(model)),
            )

    assert asyncio.run(run())["output"][0]["name"] == "bonus_source"
    assert meter.summary() == dict(calls=1, used=11, reserved=0)


def test_deepseek_reconstructed_observations_are_not_assistant_turns():
    observations = [
        host.message("assistant", "catalog"),
        *pair("f", "bonus_source", {"source": "S1"}, items=["sample"]),
        host.message("assistant", "Which period?"),
    ]
    goal = host.message("user", "fees")
    answer = host.message("user", "October only")
    guide = host.message("developer", "look up the previous item")
    context = [goal, *observations, answer, guide, host.message("assistant", "receipt")]
    wire = host.deepseek_input(context)
    assert wire[0] == goal and wire[2:4] == [answer, guide]
    assert json.loads(wire[1]["content"].split("\n", 1)[1])["context"] == observations
    assert all(m["role"] in ("user", "developer") and m["type"] == "message" for m in wire)
    assert context[1:-3] == observations
    assert host.deepseek_input([goal]) == [goal]


def test_native_provider_never_falls_back_to_other_key(tmp_path):
    file = tmp_path / "config.yaml"
    file.write_text("providers:\n  openai: {api_key: openai_demo}\n")
    with pytest.raises(host.SessionStop):
        host.credential(file, "deepseek")
    file.write_text("providers:\n  deepseek: {api_key: demo, base_url: 'https://example.com/v1'}\n")
    with pytest.raises(host.SessionStop):
        host.credential(file, "deepseek")
    with pytest.raises(host.SessionStop):
        host.provider_for("deepseek-unknown")


def test_download_parts_and_no_payroll_tool(tmp_path):
    schemas = [
        dict(name=n, description="", inputSchema={})
        for n in ("bonus_allocate", "bonus_import", "bonus_export")
    ]
    assert [v["name"] for v in host.toolset(schemas, False)] == ["bonus_export"]
    rid = "a" * 64
    meta = dict(result_id=rid, sha256=hashlib.sha256(b"AB").hexdigest(), bytes=2)

    class Client:
        async def call(self, name, result_id, offset):
            assert name == "bonus_export" and result_id == rid
            return dict(
                meta,
                content_base64=base64.b64encode(b"AB"[offset : offset + 1]),
                next_offset=1 if offset == 0 else None,
            )

    path = asyncio.run(host.download(Client(), meta, tmp_path))
    assert (tmp_path / path).read_bytes() == b"AB"
    with pytest.raises(host.SessionStop):
        asyncio.run(host.download(Client(), dict(meta, sha256="0" * 64), tmp_path))
