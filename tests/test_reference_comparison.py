"""Exercise the same source compiler and calculation engine as the service."""
from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_compiler import validate_reference_contract
from bonus_agent.commission_sources import Sheet
from bonus_core.engine.adaptive import ProgramError
from tests.test_adaptive_program import fixture


def packet():
    cat, ds, _, plan, _ = fixture()
    main = ds['orders']
    main['fields'].update(group={'kind': 'text', 'nullable': False},
                          rate={'kind': 'number', 'unit': 'raw', 'nullable': False})
    for source in main['sources']:
        source['columns'].update(group='E', rate='F')
        sheet = cat.sheets[source['sheet']]
        for n in range(source['header_row'] - 1, len(sheet.rows)):
            sheet.rows[n] += (('责任组','倍率') if n == source['header_row'] - 1 else ('夜班', 3))
    cat.sheets['S8'] = Sheet('S8', '岗位.csv', '排班', [
        ('所属组','工单','工时（小时）','倍数','月份'),
        ('晚班','0007',-1,3,'202701'),
        ('夜班','0007',2,3,'202701'),
        ('其他','0007',0,7,'202701'),
        ('其他','0007',10,7,'202612'),
        ('晚班','0008',2,3,'202701'),
    ])
    inventory = {'sheets': {n: {'kind': 'data'} for n in cat.sheets}}
    scope = {'datasets': {'orders': main}, 'population': deepcopy(plan['population'])}
    scope['population']['keys'] = ['agreement', 'month']
    def clause(rid, quote):
        return {'id': rid, 'unit': rid.split(':')[0], 'source': {'file': '制度', 'where': rid},
                'phase': 'reference_mapping', 'operation': 'binding', 'level': 'source',
                'kind': 'policy', 'quote': quote, 'meaning': quote}
    rules = {f'R{i}:1': clause(f'R{i}:1', q) for i, q in enumerate([
        '当月各工单的责任组和倍率与排班明细核对一致。',
        '排班表（S8）C列工时为0的行不参与核对。',
        '晚班即夜班。',
    ], 1)}
    ref = {'label': '排班', 'fields': {k: {'kind': v, 'nullable': False} for k, v in [
        ('team','text'), ('code','id'), ('hours','number'), ('multiple','number'), ('date','month')]},
        'sources': [{'sheet': 'S8','header_row': 1, 'columns': {
            'team':'A', 'code':'B', 'hours':'C', 'multiple':'D', 'date':'E'}}],
        'grain': {'kind': 'detail','keys': [], 'duplicates': 'error', 'rules': []}, 'rules': ['R1:1']}
    op = {'dataset': 'shifts', 'by': {'code': 'agreement', 'date': 'month'},
          'pairs': {'group': 'team', 'rate': 'multiple'},
          'nonzero': {'rule': 'R2:1', 'field': 'hours'},
          'aliases': [{'field': 'team', 'from': '晚班', 'to': '夜班', 'rule': 'R3:1'}]}
    proposal = {'datasets': {'shifts': ref}, 'checks': [
        {'id':'team_verify', 'expr': {'compare_by_key': op}, 'rules': list(rules), 'message':'排班异常'}]}
    return cat, inventory, rules, '202701', scope, proposal


def test_full_reference_compiler_and_replay_are_identical():
    args = packet()
    before = deepcopy(args[4])
    events = []
    validate_reference_contract(*args, event=lambda *e: events.append(e))
    assert args[4] == before
    assert any(e[0] == 'reference_mapping/compare_by_key' for e in events)
    expr = args[-1]['checks'][0]['expr']
    assert expr['op'] == 'and' and len(expr['args']) == 2
    for comparison in expr['args']:
        a, b = comparison['args']
        assert a['query']['dataset'] == '$project'
        assert b['query']['dataset'] == 'shifts'
        assert b['query']['where'] == {'op':'ne','args':[{'field':'hours'}, 0]}
        assert b['query']['match'] == {'date': {'key':'month'}, 'code':{'key':'agreement'}}
        assert b['query']['empty'] == b['query']['nulls'] == 'error'
    frozen = deepcopy(args[-1])
    assert 'compare_by_key' not in json.dumps(frozen)
    validate_reference_contract(*args)
    assert args[-1] == frozen and args[4] == before


