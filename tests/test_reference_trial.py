"""A repair trial is local evidence. It cannot authorize a query or change a contract."""
from copy import deepcopy

import pytest

from bonus_agent.recovery import fingerprint
from bonus_agent.reference_comparison import _lookup
from tests.test_reference_comparison import packet


def case():
    catalog, _, rules, period, scope, submitted = packet()
    sheet = catalog.sheets["S8"]
    # The second work order is recorded under the dispatch office's number
    # and the accounting number. The two headings happen to be identical.
    for i, value in enumerate(["工单", "0007", "0007", "0007", "0007", "0008"]):
        sheet.rows[i] += (value, "unrelated private comment")
    sheet.rows[5] = ("晚班", "0009", 2, 3, "202701", "0008", "private")
    sheet.rows[2] = ("晚班", *sheet.rows[2][1:])
    ds = submitted["datasets"]["shifts"]
    del ds["fields"]["hours"], ds["sources"][0]["columns"]["hours"]
    ds["fields"]["team"]["rules"] = ["R1:1", "R3:1"]
    submitted["checks"] = []
    by = {"date": {"key": "month"}, "code": {"key": "agreement"}}
    for main, detail in [("group", "team"), ("rate", "multiple")]:
        submitted["checks"].append({
            "id": "check_" + detail, "message": "核对排班", "rules": ["R1:1"], "owner": "reference_mapping",
            "expr": {"op": "eq", "args": [_lookup("$project", {}, main), _lookup("shifts", by, detail)]}})
    rules["R4:1"] = {"phase": "scope_mapping", "quote": "工时为0，不计算"}
    # The latest answer has no new clause IDs yet.
    answer = rules.pop("R2:1")["quote"] + "本期用F列工单与主表对应。"
    catalog.blocks["Rans_new"] = {"text": answer, "authority": {"kind": "question_answer", "value": answer}}
    record = {"answer_id": "new", "candidate": submitted, "dataset": "shifts",
              "check_id": "check_team", "round": 3, "digest": fingerprint(submitted)}
    return catalog, scope, rules, period, record


def trial(args):
    from bonus_agent.reference_trial import lookup_trial
    catalog, scope, rules, period, record = args
    before = deepcopy((scope, rules, record, catalog.blocks))
    result = lookup_trial(catalog, scope, rules, period, record)
    assert (scope, rules, record, catalog.blocks) == before
    return result


def test_real_query_rebuilt_from_columns_and_current_answer_no_manual_rebinding():
    args = case()
    result = trial(args)
    assert result["objects"] == 2 and result["observations_only"] is True
    assert result["current_answer_id"] == "new"
    assert result["column_changes"] == {"code": {"from": "B", "to": "F"}}
    assert result["nonzero_column"] == "C"
    assert result["aliases"] == [{"field": "team", "from": "晚班", "to": "夜班", "rule": "R3:1"}]
    assert result["checks"] == ["check_team", "check_multiple"]
    assert result["observed"]["selected_rows"] == 4
    assert "private" not in str(result) and "R2:1" not in str(result)
    assert not ({"approved", "receipt", "status", "funding", "patches"} & result.keys())
    assert result == trial(args)


@pytest.mark.parametrize("change", ["negative", "blank", "already_filtered", "no_exclusion",
                                    "no_alias", "ambiguous", "wrong_column", "conditional", "incomplete",
                                    "strict", "other_metric", "wrong_header", "materially_changed"])
def test_ambiguous_answer_modified_contract_or_real_counterexample_yields_no_recipe(change):
    args = case()
    cat, _, rules, _, record = args
    doc = cat.blocks["Rans_new"]
    sheet = cat.sheets["S8"]
    checks = record["candidate"]["checks"]
    q = checks[0]["expr"]["args"][1]["query"]
    if change in ("negative", "blank"):
        sheet.rows[3] = (*sheet.rows[3][:2], -1 if change == "negative" else None, *sheet.rows[3][3:])
    elif change == "already_filtered":
        q["where"] = True
    elif change == "no_exclusion":
        doc["text"] = "本期用F列工单与主表对应。"
    elif change == "no_alias":
        del rules["R3:1"]
    elif change == "ambiguous":
        doc["text"] += "B列工单也要核对。"
    elif change == "wrong_column":
        doc["text"] = doc["text"].replace("F列", "A列")
    elif change == "conditional":
        doc["text"] = doc["text"].replace("本期用", "如果客户要求就用")
    elif change == "incomplete":
        del checks[-1]
    elif change == "strict":
        q["duplicates"] = "error"
    elif change == "other_metric":
        record["check_id"] = "check_other"
    elif change == "wrong_header":
        sheet.rows[0] = (*sheet.rows[0][:5], "合同", "备注")
    else:
        sheet.rows[1] = (*sheet.rows[1][:3], -3, *sheet.rows[1][4:])
    doc["authority"]["value"] = doc["text"]
    record["digest"] = fingerprint(record["candidate"])
    assert trial(args) is None


@pytest.mark.parametrize("condition", ["active", "superseded", "changed", "negated", "conditional", "other_block"])
def test_prior_alias_requires_active_unambiguous_original_sentence(condition):
    args = case()
    cat, _, rules, _, record = args
    rid = "Rans_older:1"
    field = record["candidate"]["datasets"]["shifts"]["fields"]["team"]
    field["rules"] = ["R1:1", rid]
    record["digest"] = fingerprint(record["candidate"])
    rules[rid] = {**rules.pop("R3:1"), "unit": "Rans_older", "quote": "晚班即夜班"}
    answer = "核对派工，晚班即夜班。"
    if condition == "negated":
        answer = "不是晚班即夜班。"
    if condition == "conditional":
        answer = "如果有主管要求，晚班即夜班。"
    if condition == "other_block":
        rules[rid]["unit"] = "Rans_new"
    cat.blocks["Rans_older"] = {"text": answer,
                                "authority": {"kind": "question_answer", "value": answer},
                                "active_text": "核对派工" if condition == "changed" else answer,
                                "superseded_entirely": condition == "superseded"}
    assert (trial(args) is not None) is (condition == "active")
