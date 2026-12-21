"""The financial bridge must not classify a second deduction on the same item."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_rules import literal_branch_pair, verify_paired_literal
from bonus_agent.withheld_branches import project_withheld_branches, verify_withheld_branches
from bonus_core.engine.adaptive import ProgramError


def ref(key):
    return {"ref": key}


def op(name, *args):
    return {"op": name, "args": list(args)}


def fixture(reverse=False):
    source = "订单存在未验收，暂扣金额=合同总额；订单全部已验收，暂扣金额=合同总额*扣率"
    pair = literal_branch_pair(source)
    assert pair
    rules = {
        "gross": {"phase": "hold_policy", "formula": "合同金额*费率", "quote": "合同总额 | 合同金额*费率"},
        "r": {"phase": "hold_policy", "formula": pair["expressions"][1], "paired_formula": pair, "quote": source},
        "net": {"phase": "hold_policy", "formula": "合同总额-暂扣金额", "quote": "结算额 | 合同总额-暂扣金额"},
    }
    bindings = {"gross": {"target": "gross"}, "r": {"target": "hold", "symbols": {"合同总额": ref("gross"), "扣率": ref("rate")}},
                "net": {"target": "net", "symbols": {"合同总额": ref("gross"), "暂扣金额": ref("hold")}}}
    test = op("not", ref("pending")) if reverse else ref("pending")
    yes, no = ref("gross"), op("mul", ref("gross"), ref("rate"))
    if reverse:
        yes, no = no, yes
    metrics = {
        "gross": {"expr": {"param": "total"}, "type": "number"},
        "rate": {"expr": {"param": "percentage"}, "type": "number"},
        "pending": {"expr": {"query": {"dataset": "orders", "aggregate": "exists"}}, "type": "bool", "rules": ["r"]},
        "hold": {"expr": op("if", test, yes, no), "type": "number", "rules": ["r"]},
        "net": {"expr": op("sub", ref("gross"), ref("hold")), "type": "number", "rules": ["net"]},
    }
    funding = {"total": "gross", "payable": "net", "alloc": "net", "destinations": {"hold": "暂扣"},
               "summary_digits": 2, "labels": {"total": "合同总额", "alloc": "结算额"}}
    verify_paired_literal(pair, bindings["r"], metrics["hold"]["expr"], metrics, rules, {}, rule_id="r")
    return {"metrics": metrics, "funding": funding}, bindings, rules


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("existing", [True, False])
def test_witnessed_projection_preserves_sign_and_literal_condition_order(reverse, existing):
    plan, bindings, rules = fixture(reverse)
    f = plan["funding"]
    if not existing:
        f["destinations"] = {}
    old = deepcopy(plan["metrics"])
    local = {}
    proof = project_withheld_branches(plan, bindings, rules, local)
    assert proof and set(f["destinations"]) == set(local)
    assert all(plan["metrics"][k] == v for k, v in old.items())
    for i, (mid, label) in enumerate(f["destinations"].items()):
        assert label == rules["r"]["paired_formula"]["conditions"][i ^ reverse] + " · 暂扣金额"
        assert local[mid]["expr"]["args"][0] == old["hold"]["expr"]["args"][0]
        assert local[mid]["expr"]["args"][1:] == ([0, ref("hold")] if i else [ref("hold"), 0])
    verify_withheld_branches({"withheld_branch_projection": proof}, plan["metrics"], bindings, rules, f)


@pytest.mark.parametrize("fault", ["label", "amount", "version", "missing", "extra", "predicate"])
def test_replay_recomputes_each_branch_and_labels(fault):
    plan, bindings, rules = fixture()
    m, f = plan["metrics"], plan["funding"]
    saved = {"withheld_branch_projection": project_withheld_branches(plan, bindings, rules, {})}
    a, b = f["destinations"]
    if fault == "label":
        f["destinations"][a], f["destinations"][b] = f["destinations"][b], f["destinations"][a]
    elif fault == "amount":
        m[a]["expr"]["args"][1] = ref("gross")
    elif fault == "version":
        saved["withheld_branch_projection"]["version"] = "unknown"
    elif fault == "missing":
        saved.clear()
    elif fault == "extra":
        m[a + ":other"] = deepcopy(m[a])
    else:
        m["hold"]["expr"]["args"][0] = True
    with pytest.raises(ProgramError, match="冻结原因"):
        verify_withheld_branches(saved, m, bindings, rules, f)


def test_equal_sum_is_insufficient_to_replace_an_existing_breakdown():
    plan, bindings, rules = fixture()
    m, f = plan["metrics"], plan["funding"]
    m["risk"] = {"type": "number", "expr": op("mul", ref("gross"), ref("rate"))}
    m["rest"] = {"type": "number", "expr": op("if", ref("pending"), op("sub", ref("gross"), ref("risk")), 0)}
    f["destinations"] = {"risk": "预留", "rest": "剩余部分"}
    before = deepcopy(plan)
    with pytest.raises(ProgramError) as err:
        project_withheld_branches(plan, bindings, rules, {})
    assert err.value.details["combined_offset"] == "hold" and plan == before
    rules["extra"] = {"phase": "hold_policy", "quote": "所有订单先计算预留，再按剩余部分冻结。"}
    assert project_withheld_branches(plan, bindings, rules, {}) is None and plan == before
    verify_withheld_branches({}, m, bindings, rules, f)


def test_declared_report_priority_or_unchecked_condition_is_not_overwritten():
    plan, bindings, rules = fixture()
    old = deepcopy(plan)
    rules["report"] = {"phase": "export", "quote": "请按月分别列明暂扣金额"}
    assert project_withheld_branches(plan, bindings, rules, {}) is None
    del rules["report"]
    del bindings["r"]["paired_condition"]
    assert project_withheld_branches(plan, bindings, rules, {}) is None
    assert plan == old


def test_minimal_binding_proof_survives_compilation_and_exact_engine_replay():
    from bonus_agent.adaptive_compiler import _empty_fragment, compile_inputs
    from bonus_agent.adaptive_rules import coverage
    from bonus_agent.commission_sources import Catalog, Sheet
    from bonus_agent.withheld_branches import witnessed_bindings
    from bonus_core.engine.adaptive import CalculationProgram
    from decimal import Decimal

    plan, b, r = fixture()
    source = Catalog([])
    source.sheets["S1"] = Sheet("S1", "项目.xlsx", "明细", [
        ("门店", "金额", "验收状态"), ("A", 100, "未验收"), ("B", -50, "已验收"), ("C", -10, "未验收")])
    ds = {"label": "门店", "rules": [], "fields": {
        "shop": {"kind": "id", "nullable": False}, "fee": {"kind": "money", "nullable": False},
        "status": {"kind": "text", "nullable": False}},
        "grain": {"kind": "detail", "keys": [], "duplicates": "error"},
        "sources": [{"sheet": "S1", "header_row": 1, "columns": {"shop": "A", "fee": "B", "status": "C"}}]}
    pop = {"dataset": "shops", "keys": ["shop"], "where": True, "rules": []}
    scope = {"population": pop, "datasets": {"shops": ds}}
    plan["population"] = pop
    plan["checks"] = []
    plan["funding"]["rules"] = list(r)
    metrics = plan["metrics"]
    for mid, item in metrics.items():
        item.update(owner="hold_policy", label=mid, rules=[mid if mid in ("net", "gross") else "r"])
    metrics["gross"]["expr"] = {"query": {"dataset": "$project", "aggregate": "sum", "match": {},
                                             "value": {"field": "fee"}, "nulls": "error", "empty": "error"}}
    metrics["rate"]["expr"] = {"num": "0.2"}
    metrics["pending"]["expr"] = op("gt", {"query": {"dataset": "$project", "aggregate": "count", "match": {},
        "where": op("eq", {"field": "status"}, "未验收"), "nulls": "ignore", "empty": "zero"}}, 0)
    simple = {k: {key: v[key] for key in ("target", "symbols") if key in v} for k, v in b.items()}
    combined = {**_empty_fragment(), "metrics": metrics, "formula_bindings": simple}
    checked = witnessed_bindings(source, scope, scope["datasets"], combined, r, "2027-03")
    assert "paired_condition" in checked["r"] and "paired_condition" not in simple["r"]
    proof = project_withheld_branches(plan, checked, r, {})
    assert proof
    inputs = compile_inputs(source, scope["datasets"], {}, {}, period="2027-03")
    program = CalculationProgram(inputs, plan, "2027-03")
    coverage(r, {"hold_policy": combined}, phases=["hold_policy"], required_ids={"r"}, formula_bindings=simple,
             metrics=metrics, parameters=inputs.parameters, keys=program.keys)
    verify_withheld_branches({"withheld_branch_projection": proof}, metrics, simple, r, plan["funding"])
    assert program.basis()["totals"] == {"合同总额": Decimal(40), "结算额": Decimal(-40),
                                        "订单存在未验收 · 暂扣金额": Decimal(90), "订单全部已验收 · 暂扣金额": Decimal(-10)}
