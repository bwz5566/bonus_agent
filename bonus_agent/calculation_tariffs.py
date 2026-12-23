"""Multi-axis percentage tables. Values are loaded only from physical cells."""

from __future__ import annotations

import re

from .calculation_author import _RULES, merge
from .calculation_expression import expression
from .calculation_row_rules import focused, grids, percentage
from .calculation_run import NeedEvidence, require_answer


def regions(tables):
    selectors = {}
    detail = {}
    for table, info in tables.items():
        cols = info["rates"]
        if not cols:
            continue
        sets = {}
        for n, row in enumerate(info["body"], 1):
            select = row[: min(cols)]
            boundary = next((i for i, s in enumerate(select) if re.search(r"\d\s*[%％]", s)), len(select))
            key = tuple(select[:boundary])
            if key not in sets:
                sets[key] = []
            sets[key].append((n, select[boundary:], row))
        for key, group in sets.items():
            code = "C" + str(len(selectors) + 1)
            selectors[code] = dict(
                table=table,
                category=list(key),
                bands={str(i): t for i, t, r in group},
                text={
                    str(i): [r[c] for c in cols]
                    for i, t, r in group
                    if any(percentage(r[c]) is None for c in cols)
                },
            )
            detail[code] = dict(table=table, values={str(i): r for i, t, r in group})
    return selectors, detail


def exception_enumeration(excerpts, definition, config):
    """Resolve compactly enumerated missing categories against one bound rate axis."""
    candidates = set()
    paired = set()
    for row in definition["cells"]:
        for key, label in re.findall(r"""M\.(\w+)\s*==\s*['"]([^'"]+)['"]""", row["category"]):
            if key not in config["metrics"]:
                continue
            for q in excerpts:
                for line in q["context"]:
                    for prefix, first, rest in re.findall(
                        r"[“「]([^”」\d]{2,35})(\d+)((?:[/／]\d+)+)[”」]", line
                    ):
                        suffix = re.split(r"[+＋]", prefix)[-1].strip()
                        prefix = re.sub(r"[\s+＋]", "", prefix)
                        terms = tuple(prefix + digit for digit in [first] + re.split(r"[/／]", rest[1:]))
                        if suffix and label.startswith(suffix) and prefix != suffix:
                            status = prefix[: -len(suffix)]
                            flags = [
                                k for k, m in config["metrics"].items() if m[0].removeprefix("是否") == status
                            ]
                            parts = tuple(x[len(status) :] for x in terms)
                            selectors = " ".join(x["category"] for x in definition["cells"])
                            if (
                                len(flags) == 1
                                and re.search(r"\bM\." + re.escape(flags[0]) + r"\b", selectors)
                                and all(
                                    repr(part) in selectors and repr(part) in config["metrics"][key][1]
                                    for part in parts
                                )
                            ):
                                paired.add((flags[0], key, parts))
                        if any(t in config["metrics"][key][1] for t in terms) or (
                            "concat(" in config["metrics"][key][1] and label.endswith(suffix + first)
                        ):
                            candidates.add((key, terms))
    if len(paired) == 1 and not candidates:
        status, key, parts = next(iter(paired))
        return f"M.{status} and M.{key} in {list(parts)!r}"
    if len(candidates) != 1:
        return None
    key, terms = next(iter(candidates))
    literals = {n for m in config["metrics"].values() for n in re.findall(r"""['"]([^'"]+)['"]""", m[1])}
    if not all(
        t in literals or any(t.startswith(z) and t[len(z) :] in literals for z in literals) for t in terms
    ):
        return None
    return "M." + key + " in " + repr(list(terms))


