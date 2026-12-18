from types import SimpleNamespace as Obj

import pytest

from bonus_core.engine.adaptive import ProgramError
from bonus_agent.adaptive_category_evidence import (
    joint_categories,
    validate_actual_selectors,
    confirmed_policy_sources,
)


def sample():
    rows = [("甲", "同名", True), ("乙", "同名", False), ("甲", "同名", True), ("乙", None, False)]
    contexts = {i: (Obj(keys={"unit": u}, metrics={"area": a, "flag": b}), None)
                for i, (u, a, b) in enumerate(rows)}
    return Obj(_contexts=contexts), {"key:unit": [], "area": [], "flag": []}


def test_counts_actual_tuples_without_cross_product():
    program, domains = sample()
    data = joint_categories(program, domains)
    assert data["selectors"] == ["area", "flag", "key:unit"]
    assert len(data["groups"]) == 3
    assert sum(r["count"] for r in data["groups"]) == 4
    assert {"values": ["同名", True, "甲"], "count": 2} in data["groups"]
    assert all(g["values"] != [None, True, "甲"] for g in data["groups"])
    program._contexts = dict(reversed(list(program._contexts.items())))
    assert joint_categories(program, domains) == data


def test_give_all_missing_values_from_actual_sources_at_once():
    program, domains = sample()
    data = joint_categories(program, domains)
    actual = {"selectors": ["key:unit", "area"], "cases": [{"values": ["甲", "同名"]}]}
    with pytest.raises(ProgramError, match="未覆盖") as exc:
        validate_actual_selectors(actual, data, "project_policy")
    assert exc.value.details["missing_combinations"] == [
        {"values": ["乙", "同名"], "count": 1}, {"values": ["乙", None], "count": 1}]
    actual["cases"].extend([{"values": ["乙", "同名"]}, {"values": ["乙", None]}, {"values": ["未发生", "预留"]}])
    validate_actual_selectors(actual, data, "project_policy")
    with pytest.raises(ProgramError):
        validate_actual_selectors({"selectors":["flag"], "cases":[{"values":[1]}, {"values":[False]}]}, data, "project_policy")


def test_no_partial_or_invented_evidence():
    program, domains = sample()
    assert joint_categories(program, domains, max_groups=2) is None
    assert joint_categories(program, domains, max_chars=10) is None
    assert joint_categories(program, {"area":[]}) is None
    del program._contexts[0][0].metrics["flag"]
    assert joint_categories(program, domains) is None


def test_verified_indexes_follow_relevant_table_not_unrelated_answers():
    proof={"schedules":{"A":{"table":"T1"},"B":{"table":"T2"}}}
    def index(table):
        return {"execution_evidence":{"kind":"policy_source_index", "entries":[{"table":table,"page":4}]}}
    checks={"q:1":index("T1"), "r:1":index("T9"), "other":index("T1")}
    units={"q":{"authority":{"kind":"question_answer","statement":"甲走左表，乙走右表，其余查证","question":"适用范围？"}},
           "r":{"authority":{"kind":"question_answer","statement":"另一项规定"}},
           "old":{"authority":{"kind":"rule_revision","statement":"不同版本"}}}
    rules={"q:1":{"unit":"q"},"r:1":{"unit":"r"},"other":{"unit":"old"}}
    context=confirmed_policy_sources(proof, checks, rules, units)
    assert list(context) == ["q"]
    assert context["q"]["statement"] == units["q"]["authority"]["statement"]
    assert context["q"]["entries"] == [{"table":"T1","page":4}]
    assert confirmed_policy_sources(proof, {}, rules, units)=={}
