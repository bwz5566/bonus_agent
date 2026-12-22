"""Attach only independently evidenced companion clauses to one comparison.

A short exclusion, a row witness and a column mapping may be separate clauses
of one answer. Never treat an entire answer as covered because of one clause.
"""
from __future__ import annotations

from decimal import Decimal
import re

from openpyxl.utils.cell import column_index_from_string

from bonus_agent.reference_comparison import _column_label, compile_comparisons


def _row_fact(sentence, sheet, zero_cell):
    """Every assertion must refer to an actual, unmerged cell on this row."""
    row = re.fullmatch(r"第([1-9][0-9]{0,6})行(.+)", sentence)
    if not row:
        return None
    n = int(row[1])
    if not 1 <= n <= len(sheet.rows):
        return None
    cells = []
    for part in re.split(r"[、，,]", row[2]):
        item = re.fullmatch(r"([A-Z]{1,3})(?:列)?(?:为|等于|=)([\w.-]+)", part)
        if not item:
            return None
        address = item[1] + str(n)
        index = column_index_from_string(item[1])
        if (address in cells or index > len(sheet.rows[n-1])
                or sheet.merge_anchor(n, index) != (n, index)):
            return None
        actual = sheet.rows[n-1][index-1]
        if address == zero_cell:
            if type(actual) not in (int, float, Decimal) or actual != 0 or item[2] != "0":
                return None
        elif not isinstance(actual, str) or actual != item[2]:
            return None
        cells.append(address)
    return cells if zero_cell in cells else None


def _columns(text):
    result = {}
    for word in re.split(r"[、,和与及](?=[A-Z]{1,3}列)", text):
        pair = re.fullmatch(r"([A-Z]{1,3})列([\w:()]+)", word)
        if not pair or pair[1] in result:
            return None
        result[pair[1]] = pair[2]
    return result or None


def _mapping(sentence, cat, scope, ds, op, trial, rules):
    """Compare all claimed coordinates to actual keys, values and aliases."""
    # One explicit key instruction, e.g. a choice between repeated headers.
    direct = re.fullmatch(r"(?:本期|本批|本次)?(?:用|采用|使用)([A-Z]{1,3})列([\w:()]+)与主表对应", sentence)
    if direct:
        src, = ds["sources"]
        actual = dict(_column_label(cat.sheets[src["sheet"]], src, field) for field in op["by"])
        if actual.get(direct[1]) == direct[2]:
            return {"key": direct[1]}
        return None
    spec = re.fullmatch(
        r"(?:本批|本次)?(\w+?)按(.+?)对应(\w+?)同一(\w+?)[,，](?:核对|比对|比较)"
        r"(?:有效明细的)?([^，,]+)(?:[,，]([\w.-]+)(?:与|和)([\w.-]+)同义)?", sentence)
    if not spec or spec[4] != trial["subject"]:
        return None
    source, = ds["sources"]
    sheet = cat.sheets[source["sheet"]]
    indicator = trial["nonzero_statement"].replace("（", "(").replace("）", ")")
    if spec[1] + "(" + sheet.id + ")" not in indicator:
        return None
    main = scope["datasets"][scope["population"]["dataset"]]
    if not main["sources"] or not (spec[3] == main["label"] or all(
            spec[3] in cat.sheets[s["sheet"]].name for s in main["sources"])):
        return None
    claimed = _columns(spec[2])
    if not claimed or len(claimed) != len(op["by"]):
        return None
    for field, key in op["by"].items():
        col, title = _column_label(sheet, source, field)
        names = {_column_label(cat.sheets[s["sheet"]], s, key)[1] for s in main["sources"]}
        # Date/month columns may be captioned with the business grain.
        # Require the actual primary rule and month-typed key on both sides.
        if (main["fields"][key]["kind"] == ds["fields"][field]["kind"] == "month"
                and (any("月份" in rules[rid]["quote"] for rid in main["fields"][key].get("rules", []))
                     or (sum(main["fields"][name]["kind"] == "month" for name in scope["population"]["keys"]) == 1
                         and any(re.search(r"月份.*(?:作为核对键|归为一个|作为主键)", rules[rid]["quote"])
                                 for rid in scope["population"].get("rules", []))))):
            names.add("月份")
        if claimed.get(col) not in {title, *names}:
            return None
    attrs = dict(_column_label(sheet, source, field) for field in op["pairs"].values())
    if attrs != _columns(spec[5]):
        return None
    if spec[6] and [(a["from"], a["to"]) for a in op["aliases"]] != [(spec[6], spec[7])]:
        return None
    return {"keys": sorted(claimed), "attributes": sorted(attrs), "alias": bool(spec[6])}


