"""Synthetic source-to-engine checks for conditional holds on original order states."""
from copy import deepcopy
from decimal import Decimal

import pytest

from bonus_agent.adaptive_compiler import AdaptiveCompiler, _compile_prefix, _empty_fragment, source_reference_adjustments
from bonus_agent.adaptive_paired_category import actual_paired_source_contracts, membership_pair_branches
from bonus_agent.adaptive_rules import literal_branch_pair
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.reconciled_status import PREFIX, reconciled_condition, verify_saved
from bonus_core.engine.adaptive import ProgramError


PERIOD = "2027-03"


def example(*, reverse=False, token="回款"):
    cat = Catalog([])
    amount = "结算金额(本位币)"
    total = "求和项:" + amount
    paid, due = "已" + token, "未" + token
    notice = f"合同存在{due}，整个合同冻结奖励"
    # Two contracts in the same store and a repeated contract in another store.
    cat.sheets["S4"] = Sheet("S4", "项目.xlsx", "当月汇总", [
        ("月份", "门店", "合同号", total), ("202703", "东", "A", 100),
        ("202703", "东", "B", 40), ("202703", "西", "A", -20),
        ("202702", "东", "B", 10)])
    cat.sheets["S7"] = Sheet("S7", "业务.xlsx", "逐笔", [
        (token + "状态", "合同号", "门店", amount, "月份"),
        (paid, "A", "东", 60, "202703"), (due, "A", "东", 40, "202703"),
        (due, "B", "东", 0, "202703"), (paid, "B", "东", 40, "202703"),
        (due, "A", "西", -20, "202703"), (due, "B", "东", 10, "202702")])
    cat.sheets["S5"] = Sheet("S5", "月末台账.xlsx", "冻结", [
        (total, due, "门店", "月份", "合同号", notice),
        (40, due, "东", "202703", "A"), (-20, due, "西", "202703", "A"),
        (10, due, "东", "202702", "B")])

    def relation(sheet, columns, unique=False):
        fields = {key: {"kind": kind, "nullable": False} for key, (_, kind) in columns.items()}
        return {"label": sheet, "fields": fields, "rules": [],
                "sources": [{"sheet": sheet, "header_row": 1,
                             "columns": {k: c for k, (c, _) in columns.items()}}],
                "grain": {"kind": "unique" if unique else "detail",
                          "keys": list(fields) if unique else [], "duplicates": "error"}}

    ledger = relation("S4", {"period": ("A", "month"), "shop": ("B", "text"),
                             "contract": ("C", "id"), "amount": ("D", "money")})
    ledger["fields"]["amount"]["rules"] = ["Z"]
    # Deliberately bind keys alone. The amount and status columns must be
    # independently attested by the physical headers on both reference sheets.
    orders = relation("S7", {"order_id": ("B", "id"), "store": ("C", "text"), "date": ("E", "month")})
    holds = relation("S5", {"site": ("C", "text"), "month": ("D", "month"), "doc": ("E", "id")}, True)
    pop = {"dataset": "ledger", "keys": ["period", "shop", "contract"], "rules": ["Z"],
           "where": {"op": "and", "args": [{"op": "in_period", "args": [{"field": "period"}]},
                                             {"op": "ne", "args": [{"field": "amount"}, 0]}]}}
    scope = {"population": pop, "datasets": {"ledger": ledger}}
    parts = [f"合同订单存在{due}，冻结金额=合同总额", f"合同订单全部{paid}，冻结金额=合同总额*折扣率"]
    quote = "；".join(reversed(parts) if reverse else parts)
    rules = {"Z": {"phase": "scope_mapping", "quote": "结算金额为0，不计算"},
             "F": {"phase": "hold_policy", "quote": quote, "paired_formula": literal_branch_pair(quote)},
             "H": {"phase": "hold_policy", "quote": notice, "source": {"file": "月末台账.xlsx", "where": "冻结!F1"}}}
    return cat, scope, {"ledger": ledger, "orders": orders, "holds": holds}, rules


def reconcile(cat, scope, datasets, rules, period=PERIOD):
    program = _compile_prefix(cat, datasets, scope["population"], _empty_fragment(),
                              period, calculate=False, allow_unbound=True)
    return reconciled_condition(cat, scope, datasets, rules, program)


