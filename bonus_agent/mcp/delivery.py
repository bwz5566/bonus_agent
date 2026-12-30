"""Verify an unapproved workbook against the immutable calculation, never a target amount."""

from decimal import Decimal
from io import BytesIO
from itertools import zip_longest

from bonus_core.calculator.tables import require


def export_candidate(memory, state, outcome, current, allocation):
    """A terminal write is eligible only in its own request, after all previous observations."""
    if not current or outcome["stage"] != "verify" or not outcome.get("target"):
        return None
    if any("reply" not in q and "reply_at" not in q for q in state["questions"].values()):
        return None
    last = memory.receipts[-1]
    if last.pos != memory.cut + 1 or last.pos != memory.last_edit:
        return None
    if last.name != ("bonus_allocate" if allocation else "bonus_draft"):
        return None
    base = next((r for r in reversed(memory.receipts) if r.writes and r.name != "bonus_allocate"), None)
    if (
        not base
        or base.name != "bonus_draft"
        or base.pos <= memory.last_user
        or base.pos < state.get("refresh_after", 0)
    ):
        return None
    rid = base.result.get("result_id")
    if (
        not rid
        or base.result.get("review", {}).get("open")
        or memory.objections(rid)
        or memory.objections(current)
    ):
        return None
    if allocation and (last.args.get("basis_id") != rid or last.result.get("basis_id") != rid):
        return None
    checks = last.result.get("checks", {})
    n = checks.get("projects")
    if not n or checks.get("funding_checks") != n:
        return None
    if allocation and last.result.get("distribution", {}).get("checks", {}).get("projects") != n:
        return None
    # Don't turn an unanswered technical check, discrepancy or missing coverage into a pass.
    checked = set()
    for r in reversed(memory.receipts):
        if r.pos <= base.pos:
            break
        if r.name == "amount_reconcile" and not r.result.get("matches"):
            return None
        if r.name == "bonus_check_claims" and r.args.get("result_id") in (rid, current):
            signature = (r.args["result_id"], str(r.args.get("view", "objects")))
            if signature not in checked and r.result.get("status") not in ("matched", "observed"):
                return None
            checked.add(signature)
    return dict(result_id=current, basis_id=rid, projects=n, stage=last.result["stage"])


def verify_workbook(data, result_id, root, state):
    """Compare Excel caches to replayed rows. A byte digest alone cannot establish completeness."""
    from openpyxl import load_workbook

    def equal(cell, expected, label):
        require(cell is not None and not isinstance(cell, bool), f"{label} 缺少金额。")
        x, y = Decimal(str(cell)), Decimal(str(expected))
        require(
            x.is_finite()
            and y.is_finite()
            and abs(x - y) <= max(Decimal("1e-10"), abs(y) * Decimal("1e-14")),
            f"{label} 回读金额不一致。",
        )

    def records(name, expected, text, money):
        sheet = book[name]
        for i, (row, item) in enumerate(
            zip_longest(sheet.iter_rows(min_row=2, values_only=True), expected), 2
        ):
            require(row is not None and item is not None, f"《{name}》第 {i} 行数量不符。")
            for col, k in text.items():
                require(str(row[col]) == str(item[k]), f"《{name}》第 {i} 行 {k} 身份或去向不符。")
            for col, k in money.items():
                equal(row[col], item[k], f"《{name}》第 {i} 行 {k}")

    book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        sums = list(book["汇总"].values)
        require(sums[3][1] == result_id, "导出版本编号不一致。")
        totals = root["basis"]["totals"]
        equal(sums[6][1], totals["总额"], "汇总 B7")
        equal(sums[7][1], totals["可分配"], "汇总 B8")
        for j, name in enumerate(root["plan"].get("holds", {}).values(), 10):
            require(sums[j][0] == name, "汇总扣项名称不一致。")
            equal(sums[j][1], totals[name], name)
        records(
            "对象明细",
            root["basis"]["projects"].values(),
            {0: "key"},
            {1: "total", 2: "payable", 3: "alloc", 4: "round_delta"},
        )
        if "settlement" in state:
            s = state["settlement"]
            records(
                "分配明细",
                s["rows"],
                {0: "project", 1: "role", 2: "person_id", 3: "name", 7: "destination"},
                {4: "role_rate", 5: "share", 6: "raw"},
            )
            records("人员汇总", s["people"], {0: "id", 1: "name", 2: "destination"}, {3: "raw", 4: "amount"})
            for j, k in enumerate(
                ("allocated", "pending", "residual"), 11 + len(root["plan"].get("holds", {}))
            ):
                equal(sums[j][1], s[k], f"汇总 {k}")
    finally:
        book.close()
