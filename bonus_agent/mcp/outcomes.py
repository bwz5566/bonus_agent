"""Project the user's goal, the actual formula graph and immutable sources into a bounded work view.

No inference about which column, policy, date, rate or rounding choice is correct.
The calculation engine remains the sole authority on execution.
"""

from collections import Counter
from graphlib import CycleError, TopologicalSorter
from bonus_agent.calculation_expression import metric_refs
from .calculator import encode

REQUIRED = {"period", "tables", "primary", "keys", "where", "metrics", "amount", "digits"}


def progress(draft, *, calculated=False, error=False):
    fields = draft.get("metrics") or {}
    amount = draft.get("amount")
    if isinstance(amount, str):
        amount = amount.removeprefix("M.")
    target = draft.get("target")
    missing = {k for k in (target, amount) if isinstance(k, str) and k not in fields}
    edges = {}
    broken = []
    for key, spec in fields.items():
        if isinstance(spec, dict):
            spec = spec.get("val")
        if (
            not isinstance(spec, list)
            or len(spec) != 3
            or not isinstance(spec[1], str)
            or len(spec[1]) > 5000
        ):
            broken.append(key)
            continue
        try:
            deps = set(metric_refs(spec[1]))
        except (SyntaxError, ValueError, RecursionError):
            broken.append(key)
            continue
        edges[key] = deps
        missing.update(deps - fields.keys())
    cycles = []
    # Obtain independent cycle witnesses. Never discard the original draft.
    graph = edges.copy()
    while graph and len(cycles) < 10:
        try:
            TopologicalSorter(graph).prepare()
            break
        except CycleError as exc:
            witness = exc.args[1][:-1]
            cycles.append(witness)
            for node in witness:
                graph.pop(node, None)
    missing_fields = sorted(REQUIRED - draft.keys())
    intermediate = bool(target and amount != target)
    if error or broken or cycles:
        stage = "repair"
    elif not draft.get("tables"):
        stage = "bind"
    elif missing_fields or missing or intermediate:
        stage = "compose"
    elif not target:
        stage = "identify"
    elif calculated:
        stage = "verify"
    else:
        stage = "execute"
    return dict(
        stage=stage,
        target=target,
        amount=amount,
        intermediate=intermediate,
        missing_fields=missing_fields,
        missing_metrics=sorted(missing),
        invalid_metrics=sorted(broken),
        cycles=cycles,
    )


def catalog(store, paper, limit=48000, *, visible_pages=()):
    """Preserve full small documents and numbered table headers. Never imply full coverage of samples."""
    # Only subtract blocks actually visible in this exact view, never merely read in the past.
    # The encoded block includes physical location, kind, and unmodified text or table cells.
    visible = Counter(
        (page["source"], page["source_id"], encode(row))
        for page in visible_pages
        if isinstance(page.get("source"), str)
        and page["source"] in paper["sources"]
        and paper["sources"][page["source"]] == page.get("source_id")
        and page.get("status") != "invalid"
        and not page.get("sheet")
        for row in page["items"]
    )
    budget = limit
    result = {}
    for code, sid in paper["sources"].items():
        if budget < 512:
            break
        if not paper["files"][code]["sheets"]:
            continue
        raw = store.source(sid)
        if "blocks" in raw:
            continue
        sheets = {}
        for name, rows in raw["sheets"].items():
            if budget < 512:
                break
            first = rows[0] if rows else []
            headings = [[n, cell] for n, cell in enumerate(first, 1) if cell not in (None, "")]
            entry = dict(rows=len(rows), first_row=headings)
            if len(rows) <= 32:
                entry = dict(rows=len(rows), values=rows)
            if len(encode(entry)) > min(6000, budget - 128):
                entry = dict(rows=len(rows), first_row=headings)
            if len(encode(entry)) > min(6000, budget - 128):
                continue
            entry["complete"] = "values" in entry or len(rows) <= 1
            budget -= len(encode(entry)) + len(encode(name)) + 16
            sheets[name] = entry
        if sheets:
            result[code] = dict(
                sheets=sheets,
                complete=len(sheets) == len(raw["sheets"])
                and all(row["complete"] for row in sheets.values()),
            )
    for code, meta in paper["files"].items():
        if not meta.get("blocks") or budget < 512:
            continue
        raw = store.source(paper["sources"][code])
        rows = []
        used = 180
        reused = 0
        for block in raw["blocks"]:
            key = (code, paper["sources"][code], encode(block))
            if visible[key]:
                reused += 1
                visible[key] -= 1
                continue
            used += len(key[2]) + 1
            if used > budget:
                break
            rows.append(block)
        cursor = len(rows) + reused
        data = dict(
            text=rows,
            already_visible=reused,
            complete=cursor == len(raw["blocks"]) and not raw["images"],
            image_count=len(raw["images"]),
            next_offset=cursor if cursor < len(raw["blocks"]) else None,
        )
        result[code] = data
        budget -= len(encode(data)) + 16
    return result
