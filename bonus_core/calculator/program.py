"""Agent-authored, closed JSON programs on the existing exact-arithmetic engine."""

from copy import deepcopy
from decimal import localcontext

from bonus_core.calculator.tables import bind, label, require, value_of
from bonus_core.engine.adaptive import (
    CalculationProgram,
    Dataset,
    Inputs,
    ProgramError,
    Record,
    Schedule,
    contract,
)


def _number(value, kind="number"):
    if isinstance(value, dict) and set(value) == {"num"}:
        value = value["num"]
    n = value_of(value, {"kind": kind})
    require(n is not None, "数字不能为空。")
    return n


def _schedule(spec):
    contract(spec, required=("method", "negative", "steps"), optional=("below",), label="阶梯")
    method, negative, below = spec["method"], spec["negative"], spec.get("below", "error")
    require(
        method in ("whole", "progressive")
        and negative in ("zero", "signed", "error")
        and below in ("first", "zero", "error"),
        "未支持的阶梯算法、负数或最低档处理。",
    )
    steps = []
    require(isinstance(spec["steps"], list) and spec["steps"], "请给出完整的阶梯。")
    for row in spec["steps"]:
        contract(row, required=("lower", "rate", "inclusive"), label="阶梯档")
        lo, rate, inc = _number(row["lower"]), _number(row["rate"], "ratio"), row["inclusive"]
        require(
            type(inc) is bool and (steps and lo > steps[-1][0] or not steps and inc),
            "阶梯下界须严格递增，首档须含下界，后续各档明确 inclusive。",
        )
        steps.append((lo, rate, inc))
    require(method != "progressive" or steps[0][0] == 0, "累进阶梯必须从零起算，起征点以下可填零费率。")
    return Schedule(tuple(steps), method, negative, below)


def _guard(node, depth=0, in_query=False):
    """Don't feed unbounded literals or recursive cross products to the evaluator."""
    require(depth <= 48, "式子过深，请拆成具名指标。")
    if isinstance(node, dict):
        if set(node) == {"num"}:
            _number(node["num"], "ratio")
        if "query" in node:
            require(not in_query, "请将嵌套聚合拆成多个独立指标或使用已算出的中间表。")
            in_query = True
        for v in node.values():
            _guard(v, depth + 1, in_query)
    elif isinstance(node, list):
        for v in node:
            _guard(v, depth + 1, in_query)
    elif type(node) in (int, float):
        _number(node)
    elif isinstance(node, str):
        require(len(node) <= 4096, "单项文本过长。请用来源位置代替整篇原文。")


class Program(CalculationProgram):
    """Bound intermediate values, including self-multiplication via named dependencies."""

    def __init__(self, *args):
        self.work = 0
        super().__init__(*args)

    def _tick(self):
        self.work += 1
        if self.work > 12_000_000:
            raise ProgramError("运算量过大。请检查跨表关联键，或按独立分组计算。", kind="limit")

    def selected_rows(self, *args, **kwargs):
        for row in super().selected_rows(*args, **kwargs):
            self._tick()
            yield row

    def eval(self, *args, **kwargs):
        self._tick()
        value = super().eval(*args, **kwargs)
        if isinstance(value, str):
            require(len(value) <= 32767, "运算生成的文本过长。")
        elif hasattr(value, "denominator") and type(value) is not int:
            require(
                value.denominator.bit_length() <= 8192 and value.numerator.bit_length() <= 8192,
                "精确分数超出范围，请检查公式。",
            )
        elif hasattr(value, "adjusted"):
            require(abs(value.adjusted()) <= 128, "运算数量级超出范围，请检查公式。")
        return value


