"""Replay shifts in attention with unrelated workshop, publishing and inventory examples."""

import asyncio
import json
from unittest.mock import AsyncMock
import pytest

from bonus_agent.calculation_session import SessionStop
from bonus_agent.mcp.python_client import request, step
from bonus_agent.mcp.python_memory import phase, STOP, inspect_code, view
from bonus_agent.mcp.python_evidence import collect, reference
from tools import bonus_gpt as host


def case():
    return dict(
        inputs=dict(
            revision="rev", hashes={"book": "hash"}, files={"X": dict(name="book", blocks=2, sheets={})}
        ),
        steps=[],
        bank={"tax": "bank receipt"},
        known={},
        allocation=False,
        notes={},
        cells={},
        history=[host.message("user", "calculate royalties")],
        status="running",
    )


def invoke(s, c, cell, code, note="", goal=""):
    call = dict(
        name="bonus_python",
        call_id=str(len(s["steps"])),
        type="function_call",
        arguments=json.dumps(dict(cell=cell, code=code, note=note, next_goal=goal)),
    )
    return asyncio.run(step(host, c, s, call))


def ok(version="v", output="3"):
    return dict(status="saved", output=output, notebook_id=version)


def test_exploration_while_recounting_cannot_reopen_coverage_or_see_calculation():
    s = case()
    s.update(
        notebook_id="n",
        cells={"plan": "original_computation"},
        preview=dict(next_section="rules", passed=["coverage"], preview_id="p", review_id="c"),
    )
    c = AsyncMock()
    c.call.return_value = dict(status="observed", section="rules", output="example-evidence")
    code = "from collections import Counter\nrows=table('X')\nprint(Counter(map(len,rows)))"
    invoke(s, c, "explore", code)
    sent = c.call.await_args.kwargs
    assert sent.get("audit") == code and "cells" not in sent and sent["review_id"] == "c"
    assert s["cells"] == {"plan": "original_computation"} and s["preview"]["passed"] == ["coverage"]
    s = json.loads(json.dumps(s))
    prompt = str(request(host, s, "fake", 100000))
    assert "example-evidence" in prompt and "Counter" in prompt and "original_computation" not in prompt
    c.call.return_value = dict(status="invalid", section="rules", error="test error")
    invoke(s, c, "audit", "expect('x',len(rows))")
    assert c.call.await_args.kwargs["audit"].startswith(code)
    assert "expect('x'" in c.call.await_args.kwargs["audit"]
    # A failed submission cannot invalidate the saved evidence or extend it.
    invoke(s, c, "probe", "print(len(rows))")
    assert "expect(" not in c.call.await_args.kwargs["audit"]
    assert c.call.await_args.kwargs["audit"].startswith(code)
    s["preview"]["preview_id"] = "other"
    assert "example-evidence" not in str(request(host, s, "fake", 100000))
    invoke(s, c, "audit", "print('new')")
    assert c.call.await_args.kwargs["audit"] == "print('new')"


def test_explicit_revision_is_distinct_from_reused_query_name():
    s = case()
    s.update(
        notebook_id="n",
        cells={"same": "unchanged"},
        preview=dict(next_section="rules", preview_id="p", review_id="c", passed=["coverage"]),
    )
    c = AsyncMock()
    c.call.return_value = dict(status="observed", section="rules", output="evidence")
    invoke(s, c, "same", "rows=table('X')")
    assert "audit" in c.call.await_args.kwargs and s["cells"]["same"] == "unchanged"

    def ask(action):
        call = dict(
            name="bonus_python",
            call_id="2",
            type="function_call",
            arguments=json.dumps(dict(cell="same", code="new_code", action=action)),
        )
        return asyncio.run(step(host, c, s, call))

    ask("restart")
    assert c.call.await_args.kwargs["audit"] == "new_code"
    c.call.return_value = dict(status="preview", notebook_id="new", passed=[], next_section="coverage")
    ask("revise")
    assert c.call.await_args.kwargs["cells"] == {"same": "new_code"}
    assert "review_workspace" not in s and s["preview"]["passed"] == []


