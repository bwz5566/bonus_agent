"""Check row vs group scope and reconcile schemas before compiling calculations."""

import ast
import copy
import re

from .calculation_author import _LOOKUPS, _RULES, merge
from .calculation_expression import reference, reference_name
from .calculation_obligations import source_lines
from .calculation_planner import selected_schema
from .calculation_run import NeedEvidence, TrialFailure, require_answer


def differing_columns(parts):
    keys = set().union(*(s["fields"] for s in parts))
    return sorted(k for k in keys if len({part["fields"].get(k, [0, None])[1] for part in parts}) > 1)


def exclusion_fields(inv, spec):
    """Only intersect explicit, same-line header/value clauses with physical headers."""
    quote = r'[「“【"]([^「」“”【】"\n]{1,50})[」”】"]'
    pattern = re.compile(
        quote
        + r"\s*列\s*(?:值为|等于|为|=)\s*"
        + quote
        + r"\s*的?(?:记录|行|数据)?\s*(?:不参与|排除|剔除|不计入)"
    )
    evidence = {}
    for line in source_lines(inv):
        for field, value in pattern.findall(line):
            evidence.setdefault(value, {}).setdefault(field, []).append(line)
    result = []
    for val, labels in evidence.items():
        candidates = []
        for part in spec["parts"]:
            src = inv["sheets"][part["source"]]
            match = [(n, t) for n, t, *_ in src.get("columns", []) if t in labels]
            if len(match) != 1:
                break
            candidates.append(match[0])
        else:
            result.append(dict(value=val, columns=candidates, proof=labels))
    return result


