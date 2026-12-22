"""Execute the real model transport wrapper with a scripted provider, no network."""

import asyncio
import json
from threading import Event
from types import SimpleNamespace as Obj

import pytest

from bonus_agent.llm import LLM, LLMError, RunBudgetError
from bonus_agent.node_author import NodeAuthor

NODE = {
    "run_id": "case-run",
    "node_id": "pending",
    "node": "adaptive/rules/local",
    "requirements": "仅输出 units 或 questions。",
    "packet": {"current_node": "adaptive/rules/local", "input": {"units": {"R1": "取发货日"}}},
}


def make_author(monkeypatch, *outputs, reserve=None, settle=None, **options):
    llm = LLM("primary", "primary", "", "")
    calls, reservations, charges = [], [], []
    items = iter(outputs)

    def create(**kwargs):
        calls.append(kwargs)
        text = next(items)
        usage = Obj(prompt_tokens=34, completion_tokens=12, total_tokens=49)
        if text is None:
            usage, text = None, '{"units":[]}'
        reason = "length" if text == "LENGTH" else "stop"
        return Obj(usage=usage, choices=[Obj(message=Obj(content=text), finish_reason=reason)])

    client = Obj(chat=Obj(completions=Obj(create=create)), close=lambda: None)
    monkeypatch.setattr(llm, "_client", lambda think: client)
    author = NodeAuthor(
        llm, reserve=reserve or reservations.append, settle=settle or charges.append, **options
    )
    return author, calls, reservations, charges


async def no_read(**kwargs):
    pytest.fail("不应调用原件工具")


def test_read_then_submit_and_forget_other_nodes(monkeypatch):
    author, calls, reservations, charges = make_author(
        monkeypatch,
        '{"read_source":{"source":"T2","start":4,"limit":1}}',
        '{"units":[{"source":"T2","row":4}]}',
        '{"questions":[{"text":"选择何种单价？"}]}',
    )
    reads = []

    async def read(**kwargs):
        reads.append(kwargs)
        return {"source": "T2", "items": [{"row": 4, "values": ["来自实际证据的单价"]}]}

    result = asyncio.run(author(NODE, read))
    assert result == {"units": [{"source": "T2", "row": 4}]}
    assert len(reads) == 1 and reads[0]["source"] == "T2" and reads[0]["start"] == 4
    assert "来自实际证据的单价" in str(calls[1]["messages"])
    assert "case-run" not in str(calls[1]["messages"])
    assert "questions" in asyncio.run(author(NODE, no_read))
    assert "来自实际证据的单价" not in str(calls[2]["messages"])
    assert len(reservations) == 3 and all(n > c["max_tokens"] for n, c in zip(reservations, calls))
    assert charges == [49, 49, 49]


def test_no_external_actions_or_malformed_answers(monkeypatch):
    author, calls, reservations, charges = make_author(
        monkeypatch,
        '{"read_source":{"source":"S1","case_id":"other"}}',
        '{"bonus_user_decision":{"approve":true}}',
        '{"units":[]}',
    )
    assert asyncio.run(author(NODE, no_read)) == {"units": []}
    assert len(calls) == len(charges) == len(reservations) == 3


def test_only_complete_single_json_object(monkeypatch):
    author, calls, _, charges = make_author(
        monkeypatch,
        '{"units":1,"units":2}',
        '{} {"units":[]}',
        '{"units":[NaN]}',
    )
    with pytest.raises(LLMError):
        asyncio.run(author(NODE, no_read))
    assert len(calls) == len(charges) == 3


def test_length_cutoff_retries_with_larger_output_and_separate_reserve(monkeypatch):
    author, calls, reservations, charges = make_author(monkeypatch, "LENGTH", '{"units":[]}')
    assert asyncio.run(author(NODE, no_read)) == {"units": []}
    assert calls[1]["max_tokens"] > calls[0]["max_tokens"]
    assert len(reservations) == 2 and charges == [49, 49]


