"""Structural reviewers need real field-to-column evidence, without extra edit rights."""

import json
from copy import deepcopy

import pytest
from openpyxl.utils import get_column_letter

from bonus_agent.adaptive_review_packets import mapping_review_facets, validate_facet_review
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.recovery import fingerprint
from bonus_agent.source_workbook import ExcelErrorCell, FormulaCell
from bonus_core.engine.adaptive import ProgramError

EVIDENCE = "actual_structure_column_bindings"


def example(columns, headings, key):
    catalog = Catalog([])
    catalog.sheets["S8"] = Sheet("S8", "清单.xlsx", "本期", [tuple(headings), ("不应进入只读列证据",)])
    ds = {
        "label": "实际收货信息",
        "grain": {"kind": "detail", "keys": [key]},
        "fields": {name: {"kind": "text"} for name in columns},
        "sources": [{"sheet": "S8", "header_row": 1, "columns": columns}],
    }
    return catalog, {"datasets": {"records": ds}}


def review(catalog, candidate):
    facets = mapping_review_facets({}, candidate, actual_catalog=catalog)
    assert facets
    assert all(EVIDENCE not in f["input"] for f in facets if f["kind"] != "structure")
    return next(f for f in facets if f["kind"] == "structure")


def test_near_identical_headers_are_read_only_and_track_the_current_candidate():
    cat, candidate = example({"raw": "A", "key": {"column": "B"}}, ["收货人简称", "收货人简称2"], "key")
    before = deepcopy(candidate)
    facet = review(cat, candidate)
    proof = facet["input"][EVIDENCE]
    assert proof["omitted"] == 0
    source, = proof["sources"]
    assert (source["source_index"], source["sheet"], source["file"], source["name"]) == (0, "S8", "清单.xlsx", "本期")
    assert source["bindings"] == {
        "raw": {"column": "A", "header_cells": ["A1"], "heading": "收货人简称"},
        "key": {"column": "B", "header_cells": ["B1"], "heading": "收货人简称2"},
    }
    assert candidate == before
    assert "columns" not in facet["candidate"]["datasets"]["records"]["sources"][0]
    patch = {"op": "set", "path": ["datasets", "records", "sources", 0, "columns", "key"], "value": "A"}
    with pytest.raises(ProgramError):
        validate_facet_review(facet, {"status": "REVISE", "patches": [patch]}, candidate, owner="reference_mapping")
    candidate["datasets"]["records"]["sources"][0]["columns"] = {"key": {"column": "A"}, "raw": "B"}
    changed = review(cat, candidate)
    assert changed["input"][EVIDENCE]["sources"][0]["bindings"]["key"]["heading"] == "收货人简称"
    assert fingerprint(changed) != fingerprint(facet)


def test_multilevel_merged_headings_keep_anchor_and_actual_source_indexes():
    cat, candidate = example({"key": "B"}, ["归属", None], "key")
    sheet = cat.sheets["S8"]
    sheet.rows.insert(1, ("编号", "简称"))
    sheet.merges = ((1, 1, 2, 1),)
    cat.sheets["S2"] = Sheet("S2", "附件.xlsx", "收入", [("名称",), ("值",)])
    ds = candidate["datasets"]["records"]
    ds["sources"][0].update(header_rows=[1, 2], header_row=2)
    ds["sources"].extend([
        {"sheet": "S404", "header_row": 1, "columns": {"key": "B"}},
        {"sheet": "S2", "header_row": 1, "columns": {"key": "A"}},
    ])
    proof = review(cat, candidate)["input"][EVIDENCE]
    assert proof["omitted"] == 1
    first, last = proof["sources"]
    assert first["bindings"]["key"] == {"heading": "归属_简称", "column": "B", "header_cells": ["A1", "B2"]}
    assert last["source_index"] == 2 and last["bindings"]["key"]["header_cells"] == ["A1"]


def test_missing_catalog_or_bad_headers_never_invent_column_evidence():
    columns = {"good": "A", "blank": "B", "bad": "C", "formula": "D", "missing": "Z", "malformed": "A2"}
    cat, candidate = example(columns, ["真实表头", None, ExcelErrorCell("C1", "#REF!"),
                                       FormulaCell("本期", "D1", "=A99", cached="旧缓存")], "good")
    proof = review(cat, candidate)["input"][EVIDENCE]
    assert list(proof["sources"][0]["bindings"]) == ["good"]
    assert proof["omitted"] == 5
    assert EVIDENCE not in review(None, candidate)["input"]
    assert EVIDENCE not in review(Catalog([]), candidate)["input"]


@pytest.mark.parametrize("length", [1, 80])
def test_wide_sheet_evidence_is_bounded_deterministic_and_preserves_keys(length):
    columns = {f"field{i:03}": get_column_letter(i + 1) for i in range(90)}
    cat, candidate = example(columns, [("列" * length) + str(i) for i in range(90)], "field089")
    proof = review(cat, candidate)["input"][EVIDENCE]
    fields = proof["sources"][0]["bindings"]
    assert 1 <= len(fields) <= 48 and "field089" in fields
    assert proof["omitted"] == 90 - len(fields)
    serialized = json.dumps(proof, ensure_ascii=False)
    assert len(serialized.encode("utf8")) <= 8192 and "不应进入只读列证据" not in serialized
    candidate["datasets"]["records"]["sources"][0]["columns"] = dict(reversed(columns.items()))
    assert proof == review(cat, candidate)["input"][EVIDENCE]
