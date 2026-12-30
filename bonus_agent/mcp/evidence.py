"""Evidence from actual query traces. Never silently rewrite a business key or missing value."""

from collections import Counter, defaultdict, deque
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re
import unicodedata

from bonus_core.calculator.tables import require
from bonus_core.engine.adaptive import canonical_expression
from ..calculation_evidence import aliases
from .calculator import digest, encode


def resolve_name(root, field):
    if not isinstance(field, str):
        return field
    if field.startswith("M."):
        code = field[2:]
        aliases = root.get("aliases", {})
        metrics = root["plan"]["metrics"]
        if code in aliases or code in metrics:
            require(
                field not in metrics and field not in aliases,
                f"{field} 与已有名称冲突，请直接用无歧义的指标名。",
            )
            field = code
    label = root.get("aliases", {}).get(field, field)
    require(
        label == field or field not in root["plan"]["metrics"],
        f"{field} 同时是其他指标的显示名，请改用无歧义的代号。",
    )
    return label


def resolve_refs(root, value):
    """Only rewrite expression nodes. Table columns, keys and evidence are separate namespaces."""
    if isinstance(value, list):
        return [resolve_refs(root, x) for x in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"ref"}:
        return {"ref": resolve_name(root, value["ref"])}
    return {k: v if k == "tables" else resolve_refs(root, v) for k, v in value.items()}


def resolve_allocation(root, allocation):
    from ..calculation_expression import expression
    from copy import deepcopy

    result = resolve_refs(root, deepcopy(allocation))
    require(isinstance(result.get("tables", {}), dict), "allocation.tables 应按表代号声明列。")

    def normalize(table, path):
        require(isinstance(table, dict), f"{path} 需要对象。")
        if "parts" in table:
            require(isinstance(table["parts"], list), f"{path}.parts 需要表数组。")
            for i, p in enumerate(table["parts"]):
                normalize(p, f"{path}.parts[{i}]")
            return
        fields = table.get("fields", {})
        require(isinstance(fields, dict), f"{path}.fields 必须是列代号到列定义的对象。")
        for k, v in fields.items():
            if isinstance(v, list):
                require(
                    len(v) == 2 and type(v[0]) is int and v[0] > 0 and isinstance(v[1], str),
                    f"{path}.fields.{k} 需要 [列号,类型]，例如 [2,'text']。",
                )
                fields[k] = dict(column=v[0], kind=v[1])
            else:
                require(isinstance(v, (str, dict)), f"{path}.fields.{k} 需要类型或含 column、kind 的列定义。")

    for k, table in result.get("tables", {}).items():
        normalize(table, f"allocation.tables.{k}")
    require(isinstance(result.get("roles", {}), dict), "allocation.roles 需要角色代号到规则的映射。")
    for role in result.get("roles", {}).values():
        if not isinstance(role, dict):
            continue
        if isinstance(role.get("rate"), str):
            role["rate"] = resolve_refs(root, expression(role["rate"]))
        rec = role.get("recipients")
        if not isinstance(rec, dict):
            continue
        # Explicit pairs already bind all columns. Rows is only valid for a single pair.
        if rec.get("kind") == "rows" and isinstance(rec.get("pairs"), list) and len(rec["pairs"]) > 1:
            rec["kind"] = "columns"
        for k in ("where", "default_share"):
            if isinstance(rec.get(k), str):
                rec[k] = resolve_refs(root, expression(rec[k]))
        if isinstance(rec.get("match"), dict):
            for field, value in rec["match"].items():
                if isinstance(value, str) and value.startswith(("K.", "M.")):
                    rec["match"][field] = resolve_refs(root, expression(value))
    return result


def ready(state):
    review = state["summary"].get("review", {})
    require(
        not review.get("open"), "本次试算的汇总范围、关联键或期间仍需核对。请先查 review.open，再重新试算。"
    )
    if "scope_checked" not in state and "basis" in state:
        require(
            not repeated_sums(state["plan"], state["basis"], state.get("aliases", {})),
            "旧试算中不同组重复汇总了同一批明细，请使用原方案重新试算并核实汇总范围。",
        )


def candidate(x):
    """A search index, not an identity rule. Includes numeric text but never unifies stored IDs."""
    if x is None or isinstance(x, bool):
        return (type(x).__name__, x)
    value = " ".join(unicodedata.normalize("NFKC", str(x)).split()).casefold()
    if re.fullmatch(r"[0-9]+(?:[.]0+)?", value):
        return ("numeric", value.split(".")[0].lstrip("0") or "0")
    return ("text", value)