async def harmonize(model, inv, b, save):
    b = copy.deepcopy(b)
    for name, spec in b["tables"].items():
        parts = spec.get("parts")
        if not parts:
            continue
        named = exclusion_fields(inv, spec)
        if named:
            save("physical-exclusions", named)
            if len(named) != 1:
                raise NeedEvidence("原表中有多个筛选标记，请逐项绑定。")
            cols = named[0]["columns"]
            aliases = [
                next((k for k, (pos, kind) in part["fields"].items() if pos == n), None)
                for part, (n, label) in zip(parts, cols)
            ]
            target = aliases[0] or "filter_marker"
            for part, (n, label), old in zip(parts, cols, aliases):
                if target in part["fields"] and target != old:
                    raise NeedEvidence("同一列名已绑定到另一个字段，拒绝覆盖。")
                if old:
                    part["fields"].pop(old)
                part["fields"][target] = [n, "marker"]
            b.setdefault("exclusions", {})[name] = dict(column=target, value=named[0]["value"])
            # Only partial, non-key, unbound marker columns can be excluded
            # from the unified schema. Their original source rows stay intact.
            for k in differing_columns(parts):
                if (
                    not all(k in p["fields"] for p in parts)
                    and k not in b["keys"]
                    and all(p["fields"][k][1] == "marker" for p in parts if k in p["fields"])
                ):
                    for p in parts:
                        p["fields"].pop(k, None)
        names = differing_columns(parts)
        if not names:
            continue
        data = selected_schema(b, inv)[name]
        relevant = set()
        for t in data:
            t["columns"] = {a: c for a, c in t["columns"].items() if a in names}
            relevant.update(c[2] for c in t["columns"].values() if len(c) > 2 and c[2])
        payload = dict(
            dataset=name,
            candidates=data,
            filters=b.get("filters"),
            keys=b["keys"],
            rules=[x for x in source_lines(inv) if any(n in x for n in relevant)][:20],
        )
        axis = require_answer(
            await model.request(
                "align_tables",
                """同一主表由多份不同月份的原表合并；这里只展示列名或类型不一致的字段。把有明确依据的同义列合到同一个别名，保留已有的统一字段不动，不用的列明确舍弃。筛选某一特定标记时，数字与文字混用的列和纯文字标记列均可使用 marker，并只按该标记筛选。不得用编号、金额或其他字段冒充标记。返回 {"align":{"新列别名":{"kind":"类型","original":["按各表顺序的原别名"]}},"unused":["不需要的原别名"],"evidence":"原件依据"}。每个新列必须每张表都有对应值，且覆盖所有用于筛选、分组和计算的字段。必要字段只能在部分表找到请返回question。""",
                payload,
                review=True,
                maximum=2100,
            )
        )
        save("alignment-" + str(len(data)) + "-" + str(len(names)), axis)
        if any(
            len(group["original"]) != len(parts)
            or any(f not in names or f not in parts[i]["fields"] for i, f in enumerate(group["original"]))
            for group in axis.get("align", {}).values()
        ):
            task = dict(
                options=[{a: v[2] for a, v in t["columns"].items()} for t in data],
                rules=payload["rules"],
                structure="严格使用 options 中的英文键，禁止增加没有列在 options 的公共字段",
            )
            axis = require_answer(
                await model.request(
                    "align_only_candidates",
                    """只处理 options 中实际列出的少数候选，不许重写公共字段。每张表只能使用自己的英文键。某字段在其中一张表不存在时，不得借用别的字段，放入unused。每组必须含每张表一个真实列键。若原文确认都是排除标记，合并成一个 marker。返回 {"align":{"统一别名":{"kind":"marker或其他实际类型","original":["第一个字典的英文键","第二个字典的英文键","依次列出"]}},"unused":["不用的英文键"],"evidence":"依据"}。""",
                    task,
                    maximum=1400,
                )
            )
            save("alignment-checked", axis)
        if any(
            len(group["original"]) != len(parts)
            or any(f not in names or f not in parts[i]["fields"] for i, f in enumerate(group["original"]))
            for group in axis.get("align", {}).values()
        ):
            from itertools import islice, product

            combos = list(islice(product(*[list(t["columns"]) for t in data]), 65))
            if not 1 <= len(combos) <= 64:
                raise NeedEvidence("跨表字段组合过多，需要逐项确认来源。")
            options = {
                str(i): [data[n]["columns"][f][2] for n, f in enumerate(seq)] for i, seq in enumerate(combos)
            }
            reply = require_answer(
                await model.request(
                    "align_choice",
                    """表已纵向合并，仅检查候选组合中的三个（或多个）字段是否为同一业务含义的筛选标记列。一组按月份先后列出，必须每张表都用于筛掉相同口径的记录。不能混用结算状态与排除标记。请选择且仅选择有明确材料依据的组合编号。只返回 {"choices":["选中的数字编号"],"proof":"证据及其余字段不用的原因"}。其他字段缺失导致无法合并时请提问。""",
                    dict(groups=options, rules=payload["rules"], goal=payload["filters"]),
                    review=True,
                    maximum=900,
                )
            )
            save("alignment-choices", reply)
            if not reply.get("choices") or not reply.get("proof"):
                raise NeedEvidence("缺少合并字段的实际依据。")
            chosen = {}
            for n in reply["choices"]:
                if str(n) not in options:
                    raise NeedEvidence("表筛选标记候选不存在。")
                seq = combos[int(n)]
                if seq[0] in chosen or not all(parts[i]["fields"][f][1] == "marker" for i, f in enumerate(seq)):
                    raise NeedEvidence("字段不能按标记合并。")
                chosen[seq[0]] = dict(kind="marker", original=seq)
            axis = dict(align=chosen, unused=names, evidence=reply["proof"])
        used = set()
        original = copy.deepcopy(parts)
        for part in parts:
            for alias in names:
                part["fields"].pop(alias, None)
        for alias, group in axis["align"].items():
            old = group["original"]
            if len(old) != len(parts):
                raise NeedEvidence("合并表的映射数量与表数不同。")
            for i, f in enumerate(old):
                if f not in names or f not in original[i]["fields"] or alias in parts[i]["fields"]:
                    raise NeedEvidence("合并表引用的列不存在或有冲突。")
                used.add(f)
                parts[i]["fields"][alias] = [original[i]["fields"][f][0], group["kind"]]
        if (
            not axis.get("evidence")
            or (set(names) - used) - set(axis.get("unused", ()))
            or differing_columns(parts)
        ):
            raise NeedEvidence("合并字段需要原件依据并说明剩余列的用途。")
    return b


def guard_population(b, d):
    item = b.get("exclusions", {}).get(b["primary"])
    if not item:
        return d
    alias = item["column"]
    if not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", alias):
        raise NeedEvidence("标记列代号无效。")
    guard = f"{reference('F', alias)} != {item['value']!r}"
    out = copy.deepcopy(d)
    def mandatory(node):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            return any(mandatory(child) for child in node.values)
        return ast.dump(node) == required

    required = ast.dump(ast.parse(guard, mode="eval").body)
    try:
        present = mandatory(ast.parse(out["where"].strip(), mode="eval").body)
    except (SyntaxError, TypeError, AttributeError, RecursionError):
        raise NeedEvidence("主表行条件不是有效表达式，未执行筛选。") from None
    if not present:
        out["where"] = f"({out['where']}) and ({guard})"
    return out


