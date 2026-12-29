"""Multi-axis rates from physical cells and explicitly attributed operator replies."""

from __future__ import annotations

import ast
import re

from .calculation_author import _RULES, merge
from .calculation_expression import expression, metric_refs, reference
from .calculation_row_rules import CategoryCoverage, executable_inputs, focused, grids, percentage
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
        return f"{reference('M', status)} and {reference('M', key)} in {list(parts)!r}"
    if len(candidates) != 1:
        return None
    key, terms = next(iter(candidates))
    literals = {n for m in config["metrics"].values() for n in re.findall(r"""['"]([^'"]+)['"]""", m[1])}
    if not all(
        t in literals or any(t.startswith(z) and t[len(z) :] in literals for z in literals) for t in terms
    ):
        return None
    return reference("M", key) + " in " + repr(list(terms))


def output_labels(text):
    """Return the closed set of text outputs. A comparison operand is not an output."""
    def choices(node):
        if node is None:
            return set()
        if isinstance(node, str):
            return {node}
        if not isinstance(node, dict):
            return None
        op = node.get("op")
        args = node.get("args", [])
        if op == "if" and len(args) == 3:
            args = args[1:]
        elif op not in ("coalesce", "concat"):
            return None
        result = {""} if op == "concat" else set()
        for arg in args:
            part = choices(arg)
            if part is None or (op == "concat" and not part):
                return None
            if op == "concat":
                if len(part) * len(result) > 128:
                    return None
                result = {a + b for a in result for b in part}
            else:
                result.update(part)
        return result

    return choices(expression(text))


def collapsed_codes(selectors, conditions):
    """Rows sharing a leading label with a duplicate predicate in the same table."""
    duplicates = duplicate_categories(conditions)
    groups = {
        (s.get("table"), s["category"][0]) for code, s in selectors.items()
        if code in duplicates and len(s["category"]) == 2
    }
    return {
        code: (s.get("table"), s["category"][0]) for code, s in selectors.items()
        if len(s["category"]) == 2 and (s.get("table"), s["category"][0]) in groups
    }


def composite_labels(selectors, conditions, metrics):
    """Separate a boolean label prefix from a categorical suffix.

    Require one source column, its explicit boolean, and all suffix choices.
    An ordinal such as 1 or 2 is usable only when the label already names
    that ordinal or an explicit duration matches its start year.
    """
    flags = {}
    for k, m in metrics.items():
        if m[0].startswith("是否"):
            flags.setdefault(m[0][2:], []).append(k)
    result = dict(conditions)
    collapsed = collapsed_codes(selectors, conditions)
    for code, selector in selectors.items():
        labels = selector["category"]
        if len(labels) != 2:
            continue
        matches = [(flag, k) for flag in flags if flag and labels[1].startswith(flag) for k in flags[flag]]
        if len(matches) != 1:
            continue
        prefix, flag = matches[0]
        tag = labels[1][len(prefix) :].strip()
        if not tag:
            continue
        parts = re.split(r"\s*[（(]", tag, maxsplit=1)
        if len(parts) == 2:
            years = re.match(r"(?:满)?(\d+)年(?:[-至]|以上)", parts[1])
            if not years:
                continue
            tag = parts[0] + years[1]
        try:
            node = ast.parse(conditions[code].strip(), mode="eval").body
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
            and isinstance(x.left.value, ast.Name) and x.left.value.id == "M"
            and isinstance(x.comparators[0], ast.Constant)
            and x.left.attr in metrics
            and isinstance(x.comparators[0].value, str)
            and (x.comparators[0].value in (tag, prefix + tag) or (
                code in collapsed
                and {tag, x.comparators[0].value} <= (output_labels(metrics[x.left.attr][1]) or set())
            ))
        ]
        if len(eq) != 1:
            continue
        selector_key = eq[0].left.attr
        values = output_labels(metrics[selector_key][1])
        full = prefix + tag
        # Unknown domains and mixed representations cannot justify an automatic edit.
        if values is None or (tag in values) == (full in values):
            continue
        others = [x for x in node.values if x != eq[0]]
        existing = [x for x in others if isinstance(x, ast.Attribute) and any(x.attr in keys for keys in flags.values())]
        if existing and not all(x.attr == flag for x in existing):
            raise NeedEvidence("分类条件与原表字面身份相反。")
        if len(others) - len(existing) != 1:
            continue
        literal = eq[0].comparators[0].value
        if full in values and literal == full:
            continue
        if tag in values and existing and literal == tag:
            continue
        # Preserve grouping and the other predicates, including OR expressions.
        eq[0].comparators[0].value = full if full in values else tag
        if tag in values and not existing:
            node.values.insert(node.values.index(eq[0]), ast.parse(reference("M", flag), mode="eval").body)
        result[code] = ast.unparse(node)
    return result