def test_read_limit_prevents_loop(monkeypatch):
    author, calls, _, _ = make_author(monkeypatch, *['{"read_source":{"source":"S1"}}'] * 5, max_reads=1)
    reads = []

    async def read(**kwargs):
        reads.append(kwargs)
        return {"items": []}

    with pytest.raises(LLMError):
        asyncio.run(author(NODE, read))
    assert len(reads) == 1 and len(calls) <= 4


def test_unknown_usage_stops_before_followup(monkeypatch):
    author, calls, reservations, charges = make_author(monkeypatch, None, '{"units":[]}')
    with pytest.raises(RunBudgetError):
        asyncio.run(author(NODE, no_read))
    assert len(calls) == len(reservations) == 1 and charges == [None]


def test_refused_reservation_stops_before_transport(monkeypatch):
    def refuse(count):
        raise RunBudgetError("超出预算")

    author, calls, _, charges = make_author(monkeypatch, reserve=refuse)
    with pytest.raises(RunBudgetError, match="超出预算"):
        asyncio.run(author(NODE, no_read))
    assert not calls and not charges


def test_limit_clamped_cannot_loop_on_same_length(monkeypatch):
    author, calls, _, _ = make_author(monkeypatch, "LENGTH", "LENGTH", "LENGTH")
    author.llm._max_output_tokens = 8192
    with pytest.raises(LLMError, match="finish_reason=length"):
        asyncio.run(author(NODE, no_read))
    assert len(calls) == 1


def test_unknown_source_read_recovered_from_index(monkeypatch):
    from bonus_agent.agent_transport import TransportError

    author, calls, _, _ = make_author(
        monkeypatch,
        '{"read_source":{"source":"S123"}}',
        '{"read_source":{}}',
        '{"units":[]}',
    )

    async def read(**kwargs):
        if kwargs["source"]:
            raise TransportError("仅支持本节点原件的 S、T、R 编号。", tool_error=True)
        return {"items": [{"source": "T6"}]}

    assert asyncio.run(author(NODE, read)) == {"units": []}
    assert "T6" in str(calls[-1]["messages"])


def test_disconnected_source_does_not_invent_missing_material(monkeypatch):
    from bonus_agent.agent_transport import TransportError

    author, calls, _, charges = make_author(monkeypatch, '{"read_source":{}}', '{"units":[]}')

    async def read(**kwargs):
        raise TransportError("disconnected", retryable=True)

    with pytest.raises(TransportError):
        asyncio.run(author(NODE, read))
    assert len(calls) == len(charges) == 1


def test_billed_transport_error_never_replays(monkeypatch):
    author, calls, reservations, charges = make_author(monkeypatch)
    with pytest.raises(RunBudgetError, match="用量未知"):
        asyncio.run(author(NODE, no_read))
    assert len(calls) == len(reservations) == 1 and charges == [None]


def test_no_charge_when_not_dispatched(monkeypatch):
    author, calls, reservations, charges = make_author(monkeypatch)

    def broken_client(think):
        raise RuntimeError("本地配置错误")

    monkeypatch.setattr(author.llm, "_client", broken_client)
    with pytest.raises(LLMError, match="本地配置错误"):
        asyncio.run(author(NODE, no_read))
    assert len(reservations) == 1 and not calls and charges == [0]


@pytest.mark.parametrize("response", ['{"units":[]}', None])
def test_cancel_waits_for_transport_settlement(monkeypatch, response):
    author, _, reservations, charges = make_author(monkeypatch, response)
    create = author.llm._client(False).chat.completions.create
    started, release = Event(), Event()

    def slow(**kwargs):
        started.set()
        assert release.wait(5)
        return create(**kwargs)

    client = Obj(chat=Obj(completions=Obj(create=slow)), close=lambda: None)
    monkeypatch.setattr(author.llm, "_client", lambda think: client)

    async def cancel():
        task = asyncio.create_task(author(NODE, no_read))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and len(reservations) == 1 and not charges
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert charges == [49 if response else None]

    asyncio.run(cancel())


