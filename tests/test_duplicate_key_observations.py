"""Conflicting physical headings are compared on actual in-scope rows, never by column order."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.source_proofs import duplicate_key_observations
from test_adaptive_reference_evidence import sample


def fixture():
    cat, specs, pop, _ = sample(5, 2)
    # The generic fixture shares rows. Give this conflict test two
    # independent sheets as in a real pair of workbooks.
    cat.sheets["S2"] = deepcopy(cat.sheets["S2"])
    for name in ("discount", "recipients"):
        specs[name]["relationships"] = [
            {"fields": ["k", "p"], "target": "main", "target_fields": ["key", "m"]}]
    return cat, specs, pop


def observe(cat, specs, pop):
    # The input compiler has its own relationship checks. Here a simulated
    # proposed link lets us also see a conflicting measurement.
    declarations = deepcopy(specs)
    for spec in declarations.values():
        spec.pop("relationships", None)
    inputs = compile_inputs(cat, declarations, {}, {}, period="2027-01")
    before = deepcopy(specs)
    result = duplicate_key_observations(cat, specs, inputs, pop, "2027-01")
    assert specs == before
    return result


@pytest.mark.parametrize("selected", ["B", "C"])
def test_duplicate_binding_counts_source_filtered_rows_in_both_directions(selected):
    cat, specs, pop = fixture()
    specs["main"]["sources"][0]["columns"]["key"] = selected
    proof, = observe(cat, specs, pop)
    assert proof["selected_column"] == selected
    assert proof["actual_key_counts"] == {"B": 5, "C": 5}
    assert list(proof["different_rows"].values()) == [3]
    assert proof["field"] == "key"
    assert len(proof["references"]) == 2
    assert all(r["matched"] == {"B": 2, "C": 5} for r in proof["references"])
    assert proof["supporting_source_count"] == (2 if selected == "C" else 0)
    assert proof["review_only"]


def test_sparse_conflicting_and_aliased_references_cannot_vote_twice():
    cat, specs, pop = fixture()
    specs["other"] = deepcopy(specs["discount"])
    cat.sheets["S2"].rows[3:] = [("202701", "wrong" + str(i)) for i in range(2,5)]
    proof, = observe(cat, specs, pop)
    assert proof["supporting_source_count"] == 1
    assert proof["conflicting_sources"]
    assert len(proof["references"]) == 3
    cat.sheets["S2"].rows[3:] = []
    proof, = observe(cat, specs, pop)
    assert proof["supporting_source_count"] == 1
    assert not proof["conflicting_sources"]


def test_skip_ambiguous_physical_views_or_undeclared_relations():
    cat, specs, pop = fixture()
    for name in ("discount", "recipients"):
        specs[name].pop("relationships")
    assert observe(cat, specs, pop) == []
    cat, specs, pop = fixture()
    cat.sheets["S1"].rows[0] = ("期间", "供应商编号", "客户编号", "交易金额")
    assert observe(cat, specs, pop) == []


def test_declared_lookup_window_excludes_historical_matches():
    cat, specs, pop = fixture()
    pop["keys"] = ["key"]
    for name in ("discount", "recipients"):
        specs[name]["grain"]["keys"] = ["k"]
        specs[name]["relationships"][0].update(fields=["k"], target_fields=["key"],
                                                scope={"field": "p", "window": "period", "rules": []})
    old = cat.sheets["S2"].rows
    old[3:] = [("202601", r[1]) for r in old[3:]]
    proof, = observe(cat, specs, pop)
    assert proof["supporting_source_count"] == 1
    other = next(r for r in proof["references"] if r["dataset"] == "recipients")
    assert other["matched"] == {"C": 2, "B": 2}
    assert other["scope"]["field"] == "p"


def test_opposite_row_matches_are_not_hidden_by_equal_coverage():
    cat, specs, pop = fixture()
    # Two complete independent tables agree with C. One subset has one hit
    # on C and a different hit on B. Equal counts hide the conflicting row.
    cat.sheets["S4"] = deepcopy(cat.sheets["S3"])
    sheet = cat.sheets["S4"]
    sheet.id = "S4"
    sheet.file = "冲突表.xlsx"
    sheet.rows[1:] = [("202701", "K2"), ("202701", "wrong3")]
    specs["subset"] = deepcopy(specs["discount"])
    specs["subset"]["sources"][0]["sheet"] = "S4"
    proof, = observe(cat, specs, pop)
    other = next(r for r in proof["references"] if r["dataset"] == "subset")
    assert other["matched"] == {"C": 1, "B": 1}
    assert proof["supporting_source_count"] == 2
    assert proof["conflicting_sources"] == ["冲突表.xlsx/折扣"]
    assert other["alternate_only_examples"][0]["row"].endswith("!5")


def test_partial_key_and_accidental_duplicates_do_not_support_a_choice():
    cat, specs, pop = fixture()
    specs["recipients"]["relationships"][0].update(fields=["p"], target_fields=["m"])
    specs["discount"]["grain"] = {"kind": "detail", "keys": [], "duplicates": "identical"}
    assert observe(cat, specs, pop) == []


@pytest.mark.parametrize("case", ["current", "other_sheet", "unverified", "tie", "conflict",
                                  "single_source", "policy", "other_options", "mixed", "wrong_value", "untyped"])
def test_reconsider_only_uploaded_cells_aligned_with_a_unique_comparison(case):
    from bonus_agent.source_proofs import duplicate_key_review_feedback
    cat, specs, pop = fixture()
    proof, = observe(cat, specs, pop)
    questions = [{"decision_type": "binding", "options": ["选B列", "选C列"]}]
    evidence = [[{"kind": "physical_cell", "ok": True,
                  "file": "交易.xlsx/明细!" + c + "4", "quote": v} for c, v in [("C", "K2"), ("B", "wrong2")]]]
    if case == "other_sheet":
        evidence[0][0]["file"] = "名单.xlsx/明细!C4"
    elif case == "unverified":
        evidence[0][1]["ok"] = False
    elif case == "tie":
        proof["supporting_source_count"] = 0
    elif case == "conflict":
        proof["conflicting_sources"] = ["另一张表"]
    elif case == "single_source":
        proof["supporting_source_count"] = 1
    elif case == "policy":
        questions[0]["decision_type"] = "policy"
    elif case == "other_options":
        questions[0]["options"][0] = "选D列"
    elif case == "mixed":
        questions.append({"options": ["冻结", "不冻结"]})
        evidence.append([])
    elif case == "untyped":
        questions[0].pop("decision_type")
    elif case == "wrong_value":
        evidence[0][0]["quote"] = "不同的值"
    actual = duplicate_key_review_feedback(questions, evidence, [proof])
    if case == "current":
        assert actual["actual_key_comparison"][0]["reference_matches"]["discount"] == {"B": 2, "C": 5}
        assert not {"answer", "status", "patches"}.intersection(actual)
    else:
        assert actual is None
