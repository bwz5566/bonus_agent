"""Read-only coverage of same-heading keys on the detail side of a check.

Use the compiler's actual population and selected records. Matching more keys
does not authorize a change to a column or a new reverse foreign key.
"""
from decimal import localcontext

from openpyxl.utils import column_index_from_string, get_column_letter

from bonus_agent.adaptive_sources import convert_value
from bonus_agent.commission_sources import ChainError, unresolved
from bonus_core.engine.adaptive import Context, ProgramError


def _comparisons(expr):
    if not isinstance(expr, dict):
        return
    if expr.get("op") == "and":
        for arg in expr["args"]:
            yield from _comparisons(arg)
    elif expr.get("op") == "eq" and len(expr["args"]) == 2:
        left, right = [a.get("query", {}) if isinstance(a, dict) else {} for a in expr["args"]]
        if right.get("dataset") == "$project":
            left, right = right, left
        if (left.get("dataset") == "$project" and not left.get("match") and
                left.get("aggregate") == right.get("aggregate") == "unique" and
                right.get("empty") == "error" and right.get("nulls") == "error"):
            yield left, right


def _independent(expr, field):
    if isinstance(expr, list):
        return all(_independent(x, field) for x in expr)
    if not isinstance(expr, dict):
        return True
    if "op" in expr:
        return _independent(expr["args"], field)
    return set(expr) == {"field"} and expr["field"] != field


def _alternates(sheet, source, col):
    label = sheet.header_label(source, column_index_from_string(col), verify=True)
    if not isinstance(label, str) or not label.strip():
        return {}
    matches = {get_column_letter(i): i for i, h in enumerate(sheet.header_values(source), 1)
               if isinstance(h, str) and h.strip() == label.strip()}
    if (not 2 <= len(matches) <= 8 or col not in matches or
            any(str(sheet.header_label(source, i, verify=True)).strip() != label.strip()
                for i in matches.values())):
        return {}
    return matches


def _matches_object(program, original, query, group, records):
    # Only the selected detail rows change. Both queries run uncached on
    # their own record sets. A full new binding and audit are still required.
    trial = {**query, "dataset": "$project", "match": {}}
    trial.pop("where", None)
    try:
        for exact in (False, True):
            expected = program.query(original, Context(project_rows=tuple(group)), exact=exact)
            actual = program.query(trial, Context(project_rows=tuple(records)), exact=exact)
            if expected is None or type(expected) is not type(actual) or expected != actual:
                return False
    except (ProgramError, TypeError, ValueError, LookupError, ArithmeticError):
        return False
    return True


def _measure(program, original, query, sheet, fields, spec, field, col, options, groups, error):
    primary = groups.keys()
    failed = None
    if (error is not None and _independent(query["value"], field)
            and _independent(original["value"], None) and _independent(original.get("where"), None)):
        failed = tuple(error.details["match_values"][f] for f in fields)
    matches = {key: [] for key in options}
    rows = {key: set() for key in options}
    changes = dict.fromkeys(options, 0)
    examples = []
    prefix = f"{sheet.file}/{sheet.name}!"
    index = fields.index(field)
    # With a row-local filter, omitting only match lets us see unmatched
    # records too. Reject disagreements between the two numeric paths.
    scan = {**query, "match": {}}
    count = 0
    for a, b in zip(program.selected_rows(scan, Context()),
                    program.selected_rows(scan, Context(), exact=True), strict=True):
        record = a[0]
        suffix = record.source.removeprefix(prefix)
        if record is not b[0] or suffix == record.source or not suffix.isdecimal():
            return None
        n = int(suffix)
        if record.cells.get(field) != f"{prefix}{col}{n}":
            return None
        current = tuple(record.values[name] for name in fields)
        if any(v is None or v == "" for v in current):
            return None
        count += 1
        for column, i in options.items():
            # Do not evaluate an alternative formula or infer a merged key.
            if (sheet.merge_anchor(n, i) != (n, i) or
                    unresolved(sheet.rows[n - 1][i - 1])):
                return None
            value = convert_value(sheet.literal(n, i, display=spec["kind"] == "id"),
                                  spec, location=f"{prefix}{column}{n}")
            if value is None or value == "" or column == col and value != current[index]:
                return None
            alt = (*current[:index], value, *current[index + 1:])
            rows[column].add(alt)
            if alt == failed:
                matches[column].append(record)
            if alt != current:
                changes[column] += 1
                if len(examples) < 2:
                    examples.append({"row": n, "other": column, "selected_in_primary": current in primary,
                                     "other_in_primary": alt in primary})
    if not examples:
        return None
    resolved = []
    if failed in groups:
        resolved = [c for c in options if c != col and matches[c]
                    and _matches_object(program, original, query, groups[failed], matches[c])]
    return {"sheet": sheet.id, "dataset": query["dataset"], "field": field,
            **({"matching_on_failed_object": resolved} if failed is not None else {}),
            "primary_field": program.keys[index], "selected": col, "primary_keys": len(primary),
            "selected_rows": count, "filtered": "where" in query,
            "columns": {c: {"matched": len(keys & primary), "missing": len(primary - keys),
                            "extra": len(keys - primary), "different_rows": changes[c]}
                        for c, keys in rows.items()},
            "examples": examples, "review_only": True}


