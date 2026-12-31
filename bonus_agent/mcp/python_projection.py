"""Render a validated column plan. Formula coordinates are assigned only by the host."""

from collections import defaultdict, Counter
from decimal import Decimal, ROUND_HALF_UP
from openpyxl.utils import get_column_letter as col
from openpyxl import load_workbook
from io import BytesIO
from bonus_core.calculator.tables import require
from .python_formulas import build, num, agree, needs_literal


class Projection:
    def __init__(self, data, outcome):
        self.data = data
        self.outcome = outcome
        self.plan = build(data)
        self.digits = data.get("digits", 2)
        self.pr = data["projects"]
        self.sh = data.get("shares", [])
        self.ps = outcome["people"]
        self.expected = {}
        self.bykey = defaultdict(list)
        for j, r in enumerate(self.sh, 2):
            self.bykey[r["key"]].append((j, r))
        self.rownum = {p["key"]: i for i, p in enumerate(self.pr, 2)}
        self.period = self.plan["period"]
        self.periods = list(dict.fromkeys(str(p[self.period]) for p in self.pr)) if self.period else []
        self.metrics = ["amount"] + [k for k in self.plan["totals"] if k != "amount"]
        self.periodmap = {p["key"]: str(p[self.period]) for p in self.pr} if self.period else {}

    def cash(self, v):
        return num(v).quantize(Decimal(1).scaleb(-self.digits), rounding=ROUND_HALF_UP)

    def formula(self, ws, row, j, formula, value, style=None):
        addr = col(j + 1) + str(row)
        require(formula.startswith("=") and len(formula) < 8192, "请拆分过长的公式")
        key = ws.name, addr
        require(key not in self.expected, "公式位置重复")
        self.expected[key] = (formula, value)
        cache = float(value) if isinstance(value, Decimal) else value
        require(ws.write_formula(row - 1, j, formula, style, cache) == 0, "公式写入失败")

    def bound(self, ws, i, j, value, numeric, style, plain):
        key = ws.name, col(j + 1) + str(i)
        if key in self.plan["formulas"]:
            expr, cached = self.plan["formulas"][key]
            self.formula(ws, i, j, expr, cached, style if isinstance(cached, Decimal) else None)
        else:
            v = num(value) if numeric and value not in ("", None) else value
            require(ws.write(i - 1, j, v, plain if numeric else None) == 0, "列值写入失败")

    def render(self, book, tab, money, raw, rid):
        # Roles need distinct positions even for a repeated name and a zero allocation.
        pc, sc = self.plan["pc"], self.plan["sc"]
        slots = {}
        for k, rows in self.bykey.items():
            counts = Counter()
            for j, r in rows:
                role = r["role"]
                counts[role] += 1
                slots[k, role, counts[role]] = j, r
        start = 2 + len(pc)
        labels, rolecols = self.plan["headers"], self.plan["roles"]
        sheet = tab("项目明细", labels, [40, 19])
        blue = book.add_format({"font_color": "#15529B", "num_format": "#,##0.00########"})
        for i, p in enumerate(self.pr, 2):
            sheet.write_string(i - 1, 0, p["key"])
            self.bound(sheet, i, 1, p["amount"], True, money, blue)
            for j, k in enumerate(pc, 2):
                self.bound(sheet, i, j, p.get(k), k in self.plan["numeric"], raw, blue)
            refs = []
            for offset, (role, n) in enumerate(rolecols):
                item = slots.get((p["key"], role, n))
                if not item:
                    continue
                idx, r = item
                j = start + 2 * offset
                self.formula(sheet, i, j, f"='分配明细'!D{idx}", r["name"])
                self.formula(sheet, i, j + 1, f"='分配明细'!F{idx}", num(r["amount"]), raw)
                refs.append(col(j + 2) + str(i))
            if refs:
                self.formula(
                    sheet,
                    i,
                    len(labels) - 1,
                    f"=ROUND(B{i}-({'+'.join(refs)}),{self.digits})",
                    0,
                    money,
                )
        sheet.autofilter(0, 0, len(self.pr), len(labels) - 1)
        home = tab("核算汇总", ["指标 · 未审批", "金额或版本", "说明"], [38, 30, 76])
        end = len(self.pr) + 1
        home.write_string(1, 0, "项目可分配合计" if self.sh else "项目合计")
        self.formula(
            home,
            2,
            1,
            f"=ROUND(SUM('项目明细'!B2:B{end}),{self.digits})",
            self.outcome["total"],
            money,
        )
        home.write_string(1, 2, "蓝色为输入或参数。修改参数仅用于试算，不更新原件或复核结论。")
        if self.sh:
            n = len(self.ps) + 1
            for i, title, label, k in [
                (3, "人员金额合计", "人员", "named"),
                (4, "待分配合计", "待分配", "pending"),
            ]:
                home.write_string(i - 1, 0, title)
                self.formula(
                    home,
                    i,
                    1,
                    f"""=SUMIF('人员汇总'!C2:C{n},"{label}",'人员汇总'!E2:E{n})""",
                    self.outcome[k],
                    money,
                )
            home.write_string(4, 0, "舍入尾差")
            self.formula(
                home,
                5,
                1,
                f"=ROUND(B2-B3-B4,{self.digits})",
                self.outcome["residual"],
                money,
            )
        home.write_row(5, 0, ["试算版本", rid[:16], rid])
        for i, k in enumerate(self.metrics[1:], 7):
            letter = self.plan["loc"][k]
            home.write_string(i - 1, 0, k)
            self.formula(
                home,
                i,
                1,
                f"=ROUND(SUM('项目明细'!{letter}2:{letter}{end}),{self.digits})",
                self.cash(sum(num(p[k]) for p in self.pr)),
                money,
            )
        if self.sh:
            self.people(tab, raw, money, blue, sc)
        if self.period:
            self.monthly(tab, raw, money)
        self.parameters(tab, blue)
        require(set(self.plan["formulas"]) <= set(self.expected), "计算列有遗漏")

    def parameters(self, tab, blue):
        refs = self.plan["references"]
        if refs:
            src = tab("输入参数", ["项目编号", *refs], [40])
            for i, p in enumerate(self.pr, 1):
                src.write_string(i, 0, p["key"])
                for j, k in enumerate(refs, 1):
                    v = p[k]
                    require(
                        src.write(i, j, num(v) if v not in (None, "") else None, blue) == 0, "参数写入失败"
                    )
            src.autofilter(0, 0, len(self.pr), len(refs))
        log = tab(
            "参数与公式",
            ["指标", "位置", "性质", "定义或引用", "直接依赖", "原件依据"],
            [26, 22, 20, 68, 54, 48],
        )
        evidence = self.data["excel"].get("evidence", {})
        exprs = self.data["excel"]["formulas"]
        for i, (k, l) in enumerate(self.plan["loc"].items(), 1):
            address = "项目明细 " + l
            if k in refs:
                kind = "引用"
                desc = "输入参数 " + col(refs.index(k) + 2)
            elif k in exprs:
                kind = "公式"
                desc = exprs[k]
            elif k in self.plan["numeric"]:
                kind = "数值输入"
                desc = "蓝色单元格可用于试算"
            else:
                kind = "标识或文本"
                desc = "保留原值"
            for j, v in enumerate(
                [
                    k,
                    address,
                    kind,
                    desc,
                    "、".join(self.plan["dependencies"].get(k, [])),
                    evidence.get(k, ""),
                ]
            ):
                require(log.write_string(i, j, v) == 0, "指标说明过长")
        i = len(self.plan["loc"]) + 1
        if self.sh:
            log.write_row(
                i,
                0,
                [
                    "分配原值",
                    "分配明细 F",
                    "公式",
                    self.data["excel"]["share"],
                    "、".join(["project", *sorted(self.plan["share_inputs"])]),
                    evidence.get("share", ""),
                ],
            )
            i += 1
        for group, fields in self.plan["excluded"].items():
            for k in fields:
                log.write_row(i, 0, [k, group, "仅存档", "未绑定到计算或汇总，原值保留在试算版本中"])
                i += 1

    def people(self, tab, raw, money, blue, sc):
        ids = {(r["name"], r["pending"]): i for i, r in enumerate(self.ps, 1)}
        people = tab(
            "人员汇总",
            ["编号", "姓名或去向", "类别", "原值合计", "结算金额"],
            [10, 36, 15, 24, 21],
        )
        end = len(self.sh) + 1
        for i, r in enumerate(self.ps, 2):
            people.write_row(i - 1, 0, [i - 1, r["name"], "待分配" if r["pending"] else "人员"])

            def roll(k):
                return f"SUMIF('分配明细'!$A$2:$A${end},A{i},'分配明细'!${k}$2:${k}${end})"

            self.formula(people, i, 3, "=" + roll("F"), r["raw"], raw)
            expr = roll("G") if self.data["rounding"] == "line" else f"D{i}"
            self.formula(people, i, 4, f"=ROUND({expr},{self.digits})", r["amount"], money)
        people.autofilter(0, 0, len(self.ps), 4)
        labels = [
            "人员编号",
            "项目编号",
            "角色",
            "姓名或去向",
            "类别",
            "分配原值",
            "逐行舍入",
        ] + sc
        sheet = tab("分配明细", labels, [14, 40, 25, 32, 14, 24, 20])
        self.detail = sheet
        for i, v in enumerate(self.sh, 2):
            pending = v.get("pending", False)
            sheet.write_row(
                i - 1,
                0,
                [
                    ids[v["name"], pending],
                    v["key"],
                    v["role"],
                    v["name"],
                    "待分配" if pending else "人员",
                ],
            )
            self.bound(sheet, i, 5, v["amount"], True, raw, blue)
            self.formula(
                sheet,
                i,
                6,
                f"=ROUND(F{i},{self.digits})",
                self.cash(v["amount"]),
                money,
            )
            for j, k in enumerate(sc, 7):
                self.bound(sheet, i, j, v.get(k), k in self.plan["share_inputs"], raw, blue)
        sheet.autofilter(0, 0, len(self.sh), len(labels) - 1 + bool(self.period))

    def monthly(self, tab, raw, money):
        # Amounts use the configured period. Person columns show raw values across periods.
        months = self.periods
        literal = len({m.casefold() for m in months}) != len(months) or any(
            isinstance(r[self.period], str) and needs_literal(r[self.period]) for r in self.pr
        )
        colperiod = self.plan["loc"][self.period]
        rows = len(self.pr) + 1
        digits = self.digits
        labels = ["期间", "项目合计", *self.metrics[1:]] + [p["name"] + " · 原值" for p in self.ps]
        sheet = tab("分期汇总", labels, [18])
        dest = defaultdict(Decimal)
        for v in self.sh:
            dest[self.periodmap[v["key"]], v["name"], v.get("pending", False)] += num(v["amount"])
        sharecol = None
        if self.sh:
            dt = self.detail
            sharecol = col(8 + len(self.plan["sc"]))
            dt.write_string(0, 7 + len(self.plan["sc"]), "关联期间")
            for i, v in enumerate(self.sh, 2):
                src = self.rownum[v["key"]]
                self.formula(
                    dt,
                    i,
                    7 + len(self.plan["sc"]),
                    f"='项目明细'!{colperiod}{src}",
                    self.pr[src - 2][self.period],
                )
        for i, month in enumerate(months, 2):
            group = [p for p in self.pr if str(p[self.period]) == month]
            sheet.write(i - 1, 0, group[0][self.period])
            for j, k in enumerate(self.metrics, 1):
                c = self.plan["loc"][k]
                expression = f"SUMIF('项目明细'!${colperiod}$2:${colperiod}${rows},A{i},'项目明细'!${c}$2:${c}${rows})"
                if literal:
                    expression = f"SUMPRODUCT(--EXACT('项目明细'!${colperiod}$2:${colperiod}${rows},A{i}),'项目明细'!${c}$2:${c}${rows})"
                self.formula(
                    sheet,
                    i,
                    j,
                    f"=ROUND({expression},{digits})",
                    self.cash(sum(num(r[k]) for r in group)),
                    money,
                )
            for j, person in enumerate(self.ps, 1):
                n = len(self.sh) + 1
                expr = f"=SUMIFS('分配明细'!$F$2:$F${n},'分配明细'!${sharecol}$2:${sharecol}${n},A{i},'分配明细'!$A$2:$A${n},{j})"
                if literal:
                    expr = f"=SUMPRODUCT(--EXACT('分配明细'!${sharecol}$2:${sharecol}${n},A{i}),--('分配明细'!$A$2:$A${n}={j}),'分配明细'!$F$2:$F${n})"
                self.formula(
                    sheet,
                    i,
                    len(self.metrics) + j,
                    expr,
                    dest[month, person["name"], person["pending"]],
                    raw,
                )
        i = len(months) + 2
        sheet.write_string(i - 1, 0, "全期")
        for j, k in enumerate(self.metrics, 1):
            pos = 2 if j == 1 else j + 5
            total = self.cash(sum(num(p[k]) for p in self.pr))
            self.formula(sheet, i, j, f"='核算汇总'!B{pos}", total, money)
        for j, p in enumerate(self.ps, 1):
            self.formula(sheet, i, len(self.metrics) + j, f"='人员汇总'!D{j + 1}", p["raw"], raw)

    def verify(self, binary):
        book = load_workbook(BytesIO(binary), read_only=True, data_only=False)
        try:
            found = {
                (ws.title, x.coordinate): x.value
                for ws in book
                for row in ws
                for x in row
                if x.data_type == "f"
            }
            require(
                found == {k: v[0] for k, v in self.expected.items()},
                "Excel 实际公式缺失或引用有变化",
            )
        finally:
            book.close()
        book = load_workbook(BytesIO(binary), read_only=True, data_only=True)
        try:
            for ws in book:
                for row in ws:
                    for x in row:
                        if x.data_type == "e":
                            raise ValueError(f"Excel {ws.title} {x.coordinate} 错误")
                        # An empty cache is valid only for a formula returning "".
                        target = self.expected.get((ws.title, getattr(x, "coordinate", None)))
                        if target:
                            require(
                                agree(target[1], x.value),
                                f"Excel {ws.title} {x.coordinate} 缓存值不符",
                            )
        finally:
            book.close()
