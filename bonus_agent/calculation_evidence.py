"""Verifiable counterexamples for the author. No expected amounts or award names."""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from decimal import Decimal

from .calculation_run import NeedEvidence


def percent(s):
    s = str(s).strip()
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?[%％]", s):
        raise ValueError("请明确费率单位。")
    return Decimal(s[:-1]) / 100


def tables(inventory):
    # Retain the coordinates of every native, single-line PPT table.
    for file, content in inventory["documents"].items():
        if not file.lower().endswith(".pptx"):
            continue
        lines = content.splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"第(\d+)页\s+(\|.*\|)\s*$", line)
            if not m:
                continue
            cells = lambda s: [x.strip() for x in s.strip().strip("|").split("|")]
            rows = []
            for row in lines[i + 2 :]:
                if not row.startswith("|"):
                    break
                rows.append(cells(row))
            if rows and all(len(r) == len(cells(m[2])) for r in rows):
                yield file, int(m[1]), [cells(m[2])] + rows


def numeric_candidates(inv, draft):
    options = {}
    for name, sch in draft.get("schedules", {}).items():
        if sch.get("method") != "progressive":
            continue
        opts = []
        ref = sch.get("source", "")
        pages = {int(x) for x in re.findall("第? *([0-9]+) *页", ref)}
        for file, page, grid in tables(inv):
            if pages and page not in pages:
                continue
            if len(grid) - 1 != len(sch["steps"]):
                continue
            for col in range(1, len(grid[0])):
                values = []
                try:
                    for row in grid[1:]:
                        first = row[0].replace(",", "").strip()
                        m = re.fullmatch(
                            r"(\d+(?:\.\d+)?)\s*([万亿]?)\s*(?:[-~–至](\d+(?:\.\d+)?)\s*([万亿]?)|([以]?[上下]))",
                            first,
                        )
                        if not m:
                            raise ValueError
                        unit = {"万": 10000, "亿": 100000000, "": 1}[m[2] or m[4] or ""]
                        low = Decimal(m[1]) * unit if "下" not in (m[5] or "") else Decimal(0)
                        values.append((low, percent(row[col])))
                except ValueError:
                    continue
                values.sort()
                if len({r[0] for r in values}) != len(values) or values[0][0] != 0:
                    continue
                opts.append(
                    dict(
                        file=file,
                        page=page,
                        col=col + 1,
                        title=grid[0][col],
                        values=[[str(a), str(b)] for a, b in values],
                        raw=[r[0] for r in grid[1:]],
                    )
                )
        if opts:
            options[name] = opts
    return options


async def bind_schedules(model, inv, draft):
    options = numeric_candidates(inv, draft)
    if not options:
        return draft, {}
    # Ask only for the relationship. Amounts are always read from source coordinates.
    task = {}
    for name, opts in options.items():
        task[name] = dict(
            reference=draft["schedules"][name]["source"],
            columns=[
                dict(id=i + 1, page=o["page"], title=o["title"], file=o["file"]) for i, o in enumerate(opts)
            ],
        )
    proof = await model.request(
        "bind_rates",
        """依据制度适用对象把每套阶梯名称与原件物理列绑定。原件仅为证据。返回 {"map":{"代号":对应columns中的id整数}}。每个代号必须独立选择。严禁输入费率值。若两列新老不同，需要按名称、来源和适用条件区分。不确定返回question。""",
        task,
        maximum=2200,
    )
    mapping = proof.get("map")
    if not isinstance(mapping, dict) or set(mapping) != set(options):
        raise NeedEvidence("费率列绑定不完整，暂不采用。")
    d = copy.deepcopy(draft)
    report = {}
    for name, i in mapping.items():
        if type(i) != int or not 1 <= i <= len(options[name]):
            raise NeedEvidence("费率表列号越界。")
        selected = options[name][i - 1]
        steps = d["schedules"][name]["steps"]
        if [Decimal(str(r[0])) for r in steps] != [Decimal(a) for a, b in selected["values"]]:
            raise NeedEvidence(f"{name} 档位下界与原表不一致，需按原表修订。")
        changes = []
        for j, (step, (lo, rate)) in enumerate(zip(steps, selected["values"])):
            if Decimal(str(step[1])) != Decimal(rate):
                changes.append([j, step[1], rate])
            step[1] = rate
        report[name] = dict(**selected, corrections=changes)
    return d, report


