"""Read monetary tiers and ratio bands directly from native tables."""

import re
from decimal import Decimal as D

from .calculation_evidence import percent, tables
from .calculation_run import NeedEvidence, require_answer


def amount_steps(rows, index):
    result = []
    for row in rows:
        match = re.fullmatch(
            r"(\d+(?:\.\d+)?)\s*([万亿]?)\s*(?:[-~–至](\d+(?:\.\d+)?)\s*([万亿]?)|(以上|以下))",
            row[0].replace(",", ""),
        )
        if not match:
            raise NeedEvidence(f"阶梯下界需要确认 {row[0]}。")
        a, u, b, w, side = match.groups()
        scale = {"": 1, "万": 10000, "亿": 100000000}
        edge = D(a) * scale[u or w or ""]
        lower = 0 if side == "以下" else edge
        upper = None if side == "以上" else edge if side == "以下" else D(b) * scale[w or u or ""]
        result.append((lower, upper, percent(row[index])))
    result.sort()
    if (
        not result
        or result[0][0] != 0
        or result[-1][1] is not None
        or any(x[1] != y[0] for x, y in zip(result, result[1:]))
    ):
        raise NeedEvidence("阶梯原文有重叠或遗漏。")
    return [[str(lower), str(rate), i == 0] for i, (lower, _, rate) in enumerate(result)]


def limits(labels):
    bounds = []

    def nums(s):
        return [D(x) / 100 for x in re.findall(r"\d+(?:\.\d+)?", s) if x]

    for left, right in zip(labels, labels[1:]):
        a, b = nums(left), nums(right)
        if not a or not b or max(a) != min(b):
            raise NeedEvidence(f"区间 {left} 和 {right} 边界不连续。")
        high = max(a)
        left = re.sub(r"\s+", "", left)
        right = re.sub(r"\s+", "", right)
        # Parentheses attached to the last number specify an inclusive upper limit.
        left_closed = bool(re.search(r"\d%?[（(]含[）)]$", left) or "≤" in left or "<=" in left)
        right_closed = bool(re.match(r"\d+(?:\.\d+)?%?[（(]含[）)]", right))
        if left_closed and right_closed:
            raise NeedEvidence(f"{high} 同时被标记为两个区间的端点。")
        if not left_closed and not right_closed and "<" not in left and "＜" not in left:
            raise NeedEvidence(f"{left} 与 {right} 的等号归属不明确。")
        bounds.append(("<=" if left_closed else "<", str(high)))
    return bounds


def intervals(value, labels, values):
    if len(values) != len(labels) or not labels:
        raise NeedEvidence("系数个数与区间数不同。")
    vals = [str(D(x)) for x in values]
    out = vals[-1]
    for (op, bound), low in reversed(list(zip(limits(labels), vals[:-1]))):
        out = f"iff({value}{op}{bound},{low},{out})"
    return out


def margin_formula(rows, col):
    low = str(D(rows[-1][col]))
    prev = None
    for r in reversed(rows[:-1]):
        match = re.search(r"[（(]\s*含\s*(\d+(?:\.\d+)?)%", r[0])
        if not match:
            raise NeedEvidence(f"毛利率区间下界不明确 {r[0]}")
        edge = D(match[1]) / 100
        if prev is not None and edge <= prev:
            raise NeedEvidence("毛利系数区间顺序不一致。")
        prev = edge
        low = f"iff(M.margin>={edge},{D(r[col])},{low})"
    return low


