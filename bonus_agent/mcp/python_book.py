"""Immutable Python notebooks over an existing source revision. All values are untrusted."""

from collections import defaultdict
from decimal import Decimal, localcontext, ROUND_HALF_UP
import json
import re

from bonus_core.calculator.tables import require
from .calculator import digest, encode
from .workpaper import load
from .python_runtime import SHA, evaluate
from .python_review import POLICY, plan, progress, review, snapshot
from .python_formulas import GUIDE, build


def number(x):
    require(
        type(x) in (str, int, float, Decimal) and len(str(x)) <= 100,
        f"金额应为十进制数，收到 {str(x)[:80]}",
    )
    v = Decimal(str(x))
    require(
        v.is_finite() and abs(v) < Decimal("1e14") and v.as_tuple().exponent >= -95, "金额超出支持范围。"
    )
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
        and not set(data) - {"projects", "shares", "total", "digits", "rounding", "summary", "excel"},
        "report 应是含 projects、total、可选 shares、summary、digits、rounding、excel 的字典。",
    )
    projects = rows(data.get("projects"))
    shares = rows(data.get("shares", []))
    digits = data.get("digits", 2)
    require(type(digits) is int and 0 <= digits <= 6 and projects, "请给出非空项目明细及有效小数位。")
    mode = data.get("rounding")
    require(not people_required or shares, "本次还需要分配明细 shares，不能用总额作为人员结果。")
    require(
        not shares or mode in ("line", "after_sum"), "请按业务依据声明 rounding='line' 或 'after_sum'。"
    )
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
            number(data.get("total")) == total,
            f"逐项目汇总为 {total}，不等于申报 total。请查源数据和舍入。",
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
            missing = [k for k in base if k not in obj]
            require(
                not missing,
                f"{len(missing)} 个项目缺少分配明细，例 {missing[:2]}。零金额也要逐角色保留名单及份额，不能过滤零值。",
            )
            gaps = [(k, str(v), str(obj[k])) for k, v in base.items() if abs(v - obj[k]) > Decimal("1e-18")]
            require(not gaps, f"有 {len(gaps)} 个项目金额与分配原值不符，示例（key,项目,分配）{gaps[:3]}。")
        people = [
            dict(name=k[0], pending=k[1], raw=v, amount=line[k] if mode == "line" else cash(v))
            for k, v in sorted(who.items(), key=lambda kv: (kv[0][1], kv[0][0]))
        ]
        named = sum((p["amount"] for p in people if not p["pending"]), Decimal(0))
        pending = sum((p["amount"] for p in people if p["pending"]), Decimal(0))
        if "excel" in data:
            build(data)
        return dict(
            total=total,
            project_count=len(base),
            share_count=len(shares),
            people=people,
            named=named,
            pending=pending,
            residual=total - named - pending if shares else None,
        )


def _role_map(prior, labels):
    if labels is None:
        return prior.get("role_labels")
    require(isinstance(labels,dict) and 0 < len(labels) <= 100 and len(encode(labels)) <= 12000,
            "role_labels 应为角色代号到正式名称的映射，不能是空表。")
    require(all(_text(v) and v == v.strip() and len(v) <= 120
                for pair in labels.items() for v in pair), "角色代号和名称请使用无首尾空白的短文本。")
    require(len(set(labels.values())) == len(labels) and all(labels.get(v,v)==v for v in labels.values()),
            "不同角色不能合并为同名，角色全称也不能再指向另一角色。请核实原文。")
    require("role_labels" not in prior or prior["role_labels"] == labels,
            "同一核算版本不能更换角色口径。请沿用已绑定名称；确需变更时另起版本重新核对。")
    return dict(sorted(labels.items()))


