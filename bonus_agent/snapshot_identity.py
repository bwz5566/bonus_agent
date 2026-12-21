"""Evidence for a missing physical identity on a monetary detail snapshot.

Add one column to an unreviewed draft only. This never changes a lookup key,
removes records, combines rows, approves a draft or updates an old receipt.
"""
from __future__ import annotations

import re
from copy import deepcopy

from openpyxl.utils import column_index_from_string, get_column_letter

from bonus_agent.adaptive_rules import normalized
from bonus_core.engine.adaptive import ProgramError


def _original_column(sheet, src, group, value):
    if (set(src) - {"sheet", "header_row", "columns", "start_row", "end_row"}
            or type(src.get("header_row")) is not int or not 1 <= src["header_row"] < len(sheet.rows)
            or src.get("start_row", src["header_row"] + 1) != src["header_row"] + 1
            or src.get("end_row", len(sheet.rows)) != len(sheet.rows)
            or sheet.merges):
        return None
    columns = src.get("columns")
    if (not isinstance(columns, dict) or set(columns) != {group, value}
            or any(not isinstance(c, str) or not re.fullmatch("[A-Z]{1,3}", c) for c in columns.values())):
        return None
    names = [normalized(v) if isinstance(v, str) else "" for v in sheet.rows[src["header_row"] - 1]]
    money = column_index_from_string(columns[value]) - 1
    amounts = [j for j, title in enumerate(names) if re.search(r"金额|余额|欠款|回款|应收|应付|本位币|原币|amount|balance", title, re.I)]
    if amounts != [money] or "金额" not in names[money]:
        return None
    i = column_index_from_string(columns[group]) - 1
    if i >= len(names) or names.count(names[i]) != 1:
        return None
    entity = re.fullmatch(r"(\w+?)(?:简称|名称)", names[i])
    if not entity:
        return None
    choices = [j for j, h in enumerate(names) if h in {entity[1] + "编码", entity[1] + "编号"}]
    if len(choices) != 1:
        return None
    j = choices[0]
    col = get_column_letter(j + 1)
    if col in columns.values():
        return None
    keys, groups = set(), set()
    for row in sheet.rows[src["header_row"]:]:
        if (len(row) <= max(i, j, money) or row[i] is None or row[j] is None
                or row[money] is None or not str(row[money]).strip()):
            return None
        key, title = normalized(str(row[j])), normalized(str(row[i]))
        if not key or not title or key in keys:
            return None
        keys.add(key)
        groups.add(title)
    if len(groups) >= len(keys):
        return None
    return col, names[j], len(keys)


def attach_snapshot_identities(cat, scope, reference, rules, period):
    """The original rule must request an amount for this exact group."""
    from bonus_agent.adaptive_compiler import (
        _reference_amount_definition, _reference_amount_binding, _source_term,
    )

    datasets = reference["datasets"]
    seen = [s.get("sheet") for d in (*scope["datasets"].values(), *datasets.values()) for s in d["sources"]]
    changes = []
    for name, data in list(datasets.items()):
        if (data["grain"].get("kind") != "detail" or len(data["sources"]) != 1
                or data["grain"].get("keys") or len(data["fields"]) != 2
                or "source_account_id" in data["fields"] or data.get("relationships")):
            continue
        source = data["sources"][0]
        if seen.count(source.get("sheet")) != 1:
            continue
        fields = data["fields"]
        groups = [k for k, v in fields.items() if v.get("kind") in ("text", "id")]
        amounts = [k for k, v in fields.items() if v.get("kind") == "money"]
        if len(groups) != 1 or len(amounts) != 1:
            continue
        group, value = groups[0], amounts[0]
        for rid in data.get("rules", []):
            rule = rules.get(rid, {})
            if rule.get("phase") != "coefficient_policy" or rule.get("formula"):
                continue
            match = _reference_amount_definition(rule["quote"])
            if not match:
                continue
            sid = source.get("sheet")
            sheet = cat.sheets.get(sid) if isinstance(sid, str) else None
            if sheet is None:
                continue
            subject = _source_term(match[2]).removesuffix("金额")
            if len(subject) < 2 or subject not in _source_term(sheet.file + " " + sheet.name):
                continue
            if fields[value].get("nullable", True) or not (original := _original_column(sheet, source, group, value)):
                continue
            col, heading, size = original
            draft = deepcopy(data)
            draft["fields"]["source_account_id"] = {"kind": "id", "nullable": False}
            draft["sources"][0]["columns"]["source_account_id"] = col
            proof = {}
            try:
                linked = _reference_amount_binding(cat, scope, {name: draft}, match,
                                                   period=period, detail_proof=proof)
            except (ProgramError, ValueError, IndexError, KeyError):
                continue  # The normal source reader reports invalid drafts.
            if (not linked or linked[2:] != (name, group, value)
                    or proof.get("actual_rows") != size
                    or proof.get("physical_identity_fields") != [group, "source_account_id"]
                    or not proof.get("actual_groups_with_multiple_distinct_records")):
                continue
            datasets[name] = draft
            changes.append({"dataset": name, "rule": rid, "sheet": sheet.id, "column": col, "heading": heading,
                            "group": group, "rows": size, "groups": proof["actual_groups"],
                            "identity_digest": proof["actual_identity_digest"]})
            break
    return changes
