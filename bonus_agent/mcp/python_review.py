"""Versioned, non-exportable Python previews and independently executable checks."""

from decimal import Decimal, localcontext, ROUND_HALF_UP
from itertools import groupby
import json

from bonus_core.calculator.tables import require
from .calculator import digest, encode
from .python_runtime import evaluate

POLICY = "source-recount-v1"
TASKS = {
    "coverage": "从原始明细按期间、筛选和分组规则重建应计对象集合，assert 完整键集与 report['projects'] 相等，检查漏计和重复。只比行数不够。不要复算费率或分配。",
    "rules": "只查金额规则。在新解释器独立从原始明细、制度、已确认答复重新推导每个项目金额。没有 report、编制代码或之前变量。用 cell=audit，一次提交完整 Python 复算程序，按示例 key 的格式逐项调用内置 expect(key, amount)，每个项目恰好一次，零值和负值也要提交。MCP 在外部逐键比较。按制度规定的时点和精度处理金额，不要擅自舍入到分。不要用已算结果、总额或差额倒推，不重做人员分配。print 简述依据和检查范围。",
    "allocation": "只查分配。从名单、原件或制度独立推导每个项目各角色的姓名或去向、份额和应计原值。按原件构造完整的期望明细，assert 与 report['shares'] 的项目键、角色、姓名、金额及条数相符，含所有零金额及未分配行。先断言完整键集或多重集合相等再索引，须能识别删去零金额记录。不要只查总额或只遍历已交付的份额，不要重算项目金额。",
}


def plan(allocated):
    return ["coverage", "rules"] + (["allocation"] if allocated else [])


def controls(report, totals):
    """Independently cross-foot in a different order from the per-row accumulator."""
    with localcontext() as ctx:
        ctx.prec = 128
        unit = Decimal(1).scaleb(-report.get("digits", 2))

        def rounded(v):
            return v.quantize(unit, rounding=ROUND_HALF_UP)

        def value(row):
            return Decimal(str(row["amount"]))

        projects = report["projects"]
        shares = report.get("shares", [])
        gross = sum((value(p) for p in reversed(projects)), Decimal(0))
        require(
            rounded(gross) == totals["total"] and len(projects) == totals["project_count"],
            "项目笔数或汇总复算有差异。",
        )
        proof = dict(projects=len(projects), total=rounded(gross), shares=len(shares))
        if not shares:
            require(not totals["people"] and totals["share_count"] == 0, "纯总额试算出现人员数据。")
            return proof

        def person(r):
            return (r["name"], r.get("pending", False))

        def by_key(r):
            return r["key"]

        require(len(shares) == totals["share_count"], "分配笔数不符。")
        by_project = {
            key: sum(map(value, group), Decimal(0))
            for key, group in groupby(sorted(shares, key=by_key), key=by_key)
        }
        for p in projects:
            require(
                p["key"] in by_project and abs(by_project.pop(p["key"]) - value(p)) <= Decimal("1e-18"),
                f"分配与项目 {p['key']} 复算不符。",
            )
        require(not by_project, "存在未归属到有效项目的份额。")
        people = {person(x): x for x in totals["people"]}
        require(len(people) == len(totals["people"]), "人员汇总重复。")
        paid = [Decimal(0), Decimal(0)]
        for key, group in groupby(sorted(shares, key=person), key=person):
            values = list(map(value, group))
            raw = sum(values, Decimal(0))
            settled = (
                rounded(raw) if report["rounding"] == "after_sum" else sum(map(rounded, values), Decimal(0))
            )
            item = people.pop(key, None)
            require(
                item and item["amount"] == settled and item["raw"] == raw,
                f"{key[0]} 的分配原值或舍入金额不符。",
            )
            paid[key[1]] += settled
        require(not people and paid == [totals["named"], totals["pending"]], "个人和待分配金额复算不符。")
        tail = rounded(gross) - sum(paid)
        require(tail == totals["residual"], "舍入尾差复算不符。")
        return dict(
            proof,
            destinations=len(totals["people"]),
            named=paid[0],
            pending=paid[1],
            residual=tail,
            rounding=report["rounding"],
        )


def snapshot(store, notebook_id, decision_id, people_required, report, totals):
    proof = controls(report, totals)
    data = dict(
        schema=1,
        notebook_id=notebook_id,
        decision_id=decision_id,
        people_required=people_required,
        report=report,
        totals=totals,
        controls=proof,
    )
    return store._save("python_previews", encode(data)), proof


def progress(store, preview_id, sections, review_id=None):
    if review_id:
        journal = json.loads(store._load("python_reviews", review_id))
        require(journal["preview_id"] == preview_id, "原件、答复或程序版本已变，不能沿用这份复核。")
        require(journal.get("policy") == POLICY, "复核方式已升级，请保留原预览并清空旧 review_id 重新复核。")
        completed = journal["completed"]
    else:
        completed = []
    require(
        [v["section"] for v in completed] == sections[: len(completed)] and len(completed) < len(sections),
        "复核步骤与当前试算不符。",
    )
    return completed


