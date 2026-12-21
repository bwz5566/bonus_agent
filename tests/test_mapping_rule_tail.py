"""Combine only two fresh, equivalent global reviews without changing evidence."""

from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_review_packets import (
    compact_global_tail, mapping_review_facets, validate_facet_review,
)
from bonus_core.engine.adaptive import ProgramError
from tests.test_mapping_structure_evidence import example


def packets(n=13, *, rule_chunk=12):
    catalog, candidate = example({"key": "A", "units": "B"}, ["维修单号", "工时"], "key")
    rules = {
        f"R{i:02d}:1": {
            "unit": f"R{i:02d}", "quote": f"工单规则第{i}项", "phase": "scope_mapping",
            "source": {"file": "规则.txt", "where": str(i)},
        } for i in range(n)
    }
    ids = list(rules)
    candidate["population"] = {"dataset": "records", "keys": ["key"], "where": True, "rules": ids}
    data = {
        "period": "2027-05", "rules": {rid: rules[rid] for rid in ids[:3]},
        "source_binding_requirements": {rid: {"quote": rules[rid]["quote"]} for rid in ids[3:]},
        "program_verified_reference_source_receipts": {ids[-1]: {"rows": 3, "verified": True}},
        "physical_sheets": [{"id": "S8", "file": "工单.xlsx", "header_candidates": ["维修单号", "工时"]}],
        "program_verified_scope_equivalences": [{"id": "scope", "source": "S8"}],
    }
    return candidate, mapping_review_facets(
        data, candidate, actual_catalog=catalog, actual_rule_catalogue=rules, rule_chunk=rule_chunk,
    )


def size(obj):
    return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))


@pytest.mark.parametrize("count", [13, 14, 25, 26])
def test_fresh_tail_preserves_every_rule_original_link_and_edit_boundary(count):
    candidate, facets = packets(count)
    before = deepcopy(facets)
    merged = compact_global_tail(facets)
    assert facets == before
    assert merged == compact_global_tail(deepcopy(facets))
    assert len(merged) == len(facets) - 1 and merged[:-1] == facets[:-2]
    a, b = facets[-2:]
    tail = merged[-1]
    assert tail["id"].startswith("global_tail_")
    assert tail["kind"] == "global" and tail["global_scope"] is True
    assert tail["candidate"] == a["candidate"] == b["candidate"]
    assert tail["allowed_paths"] == a["allowed_paths"] == b["allowed_paths"]
    assert tail["rule_ids"] == a["rule_ids"] + b["rule_ids"]
    for old in (a, b):
        for key, value in old["input"].items():
            if isinstance(value, dict):
                for rid, original in value.items():
                    assert tail["input"][key][rid] == original
            else:
                assert tail["input"][key] == value
    assert size(tail) <= 28 * 1024
    assert size(tail) * 100 <= max(size(a), size(b)) * 115
    assert compact_global_tail(merged) == merged
    with pytest.raises(ProgramError):
        validate_facet_review(tail, {"status": "REVISE", "patches": [{"op": "remove", "path": ["datasets", "records"]}]},
                              candidate, owner="scope_mapping")
    tail["candidate"]["population"]["keys"].append("not_in_source")
    tail["input"]["program_verified_reference_source_receipts"].clear()
    assert facets == before


@pytest.mark.parametrize("side", [-2, -1])
def test_an_existing_review_on_either_side_preserves_original_packets(side):
    _, facets = packets()
    assert compact_global_tail(facets, retained=lambda f: f is facets[side]) == facets


@pytest.mark.parametrize("count, width", [(0, 12), (12, 12), (15, 12), (24, 12), (7, 6), (14, 13)])
def test_never_fold_full_pairs_or_resplit_smaller_batches(count, width):
    if not count:
        assert compact_global_tail([]) == []
        return
    _, facets = packets(count, rule_chunk=width)
    assert compact_global_tail(facets) == facets


@pytest.mark.parametrize("case", [
    "scope", "not_global", "path", "candidate", "source", "proof", "different_period",
    "link", "broken_link", "common_link", "missing_evidence", "duplicate_rule", "extra_rule", "extra_context", "oversize", "growth",
])
def test_never_conflate_different_contracts_or_expand_an_oversize_review(case):
    _, facets = packets()
    a, b = facets[-2:]
    if case == "scope":
        b["global_scope"] = False
    elif case == "not_global":
        b["kind"] = "fields"
    elif case == "path":
        b["allowed_paths"] = [["datasets"]]
    elif case == "candidate":
        b["candidate"]["population"]["where"] = False
    elif case == "source":
        b["input"]["physical_inventory"][0]["file"] = "另一份.xlsx"
    elif case == "proof":
        b["input"]["program_verified_scope_equivalences"][0]["source"] = "S9"
    elif case == "different_period":
        b["input"]["period"] = "2027-06"
    elif case == "link":
        b["input"]["actual_linked_rule_references"]["R00:1"]["quote"] = "不同规则"
    elif case == "broken_link":
        b["input"]["actual_linked_rule_references"] = None
    elif case == "common_link":
        b["input"]["actual_linked_rule_references"]["R03:1"]["source"]["where"] = "其他位置"
    elif case == "missing_evidence":
        b["input"]["source_binding_requirements"].clear()
        b["input"]["program_verified_reference_source_receipts"].clear()
    elif case == "duplicate_rule":
        b["rule_ids"][0] = a["rule_ids"][-1]
    elif case == "extra_rule":
        b["input"]["rules"]["R99"] = {"quote": "未列入本片"}
    elif case == "extra_context":
        b["input"]["extra"] = {"decision": "新例外"}
    elif case == "oversize":
        for facet in (a, b):
            facet["input"]["extra"] = "甲" * 9500
    elif case == "growth":
        a["input"]["rules"]["R00:1"]["meaning"] = "甲" * 1500
        b["input"]["source_binding_requirements"][b["rule_ids"][0]]["meaning"] = "乙" * 1500
    before = deepcopy(facets)
    assert compact_global_tail(facets) == before
    assert facets == before
