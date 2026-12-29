"""Exercise the generic contract with no connection to any model provider."""

from bonus_agent.mcp import planning
from tests.test_calculator_protocol import calc as _fixture
from tests.test_native_mcp_client import pair
from tests.test_workpaper_mcp import send
from tools import bonus_gpt as host

calc = _fixture


def test_unclassified_subtotal_and_mislinked_result_cannot_be_reported_as_verified(calc):
    header = send(calc, "mileage.csv", b"day,qty\n2030-10-02,8\n")["source_id"]
    origin = calc.call("bonus_draft", sources={"S1": header})["revision"]
    patch = calc.call("bonus_capabilities")["workpaper"]["example"]
    patch.pop("target", None)  # pre-target client wrote this snapshot
    patch["amount"] = "qty"
    before = calc.call("bonus_draft", revision=origin, patch=patch, execute=True)
    target = calc.call("bonus_draft", revision=before["revision"], patch={"target": "pay"}, execute=True)
    after = calc.call("bonus_draft", revision=target["revision"], patch={"amount": "pay"}, execute=True)

    def observe(r):
        return calc.call(
            "bonus_plan",
            goal="里程补贴",
            revision=origin,
            view="agent",
            available=["bonus_draft", "bonus_export", "bonus_rollup"],
            events=pair("go", "bonus_draft", {"revision": origin, "execute": True}, **r),
        )

    legacy = observe(before)
    assert legacy["outcome"]["stage"] == "identify"
    assert legacy["outcome"]["trial_id"] == before["result_id"]
    assert legacy["current_result"] is None
    assert "bonus_export" not in legacy["allowed"] and "bonus_rollup" in legacy["allowed"]
    mid = observe(target)
    assert mid["outcome"]["trial_id"] == target["result_id"]
    assert mid["current_result"] is None and "bonus_export" not in mid["allowed"]
    assert "bonus_rollup" in mid["allowed"]
    assert observe(after)["current_result"] == after["result_id"]
    mixed = dict(after, result_id=before["result_id"], total=before["total"])
    assert observe(mixed)["status"] == "invalid"
    assert observe(dict(after, total="88.00"))["status"] == "invalid"


def test_repeated_input_stops_only_identical_dead_ends():
    from bonus_agent.mcp.tool_memory import Memory

    h = [host.message("user", "车辆维修费")]
    for i in range(3):
        h += pair(
            str(i), "bonus_draft", {"execute": True, "revision": "v"}, status="invalid", error="未知字段"
        )
    assert Memory(h).repeat_failure()
    h += pair("new", "bonus_source", {"source": "abc"}, status="ok")
    assert not Memory(h).repeat_failure()
    h += pair("again", "bonus_draft", {"execute": True, "revision": "v"}, status="invalid", error="未知字段")
    assert not Memory(h).repeat_failure()
    h += [host.message("user", "已核对原件")]
    assert not Memory(h).repeat_failure()


def test_question_takes_priority_even_when_a_real_export_was_available():
    state = {"history": []}
    asks = {"questions": [{"source": "运单", "question": "是否计返程？", "impact": "去程1次，往返2次"}]}
    host.pause_for_user(
        state,
        {"revision": "v", "current_result": "r"},
        [pair("q", "ask_user", asks)[0], pair("x", "bonus_export", {"result_id": "r"})[0]],
        [],
    )
    assert state["pending"] and state["discussions"][-1]["questions"] == asks["questions"]
    assert state["history"][-2]["call_id"] == "x" and '"invalid"' in state["history"][-2]["output"]


def test_observation_delta_changes_with_physical_evidence_not_request_spelling():
    from tests.test_tool_memory import page

    known = [[1, "标准甲"], [2, "标准乙"]]
    h = [host.message("user", "核算工时")] + page("one", "work", known, limit=2)
    h += page("repeat", "work", known[1:], offset=1, limit=5)
    view = planning.Memory(h).lookups
    assert view[-1]["added"] == 0 and view[-1]["overlap"] == 1
    h += page("partial", "work", known[1:] + [[3, "标准乙"]], offset=1, limit=10)
    h += page("another", "other", known, limit=2)
    view = planning.Memory(h).lookups
    assert view[-2]["added"] == 1 and view[-2]["overlap"] == 1
    assert view[-1]["added"] == 2 and view[-1]["overlap"] == 0
    h += [host.message("user", "改成按里程")]
    assert not planning.Memory(h).lookups


