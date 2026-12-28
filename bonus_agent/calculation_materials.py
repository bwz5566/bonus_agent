"""Read original material on the Agent side. Never open an answer workbook here."""

from __future__ import annotations

import base64
import hashlib
from collections import Counter
from pathlib import Path

from bonus_agent.parsing.docs import parse_docx, parse_pptx
from bonus_core.calculator.tables import read_tables


def text_evidence(path, decorative):
    if path.suffix.lower() in {".txt", ".md"}:
        return path.read_text("utf-8-sig")
    parsed = {".docx": parse_docx, ".pptx": parse_pptx}[path.suffix.lower()](path)
    parsed.require_complete_structures()
    lines = []
    for i, block in enumerate(parsed.blocks, 1):
        if block.image:
            code = hashlib.sha256(block.image).hexdigest()
            if code not in decorative:
                raise ValueError(f"{path.name} 图片 {i} 未核对，须先检查用途。摘要 {code}")
        elif block.text:
            lines.append((f"第{block.page}页 " if block.page else f"段{i} ") + block.text.replace("\v", " "))
    return "\n".join(lines)


def profile(rows):
    width = max((len(r) for r in rows), default=0)

    def strval(v, limit=65):
        if isinstance(v, dict):
            if "excel_ratio" in v:
                return str(v["excel_ratio"]) + "(Excel比例)"
            return "(" + "/".join(v) + ")"
        return str(v)[:limit].replace("\n", " ")

    if len(rows) * width <= 90 and len(rows) <= 25:
        return dict(rows=[[strval(v, None) if v is not None else "" for v in r] for r in rows])
    result = []
    for i in range(width):
        entries = Counter(strval(r[i]) for r in rows[1:] if i < len(r) and r[i] not in (None, ""))
        if not entries and (i >= len(rows[0]) or not rows[0][i]):
            continue
        name = strval(rows[0][i]) if i < len(rows[0]) else ""
        monthly = (
            entries
            and len(entries) <= 60
            and all(len(v) == 6 and v.isdigit() and 1 <= int(v[-2:]) <= 12 for v in entries)
        )
        examples = sorted(entries) if monthly else list(entries) if len(entries) <= 8 else list(entries)[:1]
        for special in ["(formula)", "(error)"]:
            if special in entries and special not in examples:
                examples.append(special)
        result.append([i + 1, name, sum(entries.values()), len(entries), examples])
    return dict(columns=result)


def inventory(files, *, decorative=()):
    """Paths are selected by the user/host. The model cannot supply local paths."""
    ids = set()
    docs = {}
    sheets = {}
    for f in files:
        p = Path(f)
        if p.name in ids:
            raise ValueError("本批文件名重复，请先区分。")
        ids.add(p.name)
        if p.suffix.lower() not in {".xlsx", ".csv"}:
            docs[p.name] = text_evidence(p, decorative)
            continue
        blob = p.read_bytes()
        for title, rows in read_tables(p.name, blob)["sheets"].items():
            code = "T" + str(len(sheets) + 1)
            sheets[code] = dict(
                name=p.name,
                sheet=title,
                count=len(rows),
                sha256=hashlib.sha256(blob).hexdigest(),
                **profile(rows),
            )
    return dict(documents=docs, sheets=sheets)


def source_reader(files, inventory):
    """One verified workbook per original for a batch of physical checks."""
    from .calculation_run import NeedEvidence

    sources = {Path(path).name: Path(path) for path in files}
    cache = {}

    def read(code):
        source = inventory["sheets"][code]
        name = source["name"]
        if name not in cache:
            raw = sources[name].read_bytes()
            if hashlib.sha256(raw).hexdigest() != source["sha256"]:
                raise NeedEvidence(f"《{name}》已变更，不能沿用原检查范围。")
            cache[name] = read_tables(name, raw)["sheets"]
        return cache[name][source["sheet"]]

    return read


