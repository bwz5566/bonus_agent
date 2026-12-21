"""Reference diagnostics show counterexamples, never select rows or waive checks."""
from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_compiler import validate_reference_contract
from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
from bonus_agent.commission_sources import Sheet
from bonus_core.engine.adaptive import ProgramError
from tests.test_adaptive_program import fixture, fld, key, op, query


def example(amount=0, heading="工时（小时）", second_heading="备注"):
    catalog, ds, _, plan, _ = fixture()
    catalog.sheets["S9"] = Sheet("S9", "verification.xlsx", "work", [
        ("编号", "岗位", heading, second_heading),
        ("0007", "加工", -5, "private-data"),
        ("0007", "复查", amount, "private-data"),
        ("0008", "加工", 3, "private-data"),
    ])
    scope = {"datasets": {"orders": ds["orders"]}, "population": plan["population"]}
    ref = {"label": "工单", "fields": {"id": {"kind": "id", "nullable": False},
                                   "role": {"kind": "text", "nullable": False}},
           "sources": [{"sheet": "S9", "header_row": 1, "columns": {"id": "A", "role": "B"}}],
           "grain": {"kind": "detail", "keys": [], "duplicates": "error", "rules": []}, "rules": []}
    lookup = query("work", "unique", fld("role"), match={"id": key("agreement")}, duplicates="identical")
    contract = {"datasets": {"work": ref}, "checks": [
        {"id": "verify_role", "expr": op("eq", lookup, "加工"), "message": "岗位不同", "rules": []}]}
    rule = {"id": "R1:1", "unit": "R1", "source": {"file": "说明", "where": "第1行"},
            "quote": "工时为0不计算", "meaning": "工时为0不计算", "level": "source", "kind": "policy",
            "operation": "population", "phase": "scope_mapping"}
    inventory = {"sheets": {s: {"kind": "data"} for s in catalog.sheets}}
    return catalog, inventory, {"R1:1": rule}, "202701", scope, contract


def validate(*args):
    with pytest.raises(ProgramError) as caught:
        validate_reference_contract(*args)
    assert caught.value.details.get("failure_code") == "lookup_duplicate", caught.value
    return caught.value


def test_same_row_evidence_does_not_override_a_failed_check():
    args = example()
    original = deepcopy(args[-1])
    error = validate(*args)
    details = error.details["reference_exclusion_evidence"]
    hint, = details["possible_scope_rules"]
    assert hint["rule_id"] == "R1:1" and hint["quote"] == "工时为0不计算"
    assert [(e["cell"], e["value"]) for e in hint["observations"]] == [("C2", "-5"), ("C3", "0")]
    assert "private-data" not in json.dumps(details, ensure_ascii=False)
    assert args[-1]["datasets"] == original["datasets"]
    assert args[-1]["checks"][0]["expr"] == original["checks"][0]["expr"]
    report = describe_adaptive_failure(error.diagnostic())
    assert "C3" in str(report["facts"]) and "复查" in str(report["facts"])
    assert "原文" in report["repair"]


@pytest.mark.parametrize("amount", [False, None, "0", "", -3, 4])
def test_unproven_zero_or_no_difference_keeps_failure_without_guessing(amount):
    error = validate(*example(amount))
    assert "reference_exclusion_evidence" not in error.details


@pytest.mark.parametrize("change", ["ambiguity", "unrelated", "formula", "conditional", "other_phase"])
def test_ambiguous_or_unverified_evidence_is_not_attributed(change):
    args = example()
    cat, _, rules = args[:3]
    if change == "ambiguity":
        args = example(second_heading="工时（天）")
    elif change == "unrelated":
        args = example(heading="累计工时")
    elif change == "formula":
        args = example(amount="=0")
    elif change == "conditional":
        rules["R1:1"]["quote"] = "工时为0不计算，但外协工单除外"
    else:
        rules["R1:1"]["phase"] = "settlement"
    error = validate(*args)
    assert "reference_exclusion_evidence" not in error.details


@pytest.mark.parametrize(("last_role", "remaining"), [("加工", 1), ("复查", 2)])
def test_all_eligible_records_checked_even_if_first_two_conflict_examples_are_zero(last_role, remaining):
    args = example()
    sheet = args[0].sheets["S9"]
    sheet.rows[1] = ("0007", "加工", 0, "private-data")
    sheet.rows.extend([("0007", "加工", 3, "private-data")] * 28)
    sheet.rows.append(("0007", last_role, -2, "private-data"))
    error = validate(*args)
    group, = error.details["reference_exclusion_evidence"]["possible_scope_rules"]
    assert (group["checked_rows"], group["zero_rows"], group["nonzero_rows"]) == (31, 2, 29)
    assert group["distinct_values_on_nonzero_rows"] == remaining
    assert len(group["observations"]) == 2
    assert "unique_observations" not in str(error.diagnostic())
    assert "private-data" not in str(error.diagnostic())


def test_unknown_late_row_keeps_conflict_open_without_a_partial_count():
    args = example()
    args[0].sheets["S9"].rows.extend([("0007", "加工", 1, "private-data")] * 25)
    args[0].sheets["S9"].rows.append(("0007", "加工", None, "private-data"))
    assert "reference_exclusion_evidence" not in validate(*args).details