def duplicate_categories(categories):
    seen, conflicts = {}, set()
    for code, cond in categories.items():
        if not isinstance(cond, str):
            raise NeedEvidence("需要布尔条件。")
        try:
            normalized = ast.dump(ast.parse(cond.strip(), mode="eval"))
        except SyntaxError as e:
            raise NeedEvidence(f"{code} 分类表达式语法错误。") from e
        if normalized in seen:
            conflicts.update((code, seen[normalized]))
        seen[normalized] = code
    return conflicts


def check_categories(categories):
    conflicts = duplicate_categories(categories)
    if conflicts:
        raise NeedEvidence(
            f"分类 {'、'.join(sorted(conflicts))} 存在完全相同的条件，后一档永远不会生效。请逐项对应原表各维度。"
        )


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


def confirmed_percentages(inv):
    """Index literal percentages by occurrence, never by a number in a model objection."""
    from decimal import Decimal
    rates = {}
    text = inv.get("scope", {}).get("answer", "")
    for line in text.splitlines():
        reply = re.fullmatch(r"「[^」]+」问题 ([a-f0-9]{12}) 经办人答复：(.+)", line)
        if not reply:
            continue
        for m in re.finditer(r"(?<![0-9.%％+\-−负])\d+(?:\.\d+)?\s*[%％]", reply[2]):
            if reply[2][:m.start()].rstrip().endswith(("+","-","−","负")):
                continue
            number = percentage(m[0])
            if number and Decimal(number) <= 1:
                rates[f"U{len(rates)+1}"] = dict(
                    answer=reply[1], literal=m[0], value=number, offset=m.start(),
                    context=reply[2][max(0, m.start()-52):m.start()]+"【"+m[0]+"】"+reply[2][m.end():m.end()+12])
    return rates


def uncovered_slots(coverage, bound, selectors):
    """Group only unresolved rows by actual channel axes and existing band truth values."""
    from decimal import localcontext
    program, rows = coverage.population
    rule = bound["rule"]
    axes = sorted({k for test in rule["categories"].values() for k in metric_refs(test)})
    if not axes:
        return {}, {}
    bands = {}
    for choice in selectors.values():
        for row, label in choice["bands"].items():
            test = rule["bands"][choice["table"]].get(row)
            if label and test and test not in ("True", "False", True):
                bands.setdefault(test, label)
    tests = {k:expression(k) for k in bands}
    old = expression(bound["expression"])
    groups = {}
    with localcontext() as arithmetic:
        arithmetic.prec = 40
        for source, ctx in rows:
            if program.eval(old, ctx) is not None:
                continue
            values = {k:ctx.metrics[k] for k in axes}
            # Raw amounts, dates and row ids must not become generated selectors.
            if not all(type(v) is bool or (type(v) is str and v.strip()) for v in values.values()):
                return {}, {}
            results = {k:program.eval(test, ctx) for k, test in tests.items()}
            if any(type(v) is not bool for v in results.values()):
                raise NeedEvidence(f"{source} 原表分档无法判断，未采用补充费率。")
            key = tuple(values.values()), tuple(results.values())
            if key not in groups:
                parts = [f"{reference('M',k)} == {v!r}" for k,v in values.items()]
                parts += [f"({k})" if hit else f"not ({k})" for k,hit in results.items()]
                groups[key] = dict(values=values, bands=[bands[k] for k,v in results.items() if v],
                                   predicate=" and ".join(parts), count=0, example=source)
            groups[key]["count"] += 1
    slots = {f"X{i}":group for i, group in enumerate(groups.values(),1)}
    return slots, {k:coverage.draft["metrics"][k][:2] for k in axes}


