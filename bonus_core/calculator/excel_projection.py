"""Translate the typed calculator tree to self-contained, traceable Excel cells.

Queries use the exact matched physical rows captured at calculation time. No
external data, arbitrary formula strings or model-provided functions execute.
"""

from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from xlsxwriter.utility import xl_col_to_name as col

from .tables import require


class ProjectionLimit(ValueError):
    pass


def month_key(plan, keys):
    """Only group by a uniquely typed population dimension, never by an ID's spelling."""
    spec = plan["tables"][plan["population"]["dataset"]]
    candidates = set(keys)
    for part in spec.get("parts", [spec]):
        candidates &= {
            name for name, attr in part["fields"].items()
            if (attr if isinstance(attr, str) else attr.get("kind")) == "month"
        }
    return next(iter(candidates)) if len(candidates) == 1 else None


def literal(value):
    if value is None:
        return '""'
    if type(value) is bool:
        return "TRUE" if value else "FALSE"
    if isinstance(value, str):
        if len(value) > 240 or any(ord(c) < 32 for c in value):
            raise ProjectionLimit()
        return '"' + value.replace('"', '""') + '"'
    if type(value) in (Decimal, int, float):
        return str(value)
    raise ProjectionLimit()


def number(value):
    n = Decimal(str(value))
    if not n.is_finite() or (n and abs(n.adjusted()) > 305):
        raise ProjectionLimit()
    return n


def cached(value, numeric):
    if value is None:
        return ""
    if type(value) is bool:
        return value
    return float(number(value)) if numeric else value


def formula(ws, i, j, expr, value, style=None, numeric=True):
    if not expr or len(expr) > 8000:
        raise ProjectionLimit()
    require(ws.write_formula(i, j, "=" + expr, style, cached(value, numeric)) == 0, "公式超过 Excel 范围。")