@pytest.mark.parametrize("reverse,token", [(False, "回款"), (True, "付款")])
@pytest.mark.parametrize("reorder", [True, False])
def test_real_engine_handles_mixed_orders_negative_and_zero_rows_and_reordered_keys(reverse, token, reorder):
    cat, scope, datasets, rules = example(reverse=reverse, token=token)
    if reorder:
        sheet = cat.sheets["S7"]
        sheet.rows[:] = [(value, doc, shop, state, month) for state, doc, shop, value, month in sheet.rows]
        sheet.rows[1:3] = reversed(sheet.rows[1:3])
    original = deepcopy((scope, datasets, rules))
    result = reconcile(cat, scope, datasets, rules)
    assert result and reconcile(cat, scope, datasets, rules) == result
    assert (scope, datasets, rules) == original
    mid, metric, evidence = result
    assert evidence["incomplete_index"] == int(reverse)
    assert evidence["matched"] == 2
    assert evidence["status_evidence"]["mixed_objects"] == 1
    assert evidence["status_evidence"]["status_column"] == ("D" if reorder else "A")
    frag = _empty_fragment()
    frag["metrics"][mid] = metric
    program = _compile_prefix(cat, datasets, scope["population"], frag, PERIOD, allow_unbound=True)
    observed = {(p["key_values"]["shop"], p["key_values"]["contract"]): p["metrics"][mid]
                for p in program.basis()["projects"].values()}
    assert observed == {("东", "A"): True, ("东", "B"): False, ("西", "A"): True}


def test_period_controls_membership_without_losing_the_same_key_in_another_month():
    cat, scope, datasets, rules = example()
    period = "2027-02~2027-03"
    mid, metric, evidence = reconcile(cat, scope, datasets, rules, period)
    assert evidence["matched"] == 3
    frag = _empty_fragment()
    frag["metrics"][mid] = metric
    data = _compile_prefix(cat, datasets, scope["population"], frag, period, allow_unbound=True).basis()
    assert {p["key_values"]["period"]: p["metrics"][mid] for p in data["projects"].values()
            if p["key_values"]["contract"] == "B"} == {"202702": True, "202703": False}


@pytest.mark.parametrize("source", ["S4", "S5"])
def test_decimal_storage_noise_is_allowed_without_editing_the_original_amount(source):
    cat, scope, datasets, rules = example()
    if source == "S4":
        cat.sheets[source].rows[1] = ("202703", "东", "A", Decimal("100.00000001"))
    else:
        cat.sheets[source].rows[1] = (Decimal("39.99999999"), "未回款", "东", "202703", "A")
    original = deepcopy(cat.sheets[source].rows)
    assert reconcile(cat, scope, datasets, rules)
    assert cat.sheets[source].rows == original


@pytest.mark.parametrize("fault", ["missing_status", "duplicate_status", "missing_amount", "unknown_status",
                                   "unknown_hold", "no_marker", "no_rule", "exception", "positive_only",
                                   "incomplete", "wrong_amount", "ambiguous", "cent_boundary"])
def test_incomplete_or_unproven_sources_cannot_supply_a_freeze_flag(fault):
    cat, scope, datasets, rules = example()
    orders = cat.sheets["S7"].rows
    holds = cat.sheets["S5"].rows
    if fault == "missing_status":
        orders[0] = ("订单号", *orders[0][1:])
    elif fault == "duplicate_status":
        orders[0] = (*orders[0], "回款状态")
    elif fault == "missing_amount":
        orders[0] = (*orders[0][:3], "折算金额", "月份")
    elif fault == "unknown_status":
        orders[1] = ("待查", *orders[1][1:])
    elif fault == "unknown_hold":
        holds[1] = (40, "争议中", *holds[1][2:])
    elif fault == "no_marker":
        holds[0] = holds[0][:-1]
    elif fault == "no_rule":
        scope["population"]["rules"].clear()
    elif fault == "exception":
        rules["E"] = {"phase": "hold_policy", "quote": "未回款但未到期时豁免"}
    elif fault == "positive_only":
        scope["population"]["where"]["args"][1]["op"] = "gt"
    elif fault == "incomplete":
        del orders[4]
    elif fault == "wrong_amount":
        holds[1] = (41, *holds[1][1:])
    elif fault == "ambiguous":
        datasets["other_orders"] = deepcopy(datasets["orders"])
    elif fault == "cent_boundary":
        orders[2] = (*orders[2][:3], Decimal("40.00499999"), "202703")
        cat.sheets["S4"].rows[1] = ("202703", "东", "A", Decimal("100.00499999"))
        holds[1] = (Decimal("40.005"), *holds[1][1:])
    assert reconcile(cat, scope, datasets, rules) is None