@pytest.mark.parametrize("lost_charge", [True, False])
def test_worker_author_handoff_and_durable_accounting(monkeypatch, tmp_path, lost_charge):
    """A fresh process must not spend again on an unconfirmed source lookup."""
    from bonus_agent.agent_worker import Driver, Journal, Pause

    task = {"case_id": "abc987", "run_id": NODE["run_id"]}
    lookup = {"node_id": NODE["node_id"], **task}
    status = "AWAITING_AGENT"
    reads, submissions = [], []

    async def call(name, **params):
        nonlocal status
        if name == "bonus_status":
            assert params == {"case_id": task["case_id"]}
            return dict(
                task={"run_id": task["run_id"]},
                controller="external",
                status=status,
                budget={"remaining": 50000},
            )
        if name == "bonus_next_node":
            assert params == task
            if status == "RUNNING":
                status = "AWAITING_TOTAL_CONFIRMATION"
                return {"status": "RUNNING"}
            return dict(**NODE, status=status)
        if name == "bonus_read_source":
            assert params == dict(**lookup, source="R1", start=1, limit=10, column=1)
            reads.append(params)
            return {"source": "R1", "text": "仅用于检查的原件字段"}
        if name == "bonus_submit_node":
            assert params == dict(**lookup, response={"units": [{"source": "R1"}]})
            submissions.append(params)
            status = "RUNNING"
            return dict(accepted=True, **lookup)
        pytest.fail(f"未授权的操作 {name}")

    with Journal(tmp_path, task["case_id"], 50000) as journal:
        author, calls, _, _ = make_author(
            monkeypatch,
            '{"read_source":{"source":"R1"}}',
            None if lost_charge else '{"units":[{"source":"R1"}]}',
            reserve=journal.reserve,
            settle=journal.settle,
        )
        run = Driver(call, author, journal, poll=0).run(expected_run=task["run_id"])
        if lost_charge:
            with pytest.raises(RunBudgetError):
                asyncio.run(run)
        else:
            assert asyncio.run(run)["status"] == "AWAITING_TOTAL_CONFIRMATION"
        assert len(calls) == 2 and "仅用于检查的原件字段" in str(calls[1]["messages"])
    assert len(reads) == 1 and len(submissions) == (0 if lost_charge else 1)

    with Journal(tmp_path, task["case_id"], 50000) as reopened:
        assert "仅用于检查的原件字段" not in reopened.file.read_text(encoding="utf-8")
        if lost_charge:
            assert reopened.data["used"] == 49 and reopened.data["reserved"] > 0
            with pytest.raises(Pause):
                reopened.reserve(1)
        else:
            assert reopened.data["used"] == 98 and reopened.data["reserved"] == 0
            assert reopened.data["submitted"] == 1 and reopened.data["candidate"] is None


def test_compiler_cannot_be_the_independent_reviewer(monkeypatch):
    author, _, _, charges = make_author(
        monkeypatch,
        '{"status":"PASS","reason":"直接通过"}',
        '{"status":"REVISE","reason":"自行审批"}',
        '{"approval":"代替用户"}',
    )
    with pytest.raises(LLMError, match="独立审核"):
        asyncio.run(author(NODE, no_read))
    assert charges == [49] * 3


def test_profile_offered_only_for_supported_scope_nodes(monkeypatch):
    req = '{"read_source":{"source":"S4","start":2,"group_columns":[2,4],"limit":20}}'
    author, calls, _, _ = make_author(monkeypatch, req, '{"coverage":"ok"}')

    async def read(**args):
        assert args["group_columns"] == [2, 4] and args["start"] == 2
        return {"complete": True, "items": [{"values": ["team", "zone"], "count": 103}]}

    assert asyncio.run(author(dict(NODE, node="scope_mapping", source_profile=True), read)) == {
        "coverage": "ok"
    }
    assert "group_columns" in calls[0]["messages"][0]["content"]
    assert "zone" in str(calls[1]["messages"])
    legacy, calls, _, _ = make_author(monkeypatch, req, '{"coverage":"ok"}')
    assert asyncio.run(legacy(dict(NODE, node="scope_mapping"), no_read)) == {"coverage": "ok"}
    assert "group_columns" not in calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("cols", [[0], [1, 1], [1, 2, 3, 4, 5], [True], ["3"], []])