async def supplemental_rates(model, j, n, coverage, bound, packet, selectors, axes, gaps, rates, identify):
    from .calculation_contracts import validate
    from .calculation_run import fingerprint
    slots, fields = uncovered_slots(coverage, bound, selectors)
    if not slots or sum(s["count"] for s in slots.values()) != gaps["missing"]:
        return None
    evidence = dict(output=packet["output"], required_axes=axes, labels=packet["labels"], fields=fields,
                    slots=slots, rates=rates, scope=coverage.inv["scope"], original=packet["original"])
    card = getattr(model,"rate_retry",None)
    if card and not j.has(f"confirmed-rates-{n}-checkpoint"):
        if (not model.checking_rates() or await identify(_identify=True) != card["subject"]
                or j.read(f"rate-coverage-{n}") != gaps):
            model.dialogue.pending()
            raise NeedEvidence("未还原同一条缺档问题，未发起复查。")
        evidence["objection"] = card["problem"]
        j.put(f"reopen-rates-{n}",dict(issue=card["issue_id"],context=fingerprint(evidence)))
        (j.root/"interaction.json").replace(j.root/("archived-"+card["issue_id"]+".json"))
        model.rate_retry=None
    elif j.has(f"reopen-rates-{n}"):
        previous = j.read(f"reopen-rates-{n}")
        evidence["objection"] = j.read("archived-"+previous["issue"])["problem"]
        if previous["context"] != fingerprint(evidence):
            evidence.pop("objection")

    async def assign():
        return require_answer(await model.request(
            "supplemental_rates",
            """只核对 output 未被原费率表覆盖的实际组合 slots。经办人答复在 scope.answer，rates 每个编号对应答复里的一个百分比，【】标出具体位置。objection 是旧模型疑问，不是补充规则。
            先核对本输出、项目维度、类别及分档，再对每个 X 编号选择恰好一项适用的 U 编号。按原文次序和档位对应，同值也须选择正确的出处。明确全档一致可重复引用。禁止套用其他团队或把区间界限当作费率。原表未列的新类别由程序编号，无须用户提供编号。
            返回 {"assignments":{"X1":{"rate_id":"U1","why":"答复中的适用范围、团队与档位依据"}},"proof":"总体依据"}。若全属原表分类比较错误，没有补充费率适用，返回 {"assignments":{},"classification_only":true,"proof":"原因"}。缺少有效答复或仍有冲突才问用户具体业务口径，举出一行。不要猜费率。""",
            evidence, review=True, think=True, maximum=7200))

    reply = await j.step(f"confirmed-rates-{n}",evidence,assign)
    validate("supplemental_rates",reply,evidence)
    if not reply["assignments"]:
        return None
    fallback = "None"
    audit = []
    for key, slot in slots.items():
        pick = reply["assignments"][key]
        item = rates[pick["rate_id"]]
        fallback = f"iff({slot['predicate']},{item['value']},{fallback})"
        audit.append(f"{key} 答复{item['answer']}第{item['offset']+1}字符 {item['literal']} {pick['why']}")
    expr = f"coalesce({bound['expression']},{fallback})"
    program, rows = coverage.population
    old, new = expression(bound["expression"]), expression(expr)
    from decimal import Decimal, localcontext
    checks = {key:expression(slot["predicate"]) for key,slot in slots.items()}
    filled = 0
    with localcontext() as arithmetic:
        arithmetic.prec = 40
        for source,ctx in rows:
            before, after = program.eval(old,ctx), program.eval(new,ctx)
            if before is not None:
                if before != after:
                    raise NeedEvidence(f"{source} 已有费率发生变化，未采用补充费率。")
                continue
            hits = [k for k,test in checks.items() if program.eval(test,ctx) is True]
            if len(hits)!=1 or after!=Decimal(rates[reply["assignments"][hits[0]]["rate_id"]]["value"]):
                raise NeedEvidence(f"{source} 没有唯一对应的补充费率。")
            filled += 1
    j.capture(f"confirmed-rates-check-{n}",dict(rows=len(rows),filled=filled,unchanged=len(rows)-filled,
                                              evidence=evidence,decision=reply))
    return dict(bound,expression=expr,source="。".join([bound["source"],reply["proof"],*audit]))


async def select_physical_rate(model, j, n, prompt, task):
    """Tell the author and any delegated investigator which sources will be bound later."""
    from .calculation_run import fingerprint

    sources = confirmed_percentages(task)
    options = dict(review=True, maximum=4100)
    if not sources:
        return require_answer(await model.request("line_rate",prompt,task,**options))
    previous = getattr(model,"rate_retry",None)
    tag = f"reopen-grid-{n}"
    if previous:
        original = await model.request("line_rate",prompt,task,_identify=True,**options)
        if (not model.checking_rates() or original != previous["subject"] or j.has(tag)):
            model.dialogue.pending()
            raise NeedEvidence("不是原始选表请求，旧疑问已保留。")
        j.put(tag,dict(issue=previous["issue_id"],context=fingerprint(task)))
        (j.root/"interaction.json").replace(j.root/("archived-"+previous["issue_id"]+".json"))
        model.rate_retry=None
    evidence = dict(
        entries=sources,
        process="当前只编制原表已有分类。计算器随后对未命中组合按本输出维度、原档位与经办人明确答复单独取率并核对每行。"
                "不需要另一张费率表、外部匹配或用户提供内部编号。不能将专用类别并入普通档或作免奖处理。"
    )
    if j.has(tag):
        record = j.read(tag)
        if record["context"]==fingerprint(task):
            evidence["previous_question"] = j.read("archived-"+record["issue"])["problem"]
    return require_answer(await model.request(
        "line_rate",prompt+" rate_sources.process 说明本步与下一步的职责。"
        "仅对经办人已明确给出比例且原表没有的组合，留给下一步按答复匹配，保留其分类与分档指标。"
        "previous_question 是待核对的旧疑问，不是使用者答复。仍缺业务依据或有冲突要举例提出。",
        dict(task,rate_sources=evidence),**options))