def month(value):
    if isinstance(value, date):
        return value.strftime("%Y%m")
    match = re.fullmatch(r"((?:19|20)[0-9]{2})[-/]?(0[1-9]|1[012])(?:[-/][0-3][0-9](?:[ T].*)?)?", str(value))
    return "".join(match.groups()) if match else None


def calendars(store, paper, end):
    """Show actual months and positions, never assert that alternative rows are equivalent."""
    for code, sid in paper["sources"].items():
        if not paper["files"][code]["sheets"]:
            continue
        for sheet, lines in store.source(sid)["sheets"].items():
            found = defaultdict(set)
            for row in lines:
                for pos, value in enumerate(row, 1):
                    if value is None or not str(value).startswith(("19", "20")):
                        continue
                    m = month(value)
                    if m and m <= end:
                        found[pos].add(m)
            for pos, seen in found.items():
                if len(seen) > 1:
                    yield dict(
                        source=code,
                        sheet=sheet,
                        column=pos,
                        header=str(lines[0][pos - 1])[:48] if pos <= len(lines[0]) else "",
                        months=sorted(seen),
                    )


def period_index(store, paper):
    """Use the standalone planner's whole-column period proof before choosing tables."""
    from ..calculation_materials import profile
    from ..calculation_planner import period_context

    sheets = {}
    for code, sid in paper["sources"].items():
        if paper["files"][code]["sheets"]:
            for sheet, rows in store.source(sid)["sheets"].items():
                if rows:
                    sheets[code + "/" + sheet] = profile(rows)
    return period_context({"sheets": sheets})


def _fields(expr):
    if isinstance(expr, list):
        for v in expr:
            yield from _fields(v)
    if isinstance(expr, dict):
        if "field" in expr:
            yield expr["field"]
        for v in expr.values():
            yield from _fields(v)


def _period_issue(program, q, metric):
    ds = q["dataset"]
    dataset = program.inputs.datasets[program.population["dataset"] if ds.startswith("$") else ds]
    where = q.get("where")
    fields = set(_fields(where))
    if q["aggregate"] == "count_distinct":
        fields.update(_fields(q["value"]))
    for col in sorted(fields):
        if dataset.fields[col]["kind"] not in ("date", "month"):
            continue
        periods = sorted({s for r in dataset.rows if (s := month(r.values[col]))})
        if not periods:
            continue
        end = program.period.end.strftime("%Y%m")
        ranges = []

        def visit(x):
            if not isinstance(x, dict):
                return
            args = x.get("args", [])
            if x.get("op") in ("ge", "gt", "le", "lt") and len(args) == 2 and {"field": col} in args:
                other = args[1] if args[0] == {"field": col} else args[0]
                if isinstance(other, dict) and "period" in other:
                    other = program._period(other["period"])
                s = month(other)
                if s:
                    ranges.append(s)
            for a in args:
                visit(a)

        visit(where)
        if not ranges and q["aggregate"] != "count_distinct":
            continue
        if len(set(ranges)) == 1 and len(ranges) > 1:
            continue
        start = min(ranges) if ranges else program.period.start.strftime("%Y%m")
        if len(set(ranges)) >= 2:
            end = max(ranges)
        holes = []
        if start < end and (len(set(ranges)) >= 2 or q["aggregate"] == "count_distinct"):
            for year in range(int(start[:4]), int(end[:4]) + 1):
                for index in range(1, 13):
                    slot = f"{year:04d}{index:02d}"
                    if start <= slot <= end and slot not in periods:
                        holes.append(slot)
        if (
            holes
            or (start < periods[0] and start < end)
            or (len(periods) == 1 and q["aggregate"] == "count_distinct")
        ):
            yield dict(
                metric=metric,
                dataset=ds,
                field=col,
                observed=periods[:24],
                start=start,
                end=end,
                missing_months=holes[:24],
                explicit=bool(ranges and min(ranges) < periods[0]),
            )


