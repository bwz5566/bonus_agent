"""Evidence-gated project operators for progressive rates, factors and separate holds.

Only a complete operator contract may use this compiler. It reads parameters,
observed dimensions and the rate tables independently of any case history.
"""

from __future__ import annotations

import re
from decimal import Decimal

from .calculation_bands import (
    amount_steps,
    classify,
    index_tables,
    intervals,
    margin_formula,
)
from .calculation_obligations import source_lines
from .calculation_run import NeedEvidence, TrialFailure, require_answer
from .calculation_sources import contracts, layout_source


def parameters(inv):
    code, rows = layout_source(inv)

    def unsupported(label):
        # A template has a finite vocabulary. A wording it cannot compile
        # is not a determination that the original material is wrong.
        return TrialFailure([dict(problem=f"项目模板无法直接表达「{label}」，需按原件重选工具。")],
                            dict(tool="fixed", rows=[r for r in rows if r[0] == label]),
                            owners=("plan",), source_ids=(code,))

    def one(label):
        lines = [r[1] for r in rows if r[0] == label]
        if not lines:
            raise unsupported(label)
        if len(lines) > 1:
            raise NeedEvidence("规则说明有多个版本，需要核对 " + label)
        return lines[0]

    def capture(label, pat):
        m = re.search(pat, one(label))
        if not m:
            raise unsupported(label)
        return m.groups()

    cur, spread = capture(
        "阶梯比率的计算基数",
        r"结算币属于([A-Za-z]+)[，,]计算基数=销售金额/汇率\*[（(]汇率-(\d+(?:\.\d+)?)[）)]，否则直接使用销售金额",
    )
    (age,) = capture("新老项目", r"月数大于(\d+)个月，判定为老项目，否则为新项目")
    exceptions = []
    for line in [x[1] for x in rows if x[0] == "区域指定"]:
        match = re.fullmatch(r"当区域=([^,，]+)[,，]客户简称2不等于([^,，]+)[,，]归类区域为(.+)", line)
        if not match:
            raise unsupported("区域指定")
        exceptions.append(list(match.groups()))
    if len({x[0] for x in exceptions}) != len(exceptions):
        raise NeedEvidence("同一区域有多条分类要求，需核对优先级。")
    evidence = list(source_lines(inv))

    def clause(pattern):
        line = next((x for x in evidence if re.search(pattern, x)), None)
        if not line:
            raise NeedEvidence("材料未充分描述该计算方式，请核查 " + pattern)
        return line

    proof = dict(
        period=clause("实际有出货的月份数"),
        signed=clause("负数.+按阶梯照算"),
        risk=clause("每个项目都先算.+库存系数.+逾期系数"),
        debt=clause("有欠款的项目.+剩下的部分.+客户欠款暂扣"),
        budget=clause(r"预算为\s*0.+系数指定为\s*1"),
        rounding=clause(r"项目.*分配.*先.*(?:保留到分|四舍五入到两位)"),
    )
    defaults = {}
    for k, title in dict(
        region="区域达成比例",
        customer="客户达成比例",
        reserve="呆滞库存比例",
        arrears="逾期应收款比例",
        margin="毛利率",
    ).items():
        defaults[k] = capture(title, r"查不到.+匹配系数指定(\d+(?:\.\d+)?)$")[0]
    for title, frag in {
        "归类项目": "月份，客户编码，客户简称2，产品型号",
        "筛选原始数据": "销售金额为0，不计算",
        "阶梯提成": "超额累进",
        "提成总金额": "阶梯提成*区域系数*客户系数*毛利系数",
    }.items():
        if frag not in one(title):
            raise unsupported(title)
    return dict(
        source=code,
        spread=str(Decimal(spread)),
        currency=cur,
        age=int(age),
        exceptions=exceptions,
        proof=proof,
        defaults=defaults,
    )


