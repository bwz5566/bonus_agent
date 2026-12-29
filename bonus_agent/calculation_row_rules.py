"""Build single-row computations from verified unique links and source rate grids."""

from __future__ import annotations

import copy
import hashlib
import re
from decimal import Decimal, localcontext
from functools import cached_property
from itertools import combinations

from bonus_core.calculator.tables import read_tables

from .calculation_author import _LOOKUPS, _RULES
from .calculation_expression import reference, reference_name
from .calculation_grain import free_fields
from .calculation_planner import selected_schema
from .calculation_run import NeedEvidence, require_answer


class CategoryCoverage:
    """Compare candidate predicates on the actual population, without publishing a trial.

    Reuse the calculator's parser, field types, joins, filters and aggregation grain.
    A source row, not an overall match count, is the unit of comparison.
    """

    def __init__(self, files, inv, binding, draft, base):
        self.files = {f.name: f for f in files}
        self.inv = inv
        self.binding = binding
        self.draft = copy.deepcopy(draft)
        self.base = base

    @cached_property
    def population(self):
        from bonus_core.calculator.program import compile_plan
        from bonus_core.engine.adaptive import Context

        from .calculation_expression import compile_basis
        from .calculation_grain import guard_population
        from .calculation_run import trim_bindings

        tables = self.inv["sheets"]
        records = {k: dict(source_id=t["name"], sheet=t["sheet"]) for k, t in tables.items()}
        cache = {}

        def fetch(name):
            if name not in cache:
                raw = self.files[name].read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                if any(t["sha256"] != sha for t in tables.values() if t["name"] == name):
                    raise NeedEvidence(f"《{name}》已变化，不能沿用先前的分类。")
                cache[name] = read_tables(name, raw)
            return cache[name]

        draft = guard_population(self.binding, self.draft)
        # Use internal aliases while probing. Display names may coincide before export.
        draft = dict(draft, amount=self.base, digits=2,
                     metrics={k: [k, *v[1:]] for k, v in draft["metrics"].items()})
        plan = compile_basis(self.inv["scope"]["period"], self.binding, records, draft)
        program = compile_plan(trim_bindings(plan), fetch)
        rows = []
        with localcontext() as arithmetic:
            arithmetic.prec = 40
            groups, _ = program.prepare_population()
            for key, group in groups.items():
                ctx = Context(dict(zip(program.keys, key)), {}, tuple(group))
                for mid in program.order:
                    try:
                        ctx.metrics[mid] = program.eval(program.metrics[mid]["expr"], ctx)
                    except (ValueError, ArithmeticError) as exc:
                        raise NeedEvidence(
                            f"{group[0].source} 的「{self.draft['metrics'][mid][0]}」取值失败。{exc}"
                        ) from exc
                rows.append((group[0].source, ctx))
        return program, rows

    def matches(self, conditions, skip="False"):
        from .calculation_expression import expression

        program, rows = self.population
        tests = {code: expression(text) for code, text in conditions.items()}
        exempt = expression(skip or "False")
        result = {}
        with localcontext() as arithmetic:
            arithmetic.prec = 40
            for source, ctx in rows:
                try:
                    if program.eval(exempt, ctx) is True:
                        continue
                    hits = set()
                    for code, test in tests.items():
                        match = program.eval(test, ctx)
                        if type(match) is not bool:
                            raise NeedEvidence(f"分类 {code} 没有给出是否命中的判断。")
                        if match:
                            hits.add(code)
                    result[source] = hits
                except (ValueError, ArithmeticError, KeyError) as exc:
                    raise NeedEvidence(f"{source} 分类条件不能核对。{exc}") from exc
        return result

    def choose(self, original, candidate, skip, save, *, collapsed=None):
        old = self.matches(original, skip)
        new = self.matches(candidate, skip)
        if old.keys() != new.keys():
            raise NeedEvidence("分类修订改变了纳入范围，不能继续。")
        lost = [k for k in old if old[k] and not new[k]]
        # No valid selection exists in a structurally invalid set of duplicate
        # predicates. Only deterministic reconstruction can resolve that set.
        groups = collapsed or {}
        resolved = {k for k in old if old[k] and len(new[k]) == 1 and old[k] != new[k]
                    and (old[k] | new[k]) <= groups.keys()
                    and len({groups[c] for c in old[k] | new[k]}) == 1}
        changed = [k for k in old if len(old[k]) == 1 and new[k] and old[k] != new[k] and k not in resolved]
        conflicts = [k for k in new if len(new[k]) > 1 or
                     (len(old[k]) > 1 and not new[k] <= old[k] and k not in resolved)]
        fixed = sum(len(old[k]) != 1 and len(new[k]) == 1 for k in old)
        regressions = lost + changed + conflicts
        save(dict(rows=len(old), lost=len(lost), changed=len(changed), conflicts=len(conflicts),
                  fixed=fixed, resolved=len(resolved), examples=regressions[:3],
                  decision="rollback" if regressions else "accept"))
        if regressions:
            if all(len(hit) == 1 for hit in old.values()):
                return original
            raise NeedEvidence(
                f"修订后有 {len(lost)} 行丢失、{len(changed)} 行改档、{len(conflicts)} 行冲突。"
                f"例如 {regressions[0]}，原条件也未全部匹配，请只复核分类维度。"
            )
        return candidate

    def gaps(self, rate, categories, limit=3):
        """Report actual unresolved rows; never treat a missing rate as zero."""
        from .calculation_expression import expression

        program, rows = self.population
        calc = expression(rate)
        used = {k for cond in categories.values() for k in re.findall(r"\bM\.(\w+)", cond)}
        examples = []
        count = 0
        with localcontext() as arithmetic:
            arithmetic.prec = 40
            for source, ctx in rows:
                try:
                    value = program.eval(calc, ctx)
                except (ValueError, KeyError, ArithmeticError) as exc:
                    raise NeedEvidence(f"{source} 无法判断费率。{exc}") from exc
                if value is None:
                    count += 1
                    if len(examples) < limit:
                        examples.append(dict(source=source, values={
                            k: str(ctx.metrics[k])[:80] for k in sorted(used) if k in ctx.metrics
                        }))
        return dict(checked=len(rows), missing=count, examples=examples)


