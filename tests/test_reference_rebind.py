"""A reference decision must repair the check without reauthoring other tables."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_audit import VERSION
from bonus_agent.adaptive_compiler import validate_reference_contract
from bonus_agent.commission_chain import source_binding_epoch
from bonus_agent.recovery import fingerprint
from bonus_agent.reference_trial import answered_trial
from bonus_core.engine.adaptive import ProgramError
from tests.test_reference_comparison import packet
from tests.test_reference_resume import example

TASK = "reference_mapping"


def inputs(*, accepted=True):
    old, state, cat = example(with_trial=True)
    _, inventory, _, _, _, _ = packet()
    state["specs"]["adaptive/source_inventory"] = inventory
    rules = state["adaptive_rule_obligation_index"]
    old["adaptive_rule_obligation_index"] = deepcopy(rules)
    unit = "Rans_" + state["questions"][-1]["id"]
    block = cat.blocks[unit]
    rid = unit + ":1"
    rules[rid] = {**rules["R1:1"], "id": rid, "unit": unit,
                  "quote": block["text"].split("。")[0] + "。",
                  "source": {"file": block["file"], "where": block["where"]}}
    rules[unit + ":2"] = {**rules[rid], "id": unit + ":2", "quote": block["text"].split("。")[1] + "。"}
    if accepted:
        ds = deepcopy(old["events"][0]["result"]["datasets"]["shifts"])
        ds["sources"][0]["columns"]["code"] = "F"
        # A previous full mapping used different local names. Only the
        # physical addresses, field kinds and purpose have stayed the same.
        ds["fields"]["job_id"] = ds["fields"].pop("code")
        ds["sources"][0]["columns"]["job_id"] = ds["sources"][0]["columns"].pop("code")
        from bonus_agent.commission_sources import Sheet
        cat.sheets["S9"] = Sheet("S9", "表.xlsx", "日历", [("月份",), ("202701",)])
        inventory["sheets"]["S9"] = {"kind": "data"}
        other = {"label": "日历", "fields": {"month": {"kind": "month", "nullable": False}},
                 "grain": {"kind": "unique", "keys": ["month"], "duplicates": "error"},
                 "sources": [{"sheet": "S9", "header_row": 1, "columns": {"month": "A"}}], "rules": []}
        spec = {"datasets": {"historic": ds, "calendar": other}, "checks": []}
        old["specs"] = {TASK: spec}
        proof = dict(status="PASS", inputs="packet", output=fingerprint(spec), reviewer="review",
                     semantic_review=dict(semantic_review_policy=VERSION, thinking=True, decision="PASS",
                                          response_digest="d"))
        old["candidate_archive"] = [dict(round=3, status="PASS", node=TASK,
             source_binding_epoch=source_binding_epoch(old), task_input_fingerprint="packet",
             result=dict(receipt=proof))]
    for ctx in (old, state):
        ctx["source_manifest"] = {sid: dict(file=sheet.file, coordinate=sheet.name, kind="sheet")
                                  for sid, sheet in cat.sheets.items()}
    return old, state, cat


def generate(old, state, cat):
    from bonus_agent.reference_rebind import prepare_answered_binding
    return prepare_answered_binding(old, state, cat, "review", state["period"])


def validate(state, cat, draft):
    return validate_reference_contract(cat, state["specs"]["adaptive/source_inventory"],
        state["adaptive_rule_obligation_index"], state["period"], state["specs"]["scope_mapping"], draft)


@pytest.mark.parametrize("accepted", [False, True])
def test_complete_candidate_from_answer_requires_no_rewrite_and_is_not_a_receipt(accepted):
    old, state, cat = inputs(accepted=accepted)
    before = deepcopy((old, state, cat.blocks))
    result = generate(old, state, cat)
    assert result
    draft, proof = result
    assert not ({"approval", "receipt", "status", "funding"} & draft.keys())
    name = "historic" if accepted else "shifts"
    expected = {"calendar", name} if accepted else {name}
    assert set(draft["datasets"]) == expected
    assert proof["objects"] == 2 and proof["dataset"] == name
    assert proof["requires_independent_review"] is True
    assert {c["id"] for c in draft["checks"]} == {proof["check"]}
    if accepted:
        assert draft["datasets"]["calendar"] == old["specs"][TASK]["datasets"]["calendar"]
    validate(state, cat, draft)
    saved = deepcopy(draft)
    validate(state, cat, draft)
    assert draft == saved
    assert (old, state, cat.blocks) == before
    comparisons = draft["checks"][0]["expr"]["args"]
    assert len(comparisons) == 2
    assert all(x["args"][1]["query"]["where"]["op"] == "ne" for x in comparisons)
    row = cat.sheets["S8"].rows[3]
    cat.sheets["S8"].rows[3] = (*row[:2], -1, *row[3:])
    assert generate(old, state, cat) is None
    with pytest.raises(ProgramError):
        validate(state, cat, draft)


@pytest.mark.parametrize("fault", ["receipt", "simulated", "answer", "claim", "missing", "ambiguous",
                                   "unit", "duplicate", "range", "unresolved", "different", "competing", "partial"])
def test_incomplete_or_changed_source_evidence_returns_to_author(fault):
    old, state, cat = inputs()
    prior = old["specs"][TASK]
    ds = prior["datasets"]["historic"]
    receipt = old["candidate_archive"][0]["result"]["receipt"]
    rules = state["adaptive_rule_obligation_index"]
    rid = next(k for k in rules if k.startswith("Rans_"))
    if fault == "receipt":
        receipt["reviewer"] = "another"
    elif fault == "simulated":
        receipt["semantic_review"]["simulated"] = True
    elif fault == "answer":
        state["questions"][-1]["withdrawn"] = "replaced"
    elif fault == "claim":
        rules[rid]["quote"] = "工时为0"
    elif fault == "missing":
        del rules[rid]
    elif fault == "ambiguous":
        rules[rid+"2"] = {**rules[rid], "id": rid+"2"}
    elif fault == "unit":
        ds["fields"]["multiple"]["unit"] = "percent"
    elif fault == "range":
        ds["sources"][0]["end_row"] = 4
    elif fault == "duplicate":
        prior["datasets"]["other"] = deepcopy(ds)
    elif fault == "unresolved":
        prior["checks"].append({"id":"unsafe", "rules":["R1:1"], "expr": True})
    elif fault == "different":
        ds["sources"][0]["columns"]["job_id"] = "B"
    elif fault == "competing":
        state["revision_owners"] = [TASK]
    elif fault == "partial":
        del prior["datasets"]["historic"]
    receipt["output"] = fingerprint(prior)
    assert generate(old, state, cat) is None


def _four_parts():
    old, state, cat = inputs()
    rules = state["adaptive_rule_obligation_index"]
    first = next(k for k in rules if k.startswith("Rans_"))
    uid = rules[first]["unit"]
    answer = "排除该零工时行。" + rules[first]["quote"] + (
        "第4行C为0、A为其他。"
        "本批排班表按F列工单、E列月份对应交易同一工单，比较有效明细的A列所属组与D列倍数，晚班与夜班同义。")
    change_answer(state, cat, rules, uid, answer)
    return old, state, cat, uid


def change_answer(state, cat, rules, uid, answer):
    cat.blocks[uid]["text"] = answer
    cat.blocks[uid]["authority"]["value"] = answer
    state["questions"][-1]["answer"] = answer
    for n, sentence in enumerate(answer[:-1].split("。"), 1):
        rid = f"{uid}:{n}"
        rules[rid] = {**rules[uid+":1"], "quote": sentence + "。", "id": rid}


def test_all_four_sentences_in_one_answer_require_individual_evidence():
    old, state, cat, uid = _four_parts()
    draft, proof = generate(old, state, cat)
    assert proof["decision"] == uid + ":2"
    assert proof["answer_evidence"] == {
        uid+":1": {"excluded_zero": "C4"},
        uid+":3": {"verified_cells": ["C4", "A4"]},
        uid+":4": {"keys": ["E","F"], "attributes": ["A","D"], "alias": True}}
    assert set(draft["checks"][0]["rules"]) >= {uid+":"+str(n) for n in range(1,5)}
    validate(state, cat, draft)
    after = deepcopy(draft)
    validate(state, cat, draft)
    assert after == draft


@pytest.mark.parametrize("s1,s2", [("A为其他", "A为夜班"), ("第4行", "第2行"), ("C为0", "C为1"),
                                   ("零工时", "零销售"), ("D列倍数", "C列工时"), ("D列倍数", "D列税率"),
                                   ("与D列倍数", ""), ("E列月份", "B列工单"), ("晚班与夜班", "晚班与白班"),
                                   ("按F列", "按B列"), ("F列工单", "F列另一个编号"), ("同一工单", "同一人员"),
                                   ("交易", "其他数据"), ("本批排班表", "本批其他表"), ("比较", "忽略"),
                                   ("排除该", "保留该"), ("C为0", "C为0、C为0")])
def test_related_sentences_cannot_cover_unverified_business_rules(s1, s2):
    old, state, cat, uid = _four_parts()
    answer = cat.blocks[uid]["text"]
    assert s1 in answer
    change_answer(state, cat, state["adaptive_rule_obligation_index"], uid, answer.replace(s1,s2))
    assert generate(old, state, cat) is None


@pytest.mark.parametrize("points_to_question", [False, True])
def test_two_zero_rows_must_point_to_verified_cell(points_to_question):
    old, state, cat, uid = _four_parts()
    row = cat.sheets["S8"].rows[1]
    cat.sheets["S8"].rows[1] = (*row[:2], 0, *row[3:])
    # Both C2 and C4 now contain zero. Only A2 was cited in the question.
    if points_to_question:
        text = cat.blocks[uid]["text"].replace("第4行C为0、A为其他", "第2行C为0、A为晚班")
        change_answer(state, cat, state["adaptive_rule_obligation_index"], uid, text)
    result = generate(old, state, cat)
    if not points_to_question:
        assert result is None
        return
    draft, proof = result
    assert proof["answer_evidence"][uid + ":1"] == {"excluded_zero": "C2"}
    assert proof["answer_evidence"][uid + ":3"] == {"verified_cells": ["C2", "A2"]}
    validate(state, cat, draft)


@pytest.mark.parametrize("cuts", [[], [1], [2], [3], [1, 2], [1, 3], [2, 3], [1, 2, 3]])
def test_each_partition_of_the_same_answer_executes_identical_checks(cuts):
    old, state, cat, uid = _four_parts()
    rules = state["adaptive_rule_obligation_index"]
    standalone, _ = generate(old, state, cat)
    validate(state, cat, standalone)
    pieces = [rules.pop(uid + ":" + str(i)) for i in range(1, 5)]
    positions = [0, *cuts, 4]
    for i, end in enumerate(positions[1:]):
        rid = uid + ":" + str(i+1)
        rules[rid] = {**pieces[0], "id": rid,
                      "quote": "".join(p["quote"] for p in pieces[positions[i]:end])}
    snapshot = deepcopy((rules, cat.blocks))
    draft, proof = generate(old, state, cat)
    validate(state, cat, draft)
    check, = draft["checks"]
    assert standalone["checks"][0]["expr"] == check["expr"]
    assert check["rules"].count(proof["decision"]) == 1
    assert set(check["rules"]) >= {rid for rid in rules if rid.startswith(uid+":")}
    assert snapshot == (rules, cat.blocks)


@pytest.mark.parametrize("suffix", ["所有负值也排除。", "参考数据可以缺失。", "若再开票则忽略。"])
def test_grouping_never_hides_an_unsupported_extra_sentence(suffix):
    old, state, cat, uid = _four_parts()
    block = cat.blocks[uid]
    rules = state["adaptive_rule_obligation_index"]
    text = block["text"] + suffix
    block["text"] = block["authority"]["value"] = state["questions"][-1]["answer"] = text
    rules[uid+":1"]["quote"] = text
    for n in range(2, 5):
        del rules[uid+":"+str(n)]
    assert generate(old, state, cat) is None


@pytest.mark.parametrize("suffix", ["其他记录也排除。", "金额大于100时另外汇总。"])
def test_missing_answer_clause_means_no_automated_candidate(suffix):
    old, state, cat, uid = _four_parts()
    block = cat.blocks[uid]
    text = block["text"] + suffix
    state["questions"][-1]["answer"] = block["text"] = block["authority"]["value"] = text
    assert generate(old, state, cat) is None


def test_an_unverified_column_cannot_silently_replace_the_selected_one():
    old, state, cat = inputs()
    rules = state["adaptive_rule_obligation_index"]
    uid = next(r["unit"] for rid, r in rules.items() if rid.startswith("Rans_"))
    answer = cat.blocks[uid]["text"].replace("工单与主表", "其他信息与主表")
    change_answer(state, cat, rules, uid, answer)
    assert generate(old, state, cat) is None


def test_source_rules_on_an_unrelated_table_must_still_match():
    old, state, cat = inputs()
    prior = old["specs"][TASK]
    rid = "R9:1"
    prior["datasets"]["calendar"]["rules"] = [rid]
    old["candidate_archive"][0]["result"]["receipt"]["output"] = fingerprint(prior)
    for x in (state, old):
        x["adaptive_rule_obligation_index"][rid] = {"unit": "R9", "phase": TASK, "quote": "自然月"}
    assert generate(old, state, cat)
    state["adaptive_rule_obligation_index"][rid]["quote"] = "实际出货月"
    assert not generate(old, state, cat)


@pytest.mark.parametrize("edit", ["drop", "allow_zero", "keep_positive", "different_column", "missing_rule",
                                  "optional", "different_unit", "changed_window", "different_key"])
def test_executed_terms_and_physical_fields_remain_mandatory_after_review(edit):
    from bonus_agent.reference_rebind import checked_obligation, require_obligation, resumed_obligation
    old, state, cat = inputs()
    draft, proof = generate(old, state, cat)
    validate(state, cat, draft)
    guard = checked_obligation(draft, proof)
    event = {"status": "PASS", "node": TASK + "/answered_binding_candidate",
             "result": {"obligation": guard, "inputs": "current", "epoch": "same", "review_status": "PENDING"}}
    state["events"] = [event]
    assert resumed_obligation(state, "current", "same") == guard
    assert resumed_obligation(state, "changed", "same") is None
    assert resumed_obligation(state, "current", "changed") is None
    require_obligation(draft, guard)
    changed = deepcopy(draft)
    ds = changed["datasets"][proof["dataset"]]
    # More checks, reordering, unrelated labels, and descriptions are harmless.
    ds["label"] = "重新命名"
    check = changed["checks"][0]
    check["message"] = "请核实"
    expr = check["expr"]
    expr["args"].reverse()
    check["rules"].reverse()
    require_obligation(changed, guard)
    source = ds["sources"][0]
    if edit == "drop":
        expr["args"].pop()
    elif edit == "allow_zero":
        del expr["args"][0]["args"][1]["query"]["where"]
    elif edit == "keep_positive":
        expr["args"][1]["args"][1]["query"]["where"]["op"] = "gt"
    elif edit == "different_column":
        source["columns"]["job_id"] = "B"
    elif edit == "missing_rule":
        check["rules"].remove(proof["decision"])
    elif edit == "optional":
        expr["op"] = "or"
    elif edit == "different_unit":
        ds["fields"]["multiple"]["unit"] = "percent"
    elif edit == "changed_window":
        source["end_row"] = 4
    elif edit == "different_key":
        expr["args"][0]["args"][1]["query"]["match"].pop("job_id")
    with pytest.raises(ProgramError) as exc:
        require_obligation(changed, guard)
    assert exc.value.details["failure_code"] == "answered_comparison_changed"
    require_obligation(draft, guard)
