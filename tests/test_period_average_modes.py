"""The denominator comes from the effective clause, never a matching keyword."""
from copy import deepcopy
from decimal import Decimal, localcontext

from hypothesis import given, settings, strategies as st
import pytest

from bonus_agent.adaptive_compiler import _compile_prefix, _empty_fragment, source_period_averages
from bonus_agent.adaptive_history import history_axes, prepare_history_contract
from bonus_core.engine.adaptive import ProgramError
from tests.test_adaptive_history_contract import fixture
from tests.test_answer_history import sample


CALENDAR = "本年截至本月的自然月数"
ACTIVE = "该门店实际有出货的月份数"
PERIODS = ["2027-03", "2027-01~2027-03"]



def explicit_currency_case(period):
    cat, inv, scope, rules = case(period, ACTIVE)
    for sheet in cat.sheets.values():
        sheet.rows[0] = tuple(s.replace('出货金额','销售金额(本位币)') for s in sheet.rows[0])
    rules['A:1']['quote'] = '按项目汇总销售金额(本位币)'
    rules['B:1']['quote'] = ('1. 月平均出货：该门店本年1月到本月的出货金额合计 ÷ '
                             '该门店实际有出货的月份数（不是期间总月数）。出货金额用实际销售额（本位币）。')
    rules['C:1'] = dict(rules['B:1'], unit='C', kind='validation',
                         quote='月平均出货、达成率依据正式制度。分别核对指标的分子、分母、期间、分组键。')
    return cat, inv, scope, rules


@pytest.mark.parametrize("period", PERIODS)
def test_full_amount_definition_reconciles_activity_months_and_audit_instruction(period):
    cat, inv, scope, rules = explicit_currency_case(period)
    result, metric, _ = values(cat, inv, scope, rules, period)
    assert result["202703","A"] == 300
    assert metric['rules'] == ['B:1']
    assert '实际出货' in metric['label']
    # Two definitions agree. Retain both rule IDs in the saved metric.
    rules['D:1'] = dict(rules['B:1'], unit='D',
                         quote='门店月平均出货按现行规则从本年1月累计至各项目所属月份，再除该门店实际有出货的月份数')
    result, metric, _ = values(cat, inv, scope, rules, period)
    assert result["202703","A"] == 300 and set(metric['rules']) == {'B:1','D:1'}


@pytest.mark.parametrize("edit", [
    ('不是期间总月数','不足3个月按3个月'), ('不是期间总月数','改按自然月数'),
    ('本位币','原币'), ('实际销售额','预算额'), ('销售额','销售额扣除退货'),
    ('。出货金额用','。只有已回款的出货金额用'), ('实际有出货','实际有付款'),
])
def test_explanation_does_not_swallow_a_change_in_basis(edit):
    cat, _, scope, rules = explicit_currency_case('2027-03')
    text = rules['B:1']['quote']
    rules['B:1']['quote'] = text.replace(*edit)
    assert text != rules['B:1']['quote']
    assert history_axes(cat, scope, rules) is None


@pytest.mark.parametrize("header", ['销售金额(原币)', '销售金额(万元)', '销售金额', '计划销售金额(本位币)'])
def test_amount_qualifier_requires_real_matching_money_column(header):
    cat, _, scope, rules = explicit_currency_case('2027-03')
    cat.sheets['S1'].rows[0] = ('月份','门店',header)
    rules['A:1']['quote'] = '按项目汇总'+header
    assert history_axes(cat, scope, rules) is None


@pytest.mark.parametrize("extra", ['分母按3个月。','分母另行核对。','本次以自然月数为准。'])
def test_other_denominator_instruction_survives_a_checklist(extra):
    cat, _, scope, rules = explicit_currency_case('2027-03')
    rules['C:1']['quote'] += extra
    assert history_axes(cat, scope, rules) is None


def test_answer_does_not_silence_an_unresolved_competing_month_definition():
    cat, scope, rules = sample()
    for i, mode in enumerate((CALENDAR, ACTIVE)):
        rules[f"other:{i}"] = dict(case("2027-03", mode)[3]["B:1"], unit="other")
    assert history_axes(cat, scope, rules) is None