async def repair_categories(model, j, n, channel, selectors, tables, detail, metrics,
                            coverage, bound, exception, gaps, axes=()):
    """One narrow review. Never let a repair invent rates, exemptions or missing inputs."""
    rule = bound["rule"]
    original = rule["categories"]
    skip = rule.get("zero_when") or "False"
    if exception not in (None, False, "False"):
        skip = f"({skip}) or ({exception})"
    matched = coverage.matches(original, skip)
    first = gaps["examples"][0]
    explanation = (
        f"「{channel['name']}」有 {gaps['missing']} 行未匹配到费率。"
        f"例如 {first['source']}，实际分类 {first['values']}。"
    )
    if matched.get(first["source"]):
        raise NeedEvidence(explanation + "已有分类，请核实该档的区间和边界，未将空值计为零。")
    packet = dict(
        output=channel, original=original, examples=gaps["examples"],
        labels={k: v["category"] for k, v in selectors.items()},
        available={k: v[:2] for k, v in metrics.items()
                   if k != "line_net" and not re.fullmatch(r"(?:rate|pay)_\d+", k)},
    )

    async def original_request(**options):
        return await model.request(
            "line_axes",
            """只复核未匹配的分类。按 labels 原始类别和 available 的实际输出，核实具体哪一项比较错了。
            只改比较条件，区分完整标签和分项标签。不得改取数、费率、分档和免奖规则，不得按行号或金额猜测。
            返回 {"categories":{"需改的类别编号":"包含 M.代号 的布尔条件"},"proof":"对应原表标签和实际输出"}。
            找不到有依据的修正时返回 {"question":"需核实的表和具体矛盾"}。""",
            packet, review=True, maximum=1600, **options,
        )

    async def repair():
        return require_answer(await original_request())

    rates = confirmed_percentages(coverage.inv)
    if rates and not j.has(f"category-repair-{n}"):
        supplemented = await supplemental_rates(
            model,j,n,coverage,bound,packet,selectors,axes,gaps,rates,original_request)
        if supplemented:
            return supplemented

    try:
        result = await j.step(f"category-repair-{n}", packet, repair)
        edits = result["categories"]
        if not isinstance(edits, dict) or not edits or edits.keys() - original.keys() or not result.get("proof"):
            raise NeedEvidence("分类修订缺少依据或越界。")
        # Only comparisons over identified axes. A catch-all is never a valid repair.
        for code, text in edits.items():
            check_repair_expression(text, packet["available"], selectors, code)
        proposed = {**original, **edits}
        chosen = coverage.choose(original, proposed, skip,
                                 lambda r: j.capture(f"category-repair-check-{n}", r))
        revised = dict(rule, categories=chosen)
        expr, cells = bind_grid(tables, detail, revised, metrics)
        if exception not in (None, False, "False"):
            expr = f"iff({exception},0,{expr})"
        after = coverage.gaps(expr, chosen)
        j.capture(f"rate-coverage-recheck-{n}", after)
        if after["missing"]:
            raise NeedEvidence("复核后仍有空档，保留原条件。")
        return dict(expression=expr, source=bound["source"] + "。" + result["proof"],
                    cells=cells, rule=revised)
    except (ValueError, TypeError, KeyError) as exc:
        raise NeedEvidence(explanation + str(exc)[:240]) from exc


def check_repair_expression(text, available, selectors, code):
    """Limit fixes to positive, grounded tests, never a fallback or row-specific rule."""
    if not isinstance(text, str):
        raise NeedEvidence("需要原表分类条件。")
    labels = selectors[code]["category"]
    parts = set()

    def grounded(word):
        if not isinstance(word, str) or not word or not any(word in label for label in labels):
            return False
        parts.add(word)
        return True

    def metric(node):
        return isinstance(node, dict) and set(node) == {"ref"} and node["ref"] in available

    def valid(node):
        if metric(node):
            name = available[node["ref"]][0]
            return name.startswith("是否") and grounded(name[2:])
        if not isinstance(node, dict):
            return False
        op, args = node.get("op"), node.get("args", [])
        if op == "and":
            return len(args) > 1 and all(map(valid, args))
        if op not in ("eq", "in") or len(args) < 2 or not metric(args[0]):
            return False
        return all(map(grounded, args[1:]))

    if not valid(expression(text)):
        raise NeedEvidence("新条件不能由原表的分类和已绑定指标证明，未采用。")
    for index, label in enumerate(labels):
        if any(other["category"][index:index + 1] != [label] for other in selectors.values()):
            remainder = label
            for part in sorted(parts, key=lambda s: (-len(s), s)):
                remainder = remainder.replace(part, "")
            if remainder.strip():
                raise NeedEvidence(f"修订遗漏了原表分类「{label}」中的区分条件，未采用。")


