"""Excel projection of a verified (not approved) Python trial. Never execute supplied formulas."""

from datetime import datetime
from decimal import Decimal
from io import BytesIO
import json

import xlsxwriter
from openpyxl import load_workbook

from bonus_core.calculator.tables import require
from .calculator import digest, encode, page
from .python_book import reconcile, number
from .workpaper import load
from .python_projection import Projection


def read_report(state, result_id, view, offset, limit):
    """Read a saved result, never a preview or the untrusted notebook code."""
    data = state["python_report"]
    excel = data.get("excel", {})
    shares = data.get("shares", [])
    if view == "summary":
        return dict(state["summary"], result_id=result_id, project_count=len(data["projects"]),
                    role_labels=state.get("role_labels", {}),
                    share_count=len(shares), linked_formulas=bool(excel),
                    passed=[item["section"] for item in state.get("checks", [])],
                    controls=state.get("controls", {}))
    if view == "objects":
        rows = data["projects"]
    elif view == "records":
        rows = shares
    elif view == "people":
        # Same precision, identity and pending rules as the exported workbook.
        rows = reconcile(data, False)["people"] if shares else []
    elif view == "formulas":
        evidence = excel.get("evidence", {})
        rows = [dict(scope="projects", metric=name, expression=expr, evidence=evidence.get(name, ""))
                for name, expr in excel.get("formulas", {}).items()]
        if "share" in excel:
            rows.append(dict(scope="shares", metric="amount", expression=excel["share"],
                             evidence=evidence.get("share", "")))
    else:
        raise ValueError(f"Python 核算未单独保存 {view} 视图。请用 summary、objects、records、people 或 formulas。"
                         "原件和筛选依据请用原 revision 调用 bonus_source 或 bonus_python 的 probe。")
    return dict(result_id=result_id, view=view, stage="python", reviewed=False, **page(rows, offset, limit))


