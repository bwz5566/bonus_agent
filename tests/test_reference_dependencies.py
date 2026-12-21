"""Local reference reviews retain all declared dependencies and global coverage."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_review_packets import mapping_review_facets
from bonus_agent.reference_dependencies import filter_reference_dependencies
from bonus_agent.recovery import fingerprint


def inputs():
    datasets = {}
    for i, name in enumerate(("alpha", "bravo", "charlie", "delta")):
        datasets[name] = {
            "label": name, "rules": ["rule_" + name],
            "fields": {"code": {"label": "code", "kind": "text"}},
            "grain": {"keys": ["code"], "unique": True},
            "sources": [{"sheet": "S" + str(i), "columns": {"code": "A"}, "header_row": 1}],
        }
    return {"datasets": datasets, "checks": []}, {
        "population": {"dataset": "sales"},
        "already_bound": {"sales": {"sources": ["S7"]}},
        "rules": {f"rule_{k}": {"quote": f"{k} source"} for k in datasets},
    }


def plan(work, data):
    original = mapping_review_facets(data, work)
    before = deepcopy((original, work, data))
    projected = filter_reference_dependencies(original, work, data)
    assert before == (original, work, data)
    for old, new in zip(original, projected, strict=True):
        if old["global_scope"]:
            assert new == old
        else:
            rebuilt = deepcopy(new)
            rebuilt["input"]["other_dataset_keys"] = old["input"]["other_dataset_keys"]
            assert rebuilt == old
    return projected


def local(packets, name):
    return [p for p in packets if p["input"].get("dataset_id") == name]


def test_unrelated_grain_changed_only_global_and_affected_local_fingerprints():
    work, data = inputs()
    before = plan(work, data)
    work["datasets"]["bravo"]["grain"]["unique"] = False
    after = plan(work, data)
    assert fingerprint(local(before, "alpha")) == fingerprint(local(after, "alpha"))
    assert fingerprint(local(before, "bravo")) != fingerprint(local(after, "bravo"))
    assert fingerprint(before[-1]) != fingerprint(after[-1])
    assert local(after, "alpha")[0]["input"]["already_bound"] == data["already_bound"]


@pytest.mark.parametrize("link", ["relation", "sheet", "rule", "quote", "check", "source_check"])
def test_undirected_dependency_closure_and_unrelated_table(link):
    work, data = inputs()
    ds = work["datasets"]
    if link == "relation":
        ds["bravo"]["relationships"] = [{"target": "alpha"}]
    elif link == "sheet":
        ds["bravo"]["sources"][0]["sheet"] = "S0"
    elif link == "rule":
        ds["alpha"]["fields"]["code"]["rules"] = ["rule_bravo"]
    elif link == "quote":
        data["rules"]["rule_bravo"] = data["rules"]["rule_alpha"]
    elif link == "check":
        work["checks"] = [{"expr": {"eq": [{"query": {"dataset": k}} for k in ("alpha", "bravo")]}}]
    else:
        work["source_checks"] = {"rule_bravo": {"references": [{"dataset": "alpha"}]}}
    ds["bravo"]["relationships"] = ds["bravo"].get("relationships", []) + [{"target": "charlie"}]
    before = plan(work, data)
    for name in ("alpha", "bravo", "charlie"):
        for part in local(before, name):
            assert set(part["input"]["other_dataset_keys"]) == {"alpha", "bravo", "charlie"} - {name}
    ds["charlie"]["grain"]["unique"] = False
    assert fingerprint(local(before, "alpha")) != fingerprint(local(plan(work, data), "alpha"))


@pytest.mark.parametrize("problem", ["unknown_root", "missing_target", "unknown_check", "missing_global"])
def test_uncertain_dependencies_retain_original_context(problem):
    work, data = inputs()
    if problem == "unknown_root":
        work["future"] = {}
    elif problem == "missing_target":
        work["datasets"]["alpha"]["relationships"] = [{"target": "unknown"}]
    elif problem == "unknown_check":
        work["checks"] = [{"expr": {"opaque": True}}]
    original = mapping_review_facets(data, work)
    if problem == "missing_global":
        original = original[:-1]
    assert filter_reference_dependencies(original, work, data) == original


@pytest.mark.parametrize("alias", ["$project", "$population"])
def test_population_queries_depend_on_actual_primary_and_related_tables(alias):
    work, data = inputs()
    work["checks"] = [{"expr": {"eq": [{"query": {"dataset": k}} for k in (alias, "bravo")]}}]
    work["datasets"]["alpha"]["relationships"] = [{"target": "sales"}]
    packets = plan(work, data)
    assert set(local(packets, "alpha")[0]["input"]["other_dataset_keys"]) == {"bravo"}
    assert set(local(packets, "bravo")[0]["input"]["other_dataset_keys"]) == {"alpha"}
    assert not local(packets, "charlie")[0]["input"]["other_dataset_keys"]


@pytest.mark.parametrize("expr", [None, {}, {"unknown": True}, ""])
def test_opaque_expression_with_citation_cannot_be_scoped_by_rule_alone(expr):
    work, data = inputs()
    work["checks"] = [{"expr": expr, "rules": ["rule_alpha"]}]
    original = mapping_review_facets(data, work)
    assert filter_reference_dependencies(original, work, data) == original