def test_later_checks_do_not_lose_the_current_attachment():
    h = [host.message("user", "费用总额")]
    h += pair("calc", "bonus_draft", {"execute": True}, status="calculated", result_id="v")
    h += pair(
        "x", "bonus_export", {"result_id": "v"}, saved_attachment="v.xlsx", result_id="v", sha256="hash"
    )
    h += pair("check", "bonus_rollup", {"result_id": "v"}, result_id="v", items=[])
    assert planning.attachment(planning.Memory(h))["sha256"] == "hash"
    h += pair("conflict", "bonus_check_claims", {"result_id": "v"}, status="mismatch", result_id="v")
    assert planning.attachment(planning.Memory(h)) is None


def test_conflicting_sibling_patches_are_returned_for_rebase_and_stale_writes_are_rejected():
    def call(n, **args):
        return pair(str(n), "bonus_draft", args)[0]

    read = call(0, revision="old", show=["amount"])
    rate = call(1, revision="new", patch={"amount": "pay"})
    price = call(2, revision="new", patch={"amount": "price"})
    frame = dict(revision="new", writers=["bonus_draft", "bonus_calculate"])
    assert not host.write_conflicts([read, rate], frame)
    conflict = host.write_conflicts([rate, read, price], frame)
    assert set(conflict) == {"1", "2"} and all("new" in why for why in conflict.values())
    stale = call(3, revision="old", execute=True)
    assert set(host.write_conflicts([read, stale], frame)) == {"3"}


def test_new_checks_block_export_after_a_mismatch_until_rechecked(calc):
    sid = send(calc, "parts.csv", b"day,qty\n2030-10-02,2\n")["source_id"]
    rev = calc.call("bonus_draft", sources={"S1": sid})["revision"]
    patch = calc.call("bonus_capabilities")["workpaper"]["example"]
    patch["target"] = "pay"
    out = calc.call("bonus_draft", revision=rev, patch=patch, execute=True)
    rid = out["result_id"]
    events = pair("work", "bonus_draft", dict(revision=rev, patch=patch, execute=True), **out)

    def check(cid, status, claim):
        args = dict(
            result_id=rid,
            claims=[
                dict(
                    id=claim,
                    source="工价表第2行",
                    actual={"ref": "计件奖"},
                    expected={"num": "5" if status == "matched" else "6"},
                )
            ],
        )
        verification = calc.call("bonus_check_claims", **args)
        assert verification["status"] == status, verification
        return pair(cid, "bonus_check_claims", args, **verification)

    events += check("a", "counterexample", "scope")
    events += check("b", "matched", "unrelated")

    def frame():
        return calc.call(
            "bonus_plan",
            goal="计件费",
            revision=rev,
            events=events,
            view="agent",
            available=["bonus_draft", "bonus_export", "bonus_check_claims"],
        )

    assert "bonus_export" not in frame()["allowed"]
    events += check("c", "matched", "scope")
    assert "bonus_export" in frame()["allowed"]


def test_read_errors_do_not_spend_writes_or_destroy_schema():
    h = [host.message("user", "算仓租")]
    for i in range(7):
        h += pair(str(i), "bonus_source", {"sheet": "A"}, status="invalid", error="缺原件")
    h += pair("bad", "bonus_draft", {"show": ["unknown"]}, status="invalid")
    h += pair("ok", "bonus_draft", {"show": ["tables"]}, revision="new", draft={}, status="draft")
    m = planning.Memory(h)
    offered = [{"name": n} for n in ("bonus_source", "bonus_draft", "bonus_inspect", "ask_user")]
    actions, _ = planning.route(m, offered, "")
    assert actions == offered
    assert m.last_edit == -1 and m.audit()["failed_writes"] == 0


