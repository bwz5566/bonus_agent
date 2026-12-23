"""A small Python expression language. No Python objects or code execution.

Compile once per draft. An exact polynomial identity check covers every input,
including each side of a boolean branch, before evaluating actual Decimal rows.
"""
from __future__ import annotations

import ast
from decimal import Decimal
from itertools import product


class FormulaError(ValueError):
    pass


def _parse(source, names, switches):
    if not isinstance(source, str) or not 0 < len(source) <= 320 or not source.isascii():
        raise FormulaError("请输入 1 到 320 个英文字符的单个算式")
    try:
        tree = ast.parse(source.strip(), mode="eval")
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise FormulaError("算式无法解析，请只写等号右边的 Python 表达式") from exc
    if sum(1 for _ in ast.walk(tree)) > 90 or "#" in source:
        raise FormulaError("算式过长或包含注释")

    def visit(node):
        if isinstance(node, ast.Name) and node.id in names:
            return ("var", node.id)
        if isinstance(node, ast.Constant) and type(node.value) is int and node.value in (0, 1):
            return ("number", node.value)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            return (type(node.op).__name__, visit(node.left), visit(node.right))
        if (isinstance(node, ast.IfExp) and isinstance(node.test, ast.Name)
                and node.test.id in switches):
            return ("if", node.test.id, visit(node.body), visit(node.orelse))
        raise FormulaError("只可用指定变量、0、1、括号、加减乘和已声明的布尔条件。实际遇到 "
                           + (node.id if isinstance(node, ast.Name) else type(node).__name__))
    return visit(tree.body)


def _terms(expr, flags, known=None):
    op, *args = expr
    if op == "var":
        return (known or {}).get(args[0], {(args[0],): 1})
    if op == "number":
        return {(): 1} if args[0] else {}
    if op == "if":
        return _terms(args[1] if flags[args[0]] else args[2], flags, known)
    left, right = (_terms(part, flags, known) for part in args)
    if op == "Mult":
        if len(left) * len(right) > 128:
            raise FormulaError("乘积展开过长，请拆分为中间指标")
        result = {}
        for a, x in left.items():
            for b, y in right.items():
                key = tuple(sorted(a + b))
                result[key] = result.get(key, 0) + x*y
    else:
        result = left.copy()
        for key, value in right.items():
            result[key] = result.get(key, 0) + (value if op == "Add" else -value)
    return {k: v for k, v in result.items() if v}


def _evaluate(expr, row):
    op, *args = expr
    if op == "var":
        value = row[args[0]]
        if type(value) is not Decimal or not value.is_finite():
            raise FormulaError("缺少有效数值 " + args[0])
        return value
    if op == "number":
        return Decimal(args[0])
    if op == "if":
        flag = row[args[0]]
        if type(flag) is not bool:
            raise FormulaError("缺少明确条件 " + args[0])
        return _evaluate(args[1] if flag else args[2], row)
    a, b = (_evaluate(part, row) for part in args)
    return a*b if op == "Mult" else a+b if op == "Add" else a-b


def compile_formulas(proposed, specifications):
    """Specifications are trusted, ordered (inputs, switches, invariant) triples."""
    if not isinstance(proposed, dict) or set(proposed) != set(specifications):
        raise FormulaError("python 字段需要完整填写 " + ", ".join(specifications))
    expressions = {}
    conditions = sorted({key for _, switches, _ in specifications.values() for key in switches})
    known = {values: {} for values in product((False, True), repeat=len(conditions))}
    for key, (names, switches, invariant) in specifications.items():
        try:
            expr = _parse(proposed[key], names, switches)
            expected = _parse(invariant, names, switches)
            for values, prior in known.items():
                flags = dict(zip(conditions, values))
                result = _terms(expr, flags, prior)
                if result != _terms(expected, flags, prior):
                    raise FormulaError(f"与已绑定算子的资金关系不一致，条件 {flags}。"
                                       "核对原文、系数、符号和冻结分支，原文超出能力请说明。")
                prior[key] = result
            expressions[key] = expr
        except FormulaError as exc:
            raise FormulaError(f"{key} 算式错误，{exc}") from exc

    def run(**row):
        output = {}
        for name, expression in expressions.items():
            output[name] = row[name] = _evaluate(expression, row)
        return output
    return run


def commission_money_program(source, method):
    hold = {"additive": "total*(1-stock_factor)+total*(1-overdue_factor)",
            "multiplicative": "total*(1-stock_factor*overdue_factor)"}[method]
    return compile_formulas(source, {
        "total": (("tier","region_factor","customer_factor","gross_factor"), (),
                  "tier*region_factor*customer_factor*gross_factor"),
        "hold": (("total","stock_factor","overdue_factor"), (), hold),
        "debt": (("total","hold"), ("frozen",), "total-hold if frozen else 0"),
        "payable": (("total","hold","debt"), ("frozen",), "0 if frozen else total-hold"),
    })


def contribution_program(source):
    return compile_formulas(source, {
        "raw": (("alloc","role_rate","share"), (), "alloc*role_rate*share"),
    })