def _compare(projects, estimates):
    """Compare raw values per business key, outside the guest. Never net two mistakes."""
    proposed = {p["key"]: Decimal(str(p["amount"])) for p in projects}
    rebuilt = {}
    duplicates = set()
    for key, value in estimates:
        if key in rebuilt:
            duplicates.add(key)
        rebuilt[key] = Decimal(value)
    missing = proposed.keys() - rebuilt.keys()
    extra = rebuilt.keys() - proposed.keys()
    with localcontext() as ctx:
        ctx.prec = 128
        changed = [k for k, v in proposed.items() if k in rebuilt and abs(v - rebuilt[k]) > Decimal("1e-18")]
    counts = dict(missing=len(missing), extra=len(extra), duplicate=len(duplicates), changed=len(changed))
    if any(counts.values()):
        samples = [f"{k[:110]}（编制 {proposed[k]}，复算 {rebuilt[k]}）" for k in changed[:4]]
        for label, keys in [("复算缺少", missing), ("多出", extra), ("重复", duplicates)]:
            if keys:
                samples.append(f"{label} {len(keys)} 项，如 {min(keys)[:110]}")
        return dict(
            differences=counts,
            error=f"两次计算金额不同的项目有 {len(changed)} 个。"
            + "；".join(samples)
            + "。请对照原始行、条件和舍入步骤定位首次分歧。复算脚本错则修 audit；编制错则替换原计算单元，重新生成预览。不能按差额补数。",
        )
    return dict(compared=len(proposed), amounts_digest=digest(encode(sorted(rebuilt.items()))))


def _challenges(section, report):
    """Ephemeral negative controls. Never save or change the actual preview."""
    group = "projects" if section == "coverage" else "shares"
    rows = report[group]
    index = max(range(len(rows)), key=lambda i: abs(Decimal(str(rows[i]["amount"]))))
    row = rows[index]

    def substitute(**fields):
        changed = rows.copy()
        changed[index] = dict(row, **fields)
        return dict(report, **{group: changed})

    for field in ("key",) if section == "coverage" else ("name", "role"):
        sentinel = "__MCP_REVIEW__"
        used = {r[field] for r in rows}
        while sentinel in used:
            sentinel += "_"
        yield field, substitute(**{field: sentinel})
    if section == "allocation":
        with localcontext() as ctx:
            ctx.prec = 128
            value = Decimal(str(row["amount"])) + Decimal(1).scaleb(-report.get("digits", 2))
        yield "amount", substitute(amount=str(value))
        if report.get("excel"):
            zero = next((i for i, r in enumerate(rows) if not Decimal(str(r["amount"]))),None)
            if zero is not None:
                yield "zero_row", dict(report, shares=rows[:zero]+rows[zero+1:])


def review(store, preview_id, sections, completed, section, audit, sources, files, report):
    expected = sections[len(completed)]
    require(section == expected, f"下一项是 {expected}，不能跳过或重复复核。")
    # A separate guest sees fresh source data, not variables mutated by the author.
    packet = dict(sources=sources, files=files, cells={}, changed=[], probe="", audit=audit)
    blind = section == "rules"
    if blind:
        answer = evaluate(**packet, recount=True)
    else:
        packet["review_fields"] = ["projects" if section == "coverage" else "shares"]
        answer = evaluate(**packet, review_report=report)

    def invalid(error, **details):
        return dict(
            status="invalid",
            failed="audit",
            error=error,
            output=answer.get("output", ""),
            section=expected,
            notice="仅此项未通过，原预览和前面通过的复核均已保留。",
            **details,
        )

    if "error" in answer:
        return invalid(answer["error"])
    if blind:
        if not answer["estimates"]:
            return dict(
                status="observed",
                section=section,
                output=answer["output"],
                notice="原件查证成功，未提交任何 expect。当前仍在金额复算，继续按原件逐项提交。",
            )
        proof = _compare(report["projects"], answer["estimates"])
        if "error" in proof:
            return invalid(**proof)
        detail = f"从原件逐键复算 {proof['compared']} 项，金额、键集均一致。"
    else:
        passed = []
        for field, variant in _challenges(section, report):
            trial = evaluate(**packet, review_report=variant)
            if not trial.get("rejected_by_assertion"):
                return invalid(
                    f"仅测试副本的 {field} 已被改动，当前检查没有通过断言识别错误。"
                    "原件和实际报表没有改动。请按原件逐项 assert 核对该字段，避免只查列名、笔数或合计。"
                    + trial.get("error", "")[-260:]
                )
            passed.append(field)
        proof = dict(detected=passed)
        detail = "已识别测试副本中的错误字段 " + ", ".join(passed)
    answer["output"] = detail + "\n" + answer["output"]
    require(answer.get("proof"), "复核没有读到原件或没有实际比较报表。")
    answer["proof"] = digest(answer["proof"].encode())
    require(
        all(c["proof"] != answer["proof"] for c in completed), "重复提交了同一检查，请核对本阶段的具体依据。"
    )
    check = dict(
        section=section, code=audit, output=answer["output"], proof=answer["proof"], validation=proof
    )
    done = completed + [check]
    if len(done) < len(sections):
        rid = store._save(
            "python_reviews", encode(dict(policy=POLICY, preview_id=preview_id, completed=done))
        )
        return dict(
            status="reviewed",
            preview_id=preview_id,
            review_id=rid,
            passed=[c["section"] for c in done],
            next_section=sections[len(done)],
            output=answer["output"],
            validation=proof,
            section=section,
        )
    return dict(status="verified", checks=done, output=answer["output"], section=section)