def syntax_location(exc):
    """Show the expression being parsed, never the server path or Python source."""
    trace=exc.__traceback__
    route=[]
    while trace:
        name=trace.tb_frame.f_code.co_name
        if name not in ("parse","compile","<module>"):
            route.append(name)
        trace=trace.tb_next
    page=exc.lineno or 1
    pos=max(0,(exc.offset or 1)-1)
    text=(exc.text or "") if exc.filename in ("<unknown>","<string>") else ""
    fragment=re.sub(r"[\x00-\x1f<>]", " ", text[max(0,pos-45):pos+46]).strip()
    return (f"公式解析在第 {page} 行第 {pos+1} 个字符附近停止。"
            + (f"附近的写法为「{fragment}」。" if fragment else "")
            + f"检查位置 {' → '.join(route[-4:])}，{exc.msg[:100]}。")


async def diagnose_formulas(j):
    """Replay the saved formula stage without an agent, an MCP client or a writable journal."""
    from .calculation_run import fingerprint
    from .calculation_director import evidence_index

    def saved(k):
        if not j.has(k) or not j.has(k+"-checkpoint"):
            raise NeedEvidence(f"没有可核实的 {k} 记录。")
        value=j.read(k)
        meta=j.read(k+"-checkpoint")
        if meta.get("output")!=fingerprint(value) or meta.get("contract")!=j.contract(k):
            raise NeedEvidence(f"{k} 版本已变化，未采用。")
        return value

    class OnlySaved:
        async def step(self,name,context,func):
            if name not in ("classified","semantic-checks","aggregate-check") and not name.startswith("aggregate-scope-"):
                raise NeedEvidence("分组已通过，后续步骤未执行。")
            return j.checked(name,context)
        async def request(self,*args,**kwargs):
            raise NeedEvidence("已到需要模型复核的位置，本次没有发起请求。")
        def capture(self,*args):
            pass

    inv=j.checked("inventory",j.read("originals"))
    refs=evidence_index(inv)
    data=saved("line_sources")
    output=["只读诊断，未运行模型，未写入核算结果。"]
    for key in ("line_sources","classified","aggregate-check","aggregate-scope-0",
                "aggregate-scope-1","aggregate-scope-2"):
        if not j.has(key):
            continue
        reply=saved(key)
        metrics=(reply["inputs"] if key=="line_sources" else reply)["metrics"]
        output.append(f"{key} 有 {len(metrics)} 项。")
        for name,(_,expr,*_) in metrics.items():
            try:
                ast.parse(expr.strip(),mode="eval")
            except SyntaxError as err:
                output.append(f"异常指标 {name}。"+syntax_location(err))
    checked=[]
    for path in j.root.glob("form-evidence-*-verified.json"):
        proof=j.read(path.stem)
        ref=proof["resolution"]["ref"]
        if (ref in refs and refs[ref]["source"]==proof["source"] and
                refs[ref]["text"]==proof["exchange"][ref]):
            checked.append(proof["stage"]+" "+ref)
    if checked:
        output.append("已验证的原件答复编号为 "+"、".join(sorted(checked))+"。")
    replay=OnlySaved()
    replay.memory=saved("mission")
    try:
        resolved = executable_inputs(data)
        for mid, (_, expr, *_) in resolved["metrics"].items():
            value = expression(expr)
            if expr != data["inputs"]["metrics"][mid][1]:
                output.append(f"已核实指标 {mid} 的原列 {value['query']['value']['field']}，"
                              f"仅在执行副本中转换为「{expr}」。")
        output.append("取数表达式全部通过解析。")
        await price_rows(replay,inv,data,replay,files=[])
    except SyntaxError as err:
        output.append("已重现原算式处理异常。"+syntax_location(err))
    except (ValueError,TypeError,IndexError,KeyError,AttributeError) as err:
        output.append(f"复现止于 {type(err).__name__}。"+(str(err)[:180] if isinstance(err,NeedEvidence) else ""))
    return "\n".join(output)