class Projection:
    def __init__(self, root, book, tab):
        self.plan = root["plan"]
        self.basis = root["basis"]
        self.keys = self.basis["key_fields"]
        self.metrics = list(self.plan["metrics"])
        self.key = {k: col(5 + i) for i, k in enumerate(self.keys)}
        self.ref = {k: col(5 + len(self.keys) + i) for i, k in enumerate(self.metrics)}
        self.index = {x["key"]: i for i, x in enumerate(self.basis["projects"].values(), 2)}
        self.raw = book.add_format({"num_format": "#,##0.00#########;[Red](#,##0.00#########);0.00"})
        self.rate = book.add_format({"num_format": "0.00##%"})
        self.source = book.add_format({"font_color": "#135B95", "num_format": "#,##0.00#########"})
        self.trace = {}
        self.fixed = []
        self.bands = {}
        self._queries(tab)
        self._bands(tab)

    def _bands(self, tab):
        if not self.plan.get("schedules"):
            return
        sheet = tab("分档参数", ["参数表", "起点", "费率", "含起点", "计提方式"])
        pos = 1
        for code, band in self.plan["schedules"].items():
            lines = []
            for step in band["steps"]:
                sheet.write_string(pos, 0, code)
                sheet.write_number(pos, 1, float(number(step["lower"])), self.source)
                sheet.write_number(pos, 2, float(number(step["rate"])), self.rate)
                sheet.write_boolean(pos, 3, step["inclusive"])
                sheet.write_string(pos, 4, band["method"])
                lines.append(tuple(f"'分档参数'!{c}{pos + 1}" for c in "BCD"))
                pos += 1
            self.bands[code] = lines

    def _queries(self, tab):
        pool = self.basis.get("trace_pool", {})
        if not pool:
            return
        src = tab("取数明细", ["原件与行号", "输入值", "字段", "取数组号"])
        src.set_column(0, 0, 66)
        groups = tab(
            "取数核对", ["来源表", "方法", "命中行数", "实际取值", "取数组号", "原件起止行（取数明细）"]
        )
        pos = 1
        for i, (key, t) in enumerate(pool.items(), 1):
            agg = t["aggregate"]
            value = t["result"]
            ds = t["dataset"]
            name = self.plan["population"]["dataset"] if ds.startswith("$") else ds
            meta = self.plan["tables"][name]
            fields = meta.get("parts", [meta])[0]["fields"]
            raw = t["query"].get("value") or {}
            field = raw.get("field") if isinstance(raw, dict) else None
            spec = fields.get(field, {})
            is_num = (spec if isinstance(spec, str) else spec.get("kind")) in ("money", "number", "ratio")
            is_num = is_num or agg in ("sum", "avg", "count")
            numeric = is_num or agg == "count_distinct"
            first = pos + 1
            seen = set()
            items = t["items"]
            if len(items) + pos > 1048576:
                raise ValueError("取数明细超过单张 Excel 上限。请按业务期间分组导出。")
            for item in items:
                v = item.get("value")
                if v is None:
                    continue
                if agg == "count_distinct":
                    marker = (type(v), v)
                    if marker in seen:
                        continue
                    seen.add(marker)
                src.write_string(pos, 0, item["source"])
                if type(v) is bool:
                    src.write_boolean(pos, 1, v)
                elif is_num:
                    src.write_number(pos, 1, float(number(v)), self.source)
                else:
                    src.write(pos, 1, v)
                src.write_string(pos, 2, field or "行")
                src.write_number(pos, 3, i)
                pos += 1
            groups.write_row(i, 0, [ds, agg, t["selected"]])
            groups.write_number(i, 4, i)
            span = f"'取数明细'!B{first}:B{pos}"
            fn = {
                "sum": "SUM",
                "avg": "AVERAGE",
                "count": "COUNTA",
                "count_distinct": "COUNTA",
                "min": "MIN",
                "max": "MAX",
            }.get(agg)
            expr = None
            if first <= pos and value is not None:
                groups.write_string(i, 5, f"{first} – {pos}")
                if agg == "unique":
                    expr = f"'取数明细'!B{first}"
                elif fn and (numeric or agg in ("count", "count_distinct")):
                    expr = f"{fn}({span})"
                elif agg == "exists":
                    expr = f"COUNTA({span})>0"
            if expr:
                formula(groups, i, 3, expr, value, self.raw if numeric else None, numeric)
            else:
                groups.write(i, 3, cached(value, numeric))
            self.trace[key] = (f"'取数核对'!D{i + 1}" if value is not None else '""', numeric)
        src.autofilter(0, 0, max(pos - 1, 1), 3)
        groups.autofilter(0, 0, len(pool), 5)

    def _tier(self, info, v):
        sid = info["schedule"]
        band = self.plan["schedules"][sid]
        steps = self.bands[sid]
        if info.get("output") == "rate" or band["method"] == "whole":
            out = steps[0][1]
            for threshold, rate, closed in steps[1:]:
                out = f"IF(OR({v}>{threshold},AND({closed},{v}={threshold})),{rate},{out})"
            if info.get("output") != "rate":
                out = f"({v}*{out})"
        else:
            terms = [f"{v}*{steps[0][1]}"]
            for (_, previous, _), (threshold, rate, _) in zip(steps, steps[1:]):
                terms.append(f"MAX(0,{v}-{threshold})*({rate}-{previous})")
            out = "(" + "+".join(terms) + ")"
        if band.get("negative") == "zero":
            out = f"IF({v}<0,0,{out})"
        if band.get("below") == "zero":
            out = f"IF(AND({v}>=0,{v}<{steps[0][0]}),0,{out})"
        return out

    def compile(self, node, row, refs, prefix=""):
        def rec(n):
            return self.compile(n, row, refs, prefix)

        if not isinstance(node, dict):
            return literal(node)
        if "num" in node:
            return str(number(node["num"]))
        if "key" in node:
            return prefix + self.key[node["key"]] + str(row)
        if "ref" in node:
            return prefix + self.ref[node["ref"]] + str(row)
        if "query" in node:
            for key in refs:
                if self.basis["trace_pool"][key]["query"] == node["query"]:
                    return self.trace[key][0]
            # No evidence for a branch not evaluated on this object.
            return "NA()"
        if "tier" in node:
            return self._tier(node["tier"], rec(node["tier"]["value"]))
        op = node.get("op")
        a = [rec(n) for n in node.get("args", [])]
        symbol = {
            "add": "+",
            "sub": "-",
            "mul": "*",
            "div": "/",
            "concat": "&",
            "lt": "<",
            "le": "<=",
            "gt": ">",
            "ge": ">=",
            "eq": "=",
            "ne": "<>",
        }
        if op in symbol:
            return "(" + symbol[op].join(a) + ")"
        if op in ("if", "not", "round", "min", "max", "abs", "and", "or"):
            return op.upper() + "(" + ",".join(a) + ")"
        if op == "neg":
            return "(-" + a[0] + ")"
        if op == "is_missing":
            return "(" + a[0] + '="")'
        if op == "casefold":
            return "LOWER(" + a[0] + ")"
        if op == "coalesce":
            value = a[-1]
            for x in reversed(a[:-1]):
                value = f'IF({x}="",{value},{x})'
            return value
        if op == "in":
            return "OR(" + ",".join(f"{a[0]}={v}" for v in a[1:]) + ")"
        if op == "date":
            return a[0]
        if op in ("months_between", "days_between", "year", "month", "year_month", "quarter"):
            dates = []
            for x in a:
                s = f'SUBSTITUTE({x},"-","")'
                y = f"VALUE(LEFT({s},4))"
                m = f"VALUE(MID({s},5,2))"
                dates.append((y, m, f"DATE({y},{m},IF(LEN({s})=6,1,VALUE(RIGHT({s},2))))"))
            y, m, d = dates[0]
            if op == "year":
                return y
            if op == "month":
                return m
            if op == "quarter":
                return f"ROUNDUP({m}/3,0)"
            if op == "year_month":
                return f'TEXT({d},"yyyymm")'
            y2, m2, d2 = dates[1]
            if op == "days_between":
                return f"({d2}-{d})"
            return f"(({y2}-{y})*12+{m2}-{m})"
        raise ProjectionLimit()

    def project(self, sheet, i, row, typed_metrics):
        p = self.plan
        for j, key in enumerate(("gross", "net", "amount"), 1):
            ref = self.ref[p.get(key, p["amount"])]
            formula(sheet, i, j, ref + str(i + 1), row[("total", "payable", "alloc")[j - 1]], self.raw)
        formula(sheet, i, 4, f"D{i + 1}-C{i + 1}", row["round_delta"], self.raw)
        for j, name in enumerate(self.metrics, len(self.keys) + 5):
            node = p["metrics"][name]
            refs = [x["id"] for x in row["traces"].get(name, []) if x["kind"] == "query_ref"]
            value = row["metrics"][name]
            try:
                expr = self.compile(node, i + 1, refs)
                # Both Decimal("2") and the label "2" have the same JSON
                # representation. Use the actual evaluated branch, not its spelling.
                numeric = type(typed_metrics[name]) in (Decimal, int, float)
                formula(sheet, i, j, expr, value, self.raw if numeric else None, numeric)
            except (ProjectionLimit, InvalidOperation):
                self.fixed.append([row["key"], name, "保留引擎原值，原表匹配请查计算方案"])

    def role_columns(self, sheet, rows, title):
        """Mirror the actual recipients, including repeated roles and unassigned shares."""
        slots = {}
        by_project = defaultdict(dict)
        for line, row in enumerate(rows, 2):
            group = by_project[row["project"]]
            role = row["role_id"]
            recipients = group.setdefault(role, [])
            recipients.append((line, row))
            slots.setdefault((role, len(recipients)), row["role"])
        start = 5 + len(self.keys) + len(self.metrics)
        end = start + len(slots) * 2
        if not slots or end >= 16384 or len(slots) * len(self.index) > 1000000:
            return  # the long form is always complete
        for pos, ((role, index), name) in enumerate(slots.items()):
            tag = f"{name} {index}" if (role, 2) in slots else name
            sheet.write_row(0, start + 2 * pos, [tag + " · 姓名或去向", tag + " · 原值"], title)
        sheet.write_string(0, end, "分配核对差额", title)
        sheet.set_column(start, end, 24)
        for project, i in self.index.items():
            values = by_project[project]
            gross = Decimal(self.basis["projects"][project]["alloc"])
            raw = Decimal(0)
            for j, (role, idx) in enumerate(slots):
                if len(values.get(role, [])) < idx:
                    continue
                line, row = values[role][idx - 1]
                sheet.write_string(i - 1, start + j * 2, row["name"])
                expr = f"D{i}*'分配明细'!E{line}*'分配明细'!F{line}"
                formula(sheet, i - 1, start + j * 2 + 1, expr, row["raw"], self.raw)
                raw += Decimal(row["raw"])
            digits = self.plan["digits"]
            delta = (gross - raw).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
            expr = f"ROUND(D{i}-SUM({col(start)}{i}:{col(end-1)}{i}),{digits})"
            formula(sheet, i - 1, end, expr, delta, self.raw)

    def period_summary(self, tab, title, money, settlement, records):
        """Sum original rows for each period and again for the full range, without double rounding."""
        key = month_key(self.plan, self.keys)
        if not key or not self.index:
            return None
        projects = self.basis["projects"]
        periods = defaultdict(list)
        for entry in projects.values():
            periods[entry["key_values"][key]].append(entry)
        months = sorted(periods)
        digits = self.plan["digits"]
        holds = self.plan.get("holds", {})
        headers = ["月份", "项目数", "总额", "扣减后原值", "可分配", "项目舍入差额", *holds.values()]
        sh = tab("核算汇总", headers)
        sh.set_column(0, 0, 24)
        sh.set_column(1, 1, 12)
        sh.set_column(2, len(headers) - 1, 23)
        sources = [("B", "total"), ("C", "payable"), ("D", "alloc"), ("E", "round_delta")]
        sources.extend((self.ref[field], field) for field in holds)
        end = len(projects) + 1
        period = self.key[key]
        match = f"'对象明细'!${period}$2:${period}${end}"
        for i, name in enumerate(months + [None], 1):
            group = projects.values() if name is None else periods[name]
            sh.write_string(i, 0, name or "全期合计", title if name is None else None)
            count = f"COUNTA({match})" if name is None else f"COUNTIF({match},$A{i+1})"
            formula(sh, i, 1, count, len(group))
            for j, (c, field) in enumerate(sources, 2):
                span = f"'对象明细'!{c}2:{c}{end}"
                fn = f"SUM({span})" if name is None else f"SUMIF({match},$A{i+1},{span})"
                with localcontext() as ctx:
                    ctx.prec = 50
                    value = sum(Decimal((r["metrics"] if j >= 6 else r)[field]) for r in group)
                    value = value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
                formula(sh, i, j, f"ROUND({fn},{digits})", value, money if name is None else self.raw)
        sh.merge_range(len(months)+3, 0, len(months)+3, len(headers)-1,
                       "全期按原值汇总。项目舍入差额 = 可分配 − 扣减后原值，已含在可分配中。")
        if settlement and settlement["rows"] and len(months) <= 16378:
            self._period_people(sh, months, key, settlement, records, title, money)
        return sh

    def _period_people(self, sh, months, key, settlement, records, title, money):
        offset = len(months) + 5
        members = settlement["people"]
        if offset + len(members) + 3 >= 1048576 or len(months) * len(members) > 1000000:
            return
        records.write_string(0, 12, "归属月份", title)
        amounts = defaultdict(Decimal)
        for i, r in enumerate(settlement["rows"], 1):
            m = self.basis["projects"][r["project"]]["key_values"][key]
            expr = f"'对象明细'!{self.key[key]}{self.index[r['project']]}"
            formula(records, i, 12, expr, m, numeric=False)
            amounts[r["destination"], r["person_id"], m] += Decimal(r["raw"])
        sh.write_row(offset, 0, ["姓名或去向", "类型", *months, "全期原值", "归属金额"], title)
        sh.set_column(2, len(months)+3, 21)
        last = len(settlement["rows"]) + 1
        for pos, p in enumerate(members, 2):
            line = offset + pos - 1
            sh.write_string(line, 0, p["name"])
            sh.write_string(line, 1, "个人" if p["destination"] == "person" else "待分配")
            for j, m in enumerate(months, 2):
                fn = (f"SUMIFS('分配明细'!$G$2:$G${last},'分配明细'!$K$2:$K${last},{pos},"
                      f"'分配明细'!$M$2:$M${last},{col(j)}${offset+1})")
                formula(sh, line, j, fn, amounts[p["destination"], p["id"], m], self.raw)
            formula(sh, line, len(months)+2, f"'人员汇总'!D{pos}", p["raw"], self.raw)
            formula(sh, line, len(months)+3, f"'人员汇总'!E{pos}", p["amount"], money)
        foot = offset + len(members) + 1
        sh.write_string(foot, 0, "人员及待分配合计", title)
        for j, m in enumerate(months + [None, None], 2):
            total = (sum(v for (_, _, when), v in amounts.items() if when == m) if m else
                     sum(Decimal(p["raw" if j == len(months)+2 else "amount"]) for p in members))
            formula(sh, foot, j, f"SUM({col(j)}{offset+2}:{col(j)}{foot})", total, self.raw)
        sh.write_string(foot+1, 0, "人员舍入尾差", title)
        d = self.plan["digits"]
        formula(sh, foot+1, len(months)+3, f"ROUND(E{len(months)+2}-{col(len(months)+3)}{foot+1},{d})",
                settlement["residual"], money)

    def allocation(self, records, people, result, settlement, overview, first):
        identities = {(x["destination"], x["id"]): i for i, x in enumerate(settlement["people"], 2)}
        records.write_row(0, 9, ["项目金额", "人员汇总行", "结算输入"])
        rule = settlement["rounding"]
        for i, r in enumerate(settlement["rows"], 1):
            x = self.index[r["project"]]
            formula(records, i, 9, f"'对象明细'!D{x}", self.basis["projects"][r["project"]]["alloc"], self.raw)
            records.write_number(i, 10, identities[r["destination"], r["person_id"]])
            expr = result["allocation"]["roles"][r["role_id"]]["rate"]
            try:
                rate = self.compile(expr, x, [], "'对象明细'!")
                formula(records, i, 4, rate, r["role_rate"], self.rate)
            except (ProjectionLimit, InvalidOperation):
                self.fixed.append([r["project"], r["role"], "制度比例保留引擎原值"])
            records.write_number(i, 5, float(number(r["share"])), self.rate)
            formula(records, i, 6, f"J{i + 1}*E{i + 1}*F{i + 1}", r["raw"], self.raw)
            if rule["when"] == "after_sum":
                formula(records, i, 11, f"G{i + 1}", r["raw"], self.raw)
        n = len(settlement["rows"]) + 1
        records.set_column(8, 8, 55)
        records.set_column(9, 11, 18)
        records.autofilter(0, 0, n - 1, 11)
        if rule["when"] != "after_sum" or n <= 1:
            return
        for i, r in enumerate(settlement["people"], 1):
            expr = f"SUMIF('分配明细'!K2:K{n},ROW(),'分配明细'!L2:L{n})"
            formula(people, i, 3, expr, r["raw"], self.raw)
            formula(people, i, 4, f"ROUND(D{i + 1},{rule['digits']})", r["amount"], self.raw)
        m = len(identities) + 1
        people.autofilter(0, 0, m - 1, 4)
        for j, (dest, name) in enumerate((("person", "allocated"), ("pending", "pending"))):
            expr = f"""SUMIF('人员汇总'!C2:C{m},"{dest}",'人员汇总'!E2:E{m})"""
            formula(overview, first + j, 1, expr, settlement[name], self.raw)
        formula(
            overview,
            first + 2,
            1,
            f"ROUND(B8-B{first + 1}-B{first + 2},{self.plan['digits']})",
            settlement["residual"],
            self.raw,
        )
