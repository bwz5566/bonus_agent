"""Immutable evidence and calculation drafts. No LLM, workflow runner, or approval state."""

import json
import re
from decimal import Decimal, ROUND_HALF_UP, localcontext
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from bonus_core.calculator.tables import label, require
from .calculator import digest, encode, page
from .outcomes import progress, REQUIRED


def document(name, raw):
    from bonus_agent.parsing.docs import parse_docx, parse_pptx

    label(name)
    require(
        not re.search(r'[<>:"/\\|?*]', name) and 0 < len(raw) <= 50 * 1024**2, "请用普通文件名和非空原件。"
    )
    suffix = Path(name).suffix.lower()
    if suffix in (".txt", ".md"):
        blocks = [[str(i), "text", text] for i, text in enumerate(raw.decode("utf-8-sig").splitlines(), 1)]
        require(0 < len(blocks) <= 100000, "制度文本行数超限或为空。")
        return dict(name=name, sheets={}, blocks=blocks, images=[])
    with ZipFile(BytesIO(raw)) as package:
        require(
            len(package.infolist()) <= 10000
            and sum(x.file_size for x in package.infolist()) <= 128 * 1024**2,
            "文档展开后过大，请按章节拆分。",
        )
    if suffix == ".docx":
        parsed = parse_docx(Path(name), source_bytes=raw)
    else:
        # The parser requires a filename. Isolate it from any caller-supplied path.
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            path = Path(folder) / "slides.pptx"
            path.write_bytes(raw)
            parsed = parse_pptx(path)
    parsed.require_complete_structures()
    blocks, images = [], []
    for i, b in enumerate(parsed.blocks, 1):
        location = f"段{i}" + (f" 第{b.page}页" if b.page else "") + (f" {b.where}" if b.where else "")
        if b.image:
            images.append(dict(location=location, sha256=digest(b.image), mime=b.mime))
        if b.cells:
            for j, row in enumerate(b.cells, 1):
                blocks.append([f"{location} 行{j}", "table", row])
        elif b.text:
            for start in range(0, len(b.text), 6000):
                blocks.append([location, b.kind, b.text[start : start + 6000]])
    require(blocks or images, "制度没有可读取的内容。")
    return dict(name=name, sheets={}, blocks=blocks, images=images)


def load(store, revision):
    return json.loads(store._load("workpapers", revision))


def inspect_source(store, revision, source, sheet, view, terms, columns, offset, limit):
    from bonus_agent.calculation_materials import profile

    paper = load(store, revision)
    require(source in paper["sources"], "原件代号不在当前草稿中。")
    sid = paper["sources"][source]
    raw = store.source(sid)
    info = dict(source=source, source_id=sid, name=raw["name"], sha256=raw["sha256"])
    if "blocks" in raw:
        require(view in ("auto", "text") and not sheet and not columns, "文档请省略工作表和选列。")
        rows = raw["blocks"]
        info.update(images=raw["images"], layout=["原文位置", "类型", "内容"])
    else:
        sheets = raw["sheets"]
        if not sheet and len(sheets) == 1:
            sheet = next(iter(sheets))
        require(sheet in sheets, "请指定工作表名。候选 " + str(list(sheets)[:12]))
        rows = sheets[sheet]
        info.update(sheet=sheet, source_rows=len(rows))
        if view == "rows":
            require(not terms, "原表行按物理位置读，请勿同时指定检索词。")
            return dict(
                info,
                **{
                    k: v
                    for k, v in store.inspect(sid, sheet, offset, limit, columns, None).items()
                    if k not in info
                },
            )
        require(view in ("auto", "profile") and not columns, "按列号选取原行请用 rows。")
        summary = profile(rows)
        if "columns" in summary:
            rows = summary["columns"]
            info["layout"] = ["列号", "首行", "非空数", "不同值数", "样例（长值截断）"]
        else:
            rows = [[i, row] for i, row in enumerate(summary["rows"], 1)]
            info["layout"] = ["行号", "单元格文本"]
    if terms:
        require(len(terms) <= 20 and all(0 < len(t) <= 120 for t in terms), "需提供简短检索词。")
        rows = [r for r in rows if any(t.casefold() in str(r).casefold() for t in terms)]
    return dict(info, **page(rows, offset, limit))


