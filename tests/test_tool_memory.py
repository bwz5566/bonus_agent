import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from tools import bonus_gpt as host
from bonus_agent.mcp import planning
from tests.test_native_mcp_client import Reader, pair


def page(cid, alias, rows, *, sid=None, offset=0, **opts):
    return pair(
        cid,
        "bonus_source",
        {"offset": offset, "revision": "new", "source": alias, **opts},
        source_id=sid or alias,
        source=alias,
        sheet="工单",
        items=rows,
        count=200,
    )


def test_both_sources_survive_a_question_and_return_to_old_page():
    h = [host.message("user", "算维修工单")]
    h += page("p", "a", ["达标后按工时加付", "甲" * 12000], sid="ref")
    h += page("q", "b", ["记录-81"], sid="tasks")
    h += pair("3", "bonus_draft", {"execute": True}, revision="new", result_id="before")
    h += pair("4", "bonus_rollup", {"result_id": "before"}, result_id="before", items=["不可沿用旧批准"])
    h += [host.message("assistant", "返工算吗"), host.message("user", "只计首次完成")]
    h += page("r", "a", ["达标后按工时加付"], sid="ref")

    class Both(Reader):
        async def call(self, *a, **kw):
            snapshot = await super().call(*a, **kw)
            snapshot["draft"]["sources"] = {"a": "ref", "b": "tasks"}
            return snapshot

    for focus, consult in [(False, False), (True, True), (True, False)]:
        view = host.dump(asyncio.run(planning.messages(Both(), h, checkpoint=focus, consult=consult)))
        assert "记录-81" in view and "达标后按工时加付" in view
        assert "只计首次完成" in view and "返工算吗" in view
        assert "不可沿用旧批准" not in view


def test_repeated_evidence_not_pagination_or_new_business_replies():
    h = [host.message("user", "运费补助")]
    for n in range(8):
        h += page(str(n), "routes", [[n, "终点"]], offset=n)
        assert planning.Memory(h).mode == "normal"
    h += page("a", "routes", [[0, "终点"], [1, "终点"]], limit=2)
    h += page("b", "routes", [[0, "终点"]], limit=1)
    assert planning.Memory(h).mode == "recover"
    h += [host.message("assistant", "问"), host.message("user", "答")]
    assert planning.Memory(h).mode == "normal"
    h += page("next", "routes", [[1, "终点"]], sid="new")
    assert planning.Memory(h).mode == "normal"


def test_checkpoint_prefers_the_question_sources_without_erasing_other_receipts():
    originals = {
        "tasks": {"sheets": {"工单": [["真实运距", None, "退货标志"]] + [[10, None, False]] * 80}},
        "tariff": {"sheets": {"工单": [["费率依据"], ["旧费率"], ["最新费率"]]}},
        "backup": {"sheets": {"工单": [["天气"]]}},
    }

    class Delivery(planning.SnapshotReader):
        def __init__(self):
            self.store = SimpleNamespace(source=originals.__getitem__)

        async def call(self, *a, **kw):
            s = await Reader().call(*a, **kw)
            s["draft"]["sources"] = {"S1": "tasks", "S10": "tariff", "S3": "backup"}
            s["files"] = {
                k: {"name": n, "sheets": {"工单": len(originals[s["draft"]["sources"][k]]["sheets"]["工单"])}}
                for k, n in [("S1", "运单.csv"), ("S10", "价格档案.csv"), ("S3", "历史天气.csv")]
            }
            return s

    h = [host.message("user", "核算运输补贴")]
    h += page("src", "S10", ["费率依据"], sid="tariff")
    h += page("job", "S1", ["真实运距"], sid="tasks")
    h += page("other", "S3", ["干扰记录" * 600], sid="backup")
    h += pair(
        "calc", "bonus_draft", {"execute": True}, revision="new", result_id="trial", status="calculated"
    )
    questions = [
        dict(source="S10 表头", question="单价含税吗", impact="影响单价"),
        dict(source="《运单.csv》第7行", question="退件计费吗", impact="影响数量"),
    ]
    h += pair("ask", "ask_user", dict(questions=questions), status="forwarded")
    h += [host.message("assistant", "单价含税吗、退件计费吗"), host.message("user", "单价含税，退件待查")]

    def load():
        trace = {}
        result = asyncio.run(planning.messages(Delivery(), h, checkpoint=True, compact=True, record=trace))
        return host.dump(result), trace

    scoped, trace = load()
    assert "真实运距" in scoped and "费率依据" in scoped and "干扰记录" not in scoped
    assert "退货标志" in scoped and "最新费率" in scoped
    assert "单价含税，退件待查" in scoped and "previous_only" in scoped and "历史天气.csv" in scoped
    assert trace["reply_sources"] == ["S1", "S10"]
    originals["tariff"]["sheets"]["工单"].append(["超长附件" * 9000])
    assert "reply_sources" not in load()[1]
    originals["tariff"]["sheets"]["工单"].pop()
    h[-4]["arguments"] = host.dump(dict(questions=questions[:1]))
    assert load()[1]["reply_sources"] == ["S10"]
    h[-4]["arguments"] = host.dump(dict(questions=[questions[0], dict(questions[1], source="业务另行决定")]))
    broad, trace = load()
    assert "干扰记录" in broad and "reply_sources" not in trace
    h[-4]["arguments"] = host.dump(dict(questions=questions))
    h += page("more", "S3", ["复查新事实"], sid="backup")
    restored, trace = load()
    assert "复查新事实" in restored and "reply_sources" not in trace