def rounding_effect(config, draft, rows):
    """Replay both timings on the same unrounded bases and selected output rates."""
    from decimal import Decimal, ROUND_HALF_UP, localcontext
    metrics=draft["metrics"]
    unit=Decimal(1).scaleb(-config["rounding"]["digits"])
    fields=[(item["name"],metrics[f"rate_{i}"][0],metrics[f"pay_{i}"][0])
            for i,item in enumerate(config["outputs"],1)]
    def quantize(amount):
        return amount.quantize(unit,rounding=ROUND_HALF_UP)
    with localcontext() as context:
        context.prec=40
        raw=[Decimal(0)]*len(fields)
        each=raw.copy()
        example=None
        for row in rows:
            record=row["metrics"]
            value=Decimal(str(record[metrics[config["base"]][0]]))
            for index,(name,rate,pay) in enumerate(fields):
                amount=value*Decimal(str(record[rate]))
                rounded=quantize(amount)
                expected=rounded if config["rounding"]["when"]=="each" else amount
                if Decimal(str(record[pay]))!=expected:
                    raise NeedEvidence(f"{row['source']} 的「{name}」与所选舍入顺序不一致，请核对公式。")
                raw[index]+=amount
                each[index]+=rounded
                if not example and rounded!=amount:
                    example=f"{row['source']} 的「{name}」原值 {amount:.8f} 元，到指定精度为 {rounded} 元。"
        after=list(map(quantize,raw))
        return dict(each=str(sum(each)),after_sum=str(quantize(sum(raw))),example=example,
                    changed=each!=after or sum(each)!=quantize(sum(raw)),
                    outputs=[dict(name=name,each=str(a),after_sum=str(b))
                             for (name,_,_),a,b in zip(fields,each,after)])


def verify_rounding(model,j,inv,draft,rows):
    """A model choice cannot resolve a material but unspecified difference in timing."""
    from .calculation_director import evidence_index
    config=j.read("classified")
    result=rounding_effect(config,draft,rows)
    j.capture("rounding-impact",result)
    if not result["changed"]:
        return
    sources=evidence_index(inv)
    choices=[]
    for k,record in sources.items():
        for line in record["text"].splitlines():
            if "☐" in line or "？" in line or "?" in line:
                continue
            for clause in re.split(r"[。；;]",line):
                each=re.search(r"(?:逐|每|各单|单)(?:行|笔|单|条).{0,34}?(?:到分|四舍五入|保留两位|保留2位|保留两位小数|舍入到)",clause)
                after=re.search(r"(?:汇总|合计|合并)(?:后|再|完成后).{0,10}?(?:到分|四舍五入|保留两位|保留2位|舍入到)",clause)
                if after or each:
                    choices.append((k,"after_sum" if after else "each"))
    answers=[mode for k,mode in choices if sources[k]["source"]=="scope" and sources[k]["row"]=="answer"]
    modes=set(answers or [mode for k,mode in choices])
    if modes=={config["rounding"]["when"]}:
        return
    problem=(f"同一批 {len(rows)} 行，逐行各项先四舍五入再汇总为 {result['each']} 元，"
             f"保留原值汇总后再四舍五入为 {result['after_sum']} 元。"
             f"例如{result['example']} 现有材料没有明确支持本次选用的顺序，请说明哪一步保留几位小数。")
    model.dialogue.ask("奖金舍入时点",problem,subject=[result,choices,config["rounding"]])


