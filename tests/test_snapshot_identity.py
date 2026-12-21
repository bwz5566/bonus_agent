"""Identity is supplementary evidence, never permission to drop or merge rows."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import _reference_amount_binding, _reference_amount_definition
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.snapshot_identity import attach_snapshot_identities


def fixture():
    cat = Catalog([])
    cat.sheets["S1"] = Sheet("S1", "台账.xlsx", "主表", [("门店名称",), ("北区",)])
    cat.sheets["S2"] = Sheet("S2", "维修余额.xlsx", "本期", [
        ("维修余额金额", "门店名称", "门店编号"), (120, "北区", "A1"),
        (150, "北区", "A2"), (-30, "南区", "A3")])
    primary = {"fields": {"name": {"kind": "text"}}, "sources": [
        {"sheet": "S1", "header_row": 1, "columns": {"name": "A"}}]}
    scope = {"population": {"dataset": "sales", "keys": ["name"]}, "datasets": {"sales": primary}}
    view = {"label": "维修余额", "fields": {"n": {"kind": "text", "nullable": False},
                                          "v": {"kind": "money", "unit": "raw", "nullable": False}},
            "sources": [{"sheet": "S2", "header_row": 1, "columns": {"n": "B", "v": "A"}}],
            "grain": {"kind": "detail", "keys": [], "duplicates": "error"}, "rules": ["S:1"]}
    rules = {"S:1": {"phase": "coefficient_policy", "quote":
             "对应门店名称，维修余额金额/门店名称的月平均金额，查不到维修余额金额时，匹配系数指定1"}}
    return cat, scope, {"datasets": {"repairs": view}, "checks": []}, rules


def test_original_number_added_to_draft_without_changing_group_or_amount():
    cat, scope, ref, rules = fixture()
    data = ref["datasets"]["repairs"]
    old = deepcopy(data)
    definition = _reference_amount_definition(rules["S:1"]["quote"])
    assert _reference_amount_binding(cat, scope, ref["datasets"], definition, detail_proof={}, period="2027-03") is None
    change, = attach_snapshot_identities(cat, scope, ref, rules, "2027-03")
    assert (change["column"], change["rows"], change["groups"]) == ("C", 3, 2)
    assert data == old and ref["datasets"]["repairs"]["grain"] == old["grain"]
    proof = {}
    assert _reference_amount_binding(cat, scope, ref["datasets"], definition, detail_proof=proof,
                                     period="2027-03") == ("name", "维修余额", "repairs", "n", "v")
    assert proof["actual_distinct_identities"] == 3 and proof["actual_groups_with_multiple_distinct_records"] == 1
    assert attach_snapshot_identities(cat, scope, ref, rules, "2027-03") == []


@pytest.mark.parametrize("defect", ["duplicate", "empty", "unknown", "ambiguous", "other_view", "partial",
                                    "different_group", "period", "already_unique", "not_detail", "no_rule",
                                    "empty_amount", "other_amount", "nullable_amount"])
def test_rejects_guesswork(defect):
    cat, scope, ref, rules = fixture()
    view = ref["datasets"]["repairs"]
    rows = cat.sheets["S2"].rows
    if defect == "duplicate":
        rows[2] = (150, "北区", "A1")
    elif defect == "empty":
        rows[2] = (150, "北区", None)
    elif defect == "unknown":
        rows[0] = ("维修余额金额", "门店名称", "收货人编号")
    elif defect in ("ambiguous", "period"):
        rows[0] = (*rows[0], "门店编码" if defect == "ambiguous" else "快照日期")
        for i in range(1, 4):
            rows[i] = (*rows[i], i)
    elif defect == "other_view":
        ref["datasets"]["another"] = deepcopy(view)
    elif defect == "partial":
        view["sources"][0]["end_row"] = 3
    elif defect == "different_group":
        rules["S:1"]["quote"] = rules["S:1"]["quote"].replace("门店名称", "公司名称")
    elif defect == "already_unique":
        rows[2] = (150, "西区", "A2")
    elif defect == "not_detail":
        view["grain"]["kind"] = "unique"
    elif defect == "empty_amount":
        rows[1] = (None, "北区", "A1")
    elif defect == "nullable_amount":
        view["fields"]["v"]["nullable"] = True
    elif defect == "other_amount":
        rows[0] = (*rows[0], "已回款")
        for i in range(1, 4):
            rows[i] = (*rows[i], 200)
    elif defect == "no_rule":
        rules.clear()
    original = deepcopy(ref)
    assert not attach_snapshot_identities(cat, scope, ref, rules, "2027-03")
    assert ref == original