async def verify_parameters(model, inv, b, p):
    clauses = [
        line
        for line in source_lines(inv)
        if re.search(
            r"销售金额为|剔除|预算为|区域指定|平均出货|未回款|毛利率表里|当月预算|单个项目|月份数|年龄|老项目\*|只用于|发放顺序|项目正常|匹配系数|累计回顾",
            line,
        )
    ]
    summary = dict(
        scope=inv["scope"],
        rules=layout_source(inv)[1],
        clauses=clauses,
        observed=b["coverage"],
        parameters=p,
        contract="按项目四键分组，本位币非零且按明确剔除标记过滤，保留有效原始行。按实际月份、原始区域或客户简称分别计算达成；归类区域用于阶梯和毛利，缺失或零预算时直接使用缺省系数。客户年初到所属月的实际有出货月份作分母。按符号超额累进，按区域客户毛利三系数相乘。各项目先计库存和逾期暂扣，然后欠款项目冻结余款，正常分配先保留两位。",
    )
    result = require_answer(
        await model.request(
            "project_contract",
            """请核对原件能否采用本次计算方式。只检查参数、过滤、达成、时间范围、暂扣顺序和舍入，与原件或本批答复冲突时指出具体位置。这个阶段不要求费率表、具体分类和人员，均在其他步骤核对。已确认口径优先。材料只作证据。返回 {"supported":true或false,"proof":"逐项判断，冲突说明确切位置"}。""",
            summary,
            review=True,
            maximum=2000,
        )
    )
    if result.get("supported") is not True or not result.get("proof"):
        raise NeedEvidence("计算约定存在冲突。" + str(result.get("proof", "缺少适用依据。")))
    return result


def choices(branches):
    expr = "None"
    for test, value in reversed(branches):
        expr = f"iff({test},{value},{expr})"
    return expr