def test_partial_draft_tracks_future_goal_and_reports_all_gaps(calc):
    sid = send(calc, "trips.csv", b"day,qty\n2030-10-02,4\n")["source_id"]
    start = calc.call("bonus_draft", sources={"S1": sid})
    base = calc.call("bonus_capabilities")["workpaper"]["example"]
    del base["metrics"]["pay"]
    base.update(target="price", amount="qty")
    first = calc.call("bonus_draft", revision=start["revision"], patch=base, execute=True)
    assert first["status"] == "calculated"
    assert first["progress"]["missing_metrics"] == ["price"]
    assert first["progress"]["intermediate"]
    bad = calc.call(
        "bonus_draft",
        revision=first["revision"],
        patch={
            "metrics": {
                "price": ["费用", "M.qty*M.rate + M.fee", "规则"],
                "extra": ["附加", "M.extra", "规则"],
            },
            "amount": "price",
        },
        execute=True,
    )
    assert bad["status"] == "invalid"
    assert bad["progress"]["missing_metrics"] == ["fee", "rate"]
    assert bad["progress"]["cycles"] == [["extra"]]
    final = calc.call(
        "bonus_draft",
        revision=bad["revision"],
        patch={
            "metrics": {"extra": None, "rate": ["费率", "0.125", "价目"], "fee": ["基础费用", "2", "价目"]}
        },
        execute=True,
    )
    assert final["total"] == "2.50" and final["progress"]["stage"] == "verify"
    assert not final["reviewed"]


def test_brief_preserves_source_coordinates_and_omissions(calc):
    rule = send(calc, "rates.md", "费率依车型确定\n按周计算".encode())
    rows = send(calc, "jobs.csv", b"a,b\n" + b"1,2\n" * 170)
    src = {"doc": rule["source_id"], "jobs": rows["source_id"]}
    rev = calc.call("bonus_draft", sources=src)["revision"]
    view = calc.call(
        "bonus_plan", revision=rev, goal="算燃油补贴", view="agent", available=["bonus_source", "bonus_draft"]
    )
    assert "按周计算" in host.dump(view["context"])
    assert view["outcome"]["stage"] == "bind"
    assert view["trace"]["coverage"]["doc"] == "complete"
    assert view["trace"]["coverage"]["jobs"] == "sample"
    assert "bonus_source" in view["allowed"]


def test_technical_text_or_unverified_claim_is_not_a_question(tmp_path):
    for text in ["工具错误", "已导出", "进度说明"]:
        state = {"history": [], "pending": False}
        host.finish_text(state, {"revision": "abc", "current_result": None}, [text], tmp_path)
        assert not state["pending"] and not state.get("discussions")
        assert state["status"] == "incomplete"


def test_brief_reuses_only_visible_identical_blocks_from_same_document(calc):
    a = send(calc, "new.md", "同一用语\n工时费标准每小时三元\n同一用语".encode())
    b = send(calc, "old.md", "同一用语\n工时费标准每小时四元".encode())
    rev = calc.call("bonus_draft", sources={"A": a["source_id"], "B": b["source_id"]})["revision"]
    args = dict(revision=rev, source="A", limit=2)
    receipt = calc.call("bonus_source", **args)
    params = dict(revision=rev, goal="核算工时费", view="agent", available=["bonus_source", "bonus_draft"])

    def turn():
        batch = pair("r", "bonus_source", args)
        batch[-1]["output"] = host.dump(receipt)
        return batch

    events = turn()
    frame = calc.call("bonus_plan", events=events, **params)
    text = host.dump(frame["context"])
    assert text.count("工时费标准每小时三元") == 1
    assert text.count("同一用语") == 3 and text.count("工时费标准每小时四元") == 1
    assert frame["trace"]["coverage"] == {"A": "complete", "B": "complete"}
    receipt["items"][1][2] = "另一种说法"
    other = calc.call("bonus_plan", events=turn(), **params)
    assert "工时费标准每小时三元" in host.dump(other["context"])
    more = events + pair("extra", "bonus_read", {}, result_id="x", unrelated=" " * 35000)
    short = calc.call("bonus_plan", events=more, **params)
    assert host.dump(short["context"]).count("工时费标准每小时三元") == 1
    assert host.dump(short["context"]).count("同一用语") == 3


def test_verified_local_attachment_is_required_for_completion(tmp_path):
    from hashlib import sha256

    rid = "d" * 64
    path = tmp_path / (rid + ".xlsx")
    path.write_bytes(b"old")
    frame = {
        "revision": "v",
        "current_result": rid,
        "attachment": {"saved_attachment": path.name, "sha256": sha256(b"valid").hexdigest()},
    }
    state = {"history": [], "pending": False}
    host.finish_text(state, frame, ["已生成"], tmp_path)
    assert state["status"] == "incomplete"
    path.write_bytes(b"valid")
    host.finish_text(state, frame, ["已生成"], tmp_path)
    assert state["status"] == "exported" and not state["pending"]
    assert not state.get("discussions")
