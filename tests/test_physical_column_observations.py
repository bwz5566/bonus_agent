"""Show late physical counterexamples only to the binding task."""
from copy import deepcopy

from bonus_agent.adaptive_compiler import _binding_context, _source_column_exceptions
from bonus_agent.commission_sources import Catalog, Sheet


def test_mixed_text_numbers_and_missing_ids_off_the_preview_are_visible():
    store = Catalog([])
    rows = [("工单", "该列需核对", "日期"), *[(f"Ord-{i}", i, "202612") for i in range(100)]]
    rows.extend([(None, None, None), (None, "暂缓", "202612")])
    store.sheets["S8"] = s = Sheet("S8", "工单.xlsx", "记录", rows)
    original = deepcopy(rows)
    profile, = _binding_context(store, {"sheets": {"S8": {"kind": "data"}}}, "basis")
    assert profile["column_observations"] == [
        {"column": "B", "number": "B2", "text": "B103"},
        {"column": "A", "text": "A2", "blank": "A103"},
    ]
    assert s.rows == original
    rule, = _binding_context(store, {"sheets": {"S8": {"kind": "rule"}}}, "basis")
    assert "column_observations" not in rule
    assert _source_column_exceptions(s, profile, 1) == profile["column_observations"][:1]


def test_merge_member_empty_lines_and_absent_columns_are_not_blank_evidence():
    s = Sheet("S1", "清单.xlsx", "票据",
              [("组别", "编号", "金额"), ("直营", "102", 3), (None, "105"), (None, None, None)],
              merges=((1, 2, 1, 3),))
    assert not _source_column_exceptions(s, s.profile(compact=True))


def test_text_codes_and_decimal_strings_are_not_proof_of_mixed_numbers():
    s = Sheet("S1", "清单.xlsx", "票据", [("组别", "金额"), ("2B", "100"), ("3A", 0), ("4B", "50%")])
    assert not _source_column_exceptions(s, s.profile(compact=True))


def test_digit_only_identifiers_still_get_a_blank_example_without_changing_type():
    s = Sheet("S1", "清单.xlsx", "票据", [("单据号", "金额"), ("0001", 15), ("", 0)])
    assert _source_column_exceptions(s, s.profile(compact=True)) == [
        {"column": "A", "numeric_text": "A2", "blank": "A3"}
    ]
