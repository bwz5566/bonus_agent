"""Show exact downstream formula operands to the binding tasks without computing them."""
from copy import deepcopy

from bonus_agent.adaptive_compiler import _binding_context
from bonus_agent.commission_sources import Catalog, Sheet


def test_formula_source_coordinates_are_limited_to_the_matching_headers():
    catalog = Catalog([])
    rows = [("工单", "地区", "单件工时", "倍率", "倍率", "调后工时", "工时", "地区组别"),
            ("A", "南", 7, 2, 3, 21, 8, "组1")]
    catalog.sheets["S4"] = Sheet("S4", "订单.xlsx", "项目", rows)
    catalog.sheets["S5"] = Sheet("S5", "说明.xlsx", "制度", deepcopy(rows))
    inventory = {"sheets": {"S4": {"kind": "data"}, "S5": {"kind": "rule"}}}
    calc = {"phase": "project_policy", "formula": "单件工时*(倍率-0.1)",
            "quote": "地区属于南区，调后工时＝单件工时×（倍率-0.1），否则直接使用单件工时"}
    rules = {"U7:1": calc, "U8:1": {**calc, "phase": "person_policy"},
             "U9:1": {"phase": "project_policy", "quote": "工单仅用于查证"}}
    snapshot = deepcopy(rules)
    primary, policy = _binding_context(catalog, inventory, "basis", rules=rules)
    assert primary["formula_header_hints"] == {"U7:1": ["B1", "C1", "D1", "E1"]}
    assert "formula_header_hints" not in policy and rules == snapshot
    assert all("formula_header_hints" not in p for p in _binding_context(catalog, inventory, "basis"))
    assert all("formula_header_hints" not in p for p in _binding_context(catalog, inventory, "roster", rules=rules))


def test_many_equal_headers_do_not_show_only_one_tie_or_flood_the_request():
    catalog = Catalog([])
    catalog.sheets["S2"] = Sheet("S2", "source.xlsx", "明细",
                                  [("工单",) + ("件数",) * 50, ("X",) + (20,) * 50])
    inventory = {"sheets": {"S2": {"kind": "data"}}}
    rule = {"phase": "project_policy", "formula": "件数*5", "quote": "金额=件数*5"}
    hints = _binding_context(catalog, inventory, "basis", rules={"r": rule})[0]
    assert "formula_header_hints" not in hints
