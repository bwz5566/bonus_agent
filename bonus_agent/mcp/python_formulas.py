"""Compile a small, untrusted row expression language to both Decimal and Excel.
Only workbook-owned coordinates and known functions reach Excel. Never eval code.
"""

import ast
from collections import defaultdict
from .python_layout import ownership
from decimal import Decimal, ROUND_HALF_UP, localcontext
import operator
from openpyxl.utils import get_column_letter as col

from bonus_core.calculator.tables import require

OPS = {
    ast.Add: ("+", operator.add),
    ast.Sub: ("-", operator.sub),
    ast.Mult: ("*", operator.mul),
    ast.Div: ("/", operator.truediv),
    ast.Eq: ("=", operator.eq),
    ast.NotEq: ("<>", operator.ne),
    ast.Lt: ("<", operator.lt),
    ast.Gt: (">", operator.gt),
    ast.LtE: ("<=", operator.le),
    ast.GtE: (">=", operator.ge),
}
ARITY = {
    "MIN": (1, 48),
    "MAX": (1, 48),
    "ABS": (1, 1),
    "ROUND": (2, 2),
    "IF": (3, 3),
    "AND": (1, 32),
    "OR": (1, 32),
    "SUMBY": (2, 8),
}


def num(v):
    if isinstance(v, bool):
        return Decimal(int(v))
    val = Decimal(str(v))
    require(
        val.is_finite() and (val == 0 or -120 <= val.adjusted() <= 120),
        "数值超出工作簿精度范围",
    )
    return val


def needs_literal(value):
    """Excel criteria can coerce numeric strings and interpret comparison characters."""
    return len(value) > 250 or any(s in value for s in "*?~<>=") or value[:1] in "0123456789+-."


def node_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "COL"
        and len(node.args) == 1
        and not node.keywords
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        return node.args[0].value
    return None


def parse(expr):
    require(
        isinstance(expr, str) and 0 < len(expr) <= 2500,
        "列公式应为不含等号前缀的表达式",
    )
    try:
        tree = ast.parse(expr.strip(), mode="eval").body
        require(sum(1 for _ in ast.walk(tree)) <= 650, "请拆分过长的表达式")
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise ValueError(f"公式无法解析 {expr[:90]}，请用 Python 表达式格式") from exc
    refs = set()

    def walk(node, depth=0):
        require(depth <= 50, "公式嵌套太深")
        name = node_name(node)
        if name is not None:
            refs.add(name)
            return
        if isinstance(node, ast.Constant) and type(node.value) in (
            int,
            float,
            str,
            bool,
        ):
            if isinstance(node.value, str):
                require(
                    len(node.value) <= 120 and node.value.isprintable(),
                    "不支持控制符或过长的文本",
                )
            else:
                num(node.value)
            return
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            args = [node.left, node.right]
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in OPS:
            args = [node.left, *node.comparators]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            args = [node.operand]
        elif isinstance(node, ast.IfExp):
            args = [node.test, node.body, node.orelse]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            fn = node.func.id.upper()
            require(fn in ARITY, f"不支持函数 {fn}，可用 {list(ARITY)}")
            lo, hi = ARITY[fn]
            args = node.args
            require(lo <= len(args) <= hi, f"{fn} 参数个数错误")
            if fn == "SUMBY":
                require(all(node_name(x) for x in args), "SUMBY 只接受列名")
        else:
            raise ValueError("只允许字段、常数、四则运算、比较和受支持函数")
        for x in args:
            walk(x, depth + 1)

    walk(tree)
    require(refs, "公式不能只写固定结果")
    return tree, refs