def test_read_context_does_not_mix_versions_or_hide_small_source():
    h = page("x", "A", ["失效的费率"], sid="previous")
    h += page("s", "B", ["单价-原表"])
    h += page("l", "A", [[i, "示例" * 90] for i in range(100)])
    pages, skipped = planning.Memory(h).evidence({"A": "A", "B": "B"}, 5000, keep_latest=False)
    assert skipped > 0 and {p["source"] for p in pages} == {"A", "B"}
    assert "失效的费率" not in host.dump(pages)
    assert "单价-原表" in host.dump(pages)


def test_cited_work_order_table_keeps_rows_from_both_pages_without_filling_gaps():
    h = page("start", "A", [["段12 表4/表8 行1", "table", ["工时", "元"]]])
    h += page("end", "A", [["段12 表4/表8 行3", "table", ["夜班", "6"]]])
    h += page("old", "A", [["段12 表4/表8 行2", "table", ["白班", "错版本"]]], sid="retired")
    h += page("different", "B", [["段13 表80 行1", "table", ["不同表"]]])
    h += page("latest", "A", ["杂项" * 5000])
    pages, _ = planning.Memory(h).referenced_tables({"A": "A", "B": "B"}, "参照表 8 发放", 2000)
    assert len(pages) == 1 and not pages[0]["consecutive_from_first"]
    assert [v[2] for v in pages[0]["items"]] == [["工时", "元"], ["夜班", "6"]]
    assert not planning.Memory(h).referenced_tables({}, "参照表4", 2000)[0]


def test_reordering_and_subsetting_empty_fields_is_not_progress():
    h = []
    for i, k in enumerate(("period", "tables", "metrics")):
        h += pair(str(i), "bonus_draft", {"show": [k]}, revision="empty", draft={k: None})
    assert planning.Memory(h).mode == "recover"


def test_stalled_turn_repair_preserves_choices_and_does_not_approve():
    tools = [{"name": v} for v in ("bonus_source", "bonus_draft", "bonus_check_claims")]
    h = page("first", "A", ["工程量"])
    for i in range(4):
        h += page(str(i), "A", ["工程量"], limit=20 + i)
    current, prompt = planning.route(planning.Memory(h), tools, "")
    assert current == tools
    assert "提问" in prompt
    h += page("last", "A", ["工程量"])
    assert planning.route(planning.Memory(h), tools, "")[0] == tools
    h += [host.message("user", "改为按实际装车时间")]
    assert planning.route(planning.Memory(h), tools, "")[0] == tools
    assert planning.current_result(planning.Memory(h)) is None


def test_human_correction_invalidates_result_until_edit_succeeds():
    h = pair("1", "bonus_draft", {"execute": True}, revision="new", result_id="R", status="calculated")
    assert planning.current_result(planning.Memory(h)) == "R"
    h += [host.message("user", "采用新约定")]
    assert planning.current_result(planning.Memory(h)) is None
    h += pair("2", "bonus_draft", {"revision": "new", "show": ["metrics"]}, revision="new", status="draft")
    assert planning.current_result(planning.Memory(h)) is None
    h += pair("3", "bonus_draft", {"execute": True}, revision="new2", result_id="R2", status="calculated")
    assert planning.current_result(planning.Memory(h)) == "R2"
    h += pair("4", "bonus_draft", {"execute": True}, status="invalid")
    assert planning.current_result(planning.Memory(h)) is None


def test_duplicate_reads_in_one_parallel_turn_do_not_count_as_many_turns():
    parts = [page(str(i), "A", ["一条事实"]) for i in range(6)]
    h = [p[0] for p in parts] + [p[1] for p in parts]
    assert planning.Memory(h).mode == "normal"
    for n in range(5):
        h += page("old" + str(n), "A", ["一条事实"])
    assert planning.Memory(h).mode == "resolve"
    h += pair("made", "bonus_draft", {"execute": True}, revision="new", status="calculated", result_id="v")
    assert planning.Memory(h).mode == "normal"