@pytest.mark.parametrize("alternative", ["missing", "cancellation"])
def test_projection_equivalence_includes_eligible_zero_only_group_months(alternative):
    from bonus_agent.history_activity import describe_difference

    cat, inv, scope, rules = fixture((300, 0, 300), other=300)
    # Both files cover Jan-Mar. For A's Feb, the second file either has
    # no records, or it has two real transactions which cancel exactly.
    del cat.sheets["S3"].rows[2]
    if alternative == "cancellation":
        cat.sheets["S3"].rows.extend([("202702", "A", 12), ("202702", "A", -12)])
    scope["population"]["where"] = {"op": "in_period", "args": [{"field": "month"}]}
    with pytest.raises(ProgramError) as exc:
        compile_history(cat, inv, scope, rules, "2027-03")
    sample = exc.value.details["history_choice_example"]
    message = describe_difference(sample)
    assert "202702" in message and "A" in message and "只有零金额" in message
    assert ("没有记录" if alternative == "missing" else "正负相抵") in message
    assert "history.xlsx" in message and "alternative.xlsx" in message and "{" not in message
    # With an explicit nonzero filter, missing and zero-only are equivalent.
    if alternative == "missing":
        scope["population"]["where"] = fixture()[2]["population"]["where"]
        totals, _, proof = values(cat, inv, scope, rules, "2027-03")
        assert proof["exactly_equivalent_history_sources"] and totals["202703", "A"] == 300


def case(period, denominator, amounts=(300, 0, 300)):
    cat, inventory, scope, rules = fixture(amounts)
    if "~" in period:
        # The same raw rows are available directly, including an all-zero month.
        cat.sheets["S1"].rows[1:1] = cat.sheets["S2"].rows[1:3]
    rules["B:1"]["quote"] = rules["B:1"]["quote"].replace(ACTIVE, denominator)
    return cat, inventory, scope, rules


def compile_history(cat, inv, scope, rules, period, *, parent=None):
    ref = {"datasets": {}, "checks": []}
    binding = prepare_history_contract(cat, inv, rules, period, scope, ref, parent_period=parent)
    probe = _compile_prefix(cat, scope["datasets"], scope["population"], _empty_fragment(), period,
                            calculate=False, allow_unbound=True)
    metrics, covered = source_period_averages(cat, scope, rules, period, probe,
                                             history_period=parent, history_binding=binding)
    return binding, metrics, covered, ref


def values(cat, inv, scope, rules, period, *, parent=None):
    proof, metrics, covered, ref = compile_history(cat, inv, scope, rules, period, parent=parent)
    assert len(metrics) == 1 and covered
    mid, = metrics
    fragment = _empty_fragment()
    fragment["metrics"] = metrics
    program = _compile_prefix(cat, {**scope["datasets"], **ref["datasets"]}, scope["population"],
                              fragment, period)
    projects = program.basis()["projects"].values()
    result = {tuple(x["key_values"].values()): x["metrics"][mid] for x in projects}
    return result, metrics[mid], proof


@pytest.mark.parametrize("period", PERIODS)
@pytest.mark.parametrize("denominator,expected", [(ACTIVE, 300), (CALENDAR, 200),
    ("自然月数，不按实际有出货的月份数", 200), ("自然月数（含无出货月份）", 200)])
def test_calendar_is_the_project_month_number_and_never_the_period_end(period, denominator, expected):
    data = case(period, denominator)
    data[0].sheets["S1"].rows.extend([("202612", "A", 5000), ("202704", "A", 7000)])
    result, metric, _ = values(*data, period)
    assert result["202703", "A"] == expected
    if "~" in period:
        assert result["202701", "A"] == 300 and ("202702", "A") not in result
    if expected == 200:
        assert "自然月" in metric["label"]
        assert metric["expr"]["args"][1] == {"op": "month", "args": [{"key": "month"}]}
    else:
        assert metric["expr"]["args"][1]["query"]["aggregate"] == "count_distinct"