TOP = {
    "resolutions",
    "target",
    "tables",
    "primary",
    "keys",
    "period",
    "where",
    "metrics",
    "amount",
    "gross",
    "net",
    "holds",
    "schedules",
    "checks",
    "digits",
    "notes",
}


def syntax_feedback(draft):
    """Use the runtime grammar, including supported keyword-call spellings."""
    from ..calculation_expression import expression

    errors = {}
    specs = draft.get("metrics", {})
    aliases = {name: name for name in specs}
    for key, spec in specs.items():
        if isinstance(spec, dict) and set(spec) == {"val"}:
            spec = spec["val"]
        if not isinstance(spec, list) or len(spec) != 3 or not isinstance(spec[1], str):
            continue
        try:
            expression(spec[1], aliases)
        except ValueError as exc:
            errors[key] = dict(message=str(exc)[:400])
            if isinstance(exc.__context__, SyntaxError):
                errors[key].update(line=exc.__context__.lineno, column=exc.__context__.offset)
        except RecursionError:
            errors[key] = dict(message="算式嵌套过深，请拆分指标。")
    return errors


def compile_paper(store, paper):
    from bonus_agent.calculation_expression import compile_basis

    spec = paper["draft"]
    missing = REQUIRED - spec.keys()
    require(not missing, "缺少方案字段 " + str(sorted(missing)))
    tables = {}
    sources = {}
    for alias, entry in spec["tables"].items():
        require(isinstance(entry, dict) and isinstance(entry.get("source"), str), f"{alias} 缺少 source。")
        require(
            isinstance(entry.get("fields"), dict) and entry["fields"],
            f"tables.{alias}.fields 需要非空列定义，例如 {{'qty':[2,'number']}}。",
        )
        code = entry["source"]
        require(code in paper["sources"], f"{alias} 请用当前原件代号，不要另填路径。")
        sid = paper["sources"][code]
        raw = store.source(sid)
        require("sheets" in raw, f"tables.{alias}.source={code} 不是原始数据表，请用 bonus_source 核对文档。")
        sheets = raw["sheets"]
        sheet = entry.get("sheet") or (next(iter(sheets)) if len(sheets) == 1 else None)
        require(sheet in sheets, f"{alias} 未找到工作表，请从 {list(sheets)[:12]} 选择。")
        sources[alias] = dict(source_id=sid, sheet=sheet)
        tables[alias] = dict({k: v for k, v in entry.items() if k != "sheet"}, source=alias)
    binding = dict(tables=tables, primary=spec["primary"], keys=spec["keys"])
    draft = {
        k: v
        for k, v in spec.items()
        if k not in ("period", "tables", "primary", "keys", "notes", "target", "resolutions")
    }
    return compile_basis(spec["period"], binding, sources, draft)