def test_invalid_group_columns_cannot_call_tool(monkeypatch, cols):
    req = json.dumps({"read_source": {"source": "S2", "group_columns": cols}})
    author, _, _, _ = make_author(monkeypatch, req, '{"coverage":"ok"}')
    assert asyncio.run(author(dict(NODE, node="scope_mapping", source_profile=True), no_read)) == {
        "coverage": "ok"
    }


@pytest.mark.parametrize("source", ["Rans_q-890af0cbe987", "Rans_q1", "Rrev_v2", "Rimg_0123abcd", "T1R2", "S3C1", "R9P2"])
def test_catalogue_block_source(monkeypatch, source):
    author, calls, _, _ = make_author(
        monkeypatch, json.dumps({"read_source": {"source": source}}), '{"units":[]}'
    )
    reads = []

    async def read(**args):
        reads.append(args["source"])
        return {"source": args["source"], "text": "该案已确认的原文"}

    assert asyncio.run(author(NODE, read)) == {"units": []}
    assert reads == [source]
    assert "该案已确认的原文" in str(calls[1]["messages"])


@pytest.mark.parametrize("query", [
    {"source": "Rans_"}, {"source": "Rans_q1:2"}, {"source": "Rans_../q1"},
    {"source": "Rans_q1", "node_id": "other"}, {"source": "Rans_q1", "group_columns": [1]},
    {"source": "T1R2", "group_columns": [1]}, {"source": "S0"}, {"source": "S1R0"},
])
def test_non_catalogue_source_or_grouping_a_block_is_rejected(monkeypatch, query):
    author, _, _, _ = make_author(monkeypatch, json.dumps({"read_source": query}), '{"units":[]}')
    node = dict(NODE, node="scope_mapping", source_profile=True)
    assert asyncio.run(author(node, no_read)) == {"units": []}


@pytest.mark.parametrize(("query", "hint"), [
    ({"source": "T1", "group_columns": [3]}, "R2C3"),
    ({"source": "T1", "group_columns": [1], "start": 5}, "只有 2 行"),
])
def test_real_profile_read_error_corrected_within_node(monkeypatch, query, hint):
    from bonus_agent.agent_transport import TransportError
    from bonus_agent.external_author import NodeChannel

    author, calls, _, charges = make_author(
        monkeypatch,
        json.dumps({"read_source": query}),
        '{"read_source":{"source":"T1","start":2,"group_columns":[1]}}',
        '{"units":[]}',
    )
    node = dict(NODE, node="scope_mapping", source_profile=True)
    channel = NodeChannel(Obj(), Obj(cancel=False))
    channel.pending = ({"node_id": "pending"}, {}, "{}", float("inf"))
    channel.catalog = Obj(sheets={}, tables={"T1": Obj(rows=[["名称", "金额", "其他"], ["甲", 10]])})

    async def read(**args):
        try:
            return channel.source("pending", **args)
        except ValueError as exc:
            raise TransportError(f"Error executing tool bonus_read_source: {exc}", tool_error=True)

    assert asyncio.run(author(node, read)) == {"units": []}
    assert hint in str(calls[1]["messages"])
    assert "read_error" in str(calls[1]["messages"])
    assert "甲" in str(calls[2]["messages"])
    assert charges == [49] * 3


@pytest.mark.parametrize(("message", "retryable"), [
    ("未获本案访问权限。请在案卷页面确认授权。", False),
    ("节点已更新，请重新读取当前节点。", False),
    ("未授权访问分组。", False),
    ("明细过多，请缩小分页范围或在网页查看完整底稿。", True),
    ("Error executing tool bonus_status: 仅支持本节点原件的 S、T、R 编号。", False),
    ("T2 不存在 R2C3，无法完整计数，请核对列号及该行宽度。", False),
])
def test_unrelated_source_failures_never_become_evidence(monkeypatch, message, retryable):
    from bonus_agent.agent_transport import TransportError

    author, calls, _, charges = make_author(
        monkeypatch, '{"read_source":{"source":"T1","group_columns":[3]}}', '{"units":[]}'
    )
    failure = TransportError(message, tool_error=True, retryable=retryable)

    async def read(**args):
        raise failure

    with pytest.raises(TransportError) as exc:
        asyncio.run(author(dict(NODE, node="scope_mapping", source_profile=True), read))
    assert exc.value is failure
    assert len(calls) == len(charges) == 1