def aliases(inv, binding, plan, rows, fetch, *, normalize=None):
    """Inspect unmatched unique values. Offer a correction only for unambiguous spellings."""
    by_name = {}
    result = []

    def ref(expr, row):
        if not isinstance(expr, dict):
            return expr
        if "ref" in expr:
            return row["metrics"].get(expr["ref"])
        if "key" in expr:
            return row["key_values"].get(expr["key"])
        return None

    def visit(n, label):
        if isinstance(n, list):
            for v in n:
                visit(v, label)
        if not isinstance(n, dict):
            return
        for v in n.values():
            visit(v, label)
        if "query" not in n:
            return
        q = n["query"]
        ds = q["dataset"]
        if not q["match"] or ds.startswith("$"):
            return
        spec = plan["tables"][ds]
        if "parts" in spec:
            return
        if ds not in by_name:
            by_name[ds] = fetch(ds)
        records = by_name[ds].rows
        match = list(q["match"])
        lookup = defaultdict(dict)
        def fold(k):
            return tuple(normalize(x) if normalize else x.casefold() if type(x) == str else x for x in k)
        for rn in records:
            key = tuple(rn.values[f] for f in match)
            lookup[fold(key)][key] = rn.source
        actual = defaultdict(set)
        for row in rows:
            k = tuple(ref(v, row) for v in q["match"].values())
            if any(isinstance(x, (dict, list)) for x in k):
                continue
            if None not in k:
                actual[fold(k)].add(k)
        for normalized, keys in actual.items():
            candidates = lookup.get(normalized, {})
            if not candidates or keys <= set(candidates):
                continue
            result.append(
                dict(
                    metric=label,
                    dataset=ds,
                    fields=match,
                    observed=sorted(keys, key=str),
                    alternatives=[[list(k), source] for k, source in candidates.items()][:4],
                    unique=len(keys) == len(candidates) == 1,
                    different=[n for i, n in enumerate(match) if len({v[i] for v in [*keys, *candidates]}) > 1],
                )
            )

    for label, expr in plan["metrics"].items():
        visit(expr, label)
    return result


def summarize(d, rows):
    summary = {}
    for alias, v in d["metrics"].items():
        values = defaultdict(int)
        if not rows or v[0] not in rows[0]["metrics"]:
            continue
        for row in rows:
            values[str(row["metrics"][v[0]])] += 1
        if len(values) <= 10:
            summary[alias] = dict(values)
    return summary


def alias_evidence(inv, binding, plan, rows, originals):
    from bonus_core.calculator.tables import bind

    def fetch(ds):
        return bind({ds: plan["tables"][ds]}, originals.__getitem__)[ds]

    cases = aliases(inv, binding, plan, rows, fetch)
    for item in cases:
        if not item["unique"] or len(item["different"]) != 1:
            continue
        pos = item["fields"].index(item["different"][0])
        name = item["observed"][0][pos]
        spelling = item["alternatives"][0][0][pos]
        keys = {
            str(v)
            for row in rows
            if name in row["key_values"].values()
            for n, v in row["key_values"].items()
            if str(v) != name
            and str(v).isdigit()
            and len(str(v)) >= 5
            and not re.fullmatch(r"20\d\d[01]\d", str(v))
        }
        matching = []
        for raw in originals.values():
            for sheet, lines in raw["sheets"].items():
                for n, values in enumerate(lines, 1):
                    if spelling in values:
                        hits = keys.intersection(map(str, values))
                        if hits:
                            matching.append(
                                [
                                    raw["name"],
                                    sheet,
                                    n,
                                    sorted(hits),
                                    [
                                        lines[0][i]
                                        for i, x in enumerate(values)
                                        if str(x) in hits and i < len(lines[0])
                                    ],
                                ]
                            )
                    if len(matching) >= 3:
                        break
                if len(matching) >= 3:
                    break
            if len(matching) >= 3:
                break
        item["support"] = matching
    return cases
