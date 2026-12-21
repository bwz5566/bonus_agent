"""Only exact answer-backed source evidence may be shared across the two source stages."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.adaptive_rules import coverage
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.explicit_source_binding import attach_explicit_bindings


DIRECT = "取《车间日报》加工记录表（S42）B列工序、D列求和项:产量(件)。"
PER_ITEM = "按《车间日报》加工记录（S42）C列“班别”逐工单读取，D列为件产量。"


def example(*quotes):
    cat = Catalog([])
    cat.sheets["S42"] = Sheet("S42", "车间日报 (3).xlsx", "加工记录", [
        ("工号", "工序", "班别", "求和项:产量(件)"), ("009", "质检", "晚班", 5)])
    fields = {"id": {"kind": "id"}, "phase": {"kind": "text", "rules": ["P:1"]},
              "shift": {"kind": "text"}, "qty": {"kind": "number"}}
    source = {"sheet": "S42", "columns": dict(zip(fields, "ABCD")), "header_row": 1}
    ds = {"fields": fields, "sources": [source], "rules": ["P:1"],
          "grain": {"kind": "detail", "keys": ["id"], "rules": ["P:1"]}}
    scope = {"datasets": {"lines": ds}, "population": {"dataset": "lines", "keys": ["id"],
             "where": {"op": "ne", "args": [{"field": "qty"}, 0]}, "rules": ["P:1"]}}
    rules = {"P:1": {"quote": "工号相同，归为一个工单", "phase": "scope_mapping"}}
    questions = [{"id": f"ans{i}", "answer": "已核对。" + quote, "decision_owner": "project_policy",
                  "decision_type": "binding", "decision_key": f"proof{i}",
                  "scope_fingerprint": "batch", "evidence": [{"ok": True}]} for i, quote in enumerate(quotes)]
    units = attach_question_authority(cat, questions, "batch")
    for uid, quote in zip(units, quotes):
        item = cat.blocks[uid]
        rid = uid + ":2"
        rules[rid] = {"id": rid, "unit": uid, "quote": quote, "phase": "reference_mapping",
                      "kind": "table", "level": "source", "operation": "binding",
                      "source": {"file": item["file"], "where": item["where"]}}
    return cat, scope, rules


def test_actual_field_evidence_idempotent_reversible_and_shareable():
    cat, scope, rules = example(PER_ITEM, DIRECT)
    original = deepcopy(scope)
    prior = scope["datasets"]
    links = attach_explicit_bindings(cat, scope, rules)
    assert prior == original["datasets"]
    assert len(links) == 2
    assert links[0]["fields"]["qty"]["direct_witness"] == "Rans_ans1:2"
    assert links[1]["fields"]["phase"]["previous_rules"] == ["P:1"]
    assert scope["datasets"]["lines"]["fields"]["qty"]["rules"] == ["Rans_ans0:2", "Rans_ans1:2"]
    assert attach_explicit_bindings(cat, scope, rules) == []
    coverage(rules, {"scope_mapping": scope}, phases=["reference_mapping"])
    for link in reversed(links):
        for key, evidence in link["fields"].items():
            field = scope["datasets"][link["dataset"]]["fields"][key]
            if evidence["previous_rules"] is None:
                del field["rules"]
            else:
                field["rules"] = evidence["previous_rules"]
    assert scope == original


@pytest.mark.parametrize("phrase", [
    DIRECT.replace("D列", "C列"), DIRECT.replace("D列", "B列"), DIRECT.replace("列工序", "列工"),
    DIRECT.replace("产量(件)", "产量"), DIRECT.replace("工序", "工序2"), DIRECT.replace("S42", "S41"),
    DIRECT.replace("车间日报", "错表"), DIRECT.replace("加工记录", "错页"),
    DIRECT[:-1] + "，再匹配另一张表。", DIRECT[:-1] + "，其中产量为零的行不取。",
    "若没有退货，" + DIRECT, "例如" + DIRECT, "不" + DIRECT, DIRECT[:-1] + "，或用另一列。",
    DIRECT.replace("工序", "工序和Z列工号"), DIRECT.replace("B列工序", "B列"),
    PER_ITEM,  # The qualified pivot caption is not a standalone alias.
])
def test_not_even_partial_coverage_for_ambiguous_clauses(phrase):
    cat, scope, rules = example(phrase)
    before = deepcopy(scope)
    assert not attach_explicit_bindings(cat, scope, rules)
    assert scope == before


@pytest.mark.parametrize("fault", [
    "superseded", "lost_evidence", "wrong_batch", "withdrawn", "forged", "not_bound", "not_a_rule", "negative_fragment",
    "formula", "ambiguous_title", "duplicate_heading", "multiple_views",
    "ambiguous_column", "partial_projection", "not_an_answer", "multiple_files",
])
def test_missing_physical_or_authority_evidence_is_never_auto_attached(fault):
    cat, scope, rules = example(DIRECT)
    ds = scope["datasets"]["lines"]
    rule = rules["Rans_ans0:2"]
    if fault == "superseded":
        cat.blocks["Rans_ans0"]["superseded_entirely"] = True
    elif fault == "lost_evidence":
        cat.quality_questions[0]["evidence"] = []
    elif fault == "wrong_batch":
        cat.quality_scope = "new"
    elif fault == "withdrawn":
        cat.quality_questions[0]["withdrawn"] = True
    elif fault == "forged":
        rule["quote"] = DIRECT.replace("B列工序", "A列工号")
    elif fault == "not_bound":
        ds["sources"][0]["columns"]["phase"] = "G"
    elif fault == "not_a_rule":
        rule["operation"] = "validation"
    elif fault == "negative_fragment":
        cat, scope, rules = example("不要" + DIRECT)
        rules["Rans_ans0:2"]["quote"] = DIRECT
    elif fault == "formula":
        rule["formula"] = "x+y"
    elif fault == "ambiguous_title":
        cat.sheets["S43"] = Sheet("S43", "车间日报 (3).xlsx", "加工记录表", [])
    elif fault == "duplicate_heading":
        cat.sheets["S42"].rows[0] += ("工序",)
    elif fault == "multiple_views":
        scope["datasets"]["shadow"] = deepcopy(ds)
    elif fault == "ambiguous_column":
        ds["sources"][0]["columns"]["shift"] = "B"
    elif fault == "partial_projection":
        ds["sources"][0]["skip"] = [{"column": "A", "values": ["009"]}]
    elif fault == "not_an_answer":
        cat.blocks.clear()
    elif fault == "multiple_files":
        cat.sheets["S99"] = Sheet("S99", "车间日报.xlsx", "其他", [])
    before = deepcopy(scope)
    assert not attach_explicit_bindings(cat, scope, rules)
    assert scope == before


@pytest.mark.parametrize("fault", ["grain", "identity", "other_unit", "competing_alias"])
def test_qualified_caption_requires_exact_same_column_and_unit_of_observation(fault):
    cat, scope, rules = example(DIRECT, PER_ITEM)
    if fault == "grain":
        scope["datasets"]["lines"]["grain"]["keys"] = []
    elif fault == "identity":
        rules["P:1"]["quote"] = "工号相同，归为一个员工"
    elif fault == "other_unit":
        cat, scope, rules = example(DIRECT, PER_ITEM.replace("件产量", "吨产量"))
    elif fault == "competing_alias":
        cat.sheets["S42"].rows[0] += ("件产量",)
    links = attach_explicit_bindings(cat, scope, rules)
    assert [proof["rule"] for proof in links] == ["Rans_ans0:2"]
    assert "rules" not in scope["datasets"]["lines"]["fields"]["shift"]


def test_approved_container_or_unscoped_input_is_left_untouched():
    cat, scope, rules = example(DIRECT)
    scope["receipt"] = {"status": "PASS"}
    before = deepcopy(scope)
    assert not attach_explicit_bindings(cat, scope, rules)
    assert scope == before


def test_single_named_field_does_not_claim_other_columns_or_neighbouring_rules():
    cat, scope, rules = example("读取《车间日报》加工记录（S42）C列班别。", "取《车间日报》加工记录（S42）C列班别，排除缺勤。")
    proof = attach_explicit_bindings(cat, scope, rules)
    assert [x["rule"] for x in proof] == ["Rans_ans0:2"]
    assert set(proof[0]["fields"]) == {"shift"}
    assert proof[0]["fields"]["shift"]["cell"] == "C1"


@pytest.mark.parametrize("caveat", ["上述仅为示例。", "以上作废。", "待确认。", "请撤回。"])
def test_qualified_answer_as_a_whole_is_not_auto_linked(caveat):
    cat, scope, rules = example(DIRECT)
    q = cat.quality_questions[0]
    q["answer"] += caveat
    block = cat.blocks["Rans_ans0"]
    block["authority"]["value"] = block["text"] = q["answer"]
    assert not attach_explicit_bindings(cat, scope, rules)


def test_negated_grouping_cannot_authorize_individual_read():
    cat, scope, rules = example(DIRECT, PER_ITEM)
    rules["P:1"]["quote"] = "切勿将工号相同，归为一个工单"
    changes = attach_explicit_bindings(cat, scope, rules)
    assert [c["rule"] for c in changes] == ["Rans_ans0:2"]


def test_null_evidence_is_ignored():
    cat, scope, rules = example(DIRECT)
    cat.quality_questions[0]["evidence"] = None
    assert not attach_explicit_bindings(cat, scope, rules)


@pytest.mark.parametrize("change", ["none", "answer", "column", "citation", "heading", "receipt"])
def test_physical_evidence_is_rebuilt_from_independent_current_inputs(change):
    from bonus_agent.explicit_source_binding import physical_answer_evidence, verify_physical_answer_evidence
    from bonus_core.engine.adaptive import ProgramError

    cat, scope, rules = example(DIRECT, PER_ITEM)
    attach_explicit_bindings(cat, scope, rules)
    saved = {"physical_answer_evidence": physical_answer_evidence(cat, scope, rules)}
    assert len(saved["physical_answer_evidence"]) == 2
    ds = scope["datasets"]["lines"]
    if change == "answer":
        cat.quality_questions[0]["withdrawn"] = True
    if change == "column":
        ds["sources"][0]["columns"].update(phase="C", shift="B")
    if change == "citation":
        ds["fields"]["qty"]["rules"].remove("Rans_ans1:2")
    if change == "heading":
        cat.sheets["S42"].rows[0] = ("工号", "工序", "其他类别", "求和项:产量(件)")
    if change == "receipt":
        saved["physical_answer_evidence"]["Rans_ans1:2"]["fields"]["qty"]["cell"] = "Q3"
    old = deepcopy(scope)
    verify_physical_answer_evidence(cat, scope, rules, {})
    if change == "none":
        verify_physical_answer_evidence(cat, scope, rules, saved)
    else:
        with pytest.raises(ProgramError, match="取数位置"):
            verify_physical_answer_evidence(cat, scope, rules, saved)
    assert scope == old