def _amount_paths(plan, roots):
    """Follow additive inputs, not thresholds, denominators or weighted shares."""
    paths = {}
    additive_queries = defaultdict(list)
    seen = set()
    stack = deque((root, [root]) for root in roots)
    while stack:
        name, path = stack.popleft()
        if name in seen:
            continue
        seen.add(name)
        terms = [canonical_expression(plan["metrics"][name], plan["period"])]
        while terms:
            expr = terms.pop()
            if not isinstance(expr, dict):
                continue
            if "ref" in expr:
                dep = expr["ref"]
                stack.append((dep, path + [dep]))
            elif "query" in expr:
                q = expr["query"]
                if q["aggregate"] == "sum" and q["dataset"] in ("$population", plan["population"]["dataset"]):
                    paths.setdefault(name, path)
                    additive_queries[name].append(q)
            elif "op" in expr:
                args = expr["args"]
                if expr["op"] in ("add", "sub"):
                    terms.extend(args)
                elif expr["op"] in ("round", "neg", "abs"):
                    terms.append(args[0])
                elif expr["op"] == "mul":
                    # A group-specific weight can intentionally apportion a common pool.
                    factors = [a for a in args if isinstance(a, dict) and "num" not in a]
                    if len(factors) == 1:
                        terms.extend(factors)
    return paths, additive_queries


def _group_candidate(plan, basis, metric, item, codes):
    """Look for an existing exact sibling, never manufacture or activate a formula."""
    query = plan["metrics"][metric].get("query")
    if not query or query["dataset"] != "$population" or query.get("match") or "where" in query:
        return None
    sibling = {"query": dict(query, dataset="$project")}
    matches = [name for name, expr in plan["metrics"].items() if expr == sibling]
    if len(matches) != 1:
        return None
    other = matches[0]

    def contributions(trace):
        # Never accept offsetting row differences just because totals happen to agree.
        return ((v["source"], Decimal(str(v["value"]))) for v in trace["items"])

    remaining = Counter(contributions(item))
    if not remaining:
        return None
    selected = Counter(item["rows"])
    with localcontext() as ctx:
        ctx.prec = 200
        total = Decimal(0)
        for row in basis["projects"].values():
            refs = [ref["id"] for ref in row["traces"][other] if ref["kind"] == "query_ref"]
            if len(refs) != 1 or row["metrics"][other] is None:
                return None
            trace = basis["trace_pool"][refs[0]]
            if trace["dataset"] != "$project" or trace["aggregate"] != "sum":
                return None
            remaining.subtract(contributions(trace))
            selected.subtract(trace["rows"])
            total += Decimal(str(row["metrics"][other]))
        # The engine rounds intermediate Decimal operations at a finite precision.
        # Check identical contributions first, then the actual summary precision.
        unit = Decimal(1).scaleb(-plan["digits"])
        if (
            any(selected.values())
            or any(remaining.values())
            or (
                total.quantize(unit, rounding=ROUND_HALF_UP)
                != Decimal(str(item["result"])).quantize(unit, rounding=ROUND_HALF_UP)
            )
        ):
            return None
    return dict(
        metric=other,
        metric_code=codes.get(other, other),
        sum=str(total),
        groups=len(basis["projects"]),
        source_rows=item["selected"],
        note="该指标除统计范围外公式相同，原行、取值和出现次数完全一致，按汇总精度金额相符。仅供核对，未替换公式。",
    )


def repeated_sums(plan, basis, aliases, *, roots=None):
    """Same nonzero SUM trace including source locations, query, values and result.

    Identical amounts alone are never evidence. Retain only two example keys.
    """
    if len(basis["projects"]) < 2:
        return []
    if roots is None:
        roots = [plan[k] for k in ("amount", "gross", "net") if k in plan] + list(plan.get("holds", {}))
    paths, additive_queries = _amount_paths(plan, roots)
    if not paths:
        return []
    codes = {v: k for k, v in aliases.items()}
    pool = basis["trace_pool"]
    counts = Counter()
    examples = defaultdict(list)
    for row in basis["projects"].values():
        for name in paths:
            trace_ids = {ref["id"] for ref in row["traces"][name] if ref["kind"] == "query_ref"}
            for tid in sorted(trace_ids):
                q = pool[tid]
                if (
                    q["dataset"] not in ("$population", plan["population"]["dataset"])
                    or q["aggregate"] != "sum"
                    or q["query"] not in additive_queries[name]
                    or not q["selected"]
                    or q["result"] is None
                    or Decimal(str(q["result"])) == 0
                ):
                    continue
                pair = name, tid
                counts[pair] += 1
                if len(examples[pair]) < 2:
                    examples[pair].append(row["key"][:200])
    # Bound diagnostics by formula count even when thousands of subtotals repeat.
    issues = {}
    for (name, tid), n in counts.most_common():
        if n < 2:
            break
        if name in issues:
            issues[name]["repeated_buckets"] += 1
            continue
        item = pool[tid]
        issues[name] = dict(
            kind="repeated_scope",
            metric=name,
            metric_code=codes.get(name, name),
            path=paths[name],
            dataset=item["dataset"],
            keys=basis["key_fields"],
            groups=n,
            selected=item["selected"],
            sample_rows=item["rows"][:2],
            examples=examples[name, tid],
            value=str(item["result"]),
            repeated_buckets=1,
            message=f"指标「{name}」在 {n} 个组都对相同的 {item['selected']} 行求和，每组均取到 {item['result']}。汇总时会重复计入，请先核对分组和公式。",
            next_check="每组只算本组用 $project。整批只算一次用 keys=[]。按更大范围分摊时核对完整匹配键和各组权重。不可按同金额去重或直接除以组数。",
        )
        alternative = _group_candidate(plan, basis, name, item, codes)
        if alternative:
            issues[name]["group_candidate"] = alternative
    return list(issues.values())


