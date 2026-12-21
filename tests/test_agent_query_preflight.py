"""Limit non-native query retries to the affected compilation node."""
import asyncio
import json

import pytest

from test_node_answer_coverage import task, submit
from test_node_author import make_author, no_read

NAME = "adaptive/project_policy/group/late_payments"


def plan(match, source="all_payments"):
    return {"metrics": {"active_periods": {"expr": {"query": {
        "dataset": source, "aggregate": "count_distinct", "value": {"field": "posting"},
        "match": match, "empty": "error", "nulls": "error",
    }}}}}


@pytest.mark.parametrize("match", [
    {"posting": {"$gte": "203102", "$lt": "203109"}},
    {"$and": [{"amount": {"$ne": 0}}]},
    {"quantity": {"$gt": 3}},
])
def test_non_native_match_gets_one_targeted_repair(monkeypatch, match):
    raw = plan(match)
    changed = plan({"staff": {"key": "staff"}})
    changed["metrics"]["active_periods"]["expr"]["query"]["where"] = {
        "op": "gt", "args": [{"field": "quantity"}, 3]}
    submit(monkeypatch, task(NAME), raw, changed)
    submit(monkeypatch, task(NAME), raw, raw)


def test_valid_and_out_of_scope_queries_never_request_repair(monkeypatch):
    submit(monkeypatch, task(NAME), plan({"staff": {"key": "staff"}}, "$project"))
    submit(monkeypatch, task("adaptive/project_policy/outline"), plan({"posting": {"$gte": "203002"}}))
    submit(monkeypatch, task(NAME), {"questions": [{"text": "是否计入分期付款？"}]})


def test_period_guidance_only_for_a_relevant_group(monkeypatch):
    for phrase, active in [("按本年1月至结算月的实际到账合计除以有到账的月份数", True),
                           ("按核算当月的实收金额", False)]:
        node = task(NAME, rules={"rule": {"quote": phrase}})
        author, calls, _, _ = make_author(monkeypatch, json.dumps(plan({})))
        asyncio.run(author(node, no_read))
        assert ("跨月查询" in str(calls[0])) is active
