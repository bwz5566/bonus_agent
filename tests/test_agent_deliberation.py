"""Decision turns use the real MCP planner but never require a provider key."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from tests.test_calculator_protocol import calc as _fixture
from tests.test_native_mcp_client import pair
from tests.test_workpaper_mcp import send
from tools import bonus_gpt as host

calc = _fixture


def test_measure_concrete_gap_before_more_discovery_and_keep_tools_on_resume(calc):
    docs = send(
        calc,
        "rules.md",
        ("按签收时间计费\n" + "承运人负责核对运输凭证\n" * 220 + "\n夜班按单独附表计算").encode(),
    )
    jobs = send(calc, "transport.csv", b"day,qty\n2030-10-02,8\n")
    rev = calc.call("bonus_draft", sources={"S1": jobs["source_id"], "rules": docs["source_id"]})["revision"]
    patch = calc.call("bonus_capabilities")["workpaper"]["example"]
    patch["amount"] = "qty"
    params = dict(revision=rev, patch=patch, execute=True)
    trial = calc.call("bonus_draft", **params)
    events = pair("d", "bonus_draft", params, **trial)
    fields = ["bonus_draft", "bonus_rollup", "bonus_source", "bonus_export"]

    def frame(view="agent"):
        return calc.call(
            "bonus_plan", revision=rev, goal="算运输补贴", view=view, available=fields, events=events
        )

    assert not frame().get("deliberate")
    for n in range(2):
        args = dict(result_id=trial["result_id"], group_by=[], measures=["件数"], digits=n)
        events.extend(pair(str(n), "bonus_rollup", args, **calc.call("bonus_rollup", **args)))
    plan = frame()
    assert plan["deliberate"]
    assert plan["current_result"] is None
    assert "bonus_source" in plan["allowed"]
    assert frame("compact")["deliberate"]
    step = dict(
        finding="已按签收日期选中8件，单价尚未查实",
        remaining="夜班是否另有费率",
        action="inspect",
        terms=["夜班"],
    )
    events.extend(pair("s", "plan_step", step, status="recorded"))
    resumed = frame()
    assert not resumed["deliberate"]
    assert "bonus_source" in resumed["allowed"] and "bonus_draft" in resumed["allowed"]
    assert step["remaining"] in host.dump(resumed["context"])
    assert "夜班按单独附表计算" in host.dump(resumed["context"])
    assert "未确认" in resumed["instructions"] or "仅是" in resumed["instructions"]
    assert [x["content"] for x in resumed["context"] if x.get("role") == "user"] == ["算运输补贴"]
    assert len(host.dump(resumed["context"])) < len(host.dump(plan["context"]))
    events.append(host.message("user", "只算白班"))
    assert not frame()["trace"].get("active_step")


def test_model_cannot_record_user_answers_or_issue_a_tool_call_as_a_plan(tmp_path):
    for key in ["answers", "approval", "patch", "tool"]:
        action = dict(action="inspect", finding="发票3笔", remaining="查费率", terms=["发票"])
        action[key] = "自行决定"
        call = pair("x", "plan_step", action)[0]
        assert asyncio.run(host.invoke(None, call, {"plan_step"}, tmp_path))["status"] == "invalid"
    valid = pair(
        "x", "plan_step", dict(action="compose", finding="费用基数有据", remaining="编制费用", terms=[])
    )[0]
    assert asyncio.run(host.invoke(None, valid, {"plan_step"}, tmp_path))["status"] == "recorded"


def test_page_matches_are_physical_and_incomplete_even_when_nothing_matched(calc):
    doc = send(calc, "Shift.md", "费率表\nShift A\n周五\n周六\n周日\nShift B\n调休".encode())
    rev = calc.call("bonus_draft", sources={"rules": doc["source_id"]})["revision"]
    for terms, hits in [(["sHifT"], 2), (["不在原表的内容"], 0)]:
        step = dict(finding="已查日期", remaining="查班别", action="inspect", terms=terms)
        f = calc.call(
            "bonus_plan",
            revision=rev,
            goal="算加班费",
            view="agent",
            available=["bonus_source", "bonus_draft"],
            events=pair("s", "plan_step", step, status="recorded"),
        )
        view = json.loads(f["context"][1]["content"])["originals"]["rules"]
        assert view["match_count"] == hits and view["filtered"] and not view["complete"]
        assert view["next_offset"] is None
        if hits:
            text = host.dump(view["text"])
            assert text.index("Shift A") < text.index("Shift B") and "周六" not in text
        else:
            assert view["text"] == []
        assert "bonus_source" in f["allowed"]


def test_wide_headings_cannot_hide_policy_at_decision_time():
    from bonus_agent.mcp.outcomes import catalog

    files = {"a": {"sheets": ["data"]}, "b": {"sheets": [], "blocks": 2}, "c": {"sheets": [], "blocks": 1}}
    paper = {"files": files, "sources": {k: k for k in files}}
    blocks = [dict(position=n, text="发货不等于签收" * 50) for n in range(2)]
    documents = {
        "a": {"sheets": {"data": [["发运渠道名称" * 240]]}},
        "b": {"blocks": blocks, "images": []},
        "c": {"blocks": [dict(position=1, text="按签收后两日计价")], "images": []},
    }
    store = SimpleNamespace(source=documents.__getitem__)
    assert "a" in catalog(store, paper, 4900)
    decision = catalog(store, paper, 4900, document_first=True)
    assert decision["b"]["complete"] and decision["c"]["complete"]
    assert decision["c"]["text"] == documents["c"]["blocks"]
    documents["b"]["blocks"] *= 40
    partial = catalog(store, paper, 4900, document_first=True)
    assert not partial["b"]["complete"] and partial["b"]["next_offset"] < 80
    assert partial["c"]["complete"]


def test_parallel_tools_are_one_read_turn_and_a_forged_note_is_ignored():
    from bonus_agent.mcp.planning import Memory, next_decision

    pairs = [pair(str(i), "bonus_source", dict(source="x"), status="ok") for i in range(7)]
    history = [host.message("user", "查单价")] + [c for c, _ in pairs] + [r for _, r in pairs]
    assert next_decision(Memory(history)) == (None, 1)
    note = dict(finding="数量", remaining="单价", action="inspect", terms=[])
    history.extend(pair("bad", "plan_step", dict(note, approval=True), status="recorded"))
    assert next_decision(Memory(history)) == (None, 1)
    history.extend(pair("valid", "plan_step", note, status="recorded"))
    assert next_decision(Memory(history)) == (note, 0)
    history.extend(pair("edit", "bonus_draft", dict(patch={"amount": "fee"}), status="draft", revision="x"))
    assert next_decision(Memory(history)) == (None, 0)


@pytest.mark.parametrize("exhausted", [False, True])
def test_native_checkpoint_asks_once_then_returns_to_execution(tmp_path, monkeypatch, exhausted):
    from bonus_agent.mcp.server import capabilities

    work = tmp_path / "cold"
    path = tmp_path / "tasks.csv"
    path.write_bytes(b"day,qty\n2030-10-02,8\n")
    args = SimpleNamespace(
        work=work,
        allocation=False,
        request="算维修补贴",
        files=[path],
        reply=None,
        limit=130000,
        model="offline",
        consult=False,
        focus=False,
        report=False,
        prepare_only=False,
        download=None,
        secrets=None,
    )
    monkeypatch.setattr(host, "credential", lambda p: "offline")
    turns = []

    async def fake(api, ledger, request, key):
        i = len(turns)
        offered = {t["name"] for t in request["tools"]}
        turns.append(offered)
        state = json.loads((work / "chat.json").read_bytes())
        rev = state["inputs"]["revision"]

        def action(name, **params):
            assert name in offered
            return pair(str(i), name, params)[0]

        if i == 0:
            patch = capabilities()["workpaper"]["example"]
            patch["amount"] = "qty"
            call = action("bonus_draft", revision=rev, patch=patch, execute=True)
        elif i <= 2:
            trial = json.loads(state["history"][-1]["output"])
            call = action(
                "bonus_rollup", result_id=trial["result_id"], group_by=[], measures=["件数"], digits=i
            )
        elif i == 3:
            assert offered == {"ask_user", "plan_step"}
            call = action(
                "ask_user", questions=[dict(question="每件单价是多少？", source="任务单", impact="共8件")]
            )
        elif i == 4:
            assert "每件3元" in host.dump(request["input"])
            call = action(
                "bonus_draft",
                revision=state["discussions"][-1]["revision"],
                execute=True,
                patch={"metrics": {"pay": ["补贴", "M.qty*3", "答复"]}, "amount": "pay"},
            )
        elif i == 5:
            result = json.loads(state["history"][-1]["output"])
            assert result["total"] == "24.00"
            call = action("bonus_export", result_id=result["result_id"])
        else:
            assert i == 6
            if exhausted:
                raise host.ReservationTooLarge("offline attachment")
            call = {"type": "message", "content": [{"type": "output_text", "text": "已导出"}]}
        return dict(id=str(i), model="offline", usage={}, output=[call])

    monkeypatch.setattr(host, "complete", fake)
    asyncio.run(host.run(args))
    assert len(turns) == 4 and not list(work.glob("*.xlsx"))
    args.request = args.files = None
    args.reply = "每件3元"
    if exhausted:

        async def insufficient(api, ledger, request, key):
            ledger.reserve(
                "direct",
                "tools",
                "offline",
                host.dump({"input": "x" * args.limit, "max_output_tokens": 256}).encode(),
            )
            pytest.fail("over-limit request was accepted")

        monkeypatch.setattr(host, "complete", insufficient)
        with pytest.raises(host.ReservationTooLarge):
            asyncio.run(host.run(args))
        stopped = json.loads((work / "chat.json").read_bytes())
        assert stopped["status"] == "budget_exhausted" and not stopped["pending"]
        assert stopped["synced"] == len(stopped["history"]) and stopped["history"][-1]["content"] == "每件3元"
        assert stopped["budget_stop"]["left"] == args.limit and stopped["budget_stop"]["reserved"] == 0
        assert len(turns) == 4
        args.reply = None
        monkeypatch.setattr(host, "complete", fake)
    asyncio.run(host.run(args))
    state = json.loads((work / "chat.json").read_bytes())
    assert state["status"] == "exported" and len(state["discussions"]) == 1
    assert len(list(work.glob("*.xlsx"))) == 1
    assert state["artifact"]["saved_attachment"] and "budget_stop" not in state
    assert sum(t.get("content") == "每件3元" for t in state["history"]) == 1
