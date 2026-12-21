"""Project read-only peer summaries before review and fingerprinting.

Local review is about one binding. The global review still receives every
dataset and all cross-dataset checks. Unknown dependency shapes stay uncut.
"""
from collections import defaultdict

from bonus_agent.adaptive_review_packets import _physical_ids, _rule_ids


def _named_datasets(value, known, primary):
    """Read structural references, including both sides of nested queries."""
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("dataset", "target") and isinstance(item, str):
                if key == "dataset" and item in ("$project", "$population"):
                    found.add(primary)
                    continue
                if item not in known:
                    raise ValueError("unresolved dataset")
            found.update(_named_datasets(item, known, primary))
    elif isinstance(value, list):
        for item in value:
            found.update(_named_datasets(item, known, primary))
    elif isinstance(value, str) and value in known:
        found.add(value)
    return found


def _dependencies(work, data):
    datasets = work["datasets"]
    external = data.get("already_bound", {})
    if not isinstance(external, dict) or set(external) & set(datasets):
        return None
    known = {**external, **datasets}
    primary = data["population"]["dataset"]
    if primary not in known:
        return None
    if set(work) - {"datasets", "checks", "source_checks", "structural_checks",
                    "history_contract", "authority_proofs", "source_check_proofs",
                    "workflow_overview_proofs"}:
        return None
    graph = {name: {name} for name in known}
    sheets, rules, quotes = defaultdict(set), defaultdict(set), defaultdict(set)
    always = {primary}

    def link(names):
        for name in names:
            graph[name].update(names)

    for name, ds in known.items():
        sources = ds.get("physical_bindings") or ds["sources"]
        if not isinstance(sources, list) or not sources:
            return None
        for source in sources:
            sid = source.get("sheet") if isinstance(source, dict) else source
            if not isinstance(sid, str) or not sid.strip():
                return None
            sheets[sid].add(name)
        for sid in _physical_ids(ds):
            sheets[sid].add(name)
        for rel in ds.get("relationships", []):
            if rel["target"] not in known:
                return None
        link({name} | _named_datasets(ds, known, primary))
        ids = _rule_ids(ds)
        if not ids and name in datasets:
            # No independent citation to distinguish it from other bindings.
            always.add(name)
        for rid in ids:
            rules[rid].add(name)
            rule = data.get("rules", {}).get(rid)
            if isinstance(rule, dict) and rule.get("quote"):
                quotes[rule["quote"]].add(name)
    for bucket in (sheets, rules, quotes):
        for group in bucket.values():
            link(group)

    def check(value, rid=None):
        names = _named_datasets(value, known, primary)
        for rule in _rule_ids(value) | ({rid} if rid else set()):
            names.update(rules.get(rule, ()))
        for sid in _physical_ids(value):
            names.update(sheets.get(sid, ()))
        if not names:
            raise ValueError("unscoped check")
        link(names)

    for record in work.get("checks", []):
        expr = record.get("expr")
        if not isinstance(expr, dict) or not _named_datasets(expr, known, primary):
            return None
        check(record)
    for rid, record in work.get("source_checks", {}).items():
        check(record, rid)
    for key in ("history_contract", "structural_checks", "source_check_proofs",
                "authority_proofs", "workflow_overview_proofs"):
        if work.get(key):
            check(work[key])
    # An external primary is already included, unchanged, by the packet
    # builder. Do not turn its mere presence into a cross-table edge.
    def closure(start):
        seen, todo = set(), [start]
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo.extend(graph[current] - seen)
        return seen
    return {key: closure(key) | always if key not in always else set(known)
            for key in datasets}


def filter_reference_dependencies(facets, work, data):
    """Copy on write. Never edit the candidate, path permissions or global packets."""
    if not facets or not isinstance(work, dict) or not isinstance(data, dict):
        return facets
    try:
        keep = _dependencies(work, data)
        if keep is None or not any(
            f["global_scope"] and f["kind"] == "global" and
            set(f["input"]["all_actual_dataset_bindings"]) == set(keep)
            for f in facets
        ):
            return facets
        result = []
        for facet in facets:
            if not facet["global_scope"] and facet["kind"] in ("structure", "fields", "source"):
                context = facet["input"]
                name = context["dataset_id"]
                peers = context["other_dataset_keys"]
                if set(facet["candidate"]["datasets"]) != {name} or set(peers) != set(keep) - {name}:
                    return facets
                selected = {k: v for k, v in peers.items() if k in keep[name]}
                if len(selected) != len(peers):
                    facet = {**facet, "input": {**context, "other_dataset_keys": selected}}
            result.append(facet)
        return result
    except (AttributeError, KeyError, TypeError, ValueError):
        return facets
