"""A single local reminder for missing answered rules, never final validation."""

import asyncio
import json
from copy import deepcopy

import pytest

from test_node_author import NODE, make_author, no_read


RID = "Rans_q-95e3b47712ac:1"
RULE = {
    "id": RID, "unit": RID.split(":")[0], "phase": "reference_mapping",
    "level": "source", "operation": "binding", "kind": "policy",
    "source": {"file": "本批实际财务答复", "where": "q-95e3b47712ac"},
    "quote": "本期从合同登记表的原始列读取渠道代码。",
}


def task(name="reference_mapping", *, bound=None, rules=None):
    data = {"rules": {RID: deepcopy(RULE)} if rules is None else rules, "already_bound": bound or {}}
    return {
        **NODE, "node": name, "requirements": "提交数据来源绑定，或提出需要确认的业务问题。",
        "packet": {"current_node": name, "input": data},
    }


def submit(monkeypatch, node, *responses):
    before = deepcopy(node)
    author, calls, reservations, charges = make_author(
        monkeypatch, *(json.dumps(v, ensure_ascii=False) for v in responses)
    )
    result = asyncio.run(author(node, no_read))
    assert node == before
    assert result == responses[-1]
    assert len(calls) == len(reservations) == len(responses)
    assert charges == [49] * len(calls)


@pytest.mark.parametrize("unlinked", [
    {},
    {"contracts": {"label": RID, "rules": ["R2:1"]}},
    {"contracts": {"label": "合同", "fields": {"channel": {"label": RID}}, "note": RID}},
])
def test_unlinked_answer_gets_one_new_candidate(monkeypatch, unlinked):
    first = {"datasets": unlinked, "checks": []}
    corrected = {"datasets": {"contracts": {"label": "合同", "rules": [RID]}}, "checks": []}
    submit(monkeypatch, task(), first, corrected)


def test_second_omission_is_returned_unchanged_for_server_validation(monkeypatch):
    first = {"datasets": {}, "checks": []}
    second = {"datasets": {"contracts": {"label": "待核对的合同", "rules": ["R3:1"]}}, "checks": []}
    submit(monkeypatch, task(), first, second)


@pytest.mark.parametrize("candidate", [
    {"datasets": {"contracts": {"rules": [RID]}}, "checks": []},
    {"datasets": {"contracts": {"fields": {"channel": {"rules": [RID]}}}}, "checks": []},
    {"datasets": {}, "checks": [], "source_checks": {RID: {"kind": "policy_table_index", "quote": RULE["quote"]}}},
    {"questions": [{"text": "合同有两个登记版本，本期用哪一版？", "options": ["初版", "修订版"]}]},
])
def test_existing_link_or_explicit_business_question_needs_no_retry(monkeypatch, candidate):
    submit(monkeypatch, task(), candidate)


@pytest.mark.parametrize("existing", [
    {"sources": ["S1"], "rules": [RID]},
    {"sources": ["S1"], "fields": {"channel": {"rules": [RID]}}},
    {"sources": ["S1"], "physical_bindings": [{"sheet": "S1", "rules": [RID]}]},
])
def test_no_rebinding_of_previously_bound_sources(monkeypatch, existing):
    submit(monkeypatch, task(bound={"sales": existing}), {"datasets": {}, "checks": []})


@pytest.mark.parametrize("name", ["scope_mapping", "reference_mapping/review_facets/global", "adaptive/rules/local"])
def test_no_answer_reminder_outside_reference_authoring(monkeypatch, name):
    submit(monkeypatch, task(name), {"datasets": {}, "checks": []})


def test_ordinary_source_rules_do_not_trigger_answer_retry(monkeypatch):
    ordinary = {**RULE, "id": "R17:1", "unit": "R17", "source": {"file": "制度", "where": "第1行"}}
    submit(monkeypatch, task(rules={ordinary["id"]: ordinary}), {"datasets": {}, "checks": []})


def test_scope_must_bind_real_population_including_document_scope(monkeypatch):
    rid = "R7:1"
    choice = {**RULE, "id": rid, "quote": "只计直营门店", "phase": "scope_mapping"}
    node = task("scope_mapping", rules={rid: choice, RID: RULE})
    first = {"datasets": {"stores": {"label": rid}}, "population": {"rules": []}}
    good = {"datasets": {"stores": {}}, "population": {"rules": [rid]}}
    submit(monkeypatch, node, first, good)
    submit(monkeypatch, node, good)
    submit(monkeypatch, node, {"questions": [{"text": "哪类门店属于直营？"}]})