def evalnode(node, ref, group, live=True):
    """Compile both branches but do not evaluate the untaken branch."""
    name = node_name(node)
    if name is not None:
        return ref(name)
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, str):
            return '"' + v.replace('"', '""') + '"', v
        if type(v) is bool:
            return str(v).upper(), v
        return str(v), num(v)

    def sub(child, active=live):
        return evalnode(child, ref, group, active)

    if isinstance(node, ast.UnaryOp):
        code, v = sub(node.operand)
        sign = -1 if isinstance(node.op, ast.USub) else 1
        return ("(-" if sign < 0 else "(+") + code + ")", num(v) * sign if live else None
    if isinstance(node, (ast.Compare, ast.BinOp)):
        cmp = isinstance(node, ast.Compare)
        a, x = sub(node.left)
        b, y = sub(node.comparators[0] if cmp else node.right)
        sym, fn = OPS[type(node.ops[0] if cmp else node.op)]
        if live:
            if cmp and isinstance(x, str) and isinstance(y, str):
                v = fn(x.casefold(), y.casefold())
            else:
                v = fn(num(x), num(y))
        return f"({a}{sym}{b})", v if live else None
    if isinstance(node, ast.IfExp):
        fn = "IF"
        args = [node.test, node.body, node.orelse]
    else:
        fn = node.func.id.upper()
        args = node.args
    if fn == "SUMBY":
        return group(tuple(map(node_name, args)))
    if fn == "IF":
        cond, test = sub(args[0])
        b, x = sub(args[1], live and bool(test))
        d, y = sub(args[2], live and not test)
        return f"IF({cond},{b},{d})", x if test else y
    codes, vals = zip(*(sub(a) for a in args))
    expr = fn + "(" + ",".join(codes) + ")"
    if not live:
        return expr, None
    vs = list(map(num, vals))
    if fn == "ROUND":
        places = int(vs[1])
        require(vs[1] == places and -12 <= places <= 14, "ROUND 精度越界")
        value = vs[0].quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    elif fn == "ABS":
        value = abs(vs[0])
    else:
        value = {"MIN": min, "MAX": max, "AND": all, "OR": any}[fn](vs)
    return expr, value


def fields(items, known):
    return list(dict.fromkeys(k for item in items for k in item if k not in known))


def columns(data):
    return fields(data["projects"], {"key", "amount"}), fields(
        data.get("shares", []), {"key", "name", "role", "pending", "amount"}
    )


def ordered(nodes, available):
    order = []
    deps = {}
    todo = nodes.copy()
    while todo:
        for k, (_, refs) in list(todo.items()):
            missing = refs - available
            require(not missing, f"{k} 缺列 {sorted(missing)[:4]}，请检查项目字段名")
            if refs & todo.keys():
                continue
            deps[k] = set().union(*(deps.get(r, {r}) for r in refs))
            order.append(k)
            del todo[k]
        if not todo:
            break
        if not any(not (r & todo.keys()) for _, r in todo.values()):
            raise ValueError(f"公式循环引用 {list(todo)[:5]}")
    return order, deps


def agree(actual, want):
    if isinstance(actual, str):
        return actual == want or (actual == "" and want is None)
    if want is None:
        return False
    return abs(num(actual) - num(want)) <= Decimal("1e-8")


def build(data):
    with localcontext() as context:
        context.prec = 48
        try:
            return _build(data)
        except (
            KeyError,
            TypeError,
            RecursionError,
            OverflowError,
            ArithmeticError,
        ) as exc:
            raise ValueError(f"列公式输入或精度不正确 {str(exc)[:140]}") from exc