@pytest.mark.parametrize("period", PERIODS)
@pytest.mark.parametrize("edit", [
    ("本年1月", "本年11月"), ("本年1月", "本年十一月"), ("本年1月", "去年1月至本年1月"),
    ("本月", "本月上旬"), ("月平均", "示例：月平均"),
    ("。", "。分母不足3个月时按3个月处理。"), ("。", "，最低按一百元计。"),
    ("该门店", "该客户"), ("实际有出货", "实际有出货且已回款"),
    (ACTIVE, "不采用" + ACTIVE), (ACTIVE, "自然月数或" + ACTIVE),
    (ACTIVE, "自然月数，但不包含无出货的月份"), ("出货金额", "出货金额扣除退货后"),
])
def test_ambiguous_windows_do_not_claim_a_rule_or_generate_a_wrong_default(period, edit):
    data = case(period, ACTIVE)
    original = data[3]["B:1"]["quote"]
    data[3]["B:1"]["quote"] = original.replace(*edit)
    assert original != data[3]["B:1"]["quote"]
    proof, metrics, covered, _ = compile_history(*data, period)
    assert not proof and not metrics and not covered


@pytest.mark.parametrize("other", ["分母至少按3个月计。", "不足三个月按三个月计算。", "按自然月数重新计算。", CALENDAR])
def test_separately_extracted_counterrule_cannot_disappear(other):
    data = case("2027-03", ACTIVE)
    rule = deepcopy(data[3]["B:1"])
    rule["quote"] = rule["quote"].replace(ACTIVE, other) if other == CALENDAR else other
    data[3]["B:2"] = rule
    assert history_axes(data[0], data[2], data[3]) is None
    assert not compile_history(*data, "2027-03")[1]


def test_active_has_a_verified_zero_month_and_no_extra_material_is_required():
    cat, inv, scope, rules = case("2027-03", ACTIVE)
    cat.sheets["S1"].rows[1:1] = cat.sheets["S2"].rows[1:3]
    del cat.sheets["S2"], inv["sheets"]["S2"]
    result, metric, proof = values(cat, inv, scope, rules, "2027-03")
    assert proof["actual_months"] == ["202701", "202702", "202703"]
    assert result["202703", "A"] == 300
    del cat.sheets["S1"].rows[2]
    with pytest.raises(ProgramError) as exc:
        compile_history(cat, inv, scope, rules, "2027-03")
    assert exc.value.details["missing_months"] == ["202702"]


@pytest.mark.parametrize("period", PERIODS)
def test_calendar_in_a_current_physical_answer_rechecks_the_entire_binding(period):
    cat, scope, rules = sample(("该门店实际有出货的不同月份数", "当年截至本月的自然月数"))
    result, metric, proof = values(cat, {}, scope, rules, period)
    assert result["202703", "A"] == 130
    assert metric["owner"] == "project_policy" and proof["axes"]["denominator"] == "calendar"
    stale = deepcopy(proof)
    stale["axes"].pop("denominator")
    with pytest.raises(ProgramError):
        source_period_averages(cat, scope, rules, period, None, history_binding=stale)
    cat.quality_questions[0]["withdrawn"] = True
    assert history_axes(cat, scope, rules) is None


@settings(max_examples=15, deadline=None)
@given(first=st.integers(-999, 999), second=st.integers(-999, 999), current=st.integers(1, 999))
def test_month_modes_match_independent_aggregate_for_signed_activity(first, second, current):
    amounts = (first, second, current)
    for denominator, divisor in [(CALENDAR, 3), (ACTIVE, sum(x != 0 for x in amounts))]:
        for period in PERIODS:
            result, _, _ = values(*case(period, denominator, amounts), period)
            with localcontext() as ctx:
                ctx.prec = 40
                assert abs(result["202703", "A"] - Decimal(sum(amounts))/divisor) < Decimal("1e-29")


