"""Small, read-only probes of the actual bound data for formula authors.

A match is a test of the available syntax and values, never a decision
about the business meaning of two columns. The actual graph still has
to run against the full population and pass independent review.
"""
from collections import defaultdict


def main_input(ds, *, cell_budget=320, char_budget=6400):
    """Bound values before filtering. Never truncate a value and present it as evidence."""
    columns = list(ds.fields)
    count = len(ds.rows)
    limit = min(count, 40, cell_budget // max(1, len(columns)))
    if limit < count:
        # Sample across the whole sheet, including the tail, not just the header.
        limit = min(8, limit)
    rows = []
    for i in range(limit):
        index = i * (count - 1) // max(1, limit - 1)
        values = [ds.rows[index].values[c] for c in columns]
        size = sum(len(str(v)) for v in values)
        if size > char_budget:
            continue
        char_budget -= size
        rows.append(values)
    return dict(columns=columns, rows=rows, count=count, complete=len(rows) == count)


def review_input(ds, basis, examples, *, cell_budget=320, char_budget=6400):
    """For a sampled main table, show the records behind the reviewer's actual examples.

    Use original locations, not project key strings. Spread the row budget across
    groups so a large first group cannot consume all the slots. Keep exclusions
    separate, including those removed before the final program was constructed.
    """
    columns = list(ds.fields)
    limit = min(40, cell_budget // max(1, len(columns)))
    groups = {key: basis['projects'][key]['sources'] for key in examples}
    queues = {key: srcs[:limit] for key, srcs in groups.items()}
    queues[None] = basis['checks']['excluded'][:2]
    wanted = {source for queue in queues.values() for source in queue}
    indexed = {row.source: row.values for row in ds.rows if row.source in wanted}
    shown = {key: [] for key in queues}
    rows = []
    for offset in range(max(map(len, queues.values()))):
        for key, queue in queues.items():
            if offset >= len(queue) or len(rows) >= limit:
                continue
            record = indexed[queue[offset]]
            values = [record[c] for c in columns]
            size = sum(len(str(v)) for v in values)
            if size > char_budget:
                continue
            char_budget -= size
            shown[key].append(record['ROW'])
            rows.append(values)
    return dict(columns=columns, rows=rows, count=len(ds.rows), complete=len(rows)==len(ds.rows),
                excluded_rows=shown[None],
                groups={k:dict(count=len(srcs), shown_rows=shown[k], complete=len(srcs)==len(shown[k]))
                        for k, srcs in groups.items()})


def normalized_tables(inputs, main, *, budget=1200):
    """Show complete small reference tables; never imply a preview is complete."""
    result = {}
    for sid, ds in sorted(inputs.datasets.items(), key=lambda pair: len(pair[1].rows)):
        cells = len(ds.rows) * len(ds.fields)
        if sid == main or cells > budget or len(ds.rows) > 40:
            continue
        cols = list(ds.fields)
        rows = [[row.values[c] for c in cols] for row in ds.rows]
        if any(len(str(v)) > 120 for row in rows for v in row):
            continue
        budget -= cells
        result[sid] = dict(columns=cols, rows=rows, complete=True)
    return result


def _paths(inputs, main, sources):
    """One-hop translations only for unambiguous two-column text maps."""
    for sid, ds in inputs.datasets.items():
        cols = [c for c in ds.fields if c != 'ROW']
        if (sid == main or len(cols) != 2 or len(ds.rows) > 20000
                or any(ds.fields[c]['kind'] != 'text' for c in cols)):
            continue
        for key, value in (cols, cols[::-1]):
            index = {r.values[key]: r.values[value] for r in ds.rows}
            if len(index) != len(ds.rows) or None in index or None in index.values():
                continue
            for expression, label, values in sources:
                if any(v in index for v in values):
                    yield (f'get({sid}.{value},{key}={expression})', ds.fields[value]['label'],
                           [index.get(v) for v in values], sid)


def lookup_probes(inputs, main):
    """Test exact text matches over unfiltered rows, including composite keys.

    Bound the cost for wide workbooks. An omitted path is not evidence
    of an absent relationship. No trimming, implicit casts or joins.
    """
    ds = inputs.datasets[main]
    if not ds.rows or len(ds.rows) > 50000:
        return {}
    keys = [c for c, f in ds.fields.items() if f['kind'] == 'text'][:16]
    sources = [(f'{main}.{c}', ds.fields[c]['label'], [r.values[c] for r in ds.rows]) for c in keys]
    paths = [(*src, None) for src in sources]
    for path in _paths(inputs, main, sources):
        paths.append(path)
        if len(paths) >= 32:
            break
    result = {}
    for sid, ref in inputs.datasets.items():
        if sid == main or len(ref.rows) > 50000 or len(result) >= 12:
            continue
        matches = {}
        for col in [c for c, f in ref.fields.items() if f['kind'] == 'text'][:12]:
            domain = {r.values[col] for r in ref.rows} - {None}
            if not domain or len(matches) >= 6:
                continue
            choices = []
            for expr, label, values, via in paths:
                if via == sid or expr in matches:
                    continue
                hits = sum(v in domain for v in values)
                if hits:
                    score = (hits, label == ref.fields[col]['label'], via is None)
                    choices.append((score, expr, values))
            if choices:
                _, expr, values = max(choices, key=lambda item: item[0])
                matches[expr] = (col, values)
        if not matches:
            continue
        columns = [c for c, _ in matches.values()]
        returns = [c for c in ref.fields if c not in columns and c != 'ROW'][:6]
        if not returns:
            continue
        index = defaultdict(list)
        for row in ref.rows:
            key = tuple(row.values[c] for c in columns)
            if None not in key:
                index[key].append(row.values)
        counts = defaultdict(int)
        for key in zip(*(v for _, v in matches.values())):
            counts[key] += 1
        args = ','.join(f'{col}={expr}' for expr, (col, _) in matches.items())
        checks = []
        for col in returns:
            ok = conflicts = nulls = 0
            for key, count in counts.items():
                values = {r[col] for r in index.get(key, ())}
                if None in values:
                    nulls += count
                elif len(values) > 1:
                    conflicts += count
                elif values:
                    ok += count
            checks.append(dict(expr=f'get({sid}.{col},{args})', usable=ok,
                               conflicting=conflicts, blank_result=nulls,
                               unmatched=len(ds.rows) - ok - conflicts - nulls))
        result[sid] = checks
    return result


def lookup_alternatives(inputs, dataset, match):
    """Report real values that match every other key; never substitute them."""
    if not isinstance(match, dict) or not match or dataset not in inputs.datasets:
        return {}
    ds = inputs.datasets[dataset]
    if not all(c in ds.fields for c in match) or len(match) > 12:
        return {}
    options = {}
    for row in ds.rows:
        differing = [c for c, v in match.items() if row.values[c] != v]
        if len(differing) != 1:
            continue
        col = differing[0]
        value = row.values[col]
        if value is None or len(str(value)) > 160:
            continue
        values = options.setdefault(col, [])
        if len(values) < 10 and value not in values:
            values.append(value)
    return options
