"""Check lookup key coverage and identity ambiguity using only active source data."""

import ast
import copy
import re
from collections import defaultdict

from bonus_core.calculator.tables import read_tables

from .calculation_grain import relevant_metrics
from .calculation_obligations import source_lines
from .calculation_planner import selected_schema
from .calculation_run import NeedEvidence, require_answer


def source_columns(b, inv):
    schema = selected_schema(b, inv)
    main = schema[b["primary"]][0]["columns"]

    def heading(k):
        c = main[k]
        index = sum(1 for col in main.values() if col[2] == c[2] and col[0] <= c[0])
        return c[2] + (str(index) if index > 1 else "")

    return {k: heading(k) for k in main}


def ground_links(queries, answer, b, raw, steps, sch, catalog, metrics):
    """Use explicit equivalences and complete object keys before inferred joins."""
    anchored = copy.deepcopy(answer["links"])
    by_name = {v: k for k, v in catalog.items()}
    # Only the exact label in the source text can declare an equivalence.
    explicit = {}
    for row in steps:
        words = " ".join(row)
        for name, alias in by_name.items():
            if alias.startswith("K.") and name:
                for other in re.findall(re.escape(name) + r"\s*(?:与|对应|匹配)\s*([^，,；。\s]+)", words):
                    explicit.setdefault(other, set()).add(alias)

    def key_for(label):
        opts = explicit.get(label, set())
        if len(opts) == 1:
            return next(iter(opts))
        val = by_name.get(label)
        return val if val and val.startswith("K.") else None

    # An explicit group-by in a denominator controls both its sum and count.
    bases = set()
    for row in steps:
        text = " ".join(row)
        for name, alias in by_name.items():
            if alias.startswith("K.") and re.search(re.escape(name) + r"的?(?:月|年|季)?平均", text):
                bases.add(alias)
    parent = {}
    for k, s in queries.items():
        ds = s["table"]
        if ds == "$population":
            continue
        fields = s["columns"]
        keys = b["keys"]
        direct = {a: "K." + a for a in keys if a in fields}
        for a in keys:
            if a in direct:
                continue
            opts = [f for f, c in fields.items() if c == raw[a]]
            if len(opts) == 1:
                direct[opts[0]] = "K." + a
        if len(direct) == len(keys) and len(set(direct.values())) == len(keys):
            anchored[k] = direct
            continue
        for a, label in fields.items():
            target = key_for(label)
            if label in explicit and target:
                anchored[k][a] = target
                parent[s["indicator"]] = target
    for k, s in queries.items():
        if s["table"] != "$population":
            continue
        cond = " ".join(s["where"])
        if (
            len(bases) == 1
            and re.search("平均|累计|实际.*月数|有效.*月数", s["indicator"])
            and re.search(r"<=|>=", cond)
        ):
            key = next(iter(bases))
            anchored[k] = {key[2:]: key}
        else:
            for mid, (title, expr, *_) in metrics.items():
                deps = re.findall(r"\bM\.(\w+)", expr)
                parents = {parent[metrics[z][0]] for z in deps if z in metrics and metrics[z][0] in parent}
                if len(parents) != 1 or not any(z in metrics and metrics[z][0] == s["indicator"] for z in deps):
                    continue
                target = next(iter(parents))
                timekeys = {
                    a: v for a, v in anchored[k].items() if sch[b["primary"]][0]["columns"][a][1] == "month"
                }
                anchored[k] = {**timekeys, target[2:]: target}
    return anchored


