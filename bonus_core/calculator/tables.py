"""Explicit source bindings shared by inline data, CSV and XLSX inputs."""

from __future__ import annotations

import csv
import re
from datetime import date, datetime
from io import BytesIO, StringIO
from pathlib import PurePath
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from bonus_core.data.numeric import normalize_number
from bonus_core.engine.adaptive import Dataset, ProgramError, Record, contract

KINDS = ("text", "id", "money", "ratio", "number", "bool", "date", "month", "marker")
MAX_BYTES = 50 * 1024**2
MAX_CELLS = 2_000_000


def require(ok, message, **details):
    if not ok:
        raise ProgramError(message, **details)


def label(name):
    require(
        isinstance(name, str)
        and name == name.strip()
        and 0 < len(name) <= 160
        and not re.search(r"[\x00-\x1f]", name),
        "名称必须是非空短文本，不能带首尾空格。",
    )
    return name


def scalar(v):
    if isinstance(v, datetime):
        return v.date().isoformat() if not v.time().isoformat().strip("0:") else v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float):
        return str(v)
    return v


def read_tables(name, data):
    """Preserve physical positions, including blank lines. Do not run or trust formulas."""
    label(name)
    require(
        not re.search(r'[<>:"/\\|?*]', name) and 0 < len(data) <= MAX_BYTES,
        "请给出普通文件名和 1 字节至 50 MiB 的非空原件。",
    )
    kind = PurePath(name).suffix.lower()
    require(kind in (".xlsx", ".csv"), "仅支持 XLSX 和 UTF-8 CSV 数据表。制度文字由 Agent 读取。")
    sheets, cells = {}, 0
    if kind == ".csv":
        rows = []
        for row in csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True):
            cells += max(1, len(row))
            require(cells <= MAX_CELLS, "CSV 数据量超过上限，请按完整业务分组拆分。")
            rows.append(row)
        sheets["CSV"] = rows
    else:
        with ZipFile(BytesIO(data)) as archive:
            require(
                len(archive.filelist) <= 5000 and sum(i.file_size for i in archive.filelist) <= 256 * 1024**2,
                "工作簿解压后过大，请只提供需要的表。",
            )
        book = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            for sheet in book.worksheets:
                rows = []
                # Some producers write stale dimensions. Don't truncate the input to that hint.
                sheet.reset_dimensions()
                for line in sheet.iter_rows():
                    cells += max(1, len(line))
                    require(cells <= MAX_CELLS, "工作簿超过单次读取上限，请去除多余空白区域或拆分。")
                    row = []
                    for c in line:
                        if c.data_type in ("f", "e"):
                            row.append({"formula" if c.data_type == "f" else "error": str(c.value)})
                        else:
                            value = scalar(c.value)
                            if isinstance(c.value, (int, float)) and "%" in c.number_format:
                                value = {"excel_ratio": value}
                            row.append(value)
                    rows.append(row)
                sheets[sheet.title] = rows
        finally:
            book.close()
    require(any(sheets.values()), "数据表为空。")
    return {"name": name, "sheets": sheets}


def column_spec(spec):
    if isinstance(spec, str):
        spec = {"kind": spec}
    contract(spec, required=("kind",), optional=("column", "unit"), label="列定义")
    kind, unit = spec["kind"], spec.get("unit", "raw")
    require(kind in KINDS, f"未知列类型 {kind}，可选 {KINDS}。")
    extra = {"ratio": ("percent", "permille"), "money": ("wan", "yi")}.get(kind, ())
    require(unit in ("raw", *extra), f"{kind} 不适用单位 {unit}。")
    return spec


def value_of(value, spec):
    kind = spec["kind"]
    if isinstance(value, dict) and set(value) == {"excel_ratio"}:
        require(
            kind == "ratio" and spec.get("unit", "raw") == "raw",
            "Excel 百分比单元格已按小数存储，请绑定 ratio 原值，避免再次除以 100。",
        )
        value = value["excel_ratio"]
    require(
        not isinstance(value, (dict, list)),
        "该单元格含公式、错误或非标量。请用原始列重建算式或提供已复核的值。",
    )
    if value is None or value == "":
        return None
    if kind == "marker":
        require(type(value) in (int, float, str), "筛选标记须为数字或文字。")
        return str(value)
    if kind in ("text", "id"):
        require(isinstance(value, str) or type(value) is int, "文字或编号不能直接取小数或布尔值。")
        return str(value)
    if kind == "bool":
        require(type(value) is bool, "需要 true 或 false。")
        return value
    if kind == "month":
        text = str(value)
        require(re.fullmatch(r"\d{4}-?\d{2}", text), "月份须为 YYYYMM 或 YYYY-MM。")
        return datetime.strptime(text.replace("-", ""), "%Y%m").strftime("%Y%m")
    if kind == "date":
        require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "日期须为 YYYY-MM-DD。")
        return date.fromisoformat(value)
    n = normalize_number(value, kind=kind, unit=spec.get("unit", "raw"))
    require(kind != "number" or not n.explicit_unit, "含单位的值请明确选择 money 或 ratio。")
    require(
        len(n.value.as_tuple().digits) <= 38 and abs(n.value.as_tuple().exponent) <= 38,
        "数字精度或数量级超出支持范围。",
    )
    return n.value


