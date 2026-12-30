"""Versioned, non-exportable Python previews and independently executable checks."""

from decimal import Decimal, localcontext, ROUND_HALF_UP
from itertools import groupby
import json

from bonus_core.calculator.tables import require
from .calculator import digest, encode
from .python_runtime import evaluate

TASKS = {
    "coverage": "只从原始明细按期间、筛选和分组规则重建应计对象集合，逐键对照 report['projects']，核对重复或漏计。不要复算费率或分配。",
    "rules": "只查金额规则。按原件找有代表性的边界、例外或不同费率样本，用另一种路径从原值复算并与 report 项目金额比较。不要重做全量程序、人员分配或已通过的覆盖检查。",
    "allocation": "只查分配。以名单、原件或制度为依据，核验角色归属、份额、例外和舍入时点，抽查原始行与 report['shares']。不要重算项目金额或按人加总。",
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
                abs(by_project.pop(p["key"], Decimal(0)) - value(p)) <= Decimal("1e-18"),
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
        completed = journal["completed"]
    else:
        completed = []
    require(
        [v["section"] for v in completed] == sections[: len(completed)] and len(completed) < len(sections),
        "复核步骤与当前试算不符。",
    )
    return completed


def review(store, preview_id, sections, completed, section, audit, sources, files, report):
    expected = sections[len(completed)]
    require(section == expected, f"下一项是 {expected}，不能跳过或重复复核。")
    # A separate guest sees fresh source data, not variables mutated by the author.
    answer = evaluate(
        sources=sources,
        files=files,
        cells={},
        changed=[],
        probe="",
        audit=audit,
        review_report=report,
        review_fields={"coverage": ["projects"], "rules": ["projects", "total"], "allocation": ["shares"]}[
            expected
        ],
    )
    if "error" in answer:
        return dict(
            status="invalid",
            failed="audit",
            error=answer["error"],
            output=answer.get("output", ""),
            section=expected,
            notice="仅此项未通过，原预览和前面通过的复核均已保留。",
        )
    require(answer["output"].strip(), "复核需打印已验证的对象、笔数或金额。")
    require(answer.get("proof"), "复核没有读到原件或没有实际比较报表。")
    answer["proof"] = digest(answer["proof"].encode())
    require(
        all(c["proof"] != answer["proof"] for c in completed), "重复提交了同一检查，请核对本阶段的具体依据。"
    )
    check = dict(section=section, code=audit, output=answer["output"], proof=answer["proof"])
    done = completed + [check]
    if len(done) < len(sections):
        rid = store._save("python_reviews", encode(dict(preview_id=preview_id, completed=done)))
        return dict(
            status="reviewed",
            preview_id=preview_id,
            review_id=rid,
            passed=[c["section"] for c in done],
            next_section=sections[len(done)],
            output=answer["output"],
            section=section,
        )
    return dict(status="verified", checks=done, output=answer["output"], section=section)