def percentage(s):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(%|％|\(Excel比例\))\s*", s)
    if not m:
        return None
    return str(Decimal(m[1]) / (1 if m[2].startswith("(") else 100))


def grids(inv):
    candidates = []
    for file, doc in inv["documents"].items():
        lines = doc.splitlines()
        for i, line in enumerate(lines):
            marker = re.match(r"^(段\d+|第\d+页)\s+(\|.*\|)$", line)
            if not marker:
                continue

            def parse(row):
                return [s.strip() for s in row.strip().strip("|").split("|")]

            header = parse(marker[2])
            rows = [header]
            for row in lines[i + 2 :]:
                if not row.startswith("|"):
                    break
                rows.append(parse(row))
            candidates.append((file + " " + marker[1], rows))
    for code, s in inv["sheets"].items():
        if "rows" in s:
            candidates.append((code + " " + s["sheet"], s["rows"]))
    result = {}
    for source, rows in candidates:
        if len(rows) < 3 or len(rows[0]) < 4 or not all(len(r) == len(rows[0]) for r in rows):
            continue
        ratecols = [
            j
            for j in range(1, len(rows[0]))
            if sum(percentage(r[j]) is not None for r in rows[1:]) >= (len(rows) - 1) * 0.7
        ]
        if not ratecols or min(ratecols) < 2:
            continue
        result["G" + str(len(result) + 1)] = dict(source=source, header=rows[0], body=rows[1:], rates=ratecols)
    return result