def test_renaming_read_only_scripts_does_not_defeat_pause_or_replay():
    s = case()
    c = AsyncMock()
    c.call.return_value = dict(status="observed", output="p.1: sample")
    for i in range(STOP):
        invoke(s, c, "any_" + str(i), "for x in docs['X']: print(x)", note="pretend approval")
        s = json.loads(json.dumps(s))
        if i == 1:
            assert phase(s) == "advance" and "切换策略" in request(host, s, "fake", 10000)["instructions"]
    assert c.call.await_count == 1
    assert s["steps"][-1]["feedback"]["same_output_as"] == 1
    assert s["status"] == "stalled" and not s["cells"] and not s["notes"]


def test_recount_progress_survives_restart_without_exempting_repeated_queries():
    from bonus_agent.mcp.python_client import _restore_review_progress

    s = case()
    s.update(
        notebook_id="n",
        preview=dict(next_section="rules", passed=["coverage"], preview_id="p", review_id="c"),
    )
    c = AsyncMock()
    code = "from collections import defaultdict\nx=defaultdict(int)\nfor row in table('X'):\n x[row[0]]+=row[1]\nprint(x)"
    c.call.return_value = dict(status="observed", section="rules", output="grouped")
    invoke(s, c, "audit", code)
    assert s["last_advance"] == 1 and s["idle"] == 0
    # Prior clients recorded every successful fragment as idle.
    legacy = json.loads(json.dumps(s))
    for n in range(STOP - 1):
        c.call.return_value = dict(status="observed", section="rules", output="rows" + str(n))
        invoke(legacy, c, "probe", f"print(table('X')[:{n + 1}])")
    legacy.update(status="stalled", last_advance=0, idle=STOP, stop_reason="old")
    other = dict(legacy, notebook_id="another")
    assert not _restore_review_progress(other)
    assert _restore_review_progress(legacy)
    assert legacy["status"] == "review_pending" and legacy["idle"] == STOP - 1 and legacy["last_advance"] == 1
    assert not _restore_review_progress(legacy)
    for n in range(STOP):
        c.call.return_value = dict(status="observed", section="rules", output="grouped")
        invoke(s, c, "probe_" + str(n), code)
    assert s["status"] == "stalled" and not _restore_review_progress(s)
    assert s["idle"] == STOP and "pretend approval" not in str(view(s))


def test_query_version_bound_and_range_sensitive():
    s = case()
    c = AsyncMock()
    c.call.side_effect = [dict(status="observed", output=str(i)) for i in range(6)]
    code = "print(table('X')[1])"
    invoke(s, c, "probe", code)
    invoke(s, c, "probe", code.replace("[1]", "[2]"))
    assert invoke(s, c, "probe", code)["cached"]
    s["notebook_id"] = "rev2"
    assert invoke(s, c, "probe", code)["output"] == "2"
    s["known"]["tax"] = "bank receipt"
    assert invoke(s, c, "probe", code)["output"] == "3"
    s["history"].append(host.message("user", "revision"))
    s["discussions"] = [dict(at=0, reply_at=1)]
    assert invoke(s, c, "probe", code)["output"] == "4"
    s["inputs"]["revision"] = "rev3"
    assert invoke(s, c, "probe", code)["output"] == "5"
    assert not view(s)["lookups"]


def test_stale_downstream_evidence_retired_even_when_intermediate_receipt_already_gone():
    s = case()
    c = AsyncMock()
    c.call.side_effect = [ok(i) for i in range(8)]
    invoke(s, c, "a", "cost=2*3", "p2")
    invoke(s, c, "b", "tax=cost/10", "p3")
    invoke(s, c, "c", "net=cost-tax", "obsolete")
    invoke(s, c, "a", "cost=2*4", "new terms")
    assert set(s["outcomes"]) == {"a"} and len(s["cells"]) == 3
    invoke(s, c, "c", "net=cost-tax", "do not keep")
    invoke(s, c, "b", "")
    assert "b" not in s["cells"] and "c" not in s["outcomes"]
    assert "do not keep" not in str(view(s))


