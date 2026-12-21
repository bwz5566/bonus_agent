"""Reference key observations are evidence, not a replacement for a failed check."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import validate_reference_contract
from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
from bonus_core.engine.adaptive import ProgramError
from tests.test_reference_comparison import packet


def example(selected="B"):
    args = packet()
    sheet = args[0].sheets["S8"]
    # Same heading, different physical keys. A zero row must not count and
    # a negative row must count. Out-of-period keys are extra, not errors.
    for n, code in enumerate(["工单", "0007", "0007", "other", "0007", "0008"]):
        sheet.rows[n] += (code, "unrelated-private-data")
    sheet.rows[5] = ("晚班", "wrong", 2, 3, "202701", "0008", "unrelated-private-data")
    args[-1]["datasets"]["shifts"]["sources"][0]["columns"]["code"] = selected
    return args


def failure(args):
    with pytest.raises(ProgramError) as error:
        validate_reference_contract(*args)
    return error.value


def test_full_key_counts_after_same_filter_and_no_automatic_column_change():
    args = example()
    error = failure(args)
    assert error.details["failure_code"] == "lookup_empty"
    proof, = error.details["reference_key_evidence"]
    assert proof["selected"] == "B" and proof["sheet"] == "S8"
    assert proof["field"] == "code" and proof["primary_field"] == "agreement"
    assert proof["selected_rows"] == 4 and proof["primary_keys"] == 2
    assert proof["columns"]["B"] == {"matched": 1, "missing": 1, "extra": 2, "different_rows": 0}
    assert proof["columns"]["F"] == {"matched": 2, "missing": 0, "extra": 1, "different_rows": 1}
    assert proof["examples"][0]["row"] == 6
    assert "unrelated-private-data" not in str(proof)
    actual = args[-1]["datasets"]["shifts"]["sources"][0]["columns"]
    assert actual["code"] == "B"
    message = describe_adaptive_failure(error.diagnostic())
    assert "B列" in str(message["facts"]) and "F列" in str(message["facts"])
    assert "第6行" in str(message["facts"])
    from bonus_agent.reference_keys import actionable_lookup_evidence
    from bonus_agent.adaptive_diagnostics import semantic_failure_identity
    assert actionable_lookup_evidence(error.details)
    assert proof["matching_on_failed_object"] == ["F"]
    original = semantic_failure_identity(error.diagnostic())
    proof["check_id"] = "another_id"
    assert original == semantic_failure_identity(error.diagnostic())


def test_current_key_receipt_survives_replay_and_never_drops_other_orders():
    args = example("F")
    proof = []
    validate_reference_contract(*args, review_key_observations=proof)
    assert len(proof) == 1 and proof[0]["selected"] == "F"
    assert proof[0]["columns"]["F"]["extra"] == 1
    assert proof[0]["columns"]["B"]["matched"] == 1
    saved = deepcopy(args[-1])
    proof2 = []
    validate_reference_contract(*args, review_key_observations=proof2)
    assert proof == proof2 and args[-1] == saved
    assert "reference_key_evidence" not in str(saved)


def test_later_nonzero_conflict_cannot_be_waived_by_complete_key_coverage():
    args = example("F")
    sheet = args[0].sheets["S8"]
    sheet.rows[3] = ("其他", "0007", -1, 7, "202701", "0007", "unrelated-private-data")
    error = failure(args)
    assert error.details["failure_code"] == "lookup_duplicate"
    assert error.details["reference_key_evidence"][0]["columns"]["F"]["matched"] == 2
    assert len(error.details["conflict_examples"]) == 2
    from bonus_agent.reference_keys import actionable_lookup_evidence
    assert not actionable_lookup_evidence(error.details)


@pytest.mark.parametrize("case", ["blank", "different_heading", "same_keys", "predicate_on_key", "partial_match", "merged"])
def test_no_observation_for_ambiguous_or_ineligible_comparison(case):
    args = example("F")
    sheet = args[0].sheets["S8"]
    if case in ("predicate_on_key", "partial_match"):
        validate_reference_contract(*args)
        for part in args[-1]["checks"][0]["expr"]["args"]:
            q = part["args"][1]["query"]
            if case == "predicate_on_key":
                q["where"] = {"op": "ne", "args": [{"field": "code"}, "impossible"]}
            else:
                q["match"].pop("date")
    elif case == "merged":
        sheet.merges = ((2, 2, 2, 3),)
    elif case == "blank":
        sheet.rows[1] = (*sheet.rows[1][:1], None, *sheet.rows[1][2:])
    elif case == "different_heading":
        sheet.rows[0] = (*sheet.rows[0][:1], "旧工单", *sheet.rows[0][2:])
    else:
        sheet.rows[5] = (*sheet.rows[5][:1], "0008", *sheet.rows[5][2:])
    proof = []
    try:
        validate_reference_contract(*args, review_key_observations=proof)
    except ProgramError as exc:
        assert case in ("partial_match", "predicate_on_key")
        assert "reference_key_evidence" not in exc.details
    assert proof == []


@pytest.mark.parametrize("distinct, retry", [(0, False), (1, True), (2, False)])
def test_retry_only_if_zero_exclusion_can_resolve_the_conflict(distinct, retry):
    from bonus_agent.reference_keys import actionable_lookup_evidence
    details = {"failure_code": "lookup_duplicate",
               "reference_exclusion_evidence": {"possible_scope_rules": [
                   {"nonzero_rows": distinct, "distinct_values_on_nonzero_rows": distinct}]}}
    assert actionable_lookup_evidence(details) is retry


@pytest.mark.parametrize("code", ["lookup_duplicate", "lookup_empty"])
def test_more_matches_elsewhere_do_not_trigger_a_paid_rewrite(code):
    from bonus_agent.reference_keys import actionable_lookup_evidence
    args = example()
    sheet = args[0].sheets["S8"]
    if code == "lookup_duplicate":
        # A genuine conflict on 0007 survives either key. Only 0008 improves.
        sheet.rows[3] = ("其他", "0007", 1, 7, "202701", "0007", "private")
    else:
        for i in [1, 2]:
            sheet.rows[i] = (sheet.rows[i][0], "wrong", *sheet.rows[i][2:5], "wrong", "private")
    err = failure(args)
    assert err.details["failure_code"] == code and err.details["match_values"]["code"] == "0007"
    item, = err.details["reference_key_evidence"]
    assert item["columns"]["F"]["matched"] > item["columns"]["B"]["matched"]
    assert not item["matching_on_failed_object"]
    assert not actionable_lookup_evidence(err.details)


def test_matching_key_with_wrong_value_does_not_trigger_rewrite():
    from bonus_agent.reference_keys import actionable_lookup_evidence
    args = example()
    sheet = args[0].sheets["S8"]
    sheet.rows[5] = ("派班", *sheet.rows[5][1:])
    err = failure(args)
    assert err.details["failure_code"] == "lookup_empty"
    assert err.details["reference_key_evidence"][0]["columns"]["F"]["matched"] == 2
    assert not actionable_lookup_evidence(err.details)
