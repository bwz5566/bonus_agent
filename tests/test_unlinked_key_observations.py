"""Identical reference contracts can expose a wrong header, never decide one."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.source_proofs import duplicate_key_observations
from test_adaptive_reference_evidence import ds, field, sample


def fixture():
    cat, specs, pop, _ = sample(5, 2)
    specs["main"]["sources"][0]["columns"]["key"] = "B"
    for name, sheet in (("discount", "S3"), ("recipients", "S2")):
        specs[name] = ds(sheet, {"m": "A", "key": "B"},
                         {"m": field("month"), "key": field("id")}, ["key", "m"])
    cat.sheets["S2"] = deepcopy(cat.sheets["S2"])
    return cat, specs, pop


def observe(cat, specs, pop):
    snapshot = deepcopy(specs)
    inputs = compile_inputs(cat, specs, {}, {}, period="2027-01")
    result = duplicate_key_observations(cat, specs, inputs, pop, "2027-01")
    assert specs == snapshot
    return result


def test_same_count_different_members_on_two_independent_workbooks():
    cat, specs, pop = fixture()
    proof, = observe(cat, specs, pop)
    assert proof["actual_key_counts"] == {"B": 5, "C": 5}
    assert proof["unlinked_counterexample"] == {"C": 2}
    assert proof["supporting_source_count"] == 0 and proof["review_only"]
    assert all(r["alternate_only_examples"] and r["matched"] == {"B": 2, "C": 5}
               for r in proof["references"])
    assert proof["different_rows"] == {"C": 3}
    specs["main"]["sources"][0]["columns"]["key"] = "C"
    assert not observe(cat, specs, pop)


@pytest.mark.parametrize("case", ["subset", "ambiguous", "same_file", "same_view", "partial_grain", "different_type"])
def test_similar_columns_without_a_verified_counterexample_do_not_vote(case):
    cat, specs, pop = fixture()
    if case == "subset":
        cat.sheets["S2"].rows.pop()
    elif case == "ambiguous":
        cat.sheets["S2"].rows += [("202701", "wrong" + str(i)) for i in range(2, 5)]
    elif case == "same_file":
        cat.sheets["S2"].file = cat.sheets["S3"].file
    elif case == "same_view":
        specs["recipients"] = deepcopy(specs["discount"])
    elif case == "partial_grain":
        specs["recipients"]["grain"]["keys"] = ["key"]
    elif case == "different_type":
        specs["recipients"]["fields"]["key"]["kind"] = "text"
    assert not observe(cat, specs, pop)