def source_columns(ds, spec, fields, rows):
    """Resolve a workbook schema once, for execution and read-only inspection."""
    header = spec.get("header", 1)
    start = spec.get("start", header + 1)
    end = spec.get("end", len(rows))
    require(
        all(type(x) is int for x in (header, start, end)) and 0 <= header < start <= end <= len(rows),
        f"{ds} 指定行区间无效，请核对表头、起止行及实际行数 {len(rows)}。",
    )
    titles = rows[header - 1] if header else []
    positions = {}
    for k, f in fields.items():
        col = f.get("column", k)
        if type(col) is int and 1 <= col <= 16384:
            positions[k] = col - 1
        else:
            require(
                isinstance(col, str) and titles.count(col) == 1,
                f"{ds} 在表头第 {header} 行找不到唯一列 {col}，同名列请用从 1 开始的列号。",
                dataset=ds,
            )
            positions[k] = titles.index(col)
    width = max(map(len, rows))
    require(all(i < width for i in positions.values()), f"{ds} 指定列超出实际宽度。")
    return start, end, positions


def physical_rows(ds, spec, fields, fetch):
    if "result_id" in spec:
        require(
            set(spec) == {"fields", "result_id", "view"},
            f"{ds} 复用中间表应只指定 result_id、view 和 fields。",
        )
        for pos, row in enumerate(fetch(spec["result_id"], spec["view"]), 1):
            yield f"{spec['result_id']}/{spec['view']}!{pos}", row, {k: k for k in row}
        return
    if "rows" in spec:
        require(
            set(spec) == {"rows", "fields"} and isinstance(spec["rows"], list),
            f"{ds} 内联 rows 与文件绑定不能混用。",
        )
        for pos, row in enumerate(spec["rows"], 1):
            require(isinstance(row, dict), f"{ds} 第 {pos} 行须为对象。")
            yield f"{ds}!{pos}", row, {k: k for k in row}
        return
    require("source_id" in spec and "sheet" in spec, f"{ds} 需指定 rows，或 source_id 和 sheet。")
    source = fetch(spec["source_id"])
    sheet = spec["sheet"]
    rows = source["sheets"].get(sheet)
    require(rows is not None, f"{ds} 找不到工作表 {sheet}，请核对原表。")
    start, end, positions = source_columns(ds, spec, fields, rows)
    for pos in range(start, end + 1):
        row = rows[pos - 1]
        if all(v in ("", None) for v in row):
            continue
        values = {k: row[i] if i < len(row) else None for k, i in positions.items()}
        yield (
            f"{source['name']}/{sheet}!{pos}",
            values,
            {k: get_column_letter(i + 1) for k, i in positions.items()},
        )


def bind(tables, fetch):
    require(isinstance(tables, dict) and len(tables) <= 50, "tables 应为按名称组织的数据表对象，最多 50 张表。")
    result = {}
    for ds, spec in tables.items():
        require(not label(ds).startswith("$"), "数据集名不能使用 $ 前缀。")
        if isinstance(spec, dict) and set(spec) == {"parts"}:
            parts = spec["parts"]
            require(isinstance(parts, list) and 1 <= len(parts) <= 50, "合并表请指定 1 到 50 个原表范围。")
            merged = []
            common = None
            origins = set()
            for part in parts:
                require(
                    isinstance(part, dict) and "source_id" in part and "parts" not in part,
                    "合并表的每个部分必须绑定到原文件。",
                )
                sub = bind({ds: part}, fetch)[ds]
                types = {n: {"kind": f["kind"]} for n, f in sub.fields.items()}
                if common is None:
                    common = types
                require(common == types, f"{ds} 合并表的列别名和类型不一致。", dataset=ds)
                for record in sub.rows:
                    # Prevent overlapping imports without dropping equal physical rows.
                    loc = (part["source_id"], record.source)
                    require(loc not in origins, f"{ds} 重复导入同一原件位置 {record.source}。", dataset=ds)
                    origins.add(loc)
                    merged.append(record)
                require(len(merged) * len(common) <= MAX_CELLS, "合并后过大，请减少字段。")
            result[ds] = Dataset(common, tuple(merged))
            continue
        contract(
            spec,
            required=("fields",),
            optional=("rows", "source_id", "sheet", "header", "start", "end", "result_id", "view"),
            label=ds,
        )
        require("view" not in spec or "result_id" in spec, "使用 view 时请指定 result_id。")
        require(
            isinstance(spec["fields"], dict) and 1 <= len(spec["fields"]) <= 250, f"{ds} 需要声明字段类型。"
        )
        fields = {label(k): column_spec(f) for k, f in spec["fields"].items()}
        rows = []
        for origin, row, cols in physical_rows(ds, spec, fields, fetch):
            values, cells = {}, {}
            for k, f in fields.items():
                col = f.get("column", k) if "rows" in spec or "result_id" in spec else k
                require(
                    col in row, f"{origin} 未找到 {col}，空值请显式填写 null。", dataset=ds, location=origin
                )
                cells[k] = f"{origin} · {cols[col]}"
                try:
                    values[k] = value_of(row[col], f)
                except (ValueError, ArithmeticError) as exc:
                    raise ProgramError(
                        f"{origin} 的 {k} 列无法使用。{exc}", dataset=ds, location=cells[k], kind="data"
                    ) from None
            rows.append(Record(values, origin, cells))
        result[ds] = Dataset(fields, tuple(rows))
    require(
        sum(len(t.rows) * len(t.fields) for t in result.values()) <= MAX_CELLS,
        "本次绑定单元格过多，请减少未用字段。",
    )
    return result