async def price_rows(model, inv, data, j, *, files):
    from .calculation_director import field_examples
    from .calculation_semantics import Mismatch, checked_formulas, direct_fields, enforce_axes, obligations

    source = executable_inputs(data)
    material = focused(inv)
    material["source_types"] = field_examples(inv, data["binding"])
    available = grids(inv)
    task = dict(
        **material,
        initial=data["inputs"],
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
        _RULES + """
    source_types 给出原始列、类型和原值。Excel比例及带百分号的比例按小数存储，比较界限与其同单位。不要缩放普通金额、数量或裸数。
    若分档取决于跨行合计或均值，直接使用 q('$population','sum',F.字段,match={'分组字段':M.分组指标}) 除以原文除数。
    每个输出在 axis 中明确唯一适用的指标代号及关联来源。"""
        + """
    只编制逐行的计算基数、各维度判定、等级与分类；暂不取费率也不算奖金。以勾选的答复和补充规则为准。区分同名的不同年龄维度，严格处理负数、边界值、指定优先级和表中例外。不得改变initial中已有代号和取数，若缺失提出问题。标识符精确匹配，遵照输入列编号的实际值（含前导零），若有辅助编码映射使用映射后的真实键。返回 {"metrics":{"新增的指标代号":["中文显示名","表达式","原文位置"]},"base":"后续计算基数代号","tables":["适用的表ID"],"outputs":[{"name":"每个本次完整奖金包中文名","axis":"这个包使用的具体维度，描述所需代号与判断"}],"rounding":{"when":"each或after_sum","digits":2},"evidence":"计算时点依据"}。不要使用未确认的其他奖项、实发规则，不要生成全表汇总。"""
    )

    async def classify():
        return require_answer(await model.request("line_dimensions", spec, dict(task, initial=source),
                                                  review=True, maximum=3900))

    config = await j.step("classified", task, classify)
    from .calculation_contracts import InvalidReply, validate

    # A restored checkpoint must satisfy today's actual candidates before any
    # subsequent request. Direct callers may also supply a custom model.
    try:
        validate("line_dimensions", config, task)
    except InvalidReply as exc:
        raise NeedEvidence(f"费率表及分类未通过核验。{exc}") from exc
    if set(config["metrics"]) & set(source["metrics"]):
        raise NeedEvidence("分类不能覆盖取数。")
    tests = await obligations(model, j, inv, dict(data, inputs=source), config)
    base = merge(source, dict(metrics=config["metrics"]))
    import copy

    async def check_scope():
        summary = dict(
            **material,
            commitments=tests["groups"],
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
        只核查逐单指标中的跨单汇总。单行数量不能代替整组数量。原文明确要求分组后再除或按有效行汇总时，请按 q('$population','sum',F.数量别名,match={'主表分组列别名':M.该列指标}) / 除数 替换错误指标。使用fields中 $project 查询的英文原表列名，不能用中文表头。禁止改其他指标。只返回需要实质修改的项目，无需修改时 metrics 必须为空对象。返回 {"metrics":{"原有代号":["中文名","完整的表达式","依据"]},"proof":"按原文逐项核对"}。""",
                summary,
                review=True,
                maximum=1800,
            )
        )

    # Keep the checkpoint tied to the original source contract. Only the execution
    # copy and new model calls use the lossless quoted spelling of old field names.
    original = base if source is data["inputs"] else merge(data["inputs"], dict(metrics=config["metrics"]))
    correction = await j.step("aggregate-check", [original, tests["groups"]], check_scope)
    # A missing dependency may be supplied, but cannot replace a physical source.
    direct = direct_fields(source["metrics"])
    raw_columns = {column: mid for mid, column in direct.items()}
    missing = {
        k
        for d in config["metrics"].values()
        for k in metric_refs(d[1])
        if k not in base["metrics"]
    }
    targets = copy.deepcopy(correction["metrics"])
    for attempt in range(3):
        extra = set(targets) - set(config["metrics"]) - missing
        unknown = missing - set(targets)
        unchanged = [
            k for k in targets if k in config["metrics"]
            and ast.dump(ast.parse(targets[k][1].strip(), mode="eval")) == ast.dump(ast.parse(config["metrics"][k][1].strip(), mode="eval"))
            and not any(g["metric"] == k for g in tests["groups"])
        ]
        if not extra and not unknown and not unchanged:
            break
        if attempt == 2:
            if unchanged:
                raise NeedEvidence(f"汇总检查交回了未修改的公式 {unchanged}，不能将原公式当成修订。")
            raise NeedEvidence(f"跨单汇总引用未定义的指标 {sorted(unknown)} 或试图覆盖取数 {sorted(extra)}。")
        # Restrict a failed reviewer to the actual transformation. Replacing the
        # data columns, creating the future payouts or guessing a rate is unsafe.
        feedback = dict(
            **material,
            read_only=source["metrics"],
            editable=config["metrics"],
            missing=sorted(missing),
            unavailable=sorted(extra),
            unchanged=unchanged,
            previous_check=correction.get("proof"),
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
        body = ast.parse(desc[1].strip(), mode="eval")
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
                        token.value.values[i] = ast.parse(reference("M", raw_columns[key]), mode="eval").body
        desc[1] = ast.unparse(body)
    base = merge(base, dict(metrics=targets))
    base = await checked_formulas(model, j, inv, base, tests, source["metrics"], "classify")
    if config["base"] not in base["metrics"]:
        raise NeedEvidence("计算基数未绑定。")
    if files:
        from .calculation_row_rules import reconcile_unique_inputs
        base, proofs = reconcile_unique_inputs(files, inv, data["binding"], base)
        if proofs:
            j.capture("lookup-proofs", proofs)
    coverage = CategoryCoverage(files, inv, data["binding"], base, config["base"])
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
        required_axes = [x for x in tests["axes"] if x["output"] == f"pay_{n+1}"]
        task = dict(
            **material,
            channel=channel,
            required_axes=required_axes,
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

        prompt += " required_axes 的 use 是本输出须依赖的字段，avoid 在任何分支都不能引用，包括通过其他指标间接引用。"

        from .calculation_inquiry import answer_context
        answers = answer_context(getattr(model, "documents", {}), applicable.get(f"O{n}", []))
        if answers:
            task["answer_context"] = answers
            prompt += (" answer_context 给出本输出原题、原答复和同一份表的作答说明。逐字核对有效的作答方式。"
                       "若说明允许直接写明选择，已写明的单一文字答复与有效勾选具有同等效力。空白占位不能推翻已填写的答复。"
                       "只按原题范围处理，证据冲突、未选备选或没有明确答复仍应提问。请在 proof 中写明依据。")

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
                    rule = await select_physical_rate(model,j,n,prompt,task)
                j.capture(f"channel-{n}-{i}", rule)
                try:
                    bound_labels = composite_labels(selectors, rule["categories"], task["metrics"])
                    if bound_labels != rule["categories"]:
                        bound_labels = coverage.choose(
                            rule["categories"], bound_labels, rule.get("zero_when"),
                            lambda report: j.capture(f"category-check-{n}-{i}", report),
                            collapsed=collapsed_codes(selectors, rule["categories"]),
                        )
                        rule = dict(rule, categories=bound_labels)
                        j.capture(f"composite-{n}-{i}", bound_labels)
                    compiled, evidence = bind_grid(selected, detail, rule, base["metrics"])
                except (KeyError, ValueError, TypeError) as binding_error:
                    reason = str(binding_error)
                    task.update(previous=rule, error=reason[:280], collision=(
                        "后一档永远不会生效" in reason or "只复核分类维度" in reason
                    ))
                    continue
                return dict(expression=compiled, source=rule["proof"], cells=evidence, rule=rule)
            raise Mismatch([dict(problem=f"「{channel['name']}」费率分类无法对应。{task['error']}")],
                           {"output": channel, "categories": rule["categories"]},
                           owners=("rates", "classify", "inputs"))

        channel_key = f"channel-{n}"
        context = [copy.deepcopy(task), selected, data["binding"], "checked-labels-v1"]
        bound = await j.step(channel_key, context, bind)
        # Handle an answered, absent combination separately. Do not reinterpret
        # every future failed lookup as zero or flatten the physical matrix.
        pred = None
        excerpts = applicable.get(f"O{n}", [])
        if excerpts:
            local = dict(
                channel=channel["name"],
                evidence=excerpts,
                answer_context=answers,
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
        gaps = coverage.gaps(bound["expression"], bound["rule"]["categories"])
        if getattr(model,"rate_retry",None):
            if not j.has(f"rate-coverage-{n}") or j.read(f"rate-coverage-{n}") != gaps:
                model.dialogue.pending()
        else:
            j.capture(f"rate-coverage-{n}", gaps)
        if gaps["missing"]:
            bound = await repair_categories(
                model, j, n, channel, selectors, selected, detail, base["metrics"],
                coverage, bound, pred, gaps, required_axes,
            )
        try:
            enforce_axes(bound["expression"], required_axes, base["metrics"])
        except InvalidReply as error:
            raise Mismatch([dict(problem=str(error))], {"output": channel}) from error
        rate = "rate_" + str(n + 1)
        amount = "pay_" + str(n + 1)
        if rate in base["metrics"] or amount in base["metrics"]:
            raise NeedEvidence("费率或奖金代号重复。")
        base["metrics"][rate] = [channel["name"] + "比例", bound["expression"], bound["source"]]
        expr = f"{reference('M', config['base'])} * M.{rate}"
        if config["rounding"]["when"] == "each":
            expr = f"round({expr},{digits})"
        base["metrics"][amount] = [channel["name"], expr, config["evidence"]]
        out.append(amount)
    if not out or "line_net" in base["metrics"]:
        raise NeedEvidence("请明确本批所需的奖金包。")
    # Two schema aliases can point at the same column. Keep the referenced
    # aliases and give distinct headings to separate typed interpretations.
    by_title = {}
    refs = {r for m in base["metrics"].values() for r in metric_refs(m[1])}
    refs.add(config["base"])
    primary = data["binding"]["tables"][data["binding"]["primary"]]["fields"]
    for k, m in base["metrics"].items():
        if k in source["metrics"]:
            by_title.setdefault(m[0], []).append(k)
    for keys in by_title.values():
        if len(keys) < 2:
            continue
        fields = [direct.get(k) for k in keys]
        if not all(f in primary for f in fields) or len({primary[f][0] for f in fields}) != 1:
            continue
        ordered = sorted(keys, key=lambda k: k not in refs)
        for k in ordered[1:]:
            if k not in refs:
                base["metrics"].pop(k)
            else:
                base["metrics"][k][0] += " · " + k
    base["metrics"]["line_net"] = ["本行合计", " + ".join("M." + q for q in out), config["evidence"]]
    return dict(**base, amount="line_net", digits=digits, schedules={})
