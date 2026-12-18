"""The binding action and the meaning of a clause are separate decisions."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import (
    canonicalize_reviewed_rule_proposals, prepared_rule_units, preflight_rule_candidate,
)
from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.adaptive_rules import coverage, validate_clause_chunk
from bonus_agent.adaptive_source_semantics import source_rule_review_instructions
from bonus_agent.commission_sources import Catalog
from bonus_core.engine.adaptive import ProgramError


def answer_units(text):
    cat = Catalog([])
    q = dict(id="test-binding", text="本期采用哪些参考资料？", decision_type="binding",
             decision_key="which-source", scope_fingerprint="batch", answer=text,
             decision_owner="reference_mapping", evidence=[
                 dict(kind="original_quote", file="制度 / 第2行", quote="本期另行确认", ok=True)])
    uid, = attach_question_authority(cat, [q], "batch")
    units, _ = prepared_rule_units(cat, {"sheets": {}, "unreadable": {}}, "2027-01")
    return uid, {uid: units[uid]}


def clause(quote, operation="binding", kind="policy", *, level="source"):
    return dict(quote=quote, meaning=quote, kind=kind, level=level, operation=operation)


def proposal(uid, clauses):
    return {"units": {uid: dict(disposition="operative", reason="本批来源及例外", clauses=clauses)}}


def reviewed_rules(units, draft):
    # Exercise the real clause validator and the subsequent canonical pass.
    # This proves a route for a proposed extraction, not execution or approval.
    preflight_rule_candidate(units, draft)
    extracted, _ = validate_clause_chunk(units, draft)
    _, canonical, _ = canonicalize_reviewed_rule_proposals(Catalog([]), units, draft["units"])
    assert list(extracted) == list(canonical)
    return canonical


def test_answer_guidance_distinguishes_field_binding_from_conditional_selection():
    uid, units = answer_units("按订单类别匹配计奖表，未列项目另行核实")
    before = deepcopy(units)
    prompt = source_rule_review_instructions({"units": units})
    assert "level=source、operation=binding、kind=policy" in prompt
    assert "level=primary、operation=calculation、kind=policy" in prompt
    assert "level=primary、operation=validation、kind=validation" in prompt
    assert "reference_coefficient_answer_consumer" not in prompt
    assert units == before


@pytest.mark.parametrize("mapping, exception", [
    (["按 F 列渠道和 G 列等级精确匹配。", "零售甲级使用制度第4页。", "批发甲级使用制度第6页。"], "未列组合另行核实。"),
    (["根据服务类型选择考核档位。", "上门采用现场档。", "远程采用线上档。"], "其他类型单独确认。"),
])
def test_conditional_selection_and_exception_reach_primary_calculation(mapping, exception):
    uid, units = answer_units("".join([*mapping, exception]))
    draft = proposal(uid, [*(clause(q, "calculation", level="primary") for q in mapping),
                           clause(exception, "validation", "validation", level="primary")])
    rules = reviewed_rules(units, draft)
    assert [(r["quote"], r["phase"], r["level"], r["operation"], r["kind"]) for r in rules.values()] == [
        *((q, "project_policy", "primary", "calculation", "policy") for q in mapping),
        (exception, "project_policy", "primary", "validation", "validation")]
    with pytest.raises(ProgramError) as absent:
        coverage(rules, {"project_policy": {}}, phases=["project_policy"])
    assert set(absent.value.details["missing"]) == set(rules)


def test_physical_location_in_same_answer_retains_its_own_responsibility():
    location = "从台账第3页的原始列读取产品类别。"
    selection = "类别为基础款使用普通奖励表。"
    uid, units = answer_units(location + selection)
    draft = proposal(uid, [clause(location), clause(selection, "calculation", level="primary")])
    rules = reviewed_rules(units, draft)
    assert [(r["quote"], r["phase"], r["operation"]) for r in rules.values()] == [
        (location, "reference_mapping", "binding"), (selection, "project_policy", "calculation")]


def test_unknown_foreign_keys_remain_a_data_check():
    quote = "核实名单上没有匹配到主表的工号"
    uid, units = answer_units(quote)
    saved, = reviewed_rules(units, proposal(uid, [clause(quote, "validation", "validation")])).values()
    assert (saved["phase"], saved["level"], saved["operation"]) == ("reference_mapping", "source", "validation")


def test_bare_choice_does_not_receive_conditional_routing_advice():
    uid, units = answer_units("第4页")
    prompt = source_rule_review_instructions({"units": units})
    assert "operation=binding、kind=policy" not in prompt
    assert "operation=calculation、kind=policy" not in prompt


def test_real_integrity_check_is_not_rewritten_by_its_binding_action():
    quote = "校验每个工号在名单中至多匹配一条记录"
    uid, units = answer_units(quote)
    draft = proposal(uid, [clause(quote, kind="validation")])
    saved, = reviewed_rules(units, draft).values()
    assert (saved["kind"], saved["operation"], saved["phase"]) == ("validation", "binding", "reference_mapping")


def test_unknown_page_must_not_be_interpolated():
    uid, units = answer_units("甲类使用附件一第4页；未列类别另行核实")
    with pytest.raises(ProgramError, match="引文"):
        preflight_rule_candidate(units, proposal(uid, [clause("未列类别使用附件一第4页")]))


def test_mapping_guidance_not_leaked_into_ordinary_or_proven_coefficient_packets():
    base = {"text": "甲类使用附件一第4页"}
    assert "operation=binding、kind=policy" not in source_rule_review_instructions({"units": {"R1": base}})
    uid, units = answer_units("达成率按实际档位匹配系数")
    units[uid]["reference_coefficient_answer_consumer"] = {"execution_owner": "coefficient_policy"}
    prompt = source_rule_review_instructions({"units": units})
    assert "reference_coefficient_answer_consumer" in prompt
    assert "operation=binding、kind=policy" not in prompt
    assert "operation=calculation、kind=policy" not in prompt


@pytest.mark.parametrize("mark", ["superseded_entirely", "readonly_report_answer", "role_category_alias_authority"])
def test_guidance_does_not_override_restricted_scopes(mark):
    uid, units = answer_units("输出时使用附件一第4页的原始字段")
    units[uid][mark] = True
    prompt = source_rule_review_instructions({"units": units})
    assert "operation=binding、kind=policy" not in prompt
    assert "operation=calculation、kind=policy" not in prompt