def line_pairs(files, inv, b):
    by_name = {p.name: p for p in files}
    main = b["tables"][b["primary"]]["source"]
    first = inv["sheets"][main]

    def read(t):
        file = by_name[t["name"]]
        return read_tables(file.name, file.read_bytes())["sheets"][t["sheet"]][1:]

    pairs = []
    primary = None
    for code, s in inv["sheets"].items():
        if code == main or s["count"] != first["count"] or s["count"] < 3:
            continue
        if primary is None:
            primary = read(first)
        other = read(s)

        def candidates(sheet, primary=primary):
            return {
                label: n
                for n, label, pop, nval, examples in sheet.get("columns", [])
                if label and pop == len(primary) and nval > 1 and "(formula)" not in examples
            }

        a = candidates(first)
        z = candidates(s)
        names = sorted(
            a.keys() & z.keys(), key=lambda k: (not re.search("单号|项次|编号|行号|单据|订单", k), a[k])
        )[:24]
        links = []
        for size in [1, 2]:
            for tup in combinations(names, size):

                def tokens(table, cols, tup=tup):
                    return {tuple(str(row[cols[k] - 1]) for k in tup) for row in table}

                p = tokens(primary, a)
                if len(p) == len(primary) and p == tokens(other, z):
                    links.append([[k, a[k], z[k]] for k in tup])
                if len(links) >= 6:
                    break
            if links:
                break
        if links:
            pairs.append(dict(primary=main, other=code, count=len(primary), verified_one_to_one=links))
    return pairs


def focused(inv):
    evidence = {}
    for file, txt in inv["documents"].items():
        lines = txt.splitlines()
        if len(txt) > 5000:
            from .calculation_inquiry import answer_pairs

            refs = {n: dict(source=file, text=line) for n, line in enumerate(lines, 1)}
            pairs = answer_pairs(refs)
            keep = set(pairs) | set(pairs.values())
            words = inv["scope"].get("award", "")
            lines = [
                x
                for n, x in enumerate(lines, 1)
                if n in keep or (words and words in x) or "☑" in x or re.search("负数|负毛利|亏损|没有奖金|无对应|不计奖", x)
            ]
        evidence[file] = [x for x in lines if "☐" not in x and "|" not in x]
    return dict(
        scope=inv["scope"],
        steps={
            k: s["rows"]
            for k, s in inv["sheets"].items()
            if "rows" in s and not any(percentage(c) is not None for row in s["rows"] for c in row)
        },
        documents=evidence,
    )


def project_field(alias):
    return f"q('$project','unique',{reference('F', alias)})"


def executable_inputs(data):
    """Repair only exact, proven compiler output on a copy. Never rewrite the saved contract."""
    source = data["inputs"]
    binding = data["binding"]
    main = binding["primary"]
    fields = binding["tables"][main]["fields"]
    fixed = {}
    for mid, (title, expr, *proof) in source["metrics"].items():
        if len(proof) != 1 or not isinstance(proof[0], str):
            continue
        prefix = main + " · "
        col = proof[0].removeprefix(prefix)
        if (proof[0].startswith(prefix) and col in fields and expr == "q('$project','unique',F." + col + ")"
                and expr != project_field(col)):
            fixed[mid] = [title, project_field(col), *proof]
    if not fixed:
        return source
    return dict(source, metrics={**source["metrics"], **fixed})


