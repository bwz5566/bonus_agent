"""A uniqueness failure must cite the rows that supplied the compared values."""

from decimal import Decimal
from fractions import Fraction

import pytest

from bonus_core.engine.adaptive import (
    CalculationProgram,
    Context,
    Dataset,
    Inputs,
    ProgramError,
    Record,
    validation_program_plan,
)


def query(values, *, exact=False, duplicates="identical", nulls="ignore", trace=None):
    rows = tuple(Record({"id": "A", "rate": v}, f"rates!{n}") for n, v in enumerate(values, start=2))
    fields = {"id": {"kind": "id"}, "rate": {"kind": "ratio", "nullable": True}}
    inputs = Inputs({"rates": Dataset(fields, rows)})
    plan = validation_program_plan({"dataset": "rates", "keys": ["id"], "where": True, "rules": []})
    program = CalculationProgram(inputs, plan, "2027-02")
    spec = {
        "dataset": "rates",
        "match": {"id": "A"},
        "aggregate": "unique",
        "value": {"field": "rate"},
        "duplicates": duplicates,
        "nulls": nulls,
        "empty": "error",
    }
    return program.query(spec, Context(trace=trace), exact=exact)


@pytest.mark.parametrize("exact,first,second", [(False, "0.25", "0.75"), (True, "1/4", "3/4")])
def test_late_conflict_is_not_lost_in_the_first_twenty_usable_values(exact, first, second):
    values = [None, Decimal("0.25"), None] + [Decimal("0.25")] * 25 + [None, Decimal("0.75"), 1]
    with pytest.raises(ProgramError) as exc:
        query(values, exact=exact)
    error = exc.value
    details = error.details
    assert error.kind == "duplicate" and details["failure_code"] == "lookup_duplicate"
    assert details["rows"] == ["rates!3"] + [f"rates!{n}" for n in range(5, 24)]
    assert details["values"] == [first] * 20
    assert details["conflict_examples"] == [
        {"source": "rates!3", "value": first},
        {"source": "rates!31", "value": second},
    ]
    assert "rates!3" in str(error) and "rates!31" in str(error)
    assert first in str(error) and second in str(error)
    assert details["matched_before_filter"] == len(values)


@pytest.mark.parametrize("other", [1, 2])
def test_strict_duplicate_policy_reports_usable_rows_without_assuming_value_conflict(other):
    with pytest.raises(ProgramError, match="未授权合并") as exc:
        query([None, 1, None, other], duplicates="error")
    details = exc.value.details
    assert details["failure_code"] == "lookup_duplicate"
    assert details["rows"] == ["rates!3", "rates!5"]
    assert details["values"] == ["1", str(other)]
    assert "conflict_examples" not in details
    assert "rates!2" not in str(exc.value) and "rates!4" not in str(exc.value)


def test_equal_but_differently_typed_values_still_conflict():
    with pytest.raises(ProgramError) as exc:
        query([1, True])
    assert exc.value.details["conflict_examples"] == [
        {"source": "rates!2", "value": "1"},
        {"source": "rates!3", "value": "True"},
    ]


@pytest.mark.parametrize("exact,kind", [(False, Decimal), (True, Fraction)])
def test_successful_lookup_still_traces_all_selected_rows(exact, kind):
    trace = []
    result = query([None, 1, None, Decimal("1.00")], exact=exact, trace=trace)
    assert result == 1 and isinstance(result, kind)
    assert trace[-1]["rows"] == ["rates!2", "rates!3", "rates!4", "rates!5"]
    assert [item["source"] for item in trace[-1]["items"]] == ["rates!3", "rates!5"]


def test_null_errors_keep_their_original_diagnostics():
    with pytest.raises(ProgramError) as exc:
        query([None, None])
    assert exc.value.details["empty_reason"] == "all_values_null"
    assert exc.value.details["null_value_rows"] == ["rates!2", "rates!3"]
    with pytest.raises(ProgramError) as exc:
        query([1, None, 2], nulls="error")
    assert exc.value.details["failure_code"] == "lookup_value_null"
    assert exc.value.location == "rates!3"