@pytest.mark.parametrize('row, col, value', [(1, 3, 4), (1, 0, '新班组'), (3, 2, 1), (5, 1, '0009'), (5, 2, 0)])
def test_no_discount_for_unknown_alias_negative_value_or_absent_key(row, col, value):
    args = packet()
    table = args[0].sheets['S8'].rows
    row_values = list(table[row])
    row_values[col] = value
    table[row] = tuple(row_values)
    with pytest.raises(ProgramError) as exc:
        validate_reference_contract(*args)
    assert exc.value.details.get('failure_code') in ('lookup_duplicate','lookup_empty','check_failed')


@pytest.mark.parametrize('failure', [
    'partial_key','sheet','missing_rule','conditional','wrong_column','wrong_table','wrong_field',
    'nullable_filter','wrong_alias','inverted_alias','extra_member','duplicate_id','incomplete_pair',
    'implicit_identity','no_reference_rule','non_text_alias','absent_dataset','conditional_alias'])
def test_invalid_plan_cannot_partially_expand_another_check(failure):
    args = packet()
    rules, v = args[2],args[-1]
    v['checks'].append(deepcopy(v['checks'][0]))
    check = v['checks'][1]
    check['id'] = 'second'
    op = check['expr']['compare_by_key']
    if failure=='partial_key':del op['by']['date']
    if failure=='sheet':op['dataset']='S8'
    if failure=='missing_rule':check['rules'].remove('R2:1')
    if failure=='conditional':rules['R2:1']['quote'] += '但系统工单除外'
    if failure=='wrong_column':rules['R2:1']['quote'] = 'S8表D列工时为0不参与核对。'
    if failure=='wrong_table':rules['R2:1']['quote'] = 'S2表C列工时为0不参与核对。'
    if failure=='wrong_field':op['nonzero']['field']='multiple'
    if failure=='nullable_filter':v['datasets']['shifts']['fields']['hours']['nullable']=True
    if failure=='wrong_alias':op['aliases'][0]['from']='早班'
    if failure=='inverted_alias':op['aliases'][0].update({'from':'夜班','to':'晚班'})
    if failure=='extra_member':op['where']=True
    if failure=='duplicate_id':check['id']='team_verify'
    if failure=='incomplete_pair':op['pairs']={'missing':'team'}
    if failure=='implicit_identity':op['pairs']={'agreement':'code'}
    if failure=='no_reference_rule':check['rules']=[]
    if failure=='non_text_alias':op['aliases'][0]['field']='multiple'
    if failure=='absent_dataset':op.pop('dataset')
    if failure=='conditional_alias':rules['R3:1']['quote']='如果另有约定，晚班即夜班。'
    orig = deepcopy(v['checks'])
    with pytest.raises(ProgramError) as exc:
        validate_reference_contract(*args)
    assert exc.value.details['failure_code'] == 'invalid_attribute_comparison'
    assert v['checks'] == orig



@pytest.mark.parametrize("clause", [
    "排班表（S8）C列工时为0的行不参与人数统计，仍需参与责任组核对。",
    "排班表（S8）C列工时为0的行不计入奖金。",
    "并非排班表（S8）C列工时为0的行不参与核对。",
    "排班表（S8）C列工时为0的行不参与核对这句话有误。",
    "排班表（S8）C列工时为0的行不参与同工单的所属组核对。",
    "排班表（S8）C列工时为0的行不参加同工单的所属组及日薪核对。",
    "排班表（S8）C列工时为0的行不参与核对。对外协仍核对。",
])
def test_exclusion_must_apply_to_this_whole_check(clause):
    args = packet()
    args[2]["R2:1"]["quote"] = clause
    with pytest.raises(ProgramError, match="跨表属性核对"):
        validate_reference_contract(*args)


@pytest.mark.parametrize("clause", [
    "排班表（S8）C列工时为0的行不计入工资，亦不参加同工单的所属组及倍数核对。",
    "排班表（S8）C列工时为0的行不参与核对。",
])
def test_explicit_complete_exclusion(clause):
    args = packet()
    args[2]["R2:1"]["quote"] = clause
    validate_reference_contract(*args)