async def row_inputs(model, inv, b, pairs, save):
    task = focused(inv)
    schema = selected_schema(b, inv)
    task.update(
        initial_bindings=schema,
        proven_links=pairs,
        main=b["primary"],
        types={
            k: [
                (r[0], r[1], r[4][:1])
                for r in t.get("columns", [])
                if r[0]
                in {
                    v[0]
                    for parts in schema.values()
                    for s in parts
                    if s["source"] == k
                    for v in s["columns"].values()
                }
            ]
            for k, t in inv["sheets"].items()
        },
    )
    prompt = """核对逐单明细的主键和跨表关联。proven_links 列出了两张明细表经逐行检查完全一一对应且不重复的列组合，每项是[原表头,主表列号,对方列号]。每对表选择有单据意义的组合来匹配逐行取数，不能用客户或品类代替实际单据明细。非明细表必须沿用实际业务键；注意辅助编码对应表，避免直接删除前导零。返回 {"links":[{"primary":"主表别名","other":"对方表别名","index":从1开始的组合位置}],"joins":"其他表的关联途径和筛选口径"}。禁止编写金额公式。"""
    links = require_answer(await model.request("line_keys", prompt, task, review=True, maximum=1400))
    save("line-keys", links)
    b = copy.deepcopy(b)
    joins = {}
    for entry in links.get("links", []):
        a, z = entry["primary"], entry["other"]
        cand = next(
            x
            for x in pairs
            if x["primary"] == b["tables"][a]["source"] and x["other"] == b["tables"][z]["source"]
        )
        n = entry["index"]
        if type(n) != int or n < 1 or n > len(cand["verified_one_to_one"]):
            raise NeedEvidence("明细关联列不存在。")
        fields = {}
        for j, (label, i1, i2) in enumerate(cand["verified_one_to_one"][n - 1]):
            aliases = []
            for name, ix in [(a, i1), (z, i2)]:
                f = b["tables"][name]["fields"]
                alias = next(
                    (k for k, v in f.items() if v[0] == ix and v[1] in ("id", "text")), "line_key_" + str(ix)
                )
                if alias in f and f[alias][1] == "text":
                    f[alias][1] = "id"
                if alias in f and f[alias] != [ix, "id"]:
                    raise NeedEvidence("明细键别名冲突。")
                f[alias] = [ix, "id"]
                aliases.append(alias)
            fields[aliases[1]] = aliases[0]
        joins[z] = fields
    task.update(initial_bindings=selected_schema(b, inv), explicit_join=joins, other_joins=links["joins"])
    spec = (
        _RULES
        + _LOOKUPS
        + """
    现在主表每一行是一个单独核算对象。返回 {"where":"主表行筛选","fields":{"指标代号":["中文名称","主表字段英文别名"]},"metrics":{"取数指标代号":["中文名称","q查找表达式","依据"]}}。
    fields 映射主表每个有用字段，一定包含明细关联键，程序会把它们自动取为M.代号。metrics 只写全部参考表的唯一查找、期间内累计与月均取数，不要写主表列、年龄、等级、比例、奖金。所有 q() 的match右侧逐个使用 M.指标代号，不能写F。explicit_join 中每个辅助表均要使用指定的一一对应完整匹配字段，不得用其他字段替代。若有对应关系表，应读其映射后再关联其他参考表。复合匹配包含所有键。主表金额保留原始精度。"""
    )
    for i in range(3):
        answer = require_answer(await model.request("line_inputs", spec, task, review=True, maximum=3900))
        save("line-inputs-" + str(i), answer)
        try:
            ms = {}
            for mid, (title, col) in answer["fields"].items():
                if col not in b["tables"][b["primary"]]["fields"]:
                    raise ValueError("主表缺少 " + col)
                ms[mid] = [title, project_field(col), b["primary"] + " · " + col]
            for name, link in joins.items():
                for to, orig in link.items():
                    if not any(v[1] == orig for v in answer["fields"].values()):
                        raise ValueError("缺少主表明细键 " + orig)
                    if not any(name in v[1] and to in v[1] for v in answer["metrics"].values()):
                        raise ValueError("未在 " + name + " 查询中采用唯一键 " + to)
            if set(ms) & set(answer["metrics"]):
                raise ValueError("指标代号重复。")
            ms.update(answer["metrics"])
            data = dict(where=answer["where"], metrics=ms)
            invalid = free_fields(data)
            if invalid:
                raise ValueError(f"禁止在查询外用F，问题位置 {invalid}")
            return dict(binding=b, inputs=data)
        except (ValueError, KeyError, TypeError) as e:
            task.update(previous=answer, error=str(e))
    raise NeedEvidence("需要重新核实原件行号关联。")