def compile_plan(plan, fetch):
    """A plan has no award type, model, case lifecycle, or implicit role."""
    contract(
        plan,
        required=("period", "tables", "population", "metrics", "amount", "digits"),
        optional=("gross", "net", "holds", "checks", "parameters", "schedules", "evidence"),
        label="计算方案",
    )
    tables = bind(plan["tables"], fetch)
    require(tables, "至少需要一个输入表。")
    spec = {k: v for k, v in plan.items() if k != "tables"}
    _guard(spec)
    require(isinstance(plan["period"], str), "请明确核算期间。")
    population = deepcopy(plan["population"])
    contract(
        population, required=("dataset", "keys", "where"), optional=("empty_policy", "rules"), label="对象"
    )
    population.setdefault("rules", [])
    require(population["where"] != {}, "全表参与时请明确填写 where=true。")
    if population["keys"] in ([], ["$row"]):
        primary = population["dataset"]
        require(primary in tables, "请先绑定主数据表。")
        source = tables[primary]
        group = "$row" if population["keys"] else "$all"
        require(group not in source.fields, f"字段名 {group} 已被占用。")
        records = tuple(
            Record({**row.values, group: str(pos) if group == "$row" else "all"}, row.source, row.cells)
            for pos, row in enumerate(source.rows, 1)
        )
        tables[primary] = Dataset({**source.fields, group: {"kind": "id"}}, records)
        population["keys"] = [group]
    params = {label(k): _number(v, "ratio") for k, v in plan.get("parameters", {}).items()}
    schedules = {label(k): _schedule(v) for k, v in plan.get("schedules", {}).items()}
    evidence = plan.get("evidence", {})
    require(isinstance(evidence, dict), "evidence 应将指标名映射到来源说明。")
    metrics = {}
    require(
        isinstance(plan["metrics"], dict) and 1 <= len(plan["metrics"]) <= 200,
        "请提供 1 至 200 个具名指标。",
    )
    for k, expr in plan["metrics"].items():
        label(k)
        rules = evidence.get(k, [])
        require(isinstance(rules, list) and all(isinstance(t, str) for t in rules), f"{k} 的来源须为文字列表。")
        metrics[k] = {"expr": deepcopy(expr), "label": k, "rules": rules}
    require(set(evidence) <= set(metrics), "evidence 含未定义指标。")
    checks = deepcopy(plan.get("checks", []))
    for check in checks:
        contract(check, required=("id", "expr", "message"), label="断言")
        check["rules"] = []
    amount = plan["amount"]
    holds = plan.get("holds", {})
    require(
        isinstance(holds, dict) and (not holds or {"gross", "net"} <= set(plan)),
        "有扣留去向时请同时给出 gross 和 net 指标名。",
    )
    net = plan.get("net", amount)
    funding = {
        "total": plan.get("gross", net),
        "payable": net,
        "alloc": amount,
        "destinations": holds,
        "labels": {"total": "总额", "alloc": "可分配"},
        "summary_digits": plan["digits"],
        "rules": [],
    }
    return Program(
        Inputs(tables, params, schedules),
        dict(population=population, metrics=metrics, funding=funding, checks=checks),
        plan["period"],
    )


def compute(plan, fetch):
    program = compile_plan(plan, fetch)
    basis = program.basis()
    return program, basis


def distribute(program, basis, allocation, fetch):
    """Only add allocation data. Never replace any column that established the pool."""
    contract(allocation, required=("roles", "rounding"), optional=("tables",), label="分配方案")
    shares = deepcopy({k: v for k, v in allocation.items() if k != "tables"})
    _guard(shares)
    extra = bind(allocation.get("tables", {}), fetch)
    base = program.inputs
    require(not set(extra).intersection(base.datasets), "请给新增名单另取表名，不能覆盖原核算表。")
    shares["rules"] = []
    shares["rounding"].setdefault("rules", [])
    for k, role in shares["roles"].items():
        role.setdefault("label", label(k))
        role.setdefault("rules", [])
        rec = role["recipients"]
        rec.setdefault("rules", [])
        if rec.get("kind") != "pending":
            ds = (base.datasets | extra).get(rec.get("dataset"))
            if ds:
                for pair in rec.get("pairs", []):
                    if "share" in pair:
                        require(
                            ds.fields.get(pair["share"], {}).get("kind") in ("ratio", "number"),
                            f"{k} 的比例列须声明 ratio 或 number。",
                        )
    program.inputs = Inputs(base.datasets | extra, base.parameters, base.schedules, base.parameter_evidence)
    with localcontext() as ctx:
        ctx.prec = 40
        return program.settlement(shares, basis)