def _build(data, *, refresh=False):
    config = data["excel"]
    require(
        isinstance(config, dict)
        and not set(config)
        - {
            "formulas",
            "share",
            "period",
            "totals",
            "drivers",
            "required",
            "references",
            "dimensions",
            "evidence",
        },
        "excel 可用 formulas, share, period, totals, drivers, required, references, dimensions, evidence",
    )
    evidence = config.get("evidence", {})
    require(
        isinstance(evidence, dict)
        and all(isinstance(k, str) and isinstance(v, str) and len(v) <= 1500 for k, v in evidence.items()),
        "evidence 请用指标名对应简短的材料定位及规则",
    )
    pr = data["projects"]
    sh = data.get("shares", [])
    pcols, scols = columns(data)
    loc = {k: col(i) for i, k in enumerate(["amount"] + pcols, 2)}
    raw = config.get("formulas")
    require(
        isinstance(raw, dict) and "amount" in raw and set(raw) <= set(loc),
        "excel.formulas 必须含 amount 和项目中实际存在的计算列。先在 projects 提供对应原值。",
    )
    require(
        not {"项目编号", "项目金额"} & set(pcols)
        and not {
            "人员编号",
            "项目编号",
            "角色",
            "姓名或去向",
            "类别",
            "分配原值",
            "逐行舍入",
        }
        & set(scols),
        "扩展列与固定列同名，请改名",
    )

    def names(key):
        seq = config.get(key, [])
        require(
            isinstance(seq, list)
            and all(isinstance(k, str) and k in loc for k in seq)
            and len(set(seq)) == len(seq),
            f"{key} 必须是现有列名列表",
        )
        return seq

    totals = names("totals")
    drivers = names("drivers")
    require(drivers, "drivers 必须声明至少一个金额所依赖的可编辑数值输入列")
    references = names("references") if "references" in config else drivers[1:]
    require(not set(references) & set(raw), "references 指向源数据，不能指向计算结果")
    require(
        set(names("required")) <= raw.keys() | set(references),
        "required 中声明的计算列必须全部提供公式或来源引用",
    )
    nodes = {k: parse(v) for k, v in raw.items()}
    order, deps = ordered(nodes, set(loc))
    require(
        set(drivers) <= deps["amount"],
        "项目金额没有引用全部 drivers 原始列，请串联计算公式",
    )
    period = config.get("period")
    require(period is None or period in pcols, "period 应指向项目中的期间列")
    if period:
        require(
            all(type(p.get(period)) in (str, int) and str(p[period]).strip() for p in pr),
            "每一行都应有非空期间",
        )
        require(len(set(str(p[period]) for p in pr)) <= 240, "期间太多，请先归集")
    require(len(pr) * len(loc) <= 2000000, "报表过大，请先归集")
    # Only typed numeric cells may take part in arithmetic. IDs remain literal text.
    numeric = set()
    allrefs = set.union(*[r for _, r in nodes.values()])
    for k in allrefs - set(nodes):
        try:
            for row in pr:
                require(k in row, f"项目缺字段 {k}")
                if row[k] not in (None, ""):
                    num(row[k])
            numeric.add(k)
        except ArithmeticError:
            pass
    require(
        set(drivers) <= numeric and all(all(row[k] not in (None, "") for row in pr) for k in drivers),
        "可编辑驱动列必须逐行提供数值",
    )
    # SUMIFS grouping keys may be identifiers such as 0007. Never turn those
    # identifiers or a textual reporting period into floating-point numbers.
    grouped_keys = set()
    for tree, _ in nodes.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "").upper() == "SUMBY":
                grouped_keys.update(node_name(arg) for arg in node.args[1:])
    for key in grouped_keys | {period}:
        if key and key not in drivers and all(isinstance(row.get(key), str) for row in pr):
            numeric.discard(key)
    require(set(references) <= numeric, "references 请填写被公式引用的数值输入列")
    for k in references:
        require(
            all(p.get(k) not in (None, "") for p in pr),
            f"引用列 {k} 含空白。请先核实缺失记录的取值依据，或用单独的有效性标记区分缺失和零值。",
        )
    ast_share, srefs = parse(config.get("share")) if sh else (None, set())
    layout = ownership(data, pcols, scols, nodes, deps, order, srefs, references)
    scols = layout["sc"]
    loc = {k: col(j) for j, k in enumerate(["amount"] + layout["pc"], 2)}
    matrix = [{} for row in pr]
    formulas = {}
    errors = []
    grouped = {}
    literal_keys = set()

    def cell(i, k):
        if k in matrix[i]:
            return matrix[i][k]
        v = pr[i].get(k)
        return num(v or 0) if k in numeric else v

    def group(keys):
        v, *by = keys

        def key(j):
            return tuple(str(cell(j, k)).casefold() for k in by)

        if keys not in grouped:
            lookup = defaultdict(Decimal)
            for j in range(len(pr)):
                for k in by:
                    item = cell(j, k)
                    require(item not in (None, ""), f"分组列 {k} 中存在没有归属的记录，请先核实原件")
                    if isinstance(item, str) and needs_literal(item):
                        literal_keys.add(keys)
                lookup[key(j)] += num(cell(j, v))
            grouped[keys] = lookup
        area = lambda k: f"${loc[k]}$2:${loc[k]}${len(pr) + 1}"
        if keys in literal_keys:
            # SUMIFS treats '?' and '*' as wildcards and coerces some text IDs.
            conditions = ",".join(f"--({area(k)}={loc[k]}{i + 2})" for k in by)
            return f"SUMPRODUCT({conditions},{area(v)})", grouped[keys][key(i)]
        args = [area(v)]
        for k in by:
            args.extend([area(k), loc[k] + str(i + 2)])
        return "SUMIFS(" + ",".join(args) + ")", grouped[keys][key(i)]

    def check(sheet, addr, key, k, expr, val, want):
        require(len(expr) < 8100, "公式过长，拆为多列")
        if not agree(val, want) and len(errors) < 5:
            errors.append(f"{key} {k} 公式得 {str(val)[:40]}，Python 为 {str(want)[:40]}")
        formulas[sheet, addr] = ("=" + expr, val)

    for j, k in enumerate(references, 2):
        for i, row in enumerate(pr, 2):
            ref = f"'输入参数'!{col(j)}{i}"
            value = row[k]
            formulas["项目明细", loc[k] + str(i)] = ("=" + ref, num(value))
    for k in order:
        for i, row in enumerate(pr):
            try:
                expr, val = evalnode(nodes[k][0], lambda f: (loc[f] + str(i + 2), cell(i, f)), group)
                matrix[i][k] = val
                if refresh:
                    row[k] = val
                check("项目明细", loc[k] + str(i + 2), row["key"], k, expr, val, row[k])
            except (ArithmeticError, KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"第{i + 1}个项目 {k} 检查数值空白、除零或缺列，{exc}") from exc
    for k in totals:
        for i in range(len(pr)):
            num(cell(i, k))
        if k not in raw:
            numeric.add(k)
    if sh:
        require(
            "project" in srefs and srefs - {"project"} <= set(scols) and "project" not in scols,
            "share 须使用 project 关联项目金额，其他字段须是分配表实际列名",
        )
        position = {v["key"]: j for j, v in enumerate(pr)}

        def byshare(k):
            if k == "project":
                return f"'项目明细'!B{j + 2}", matrix[j]["amount"]
            return col(scols.index(k) + 8) + str(i), num(item[k])

        # Exercise the distribution formula on a copy. A term like
        # (0 * project + cached_amount) passes a one-point equality test.
        sensitivity = defaultdict(Decimal)
        for i, item in enumerate(sh, 2):
            j = position[item["key"]]
            try:
                expr, val = evalnode(ast_share, byshare, lambda _: require(False, "share 不支持 SUMBY"))
                if refresh:
                    item["amount"] = val
                check(
                    "分配明细",
                    "F" + str(i),
                    item["key"],
                    item["role"],
                    expr,
                    val,
                    item["amount"],
                )

                def shifted(k):
                    ref, value = byshare(k)
                    return ref, value + Decimal(1) if k == "project" else value

                changed = evalnode(ast_share, shifted, lambda _: require(False, "share 不支持 SUMBY"))[1]
                sensitivity[j] += num(changed) - num(val)
            except (ArithmeticError, KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"分配第{i}行 share 引用的比例和参数应为数值，{exc}") from exc
        require(
            all(abs(change - 1) <= Decimal("1e-8") for change in sensitivity.values()),
            "分配联动校验失败。将各项目金额增加 1 后，人员和待分配原值合计也应增加 1，请检查静态值、引用或比例。",
        )
    require(
        not errors,
        "Excel 联动复算与原程序不一致，请修改计算或列公式。" + " | ".join(errors),
    )
    return dict(
        **layout,
        formulas=formulas,
        numeric=numeric,
        share_inputs=srefs - {"project"},
        loc=loc,
        totals=totals,
        period=period,
    )


