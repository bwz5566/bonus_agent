"""Translate short, Agent-written expressions into the calculator's closed JSON syntax.

Only the Python expression parser is used. Data never reaches eval, exec,
imports, attribute access or a general-purpose formula interpreter.
"""

from __future__ import annotations

import ast
import keyword
import unicodedata
from decimal import Decimal

from bonus_core.engine.adaptive import AGGREGATES, OPERATORS


def reference(namespace, alias):
    """Render an exact calculator identifier, never interpolate arbitrary source text."""
    accessor = {"F": "field", "M": "ref", "K": "key", "P": "period"}[namespace]
    if not isinstance(alias, str) or not alias:
        raise ValueError("引用必须提供非空的字段或指标代号。")
    if (
        alias.isidentifier()
        and not keyword.iskeyword(alias)
        and unicodedata.normalize("NFKC", alias) == alias
    ):
        return f"{namespace}.{alias}"
    return f"{accessor}({alias!r})"


def reference_name(node, namespace):
    """Recognise only a direct reference, including its quoted spelling."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == namespace:
        return node.attr
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == {"F": "field", "M": "ref", "K": "key", "P": "period"}[namespace]
        and not node.keywords
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        return node.args[0].value
    return None


def metric_refs(expr):
    for node in ast.walk(ast.parse(expr.strip(), mode="eval")):
        name = reference_name(node, "M")
        if name is not None:
            yield name


def operation(name, *args):
    return {"op": name, "args": list(args)}


_BINARY = {
    ast.Add: "add",
    ast.Sub: "sub",
    ast.Mult: "mul",
    ast.Div: "div",
    ast.Lt: "lt",
    ast.LtE: "le",
    ast.Gt: "gt",
    ast.GtE: "ge",
    ast.Eq: "eq",
    ast.NotEq: "ne",
    ast.And: "and",
    ast.Or: "or",
    ast.USub: "neg",
    ast.Not: "not",
}


class Syntax:
    def __init__(self, expression, *, aliases=None):
        if not isinstance(expression, str) or len(expression) > 5000:
            raise ValueError("每个指标请使用长度不超过 5000 的表达式文本。")
        self.src = expression.strip()
        self.aliases = aliases or {}

    def parse(self):
        try:
            node = ast.parse(self.src, mode="eval")
            if sum(1 for _ in ast.walk(node)) > 1500:
                raise ValueError("单个表达式过长，请拆成指标。")
            return self.lower(node.body)
        except (SyntaxError, KeyError, IndexError, RecursionError, TypeError) as exc:
            raise ValueError(f"请核对表达式 {self.src[:160]}，{str(exc)[:120]}") from None

    @staticmethod
    def text(n):
        if not isinstance(n, ast.Constant) or not isinstance(n.value, str):
            raise ValueError("表名、列名、选项等必须是字符串常量。")
        return n.value

    def lower(self, x):
        sub = self.lower
        if isinstance(x, ast.Constant):
            if type(x.value) in (str, bool, int) or x.value is None:
                return x.value
            if type(x.value) is float:
                raw = ast.get_source_segment(self.src, x)
                if not Decimal(raw).is_finite():
                    raise ValueError("数值不是有限小数。")
                return {"num": raw}
        if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name):
            namespace = {"F": "field", "K": "key", "M": "ref", "P": "period"}[x.value.id]
            return {namespace: self.aliases.get(x.attr, x.attr) if namespace == "ref" else x.attr}
        if isinstance(x, ast.Name) and x.id in self.aliases:
            return {"ref": self.aliases[x.id]}
        if isinstance(x, ast.UnaryOp):
            return operation(_BINARY[type(x.op)], sub(x.operand))
        if isinstance(x, ast.Compare):
            if len(x.ops) != 1:
                raise ValueError("请将连续比较拆成两个比较，用 and 连接。")
            if isinstance(x.ops[0], (ast.In, ast.NotIn)) and isinstance(
                x.comparators[0], (ast.List, ast.Tuple)
            ):
                result = operation("in", sub(x.left), *map(sub, x.comparators[0].elts))
                return operation("not", result) if isinstance(x.ops[0], ast.NotIn) else result
            return operation(_BINARY[type(x.ops[0])], sub(x.left), sub(x.comparators[0]))
        if isinstance(x, ast.BinOp):
            return operation(_BINARY[type(x.op)], sub(x.left), sub(x.right))
        if isinstance(x, ast.BoolOp):
            return operation(_BINARY[type(x.op)], *map(sub, x.values))
        if isinstance(x, ast.IfExp):
            return operation("if", sub(x.test), sub(x.body), sub(x.orelse))
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Name):
            name = x.func.id
            a = x.args
            if name == "q":
                if len(a) not in (2, 3):
                    raise ValueError(
                        "q('表','聚合',取值表达式,match={},where=筛选条件)；关联和筛选请使用命名参数。"
                    )
                ds, agg = map(self.text, a[:2])
                if agg not in AGGREGATES:
                    raise ValueError(f"未知聚合 {agg}。")
                q = {"dataset": ds, "aggregate": agg, "match": {}, "empty": "error", "nulls": "error"}
                if agg == "unique":
                    q["duplicates"] = "error"
                if len(a) == 3:
                    value = a[2]
                    q["value"] = sub(value)
                seen = set()
                for param in x.keywords:
                    k = param.arg
                    if k in seen:
                        raise ValueError("查询参数重复。")
                    seen.add(k)
                    node = param.value
                    if k == "match" and isinstance(node, ast.Dict):
                        for field, val in zip(node.keys, node.values):
                            if self.text(field) in q["match"]:
                                raise ValueError("关联字段重复。")
                            q["match"][self.text(field)] = sub(val)
                    elif k == "where":
                        q[k] = sub(node)
                    elif k in ("empty", "nulls", "duplicates"):
                        q[k] = self.text(node)
                    else:
                        raise ValueError(f"无效聚合参数 {k}。")
                if agg == "unique" and q["duplicates"] not in ("identical", "error"):
                    raise ValueError("unique 的 duplicates 只允许 error 或 identical，不能忽略不同值。")
                return {"query": q}
            if x.keywords:
                raise ValueError(f"{name} 不支持命名参数。")
            if name in ("tier", "rate") and len(a) == 2:
                return {
                    "tier": {
                        "schedule": self.text(a[0]),
                        "value": sub(a[1]),
                        "output": "rate" if name == "rate" else "amount",
                    }
                }
            if name in ("field", "ref", "key", "period") and len(a) == 1:
                v = self.text(a[0])
                return {name: self.aliases.get(v, v) if name == "ref" else v}
            if name == "iff":
                name = "if"
            if name in OPERATORS:
                return operation(name, *map(sub, a))
        raise ValueError(f"不支持的语法 {ast.get_source_segment(self.src, x)[:130]}。请使用许可算式。")


def expression(s, aliases=None):
    return Syntax(s, aliases=aliases).parse()


def schedules(raw):
    result = {}
    for name, s in raw.items():
        if (
            not isinstance(s, dict)
            or not {"method", "steps", "negative"} <= s.keys()
            or not isinstance(s["steps"], list)
        ):
            raise ValueError(f"schedules.{name} 需要 method、negative 和 steps 数组。")
        if set(s) - {"method", "steps", "negative", "below", "source"}:
            raise ValueError(f"{name} 阶梯表存在无法识别的选项。")
        rows = []
        for i, row in enumerate(s["steps"]):
            if isinstance(row, dict) and set(row) == {"lower", "rate", "inclusive"}:
                row = [row["lower"], row["rate"], row["inclusive"]]
            if not isinstance(row, list) or len(row) != 3 or type(row[2]) is not bool:
                raise ValueError(
                    f"schedules.{name}.steps 第 {i + 1} 档需要 [数值下界,比率,是否含下界] 或 lower、rate、inclusive 三个字段。不能省略边界归属。"
                )
            rows.append(dict(lower=row[0], rate=row[1], inclusive=row[2]))
        result[name] = dict(
            method=s["method"], negative=s["negative"], below=s.get("below", "error"), steps=rows
        )
    return result


def compile_basis(period, binding, sources, draft):
    from .calculation_planner import data_bindings

    if set(draft) - {
        "where",
        "metrics",
        "schedules",
        "amount",
        "gross",
        "net",
        "holds",
        "digits",
        "notes",
        "checks",
    }:
        raise ValueError("请只提供规定的顶层字段。")
    labels = {}
    for k, metric in draft["metrics"].items():
        if isinstance(metric, dict) and set(metric) == {"val"}:
            metric = metric["val"]
            draft["metrics"][k] = metric
        if (
            not isinstance(metric, list)
            or len(metric) != 3
            or not all(isinstance(x, str) and x.strip() for x in metric)
        ):
            raise ValueError(f"指标 {k} 应为 [显示名,算式文字,依据位置]。")
        labels[k] = metric[0]
    if len(set(labels.values())) != len(labels):
        raise ValueError("指标显示名重复。")
    metrics = {}
    evidence = {}
    for k, (name, expr, cite) in draft["metrics"].items():
        try:
            metrics[name] = expression(expr, labels)
        except ValueError as exc:
            raise ValueError(f"{name} 指标 {k} 编写不正确。{exc}") from None
        evidence[name] = [cite]

    def metric_id(path, val):
        code = val.removeprefix("M.") if isinstance(val, str) else None
        if code not in labels:
            raise ValueError(f"{path} 需要已有指标代号，收到 {str(val)[:70]}。可用 {list(labels)[:48]}。")
        return labels[code]

    plan = dict(
        period=period,
        tables=data_bindings(binding, sources),
        metrics=metrics,
        evidence=evidence,
        population=dict(dataset=binding["primary"], keys=binding["keys"], where=expression(draft["where"])),
        schedules=schedules(draft.get("schedules", {})),
        amount=metric_id("amount", draft["amount"]),
        digits=draft["digits"],
    )
    for k in ["gross", "net"]:
        if k in draft:
            plan[k] = metric_id(k, draft[k])
    if "holds" in draft:
        holds = draft["holds"]
        if isinstance(holds, list):
            # A list of existing codes already specifies the metrics. Use their
            # original display labels, never infer a destination from text.
            items = [metric_id(f"holds[{i}]", code) for i, code in enumerate(holds)]
            pairs = [(label, label) for label in items]
        elif isinstance(holds, dict):
            pairs = [(metric_id(f"holds.{code}", code), name) for code, name in holds.items()]
        else:
            raise ValueError("holds 必须是 {扣项指标代号:显示名称} 或不重复的指标代号列表。")
        if (
            len(dict(pairs)) != len(pairs)
            or not all(isinstance(n, str) and n.strip() for _, n in pairs)
            or len({n for _, n in pairs}) != len(pairs)
        ):
            raise ValueError("holds 扣项代号和显示名称须唯一、非空。")
        plan["holds"] = dict(pairs)
    if draft.get("checks"):
        for k, v in draft["checks"].items():
            if not isinstance(v, list) or len(v) != 2 or not all(isinstance(x, str) and x.strip() for x in v):
                raise ValueError(f"checks.{k} 需要 [布尔算式,错误说明]。")
        plan["checks"] = [
            dict(id=k, expr=expression(v[0], labels), message=v[1]) for k, v in draft["checks"].items()
        ]
    return plan
