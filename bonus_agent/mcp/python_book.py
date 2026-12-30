"""Immutable Python notebooks over an existing source revision. All values are untrusted."""

from collections import defaultdict
from decimal import Decimal, localcontext, ROUND_HALF_UP
import json
import re

from bonus_core.calculator.tables import require
from .calculator import digest, encode
from .workpaper import load
from .python_runtime import SHA, evaluate


def number(x):
    require(
        type(x) in (str, int, float, Decimal) and len(str(x)) <= 100, f"金额应为十进制数，收到 {str(x)[:80]}"
    )
    v = Decimal(str(x))
    require(v.is_finite() and abs(v) < Decimal("1e14") and v.as_tuple().exponent >= -95, "金额超出支持范围。")
    return v


def _text(v):
    return isinstance(v, str) and v.strip() and len(v) <= 512 and not re.search(r"[\x00-\x1f]", v)


def rows(items):
    require(isinstance(items, list) and len(items) <= 100000, "请用字典列表提供明细，至多 100000 条。")
    fields = set()
    for n, row in enumerate(items, 1):
        require(
            isinstance(row, dict) and _text(row.get("key")) and "amount" in row,
            f"第 {n} 行须有唯一对象标识 key（字符串）与 amount。",
        )
        require(
            all(
                _text(k) and type(v) in (str, bool, int, float, type(None)) and len(str(v)) < 32000
                for k, v in row.items()
            ),
            f"第 {n} 行的额外列请展开为单值。",
        )
        fields.update(row)
    require(len(fields) <= 180, "请合并重复列，最多 180 列。")
    return items


def reconcile(data, people_required):
    """Recompute every object balance, then roll up by destination and person."""
    require(
        isinstance(data, dict)
        and not set(data) - {"projects", "shares", "total", "digits", "rounding", "summary"},
        "report 应是含 projects、total、可选 shares、summary、digits、rounding 的字典。",
    )
    projects = rows(data.get("projects"))
    shares = rows(data.get("shares", []))
    digits = data.get("digits", 2)
    require(type(digits) is int and 0 <= digits <= 6 and projects, "请给出非空项目明细及有效小数位。")
    mode = data.get("rounding")
    require(not people_required or shares, "本次还需要分配明细 shares，不能用总额作为人员结果。")
    require(not shares or mode in ("line", "after_sum"), "请按业务依据声明 rounding='line' 或 'after_sum'。")
    summary = data.get("summary", {})
    require(
        isinstance(summary, dict) and len(summary) <= 120 and all(_text(k) for k in summary),
        "summary 应为中文指标名到数值的字典。",
    )
    with localcontext() as ctx:
        ctx.prec = 128
        unit = Decimal(1).scaleb(-digits)

        def cash(v):
            return v.quantize(unit, rounding=ROUND_HALF_UP)

        for v in summary.values():
            number(v)
        base = {p["key"]: number(p["amount"]) for p in projects}
        require(len(base) == len(projects), "项目 key 重复。请检查分组和连接是否产生多行。")
        total = cash(sum(base.values()))
        require(
            number(data.get("total")) == total, f"逐项目汇总为 {total}，不等于申报 total。请查源数据和舍入。"
        )
        obj = defaultdict(Decimal)
        who = defaultdict(Decimal)
        line = defaultdict(Decimal)
        for i, r in enumerate(shares, 1):
            key = r["key"]
            require(key in base, f"分配明细第 {i} 行引用了未知的项目 {key}。")
            require(
                _text(r.get("name")) and _text(r.get("role")) and type(r.get("pending", False)) is bool,
                f"第 {i} 行须有 name、role 和可选布尔值 pending。",
            )
            ident = (r["name"], r.get("pending", False))
            value = number(r["amount"])
            obj[key] += value
            who[ident] += value
            line[ident] += cash(value)
        if shares:
            missing = [k for k, v in base.items() if k not in obj and v]
            require(not missing, f"缺少非零项目的人员或待分配去向，例 {missing[:2]}。")
            gaps = [(k, str(v), str(obj[k])) for k, v in base.items() if abs(v - obj[k]) > Decimal("1e-18")]
            require(not gaps, f"有 {len(gaps)} 个项目金额与分配原值不符，示例（key,项目,分配）{gaps[:3]}。")
        people = [
            dict(name=k[0], pending=k[1], raw=v, amount=line[k] if mode == "line" else cash(v))
            for k, v in sorted(who.items(), key=lambda kv: (kv[0][1], kv[0][0]))
        ]
        named = sum((p["amount"] for p in people if not p["pending"]), Decimal(0))
        pending = sum((p["amount"] for p in people if p["pending"]), Decimal(0))
        return dict(
            total=total,
            project_count=len(base),
            share_count=len(shares),
            people=people,
            named=named,
            pending=pending,
            residual=total - named - pending if shares else None,
        )


def notebook(store, revision, notebook_id, cells, probe, audit, people_required):
    paper = load(store, revision)
    require(sum((bool(cells), bool(probe), bool(audit))) == 1, "每次提交 cells、probe 或 audit 中的一种。")
    prior = (
        json.loads(store._load("notebooks", notebook_id))
        if notebook_id
        else dict(revision=revision, cells={})
    )
    require(prior["revision"] == revision, "程序与原件版本不同。")
    program = prior["cells"].copy()
    for name, code in (cells or {}).items():
        require(_text(name) and len(name) < 100 and name not in ("audit", "probe"), "单元名无效。")
        if code is None:
            require(name in program, f"旧版没有 {name}，请核对单元名。")
            del program[name]
        else:
            program[name] = code
    require(
        len(encode([program, audit, probe])) <= 220000 and len(program) <= 120,
        "代码过长，请避免重复附上明细。",
    )
    if audit:
        require(prior.get("preview"), "请先运行 cells 并生成 report 预览，再提交独立复核。")
    sources = {k: store.source(sid) for k, sid in paper["sources"].items()}
    answer = evaluate(
        sources=sources,
        files=paper["files"],
        cells=program,
        changed=list(cells or {}),
        probe=probe,
        audit=audit,
    )
    result = dict(output=answer.get("output", ""), reviewed=False)
    if "error" in answer:
        return dict(
            result,
            status="invalid",
            error=answer["error"],
            failed=answer.get("failed"),
            notice="本次未提交。核对单元名和行号，基于上次成功版本改正。",
        )
    if probe:
        return dict(result, status="observed", notice="临时查证，变量未保存。")
    if "bindings" in answer:
        result["bindings"] = answer["bindings"]
    new = dict(revision=revision, cells=program, runtime=SHA)
    if "report" in answer:
        report = answer["report"]
        try:
            sums = reconcile(report, people_required)
        except (ArithmeticError, TypeError, ValueError) as exc:
            return dict(result, status="invalid", error=f"report 对账失败，未提交。{str(exc)[:680]}")
        new["preview"] = digest(encode(report))
        result.update({k: v for k, v in sums.items() if k != "people"}, person_rows=len(sums["people"]))
    if audit:
        require(new == prior, "从原件复算的结果与上一版不一致，检查随机数、系统时间或顺序。")
        require(result["output"].strip(), "请在 audit 中打印实际复算的项目数、金额或差异。")
        snap = dict(
            python_report=report,
            notebook_id=notebook_id,
            audit=audit,
            audit_output=result["output"],
            summary=dict(stage="python", reviewed=False, total=sums["total"]),
        )
        return dict(result, status="verified", result_id=store._save("results", encode(snap)))
    return dict(
        result,
        status="preview" if new.get("preview") else "saved",
        notebook_id=store._save("notebooks", encode(new)),
        cells=list(program),
    )