def simulate(data, key, field, value):
    """Re-evaluate the dependency graph without ever changing a reviewed result."""
    from .python_book import number, reconcile

    build(data)
    cfg = data["excel"]
    require(field in cfg["drivers"], "只能修改已声明的原始驱动列")
    projects = [row.copy() for row in data["projects"]]
    rows = [p for p in projects if p["key"] == key]
    require(len(rows) == 1, "项目编号不存在或不唯一")
    try:
        rows[0][field] = str(number(value))
    except ArithmeticError as exc:
        raise ValueError("试算输入必须是数值") from exc
    trial = dict(data, projects=projects, shares=[s.copy() for s in data.get("shares", [])])
    with localcontext() as context:
        context.prec = 48
        try:
            _build(trial, refresh=True)
        except ArithmeticError as exc:
            raise ValueError("此输入使公式失效，请核对范围、分母和精度") from exc
        trial["total"] = str(
            sum(num(p["amount"]) for p in projects).quantize(
                Decimal(1).scaleb(-data.get("digits", 2)), rounding=ROUND_HALF_UP
            )
        )
    changed = {}
    for left, right in zip(data["projects"], projects, strict=True):
        for k in cfg["formulas"]:
            if not agree(right[k], left[k]):
                changed[k] = changed.get(k, 0) + 1
    from .calculator import encode
    import json

    normalized = json.loads(encode(trial))
    return dict(report=trial, totals=reconcile(normalized, bool(normalized["shares"])), changes=changed)