@pytest.mark.parametrize("conflict", ["missing", "extra", "swapped"])
def test_complete_but_disagreeing_status_sets_require_a_material_decision(conflict):
    cat, scope, datasets, rules = example()
    holds = cat.sheets["S5"].rows
    if conflict == "missing":
        del holds[1]
    elif conflict == "extra":
        holds.append((40, "未回款", "东", "202703", "B"))
    else:
        # Same count and same amount as before, but a different contract.
        holds[1] = (40, "未回款", "东", "202703", "B")
    with pytest.raises(ProgramError) as exc:
        reconcile(cat, scope, datasets, rules)
    assert exc.value.kind == "material"
    info = exc.value.details["actual_membership_evidence"]
    assert info["difference_count"] == (2 if conflict == "swapped" else 1)
    detail = info["different_examples"][0]
    # Cite the actual non-zero order. The first row for the same key can
    # be paid in a mixed project, or a zero order excluded from the scope.
    assert detail["detail_source"] == ("业务.xlsx/逐笔!3" if detail["incomplete_source_status"]
                                       else "业务.xlsx/逐笔!5")


def test_missing_month_in_ledger_does_not_shrink_the_requested_period():
    cat, scope, datasets, rules = example()
    cat.sheets["S4"].rows.pop()
    assert reconcile(cat, scope, datasets, rules, PERIOD)
    assert reconcile(cat, scope, datasets, rules, "2027-02~2027-03") is None


@pytest.mark.parametrize("note", ["尾款未到期的未回款订单除外", "合同未回款但尾款未到期，按已回款处理",
                                  "三日内到期的合同照常发放", "以第二份清单为准"])
def test_unresolved_exceptions_cannot_be_silently_overridden(note):
    cat, scope, datasets, rules = example()
    cat.sheets["S5"].rows[1] = (40, "尾款未到期，未回款", "东", "202703", "A")
    rules["extra"] = {"phase": "hold_policy", "quote": note}
    assert reconcile(cat, scope, datasets, rules) is None


@pytest.mark.parametrize("fault", ["header", "duplicate", "clause", "own_status"])
def test_no_witness_on_changed_provenance_or_alternative_source(fault):
    cat, scope, datasets, rules = example()
    if fault == "header":
        rules["H"]["source"]["where"] = "冻结!E1"
    elif fault == "duplicate":
        sheet = cat.sheets["S5"]
        sheet.rows[0] += (rules["H"]["quote"],)
    elif fault == "clause":
        rules["F"]["quote"] += "，退货除外"
    else:
        sheet = cat.sheets["S4"]
        sheet.rows[0] += ("回款状态",)
        for row in range(1, len(sheet.rows)):
            sheet.rows[row] += ("已回款",)
        data = datasets["ledger"]
        data["fields"]["own"] = {"kind": "text", "nullable": False}
        data["sources"][0]["columns"]["own"] = "E"
    assert reconcile(cat, scope, datasets, rules) is None