def test_nonidentical_turns_same_subtotals_and_separate_dates():
    h = []
    for i in range(3):
        keys = [("班组", "甲"), ("期间", "11月")]
        if i % 2:
            keys.reverse()
        h += pair(
            str(i),
            "bonus_rollup",
            {"group_by": [k for k, v in keys]},
            result_id="R",
            items=[{"keys": dict(keys), "count": 11}],
        )
    assert planning.Memory(h).mode == "recover"
    h += pair(
        "4", "bonus_rollup", {}, result_id="R", items=[{"keys": {"班组": "甲", "期间": "12月"}, "count": 11}]
    )
    assert planning.Memory(h).mode == "normal"


def test_live_local_tools_fake_model_resume(tmp_path, monkeypatch):
    """Exercise the default CLI loop and real MCP. Never send to an API."""
    import json
    from bonus_agent.mcp.server import capabilities

    file = tmp_path / "routes.csv"
    file.write_bytes(b"day,qty\n2030-10-02,3\n2030-10-03,5\n")
    work = tmp_path / "journal"
    args = SimpleNamespace(
        work=work,
        limit=99000,
        files=[file],
        request="按运单算配送补贴",
        reply=None,
        allocation=False,
        model="stub",
        secrets=None,
        consult=False,
        focus=False,
        report=False,
        prepare_only=False,
        download=None,
    )
    monkeypatch.setattr(host, "credential", lambda path: "not-a-secret")
    turns = []

    async def fake(api, meter, request, key):
        log = json.loads((work / "chat.json").read_bytes())
        rev = log["inputs"]["revision"]
        step = len(turns)
        turns.append(step)

        def tool(name, **values):
            return dict(type="function_call", name=name, arguments=host.dump(values), call_id=f"c{step}")

        if step < 5:
            if step in (3, 4):
                # Simulate a model persisting with the previous turn's schema.
                offered = {t["name"] for t in request["tools"]}
                assert "bonus_source" not in offered
                assert {"plan_step", "ask_user", "bonus_draft"} <= offered
            action = tool("bonus_source", revision=rev, source="S1", view="rows", limit=10 + step)
        elif step == 5:
            assert log["events"][1]["context"]["reused_pages"] == ["c1"]
            assert log["events"][2]["context"]["reused_pages"] == ["c2"]
            assert all(json.loads(log["history"][i]["output"])["status"] == "invalid" for i in (-3, -1))
            assert {"plan_step", "ask_user"} == {t["name"] for t in request["tools"]}
            assert "未推进核算" in request["instructions"] and request["tool_choice"] == "required"
            action = tool(
                "ask_user", questions=[dict(source="运单", question="每件多少钱？", impact="决定补贴")]
            )
        elif step == 6:
            assert "每件2元" in host.dump(request["input"])
            patch = capabilities()["workpaper"]["example"]
            patch["metrics"]["pay"] = ["配送补贴", "M.qty*2", "已答复"]
            action = tool("bonus_draft", revision=rev, patch=patch, execute=True)
        elif step == 7:
            calc = json.loads(log["history"][-1]["output"])
            assert calc["total"] == "16.00"
            action = tool("bonus_export", result_id=calc["result_id"])
        else:
            raise AssertionError("unnecessary request after verified download")
        return dict(model="stub", id=str(step), usage={}, output=[action])

    monkeypatch.setattr(host, "complete", fake)
    asyncio.run(host.run(args))
    assert turns == list(range(6))
    args.files = args.request = None
    args.reply = "每件2元"
    asyncio.run(host.run(args))
    assert len(list(work.glob("*.xlsx"))) == 1
    assert turns == list(range(8))
    assert json.loads((work / "chat.json").read_bytes())["status"] == "exported"
    args.reply = None
    asyncio.run(host.run(args))
    assert turns == list(range(8))


