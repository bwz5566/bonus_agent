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


def source_candidate():
    return {
        "datasets": {"orders": {
            "fields": {"rate": {}, "unit": {}},
            "sources": [{"sheet": "S12", "columns": {"rate": "AJ", "unit": "C"}}],
        }},
        "population": {"dataset": "orders", "rules": ["R1:1"]},
    }


def binding_stage():
    node = task("scope_mapping", rules={})
    node["packet"]["input"]["source_binding_requirements"] = {
        RID: {"quote": "按合同表（S12）AJ列汇率、C列结算币读取。"},
    }
    return node


def test_scope_already_reads_answer_columns_without_source_ids(monkeypatch):
    draft = source_candidate()
    revised = deepcopy(draft)
    revised["datasets"]["orders"]["rules"] = [RID]
    submit(monkeypatch, binding_stage(), draft, revised)
    submit(monkeypatch, binding_stage(), revised)
    submit(monkeypatch, binding_stage(), draft, draft)  # bounded, the service still validates it
    submit(monkeypatch, binding_stage(), {"questions": [{"text": "有两个币种，以哪个为准？"}]})


def test_address_coverage_needs_an_actual_field_or_dataset(monkeypatch):
    draft = source_candidate()
    draft["population"]["rules"] = [RID]
    draft["datasets"]["orders"]["fields"]["rate"]["rules"] = [RID]
    full = deepcopy(draft)
    full["datasets"]["orders"]["fields"]["unit"]["rules"] = [RID]
    submit(monkeypatch, binding_stage(), draft, full)
    submit(monkeypatch, binding_stage(), full)


@pytest.mark.parametrize("quote", [
    "币种按C列读取", "按S120表的AJ列和C列读取", "例如S12的AJ列，已作废",
    "按S12的AJ列和S11的C列", "选S12的AJ列或C列", "S12的A至C列",
])
def test_no_explicit_single_binding_no_extra_spend(monkeypatch, quote):
    node = binding_stage()
    node["packet"]["input"]["source_binding_requirements"][RID]["quote"] = quote
    submit(monkeypatch, node, source_candidate())


def test_never_merge_source_parts_or_duplicate_headers(monkeypatch):
    draft = source_candidate()
    source = draft["datasets"]["orders"]["sources"][0]
    source["columns"].pop("unit")
    submit(monkeypatch, binding_stage(), draft)
    draft["datasets"]["orders"]["sources"].append({"sheet": "S12", "columns": {"unit": "C"}})
    submit(monkeypatch, binding_stage(), draft)
    draft = source_candidate()
    ds = draft["datasets"]["orders"]
    ds["fields"]["alt"] = {}
    ds["sources"][0]["columns"]["alt"] = "C"
    submit(monkeypatch, binding_stage(), draft)


def test_reference_sees_exact_existing_producer_but_cannot_approve_it(monkeypatch):
    ds = source_candidate()["datasets"]["orders"]
    ds["physical_bindings"] = ds.pop("sources")
    node = task(bound={"orders": ds}, rules={RID: {**RULE, "quote": "合同表S12取AJ列及C列。"}})
    question = {"questions": [{"text": "与哪份原件核对？"}]}
    author, calls, _, _ = make_author(monkeypatch, json.dumps(question))
    assert asyncio.run(author(node, no_read)) == question
    hint = next(m["content"] for m in calls[0]["messages"] if "禁止再建" in m["content"])
    assert "禁止再建" in hint and '"AJ":"rate"' in hint and '"C":"unit"' in hint


@pytest.mark.parametrize("backend_support", [False, True])
def test_reference_checks_share_one_query_grammar(monkeypatch, backend_support):
    from bonus_agent.source_address_hints import REFERENCE_QUERY_HELP
    node = task(rules={})
    if backend_support:
        node["requirements"] += REFERENCE_QUERY_HELP
    author, calls, _, _ = make_author(monkeypatch, '{"datasets":{},"checks":[]}')
    asyncio.run(author(node, no_read))
    assert sum(m["content"].count(REFERENCE_QUERY_HELP) for m in calls[0]["messages"]) == 1
    expr, _ = json.JSONDecoder().raw_decode(REFERENCE_QUERY_HELP, REFERENCE_QUERY_HELP.index("{"))
    left, right = expr["args"]
    assert left["query"]["dataset"] == "$project" and left["query"]["match"] == {}
    assert right["query"]["match"] == {"关联列": {"key": "主键"}}
    assert all(q["query"]["duplicates"] == "identical" for q in expr["args"])


def test_query_help_does_not_expand_other_nodes(monkeypatch):
    from bonus_agent.source_address_hints import REFERENCE_QUERY_HELP
    author, calls, _, _ = make_author(monkeypatch, '{"datasets":{},"population":{}}')
    asyncio.run(author(task("scope_mapping", rules={}), no_read))
    assert all(REFERENCE_QUERY_HELP not in msg["content"] for msg in calls[0]["messages"])