def notebook(
    store,
    revision,
    notebook_id,
    cells,
    probe,
    audit,
    people_required,
    preview_id=None,
    review_id=None,
    section=None,
    decision_id="",
    restore=False,
    formula_required=False,
    role_labels=None,
):
    paper = load(store, revision)
    require(
        sum((bool(cells), bool(probe), bool(audit), restore)) == 1,
        "每次仅提交 cells、probe、audit 或 restore 中的一种。",
    )
    require(not (section or review_id or preview_id) or audit or restore, "不能将复核进度用于编辑。")
    require(not decision_id or re.fullmatch("[a-f0-9]{64}", decision_id), "答复版本摘要无效。")
    prior = (
        json.loads(store._load("notebooks", notebook_id))
        if notebook_id
        else dict(revision=revision, cells={})
    )
    require(prior["revision"] == revision, "程序与原件版本不同。")
    roles = _role_map(prior, role_labels)
    require(role_labels is None or cells or prior.get("role_labels") == roles,
            "新增角色名称时请提交 cells 并重新核算，不能在读取或审核时更改。")
    formula_required = formula_required or prior.get("formula_required", False)
    program = prior["cells"].copy()
    for name, code in (cells or {}).items():
        require(_text(name) and len(name) < 100 and name not in ("audit", "probe"), "单元名无效。")
        if code is None:
            require(name in program, f"旧版没有 {name}，请核对单元名。")
            del program[name]
        else:
            program[name] = code
    require(
        len(encode([program, audit, probe])) <= 2 * 1024**2 and len(program) <= 120,
        "代码过长，请避免重复附上明细。",
    )
    if audit or restore:
        require(prior.get("preview"), "请先运行 cells 并生成 report 预览，再提交独立复核。")
    sources = {k: store.source(sid) for k, sid in paper["sources"].items()}
    completed = []
    if preview_id:
        saved = json.loads(store._load("python_previews", preview_id))
        require(
            saved["notebook_id"] == notebook_id
            and saved["decision_id"] == decision_id
            and saved["people_required"] == people_required
            and saved["schema"] == 1,
            "本次原件、答复或程序与快照不一致。",
        )
        require(digest(encode(saved["report"])) == prior["preview"], "预览摘要不符。")
        sections = plan(bool(saved["report"].get("shares")))
        completed = progress(store, preview_id, sections, review_id)
    else:
        require(not review_id, "续核时必须提供原预览版本。")
    # Reuse immutable monetary rows during review. Replay the original program
    # from the sources again before the final check can issue an exportable ID.
    if preview_id and (restore or len(completed) + 1 < len(sections)):
        answer = dict(report=saved["report"])
    else:
        answer = evaluate(
            sources=sources,
            files=paper["files"],
            cells=program,
            changed=list(cells or {}),
            probe=probe,
            audit="",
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
    if roles:
        new["role_labels"] = roles
        result["role_labels"] = roles
    if formula_required:
        new["formula_required"] = True
    if "report" in answer:
        report = answer["report"]
        try:
            if roles and isinstance(report, dict):
                names = set(roles.values())
                for r in rows(report.get("shares", [])):
                    role = roles.get(r.get("role"), r.get("role"))
                    require(role in names, f"分配角色 {str(role)[:100]} 未绑定。请核对本版 role_labels 与原文。")
                    r["role"] = role
            sums = reconcile(report, people_required)
        except (ArithmeticError, TypeError, ValueError) as exc:
            return dict(result, status="invalid", error=f"report 对账失败，未提交。{str(exc)[:680]}")
        if formula_required and "excel" not in report:
            require(not (restore or audit), "未完成公式编制，不能审核。")
            result.update(
                status="saved",
                notebook_id=store._save("notebooks", encode(new)),
                cells=list(program),
                needs_excel=True,
                example_project=report["projects"][0],
                example_share=next(iter(report.get("shares", [])), None),
                notice="原值已保存。下一步用新单元给 report 添加 excel 列公式及输入参数。通过后才可审核。",
                excel_guide=GUIDE,
            )
            return result
        new["preview"] = digest(encode(report))
        result.update({k: v for k, v in sums.items() if k != "people"}, person_rows=len(sums["people"]))
    if audit or restore:
        require(new == prior, "从原件复算的结果与上一版不一致，检查随机数、系统时间或顺序。")
    nid = notebook_id if audit or restore else store._save("notebooks", encode(new))
    if "preview" in new:
        pid, proof = snapshot(store, nid, decision_id, people_required, report, sums)
        require(not preview_id or pid == preview_id, "对账重放与已保存试算不一致。")
        sections = plan(bool(sums["share_count"]))
        result.update(
            preview_id=pid,
            audit_domains=dict(
                coverage=digest(encode(sorted(r["key"] for r in report["projects"]))),
                rules=digest(
                    encode(
                        [
                            report.get("digits", 2),
                            sorted((r["key"], str(r["amount"])) for r in report["projects"]),
                        ]
                    )
                ),
            ),
            digits=report.get("digits", 2),
            review_policy=POLICY,
            zero_challenge=bool(
                report.get("excel") and any(number(s["amount"]) == 0 for s in report.get("shares", []))
            ),
            controls=proof,
            review_id=review_id,
            passed=[c["section"] for c in completed],
            next_section=sections[len(completed)],
            example_project=report["projects"][0],
            example_share=next(iter(report.get("shares", [])), None),
        )
        for key in ("example_project", "example_share"):
            if len(encode(result[key])) > 4096:
                result[key] = [str(field)[:24] for field in list(result[key])[:32]]
    if audit:
        outcome = review(
            store,
            pid,
            sections,
            completed,
            section or sections[len(completed)],
            audit,
            sources,
            paper["files"],
            report,
        )
        if outcome["status"] != "verified":
            return outcome
        checks = outcome["checks"]
        snap = dict(
            review_policy=POLICY,
            **({"role_labels":roles} if roles else {}),
            python_report=report,
            notebook_id=notebook_id,
            preview_id=pid,
            checks=checks,
            controls=proof,
            audit="\n".join("# " + c["section"] + "\n" + c["code"] for c in checks),
            audit_output="\n".join(c["section"] + " " + c["output"] for c in checks),
            summary=dict(stage="python", reviewed=False, total=sums["total"]),
        )
        result.update(
            output=outcome["output"],
            passed=sections,
            next_section=None,
            section=sections[-1],
            validation={c["section"]: c["validation"] for c in checks},
        )
        return dict(result, status="verified", result_id=store._save("results", encode(snap)))
    return dict(
        result,
        status="preview" if new.get("preview") else "saved",
        notebook_id=nid,
        cells=list(program),
    )
