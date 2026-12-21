"""Test a possible zero exclusion against a full conflicting group, never a sample.

These are observations for review. Applicability to a reference table is a
business question if not established, even where the field name is identical.
"""
from decimal import Decimal
import re

from openpyxl.utils import get_column_letter

from bonus_agent.adaptive_population_closure import _zero
from bonus_agent.adaptive_rules import normalized
from bonus_agent.commission_sources import ChainError
from bonus_core.engine.adaptive import ProgramError


def _physical_group(catalog, dataset, locations):
    # No cross-sheet inference, unpivot back-projection or merged row guessing.
    sources = dataset.get("sources", [])
    if len(sources) != 1 or sources[0].get("unpivot"):
        return None
    source = sources[0]
    sheet = catalog.sheets.get(source.get("sheet"))
    if not sheet:
        return None
    first = max(sheet.header_indices(source)) + 1
    start = max(first, source.get("start_row", first))
    end = min(len(sheet.rows), source.get("end_row", len(sheet.rows)))
    prefix = f"{sheet.file}/{sheet.name}!"
    numbers = []
    for location in locations:
        row = location.removeprefix(prefix)
        if row == location or not re.fullmatch(r"[1-9][0-9]{0,6}", row) or not start <= int(row) <= end:
            return None
        numbers.append(int(row))
    if len(set(numbers)) != len(numbers):
        return None
    return sheet, source, numbers


def _observe(group, heading, values, pair):
    sheet, source, numbers = group

    def match(v):
        label = normalized(str(v))
        return label == heading or re.sub(r"\([^()]*\)$", "", label) == heading

    hits = [i for i, v in enumerate(sheet.header_values(source), 1) if v is not None and match(v)]
    if len(hits) != 1:
        return None
    col = hits[0]
    title = sheet.header_label(source, col, verify=True)
    if not title or not match(title):
        return None
    shown = {e["source"] for e in pair}
    observations = []
    zero_count = 0
    distinct = set()
    for row, (location, value) in zip(numbers, values, strict=True):
        if sheet.merge_anchor(row, col) != (row, col):
            return None
        # No formula evaluation outside the contract. Blank, boolean and
        # formatted numeric text must not be confused with actual zero.
        raw = sheet.rows[row - 1][col - 1]
        if type(raw) not in (int, float, Decimal) or not Decimal(str(raw)).is_finite():
            return None
        zero = raw == 0
        if zero:
            zero_count += 1
        else:
            distinct.add((type(value), value))
        if location in shown:
            observations.append({"cell": f"{get_column_letter(col)}{row}", "value": str(raw)})
    if not zero_count or len(observations) != 2:
        return None
    return {"sheet": sheet.id, "header": str(title), "column": get_column_letter(col),
            "observations": observations, "checked_rows": len(numbers), "zero_rows": zero_count,
            "nonzero_rows": len(numbers) - zero_count, "distinct_values_on_nonzero_rows": len(distinct)}


def exclusion_evidence(catalog, datasets, rules, exc):
    """Describe only the usable values evaluated by this exact query."""
    details = exc.details
    query = details.get("query") or {}
    pair = details.get("conflict_examples") or []
    observed = getattr(exc, "unique_observations", None)
    if (exc.owner != "reference_mapping" or details.get("failure_code") != "lookup_duplicate"
            or query.get("aggregate") != "unique" or query.get("duplicates") != "identical"
            or query.get("dataset") != exc.dataset or exc.dataset not in datasets or len(pair) != 2
            or not observed or query.get("nulls") != "error"):
        return None
    try:
        group = _physical_group(catalog, datasets[exc.dataset], (row for row, _ in observed))
        if not group:
            return None
        evidence = []
        for rid, rule in rules.items():
            if rule.get("phase") != "scope_mapping" or not rule.get("quote"):
                continue
            heading = _zero(rule["quote"], set())
            if not heading:
                continue
            stats = _observe(group, heading, observed, pair)
            if stats:
                evidence.append({"rule_id": rid, "quote": rule["quote"], **stats})
        if not evidence or len(evidence) > 3:
            return None
        return {
            "possible_scope_rules": evidence,
            "guidance": "仅统计本次冲突查询实际选中的全部记录。先核对本条筛选是否也适用于本次参考表检查。"
                        "仅在原文授权时补充真实取数列和 where，再逐项目全量复查。不得直接删行、取首条、"
                        "忽略负数或把统计结果当作审批依据。零值以外仍无记录或值不一致时需继续核实。"
        }
    except (ChainError, ProgramError, TypeError, ValueError, LookupError, ArithmeticError):
        return None