def inspect_relations(store, program, basis, plan, paper, *, resolutions=None):
    """Keep the read-only trial available. Surface matched variants before accepting fallbacks."""
    codes = {k: v[0] for k, v in paper["draft"]["metrics"].items()} if paper else {}
    issues = repeated_sums(plan, basis, codes)
    if paper is None:
        return _review(issues, [], {}, plan, resolutions or {})
    missing = defaultdict(Counter)
    samples = {}
    queries = {}
    for row in basis["projects"].values():
        for metric, entries in row["traces"].items():
            for ref in entries:
                if ref["kind"] != "query_ref":
                    continue
                t = basis["trace_pool"][ref["id"]]
                q = t["query"]
                ds = q["dataset"]
                key = (metric, ds)
                queries[(metric, encode(q))] = q
                if ds.startswith("$") or not q.get("match") or t["numeric_or_values"]:
                    continue
                if t["selected"] and q["aggregate"] in ("count", "exists"):
                    continue
                missing[key]["empty_values" if t["selected"] else "no_rows"] += 1
                samples.setdefault(key, row["key"][:200])
    rows = list(basis["projects"].values())
    if missing:
        # Reuse the compiler's candidate search; only consider actual empty lookups.
        subset = dict(plan, metrics={k: plan["metrics"][k] for k, _ in missing})
        candidates = aliases({}, {}, subset, rows, program.inputs.datasets.__getitem__, normalize=candidate)
        seen = set()
        for item in candidates:
            key = (item["metric"], item["dataset"])
            if key not in missing:
                continue
            signature = encode(item)
            if signature in seen:
                continue
            seen.add(signature)
            item["observed"] = item["observed"][:4]
            issues.append(dict(kind="key_variant", **item))
    spans = {}
    for (metric, _), q in queries.items():
        for problem in _period_issue(program, q, metric):
            spans.setdefault(
                (problem["dataset"], problem["field"], problem["start"], problem["end"]), problem
            )
    if spans:
        evidence = list(calendars(store, paper, program.period.end.strftime("%Y%m")))
        for span in spans.values():
            alternatives = []
            for col in evidence:
                earlier = [
                    m
                    for m in col["months"]
                    if m < span["observed"][0]
                    and (m >= span["start"] if span["explicit"] else m[:4] == span["end"][:4])
                ]
                if earlier:
                    active = [m for m in col["months"] if m >= min(span["start"], span["end"][:4] + "01")]
                    alternatives.append(dict(col, months=active[-24:]))
            if span["explicit"] or alternatives or span["missing_months"]:
                issues.append(
                    dict(
                        kind="period_range",
                        **span,
                        alternatives=sorted(
                            alternatives, key=lambda c: (-int(span["end"] in c["months"]), -len(c["months"]))
                        )[:6],
                    )
                )
    if not missing and not issues:
        return {}
    absent = [
        dict(metric=m, dataset=d, count=sum(z.values()), example=samples[m, d], **z)
        for (m, d), z in missing.items()
    ]
    return _review(issues, absent, paper["sources"], plan, paper["draft"].get("resolutions", {}))


def _review(issues, absent, sources, plan, resolutions):
    if not issues and not absent:
        return {}
    scope = digest(encode([sources, plan]))
    opened = []
    resolved = []
    for issue in issues:
        key = digest(encode([scope, issue]))[:20]
        reply = resolutions.get(key)
        if (
            isinstance(reply, dict)
            and reply.get("action") == "keep"
            and isinstance(reply.get("evidence"), str)
            and reply["evidence"].strip()
        ):
            resolved.append(dict(issue, id=key, evidence=reply["evidence"][:500]))
        else:
            opened.append(dict(issue, id=key))
    return dict(absent=absent[:12], open=opened[:10], count=len(opened), resolved=resolved[:10])
