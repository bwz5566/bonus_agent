"""Delivery is decided by the Agent and evidenced by a versioned tool receipt."""

import hashlib
import pytest

from bonus_agent.mcp import planning
from tests.test_native_mcp_client import pair
from tests.test_calculator_protocol import calc as _fixture
from tests.test_workpaper_mcp import send
from tools import bonus_gpt as host

calc = _fixture


def start():
    return [host.message("user", "算各车队运费")] + pair(
        "d", "bonus_draft", {"execute": True}, status="calculated", result_id="v"
    )


def test_duplicate_verification_needs_identical_inputs_results_and_revision():
    log = start()
    args = dict(result_id="v", group_by=["zone"], digits=2)

    def read(key, params, **extra):
        log.extend(
            pair(
                key, "bonus_rollup", params, result_id=params["result_id"], items=[{"total": "8.00"}], **extra
            )
        )

    read("1", args)
    read("2", dict(reversed(list(args.items()))))
    read("3", dict(args, digits=3))
    read("4", dict(args, result_id="other"))
    read("5", dict(args, offset=1), status="invalid")
    log += pair("6", "amount_reconcile", {"expected": "9"}, matches=False, difference="-1")
    log += pair("7", "bonus_check_claims", {"result_id": "v"}, result_id="v", status="not_covered")
    log += pair("8", "amount_reconcile", {"expected": "8"}, matches=True, difference="0")
    summary = planning.Memory(log).verification("v")
    assert summary["repeats"] == 1 and summary["distinct"] == 3
    assert summary["recent"][-1]["tool"] == "amount_reconcile"
    assert summary["recent"][0]["times"] == 2
    assert not planning.Memory(log + [host.message("user", "改运价")]).verification("v")
    log += pair("9", "bonus_draft", {"execute": True}, status="calculated", result_id="v")
    assert not planning.Memory(log).verification("v")


def test_no_delivery_from_sibling_evidence_or_superseded_export():
    log = start()
    export = pair(
        "x", "bonus_export", {"result_id": "v"}, result_id="v", saved_attachment="v.xlsx", sha256="test"
    )
    read = pair("r", "amount_reconcile", {}, matches=False)
    for batch in (
        [read[0], export[0], read[1], export[1]],
        [export[0], read[0], export[1], read[1]],
        export + read,
        export + [host.message("user", "补运费")],
    ):
        assert not planning.delivery_ready(planning.Memory(log + batch), "v", False)
        assert planning.attachment(planning.Memory(log + batch)) is None
    for rid, allocation in [("v", True), ("other", False), (None, False)]:
        assert not planning.delivery_ready(planning.Memory(log + export), rid, allocation)
    assert planning.delivery_ready(planning.Memory(log + export), "v", False)


@pytest.mark.parametrize("change", ["missing", "digest", "size", "version", "name"])
def test_saved_workbook_must_match_all_receipt_fields(tmp_path, change):
    rid = "b" * 64
    file = tmp_path / (rid + ".xlsx")
    data = b"current workbook"
    meta = dict(
        result_id=rid, bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), saved_attachment=file.name
    )
    if change != "missing":
        file.write_bytes(data)
    meta.update(
        {
            "missing": {},
            "digest": {"sha256": "0" * 64},
            "size": {"bytes": 12},
            "version": {"result_id": "c" * 64},
            "name": {"saved_attachment": "yesterday.xlsx"},
        }[change]
    )
    assert host.local_export(dict(current_result=rid, attachment=meta), tmp_path) is None