@pytest.mark.parametrize("reverse", [True, False])
def test_adjustment_formula_and_replay_are_bound_to_the_same_physical_witness(reverse):
    cat, scope, datasets, rules = example(reverse=reverse)
    args = cat, scope, datasets, {}, rules, {}, {}
    legacy, _, prior = source_reference_adjustments(*args, period=PERIOD)
    assert not legacy and not prior
    verify_saved({}, legacy, legacy, None)
    metrics, _, proof = source_reference_adjustments(*args, period=PERIOD, reconcile_status=True)
    mid, = metrics
    assert mid.startswith(PREFIX)
    witness = proof["reconciled_order_status"]
    verify_saved(proof, metrics, metrics, witness)
    frag = _empty_fragment()
    frag["metrics"].update(metrics)
    program = _compile_prefix(cat, datasets, scope["population"], frag, PERIOD, allow_unbound=True)
    definition = rules["F"]["paired_formula"]
    def source():
        return actual_paired_source_contracts(cat, scope, datasets, metrics, {"F": definition}, rules, program)
    member = source()["F"]["membership"]
    assert member["reconciled_detail"] == witness and not member["closed_list_explicit"]
    expr = {"op": "if", "args": [{"ref": mid}, 1, 2]}
    assert membership_pair_branches(definition, expr, metrics, member)[0] == int(reverse)
    expr["args"][0] = True
    with pytest.raises(ProgramError, match="已逐项目核对"):
        membership_pair_branches(definition, expr, metrics, member)
    # Removing the witness, replacing the predicate, or losing the source
    # during replay must not turn it into a legacy contract.
    for inputs in (({}, metrics, {}, None), (proof, metrics, {}, None),
                   (proof, {}, metrics, witness), (proof, metrics, metrics, {**witness, "matched": 1})):
        with pytest.raises(ProgramError, match="无法还原"):
            verify_saved(*inputs)
    metrics[mid]["expr"] = True
    with pytest.raises(ProgramError, match="重新证明"):
        source()


@pytest.mark.parametrize("fault", ["all_customers", "different_subjects", "hidden_status", "different_list", "wrong_key"])
def test_verify_object_and_scope_before_reconciling(fault):
    cat, scope, datasets, rules = example()
    if fault == "hidden_status":
        # This is deliberately NOT mapped in the primary dataset.
        cat.sheets["S4"].rows[0] += ("回款状态",)
    elif fault == "different_list":
        notice = rules["H"]["quote"].replace("合同", "项目")
        rules["H"]["quote"] = notice
        cat.sheets["S5"].rows[0] = (*cat.sheets["S5"].rows[0][:-1], notice)
    elif fault == "wrong_key":
        for sheet in cat.sheets.values():
            sheet.rows[0] = tuple("部门" if v == "合同号" else v for v in sheet.rows[0])
    else:
        quote = rules["F"]["quote"].replace("合同订单", "客户所有合同", 2 if fault == "all_customers" else 1)
        rules["F"]["quote"] = quote
        if fault == "different_subjects":
            # The original clause parser also rejects this non-complementary
            # pair. A prior binding left over after the edit must not count.
            assert literal_branch_pair(quote) is None
        else:
            rules["F"]["paired_formula"] = literal_branch_pair(quote)
            assert rules["F"]["paired_formula"]
    assert reconcile(cat, scope, datasets, rules) is None


def test_independent_staff_roster_has_no_authority_over_payment_conditions():
    cat, scope, datasets, rules = example()
    original = reconcile(cat, scope, datasets, rules)
    rules["roster"] = {"phase": "roster", "quote": "根据本期分配名单分配岗位奖金，比例取自人员清单"}
    assert original is not None and reconcile(cat, scope, datasets, rules) == original
    rules["roster"]["quote"] += "，欠款名单内的合同正常发放"
    assert reconcile(cat, scope, datasets, rules) is None


def test_compiler_checks_holds_even_when_contract_has_no_coefficient_clause():
    cat, scope, datasets, rules = example()
    state = {}
    def fail_request(*args, **kwargs):
        pytest.fail("unexpected model call")
    compiler = AdaptiveCompiler(cat, PERIOD, fail_request, lambda *args: None, state)
    def phase():
        return compiler._compile_phase("coefficient_policy", {}, rules, {}, datasets, scope, _empty_fragment())
    metrics = phase()["metrics"]
    task = "adaptive/coefficient_policy/source_reference_adjustments"
    assert metrics and metrics == state["specs"][task]["metrics"]
    assert state["receipts"][task]["status"] == "PASS"
    del cat.sheets["S5"].rows[1]
    with pytest.raises(ProgramError, match="第3行"):
        phase()