def _anchor(trial, question, op, source):
    cells = trial["zero_examples"]
    if len(cells) == 1:
        return cells[0]
    # Different values can both occur on zero rows. Anchor the reference
    # to the physical cell of the verified question, never the first row.
    claims = question.get("evidence") or question.get("source")
    if isinstance(claims, dict):
        claims = [claims]
    columns = {source["columns"][key] for key in op["pairs"].values()}
    matching = {trial["nonzero_column"] + str(c["row"]) for c in claims or []
                if isinstance(c, dict) and c.get("sheet") == trial["sheet"]
                and c.get("column") in columns and type(c.get("row")) is int} & set(cells)
    if len(matching) == 1:
        return matching.pop()


def answer_parts(cat, rules, trial):
    """Give each whole, non-overlapping sentence exactly one clause owner."""
    qid = trial["current_answer_id"]
    uid = "Rans_" + qid
    block = cat.blocks[uid]
    if block["authority"].get("id") != qid or block["where"] != qid:
        return None
    parts = [s.strip() for s in block["text"].split("。") if s.strip()]
    owners = {}
    for rid, item in rules.items():
        if item.get("unit") != uid:
            continue
        quote = item["quote"].strip().removesuffix("。")
        if (not rid.startswith(uid + ":") or item.get("id", rid) != rid
                or item.get("source") != {"file": block["file"], "where": qid}
                or item.get("phase") != "reference_mapping" or item.get("formula")
                or block["text"].count(quote) != 1):
            return None
        for sentence in quote.split("。"):
            s = sentence.strip()
            if parts.count(s) != 1 or s in owners:
                return None
            owners[s] = rid
    # An unindexed sentence can change the business result, even if it
    # was omitted by the author. Leave the ordinary author path available.
    if set(parts) != owners.keys():
        return None
    decision = owners.pop(trial["nonzero_statement"], None)
    return (decision, owners) if decision else None


def link_answer_clauses(cat, scope, candidate, rules, trial, decision, other, question):
    """Conservative optional citations. Coverage still rejects unsupported ones."""
    if not other:
        return {}
    check, = candidate["checks"]
    op = check["expr"]["compare_by_key"]
    detail = candidate["datasets"][op["dataset"]]
    src, = detail["sources"]
    sheet = cat.sheets[trial["sheet"]]
    _, heading = _column_label(sheet, src, op["nonzero"]["field"])
    heading = re.sub(r"\([^()]*\)$", "", heading)
    cell = _anchor(trial, question, op, src)
    proofs = {}
    for quote, rid in other.items():
        if cells := _row_fact(quote, sheet, cell):
            evidence = {"verified_cells": cells}
        elif mapping := _mapping(quote, cat, scope, detail, op, trial, rules):
            evidence = mapping
        else:
            action = re.fullmatch(r"(?:排除|剔除|不计入)(?:这|该)(?:条|笔)?零(\w+?)(?:行|记录|明细)", quote)
            if not action or not cell or len(action[1]) < 2 or not heading.endswith(action[1]):
                return None
            evidence = {"excluded_zero": cell}
        proofs.setdefault(rid, []).append(evidence)
    # Compile the original, independently checkable comparison *first*.
    # Additional citations cannot supply a missing predicate or operator.
    combined = {**scope["datasets"], **candidate["datasets"]}
    # Every other sentence in this same clause now has its own witness.
    # Pass only the exact operative sentence to the predicate parser.
    # Keep the original rule index and all cited IDs for review and replay.
    focused = {**rules, decision: {**rules[decision], "quote": trial["nonzero_statement"]}}
    compile_comparisons(cat, scope, combined, focused, [check])
    check["rules"].extend(rid for rid in proofs if rid not in check["rules"])
    return {rid: items[0] if len(items) == 1 else {"witnesses": items} for rid, items in proofs.items()}