def test_repeated_reads_show_receipts_and_allow_decision_without_auto_export(calc):
    jobs = send(calc, "freight.csv", b"day,qty\n2030-10-02,8\n")
    rev = calc.call("bonus_draft", sources={"S1": jobs["source_id"]})["revision"]
    args = dict(revision=rev, patch=calc.call("bonus_capabilities")["workpaper"]["example"], execute=True)
    val = calc.call("bonus_draft", **args)
    rid = val["result_id"]
    log = pair("d", "bonus_draft", args, **val)
    lookup = dict(result_id=rid, view="summary")
    read = calc.call("bonus_read", **lookup)
    for i in range(5):
        log += pair(str(i), "bonus_read", lookup, **read)

    def frame():
        return calc.call(
            "bonus_plan",
            revision=rev,
            goal="算运输补贴",
            view="agent",
            available=["bonus_read", "bonus_export", "bonus_draft"],
            events=log,
        )

    f = frame()
    assert f["current_result"] == rid and f["trace"]["repeat_checks"] == 4
    assert f["deliberate"] and "bonus_export" in f["allowed"] and not f["delivery"]
    receipt = calc.call("bonus_export", result_id=rid)
    receipt.pop("name")
    log += pair("e", "bonus_export", dict(result_id=rid), saved_attachment=rid + ".xlsx", **receipt)
    assert frame()["delivery"]["total"] == val["total"]
    log += [host.message("user", "改按上限封顶")]
    assert not frame()["delivery"]


def test_projection_replays_working_funding_and_rejects_wrong_cache(tmp_path):
    from bonus_agent.mcp.delivery import verify_workbook
    from bonus_agent.mcp.workpaper import workpaper
    from tests.test_mcp_evidence_recovery import build
    from io import BytesIO
    from openpyxl import load_workbook

    s, _, _, got = build(tmp_path)
    patch = dict(
        metrics=dict(
            storage=["Storage", "M.pay*0.125", "policy"],
            due=["After storage", "M.pay-M.storage", "policy"],
            award=["Final", "round(M.due,2)", "policy"],
        ),
        holds=["storage"],
        gross="pay",
        net="due",
        target="award",
        amount="award",
    )
    trial = workpaper(s, got["revision"], None, patch, True, None)
    assert trial["status"] == "calculated", trial
    rid = trial["result_id"]
    _, data = s.workbook(rid)
    book = load_workbook(BytesIO(data), data_only=True)
    assert [book["汇总"][addr].value for addr in ("B7", "B8", "B11")] == [16, 14, 2]
    book["汇总"]["B7"] = 14
    stream = BytesIO()
    book.save(stream)
    with pytest.raises(ValueError, match="B7"):
        verify_workbook(stream.getvalue(), rid, *s._pair(rid))


@pytest.mark.parametrize(
    "bad,path",
    [
        ({"holds": ["cost_missing"]}, "holds[0]"),
        ({"holds": ["pay", "pay"]}, "holds"),
        ({"holds": 5}, "holds"),
        ({"gross": "unknown"}, "gross"),
        ({"checks": {"sum": ["M.pay >= 0"]}}, "checks.sum"),
        ({"schedules": {"week": {"method": "whole", "steps": []}}}, "schedules.week"),
        ({"tables": {"work": {"source": "A"}}}, "tables.work.fields"),
    ],
)
def test_malformed_plan_points_to_location(tmp_path, bad, path):
    from tests.test_mcp_evidence_recovery import build
    from bonus_agent.mcp.workpaper import workpaper

    s, _, _, got = build(tmp_path)
    attempt = workpaper(s, got["revision"], None, bad, True, None)
    assert attempt["status"] == "invalid" and path in attempt["error"]["message"]


def test_schema_adapters_are_lossless(tmp_path):
    from bonus_agent.calculation_expression import schedules
    from bonus_agent.mcp.evidence import resolve_allocation
    from bonus_agent.mcp.claims import verify
    from tests.test_mcp_evidence_recovery import build

    band = dict(method="whole", negative="signed")
    assert schedules({"a": dict(band, steps=[[0, "0.04", True]])}) == schedules(
        {"a": dict(band, steps=[dict(lower=0, rate="0.04", inclusive=True)])}
    )
    with pytest.raises(ValueError, match="第 1"):
        schedules({"a": dict(band, steps=[dict(lower=0, rate="0.04")])})
    s, _, _, got = build(tmp_path)
    rid = got["result_id"]
    plan = dict(tables={"team": {"fields": {"id": [1, "text"]}}})
    out = resolve_allocation(s._snapshot(rid), plan)
    assert out["tables"]["team"]["fields"]["id"] == dict(column=1, kind="text")
    assert plan["tables"]["team"]["fields"]["id"] == [1, "text"]
    claims = [dict(id="c1", source="test", actual={"ref": "M.pay"}, expected={"num": "16"})]
    assert verify(s, claims, None, rid, "objects")["status"] == "matched"