@pytest.mark.parametrize("case", [
    "fake_alias", "alias_width", "denied", "optional", "example", "filter_alone", "same_sheet",
    "duplicate_column", "constant", "bad_fields", "key_type", "unit", "key_nullable", "field_alias",
])
def test_compiler_refuses_self_comparison_and_unrelated_authority(case):
    from bonus_agent.reference_comparison import compile_comparisons
    cat, _, rules, _, scope, v = packet()
    ref = v["datasets"]["shifts"]
    check = v["checks"][0]
    op = check["expr"]["compare_by_key"]
    if case == "fake_alias":
        op["aliases"][0]["from"] = "晚 班"
    if case == "alias_width":
        rules["R3:1"]["quote"] = "ＡＢ即夜班"
        op["aliases"][0]["from"] = "AB"
    if case == "denied":
        rules["R1:1"]["quote"] = "两表不要求核对。"
    if case == "optional":
        rules["R1:1"]["quote"] = "如有需要，可核对两表。"
    if case == "example":
        rules["R1:1"]["quote"] = "示例：每个工单倍率核对一致。"
    if case == "filter_alone":
        check["rules"].remove("R1:1")
    if case == "same_sheet":
        ref["sources"][0]["sheet"] = scope["datasets"]["orders"]["sources"][0]["sheet"]
        op.pop("nonzero")
    if case == "duplicate_column":
        ref["sources"][0]["columns"]["team"] = "B"
    if case == "constant":
        ref["sources"][0]["columns"]["team"] = {"constant": "夜班"}
    if case == "bad_fields":
        ref["fields"] = None
    if case == "key_type":
        ref["fields"]["code"]["kind"] = "text"
    if case == "unit":
        ref["fields"]["multiple"]["unit"] = "percent"
    if case == "key_nullable":
        ref["fields"]["code"]["nullable"] = True
    if case == "field_alias":
        ref["sources"][0]["columns"]["multiple"] = "C"
    before = deepcopy(check)
    with pytest.raises(ProgramError) as error:
        compile_comparisons(cat, scope, {**scope["datasets"], **v["datasets"]}, rules, [check])
    assert error.value.details["failure_code"] == "invalid_attribute_comparison"
    assert check == before


@pytest.mark.parametrize("mistake", ["omitted", "unrelated", "negation", "other_object", "other_table", "unbound_column", "extra_attribute"])
def test_one_rule_cannot_discharge_unchecked_attributes(mistake):
    args = packet()
    rules, proposal = args[2], args[-1]
    op = proposal["checks"][0]["expr"]["compare_by_key"]
    if mistake == "omitted":
        del op["pairs"]["rate"]
        rows = args[0].sheets["S8"].rows
        rows[1] = rows[1][:3] + (500,) + rows[1][4:]
    if mistake == "unrelated":
        rules["R1:1"]["quote"] = "只核对发票数量。"
    if mistake == "negation":
        rules["R2:1"]["quote"] = "否决" + rules["R2:1"]["quote"]
    if mistake == "other_object":
        rules["R2:1"]["quote"] = "排班表（S8）C列工时为0的行不参与同员工的所属组及倍数核对。"
    if mistake == "other_table":
        rules["R1:1"]["quote"] = "排班表（S6）A列所属组、D列倍数按同工单核对一致。"
    if mistake == "unbound_column":
        rules["R1:1"]["quote"] = "排班表（S8）B列所属组、D列倍数按同工单核对一致。"
    if mistake == "extra_attribute":
        rules["R1:1"]["quote"] = "当月各工单的责任组和倍率及单价与排班明细核对一致。"
    with pytest.raises(ProgramError, match="跨表属性核对"):
        validate_reference_contract(*args)


def test_targeted_physical_comparison_by_named_columns():
    args = packet()
    args[2]["R1:1"]["quote"] = "排班表（S8）A列“所属组”、D列“倍数”按同工单核对一致。"
    validate_reference_contract(*args)
    assert args[-1]["checks"][0]["expr"]["op"] == "and"


@pytest.mark.parametrize("bad", [{}, "", None, False, 0, [[]], [None], ["check"]])
def test_bad_checks_container_never_disappears_during_normalization(bad):
    args = packet()
    ref = args[-1]
    ref["checks"] = deepcopy(bad)
    ref["datasets"]["shifts"]["rules"] = list(args[2])
    with pytest.raises(ProgramError, match="检查项") as exc:
        validate_reference_contract(*args)
    assert exc.value.owner == "reference_mapping"
    assert ref["checks"] == bad