def inspect_checks(files, inventory, binding):
    """Check proposed uniqueness assumptions on physical rows, never on samples."""
    from bonus_core.calculator.tables import source_columns, value_of
    from .calculation_run import NeedEvidence
    from .calculation_contracts import check_probes

    check_probes(binding)
    read = source_reader(files, inventory)
    reports = []
    for test in binding.get("checks", []):
        alias = test["table"]
        table = binding["tables"][alias]
        per_row = test["group"] == ["$row"]
        names = set(test["values"] + test.get("blank", []) + test.get("nonzero", []))
        names.update(test.get("equals", {}))
        if not per_row:
            names.update(test["group"])
        observed = {}
        eligible = scanned = 0
        locations = []
        for part in table.get("parts", [table]):
            source = inventory["sheets"][part["source"]]
            name, title = source["name"], source["sheet"]
            rows = read(part["source"])
            fields = {f: dict(column=part["fields"][f][0], kind=part["fields"][f][1]) for f in names}
            start, end, cols = source_columns(alias, part, fields, rows)
            equals = {f: value_of(value, fields[f]) for f, value in test.get("equals", {}).items()}
            locations.append(dict(file=name, sheet=title, start=start, end=end, fields=fields))
            for pos in range(start, end + 1):
                scanned += 1
                row = rows[pos-1]
                if not any(x is not None and x != "" for x in row):
                    continue
                location = f"《{name}》{title} 第{pos}行"
                def cell(f):
                    raw = row[cols[f]] if cols[f] < len(row) else None
                    if isinstance(raw, str):
                        raw = raw.strip()
                    if f in test.get("blank", []) and raw not in (None, "") and (
                        not isinstance(raw, dict) or set(raw) == {"excel_ratio"}
                    ):
                        return True
                    try:
                        return value_of(raw, fields[f])
                    except (ValueError, ArithmeticError) as exc:
                        raise NeedEvidence(f"{location}第{cols[f]+1}列不能核实：{exc}") from exc

                if any(cell(f) != value for f, value in equals.items()):
                    continue
                if any(cell(f) is not None for f in test.get("blank", [])):
                    continue
                if any(cell(f) == 0 for f in test.get("nonzero", [])):
                    continue
                if any(cell(f) is None for f in test.get("nonzero", [])):
                    raise NeedEvidence(f"{location}非零筛选列缺值，无法判断是否计入。")
                key = (part["source"], pos) if per_row else tuple(cell(f) for f in test["group"])
                if None in key:
                    raise NeedEvidence(f"{location}的分组键缺值，无法核实「{test['reason']}」。")
                eligible += 1
                group = observed.setdefault(key, {})
                for field in test["values"]:
                    # A row checks alternative columns. Across rows each column
                    # has its own domain (a person's name is not their share).
                    seen = group.setdefault(None if per_row else field, {})
                    v = cell(field)
                    if v is not None and len(seen) < 2:
                        seen.setdefault(v, dict(location=location, column=cols[field]+1, value=str(v)))
        hits = [list(seen.values()) for group in observed.values() for seen in group.values() if len(seen) > 1]
        reports.append(dict(test=test, sources=locations, scanned=scanned, eligible=eligible,
                            groups=len(observed), hits=len(hits), examples=hits[:2]))
    return reports


async def import_sheets(client, files, inventory):
    by_name = {Path(p).name: Path(p) for p in files}
    seen = {}
    records = {}
    for code, table in inventory["sheets"].items():
        name = table["name"]
        if name not in seen:
            raw = by_name[name].read_bytes()
            if hashlib.sha256(raw).hexdigest() != table["sha256"]:
                raise ValueError(f"{name} 已发生变化，请重新盘点。")
            rec = await client.call("bonus_import", name=name, content_base64=base64.b64encode(raw).decode())
            if rec.get("sha256") != table["sha256"]:
                raise ValueError(f"{name} 导入未核验。{rec.get('error')}")
            seen[name] = rec
        rec = seen[name]
        if rec["sheets"].get(table["sheet"]) != table["count"]:
            raise ValueError(f"{name} 工作表行数不一致。")
        records[code] = dict(source_id=rec["source_id"], sheet=table["sheet"])
    return records