def test_recover_before_sending_does_not_reuse_subtotal_or_extend_tools(tmp_path, monkeypatch):
    h = [host.message("user", "合计运费")]
    h += page("src", "S", ["首重单价"], sid="ref")
    h += pair(
        "calc", "bonus_draft", {"execute": True}, revision="new", result_id="subtotal", status="calculated"
    )
    h += [host.message("assistant", "计续重吗"), host.message("user", "计续重")]
    h += pair(
        "big", "bonus_rollup", {"result_id": "subtotal"}, result_id="subtotal", items=["上次金额" * 10000]
    )
    mem = planning.Memory(h)
    ledger = host.Meter(tmp_path / "offline.sqlite", 12000)
    args = SimpleNamespace(
        limit=12000, work=tmp_path, focus=False, consult=False, report=False, allocation=False
    )
    sent = []

    async def stub(api, meter, request, key):
        ticket = meter.reserve("test", "once", "fake", host.dump(request).encode())
        sent.append(request)
        meter.finish(ticket, dict(prompt_tokens=5, completion_tokens=3), "receipt", 0)
        return {"model": "fake"}

    monkeypatch.setattr(host, "complete", stub)

    async def simulate(client, state, view, mode, tools):
        trace = mem.audit()
        trace["view"] = view
        if view == "checkpoint":
            context = await planning.messages(
                Reader(), h, memory=mem, record=trace, compact=True, checkpoint=True
            )
        else:
            context = h
        return dict(
            context=context,
            instructions="compute",
            allowed=["bonus_draft"],
            helpers=[],
            trace=trace,
            current_result=None,
            next_view={"agent": "compact", "compact": "checkpoint"}.get(view),
        )

    monkeypatch.setattr(host, "sync_plan", simulate)
    args.model = "stub"
    _, req, trace = asyncio.run(
        host.request_from_plan(
            None, ledger, None, Reader(), {}, [dict(name="bonus_draft"), dict(name="bonus_inspect")], args
        )
    )
    assert trace["trace"]["decision"] == mem.decisions.mode and ledger.summary()["calls"] == len(sent) == 1
    view = host.dump(req["input"])
    assert "计续重" in view and "首重单价" in view and "previous_only" in view and "上次金额" not in view
    assert req["tools"] == [{"name": "bonus_draft"}] and planning.current_result(mem) is None


@pytest.mark.parametrize("failure", [host.ReservationTooLarge, host.SessionStop])
def test_recovery_keeps_objections_and_never_retries_an_unknown_receipt(tmp_path, monkeypatch, failure):
    h = pair("edit", "bonus_draft", {"execute": True}, revision="new", status="calculated", result_id="R")
    h += pair("check", "bonus_check_claims", {"result_id": "R"}, status="mismatch", error="工时不符")
    attempted = []

    async def reject(api, ledger, request, key):
        attempted.append(request)
        raise failure("stop")

    monkeypatch.setattr(host, "complete", reject)
    args = SimpleNamespace(work=tmp_path, focus=False, consult=False, report=False, allocation=False)
    mem = planning.Memory(h)
    trace = mem.audit()
    trace["view"] = "compact"
    assert planning.fallback_view(mem, "default", "compact", trace) is None

    async def frame(*a):
        return dict(
            context=h,
            trace=trace,
            current_result="R",
            instructions="verify",
            allowed=[],
            helpers=[],
            next_view=None,
        )

    monkeypatch.setattr(host, "sync_plan", frame)
    args.model = "stub"
    ledger = host.Meter(tmp_path / "offline.sqlite", 12000)
    args.limit = 12000
    with pytest.raises(failure, match="stop"):
        asyncio.run(host.request_from_plan(None, ledger, None, Reader(), {}, [], args))
    assert len(attempted) == 1


def test_export_receipt_must_be_current_present_and_intact(tmp_path):
    rid = "8" * 64
    path = tmp_path / (rid + ".xlsx")
    path.write_bytes(b"proof")
    h = pair("draft", "bonus_draft", {"execute": True}, revision="new", result_id=rid, status="calculated")
    h += pair(
        "out",
        "bonus_export",
        {"result_id": rid},
        result_id=rid,
        saved_attachment=path.name,
        sha256=hashlib.sha256(b"proof").hexdigest(),
    )

    def get(journal):
        m = planning.Memory(journal)
        return host.local_export(
            dict(current_result=planning.current_result(m), attachment=planning.attachment(m)), tmp_path
        )

    assert get(h) == path
    assert get(h + [host.message("user", "修订运费")]) is None
    path.write_bytes(b"changed")
    assert get(h) is None


@pytest.mark.parametrize("label", ["总金额", "保留另一名称"])
def test_checkpoint_only_deduplicates_identical_label_maps(label):
    import json

    h = pair("caps", "bonus_capabilities", {}, protocol="v", workpaper={"example": "无关样表"})
    h += pair(
        "plan",
        "bonus_draft",
        {"execute": True},
        revision="new",
        status="calculated",
        result_id="R",
        metric_labels={"x": label},
    )
    view = asyncio.run(planning.messages(Reader(), h, checkpoint=True, compact=True))
    bundle = json.loads(view[-1]["content"])
    assert "无关样表" not in host.dump(bundle)
    actual = bundle["latest_edit"]
    assert actual["draft"]["metrics"]["x"][0] == "总金额"
    if label == "总金额":
        assert "metric_labels" not in actual and "label_source" in actual
    else:
        assert actual["metric_labels"]["x"] == label