def workpaper(store, revision, sources, patch, execute, show):
    if revision:
        require(not sources, "原件不能改写，请另建草稿。")
        paper = load(store, revision)
    else:
        require(sources and len(sources) <= 100, "新草稿需传 sources 原件代号到 source_id 的映射。")
        items = {}
        for code, sid in sources.items():
            label(code)
            raw = store.source(sid)
            items[code] = dict(
                name=raw["name"],
                sheets={k: len(v) for k, v in raw["sheets"].items()},
                blocks=len(raw.get("blocks", [])),
                images=len(raw.get("images", [])),
            )
        paper = dict(sources=sources, files=items, draft={})
    draft = paper["draft"]
    if patch.get("target") is not None:
        require(isinstance(patch["target"], str) and patch["target"].strip(), "target 请填最终所求指标代号。")
        label(patch["target"])
    require(not patch.keys() - TOP, "不支持的草稿字段 " + str(sorted(patch.keys() - TOP)))
    for key, value in patch.items():
        if value is None:
            draft.pop(key, None)
        elif key in ("tables", "metrics", "checks", "schedules", "notes", "resolutions"):
            require(isinstance(value, dict), f"{key} 需要对象，每个键替换一项。")
            dest = draft.setdefault(key, {})
            for k, v in value.items():
                label(k)
                if v is None:
                    dest.pop(k, None)
                else:
                    dest[k] = v
        else:
            draft[key] = value
    encoded = encode(paper)
    require(len(encoded) <= 512000, "草稿过大，请拆分为多个计算版本。")
    rid = store._save("workpapers", encoded)
    out = dict(
        revision=rid,
        reviewed=False,
        status="draft",
        files=paper["files"],
        metrics=list(draft.get("metrics", {})),
        note_keys=list(draft.get("notes", {})),
    )
    out["metric_labels"] = {
        k: v[0]
        for k, v in draft.get("metrics", {}).items()
        if isinstance(v, list) and len(v) == 3 and isinstance(v[0], str)
    }
    if show:
        available = TOP | {"sources", "files"}
        require(not set(show) - available, "未知的回读字段。可用 " + ", ".join(sorted(available)))
        out["draft"] = {k: paper[k] if k in ("sources", "files") else draft.get(k) for k in show}
    if execute:
        from .server import invalid

        try:
            plan = compile_paper(store, paper)
            signature = digest(encode([paper["sources"], {k: v for k, v in draft.items() if k != "notes"}]))
            previous = store.last_trial
            if "notes" in patch and previous and previous[0] == signature:
                snapshot = store._snapshot(previous[1])
                require(snapshot["plan"] == json.loads(encode(plan)), "工作稿与已验证方案不同，不能复用。")
                result = dict(snapshot["summary"], result_id=previous[1], reused_calculation=True)
            else:
                result = store.calculate(plan, paper=paper)
                store.last_trial = (signature, result["result_id"])
        except (
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            AttributeError,
            IndexError,
            RecursionError,
        ) as exc:
            result = invalid("basis", exc, rid)
        if result.get("status") == "invalid":
            issues = syntax_feedback(draft)
            if issues:
                result["syntax_errors"] = issues
                result["repair_hint"] = "仅修正语法，按已保存的 revision 和指标代号修改，勿改变口径。"
        out.update(result)
    out["progress"] = progress(
        draft,
        calculated=out["status"] == "calculated",
        error=out["status"] == "invalid" or bool(out.get("review", {}).get("open")),
    )
    return out


def rollup(store, result_id, group_by, measures, digits, offset, limit):
    """Re-aggregate exact recorded metrics, retaining one physical example per combination."""
    state = store._snapshot(result_id)
    require(state["summary"]["stage"] == "basis", "请用总额版 result_id。")
    fields = state["plan"]["metrics"]
    from .evidence import repeated_sums, resolve_name

    group_by = [resolve_name(state, k) for k in group_by]
    measures = [resolve_name(state, k) for k in measures]
    names = group_by + measures
    require(
        len(names) == len(set(names)) and len(names) <= 24 and not set(names) - fields.keys(),
        "请使用无重复的指标显示名。可选 " + str(list(fields)[:45]),
    )
    groups = {}
    with localcontext() as ctx:
        ctx.prec = 50
        unit = Decimal(1).scaleb(-digits)
        for row in state["basis"]["projects"].values():
            values = row["metrics"]
            key = tuple(values[k] for k in group_by)
            if key not in groups:
                groups[key] = dict(
                    keys=dict(zip(group_by, key)),
                    count=0,
                    example=row["key"],
                    source=row.get("sources", [])[:1],
                    sums={k: Decimal(0) for k in measures},
                    each={k: Decimal(0) for k in measures},
                )
            entry = groups[key]
            entry["count"] += 1
            for k in measures:
                try:
                    number = Decimal(str(values[k]))
                except ArithmeticError as exc:
                    raise ValueError(f"指标 {k} 在对象 {row['key']} 无数值，无法加总。") from exc
                require(number.is_finite(), f"{k} 不是有限数。")
                entry["sums"][k] += number
                entry["each"][k] += number.quantize(unit, rounding=ROUND_HALF_UP)
        for g in groups.values():
            g["after_sum"] = {k: v.quantize(unit, rounding=ROUND_HALF_UP) for k, v in g["sums"].items()}
    warnings = repeated_sums(state["plan"], state["basis"], state.get("aliases", {}), roots=measures)
    return dict(
        result_id=result_id,
        reviewed=False,
        rows=sum(g["count"] for g in groups.values()),
        **({"warnings": warnings[:5]} if warnings else {}),
        **page(list(groups.values()), offset, limit),
    )
