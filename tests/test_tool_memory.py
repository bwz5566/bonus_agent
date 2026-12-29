import asyncio
from tools import bonus_gpt as host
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
        view = host.dump(asyncio.run(host.messages(Both(), h, checkpoint=focus, consult=consult)))
        assert "记录-81" in view and "达标后按工时加付" in view
        assert "只计首次完成" in view and "返工算吗" in view
        assert "不可沿用旧批准" not in view


def test_repeated_evidence_not_pagination_or_new_business_replies():
    h = [host.message("user", "运费补助")]
    for n in range(8):
        h += page(str(n), "routes", [[n, "终点"]], offset=n)
        assert host.Memory(h).mode == "normal"
    h += page("a", "routes", [[0, "终点"], [1, "终点"]], limit=2)
    h += page("b", "routes", [[0, "终点"]], limit=1)
    assert host.Memory(h).mode == "recover"
    h += [host.message("assistant", "问"), host.message("user", "答")]
    assert host.Memory(h).mode == "normal"
    h += page("next", "routes", [[1, "终点"]], sid="new")
    assert host.Memory(h).mode == "normal"


def test_read_context_does_not_mix_versions_or_hide_small_source():
    h = page("x", "A", ["失效的费率"], sid="previous")
    h += page("s", "B", ["单价-原表"])
    h += page("l", "A", [[i, "示例" * 90] for i in range(100)])
    pages, skipped = host.Memory(h).evidence({"A": "A", "B": "B"}, 5000, keep_latest=False)
    assert skipped > 0 and {p["source"] for p in pages} == {"A", "B"}
    assert "失效的费率" not in host.dump(pages)
    assert "单价-原表" in host.dump(pages)


def test_cited_work_order_table_keeps_rows_from_both_pages_without_filling_gaps():
    h = page("start", "A", [["段12 表4/表8 行1", "table", ["工时", "元"]]])
    h += page("end", "A", [["段12 表4/表8 行3", "table", ["夜班", "6"]]])
    h += page("old", "A", [["段12 表4/表8 行2", "table", ["白班", "错版本"]]], sid="retired")
    h += page("different", "B", [["段13 表80 行1", "table", ["不同表"]]])
    h += page("latest", "A", ["杂项" * 5000])
    pages, _ = host.Memory(h).referenced_tables({"A": "A", "B": "B"}, "参照表 8 发放", 2000)
    assert len(pages) == 1 and not pages[0]["consecutive_from_first"]
    assert [v[2] for v in pages[0]["items"]] == [["工时", "元"], ["夜班", "6"]]
    assert not host.Memory(h).referenced_tables({}, "参照表4", 2000)[0]


def test_reordering_and_subsetting_empty_fields_is_not_progress():
    h = []
    for i, k in enumerate(("period", "tables", "metrics")):
        h += pair(str(i), "bonus_draft", {"show": [k]}, revision="empty", draft={k: None})
    assert host.Memory(h).mode == "recover"


def test_stalled_turn_repair_preserves_choices_and_does_not_approve():
    tools = [{"name": v} for v in ("bonus_source", "bonus_draft", "bonus_check_claims")]
    h = page("first", "A", ["工程量"])
    for i in range(4):
        h += page(str(i), "A", ["工程量"], limit=20 + i)
    current, prompt = host.route(host.Memory(h), tools, "")
    assert {t["name"] for t in current} == {"bonus_draft", "bonus_check_claims"}
    assert "提问" in prompt
    h += page("last", "A", ["工程量"])
    assert host.route(host.Memory(h), tools, "")[0] == []
    h += [host.message("user", "改为按实际装车时间")]
    assert host.route(host.Memory(h), tools, "")[0] == tools
    assert host.current_result(host.Memory(h)) is None


def test_human_correction_invalidates_result_until_edit_succeeds():
    h = pair("1", "bonus_draft", {"execute": True}, revision="new", result_id="R", status="calculated")
    assert host.current_result(host.Memory(h)) == "R"
    h += [host.message("user", "采用新约定")]
    assert host.current_result(host.Memory(h)) is None
    h += pair("2", "bonus_draft", {"revision": "new", "show": ["metrics"]}, revision="new", status="draft")
    assert host.current_result(host.Memory(h)) is None
    h += pair("3", "bonus_draft", {"execute": True}, revision="new2", result_id="R2", status="calculated")
    assert host.current_result(host.Memory(h)) == "R2"
    h += pair("4", "bonus_draft", {"execute": True}, status="invalid")
    assert host.current_result(host.Memory(h)) is None


def test_duplicate_reads_in_one_parallel_turn_do_not_count_as_many_turns():
    parts = [page(str(i), "A", ["一条事实"]) for i in range(6)]
    h = [p[0] for p in parts] + [p[1] for p in parts]
    assert host.Memory(h).mode == "normal"
    for n in range(5):
        h += page("old" + str(n), "A", ["一条事实"])
    assert host.Memory(h).mode == "resolve"
    h += pair("made", "bonus_draft", {"execute": True}, revision="new", status="calculated", result_id="v")
    assert host.Memory(h).mode == "normal"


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
    assert host.Memory(h).mode == "recover"
    h += pair(
        "4", "bonus_rollup", {}, result_id="R", items=[{"keys": {"班组": "甲", "期间": "12月"}, "count": 11}]
    )
    assert host.Memory(h).mode == "normal"


def test_live_local_tools_fake_model_resume(tmp_path, monkeypatch):
    """Exercise the default CLI loop and real MCP. Never send to an API."""
    import json
    from types import SimpleNamespace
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

        def say(text):
            return dict(type="message", content=[dict(type="output_text", text=text)])

        if step < 5:
            action = tool("bonus_source", revision=rev, source="S1", view="rows", limit=10 + step)
        elif step == 5:
            assert "bonus_source" not in {t["name"] for t in request["tools"]}
            action = say("每件多少钱？")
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
            action = say("已导出")
        return dict(model="stub", id=str(step), usage={}, output=[action])

    monkeypatch.setattr(host, "complete", fake)
    asyncio.run(host.run(args))
    assert turns == list(range(6))
    args.files = args.request = None
    args.reply = "每件2元"
    asyncio.run(host.run(args))
    assert len(list(work.glob("*.xlsx"))) == 1
    assert turns == list(range(9))
