"""A calculation worksheet. No macros, external formulas, judgments or approvals."""

import json
from datetime import datetime
from decimal import Decimal
from io import BytesIO

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name

from bonus_core.calculator.excel_projection import Projection, formula
from bonus_core.calculator.tables import require


def workbook(result_id, root, state, *, typed_projects):
    buf = BytesIO()
    plan = root["plan"]
    basis = root["basis"]
    settlement = state.get("settlement")
    summary = state["summary"]
    fmt = "#,##0" + ("." + "0" * plan["digits"] if plan["digits"] else "")
    with xlsxwriter.Workbook(
        buf,
        {
            "in_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "strings_to_numbers": False,
        },
    ) as book:
        book.set_properties({"created": datetime(2000, 1, 1), "title": "奖金计算 · 待业务复核"})
        title = book.add_format(
            {"bg_color": "#123950", "font_color": "white", "bold": True, "valign": "vcenter"}
        )
        money = book.add_format({"num_format": fmt, "font_color": "#005E56", "bold": True})
        wrap = book.add_format({"text_wrap": True, "valign": "top"})

        def tab(name, columns):
            sh = book.add_worksheet(name)
            sh.freeze_panes(1, 1)
            sh.hide_gridlines(2)
            sh.set_column(0, len(columns) - 1, 21)
            sh.set_column(0, 0, 33)
            sh.set_row(0, 26)
            sh.write_row(0, 0, columns, title)
            return sh

        def put(sheet, r, c, value, numeric=False):
            if isinstance(value, str):
                require(len(value) <= 32767, "文本超出 Excel 单元格长度，请用分页接口查看原文。")
                if numeric and len(Decimal(value).as_tuple().digits) <= 15:
                    value = Decimal(value)
            require(sheet.write(r, c, value) == 0, "报表行列或内容超出 Excel 限制。")

        overview = tab("汇总", ["项目", "金额或说明"])
        overview.set_column(1, 1, 74)
        overview.write_row(1, 0, ["用途", "计算底稿 · 业务依据由 Agent 和经办人核对，未审批"])
        overview.write_row(2, 0, ["期间", plan["period"]])
        overview.write_row(3, 0, ["分配版本" if settlement else "计算版本", result_id])
        if settlement:
            overview.write_row(4, 0, ["所用计算版本", summary["basis_id"]])
        cols = ["key", "total", "payable", "alloc", "round_delta"]
        metrics = list(plan["metrics"])
        keys = basis["key_fields"]
        objects = tab(
            "对象明细",
            ["对象标识", "总额", "扣减后原值", "可分配", "舍入差额"]
            + ["分组 · " + k for k in keys]
            + ["指标 · " + m for m in metrics],
        )
        projection = Projection(root, book, tab)
        records = None
        for i, row in enumerate(basis["projects"].values(), 1):
            for j, k in enumerate(cols):
                put(objects, i, j, row[k], j != 0)
            for j, k in enumerate(keys, len(cols)):
                put(objects, i, j, row["key_values"][k])
            for j, m in enumerate(metrics, len(cols) + len(keys)):
                put(objects, i, j, row["metrics"][m])
            projection.project(objects, i, row, typed_projects[row["key"]]["metrics"])
        n = len(basis["projects"])
        objects.autofilter(0, 0, n, len(cols) + len(keys) + len(metrics) - 1)

        def total(line, title, col, expected):
            overview.write_string(line, 0, title)
            letters = xl_col_to_name(col)
            # The projection already writes B:E as numeric formulas. Fractional
            # precision of the internal Decimal amounts must not freeze the sum.
            if n and len(Decimal(expected).as_tuple().digits) <= 15:
                formula = f"=ROUND(SUM('对象明细'!{letters}2:{letters}{n + 1}),{plan['digits']})"
                overview.write_formula(line, 1, formula, money, float(expected))
            else:
                put(overview, line, 1, expected)

        total(6, "总额", 1, basis["totals"]["总额"])
        total(7, "可分配", 3, summary["total"])
        if n and plan.get("holds"):
            from decimal import ROUND_HALF_UP

            delta = sum((Decimal(row["round_delta"]) for row in basis["projects"].values()), Decimal(0))
            delta = delta.quantize(Decimal(1).scaleb(-plan["digits"]), rounding=ROUND_HALF_UP)
            overview.write_string(9, 0, "项目舍入差额（已计入可分配）")
            formula(overview, 9, 1, f"ROUND(SUM('对象明细'!E2:E{n + 1}),{plan['digits']})", delta, money)
        if not settlement and not plan.get("holds"):

            def parts(tree):
                if isinstance(tree, dict) and "ref" in tree:
                    return [tree["ref"]]
                if isinstance(tree, dict) and tree.get("op") == "add":
                    children = [parts(term) for term in tree["args"]]
                    if all(children):
                        return sum(children, [])
                return []

            names = parts(plan["metrics"][plan["amount"]])
            if 1 < len(names) <= 6 and len(names) == len(set(names)):
                from decimal import ROUND_HALF_UP

                for j, k in enumerate(names, 10):
                    val = sum(Decimal(x["metrics"][k]) for x in basis["projects"].values())
                    value = val.quantize(Decimal(1).scaleb(-plan["digits"]), rounding=ROUND_HALF_UP)
                    overview.write_string(j, 0, k)
                    code = projection.ref[k]
                    formula(
                        overview,
                        j,
                        1,
                        f"ROUND(SUM('对象明细'!{code}2:{code}{n + 1}),{plan['digits']})",
                        value,
                        money,
                    )
        overview.write_row(8, 0, ["可分配精确文本", summary["total"]])
        for j, (metric, name) in enumerate(plan.get("holds", {}).items(), 10):
            overview.write_string(j, 0, name)
            c = projection.ref[metric]
            formula(
                overview,
                j,
                1,
                f"ROUND(SUM('对象明细'!{c}2:{c}{n + 1}),{plan['digits']})",
                basis["totals"][name],
                money,
            )
        if settlement:
            records = tab(
                "分配明细",
                [
                    "对象标识",
                    "角色",
                    "人员编号",
                    "姓名或去向",
                    "角色比例",
                    "个人份额",
                    "金额原值",
                    "去向",
                    "来源",
                ],
            )
            people = tab("人员汇总", ["人员编号", "姓名或去向", "去向", "金额原值", "归属金额"])
            for i, row in enumerate(settlement["rows"], 1):
                for j, k in enumerate(
                    (
                        "project",
                        "role",
                        "person_id",
                        "name",
                        "role_rate",
                        "share",
                        "raw",
                        "destination",
                        "source",
                    )
                ):
                    put(records, i, j, row[k], 4 <= j <= 6)
            for i, row in enumerate(settlement["people"], 1):
                for j, k in enumerate(("id", "name", "destination", "raw", "amount")):
                    put(people, i, j, row[k], j >= 3)
            for i, (k, desc) in enumerate(
                [("allocated", "已归属个人"), ("pending", "待分配"), ("residual", "舍入尾差")],
                11 + len(plan.get("holds", {})),
            ):
                overview.write_string(i, 0, desc)
                put(overview, i, 1, settlement[k], True)
            projection.allocation(records, people, state, settlement, overview, 11 + len(plan.get("holds", {})))
            projection.role_columns(objects, settlement["rows"], title)
            people.set_tab_color("#008876")
        periods = projection.period_summary(tab, title, money, settlement, records)
        if periods:
            book.worksheets_objs.sort(key=lambda s: 0 if s is objects else 1 if s is periods else 2)
            for index, sheet in enumerate(book.worksheets_objs):
                sheet.index = index
            objects.activate()
        objects.set_tab_color("#175B87")
        overview.set_tab_color("#008876")
        overview.write_row(
            16 + len(plan.get("holds", {})),
            0,
            ["取数范围", "按当前核算时已匹配的原件行重算。更换材料或更改匹配条件，请发起新核算。"],
        )
        if projection.fixed:
            static = tab("固定取值", ["对象标识", "字段", "说明"])
            for i, x in enumerate(projection.fixed, 1):
                static.write_row(i, 0, x)
        notes = tab("计算方案", ["内容", "表达式及数据绑定"])
        notes.set_column(1, 1, 105)
        line = 1
        for name, source in (("计算", plan), ("分配", state.get("allocation", {}))):
            for k, v in source.items():
                if k == "tables":
                    v = {ds: {p: val for p, val in data.items() if p != "rows"} for ds, data in v.items()}
                parts = v.items() if k == "metrics" else [(k, v)]
                for field, obj in parts:
                    text = json.dumps(obj, ensure_ascii=False)
                    for pos in range(0, len(text), 30000):
                        notes.write_string(line, 0, name + " · " + field)
                        notes.write_string(line, 1, text[pos : pos + 30000], wrap)
                        notes.set_row(line, min(200, 18 * (1 + len(text) // 65)))
                        line += 1
    return buf.getvalue()
