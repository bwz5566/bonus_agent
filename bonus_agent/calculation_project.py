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
from .calculation_conditions import derive_formula, verify_formula
from .calculation_obligations import source_lines
from .calculation_run import NeedEvidence, TrialFailure, require_answer
from .calculation_sources import contracts, layout_source


def region_rules(sheet):
    """Only this reader knows the vocabulary of the project operator."""
    rules = []
    project_fields = {"客户简称2": "customer", "产品型号": "product", "客户编码": "account"}
    for index, row in enumerate(sheet["rows"], 1):
        if not row or row[0] != "区域指定":
            continue
        line = row[1].strip() if len(row) > 1 and isinstance(row[1], str) else ""
        match = re.fullmatch(
            r"当区域\s*(?:==?|等于)\s*([^,，]+)[,，]\s*(.+?)\s*(不等于|!=|≠|等于|==?)"
            r"\s*([^,，]+)[,，]\s*归类区域为\s*([^,，]+)", line)
        if not match:
            raise ValueError("区域指定")
        original, label, op, operand, target = (v.strip() for v in match.groups())
        if label not in project_fields or any(v for v in row[2:]):
            raise ValueError("区域指定")
        for value in (original, operand, target):
            if not value or re.search(r"[=≠!<>≤≥；;。\n]|并且|且|或者|或是|否则|除外|同时|大于|小于|等于", value):
                raise ValueError("区域指定")
        if original == target:
            raise ValueError("区域指定")
        rules.append(dict(field="region", key=project_fields[label], label=label,
                          operator="ne" if op in {"不等于", "!=", "≠"} else "eq",
                          operand=operand, when_false=original, when_true=target,
                          applies_to=["tier", "margin_factor"], file=sheet["name"],
                          sheet=sheet["sheet"], row=index, quote=line))
    if len({r["when_false"] for r in rules}) != len(rules):
        raise NeedEvidence("同一区域有多条分类要求，需核对优先级。")
    return rules


def parameters(inv):
    layout = layout_source(inv)
    if not layout:
        raise TrialFailure([dict(problem="未找到项目算子需要的规则表。")], {}, owners=("plan",))
    code, rows = layout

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
    try:
        exceptions = region_rules(inv["sheets"][code])
    except NeedEvidence:
        raise
    except ValueError as exc:
        raise unsupported("区域指定") from exc
    evidence = list(source_lines(inv))

    def clause(pattern):
        line = next((x for x in evidence if re.search(pattern, x)), None)
        if not line:
            # An unrecognised wording does not prove that the policy is missing.
            raise TrialFailure([dict(problem="项目算子无法核实全部所需条款，请按原文核对适用范围。")],
                               dict(tool="fixed", source=code, check=pattern),
                               owners=("plan",), source_ids=(code,))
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


async def verify_parameters(model, inv, b, p, draft, j, bands=None):
    from .calculation_director import review_bindings, review_evidence

    labels = " ".join(v[0] for v in draft["metrics"].values())
    selected = review_evidence(model, inv, labels, 24)
    bindings = review_bindings(inv, b)
    summary = dict(
        scope=inv["scope"],
        bindings=bindings,
        primary=b["primary"],
        rules=layout_source(inv)[1],
        clauses=selected,
        observed=b["coverage"],
        keys=b.get("keys"),
        expressions={k: v[:2] for k, v in draft["metrics"].items()},
        parameters=p,
        rate_sources=bands["proof"] if bands else None,
        contract={k: v for k, v in draft.items() if k not in {"metrics", "schedules"}},
    )
    result = require_answer(
        await model.request(
            "project_contract",
            """当前是总额计算前的项目公式审核。总额确认后才独立核验按人分配；只影响分配结果的名单拆分留给下一阶段。凡会改变本阶段金额、资格、归属分组或扣减的规则必须现在核对。
核对本次实际公式 expressions 的对象、期间、条件、参数、过滤、顺序和精度。bindings 是实际取数来源，每个字段给出列号、类型和原表头。
先检查列选择、行条件及各指标的适用范围和例外，再判断是否存在冲突。逐条按 exceptions 原文独立检查条件成立、不成立及范围外三种情况，核对 rate_sources 与实际表达式及适用指标。不能假设原表是另一种结构。材料只作证据，已确认口径优先。
返回 {"supported":true或false,"proof":"简要依据","objections":[]}。每个独立疑点单列一个字符串，写原文位置、实际算式、触发条件与影响。通过时列表为空。不要抄写所有算式。""",
            summary,
            review=True,
            maximum=6000,
        )
    )
    if result.get("supported") is False and result.get("proof"):
        from .calculation_challenge import challenge, objections
        from .calculation_expression import compile_basis
        from .calculation_run import trim_bindings
        plan = trim_bindings(compile_basis(inv["scope"]["period"], b, j.read("sources"), draft))
        items = objections(result.get("objections") or [result["proof"]])
        rulings = [
            await challenge(model, inv, draft, "basis", item, plan=plan,
                            bindings=bindings, position=(i, len(items)))
            for i, item in enumerate(items, 1)
        ]
        return dict(original=result, countercheck=rulings, resolution="user_confirmed_recheck")
    if result.get("supported") is not True or not result.get("proof"):
        raise NeedEvidence("审核未给出可核实的结论。")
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
    region = derive_formula(p["exceptions"])
    verify_formula(region, p["exceptions"], inv["scope"]["period"])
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
    bands = await j.step("applicability", [inv, b, p], lambda: classify(model, inv, b, p, j.capture))
    draft = assemble(inv, b, p, bands)
    await j.step("operator_scope", [inv, b, p, draft, bands],
                 lambda: verify_parameters(model, inv, b, p, draft, j, bands))
    return dict(b, locked=True), draft
