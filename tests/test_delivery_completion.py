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