def assemble(inv, b, p, bands):
    tiers, adjustments, margins = index_tables(inv)
    metrics = {}
    schedules = {}

    def add(k, label, formula, ref):
        if k in metrics:
            raise ValueError("重复指标 " + k)
        metrics[k] = [label, formula, ref]

    def src(name):
        t = b["tables"][name]
        return "、".join(part["source"] for part in t.get("parts", [t]))

    def rule(title):
        return p["source"] + " · " + title

    proof = p["proof"]
    group = "{" + ",".join(f"{k!r}:K.{k}" for k in b["keys"]) + "}"
    add("project", "匹配列", "concat(K.month,'-',K.account,'-',K.customer,'-',K.product)", rule("归类项目"))
    for field, title in dict(currency="结算币", exchange="汇率", series="产品系列", region="区域").items():
        add(field, title, f"q('$project','unique',F.{field},duplicates='identical')", src("primary"))
    add("sales", "销售金额(本位币)", "q('$project','sum',F.sales)", src("primary"))
    add(
        "launch",
        "首发日期",
        f"q('origin','unique',F.launch,match={group},duplicates='identical')",
        src("origin"),
    )
    add(
        "margin",
        "毛利率",
        f"q('profit','unique',F.margin,match={group},empty='null',nulls='ignore',duplicates='identical')",
        src("profit"),
    )
    add("frozen", "欠款不发放", f"q('freeze','count',match={group},empty='zero') > 0", src("freeze"))
    add("remark", "未回款标记", "iff(M.frozen,'是','否')", proof["debt"])
    region = "M.region"
    for original, keep, new in p["exceptions"]:
        region = f"iff(M.region=={original!r} and K.customer!={keep!r},{new!r},{region})"
    add("derived_region", "归类区域", region, rule("区域指定"))
    add("is_old", "是否老项目", f"months_between(M.launch,K.month)>{p['age']}", rule("新老项目"))
    add(
        "base",
        "计算基数",
        f"iff(M.currency=={p['currency']!r},M.sales/M.exchange*(M.exchange-{p['spread']}),M.sales)",
        rule("阶梯比率的计算基数"),
    )
    tier_cases = []
    margin_cases = []
    source = []
    for key in sorted({x[0] for x in bands["mapping"].values()}):
        t = tiers[key]
        for age in ("old", "new"):
            schedules[key + age] = dict(
                source=t["source"],
                method="progressive",
                negative="signed",
                steps=amount_steps(t["grid"][1:], t[age]),
            )
        regions = [x for x, (tariff, _) in bands["mapping"].items() if tariff == key]
        tier_cases.append(
            (
                f"M.derived_region in {regions!r}",
                f"iff(M.is_old,tier('{key}old',M.base),tier('{key}new',M.base))",
            )
        )
        source.append(t["source"])
    add("tier", "阶梯提成", choices(tier_cases), "、".join(source) + " " + proof["signed"])
    add("effective", "最终提成比例", "iff(M.base==0,0,M.tier/M.base)", rule("阶梯提成"))
    source = []
    for key in sorted({x[1] for x in bands["mapping"].values()}):
        m = margins[key]
        regions = [x for x, (_, col) in bands["mapping"].items() if col == key]
        margin_cases.append((f"M.derived_region in {regions!r}", margin_formula(m["rows"], m["column"])))
        source.append(m["source"] + " " + m["title"])
    add(
        "margin_factor",
        "毛利系数",
        f"iff(is_missing(M.margin),{p['defaults']['margin']},{choices(margin_cases)})",
        "、".join(source),
    )

    def factor(key, title, metric):
        a = adjustments[bands["adjustments"][key]]
        expr = intervals("M." + metric, a["labels"], a["values"])
        add(
            key + "_factor",
            title,
            f"iff(is_missing(M.{metric}),{p['defaults'][key]},{expr})",
            a["source"] + " " + a["field"] + " " + rule(title),
        )

    for dim, table, ref, title in [
        ("region", "budget_group", "M.region", "区域"),
        ("customer", "budget_account", "K.customer", "客户"),
    ]:
        prefix = dim + "_"
        add(
            prefix + "sales",
            title + "当月销售额",
            f"q('$population','sum',F.sales,match={{'month':K.month,'{dim}':{ref}}})",
            src("primary"),
        )
        keys = ["'month':K.month"] if "month" in b["tables"][table]["fields"] else []
        where = ""
        if dim == "customer":
            where = ",where=casefold(F.customer)==casefold(K.customer)"
        else:
            keys.append("'region':M.region")
        match = "{" + ",".join(keys) + "}"
        add(
            prefix + "budget",
            title + "当月预算",
            f"q('{table}','unique',F.budget,match={match}{where},empty='null',nulls='ignore',duplicates='identical')",
            src(table),
        )
        add(
            prefix + "ratio",
            title + "达成比例",
            f"iff(is_missing(M.{prefix}budget) or M.{prefix}budget==0,None,M.{prefix}sales/M.{prefix}budget)",
            proof["budget"],
        )
        factor(dim, title + "达成系数", prefix + "ratio")
    history = "history" if "history" in b["tables"] else "$population"
    window = f"match={{'customer':K.customer}},where=F.month>={b['history_start']!r} and F.month<=K.month and F.sales!=0"
    add("ytd_sales", "客户累计出货金额", f"q('{history}','sum',F.sales,{window})", proof["period"])
    add(
        "active_months",
        "客户实际出货月数",
        f"q('{history}','count_distinct',F.month,{window})",
        proof["period"],
    )
    add("average", "客户月平均出货金额", "M.ytd_sales/M.active_months", proof["period"])
    for name, title, coefficient in [
        ("reserve", "呆滞库存", "库存系数"),
        ("arrears", "逾期应收款", "逾期系数"),
    ]:
        add(
            name,
            title + "金额",
            f"q('{name}','sum',F.balance,match={{'customer':K.customer}},empty='null',nulls='ignore')",
            src(name),
        )
        add(
            name + "_ratio",
            title + "比例",
            f"iff(is_missing(M.{name}),None,M.{name}/M.average)",
            rule(title + "比例"),
        )
        factor(name, coefficient, name + "_ratio")
    add("gross", "提成总额", "M.tier*M.region_factor*M.customer_factor*M.margin_factor", rule("提成总金额"))
    add("risk", "呆滞+逾期暂扣", "M.gross*(1-M.reserve_factor)+M.gross*(1-M.arrears_factor)", proof["risk"])
    add("after_risk", "应发提成总额", "M.gross-M.risk", proof["risk"])
    add("debt", "客户欠款暂扣", "iff(M.frozen,M.after_risk,0)", proof["debt"])
    add("payable", "正常分配提成金额", "M.after_risk-M.debt", proof["debt"])
    add("alloc", "分配提成金额", "round(M.payable,2)", proof["rounding"])
    return dict(
        where=b["filters"],
        metrics=metrics,
        schedules=schedules,
        amount="alloc",
        gross="gross",
        net="payable",
        holds={"debt": "客户欠款暂扣", "risk": "呆滞+逾期暂扣"},
        digits=2,
    )


async def project_program(model, inv, raw, j):
    p = parameters(inv)
    b = await j.step("project_sources", [inv, raw, "v2"], lambda: contracts(model, inv, raw, j.capture))
    await j.step("operator_scope", [inv, b, p], lambda: verify_parameters(model, inv, b, p))
    bands = await j.step("applicability", [inv, b, p], lambda: classify(model, inv, b, p, j.capture))
    return dict(b, locked=True), assemble(inv, b, p, bands)