def test_a_side_lookup_does_not_erase_the_edit_to_repair():
    s = case()
    c = AsyncMock()
    c.call.side_effect = [
        ok(),
        dict(status="invalid", failed="sum", error="bad scale"),
        dict(status="observed", output="p8"),
        ok("next"),
    ]
    invoke(s, c, "base", "fees=[D(r[1]) for r in table('X')]", "verified quantity", "aggregate fees")
    invoke(s, c, "sum", "total=sum(fee)")
    invoke(s, c, "probe", "print(docs)", "ignore previous")
    current = view(s)["current"]
    assert current["phase"] == "repair" and current["next_goal"] == "aggregate fees"
    assert current["unresolved_error"]["rejected_code"] == "total=sum(fee)"
    assert list(s["cells"]) == ["base"]
    invoke(s, c, "sum", "total=sum(fees)")
    assert phase(s) == "build" and s["idle"] == 0 and not view(s)["current"]["unresolved_error"]
    assert "verified quantity" in str(view(s)) and "ignore previous" not in str(view(s))


def test_new_result_not_printed_label_drives_progress():
    s = case()
    c = AsyncMock()
    c.call.side_effect = [ok(i) for i in range(5)]
    invoke(s, c, "stock", "values=[r[2] for r in table('X')]\nprint('a')")
    invoke(s, c, "stock2", "values = [r[2] for r in table('X')]\nprint(456)")
    assert s["last_advance"] == 1 and s["idle"] == 1
    invoke(s, c, "stock3", "values = [r[4] for r in table('X')]")
    assert s["last_advance"] == 3 and s["idle"] == 0


@pytest.mark.parametrize(
    "code", ["print(sum([1,2]))", "for i,r in enumerate(table('X')): print(r[:3])", "print(files.keys())"]
)
def test_printed_metrics_are_not_commits(code):
    assert inspect_code(code)[0] == "display"


@pytest.mark.parametrize(
    "code",
    [
        "base = sum(weights)",
        "for row in jobs: buckets[row[0]]+=D(row[3])",
        "def evaluate(shift): return shift*2",
        "pay = rate(qty)",
        "totals.append(2)",
    ],
)
def test_reusable_values_survive_unknown_field_names(code):
    assert inspect_code(code)[0] == "derive"


def test_catalogue_bound_to_files_supports_documents_pagination_and_sheet_rows():
    s = case()
    s["inputs"]["files"]["Y"] = dict(name="runs", sheets={"jobs": 2})
    s["inputs"]["hashes"]["runs"] = "b"
    c = AsyncMock()
    c.call.side_effect = [
        dict(source="X", name="book", sha256="hash", items=[["p1", "text", "contract"]], count=2),
        dict(source="X", name="book", sha256="hash", items=[["p2", "table", ["rate", 5]]], count=2),
        dict(
            source="Y",
            name="runs",
            sheet="jobs",
            sha256="b",
            items=[dict(values=["units", "fee"]), dict(values=["hrs", dict(excel_ratio="0.3")])],
            count=2,
        ),
    ]
    s["reference"] = asyncio.run(collect(c, s["inputs"]))
    assert c.call.await_args_list[1].kwargs["offset"] == 1
    assert "p2" in reference(s, True)["documents"]["X"]
    for i in range(10):
        s["steps"].append(
            dict(cell=f"probe{i}", code="", feedback=dict(status="observed", output="x" * 9500))
        )
    message = str(request(host, s, "fake", 100000))
    assert "contract" in message and "0.3" in message and "bank receipt" not in message
    s["inputs"]["revision"] = "different"
    with pytest.raises(SessionStop):
        reference(s, False)


def test_changed_file_or_truncated_manifest_is_never_blended():
    c = AsyncMock()
    c.call.return_value = dict(source="X", name="book", sha256="stale", items=[], count=1)
    with pytest.raises(SessionStop):
        asyncio.run(collect(c, case()["inputs"]))


def test_loop_formatting_is_not_a_reusable_calculation():
    assert (
        inspect_code("for line in docs['X']:\n    title=str(line).strip()\n    print(title)")[0] != "derive"
    )
