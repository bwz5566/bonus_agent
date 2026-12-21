"""An answer can span several reviewed stages. Only the full proof enables history."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import _compile_prefix, _empty_fragment, source_period_averages
from bonus_agent.adaptive_history import history_axes, prepare_history_contract
from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.explicit_source_binding import attach_explicit_bindings
from bonus_core.engine.adaptive import ProgramError


def sample(change=None, owner="project_policy"):
    cat = Catalog([])
    cat.sheets["S3"] = Sheet("S3", "经营汇总.xlsx", "月报", [
        ("门店", "出货金额", "月份"), ("A", 100, "202701"), ("A", -10, "202701"),
        ("A", 0, "202702"), ("B", 50, "202702"), ("A", 300, "202703"),
        ("B", 20, "202703"), ("B", 900, "202704"), ("A", 30, "202612")])
    fields = {k: {"kind": t, "nullable": False} for k, t in zip(("shop", "total", "period"), ("id", "money", "month"))}
    source = {"sheet": "S3", "header_row": 1, "columns": dict(zip(fields, "ABC"))}
    main = {"label": "发货", "fields": fields, "sources": [source], "rules": [],
            "grain": {"kind": "detail", "keys": [], "duplicates": "error"}}
    pop = {"dataset": "primary", "keys": ["period", "shop"],
           "where": {"op": "and", "args": [{"op": "in_period", "args": [{"field": "period"}]},
                                             {"op": "ne", "args": [{"field": "total"}, 0]}]}}
    scope = {"datasets": {"primary": main}, "population": pop}
    quotes = ["取《经营汇总》月报（S3）A列门店、B列出货金额、C列月份。",
              "按门店汇总当年一月到本月的出货金额，除以该门店实际有出货的不同月份数。", "金额为0的行不计。"]
    if change:
        quotes = [s.replace(*change) for s in quotes]
    q = {"id": "note", "answer": "".join(quotes), "scope_fingerprint": "demo", "decision_type": "binding",
         "decision_key": "monthly", "decision_owner": owner, "evidence": [{"ok": True}]}
    uid, = attach_question_authority(cat, [q], "demo")
    roles = [("reference_mapping", "source", "binding"), (owner, "primary", "calculation"),
             ("scope_mapping", "source", "population")]
    rules = {}
    for i, (quote, (phase, level, operation)) in enumerate(zip(quotes, roles), 1):
        rid = f"{uid}:{i}"
        rules[rid] = {"id": rid, "unit": uid, "quote": quote, "phase": phase, "level": level, "kind": "policy",
                      "operation": operation, "source": {"file": cat.blocks[uid]["file"], "where": "note"}}
    fields["total"]["rules"] = pop["rules"] = [uid + ":3"]
    attach_explicit_bindings(cat, scope, rules)
    return cat, scope, rules


@pytest.mark.parametrize("owner", ["coefficient_policy", "project_policy"])
@pytest.mark.parametrize("period", ["2027-03", "2027-01~2027-03"])
def test_answer_history_value_and_ownership(owner, period):
    cat, scope, rules = sample(owner=owner)
    snapshot = deepcopy((scope, rules))
    ref = {"datasets": {}, "checks": []}
    proof = prepare_history_contract(cat, {}, rules, period, scope, ref)
    assert proof and proof["dataset"] == "primary" and not proof["generated"]
    assert proof["actual_months"] == ["202701", "202702", "202703"]
    assert prepare_history_contract(cat, {}, rules, period, scope, ref) == proof
    probe = _compile_prefix(cat, scope["datasets"], scope["population"], _empty_fragment(), period, calculate=False, allow_unbound=True)
    metrics, covered = source_period_averages(cat, scope, rules, period, probe, history_binding=proof)
    mid, = metrics
    assert metrics[mid]["owner"] == owner and covered == {"Rans_note:2"}
    frag = _empty_fragment()
    frag["metrics"] = metrics
    p = _compile_prefix(cat, scope["datasets"], scope["population"], frag, period)
    found = {(r["key_values"]["period"], r["key_values"]["shop"]): r["metrics"][mid]
             for r in p.basis()["projects"].values()}
    assert found["202703", "A"] == 195 and found["202703", "B"] == 35
    if "~" in period:
        assert found["202701", "A"] == 90 and ("202702", "A") not in found
    assert (scope, rules) == snapshot
    assert prepare_history_contract(cat, {}, rules, period, scope, ref, allow_answer_history=False) is None
    assert "history_contract" not in ref


@pytest.mark.parametrize("change", [("不同月份数", "销售行数"), ("一月", "二月"), ("为0", "小于0"),
                                    ("的出货金额", "的本位币出货金额"), ("按门店", "按城市"),
                                    ("按门店", "假设按门店"), ("该门店", "该门"), ("取《", "不取《"), ("A列", "B列")])
def test_partial_or_competing_instructions_stay_with_reviewer(change):
    cat, scope, rules = sample(change)
    assert history_axes(cat, scope, rules) is None


@pytest.mark.parametrize("mutation", ["withdrawn", "other_unit", "flag", "field", "nullable", "label", "wrong_group"])
def test_requires_live_evidence_and_actual_fields(mutation):
    cat, scope, rules = sample()
    fields = scope["datasets"]["primary"]["fields"]
    if mutation == "withdrawn":
        cat.quality_questions[0]["withdrawn"] = True
    elif mutation == "other_unit":
        rules["Rans_note:2"]["unit"] = "Rans_other"
    elif mutation == "flag":
        scope["population"]["rules"] = []
    elif mutation == "field":
        fields["total"]["kind"] = "ratio"
    elif mutation == "nullable":
        fields["total"]["nullable"] = True
    elif mutation == "label":
        cat.sheets["S3"].rows[0] = ("门店", "成本", "月份")
    else:
        scope["population"]["keys"].remove("shop")
    assert history_axes(cat, scope, rules) is None


def test_zero_only_month_proves_material_coverage_without_counting_as_activity():
    cat, scope, rules = sample()
    cat.sheets["S3"].rows[4] = ("B", 0, "202702")
    proof = prepare_history_contract(cat, {}, rules, "2027-03", scope, {"datasets": {}, "checks": []})
    assert proof["actual_months"] == ["202701", "202702", "202703"]
    p = _compile_prefix(cat, scope["datasets"], scope["population"], _empty_fragment(), "2027-03",
                        calculate=False, allow_unbound=True)
    metrics, _ = source_period_averages(cat, scope, rules, "2027-03", p, history_binding=proof)
    frag = _empty_fragment()
    frag["metrics"] = metrics
    result = _compile_prefix(cat, scope["datasets"], scope["population"], frag, "2027-03").basis()
    assert sorted(r["metrics"][next(iter(metrics))] for r in result["projects"].values()) == [20, 195]


def test_extra_counterinstruction_cannot_be_dropped():
    cat, scope, rules = sample()
    block = cat.blocks["Rans_note"]
    answer = block["text"] + "最后统一按十二个月作分母。"
    block["text"] = block["active_text"] = block["authority"]["value"] = answer
    cat.quality_questions[0]["answer"] = answer
    assert history_axes(cat, scope, rules) is None


def test_broader_filter_and_missing_history_cannot_select_a_different_source():
    cat, scope, rules = sample()
    ref = {"datasets": {}, "checks": []}
    scope["population"]["where"]["args"][1]["op"] = "gt"
    assert prepare_history_contract(cat, {}, rules, "2027-03", scope, ref) is None
    scope["population"]["where"]["args"][1]["op"] = "ne"
    cat.sheets["S4"] = Sheet("S4", "备份.xlsx", "备份", list(cat.sheets["S3"].rows))
    del cat.sheets["S3"].rows[1:3]
    with pytest.raises(ProgramError) as error:
        prepare_history_contract(cat, {"sheets": {"S4": {"kind": "data"}}}, rules, "2027-03", scope, ref)
    assert error.value.details["missing_months"] == ["202701"]