def reconcile_unique_inputs(files, inv, binding, draft):
    """Distinguish a unique lookup value from a unique physical row.

    Only for a declared functional dependency. Never touch the counted rows,
    change an aggregation or combine heterogeneous values.
    """
    import ast
    from .calculation_expression import expression
    from .calculation_inquiry import _records
    from .calculation_materials import source_reader

    revised, proofs = copy.deepcopy(draft), []
    read = source_reader(files, inv)
    metrics = draft["metrics"]
    for mid, (_, expr, *_) in metrics.items():
        if "unique" not in expr:
            continue
        tree = ast.parse(expr.strip(), mode="eval").body
        if not (isinstance(tree, ast.Call) and ast.unparse(tree.func) == "iff" and len(tree.args) == 3
                and ast.unparse(tree.args[2]) == "None" and isinstance(tree.args[1], ast.Call)):
            continue
        guard, call, _ = tree.args
        if ast.unparse(call.func) != "q":
            continue
        query = expression(ast.unparse(call)).get("query", {})
        if (query.get("aggregate") != "unique" or not query["match"] or query.get("where") is not None
                or query["dataset"] not in binding["tables"] or query["dataset"] == binding["primary"]
                or any(k.arg == "duplicates" for k in call.keywords)
                or not isinstance(query.get("value"), dict) or "field" not in query["value"]):
            continue
        table, fields, value = query["dataset"], list(query["match"]), query["value"]["field"]
        if not any(t["table"] == table and set(t["group"]) == set(fields) and value in t["values"]
                   and not any(t.get(k) for k in ("blank", "nonzero", "equals"))
                   for t in binding.get("checks", [])):
            continue
        terms = guard.values if isinstance(guard, ast.BoolOp) and isinstance(guard.op, ast.And) else [guard]
        candidates = [x for x in terms if isinstance(x, ast.Compare) and len(x.ops) == 1
                      and isinstance(x.ops[0], ast.Eq) and ast.unparse(x.comparators[0]) == "1"
                      and reference_name(x.left, "M") is not None]
        if len(candidates) != 1:
            continue
        test = candidates[0]
        name = reference_name(test.left, "M")
        if name not in metrics or any(t is not test and ast.unparse(t) != f"not is_missing({reference('M', name)})"
                                      for t in terms):
            continue
        counter = expression(metrics[name][1])
        if isinstance(counter, dict) and counter.get("op") == "if" and len(counter["args"]) == 3:
            yes, no = counter["args"][1:]
            if yes is None or no is None:
                counter = no if yes is None else yes
        count = counter.get("query", {}) if isinstance(counter, dict) else {}
        if (count.get("aggregate") != "count" or count["dataset"] != table or count["match"] != query["match"]
                or "where" in count or "value" in count):
            continue
        spec = binding["tables"][table]
        if any("start" in part or "end" in part or part.get("header", 1) != 1
               for part in spec.get("parts", [spec])):
            continue
        observed, scanned = {}, 0
        for loc, row in _records(read, inv, binding, table, [*fields, value]):
            key = tuple(row[f] for f in fields)
            if None in key or row[value] is None or observed.setdefault(key, row[value]) != row[value]:
                raise NeedEvidence(f"{loc}的关联键或{value}为空、或同键存在不同值，不能按相同值取数。")
            scanned += 1
        if scanned == len(observed):
            continue
        test.ops = [ast.GtE()]
        call.keywords.append(ast.keyword(arg="duplicates", value=ast.Constant(value="identical")))
        after = ast.unparse(tree)
        expression(after)
        revised["metrics"][mid][1] = after
        proofs.append(dict(metric=mid, table=table, keys=fields, value=value, rows=scanned,
                           groups=len(observed), before=expr, after=after))
    return revised, proofs
