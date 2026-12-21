"""Small month pivots are eligible only on exact physical evidence."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_review_packets import compact_reference_reviews, mapping_review_facets, validate_facet_review
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_core.engine.adaptive import ProgramError


def packets(months=("203012", "203101", "203102")):
    catalog = Catalog([])
    sheet = Sheet("S8", "usage.xlsx", "hours", [("part", *months), ("P1", *range(len(months)))])
    catalog.sheets["S8"] = sheet
    columns = [chr(66 + i) for i in range(len(months))]
    source = dict(sheet="S8", header_row=1, columns={"part": "A"},
                  unpivot=dict(label="cycle", value="hours", columns=columns, label_row=1))
    fields = {k: dict(kind=t, nullable=False) for k, t in (("part", "text"), ("cycle", "month"), ("hours", "number"))}
    ds = dict(label="maintenance", fields=fields, rules=["rule"], sources=[source],
              grain=dict(kind="unique", keys=["part", "cycle"], duplicates="error"))
    candidate = {"datasets": {"loads": ds}}
    data = dict(period="2031-02", rules={"rule": {"quote": "monthly operating hours"}},
                physical_sheets=[sheet.profile(1, compact=True)])
    return candidate, mapping_review_facets(data, candidate, actual_catalog=catalog)


def test_verified_month_axis_keeps_evidence_and_exact_paths():
    candidate, facets = packets()
    before = deepcopy((candidate, facets))
    a, b, final = facets
    merged, tail = compact_reference_reviews(facets, candidate)
    assert tail == final and merged["kind"] == "small_table"
    assert merged["candidate"] == candidate
    assert merged["allowed_paths"] == a["allowed_paths"] + b["allowed_paths"]
    for key in ("actual_structure_column_bindings", "actual_unpivot_label_values", "physical_sheets"):
        assert merged["input"][key] == a["input"][key]
    assert merged["input"]["reviewed_fields"] == b["input"]["reviewed_fields"]
    assert (candidate, facets) == before
    with pytest.raises(ProgramError):
        validate_facet_review(merged, {"status": "REVISE", "patches": [
            {"op": "set", "path": ["datasets", "loads", "sources", 0, "columns", "cycle"], "value": "A"}]},
            candidate, owner="reference_mapping")


@pytest.mark.parametrize("change", ["prior", "omitted", "partial", "missing", "renamed", "coordinate",
                                    "invented", "duplicate", "disjoint", "truncated", "large", "other_label"])
def test_incomplete_or_ambiguous_axes_keep_separate_reviews(change):
    candidate, facets = packets()
    a, b = facets[:2]
    src = a["input"]
    axis = src["actual_unpivot_label_values"][0]
    if change == "omitted":
        src["actual_structure_column_bindings"]["omitted"] = 1
    elif change == "partial":
        b["input"]["reviewed_fields"].pop()
    elif change in ("missing", "duplicate"):
        headers = src["physical_sheets"][0]["header_candidates"][0]["cells"]
        if change == "missing":
            del headers["C"]
        else:
            headers["E"] = headers["C"]
    elif change == "renamed":
        axis["actual_columns"][0]["actual_heading"] = "not a month"
    elif change == "coordinate":
        axis["actual_columns"][0]["header_source"] = "other.xls/hours!B1"
    elif change == "invented":
        axis["actual_columns"][0]["actual_converted_label"] = "203011"
    elif change == "disjoint":
        axis["actual_columns"][0]["column"] = "A"
    elif change == "truncated":
        axis["actual_columns"].pop()
    elif change == "large":
        src["large"] = "a" * 50000
    elif change == "other_label":
        axis["label_kind"] = "text"
    b["input"]["actual_unpivot_label_values"] = deepcopy(src["actual_unpivot_label_values"])
    b["input"]["physical_sheets"] = deepcopy(src["physical_sheets"])
    assert compact_reference_reviews(facets, candidate, retained=lambda f: change == "prior" and f is b) == facets


@pytest.mark.parametrize("months", [("203011", "203101"), ("203101", "203012"),
                                    tuple(f"2030{m:02}" for m in range(1, 13)) + ("203101",)])
def test_nonconsecutive_or_long_month_ranges_are_not_merged(months):
    candidate, facets = packets(months)
    assert compact_reference_reviews(facets, candidate) == facets