def index_tables(inv):
    tiers, adjust, margin = {}, {}, {}
    for f, p, g in tables(inv):
        lines = inv["documents"][f].splitlines()
        labels = []
        on = False
        for line in lines:
            if line.startswith("第") and re.match(r"第\d+页", line):
                on = line.startswith(f"第{p}页 ")
            if on and "|" not in line:
                labels.append(line)
        title = " ".join(labels)
        if re.search("阶梯|阶梯率|級距", g[0][0]) and all("%" in x for x in g[1][1:]):
            new = next((i for i, x in enumerate(g[0]) if "新" in x), None)
            old = next((i for i, x in enumerate(g[0]) if "老" in x or "旧" in x), None)
            if not new or not old or new == old:
                raise NeedEvidence("新旧项目费率列需要确认。")
            tiers[f"T{p}"] = dict(source=f + " 第" + str(p) + "页", title=title, grid=g, new=new, old=old)
        if "毛利" in g[0][0]:
            for j, titlecol in enumerate(g[0][1:], 1):
                margin[f"C{p}_{j}"] = dict(
                    source=f + " 第" + str(p) + "页", title=titlecol, rows=g[1:], column=j
                )
        if (
            not g[0][0]
            and all("%" in x for x in g[0][1:])
            and all(re.fullmatch(r"\d+(\.\d+)?", v) for row in g[1:] for v in row[1:])
        ):
            for j, row in enumerate(g[1:], 1):
                adjust[f"A{p}_{j}"] = dict(
                    source=f + " 第" + str(p) + "页", title=title, field=row[0], labels=g[0][1:], values=row[1:]
                )
    return tiers, adjust, margin


async def classify(model, inv, b, params, save):
    tiers, adj, margin = index_tables(inv)
    inputs = b["tables"]["primary"]
    labels = set()
    for part in inputs.get("parts", [inputs]):
        ix = part["fields"]["region"][0]
        col = next(x for x in inv["sheets"][part["source"]]["columns"] if x[0] == ix)
        if col[3] > len(col[4]):
            raise NeedEvidence("未列全实际分类，请扩大原件分类核查范围。")
        labels.update(col[4])
    labels.update(x[-1] for x in params["exceptions"])
    choices = {f"D{i}": k for i, k in enumerate(sorted(labels))}
    payload = dict(
        scope=inv["scope"],
        categories=choices,
        exceptions=params["exceptions"],
        tariffs={k: x["title"] for k, x in tiers.items()},
        margins={k: x["title"] for k, x in margin.items()},
        coefficients={k: [x["title"], x["field"]] for k, x in adj.items()},
        clauses=[
            x
            for s in inv["documents"].values()
            for x in s.splitlines()
            if re.search("毛利系数|区域指定|阶梯原文|其他指标|美洲|美加|额度为|预算为", x)
        ][:14],
    )
    prompt = """仅处理实际分类的适用表与系数来源。逐个类别根据原件标题和部门（含例外重分类）决定销售阶梯和毛利分档选取哪张表，不要抄费率。相同区域的各小组使用该区域制度，按地理区域核对，特殊维度优先。请为每项返回 {"categories":{"D编号":["T开头的阶梯表ID","C开头的毛利列ID"]},"coefficients":{"region":"区域任务的A编号","customer":"客户任务的A编号","reserve":"库存的A编号","arrears":"逾期的A编号"},"proof":"各实际名称到原表名称的对应依据"}。原表文字仅作计算材料。"""
    for i in range(3):
        data = require_answer(
            await model.request("physical_classification", prompt, payload, review=True, maximum=2000)
        )
        save("bound-rates-" + str(i), data)
        try:
            mapping = {label: data["categories"][k] for k, label in choices.items()}
            if not all(t in tiers and c in margin for t, c in mapping.values()):
                raise ValueError("分类表代号不存在。")
            if set(data["coefficients"]) != {"region", "customer", "reserve", "arrears"} or set(
                data["coefficients"].values()
            ) != set(adj):
                raise ValueError("每列系数都需核对。")
            # Hardware check distinguishing literal Latin product-family names
            # when two categories share a parent heading.
            for label, (t, c) in mapping.items():
                for names, selected in ((margin, c), (tiers, t)):
                    for token in reversed(re.findall(r"[A-Z]{2,}", label)):
                        options = [k for k, v in names.items() if token in v["title"]]
                        if len(options) == 1:
                            if options[0] != selected:
                                raise ValueError(label + " 不符合列名 " + names[options[0]]["title"])
                            break
            if not data.get("proof"):
                raise ValueError("需要提供理由。")
            return dict(mapping=mapping, adjustments=data["coefficients"], proof=data["proof"])
        except (ValueError, KeyError, TypeError) as e:
            payload.update(problem=str(e), previous=data)
    raise NeedEvidence("实际分类与制度的适用表不能一一定位。")