def free_fields(draft):
    """A row field is only meaningful under q(value, where), never in q.match."""
    invalid = {}

    def visit(node):
        alias = reference_name(node, "F")
        if alias is not None:
            yield alias
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "q":
            for x in node.keywords:
                if x.arg == "match":
                    yield from visit(x.value)
            return
        for child in ast.iter_child_nodes(node):
            yield from visit(child)

    for k, m in draft["metrics"].items():
        try:
            names = sorted(set(visit(ast.parse(m[1].strip(), mode="eval"))))
        except (SyntaxError, TypeError, IndexError):
            continue
        if names:
            invalid[k] = names
    return invalid


def relevant_metrics(inv, d):
    """Keep funding dependencies and requested raw columns, never unrelated line-level identifiers."""
    if not d.get("gross") or not d.get("holds"):
        return d
    docs = [t for n, t in inv["documents"].items() if re.search("输出要求|交付要求|报表格式|输出格式", n)]
    if not docs:
        return d
    original = "\n".join(x for t in docs for x in t.splitlines() if re.search("原始列|基础列|原表字段", x))
    if not original:
        return d
    keep = set(d["holds"]) | {d["gross"], d["net"], d["amount"]}
    keep.update(k for k, m in d["metrics"].items() if m[0] in original or "q(" not in m[1])
    for expr in d.get("checks", {}).values():
        keep.update(re.findall(r"\bM\.(\w+)", expr[0]))
    while True:
        more = set()
        for k in keep:
            if k in d["metrics"]:
                more.update(re.findall(r"\bM\.(\w+)", d["metrics"][k][1]))
        if more <= keep:
            break
        keep.update(more)
    return dict(d, metrics={k: v for k, v in d["metrics"].items() if k in keep})


async def audit_relations(model, inv, b, d, save):
    d = relevant_metrics(inv, d)
    schema = selected_schema(b, inv)

    def sample(spec):
        sheet = inv["sheets"][spec["source"]]
        entries = {
            i: [title, distinct, examples[:1]] for i, title, n, distinct, examples in sheet.get("columns", [])
        }
        return {key: entries.get(val[0], val[2:]) for key, val in spec["columns"].items()}

    definitions = {k: m[:2] for k, m in d["metrics"].items() if "q(" in m[1] or "_between(" in m[1]}
    clauses = [
        s[:365]
        for s in source_lines(inv)
        if re.search(
            "匹配|取数|达成率|月平均|简称|核算范围|客户编码|首发|之前|月份差|相差月数|原始列|不会计入", s
        )
    ]
    task = dict(
        primary=b["primary"],
        keys=b["keys"],
        column_names={k: list(v[0]["columns"]) for k, v in schema.items()},
        cols={k: sample(t[0]) for k, t in schema.items()},
        sources=definitions,
        clauses=clauses[:28],
        scope=inv["scope"],
    )
    prompt = (
        _RULES
        + """
    逐一核实关联字段和计算粒度。cols给出[表头,不同值数,实际样本]。不要仅按表头选关联列。核实参考数据内容是否为简称、全称或编号，应使用适用的主表分组键。一个字面相同的表头如果实际值是简称不能拿公司全称匹配。重点检查按对象实际销售总量做达成率、累计额、月数时的粒度，分子和分母都要按实际同一维度；不同写法编号并不一定与原表口径一致。应按原文选取主表列，若原文指定第二个同名列，则用相应分组键。按月核算的多月对照表需同时带上年月键。若可能多条参考金额需遵照原文汇总。对日期差，months_between(较早日期,较晚日期)返回后者减前者，不能颠倒。对来源表检查每一个 q 的 match 左侧是本表别名，右侧为 K.分组键或M.已有指标。q('$population','sum',F.列,match={'字段':K.键},where=F.月份<=K.月份) 仅在要求按该键累计时使用；q的空值选项用empty='null',nulls='ignore'。unique 仅可用duplicates='identical'或'error'。不更改核算范围、不动其他正确公式。返回 {"metrics":{"仅本次确实需要修订的已有代号":["原名","完整表达式","实际关联和证据"]},"proof":"列举口径及字段样本，解释改动"}。"""
    )
    reply = require_answer(await model.request("verify_relations", prompt, task, review=True, maximum=4200))
    save("relation-check", reply)
    if not set(reply["metrics"]) <= set(definitions):
        raise NeedEvidence("关系核验不能改写范围外的指标。")
    revised = merge(d, dict(metrics=reply["metrics"]))
    return relevant_metrics(inv, revised)