def impact(store, result_id, key, field, value):
    import json
    from .calculator import encode

    saved = json.loads(store._load("results", result_id))
    require(saved.get("python_report", {}).get("excel"), "需提供已复核的联动报表版本")
    data = saved["python_report"]
    trial = simulate(data, key, field, value)
    return json.loads(
        encode(
            dict(
                status="simulated",
                approved=False,
                source=result_id,
                field=field,
                key=key,
                original_total=data["total"],
                total=trial["totals"]["total"],
                named=trial["totals"]["named"],
                pending=trial["totals"]["pending"],
                changed_rows=trial["changes"],
                message="仅按当前工作簿已绑定参数试算。若名单、关联关系或规则发生变化，应从原件重算。",
            )
        )
    )


GUIDE = """本阶段只补 Excel 联动，原 report 变量已保存。新建单元例如 excel_plan，必要时为每行补充数值输入、参数、计算原值，再赋 report['excel']，不要重做已有计算。不要调用文件 API。脚本示例（按本案实际列名和业务改写）：
report['excel']={'drivers':['数量'],'formulas':{'基数':'数量*单价','amount':'ROUND(基数*系数,2)'},'period':'月份','totals':['基数'],'required':['基数'],'share':'project*角色比例*个人比例'}
dimensions 列明要保留的编号和标识字段。references 可列出须链接至输入参数表的数值输入（默认首个驱动留作行输入，其他驱动引用参数表）。未被公式使用的金额快照不作为结果列；不要自行重复角色金额列。evidence 可用指标名映射到原件位置和规则说明。每个公式名必须是 projects 每行已有字段，列名精确一致。必填 drivers 是可编辑原始数值输入列名列表（如销售额），amount 公式必须通过依赖链引用它们。required 列出输出要求明确的所有计算列，formulas 逐列提供公式含 amount。不得用计算结果反推费率、冻结输入、只引用静态结果或用每行最终值代替公式。要按规则让基数、档位、系数、扣减等从原始数据和参数真正联动。行内复杂判断可新增多列，逐列校验原值，请用 Decimal 保留精度。各行输入、查表结果、档位参数、日期差、外部历史量等可放为显式字段。先核对原件中的报表要求。需要分期时用 period 指定期间列名。totals 填需分期和全期汇总的各项金额列名列表（自动汇总 amount），不要只给出静态 summary。有分配时须给 share 表达式，project 代表关联项目的 amount，其他变量是 shares 每行实际存在的数值列。没有分配则省略 share。角色分列、对账和人员跨期汇总由工具生成。
表达式为字符串，不加开头等号。不写单元格引用。使用 Python 形式 + - * /、== != > >= < <=、IF(条件,真值,假值)、AND、OR、ABS、MIN、MAX、ROUND(x,2)、SUMBY(数值列,分组列1,分组列2)对全表同组求和。非标字段名用 COL("原列名")。只能引用同行列名和常量。空白数值输入视为0，文本输出用 IF 条件和短字符串。若有缺失请显式设有无标记并按业务口径处理。若失败只改本单元重试，依据报错行的实际原值和公式定位原因。"""
