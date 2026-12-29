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
        # Count the full text before truncating it for the prompt.
        entries = Counter(
            (strval(r[i], None) if isinstance(r[i], dict) else str(r[i]))
            for r in rows[1:] if i < len(r) and r[i] not in (None, "")
        )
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
        result.append([i + 1, name, sum(entries.values()), len(entries),
                       [strval(v) for v in examples]])
    return dict(columns=result)


def column_evidence(inv):
    """Never promote a sample to a full list, including in older saved profiles."""
    complete, partial = {}, {}
    for code, sheet in inv["sheets"].items():
        if "columns" not in sheet:
            continue
        complete[code] = {}
        for col, title, filled, count, examples in sheet["columns"]:
            if not filled:
                continue
            label = str(col) + title
            clipped = any(len(v) >= 65 or v in {"(formula)", "(error)"} for v in examples)
            if count == len(set(examples)) == len(examples) and not clipped:
                if 1 < count <= 12:
                    complete[code][label] = examples
            else:
                partial.setdefault(code, {})[label] = dict(
                    complete=False, distinct_count=count, nonempty=filled, sample=examples[:2],
                )
    return complete, partial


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


def word_reader(files, refs, hashes):
    """Read paragraph structure from the same bytes and block IDs as the inventory."""
    from .calculation_run import NeedEvidence
    sources={Path(p).name:Path(p) for p in files if Path(p).suffix.lower()==".docx"}
    if not sources:
        return None
    cache={}

    def read(ref):
        if not isinstance(ref,str) or ref not in refs or refs[ref]["source"] not in sources:
            raise ValueError("word 需要本案 Word 原文的 R 编号。")
        row=refs[ref]
        name=row["source"]
        path=sources[name]
        data=path.read_bytes()
        sha=hashlib.sha256(data).hexdigest()
        if sha!=hashes.get(name):
            raise NeedEvidence(f"《{name}》已变更，不能沿用原件记录。")
        if name not in cache:
            facts={}
            parsed=parse_docx(path,paragraph_facts=facts,source_bytes=data)
            parsed.require_complete_structures()
            index={}
            offset=0
            for k,block in enumerate(parsed.blocks,1):
                if block.image or not block.text:
                    continue
                line=f"段{k} "+block.text.replace("\v"," ")
                lines=line.splitlines()
                if k in facts and len(lines)==1:
                    index[offset+1]=dict(facts[k],text=line,document_checkboxes=facts["checkbox_count"])
                elif block.kind=="table" and block.cells:
                    # Match md_table's nonempty logical rows. The second line is
                    # a Markdown separator and must never become a business row.
                    rows = [(n, row) for n,row in enumerate(block.cells,1)
                            if any(v not in (None,"") for v in row)]
                    if rows and len(lines)==len(rows)+1:
                        for pos, text in enumerate(lines):
                            item = dict(kind="table", text=text, block=k,
                                        headings=list(rows[0][1]), controls=None)
                            if pos==1:
                                item.update(kind="table_separator", cells=[], row=None)
                            else:
                                n,cells=rows[pos if pos==0 else pos-1]
                                item.update(row=n,cells=list(cells))
                            index[offset+pos+1]=item
                offset+=len((line+"\n").splitlines())
            cache[name]=index
        record=cache[name].get(row["row"])
        if not record or record["text"].strip()!=row["text"]:
            raise ValueError(f"{ref} 无法与原件中的段落或表格行逐字核对，请按原文编号查证。")
        return dict(record,source=name,sha256=sha,reference=ref)
    return read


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


def inspect_checks(files, inventory, binding, *, population=None):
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
        retained,omitted=0,set()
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
                if population is not None:
                    address=f"{name}/{title}!{pos}"
                    if address in population["excluded"]:
                        omitted.add(address)
                        continue
                    retained+=1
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
        if population is not None and (retained!=population["included"] or omitted!=population["excluded"]):
            raise NeedEvidence("核算明细与唯一性核查的原表行范围不一致，不能跳过冲突。")
        reports.append(dict(test=test, sources=locations, scanned=scanned, eligible=eligible,
                            groups=len(observed), hits=len(hits), examples=hits[:2]))
    return reports


def group_conflict(reports):
    issues=[]
    for report in reports:
        if report["hits"]:
            sample="，".join(f"{v['location']}第{v['column']}列为「{v['value'][:60]}」"
                            for v in report["examples"][0])
            issues.append(f"{report['test']['reason']}。共 {report['hits']} 组，例如{sample}。")
    return ("原表实际存在多个不同值，请确认这些记录如何处理。\n"+"\n".join(issues)) if issues else ""


def pending_groups(b, reports):
    """A primary-table group hypothesis is checked on the *computed* population.

    Never defer row-level or reference-table conflicts to a later filtering step.
    """
    return [r["test"] for r in reports if r["hits"] and r["test"]["table"]==b["primary"]
            and r["test"]["group"]!=["$row"]]


def audit_population(files,inv,raw,final,reports,receipt,excluded):
    from .calculation_run import NeedEvidence
    checks=pending_groups(raw,reports)
    if not checks:
        return {}
    def sources(b):
        table=b["tables"][b["primary"]]
        return sorted(p["source"] for p in table.get("parts",[table]))
    totals=receipt["checks"]
    if (sources(raw)!=sources(final) or len(set(sources(raw)))!=len(sources(raw))
            or len(excluded)!=totals["excluded"] or len(set(excluded))!=len(excluded)
            or totals["population_rows"]<=0):
        raise NeedEvidence("试算原表、剔除行或保留行与查证范围不一致，请核实原件。")
    population=dict(included=totals["population_rows"],excluded=set(excluded))
    actual=inspect_checks(files,inv,dict(raw,checks=checks),population=population)
    if group_conflict(actual):
        raise NeedEvidence("按本期核算范围筛选后仍有冲突。"+group_conflict(actual))
    return dict(result_id=receipt["result_id"],included=population["included"],
                excluded=len(excluded),reports=actual)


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