def compact_rules(inv):
    return [
        x
        for x in source_lines(inv)
        if "|" not in x[:3]
        and not x.startswith("第")
        and re.search(
            "取数|合计|基数|当月|预算|汇总|原始列|计算列|取值|剔除|匹配|均值|平均|不参与|累计|首发|未回款|欠款|客户编码",
            x,
        )
    ][:60]


async def check_grain(model, inv, b, initial, save):
    draft = copy.deepcopy(initial)
    if b["keys"] == ["$row"]:
        return draft
    errors = free_fields(draft)
    if not errors and not b["tables"][b["primary"]].get("parts"):
        return draft
    schema = selected_schema(b, inv)
    task = dict(
        scope=inv["scope"],
        keys=b["keys"],
        primary=b["primary"],
        tables=schema,
        rules=compact_rules(inv),
        filters=b.get("filters"),
        existing=draft,
        illegal_free_fields=errors,
    )
    prompt = (
        _RULES
        + _LOOKUPS
        + """
    当前是按对象聚合核算。请修订基础取数，不能在指标中直接使用F.xxx，必须存为M指标。主表分组内同值非主键用q('$project','unique',F.x,duplicates='identical')。match右侧禁止出现F，必须用K键或已取到的M。不能取名单中的人员或份额（由后续阶段单独处理）。检查输出要求所有原始字段、源币种、金额、汇率、维度和用于每类达成比例的实际分子都有指标。预算对应的分子需按预算的整组匹配维度，使用当月实际金额独立汇总；参考表中的短名称与完整名称不是同一个键。累计至对象月用准确对应的对象名称、有效月份数。是否存在标记直接用exists查询，勿绑定拼接公式。每个指标必须只用tables给定的别名。按已有证据返回完整、替换后的 {"where":"筛选式","metrics":{"代号":["中文列名","表达式","依据"]}}，不含任何奖金公式。"""
    )
    a = require_answer(await model.request("grouped_inputs", prompt, task, review=True, maximum=6700))
    save("grouped-0", a)
    return checked_group(a, b)


def checked_group(draft, binding):
    """Backstop for merged drafts and callers supplying their own model adapter."""
    from .calculation_contracts import InvalidReply, check_scope
    try:
        check_scope(draft, {"keys": binding["keys"]})
    except InvalidReply as exc:
        raise TrialFailure([dict(problem=exc.reason)], dict(keys=binding["keys"]),
                           owners=("inputs", "formulas", "plan")) from exc
    return draft


async def check_calculations(model, inv, b, d, save):
    if b["keys"] == ["$row"]:
        return d
    free = free_fields(d)
    if not free and not b["tables"][b["primary"]].get("parts"):
        return d
    schema = selected_schema(b, inv)
    task = dict(
        scope=inv["scope"],
        keys=b["keys"],
        existing={k: v[:2] for k, v in d["metrics"].items()},
        balances={k: d.get(k) for k in ("amount", "gross", "net", "holds")},
        free_fields=free,
        columns={k: v[0]["columns"] for k, v in schema.items()},
        column_names={k: list(v[0]["columns"]) for k, v in schema.items()},
        primary=b["primary"],
        rules=compact_rules(inv),
    )
    prompt = (
        _RULES
        + """
    对已经取数的成组指标进行逐个代号核对。审核每种比率是否用了正确范围的分子、分母，资金恒等式 gross-所有holds=net，amount 是 net 按本批规则结算。使用已有的取数指标，禁止直接使用 F.字段。若某列缺少，请新增 q('$project','unique',F.原始列名,duplicates='identical') 或 q('$population','sum',F.金额,match={'本表月份':K.月份,'维度':M.分组值}) 的取数指标。分子金额及分母需用同一关联键；同一字段要核实客户名称和简称是否匹配。不要动正确的公式。仅返回 {"metrics":{"需替换或新增的代号":["中文列名","完整表达式","依据"]},"notes":"核对结论"}。资金主项确需更正时在顶层给出gross、net、holds或amount。"""
    )
    patch = require_answer(await model.request("grouped_metrics", prompt, task, review=True, maximum=5800))
    save("grouped-metrics-0", patch)
    return checked_group(merge(d, patch), b)