@pytest.mark.parametrize("answer_index,expected", [(0, 200), (1, 300)])
@pytest.mark.parametrize("period,separate", [(PERIODS[0], True), (PERIODS[0], False), (PERIODS[1], False)])
def test_unclear_zero_activity_uses_actual_example_then_only_the_current_answer(period, answer_index, expected, separate):
    from bonus_agent.history_activity import OPTIONS, question_for
    from bonus_agent.adaptive_questions import attach_question_authority
    from bonus_agent.history_window import verify_replayed_metrics
    from bonus_agent.commission_chain import canonical_business_question

    cat, inv, scope, rules = case(period, ACTIVE)
    scope["population"]["where"] = {"op": "in_period", "args": [{"field": "month"}]}
    if not separate and "~" not in period:
        cat.sheets["S1"].rows[1:1] = cat.sheets["S2"].rows[1:3]
    if separate:
        # Keep the example unique to A for the secondary source.
        cat.sheets["S2"].rows[4] = ("202702", "C", 0)
    with pytest.raises(ProgramError) as err:
        compile_history(cat, inv, scope, rules, period)
    assert err.value.details["failure_code"] == "history_zero_months"
    example = err.value.details["activity_example"]
    assert example["cell"].endswith("!C3") and example["month"] == "202702"
    payload = canonical_business_question(question_for(example, rules, err.value.rules))
    if "~" in period:
        # The earliest affected project is February. Its example cannot include March sales.
        assert "300 ÷ 1" in payload["text"] and "300 ÷ 2" in payload["text"]
    else:
        assert "600 ÷ 2" in payload["text"] and "600 ÷ 3" in payload["text"]
    assert payload["options"] == OPTIONS
    answer = OPTIONS[answer_index]
    from bonus_agent.adaptive_questions import verified_question_evidence
    cat.blocks["B"] = {**rules["B:1"]["source"], "text": rules["B:1"]["quote"]}
    q = {**payload, "id": "activity", "decision_key": "current", "answer": answer,
         "decision_owner": "coefficient_policy", "scope_fingerprint": "batch",
         "evidence": verified_question_evidence(cat, payload["source"])}
    attach_question_authority(cat, [q], "batch")
    rid = "Rans_activity:1"
    rules[rid] = dict(unit="Rans_activity", id=rid, phase="coefficient_policy", kind="policy", quote=answer)
    got, metric, proof = values(cat, inv, scope, rules, period)
    assert got["202703", "A"] == expected and rid in metric["rules"]
    assert len(got) == (4 if "~" in period else 2)
    mid = "source_period_average:main:store:month:amount"
    parts = {"coefficient_policy": {"metrics": {mid: deepcopy(metric)}}}
    verify_replayed_metrics(parts, {mid: metric})
    with pytest.raises(ProgramError):
        verify_replayed_metrics(parts, {})
    parts["coefficient_policy"]["metrics"][mid]["expr"]["args"][1] = {"num": "2"}
    with pytest.raises(ProgramError):
        verify_replayed_metrics(parts, {mid: metric})
    for changed in ({"withdrawn": True}, {"decision_owner": "roster"}, {"scope_fingerprint": "other"},
                    {"evidence": [{"ok": True, "quote": "不同条款", "file": "rules / 2"}]}):
        cat.quality_questions = [{**q, **changed}]
        with pytest.raises(ProgramError) as e:
            compile_history(cat, inv, scope, rules, period)
        assert e.value.details["failure_code"] == "history_zero_months"


@pytest.mark.parametrize("period", PERIODS)
def test_same_month_signed_cancellation_is_activity(period):
    cat, inv, scope, rules = case(period, ACTIVE, (300, -55, 300))
    scope["population"]["where"] = {"op": "in_period", "args": [{"field": "month"}]}
    if "~" not in period:
        cat.sheets["S1"].rows[1:1] = cat.sheets["S2"].rows[1:3]
    cat.sheets["S1"].rows += [("202702", "A", 55), ("202702", "A", 0), ("202704", "A", 0)]
    result, _, _ = values(cat, inv, scope, rules, period)
    assert result["202703", "A"] == 200