@pytest.mark.parametrize("bad", [None, {}, [], "Z", 9])
def test_malformed_reference_column_gives_actionable_field_error(bad):
    args = packet()
    args[-1]["datasets"]["shifts"]["sources"][0]["columns"]["team"] = bad
    with pytest.raises(ProgramError, match="team") as exc:
        validate_reference_contract(*args)
    assert exc.value.owner == "reference_mapping"
    assert "S8" in str(exc.value)


@pytest.mark.parametrize("bad", [None, {}, "R1:1", [None]])
def test_invalid_dataset_rules_are_rejected_before_cross_sheet_binding(bad):
    args = packet()
    args[-1]["datasets"]["shifts"]["rules"] = bad
    with pytest.raises(ProgramError, match="shifts") as exc:
        validate_reference_contract(*args)
    assert exc.value.owner == "reference_mapping"


def test_instructions_only_offer_shorthand_for_supported_clauses():
    from bonus_agent.reference_comparison import comparison_help
    rules = packet()[2]
    assert "compare_by_key" in comparison_help(rules)
    rules["R1:1"]["quote"] = "请按财务期末时点核对余额，不要按录入日。"
    assert comparison_help(rules) == ""
    rules["R1:1"]["quote"] = "排班表（S8）A列“所属组”、D列“倍数”按同工单核对一致。"
    assert "compare_by_key" in comparison_help(rules)
    rules["R1:1"]["phase"] = "roster"
    assert comparison_help(rules) == ""


@pytest.mark.parametrize("placement", ["check", "expr"])
def test_comparison_modifier_paths_preserve_actual_check(placement):
    expected = packet()
    validate_reference_contract(*expected)
    args = packet()
    check = args[-1]["checks"][0]
    parent = check if placement == "check" else check["expr"]
    parent["aliases"] = check["expr"]["compare_by_key"].pop("aliases")
    validate_reference_contract(*args)
    assert args[-1]["checks"] == expected[-1]["checks"]


@pytest.mark.parametrize("fault", ["multiple", "conflict", "empty", "other"])
def test_ambiguous_comparison_options_rejected_without_mutating(fault):
    args = packet()
    check = args[-1]["checks"][0]
    spec = check["expr"]["compare_by_key"]
    check["aliases"] = deepcopy(spec["aliases"])
    if fault == "conflict":
        check["aliases"][0]["from"] = "白班"
    if fault == "empty":
        del spec["aliases"]
        check["aliases"] = []
    if fault == "other":
        del spec["aliases"]
        check["expr"]["where"] = True
    before = deepcopy(check)
    with pytest.raises(ProgramError):
        validate_reference_contract(*args)
    assert check == before


def _reaffirmed():
    cat, inv, rules, period, scope, v = packet()
    ds = v["datasets"]["shifts"]
    source = ds["sources"][0]
    # Neither sheet literally says 月份. Only the cited rule supplies this name.
    sheet = cat.sheets[source["sheet"]]
    sheet.rows[0] = (*sheet.rows[0][:-1], "Period")
    scope["population"]["rules"] = ["R4:1"]
    rules["R4:1"] = dict(rules["R1:1"], id="R4:1", unit="R4", quote="按月份和工单作为核对键。", phase="scope_mapping")
    uid = "Rans_shift"
    statement = "排班表（S8）C列工时为0的行不参加同工单的所属组及倍数核对"
    extra = "比较有效明细的A列所属组与D列倍数"
    answer = statement + "。本批排班表按B列工单、E列月份对应交易同一工单，" + extra + "，晚班与夜班同义。"
    cat.blocks[uid] = {"text": answer, "file": "答复", "where": "shift",
                       "authority": {"id": "shift", "kind": "question_answer", "value": answer}}
    for index, quote in enumerate([statement, extra], 1):
        rid = uid + ":" + str(index)
        rules[rid] = dict(rules["R1:1"], unit=uid, id=rid, quote=quote, meaning=quote,
                          source={"file": "答复", "where": "shift"})
    source["skip"] = [{"column": "C", "values": [0], "reason": "零工时不核对", "rules": [uid + ":1"]}]
    check = v["checks"][0]
    check["rules"] = ["R1:1", "R3:1", uid + ":2"]
    check["aliases"] = check["expr"]["compare_by_key"].pop("aliases")
    del check["expr"]["compare_by_key"]["nonzero"]
    return cat, scope, {**scope["datasets"], **v["datasets"]}, rules, v["checks"]