async def bind_dimensions(model, inv, b, d, profile, save):
    """A planner selects columns only. Formulas, literal values and aggregation windows are retained."""
    raw = source_columns(b, inv)
    sch = selected_schema(b, inv)
    primary = b["primary"]
    catalog = {"K." + k: raw[k] for k in b["keys"]}
    names = {}
    ops = {}
    for mid, (label, expr, _) in d["metrics"].items():
        tree = ast.parse(expr, mode="eval")
        ops[mid] = tree
        if (
            isinstance(tree.body, ast.Call)
            and ast.unparse(tree.body.func) == "q"
            and len(tree.body.args) > 2
            and ast.unparse(tree.body.args[0]) == "'$project'"
            and ast.unparse(tree.body.args[1]) == "'unique'"
        ):
            f = ast.unparse(tree.body.args[2]).removeprefix("F.")
            if f not in raw or f in b["keys"]:
                continue
            if profile["fields"].get(f, {}).get("vary_within_group"):
                continue
            if sch[primary][0]["columns"][f][1] in ("text", "month", "id"):
                catalog["M." + mid] = raw[f]
    queries = {}
    dates = {}
    for mid, tree in ops.items():
        for obj in ast.walk(tree):
            if not isinstance(obj, ast.Call):
                continue
            op = ast.unparse(obj.func)
            if op in ("months_between", "days_between"):
                dates[mid] = [d["metrics"][mid][0], *[ast.unparse(x) for x in obj.args]]
            if op != "q":
                continue
            table = ast.literal_eval(obj.args[0])
            if table == "$project":
                continue
            if table == "$population":
                cols = {k: v for k, v in raw.items() if k in b["keys"] or v in catalog.values()}
            else:
                cols = {k: v[2] for k, v in sch[table][0]["columns"].items() if v[1] in ("text", "month", "id")}
            uid = "L" + str(len(names) + 1)
            names[uid] = obj
            current = [ast.unparse(i.value) for i in obj.keywords if i.arg == "where"]
            queries[uid] = dict(
                indicator=d["metrics"][mid][0],
                table=table,
                aggregate=ast.literal_eval(obj.args[1]),
                columns=cols,
                where=current,
            )
    steps = [
        row
        for sheet in inv["sheets"].values()
        for row in sheet.get("rows", [])
        if len(row) > 1 and re.search("对应|平均|匹配|计算|月份|查不到|指定", str(row)) and len(str(row)) < 290
    ]
    if not steps or not queries:
        return d
    src = [
        line[:260] for line in source_lines(inv) if re.search("平均出货|同名|四键|实际有出货|相差月数", line)
    ]
    task = dict(
        indicators=queries,
        targets=catalog,
        source=steps,
        clauses=src[:9],
        date_differences=dates,
        fields={k: v[0] for k, v in d["metrics"].items() if "q(" in v[1]},
    )
    spec = """本次只核对关联列，不编写算式。各个 L 编号的 columns 是可用的被查表字段，targets 是唯一可用的主表值。严格服从 source 逐条明确的关系。格式 {"links":{"L编号":{"columns中的代号":"targets中的带前缀代号"}},"reverse":{"日期差的代号":true或false},"proof":"逐条确认"}。
    返回全部L编号。原文明确写 X 与 Y 对应时，在被查表中找到Y并把它关联到主表X，不可改为别的编码或全称。参考表和实际累计、月平均金额、实际出货月数等使用同一规定维度。累计已有 <= 期间条件时不能再加月份等值。当月需要月份等值条件。逐项目匹配时表中若有全部项目键则每个都要有。仅限按给定英文键映射，禁止编造字段。日期差按第二个参数减第一个参数，目前表达式中若首个是截止日期而第二个是起始日期，需要调换则填true。"""
    for i in range(3):
        answer = require_answer(await model.request("lookup_columns", spec, task, review=True, maximum=3100))
        save("lookup-columns-" + str(i), answer)
        try:
            answer["links"] = ground_links(queries, answer, b, raw, steps, sch, catalog, d["metrics"])
            save("actual-links-" + str(i), answer["links"])
            if set(answer["links"]) != set(queries) or set(answer.get("reverse", {})) != set(dates):
                raise ValueError("需要完整的列选择和日期判断。")
            for k, links in answer["links"].items():
                if set(links) - queries[k]["columns"].keys() or set(links.values()) - catalog.keys():
                    raise ValueError(
                        f"{k} 只能在 {queries[k]['columns']} 与 {catalog} 中选，不能使用 {links}。"
                    )
            break
        except (ValueError, TypeError, KeyError) as exc:
            task.update(feedback=str(exc), last=answer)
    else:
        raise NeedEvidence("参考表关联列未被完整绑定。")
    out = copy.deepcopy(d)
    for k, node in names.items():
        pairs = answer["links"][k]
        expr = ast.Dict(
            keys=[ast.Constant(z) for z in pairs],
            values=[ast.parse(v, mode="eval").body for v in pairs.values()],
        )
        node.keywords = [x for x in node.keywords if x.arg != "match"] + [ast.keyword(arg="match", value=expr)]
    for k, tree in ops.items():
        if k in dates and answer["reverse"][k] is True:
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and ast.unparse(node.func) in ("months_between", "days_between"):
                    node.args.reverse()
        out["metrics"][k][1] = ast.unparse(tree)
    return relevant_metrics(inv, out)


def domain_info(files, inv, b):
    files = {f.name: f for f in files}
    primary = b["primary"]
    dataset = b["tables"][primary]
    labels = selected_schema(b, inv)
    values = {}
    names = {}
    samples = {}
    conflict = defaultdict(int)

    def fill(ds, part, meta):
        s = inv["sheets"][part["source"]]
        f = files[s["name"]]
        sheet = read_tables(f.name, f.read_bytes())["sheets"][s["sheet"]]
        first = part.get("start", part.get("header", 1) + 1)
        last = part.get("end", len(sheet))
        cols = part["fields"]
        ids = [
            (k, ix - 1)
            for k, (ix, kind) in cols.items()
            if kind in ("text", "id", "month") and k in meta["columns"]
        ]
        group = [cols[k][0] - 1 for k in b["keys"]] if ds == primary else []
        on = {}
        for row in sheet[first - 1 : last]:
            common = tuple(str(row[c]) if c < len(row) else None for c in group)
            prior = on.setdefault(common, {})
            for name, i in ids:
                if i >= len(row) or not isinstance(row[i], (str, int, float)):
                    continue
                value = str(row[i]).strip()
                if not value:
                    continue
                if ds == primary and name not in b["keys"] and prior.setdefault(name, value) != value:
                    conflict[name] += 1
                actual = values.setdefault((ds, name), set())
                names[(ds, name)] = meta["columns"][name][2]
                if len(actual) < 501:
                    actual.add(value)
                samples.setdefault((ds, name), value)

    for part, meta in zip(dataset.get("parts", [dataset]), labels[primary]):
        fill(primary, part, meta)
    main = {k[1]: v for k, v in values.items() if len(v) <= 500}
    identity = {}
    for n, v in main.items():
        identity[n] = dict(
            header=names[primary, n], distinct=len(v), sample=samples[primary, n], vary_within_group=conflict[n]
        )
    for ds, spec in b["tables"].items():
        if ds == primary:
            continue
        for part, meta in zip(spec.get("parts", [spec]), labels[ds]):
            fill(ds, part, meta)
    links = {}
    for (ds, a), vals in values.items():
        if ds == primary or len(vals) > 500:
            continue
        matches = {n: len(m & vals) for n, m in main.items() if m & vals}
        if matches:
            links.setdefault(ds, {})[a] = {
                "label": names[ds, a],
                "distinct": len(vals),
                "sample": samples[ds, a],
                "overlap": matches,
            }
    return dict(fields=identity, matches=links)
