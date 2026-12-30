"""Decision cadence and transport recovery, using unrelated freight and shift records."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from bonus_agent.mcp.planning import make_frame
from bonus_agent.mcp.tool_memory import Memory
from bonus_agent.mcp.workpaper import inspect_source, workpaper
from tests.test_mcp_evidence_recovery import build
from tools import bonus_gpt as host


def pair(cid, tool, args, **response):
    return [
        dict(type="function_call", call_id=cid, name=tool, arguments=host.dump(args)),
        dict(type="function_call_output", call_id=cid, output=host.dump(response)),
    ]


def page(rev, start, limit=1):
    return dict(revision=rev, source="B", view="rows", offset=start, limit=limit)


def child(store, args):
    return inspect_source(
        store, args["revision"], "B", None, "rows", None, None, args["offset"], args["limit"]
    )


def test_different_pages_do_not_postpone_a_small_edit_or_question(tmp_path):
    store, rev, patch, _ = build(tmp_path, "North,4\nS,5\nW,6\nE,2")
    state = dict(origin=rev, revision=rev, questions={})
    log = [host.message("user", "核算夜班补贴")]
    available = ["bonus_source", "bonus_draft", "bonus_capabilities", "bonus_inspect"]

    def frame():
        return asyncio.run(make_frame(store, state, log, "agent", "default", available))

    assert frame()["trace"]["task"] == "bind"
    for i in range(4):
        args = page(rev, i)
        log.extend(pair(str(i), "bonus_source", args, **child(store, args)))
    focus = frame()
    assert focus["trace"]["focus"] == "commit"
    assert {"bonus_draft", "ask_user", "plan_step"} <= set(focus["allowed"])
    assert "bonus_source" not in focus["allowed"] and not focus["current_result"]
    # Still missing actual evidence. A directed lookup, not a guessed price.
    log.extend(
        pair(
            "p",
            "plan_step",
            dict(action="inspect", finding="表中有四地", remaining="查指定地区", terms=["N"]),
            status="recorded",
        )
    )
    assert "bonus_source" in frame()["allowed"]
    edit = {k: patch[k] for k in ("tables", "primary", "keys", "period")}
    new = workpaper(store, rev, None, edit, False, None)
    log.extend(pair("w", "bonus_draft", dict(revision=rev, patch=edit), **new))
    state["revision"] = new["revision"]
    assert frame()["trace"]["task"] == "compose"
    assert not frame()["export_candidate"]
    assert "example" in str(frame()["context"])


def test_covered_ranges_never_reuse_other_filters_or_revisions(tmp_path):
    store, rev, _, _ = build(tmp_path, "North,4\nY,5\nZ,6")
    args = page(rev, 0, 3)
    log = [host.message("user", "hours"), *pair("a", "bonus_source", args, **child(store, args))]
    mem = Memory(log)
    wanted = page(rev, 1, 2)
    assert mem.covered_page(wanted) == child(store, wanted)
    for delta in (
        dict(terms=["X"]),
        dict(view="profile"),
        dict(columns=[1]),
        dict(sheet="other"),
        dict(source="A"),
        dict(revision="other"),
        dict(offset=2),
        dict(limit=101),
        dict(offset=False),
    ):
        assert mem.covered_page({**wanted, **delta}) is None
    bad = Memory([log[0], *pair("b", "bonus_source", args, status="invalid", **child(store, args))])
    assert bad.covered_page(wanted) is None


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("max_output_tokens", 2),
        ("content_filter", 1),
        ("unknown", 1),
        ("twice", 2),
        ("missing_usage", 1),
        ("inferred", 2),
    ],
)
def test_incomplete_reply_discards_partial_call_and_is_metered(tmp_path, monkeypatch, reason, expected):
    args = SimpleNamespace(
        model="deepseek-flash", limit=180000, work=tmp_path, report=False, consult=False, focus=False
    )
    meter = host.Meter(tmp_path / "usage.sqlite", args.limit)
    state = dict(pending=False)
    count = []

    async def frame(*a):
        return dict(
            current_result=None,
            trace=dict(mode="normal", view="compact", task="compose"),
            instructions="scope",
            allowed=["bonus_draft"],
            helpers=[],
            context=[host.message("user", "freight")],
            next_view=None,
        )

    def respond(req):
        data = json.loads(req.content)
        count.append(data)
        if len(count) > 1 and reason != "twice":
            return httpx.Response(
                200,
                json=dict(
                    id="second",
                    status="completed",
                    usage=dict(input_tokens=20, output_tokens=4, total_tokens=24),
                    output=[],
                ),
            )
        stop = "max_output_tokens" if reason in ("twice", "missing_usage") else reason
        limit = data["max_output_tokens"]
        return httpx.Response(
            200,
            json=dict(
                id=str(len(count)),
                status="incomplete",
                incomplete_details={} if reason == "inferred" else {"reason": stop},
                output=[dict(type="function_call", name="bonus_draft", arguments="NEVER_REPLAY")],
                usage={}
                if reason == "missing_usage"
                else dict(input_tokens=100, output_tokens=limit, total_tokens=limit + 100),
            ),
        )

    monkeypatch.setattr(host, "sync_plan", frame)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
            return await host.request_from_plan(
                api, meter, "fake", None, state, [dict(name="bonus_draft")], args
            )

    if reason in ("max_output_tokens", "inferred"):
        result = asyncio.run(run())
        assert result[0]["id"] == "second"
        assert count[1]["instructions"] != count[0]["instructions"] and count[1]["input"] == count[0]["input"]
        assert meter.summary()["used"] == count[0]["max_output_tokens"] + 124
    else:
        with pytest.raises(host.SessionStop):
            asyncio.run(run())
    assert len(count) == expected and meter.summary()["calls"] == expected
    assert "NEVER_REPLAY" not in str(count) + str(state)
    if reason != "missing_usage":
        assert state["interruptions"][0]["output_tokens"] == count[0]["max_output_tokens"]
        assert len(state["interruptions"]) == (2 if reason == "twice" else 1)
        if reason == "twice":
            with pytest.raises(host.SessionStop):
                asyncio.run(run())
            assert len(count) == 2
        assert json.loads((tmp_path / "chat.json").read_bytes())["interruptions"] == state["interruptions"]