def test_verified_note_does_not_discard_people_or_hide_new_evidence(tmp_path):
    from tests.test_mcp_evidence_recovery import build
    from bonus_agent.mcp.calculator import encode
    from bonus_agent.mcp.plan_store import journal, update_plan
    from bonus_agent.mcp.workpaper import workpaper
    import asyncio
    import json

    s, rev, patch, got = build(tmp_path)
    rid = got["result_id"]
    alloc = dict(
        roles={"team": dict(rate=1, recipients=dict(kind="pending", label="Pool"))},
        rounding=dict(when="after_sum", digits=2),
    )
    distribution = json.loads(encode(s.allocate(rid, alloc)))
    events = pair("1", "bonus_draft", dict(revision=rev, patch=patch, execute=True), **got)
    events += pair("2", "bonus_allocate", dict(basis_id=rid, allocation=alloc), **distribution)
    key, st = update_plan(s, revision=rev, goal="team", events=events)

    def frame(st):
        return asyncio.run(
            planning.make_frame(
                s, st, journal(s, st), "agent", "default", ["bonus_export", "bonus_allocate", "bonus_draft"]
            )
        )

    assert frame(st)["export_candidate"]["result_id"] == distribution["result_id"]
    text = {"notes": {"date": "explanation only"}, "target": "pay"}
    added = workpaper(s, got["revision"], None, text, False, None)
    note = pair("3", "bonus_draft", dict(revision=got["revision"], patch=text), **added)
    key2, st2 = update_plan(s, plan_id=key, events=note)
    assert frame(st2)["current_result"] == distribution["result_id"]
    again = workpaper(s, added["revision"], None, text, True, None)
    assert again["reused_calculation"] and again["result_id"] == rid
    _, changed = update_plan(s, plan_id=key, events=[host.message("user", "new terms")] + note)
    assert not frame(changed)["current_result"]
    diff = dict(notes={"date": "changed"}, metrics={"pay": ["Due", "M.price*3", "new terms"]})
    out = workpaper(s, added["revision"], None, diff, False, None)
    _, amended = update_plan(
        s, plan_id=key2, events=pair("4", "bonus_draft", dict(revision=added["revision"], patch=diff), **out)
    )
    assert not frame(amended)["current_result"]
    bad = pair(
        "bad",
        "bonus_check_claims",
        dict(result_id=rid),
        status="counterexample",
        result_id=rid,
        reports=[dict(id="x", source="test", status="counterexample")],
    )
    _, blocked = update_plan(s, revision=rev, goal="team", events=events[:2] + bad + events[2:])
    assert not frame(blocked)["export_candidate"] and not frame(blocked)["current_result"]


def test_interleaved_repeat_and_bounded_plan_reconnect():
    from bonus_agent.mcp.tool_memory import Memory
    import asyncio

    rows = [host.message("user", "compute")]
    for i in range(5):
        rows += pair(f"read{i}", "bonus_capabilities", {}, protocol="a")
        rows += pair(
            f"write{i}",
            "bonus_draft",
            dict(revision=str(i), patch={"amount": ["x", "y"][i % 2], "notes": {"t": str(i)}}),
            status="invalid",
            error="bad field",
        )
    assert Memory(rows).repeat_failure()
    assert not Memory(rows + [host.message("user", "amended")]).repeat_failure()

    class Client:
        n = 0

        async def call(self, name, **params):
            self.n += 1
            if self.n == 1:
                raise host.TransportError("lost", retryable=True)
            return dict(protocol="bonus-plan/1")

    c = Client()
    assert asyncio.run(host.plan_view(c, dict(plan_id="abc")))["protocol"] == "bonus-plan/1" and c.n == 2
