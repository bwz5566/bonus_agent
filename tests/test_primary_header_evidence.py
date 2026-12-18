"""Preserve actual primary field choices across split mapping reviews."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_compiler import _schema_summary
from bonus_agent.adaptive_review_packets import mapping_review_facets
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.source_workbook import ExcelErrorCell, FormulaCell


ROLES = "actual_same_header_field_roles"


def example(*, previous, two_bound=False):
    cat = Catalog([])
    cat.sheets["S8"] = Sheet("S8", "交易.xlsx", "订单", [("订单号", "会员简称", "会员简称"), (1, "甲", "乙")])
    cat.sheets["S7"] = Sheet("S7", "附表.xlsx", "明细", [("组别",), ("普通",)])
    columns = {"order": "A", "member": {"column": "B"}}
    if two_bound:
        columns["raw"] = "C"
    main = {
        "label": "订单", "grain": {"keys": ["order", "member"]}, "rules": [],
        "fields": {k: {"kind": "text"} for k in columns},
        "sources": [{"sheet": "S8", "header_row": 1, "columns": columns}],
    }
    pop = {"dataset": "order", "keys": ["order", "member"]}
    rules = {
        "choice": {"quote": "按本期非零交易记录核对订单二键。原始订单表的B、C两列会员简称在3条记录上不同；"
                             "C二键对分配名单、毛利率均能匹配完整的本期5个订单，B列只能匹配4个。"
                             "这里的订单数只是字段选择的覆盖证据；从新材料重新计算，不作为预设行数或验收目标。"},
        "other": {"quote": "核对当前完整的业务键。"},
    }
    data = {"rules": rules}
    if previous:
        data.update(population=pop, already_bound=_schema_summary({"order": main}, physical=True))
        candidate = {"datasets": {"ref": {
            "fields": {"group": {"kind": "text"}},
            "sources": [{"sheet": "S7", "header_row": 1, "columns": {"group": "A"}}],
        }}}
    else:
        candidate = {"datasets": {"order": main}, "population": pop}
    return cat, data, candidate


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("two_bound", [False, True])
def test_global_review_distinguishes_physical_key_from_observation(previous, two_bound):
    cat, data, candidate = example(previous=previous, two_bound=two_bound)
    original = deepcopy((data, candidate))
    packets = mapping_review_facets(data, candidate, actual_catalog=cat, rule_chunk=1)
    assert (data, candidate) == original
    globals_ = [f["input"] for f in packets if f["kind"] == "global"]
    assert len(globals_) == 2
    for packet in globals_:
        directory, = packet["actual_primary_key_bindings"]["sources"]
        assert directory["columns"] == {"order": "A", "member": {"column": "B"}}
        group, = packet[ROLES]
        assert group["dataset"] == "order" and group["sheet"] == "S8"
        assert group["physical_columns"] == ["B", "C"]
        assert group["unbound_columns"] == ([] if two_bound else ["C"])
        assert [(item["field"], item["column"]) for item in group["fields"] if item["is_population_key"]] == [
            ("member", "B")
        ]
        observation, = group["actual_comparison_rules"]
        assert observation["historically_observed_column"] == "C"
        assert observation["counts_are_targets"] is False
        assert "selected_column" not in observation
    if not previous:
        fields = next(f["input"] for f in packets if f["kind"] == "fields")
        group, = fields[ROLES]
        comparison, = group["actual_comparison_rules"]
        assert comparison["selected_column"] == "B" and comparison["alternate_columns"] == ["C"]


@pytest.mark.parametrize("other", ["会员简称2", None, ExcelErrorCell("C1", "#REF!"), FormulaCell("订单", "C1", "=B1", cached="会员简称")])
def test_stale_or_unverified_preview_cannot_add_global_alias_evidence(other):
    cat, data, candidate = example(previous=True)
    data["physical_sheets"] = [cat.sheets["S8"].profile()]
    data[ROLES] = [{"dataset": "injected"}]
    cat.sheets["S8"].rows[0] = ("订单号", "会员简称", other)
    for actual in (cat, None):
        packets = mapping_review_facets(data, candidate, actual_catalog=actual)
        assert all(ROLES not in f["input"] for f in packets)


def test_same_leaf_label_in_different_header_groups_is_not_a_duplicate():
    cat, data, candidate = example(previous=False)
    cat.sheets["S8"].rows.insert(0, ("凭证", "登记", "结算"))
    candidate["datasets"]["order"]["sources"][0].update(header_rows=[1, 2], header_row=2)
    data["physical_sheets"] = [cat.sheets["S8"].profile()]
    packets = mapping_review_facets(data, candidate, actual_catalog=cat)
    assert all(ROLES not in f["input"] for f in packets)