def composite_labels(selectors, conditions, metrics):
    """Separate a boolean label prefix from a categorical suffix.

    Require one source column, its explicit boolean, and all suffix choices.
    An ordinal such as 1 or 2 is usable only when the label already names
    that ordinal or an explicit duration matches its start year.
    """
    import ast

    flags = {}
    for k, m in metrics.items():
        if m[0].startswith("是否"):
            if m[0][2:] in flags:
                raise NeedEvidence("重复的身份字段不能唯一解释分类条件。")
            flags[m[0][2:]] = k
    result = dict(conditions)
    for code, selector in selectors.items():
        labels = selector["category"]
        if len(labels) != 2:
            continue
        matches = [(flag, k) for flag, k in flags.items() if labels[1].startswith(flag)]
        if len(matches) != 1:
            continue
        prefix, flag = matches[0]
        tag = labels[1][len(prefix) :].strip()
        if not tag:
            continue
        parts = re.split(r"\s*[（(]", tag, 1)
        if len(parts) == 2:
            years = re.match(r"(?:满)?(\d+)年(?:[-至]|以上)", parts[1])
            if not years:
                continue
            tag = parts[0] + years[1]
        try:
            node = ast.parse(conditions[code], mode="eval").body
        except (SyntaxError, KeyError, TypeError):
            continue
        if not isinstance(node, ast.BoolOp) or not isinstance(node.op, ast.And):
            continue
        eq = [
            x
            for x in node.values
            if isinstance(x, ast.Compare)
            and len(x.ops) == 1
            and isinstance(x.ops[0], ast.Eq)
            and isinstance(x.left, ast.Attribute)
            and isinstance(x.comparators[0], ast.Constant)
            and isinstance(x.comparators[0].value, str)
            and x.left.attr in metrics
            and repr(tag) in metrics[x.left.attr][1]
        ]
        if len(eq) != 1:
            continue
        selector_key = eq[0].left.attr
        others = [x for x in node.values if x != eq[0]]
        existing = [x for x in others if isinstance(x, ast.Attribute) and x.attr in flags.values()]
        if existing and not all(x.attr == flag for x in existing):
            raise NeedEvidence("分类条件与原表字面身份相反。")
        if len(others) - len(existing) != 1:
            continue
        terms = [ast.unparse(x) for x in others if x not in existing]
        result[code] = " and ".join([*terms, "M." + flag, "M." + selector_key + " == " + repr(tag)])
    return result


def check_categories(categories):
    seen = {}
    for code, cond in categories.items():
        import ast

        if not isinstance(cond, str):
            raise NeedEvidence("需要布尔条件。")
        try:
            normalized = ast.dump(ast.parse(cond.strip(), mode="eval"))
        except SyntaxError as e:
            raise NeedEvidence(f"{code} 分类表达式语法错误。") from e
        if normalized in seen:
            raise NeedEvidence(
                f"分类 {seen[normalized]} 与 {code} 条件完全相同，后一档永远不会生效。请逐项对应原表每个维度，新老客户和项目状态需分别匹配，不能把客户改变当作项目年份增加。"
            )
        seen[normalized] = code


def bind_grid(tables, detail, rule, metrics):
    """A channel can have its own dimension choices. Never extrapolate a missing band."""
    aliases = {k: m[0] for k, m in metrics.items()}
    used = []
    if set(rule["columns"]) != set(tables):
        raise NeedEvidence("费率列未覆盖适用的各份原表。")
    if set(rule["categories"]) != set(detail):
        raise NeedEvidence("未逐项判断所有分类。")
    check_categories(rule["categories"])
    rates = []
    for code, group in detail.items():
        table = group["table"]
        spec = tables[table]
        column = rule["columns"][table]
        if type(column) != int or column - 1 not in spec["rates"]:
            raise NeedEvidence("费率列超出原表范围。")
        cond = rule["categories"][code]
        if not isinstance(cond, str) or not cond.strip():
            raise NeedEvidence("费率条件不能为空。")
        expression(cond, aliases)
        steps = []
        for idx, row in group["values"].items():
            raw = row[column - 1]
            value = percentage(raw)
            if value is None:
                if not raw.strip() or (
                    raw not in rule.get("zero_text", [])
                    and not (
                        re.fullmatch(r"(没有|无|不计|不发)(提成|奖金|奖励)", raw)
                        and any(raw in x for x in rule.get("zero_text", []))
                    )
                ):
                    raise NeedEvidence("非数值费率须逐字说明。原文为 " + raw)
                value = "0"
            else:
                if not 0 <= float(value) <= 1:
                    raise NeedEvidence("费率超出有效范围。")
            condition = rule["bands"][table].get(idx)
            if len(group["values"]) == 1 and raw in ("没有提成", "没有奖金", "不计奖"):
                condition = "True"
            if condition is None and len(group["values"]) == 1:
                condition = "True"
            if type(condition) == bool:
                condition = str(condition)
            if not condition:
                raise NeedEvidence("费率区间未绑定。")
            expression(condition, aliases)
            used.append(
                dict(
                    source=spec["source"],
                    row=int(idx) + 1,
                    column=column,
                    raw=raw,
                    value=value,
                    category=cond,
                    band=condition,
                )
            )
            steps.append((condition, value))
        eq = "None"
        for test, v in reversed(steps):
            eq = f"iff({test},{v},{eq})"
        rates.append((cond, eq))
    result = "None"
    for pred, v in reversed(rates):
        result = f"iff({pred},{v},{result})"
    if rule.get("zero_when"):
        result = f"iff({rule['zero_when']},0,{result})"
    expression(result, aliases)
    return result, used


