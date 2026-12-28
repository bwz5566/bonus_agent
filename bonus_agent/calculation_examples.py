"""Ground quoted quantities and physical row references without evaluating document text."""
from __future__ import annotations

import re
from decimal import Decimal

from openpyxl.utils.cell import column_index_from_string

from .calculation_contracts import InvalidReply

NUMBER = r"[-+−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
# Units label source quantities, not conversion instructions. Never infer an FX rate.
_MONEY = r"美元|欧元|日元|港元|英镑|人民币|元|USD|CNY|RMB|EUR|HKD|JPY|GBP"
_COUNT = r"件|支|台|箱|笔|单|个|张|套|吨|公斤|千克|小时|分钟|天|日|个月|月|人|次|米|千米|辆|千瓦时"
_UNIT = rf"(?:[%％‰]|(?:{_MONEY}|{_COUNT})(?:[/／](?:人|日|天|月|年|小时|件))?)"
_QUANTITY = re.compile(rf"(?P<num>{NUMBER})(?P<suffix>\s*{_UNIT})?", re.I)
_ROW = re.compile(r"第\s*(\d+)\s*行")
_CELL = re.compile(r"(?<![A-Za-z0-9_!])\$?([A-Z]{1,3})\$?([1-9]\d{0,6})(?![A-Za-z0-9_])")
_HYPOTHETICAL = re.compile("假设|假如|虚构|模拟|若按|如按|假定|若为|☐")


def quantity(text):
    m = _QUANTITY.fullmatch(str(text).strip())
    if not m:
        raise ValueError("无法确定算例数字或单位。")
    number = Decimal(m["num"].replace(",", "").replace("−", "-"))
    unit = (m["suffix"] or "").strip()
    if unit in ("%", "％", "‰"):
        return number.scaleb(-3 if unit == "‰" else -2)
    return number


def _tokens(line):
    for m in _QUANTITY.finditer(line):
        before = line[:m.start()]
        after = line[m.end():]
        if (re.search(r"(?:[A-Za-z0-9_$]|第|段|[−+.-]|\d,)$", before)
                or re.match(r"(?:\d|[.,]\d|[万亿千百]|[A-Za-z])", after)):
            continue
        yield m


def _cells(line):
    for m in _CELL.finditer(line):
        col = column_index_from_string(m[1])
        row = int(m[2])
        if col <= 16384 and row <= 1048576:
            yield m, col, row


def _neighbours(evidence, ref):
    """Only contiguous text within one document. IDs are not row numbers."""
    if type(ref.get("row")) is not int or not ref.get("source"):
        return {}, None
    return {r["row"]: r["text"] for r in evidence.values()
            if r.get("source") == ref["source"] and type(r.get("row")) is int}, ref["row"]


def _cell_value(line, row, column, value):
    cells = list(_cells(line))
    if not column or {v[2] for v in cells} != {row}:
        return False
    for i, (m, col, _) in enumerate(cells):
        if col != column:
            continue
        end = cells[i+1][0].start() if i+1 < len(cells) else len(line)
        segment = line[m.end():end].split("|")[0]
        if [n.group() for n in _tokens(segment)] == [value]:
            return True
    return False


def _linked(line, ref, row, value, p):
    rows, pos = _neighbours(p["evidence"], ref)
    if not rows:
        return False
    prior = rows.get(pos-1, "")
    # A worked calculation following a labelled source row must actually
    # reuse its operands, not merely be adjacent to an arbitrary record.
    if re.search("示例|算例|例[:：]", line) and not _HYPOTHETICAL.search(prior):
        cells = list(_cells(prior))
        if cells and {r for _, _, r in cells} == {row}:
            operands = {m.group("num") for m in _tokens(line) if m.group() != value}
            shared = {m.group("num") for m in _tokens(prior)} & operands
            columns = set(p.get("example_columns", {}).values())
            if len(shared) >= 2 and len({c for _, c, _ in cells} & columns) >= 2:
                return True
    # A uniform statement may qualify an immediately following table. Require
    # an explicit single row AND corroboration of the quantity on that row.
    if not re.search("均为|均是|全部为|一律为", line):
        return False
    matches = []
    for i in range(pos+1, pos+65):
        text = rows.get(i, "")
        if "|" not in text or _HYPOTHETICAL.search(text):
            break
        if _ROW.findall(text) == [str(row)]:
            matches.append(text)
    if len(matches) != 1:
        return False
    if value in {n.group() for n in _tokens(matches[0])}:
        return True
    # "late by N days" corroborates a negative difference only when the
    # original statement itself explicitly specifies that signed difference.
    return (value.startswith(("−", "-")) and value.endswith(("日", "天"))
            and re.search(r"晚\s*" + re.escape(value[1:]) + r"(?!\d)", matches[0]) is not None)


def validate_examples(items, p):
    faults, seen = [], set()
    for i, x in enumerate(items, 1):
        if not isinstance(x, dict):
            faults.append(f"第{i}项缺少算例对象")
            continue
        row, mid, code, value = (x.get(k) for k in ("row", "metric", "ref", "value"))
        errors = []
        if not isinstance(mid, str) or mid not in p["metrics"] | p["outputs"]:
            errors.append("指标代号未定义")
        if type(row) is not int or not 0 < row <= 1048576:
            errors.append("需填写主表行号")
        if not isinstance(code, str) or code not in p["evidence"]:
            errors.append("未引用本案原文")
        if not errors:
            ref = p["evidence"][code]
            line = ref["text"]
            spans = list(_tokens(line))
            tokens = {n.group() for n in spans}
            # A legacy payout check may cite only the number. Its original
            # must supply one unambiguous, unscaled currency amount.
            if mid in p["outputs"] and isinstance(value, str):
                suffixes = {(n["suffix"] or "").strip() for n in spans if n["num"] == value}
                if len(suffixes) == 1 and re.fullmatch(_MONEY, next(iter(suffixes)), re.I):
                    tokens.add(value)
            if not isinstance(value, str) or value not in tokens:
                errors.append("数值、正负号或单位与原文不一致")
            rows = _ROW.findall(line)
            if _HYPOTHETICAL.search(line):
                errors.append("假设或未选项不能作实测依据")
            elif rows:
                if rows != [str(row)] or row not in p["example_rows"]:
                    errors.append("原文没有唯一对应的主表行")
            elif isinstance(value, str):
                col = p.get("example_columns", {}).get(mid)
                if not _cell_value(line, row, col, value) and not _linked(line, ref, row, value, p):
                    errors.append("找不到对应列的单元格或同一原件中相互印证的行号与数值")
            if (row, mid) in seen:
                errors.append("同一行指标重复")
            seen.add((row, mid))
        if errors:
            faults.append(f"第{i}项 {code} {mid}（行{row}）" + "，".join(errors))
    if faults:
        raise InvalidReply("examples", "；".join(faults))


def protect_examples(previous, corrected, packet):
    """Keep all valid tests fixed. A reference correction cannot alter a payout target."""
    if not isinstance(corrected, list) or len(corrected) < len(previous):
        raise InvalidReply("examples", "不能删去原有算例。")
    for old, new in zip(previous, corrected):
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise InvalidReply("examples", "需要逐项核查原算例。")
        if old == new:
            continue
        try:
            validate_examples([old], packet)
        except InvalidReply:
            try:
                same = quantity(old.get("value")) == quantity(new.get("value"))
            except ValueError:
                same = False
            if same and all(old.get(k) == new.get(k) for k in ("row", "metric")):
                continue
        raise InvalidReply("examples", "不能修改已通过的样例、行号、指标或数值。")
