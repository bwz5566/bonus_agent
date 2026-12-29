"""Business decisions must survive a chat restart and a stream of new pivots."""

import asyncio

from tools import bonus_gpt as host
from bonus_agent.mcp import planning
from tests.test_native_mcp_client import Reader, pair
from tests.test_tool_memory import page


def freight():
    history = [host.message("user", "核算本期配送费")]
    for i, note in enumerate(("待确认夜班是否含返程", "仅试算公里数")):
        history += pair(
            f"d{i}",
            "bonus_draft",
            {"patch": {"amount": f"km{i}", "notes": {"status": note}}, "execute": True},
            revision="new",
            status="calculated",
            result_id=f"r{i}",
        )
    return history


def pivots(n):
    h = []
    for step in range(n):
        h += pair(
            f"s{step}",
            "bonus_rollup",
            {"result_id": "r1", "group_by": [str(step)]},
            result_id="r1",
            items=[{"keys": {"路线": str(step)}, "count": 8 + step}],
        )
    return h


def test_changed_groups_do_not_keep_the_research_loop_open():
    h = freight() + pivots(8)
    mem = planning.Memory(h)
    tools = [
        {"name": name} for name in ("bonus_draft", "bonus_rollup", "bonus_read", "bonus_trace", "ask_user")
    ]
    safe, guidance = planning.route(mem, tools, "")
    assert mem.audit()["decision"] == "act"
    assert {"ask_user", "bonus_draft"} <= {t["name"] for t in safe}
    assert tools == safe
    assert "未推进核算" in guidance and "ask_user" in guidance
    assert planning.Memory(h + [host.message("user", "仅计去程")]).audit()["stalled"] == 0
    assert (
        planning.Memory(
            h
            + pair("d2", "bonus_draft", {"execute": True}, revision="v2", status="calculated", result_id="r2")
        ).audit()["stalled"]
        == 0
    )


def test_legacy_notes_survive_replacement_and_compaction_without_becoming_user_facts():
    h = freight() + pivots(6)
    for compact in (True, False):
        view = asyncio.run(planning.messages(Reader(), h, compact=compact))
        assert "待确认夜班是否含返程" in host.dump(view)
        assert "仅试算公里数" in host.dump(view)
        assert [v["content"] for v in view if v.get("role") == "user"] == ["核算本期配送费"]


def test_pagination_and_new_bindings_are_not_stalled():
    h = freight()
    for n in range(20):
        h += page(f"p{n}", "jobs", [[n, "新增工时"]], offset=n)
    assert planning.Memory(h).audit()["stalled"] == 0
    h += pivots(3)
    h += pair(
        "fix", "bonus_draft", {"patch": {"tables": {"jobs": {"source": "R"}}}}, revision="v2", status="draft"
    )
    assert planning.Memory(h).audit()["stalled"] == 0


def test_rotating_notes_cannot_unlock_more_pivots():
    h = freight()
    for i in range(8):
        h += pair(
            str(i),
            "bonus_draft",
            {"patch": {"notes": {"status": f"查第{i}个地区"}}},
            revision=f"v{i}",
            status="draft",
        )
    assert planning.Memory(h).audit()["decision"] == "act"