def workbook(store, state, result_id):
    nb = json.loads(store._load("notebooks", state["notebook_id"]))
    data = state["python_report"]
    require(nb["preview"] == digest(encode(data)), "试算与核对版本不同。")
    outcome = reconcile(data, False)
    people = outcome["people"]
    numbers = {(r["name"], r["pending"]): i for i, r in enumerate(people, 1)}
    paper = load(store, nb["revision"])
    precision = data.get("digits", 2)
    buf = BytesIO()
    with xlsxwriter.Workbook(
        buf, dict(in_memory=True, strings_to_formulas=False, strings_to_urls=False, strings_to_numbers=False)
    ) as book:
        book.set_properties({"created": datetime(2000, 1, 1), "title": "核算试算 · 未审批"})
        head = book.add_format(dict(bg_color="#123955", font_color="#FFFFFF", bold=True, valign="vcenter"))
        money = book.add_format(
            dict(
                num_format="#,##0" + ("." + "0" * precision if precision else ""),
                font_color="#006954",
                bold=True,
            )
        )
        raw = book.add_format(dict(num_format="#,##0.00########"))

        def tab(name, labels, widths):
            sh = book.add_worksheet(name)
            sh.hide_gridlines(2)
            sh.freeze_panes(1, 1)
            sh.set_row(0, 28)
            for j, k in enumerate(labels):
                sh.set_column(j, j, widths[j] if j < len(widths) else min(max(19, 2 * len(k) + 3), 42))
            sh.write_row(0, 0, labels, head)
            return sh

        def put(sh, i, j, v, style=None):
            require(sh.write(i, j, v, style) == 0, "内容超过工作表范围。")

        projection = Projection(data, outcome) if "excel" in data else None
        require(not nb.get("formula_required") or projection is not None,"试算缺少联动公式，不能导出。")
        if projection:
            projection.render(book,tab,money,raw,result_id)
        else:
            home = tab("核算汇总", ["指标 · 未审批", "金额或版本", "说明"], [36, 32, 80])
            home.write(1, 0, "项目可分配合计" if people else "项目合计")
            home.write_formula(
                1,
                1,
                f"=ROUND(SUM('项目明细'!B2:B{len(data['projects']) + 1}),{precision})",
                money,
                float(outcome["total"]),
            )
            home.write(1, 2, "以项目明细为准，供业务复核。")
            if people:
                for i, title, who, k in [
                    (2, "人员金额合计", "人员", "named"),
                    (3, "待分配合计", "待分配", "pending"),
                ]:
                    home.write(i, 0, title)
                    n = len(people) + 1
                    home.write_formula(
                        i,
                        1,
                        f"""=SUMIF('人员汇总'!C2:C{n},"{who}",'人员汇总'!E2:E{n})""",
                        money,
                        float(outcome[k]),
                    )
                home.write(4, 0, "舍入尾差")
                home.write_formula(4, 1, f"=ROUND(B2-B3-B4,{precision})", money, float(outcome["residual"]))
                home.write(
                    4,
                    2,
                    "原值按姓名及去向汇总后舍入" if data["rounding"] == "after_sum" else "分配逐行舍入后汇总",
                )
            home.write_row(5, 0, ["试算版本", result_id[:16], result_id])
            for i, (k, v) in enumerate(data.get("summary", {}).items(), 6):
                put(home, i, 0, k)
                put(home, i, 1, number(v), money)
                put(home, i, 2, "模型计算的附加指标，计算依据见程序页")
            if people:
                sh = tab("人员汇总", ["编号", "姓名或去向", "类别", "原值合计", "结算金额"], [12, 34, 16, 26, 22])
                n = len(data["shares"]) + 1
                for i, v in enumerate(people, 1):
                    sh.write_row(i, 0, [i, v["name"], "待分配" if v["pending"] else "人员"])

                    def roll(col):
                        return f"SUMIF('分配明细'!$A$2:$A${n},A{i + 1},'分配明细'!${col}$2:${col}${n})"

                    sh.write_formula(i, 3, "=" + roll("F"), raw, float(v["raw"]))
                    expr = roll("G") if data["rounding"] == "line" else f"D{i + 1}"
                    sh.write_formula(i, 4, f"=ROUND({expr},{precision})", money, float(v["amount"]))
                sh.autofilter(0, 0, len(people), 4)
            for kind, title in [("projects", "项目明细"), ("shares", "分配明细")]:
                items = data.get(kind)
                if not items:
                    continue
                project = kind == "projects"
                known = {"key", "amount"} if project else {"key", "name", "role", "pending", "amount"}
                columns = list(dict.fromkeys(k for item in items for k in item if k not in known))
                fields = (
                    ["项目编号", "项目金额"]
                    if project
                    else ["人员编号", "项目编号", "角色", "姓名或去向", "类别", "分配原值", "逐行舍入"]
                )
                sh = tab(title, fields + columns, [45, 22] if project else [14, 44, 24, 24, 17, 23, 18])
                for i, v in enumerate(items, 1):
                    amount = number(v["amount"])
                    if project:
                        put(sh, i, 0, v["key"])
                        put(sh, i, 1, amount, money)
                    else:
                        pending = v.get("pending", False)
                        sh.write_row(
                            i,
                            0,
                            [
                                numbers[v["name"], pending],
                                v["key"],
                                v["role"],
                                v["name"],
                                "待分配" if pending else "人员",
                            ],
                        )
                        put(sh, i, 5, amount, raw)
                        from decimal import ROUND_HALF_UP

                        line = amount.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
                        sh.write_formula(i, 6, f"=ROUND(F{i + 1},{precision})", money, float(line))
                    for j, k in enumerate(columns, len(fields)):
                        put(sh, i, j, v.get(k))
                sh.autofilter(0, 0, len(items), len(fields) + len(columns) - 1)
        sh = tab("核算程序", ["单元", "行号", "Python 原文 · 仅供复核"], [22, 11, 108])
        i = 1
        for name, code in [
            *nb["cells"].items(),
            ("独立核对", state["audit"]),
            ("核对记录", state["audit_output"]),
        ]:
            for j, line in enumerate(code.splitlines(), 1):
                sh.write_row(i, 0, [name, j])
                put(sh, i, 2, line)
                i += 1
        sh = tab("材料版本", ["原件", "文件名", "SHA-256"], [12, 65, 74])
        for i, (key, info) in enumerate(paper["files"].items(), 1):
            sh.write_row(i, 0, [key, info["name"], store.source(paper["sources"][key])["sha256"]])
    binary = buf.getvalue()
    if projection:
        projection.verify(binary)
    verify(binary, outcome, data, result_id)
    return binary


def verify(binary, outcome, data, result_id):
    wb = load_workbook(BytesIO(binary), read_only=True, data_only=True)

    def same(a, b):
        return abs(number(a) - number(b)) < Decimal("0.0000001")

    try:
        summary = list(wb["核算汇总"].values)
        require(summary[5][2] == result_id and same(summary[1][1], outcome["total"]), "报表版本或总额有误。")
        for src, tgt in zip(
            data["projects"], wb["项目明细"].iter_rows(min_row=2, values_only=True), strict=True
        ):
            require(tgt[0] == src["key"] and same(tgt[1], src["amount"]), "项目明细回读不符。")
        if outcome["people"]:
            for i, k in enumerate(("named", "pending", "residual"), 2):
                require(same(summary[i][1], outcome[k]), "汇总金额回读不符。")
            for a, b in zip(
                data["shares"], wb["分配明细"].iter_rows(min_row=2, values_only=True), strict=True
            ):
                require(
                    b[1:4] == (a["key"], a["role"], a["name"])
                    and same(b[5], a["amount"])
                    and b[4] == ("待分配" if a.get("pending") else "人员"),
                    "分配明细回读不符。",
                )
            for a, b in zip(
                outcome["people"], wb["人员汇总"].iter_rows(min_row=2, values_only=True), strict=True
            ):
                require(
                    b[1] == a["name"]
                    and same(b[3], a["raw"])
                    and same(b[4], a["amount"])
                    and b[2] == ("待分配" if a["pending"] else "人员"),
                    "人员金额回读不符。",
                )
    finally:
        wb.close()