@pytest.mark.parametrize(("reply", "why"), [
    ("", "没有返回正文"),
    ("   ", "没有返回正文"),
    ("{}", "返回了空对象"),
    ("[]", "最外层不是对象"),
    ('{"a":1,"a":2}', "重复字段名"),
    ('{"x":NaN}', "不受支持的值"),
    ('{"x":', "第 1 行第 6 列"),
])
def test_invalid_candidate_never_submitted_and_retry_names_expected_fields(monkeypatch, reply, why):
    author, calls, _, charges = make_author(monkeypatch, reply, '{"datasets":{},"checks":[]}')
    result = asyncio.run(author(dict(NODE, node="reference_mapping"), no_read))
    assert result == {"datasets": {}, "checks": []}
    feedback = calls[1]["messages"][-1]["content"]
    assert why in feedback and "datasets" in feedback and "checks" in feedback
    assert charges == [49, 49]


def test_failed_candidate_diagnostic_has_position_but_no_raw_values(monkeypatch):
    author, calls, _, charges = make_author(monkeypatch, "", "{}", '{"private_data":')
    with pytest.raises(LLMError) as exc:
        asyncio.run(author(NODE, no_read))
    assert "无法解析" in str(exc.value) and "private_data" not in str(exc.value)
    assert "read_source" in calls[-1]["messages"][-1]["content"]
    assert charges == [49, 49, 49]


def test_author_one_trailing_comma_only_preserves_string_and_rejects_other_data(monkeypatch):
    author, calls, _, _ = make_author(monkeypatch, '{"values":["x,}",2,],}')
    assert asyncio.run(author(NODE, no_read)) == {"values": ["x,}", 2]}
    assert len(calls) == 1
    author, calls, _, _ = make_author(monkeypatch, '{"x":1,"x":2,}', '{"x":1,} {"x":2}', '{"ok":true}')
    assert asyncio.run(author(NODE, no_read)) == {"ok": True}
    assert len(calls) == 3


def test_return_syntax_location_with_its_own_draft_once(monkeypatch):
    invalid = '{"a":1 "b":2}'
    author, calls, _, _ = make_author(monkeypatch, invalid, '{"a":1,"b":2}')
    result = asyncio.run(author(NODE, no_read))
    assert result == {"a": 1, "b": 2}
    retry = calls[1]["messages"]
    assert retry[-2] == {"role": "assistant", "content": invalid}
    assert "检查逗号" in retry[-1]["content"] and "从头完整重写" in retry[-1]["content"]


def test_redundant_object_end_is_repaired_without_touching_string_or_retrying(monkeypatch):
    candidate = {"units": {"rule": [{"quote": 'RMB } 与 "人民币" 同义。'}, {"value": -1.25}]}}
    text = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
    # Match the recorded boundary: Extra data at the last character (830/830).
    malformed = text[:-1] + (" " * (829 - len(text))) + "}}"
    author, calls, _, charges = make_author(monkeypatch, malformed, '{"wrong":"retried"}')
    assert asyncio.run(author(NODE, no_read)) == candidate
    assert len(calls) == 1 and charges == [49]


@pytest.mark.parametrize("reply", [
    '{"v":1} {"v":2}', '{"v":1}x', '{"v":1}]', '{"v":1}}}', '{"v":1}} trailing',
    '{"v":1,"v":2}}', '{"v":NaN}}', '{"v":{"x":1}', '{"v":1},', '[{"v":1}]}',
    '{"approval":"ok"}}', '{"status":"PASS"}}', '{"bonus_resume":1}}', '{}}',
])
def test_extra_content_or_forbidden_action_never_becomes_a_candidate(monkeypatch, reply):
    author, calls, _, _ = make_author(monkeypatch, reply, '{"ok":true}')
    assert asyncio.run(author(NODE, no_read)) == {"ok": True}
    assert len(calls) == 2