async def price_rows(model, inv, data, j):
    source = data["inputs"]
    material = focused(inv)
    available = grids(inv)
    task = dict(
        **material,
        initial=source,
        grids={
            k: dict(
                source=t["source"],
                header=t["header"],
                categories=[sorted({r[z] for r in t["body"]}) for z in range(min(t["rates"]))],
            )
            for k, t in available.items()
        },
    )
    spec = (
        _RULES
        + """
    只编制逐行的计算基数、各维度判定、等级与分类；暂不取费率也不算奖金。以勾选的答复和补充规则为准。区分同名的不同年龄维度，严格处理负数、边界值、指定优先级和表中例外。不得改变initial中已有代号和取数，若缺失提出问题。标识符精确匹配，遵照输入列编号的实际值（含前导零），若有辅助编码映射使用映射后的真实键。返回 {"metrics":{"新增的指标代号":["中文显示名","表达式","原文位置"]},"base":"后续计算基数代号","tables":["适用的表ID"],"outputs":[{"name":"每个本次完整奖金包中文名","axis":"这个包使用的具体维度，描述所需代号与判断"}],"rounding":{"when":"each或after_sum","digits":2},"evidence":"计算时点依据"}。不要使用未确认的其他奖项、实发规则，不要生成全表汇总。"""
    )

    async def classify():
        return require_answer(await model.request("line_dimensions", spec, task, review=True, maximum=3900))

    config = await j.step("classified", task, classify)
    if set(config["metrics"]) & set(source["metrics"]):
        raise NeedEvidence("分类不能覆盖取数。")
    base = merge(source, dict(metrics=config["metrics"]))
    import copy

    async def check_scope():
        summary = dict(
            **material,
            fields={
                k: v
                for k, v in base["metrics"].items()
                if "q(" not in v[1] or "$project" in v[1] or "$population" in v[1]
            },
        )
        return require_answer(
            await model.request(
                "line_aggregates",
                _RULES
                + """
        只核查逐单指标中的跨单汇总。单行数量不能代替整组数量。原文明确要求分组后再除或按有效行汇总时，请按 q('$population','sum',F.数量别名,match={'主表分组列别名':M.该列指标}) / 除数 替换错误指标。使用fields中 $project 查询的英文原表列名，不能用中文表头。禁止改其他指标。返回 {"metrics":{"原有代号":["中文名","完整的表达式","依据"]},"proof":"按原文逐项核对"}。""",
                summary,
                review=True,
                maximum=1800,
            )
        )

    correction = await j.step("aggregate-check", base, check_scope)
    # A missing dependency may be supplied, but cannot replace a physical source.
    import ast

    raw_columns = {}
    for mid, desc in source["metrics"].items():
        field = re.fullmatch(r"""q\(['"]\$project['"],\s*['"]unique['"],\s*F\.(\w+)\)""", desc[1])
        if field:
            raw_columns[field[1]] = mid
    missing = {
        k
        for d in config["metrics"].values()
        for k in re.findall(r"\bM\.(\w+)", d[1])
        if k not in base["metrics"]
    }
    targets = copy.deepcopy(correction["metrics"])
    for attempt in range(3):
        extra = set(targets) - set(config["metrics"]) - missing
        unknown = missing - set(targets)
        if not extra and not unknown:
            break
        if attempt == 2:
            raise NeedEvidence(f"跨单汇总引用未定义的指标 {sorted(unknown)} 或试图覆盖取数 {sorted(extra)}。")
        # Restrict a failed reviewer to the actual transformation. Replacing the
        # data columns, creating the future payouts or guessing a rate is unsafe.
        feedback = dict(
            **material,
            read_only=source["metrics"],
            editable=config["metrics"],
            missing=sorted(missing),
            unavailable=sorted(extra),
            grouping=data["binding"].get("filters"),
        )

        async def retry(feedback=feedback):
            return require_answer(
                await model.request(
                    "line_grouping",
                    _RULES
                    + """
            上次越界改了 unavailable。现在仅检查分组：若分类依据应先按对象累计数量、再算期间月均数，不能用单行数量。找到直接引用单行数量的分类代号，把该分类每一个相应的数量引用改为 (q('$population','sum',F.数量字段,match={'主表对象字段':M.本行对象代号}) / 原文月数)。保留其他判定、边界及特例。只允许在 editable 或 missing 中选择要替换的代号，不能新增中间变量，不能改 read_only。无需更正则 metrics 给空对象。返回 {"metrics":{"原代号":["原中文名","新完整表达式","证据"]},"proof":"分组范围及依据"}。""",
                    feedback,
                    review=True,
                    maximum=2050,
                )
            )

        correction = await j.step("aggregate-scope-" + str(attempt), feedback, retry)
        targets = copy.deepcopy(correction["metrics"])
    for name, desc in targets.items():
        body = ast.parse(desc[1], mode="eval")
        for q in ast.walk(body):
            if (
                not isinstance(q, ast.Call)
                or ast.unparse(q.func) != "q"
                or ast.literal_eval(q.args[0]) != "$population"
            ):
                continue
            for token in q.keywords:
                if token.arg != "match" or not isinstance(token.value, ast.Dict):
                    continue
                for i, field in enumerate(token.value.keys):
                    key = ast.literal_eval(field)
                    if key in raw_columns:
                        token.value.values[i] = ast.parse("M." + raw_columns[key], mode="eval").body
        desc[1] = ast.unparse(body)
    base = merge(base, dict(metrics=targets))
    if config["base"] not in base["metrics"]:
        raise NeedEvidence("计算基数未绑定。")
    selected = {t: available[t] for t in config["tables"]}
    selectors, detail = regions(selected)
    info = {
        k: dict(header=t["header"], allowed_columns={str(c + 1): t["header"][c] for c in t["rates"]})
        for k, t in selected.items()
    }
    digits = config["rounding"]["digits"]
    if type(digits) != int or not 0 <= digits <= 8 or config["rounding"]["when"] not in ("each", "after_sum"):
        raise NeedEvidence("请核对奖金包的舍入位置和位数。")
    excerpts = []
    for name, lines in material["documents"].items():
        for idx, line in enumerate(lines):
            if re.search("无对应奖励|无对应奖金|不予计奖|没有对应比例", line):
                start = next(
                    (
                        i
                        for i in range(idx - 1, -1, -1)
                        if re.match(r"^(?:段\d+ +)?\d+[.、]\s*.+[？?]$", lines[i])
                    ),
                    max(0, idx - 4),
                )
                excerpts.append(dict(source=name, answer=line, context=lines[start:idx]))
    ids = {f"O{i}": o["name"] for i, o in enumerate(config["outputs"])}
    applicable = {}
    for idx, item in enumerate(excerpts):
        question = dict(outputs=ids, exchange=item)

        async def scope(question=question):
            return require_answer(
                await model.request(
                    "exception_scope",
                    """仅按问题标题锁定用户答复适用的奖项。上下文中用来对比的团队不属于答复对象。返回 {"outputs":["实际被问到的输出编号，如O0"],"proof":"原题指明的对象"}，不要编写算式。""",
                    question,
                    review=True,
                    maximum=600,
                )
            )

        sel = await j.step("exception-scope-" + str(idx), question, scope)
        if not sel.get("outputs") or set(sel["outputs"]) - ids.keys():
            raise NeedEvidence("缺档答复的适用对象需核实。")
        for ident in sel["outputs"]:
            applicable.setdefault(ident, []).append(item)
    out = []
    for n, channel in enumerate(config["outputs"]):
        task = dict(
            **material,
            channel=channel,
            columns=info,
            choices=selectors,
            metrics={
                k: v for k, v in base["metrics"].items() if k in source["metrics"] or k in config["metrics"]
            },
        )
        prompt = (
            _RULES
            + """
        只判断当前 channel 的费率表位置。每个表在allowed_columns中选择对应列号（整数，从1开始）。每个C类别对应一个逻辑条件，按原分类标签写与指标相符的条件，区分不同口径的项目年龄，注意新老客户要同时判断。分档中的毛利等级等相同区间使用同一条件。每个表 bands 的键为 choices 中已给出的行标号，按顺序覆盖全部，不可从1重新编号。没有提成的文字列入zero_text，制度明确的额外零奖金例外（如负数、分类组合没有奖励）列入zero_when。对外部指定类别只使用其指定表。无需抄写任何费率，严禁生成金额。未命中且未给出明确例外会报错。
        返回 {"columns":{"表ID":列号},"categories":{"C编号":"M.代号组成的布尔条件"},"bands":{"表ID":{"行标号":"M.代号构成的区间布尔表达式"}},"zero_text":["对应原文"],"zero_when":"布尔条件，没有例外则写False","proof":"原件依据及每个例外"}。"""
        )
        prompt += " 核对所有确认问题中勾选或已填写的答案。对原表没有费率的跨分类组合，若文件给出无对应奖励的明确答复，必须在zero_when中补上该类别条件。zero_text 必须是逐字照录的原文。原表‘没有提成’等文字列不要加注解。"

        async def bind(task=task, n=n, channel=channel, prompt=prompt):
            rule = None
            for i in range(3):
                if rule and task.get("collision"):
                    subset = {k: v[:2] for k, v in config["metrics"].items()}
                    local = dict(
                        choice_labels={code: x["category"] for code, x in selectors.items()},
                        available=subset,
                        output=channel,
                        error=task["error"],
                    )
                    revised = require_answer(
                        await model.request(
                            "line_axes",
                            """只判断标签，忽略费率和档内条件。每项 choice_labels 是多个条件的交集。一个词组可能含多个维度，例如主体身份和产品类型，分别用各自的英文指标 M.代号 判断，所有部分用 and 连接。即使描述没有显式说明也不得丢失原标签中的身份条件。先识别每个标签字面含义，再编制条件，同一词在各张表的含义一致。只用 ==, in ['文本'], and, or, not 和现有布尔字段，不能发明新的分类或混淆两个日期维度。返回 {"axes":"原表包含的区别维度","categories":{"C编号":"该类别的完整布尔条件"}}，为每一个编号提交。""",
                            local,
                            review=True,
                            maximum=2000,
                        )
                    )
                    rule = dict(rule, categories=revised["categories"])
                else:
                    rule = require_answer(
                        await model.request("line_rate", prompt, task, review=True, maximum=4100)
                    )
                j.capture(f"channel-{n}-{i}", rule)
                try:
                    bound_labels = composite_labels(selectors, rule["categories"], config["metrics"])
                    if bound_labels != rule["categories"]:
                        rule = dict(rule, categories=bound_labels)
                        j.capture(f"composite-{n}-{i}", bound_labels)
                    compiled, evidence = bind_grid(selected, detail, rule, base["metrics"])
                except (KeyError, ValueError, TypeError) as binding_error:
                    reason = str(binding_error)
                    task.update(previous=rule, error=reason[:160], collision="后一档永远不会生效" in reason)
                    continue
                return dict(expression=compiled, source=rule["proof"], cells=evidence)
            raise NeedEvidence("费率表仍有无法对应的实际分类。")

        channel_key = f"channel-{n}"
        context = [copy.deepcopy(task), selected, "unique-axis"]
        bound = await j.step(channel_key, context, bind)
        # Handle an answered, absent combination separately. Do not reinterpret
        # every future failed lookup as zero or flatten the physical matrix.
        excerpts = applicable.get(f"O{n}", [])
        if excerpts:
            local = dict(
                channel=channel["name"],
                evidence=excerpts,
                expressions={
                    k: v[:2] for k, v in config["metrics"].items() if any(c in v[1] for c in ["'", "concat("])
                },
            )

            async def exception(local=local):
                return require_answer(
                    await model.request(
                        "unlisted_combination",
                        """只分析 evidence 中原件例外。每个 evidence 有 answer 和 context。先找到 answer 对应的上一个具体问题，判断是哪个奖金包的例外。不能把别的奖金包也按此处理，不要重复分析负数、资格等已覆盖的条件。只讨论该答复限定的客户、项目组合。用 M.英文代号，== 及 in ['文本1','文本2']。quote 只允许从 evidence.answer 完整逐字复制（含段号）。
                只看用户已在原文回答的缺档情形。此证据是否明确规定当前channel下某组类别得0？如是，请只给出该组判别式，须引用已定义的项目分类和身份字段，完整涵盖对应类别，包括属于同一缺档范围的子类别。使用单引号比较枚举。不得对所有缺失值或其他未明示情形给0。禁止改动费率。若当前输出不涉及此例外，给出字面字符串 False。返回 {"predicate":"限定类别的布尔表达式或False","quote":"逐字复制对应的答复行","proof":"判断该范围的原文依据"}。""",
                        local,
                        review=True,
                        maximum=1300,
                    )
                )

            explicit = exception_enumeration(excerpts, bound, config)
            if explicit and len(excerpts) == 1 and re.search(r"按\s*0\s*[%％]", excerpts[0]["answer"]):
                exc = dict(
                    predicate=explicit,
                    quote=excerpts[0]["answer"],
                    proof="原件明确列出的缺档组合，限已确认的类别维度。",
                )
                j.capture(f"explicit-exception-{n}", exc)
                local["expressions"] = config["metrics"]
            else:
                exc = await j.step(f"exception-{n}", local, exception)
            pred = exc["predicate"]
            if isinstance(pred, str):
                pred = re.sub(
                    r"""('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")|(&&|\|\|)""",
                    lambda q: q[1] if q[1] else (" and " if q[2] == "&&" else " or "),
                    pred,
                )
            if pred not in ("False", False):
                if set(re.findall(r"\bM\.(\w+)", pred)) - local["expressions"].keys():
                    raise NeedEvidence("例外条件引用了未提供的分类信息。")
                if (
                    not isinstance(pred, str)
                    or not re.search(r"\bM\.\w+", pred)
                    or re.search("is_missing|coalesce|None|True +or", pred)
                    or not any(
                        exc.get("quote") in (x["answer"], re.sub(r"^段\d+ +", "", x["answer"]))
                        for x in excerpts
                    )
                    or not exc.get("proof")
                ):
                    raise NeedEvidence("缺档情况需要明确的分类条件和答复依据。")
                bound = dict(
                    bound,
                    expression=f"iff({pred},0,{bound['expression']})",
                    source=bound["source"] + "。" + exc["quote"] + " " + exc["proof"],
                )
        rate = "rate_" + str(n + 1)
        amount = "pay_" + str(n + 1)
        if rate in base["metrics"] or amount in base["metrics"]:
            raise NeedEvidence("费率或奖金代号重复。")
        base["metrics"][rate] = [channel["name"] + "比例", bound["expression"], bound["source"]]
        expr = f"M.{config['base']} * M.{rate}"
        if config["rounding"]["when"] == "each":
            expr = f"round({expr},{digits})"
        base["metrics"][amount] = [channel["name"], expr, config["evidence"]]
        out.append(amount)
    if not out or "line_net" in base["metrics"]:
        raise NeedEvidence("请明确本批所需的奖金包。")
    # Two schema aliases can point at the same column. Keep the referenced
    # aliases and give distinct headings to separate typed interpretations.
    by_title = {}
    refs = {r for m in base["metrics"].values() for r in re.findall(r"\bM\.(\w+)", m[1])}
    primary = data["binding"]["tables"][data["binding"]["primary"]]["fields"]
    for k, m in base["metrics"].items():
        if k in source["metrics"]:
            by_title.setdefault(m[0], []).append(k)
    for keys in by_title.values():
        if len(keys) < 2:
            continue
        fields = [re.search(r"F\.(\w+)", base["metrics"][k][1]) for k in keys]
        if not all(f and f[1] in primary for f in fields) or len({primary[f[1]][0] for f in fields}) != 1:
            continue
        ordered = sorted(keys, key=lambda k: k not in refs)
        for k in ordered[1:]:
            if k not in refs:
                base["metrics"].pop(k)
            else:
                base["metrics"][k][0] += " · " + k
    base["metrics"]["line_net"] = ["本行合计", " + ".join("M." + q for q in out), config["evidence"]]
    return dict(**base, amount="line_net", digits=digits, schedules={})