def _candidates(program, datasets, catalog, query):
    ds = datasets.get(query["dataset"])
    if not ds or len(ds["sources"]) != 1 or ds["grain"]["kind"] != "detail":
        return
    source = ds["sources"][0]
    if source.get("unpivot") or query["dataset"] == program.population["dataset"]:
        return
    match = query["match"]
    reverse = {v["key"]: f for f, v in match.items() if isinstance(v, dict) and set(v) == {"key"}}
    if len(reverse) != len(match) or set(reverse) != set(program.keys):
        return
    fields = [reverse[key] for key in program.keys]
    sheet = catalog.sheet(source)
    for field in fields:
        spec = ds["fields"][field]
        col = source["columns"].get(field)
        if (not isinstance(col, str) or spec["kind"] not in ("id", "text")
                or not _independent(query.get("where"), field)):
            continue
        options = _alternates(sheet, source, col)
        if options:
            yield sheet, fields, spec, field, col, options


def _full_pairs(expr):
    """Yield only direct equality comparisons. Keep OR, NOT and nested logic untouched."""
    if isinstance(expr, dict) and expr.get("op") == "and":
        for child in expr.get("args", []):
            yield from _full_pairs(child)
    elif isinstance(expr, dict) and expr.get("op") == "eq" and len(expr.get("args", [])) == 2:
        a, b = expr["args"]
        if isinstance(a, dict) and isinstance(b, dict) and "query" in a and "query" in b:
            yield a["query"], b["query"]


def _scope_trial(program, error):
    """Show the author whether current-object scope alone resolves this conflict.

    Do not rewrite a submitted formula. Explicit whole-table queries can be
    legitimate. Require the opposite query to bind every primary dimension.
    """
    from copy import copy

    query = error.details.get("query") or {}
    if (error.details.get("failure_code") != "lookup_duplicate" or query.get("match") != {}
            or query.get("dataset") != program.population["dataset"] or not program.keys
            or not _independent(query.get("where"), None)
            or not _independent(query.get("value"), None)):
        return
    candidates = [b if a == query else a for check in program.checks if check["id"] == error.metric
                  for a, b in _full_pairs(check["expr"]) if a == query or b == query]
    if len(candidates) != 1:
        return
    other, = candidates
    matches = other.get("match", {})
    if (other.get("dataset") in ("$project", "$population", query["dataset"])
            or len(matches) != len(program.keys)
            or not all(isinstance(v, dict) and set(v) == {"key"} for v in matches.values())
            or {v["key"] for v in matches.values()} != set(program.keys)
            or not all(q.get("aggregate") == "unique" and q.get("empty") == "error"
                       and q.get("nulls") == "error" for q in (query, other))):
        return
    probe = copy(program)
    probe._index, probe._query_cache = {}, {}
    groups = probe.prepare_population()[0]
    if len(groups) < 2:
        return
    scoped = dict(query, dataset="$project")
    for key, rows in groups.items():
        for exact in (False, True):
            ctx = Context(keys=dict(zip(program.keys, key, strict=True)), project_rows=tuple(rows))
            a = probe.query(scoped, ctx, exact=exact)
            b = probe.query(other, ctx, exact=exact)
            if a is None or type(a) is not type(b) or a != b:
                return
    return dict(check=error.metric, dataset=query["dataset"], primary_keys=list(program.keys),
                trial_dataset="$project", verified_objects=len(groups), review_only=True)


def explain_reference_failure(catalog, datasets, rules, program, error):
    from bonus_agent.reference_conflicts import exclusion_evidence

    details = error.details
    if details.get("failure_code") in ("lookup_empty", "lookup_duplicate"):
        if observed := reference_key_evidence(catalog, datasets, program, error):
            details["reference_key_evidence"] = observed
        try:
            with localcontext() as precision:
                precision.prec = 40
                if trial := _scope_trial(program, error):
                    details["object_scope_trial"] = trial
        except (ChainError, ProgramError, TypeError, ValueError, LookupError, ArithmeticError):
            # Keep the original error, including a real data conflict.
            pass
    if details.get("conflict_examples"):
        if evidence := exclusion_evidence(catalog, datasets, rules, error):
            details["reference_exclusion_evidence"] = evidence


def actionable_lookup_evidence(details):
    """Do not pay for a local rewrite when the underlying conflict remains."""
    if details.get("failure_code") not in ("lookup_empty", "lookup_duplicate"):
        return False
    if details.get("object_scope_trial"):
        return True
    for item in details.get("reference_key_evidence", []):
        columns = item["columns"]
        if any(columns[c]["missing"] <= columns[item["selected"]]["missing"]
               for c in item.get("matching_on_failed_object", [])):
            return True
    trials = (details.get("reference_exclusion_evidence") or {}).get("possible_scope_rules", [])
    return any(t["nonzero_rows"] and t["distinct_values_on_nonzero_rows"] == 1 for t in trials)


def reference_key_evidence(catalog, datasets, program, error=None):
    """Only measure the actual failing lookup, or verified checks on success."""
    result = []
    seen = set()
    primary = None
    with localcontext() as precision:
        precision.prec = 40
        for check in program.checks:
            if error is not None and check["id"] != error.metric:
                continue
            for original, q in _comparisons(check["expr"]):
                if error is not None and q != error.details.get("query"):
                    continue
                try:
                    for candidate in _candidates(program, datasets, catalog, q):
                        signature = (q["dataset"], tuple(candidate[1]), candidate[3], repr(q.get("where")))
                        if signature in seen:
                            continue
                        seen.add(signature)
                        if len(seen) > 8:
                            return result
                        if primary is None:
                            primary = program.prepare_population()[0]
                        observation = _measure(program, original, q, *candidate, primary, error)
                        if observation:
                            observation["check_id"] = check["id"]
                            result.append(observation)
                except (ChainError, ProgramError, TypeError, ValueError, LookupError, ArithmeticError):
                    # An optional observation must never replace the actual
                    # failure or pass a partial measurement to a reviewer.
                    continue
    return result