def test_exact_answer_supplement_retains_all_citations_and_compiles_once():
    from bonus_agent.reference_comparison import compile_comparisons
    args = _reaffirmed()
    check = args[-1][0]
    old = list(check["rules"])
    assert len(compile_comparisons(*args)) == 1
    assert check["rules"] == old and "aliases" not in check
    assert check["expr"]["op"] == "and" and len(check["expr"]["args"]) == 2
    assert compile_comparisons(*args) == []


@pytest.mark.parametrize("issue", ["stale", "changed", "false_key", "different_alias", "wrong_table",
                                    "new_scope", "ambiguous", "no_filter", "wrong_filter", "partial"])
def test_distinct_or_insufficiently_proved_supplement_rejected(issue):
    from bonus_agent.reference_comparison import compile_comparisons
    args = _reaffirmed()
    cat, scope, ds, rules, checks = args
    block = cat.blocks["Rans_shift"]
    if issue == "stale":
        block["superseded_entirely"] = True
    if issue == "changed":
        block["authority"]["value"] = "未确认"
    for mode, old, new in [("false_key","B列工单","C列工单"), ("different_alias","晚班与夜班同义","早班与夜班同义"),
                            ("wrong_table", "S8", "S1"), ("new_scope","本批排班表","若为一组，本批排班表"),
                            ("ambiguous","比较有效明细","不再比较有效明细"),("partial","与D列倍数","")]:
        if issue == mode:
            block["authority"]["value"] = block["text"] = block["text"].replace(old,new)
            for rid, item in rules.items():
                if rid.startswith("Rans_"):
                    item["quote"] = item["quote"].replace(old, new)
    if issue == "no_filter":
        ds["shifts"]["sources"][0].pop("skip")
    if issue == "wrong_filter":
        ds["shifts"]["sources"][0]["skip"][0]["column"] = "D"
    before = deepcopy(checks)
    with pytest.raises(ProgramError):
        compile_comparisons(*args)
    assert checks == before


def test_ambiguous_month_or_unrelated_period_does_not_prove_key():
    from bonus_agent.reference_comparison import compile_comparisons
    for multiple in (True, False):
        args = _reaffirmed()
        _, scope, _, rules, _ = args
        if multiple:
            main = scope["datasets"][scope["population"]["dataset"]]
            other = next(k for k in scope["population"]["keys"] if main["fields"][k]["kind"] != "month")
            main["fields"][other]["kind"] = "month"
        else:
            rules["R4:1"]["quote"] = "仅限当前月份"
        with pytest.raises(ProgramError):
            compile_comparisons(*args)


@pytest.mark.parametrize("negative", ["", "true_conflict", "partial_key"])
def test_unscoped_unique_trial_requires_every_key_and_every_object(negative):
    from bonus_agent.reference_keys import actionable_lookup_evidence
    from bonus_agent.adaptive_diagnostics import model_repair_plan
    args = packet()
    validate_reference_contract(*args)
    cat = args[0]
    # One agreement belongs to a different team in both tables.
    original = cat.sheets['S1'].rows[2]
    cat.sheets['S1'].rows[2] = (*original[:-2], "早班", 3)
    cat.sheets["S8"].rows[5] = ("早班" if negative != "true_conflict" else "错组",
                               "0008", 2, 3, "202701")
    left, right = args[-1]["checks"][0]["expr"]["args"][0]["args"]
    left["query"]["dataset"] = "orders"
    if negative == "partial_key":
        del right["query"]["match"]["date"]
    copy = deepcopy(left)
    with pytest.raises(ProgramError) as exc:
        validate_reference_contract(*args)
    detail = exc.value.details
    assert left == copy
    if negative:
        assert "object_scope_trial" not in detail
        return
    assert detail["object_scope_trial"]["verified_objects"] == 2
    assert actionable_lookup_evidence(detail)
    card = model_repair_plan(exc.value.diagnostic())
    assert "$project" in card["repair_steps"][0] and "2" in card["repair_steps"][0]
