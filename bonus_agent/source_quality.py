"""Adapt verified inputs to local row review, separately from model-authored rules."""
from __future__ import annotations

from copy import copy
from dataclasses import replace

from openpyxl.utils.cell import column_index_from_string

from bonus_core.engine.source_quality import SourceLine, inspect_lines, unknown_marker
from bonus_core.engine.amounts import verify_amounts
from bonus_agent.recovery import fingerprint
from bonus_agent.source_workbook import FormulaCell, ExcelErrorCell

TYPE = 'source_quality'
KEEP = '已核实，每行都是独立业务，全部计入'
ONCE = '已核实，每组是同一笔业务，只计每组第一行'
INCLUDE = '已核实，带这个标记的记录照常计入'
EXCLUDE = '已核实，带这个标记的记录全部排除'


class SourceDecisionRequired(Exception):
    def __init__(self, question):
        super().__init__(question['text'])
        self.question = question


def _line(sheet, header, n, source, marker=''):
    # Never execute unused formulas to identify duplicates. A projected match
    # with unresolved cells can be reviewed, but cannot be auto-collapsed.
    values = []
    comparable = True
    for col, value in enumerate(sheet.rows[n-1], 1):
        if isinstance(value, (FormulaCell, ExcelErrorCell)):
            comparable = False
            value = str(value)
        values.append(value)
    while values and values[-1] in (None, ''):
        values.pop()
    return SourceLine(source, header, tuple(values), marker, comparable)


def _lookup(catalog):
    return {f'{s.file}/{s.name}': s for s in catalog.sheets.values()}


def _sales_lines(catalog, monthly, basis):
    sheets = _lookup(catalog)
    headers = {}
    for project in basis['projects'].values():
        spec = monthly[project['month']]
        sales = spec['scope_mapping']['sales']
        control = sales['columns'].get('exclude')
        for source in project['sources']['sales']:
            prefix, _, n = source.rpartition('!')
            sheet = sheets[prefix]
            if sheet.id != sales['sheet']:
                raise ValueError(f'销售来源与绑定不一致，无法核对 {source}')
            if sheet.id not in headers:
                headers[sheet.id] = tuple(str(x) for x in sheet.rows[sales['header_row']-1])
            marker = ''
            if control:
                col = column_index_from_string(control)
                if col <= len(sheet.rows[int(n)-1]):
                    marker = unknown_marker(sheet.literal(int(n), col), spec['project_policy']['filter']['exclude_values'])
            yield _line(sheet, headers[sheet.id], int(n), source, marker)


def _program_lines(catalog, program, header):
    sheets = _lookup(catalog)
    headers = {}
    for record in program._population_rows:
        prefix, _, n = record.source.rpartition('!')
        sheet = sheets.get(prefix)
        if sheet and n.isdecimal() and 1 <= int(n) <= len(sheet.rows):
            if sheet.id not in headers:
                headers[sheet.id] = tuple(str(x) for x in sheet.rows[header-1])
            yield _line(sheet, headers[sheet.id], int(n), record.source)
        else:
            # A logical / projected row cannot authorize deleting physical data.
            names = tuple(sorted(k for k in record.values if k != 'ROW'))
            yield SourceLine(record.source, names, tuple(record.values[k] for k in names), comparable=False)


def _money(result):
    program, basis = result
    funding = basis.get('funding')
    if funding:
        digits = funding['summary_digits']
        label = 'total' if 'components' in basis and funding['total']==funding['alloc'] else 'alloc'
        amount = basis['totals'][funding['labels'][label]]
    else:
        digits, amount = 2, basis['pool']
    values = (program.exact_allocations(basis) if funding else
              (p['alloc'] for p in basis['projects'].values()))
    return verify_amounts(values, amount, digits=digits), digits


def _question(issue, key, scope, primary, alternative, reason):
    group = issue.groups[0]
    count = len(issue.groups)
    first = group[0]
    file, _, n = first.rpartition('!')
    if issue.kind == 'duplicate':
        same = '各列内容相同' if issue.comparable else '可比内容相同，部分字段未能核实'
        second, _, other = group[1].rpartition('!')
        sample = f'{file} 第{n}行和' + ('' if second==file else second+' ') + f'第{other}行'
        text = f'有 {count} 组明细{same}。例如 {sample}。它们是分别发生的业务，还是同一笔重复记录？'
        missing = '请核对出库流水、开票明细或原始凭证。仅靠行号不同无法区别两笔业务。'
        options = [KEEP]
        action = '每组只计第一行'
        if alternative is not None:
            options.append(ONCE)
    else:
        text = f'{file} 第{n}行等 {count} 条有效明细的筛选列出现“{issue.marker[:80]}”。这些行是否计入？'
        missing = '本批已知排除值中没有这个标记，请核对它的业务含义。'
        options = [INCLUDE]
        action = '排除这些行'
        if alternative is not None:
            options.append(EXCLUDE)
    amount, digits = primary
    impact = f'全部保留时为 {amount:,.{digits}f} 元。'
    if alternative is not None:
        other, _ = alternative
        impact += f'{action}时为 {other:,.{digits}f} 元，相差 {abs(other-amount):,.{digits}f} 元。'
    elif reason:
        impact += reason
    return dict(id='data-'+key[:20], text=text, options=options, related='scope_mapping',
                decision_type=TYPE, decision_owner=TYPE, decision_key=key, scope_fingerprint=scope,
                diagnosis={'identified':f'已在本次纳入计算的明细中定位 {count} 组。','missing':missing,
                           'impact':impact,'example':'如果只需更正部分记录，请替换更正后的明细再核算，暂不选择整批处理。'},
                evidence=[{'kind':'source_comparison','file':g[0].rsplit('!',1)[0],
                           'where':'、'.join(item if item.rsplit('!',1)[0]!=g[0].rsplit('!',1)[0]
                                            else '第'+item.rsplit('!',1)[1]+'行' for item in g),
                           'quote':('逐列比较相同' if issue.comparable else '可比字段相同') if issue.kind=='duplicate' else issue.marker,
                           'ok':True} for g in issue.groups])


def resolve(lines, initial, recalc, *, scope, questions, expected=None):
    """Evaluate alternatives before asking. Never infer a choice from a total.

    Each scenario reruns the underlying operator, including brackets, allocation
    precision and dependent denominators. No subtraction of displayed row totals.
    """
    rows = list(lines)
    current_amount = _money(initial)
    current = initial
    excluded = set()
    decisions = []
    issues = inspect_lines(rows)
    # A marker decision can remove a whole duplicate group. Never count it twice.
    while issues:
        issue = issues.pop(0)
        primary = current[1]
        candidate = excluded.union(issue.candidates)
        other_amount = None
        alternative = None
        reason = '不能安全确定哪些原始行可以删除。如需更正，请替换原件。'
        if recalc and issue.comparable:
            try:
                alternative = recalc(frozenset(candidate))
                other_amount = _money(alternative)
            except (ArithmeticError, ValueError) as exc:
                alternative = None
                reason = f'另一种试算没有通过核对，请更正明细后再算。原因是 {str(exc)[:180]}'
        # A prior exclusion can never authorize a different simulated outcome.
        key = fingerprint([TYPE, 1, scope, issue.kind, issue.marker, issue.groups, issue.comparable,
                           sorted(excluded), primary['totals'], alternative[1]['totals'] if alternative else None])
        selected = next((q for q in questions if q.get('decision_type') == TYPE and
                         q.get('decision_key') == key and q.get('scope_fingerprint') == scope
                         and not q.get('withdrawn') and q.get('answer')), None)
        question = _question(issue, key, scope, current_amount, other_amount, reason)
        if not selected or selected['answer'] not in question['options']:
            if expected is not None:
                raise ValueError('材料核对答复缺失或与本版明细不匹配，请重新核对。')
            raise SourceDecisionRequired(question)
        omit = selected['answer'] == question['options'][1] if len(question['options']) == 2 else False
        decisions.append(dict(key=key, kind=issue.kind, groups=[list(g) for g in issue.groups], marker=issue.marker,
                              answer=selected['answer'], impact=question['diagnosis']['impact']))
        if omit:
            excluded = candidate
            current = alternative
            current_amount = other_amount
            if issue.kind == 'marker':
                issues = inspect_lines(r for r in rows if r.source not in excluded)
                decided = {d['marker'] for d in decisions if d['kind']=='marker'}
                issues = [x for x in issues if x.kind!='marker' or x.marker not in decided]
    proof = dict(scope=scope, decisions=decisions, excluded=sorted(excluded)) if decisions else {}
    if expected is not None and fingerprint(expected) != fingerprint(proof):
        raise ValueError('本次材料核对范围或处理选择与已审版本不一致。')
    return current, proof


def _context(catalog, state, saved):
    if state is not None:
        return dict(scope=state.get('question_scope',''), questions=state.get('questions',()))
    return dict(scope=getattr(catalog,'quality_scope',None), questions=getattr(catalog,'quality_questions',()), expected=saved)


def without_sales(catalog, excluded):
    view = copy(catalog)
    view.excluded_sales = frozenset(excluded)
    return view


def grid_quality(catalog, monthly, basis, *, state=None, saved=None):
    from bonus_agent.commission_grid import compute_grid
    def trial(excluded):
        return None, compute_grid(without_sales(catalog, excluded), monthly)
    (_, actual), proof = resolve(_sales_lines(catalog, monthly, basis), (None, basis), trial,
                                 **_context(catalog, state, saved))
    return actual, proof


def award_quality(catalog, parts, inputs, program, basis, *, state=None, saved=None):
    from bonus_agent.award_planner import _trial, rate_sources
    binding = parts['binding']
    main = binding['main']
    def trial(excluded):
        ds = inputs.datasets[main]
        filtered = replace(ds, rows=tuple(r for r in ds.rows if r.source not in excluded))
        if len(ds.rows)-len(filtered.rows) != len(excluded):
            raise ValueError('无法将排除记录逐一对应到主表。')
        reduced = replace(inputs, datasets={**inputs.datasets, main: filtered})
        p, b = _trial(reduced, binding, parts['goal'], parts['formula'], parts['period'], rate_sources(catalog,parts['refs']))
        b['checks']['excluded'].extend(sorted(excluded))
        return p, b
    rows = _program_lines(catalog, program, binding['bindings'][main]['header'])
    return resolve(rows, (program, basis), trial, **_context(catalog, state, saved))


def review_program(catalog, program, basis, state=None, *, saved=None):
    """General compiler may use projections. Only the source can amend those."""
    rows = _program_lines(catalog, program, 1)
    _, proof = resolve(rows, (program,basis), None, **_context(catalog, state, saved))
    return proof


def decision_summary(proof):
    return [{'issue': d['kind'], 'marker': d['marker'], 'groups': len(d['groups']),
             'example': d['groups'][0][:3], 'decision': d['answer'], 'impact': d['impact']}
            for d in proof.get('decisions', ())]


def record_quality(state, basis, program):
    """Retain anomalies for review. Signed intervals can be intentional."""
    parts = state['adaptive_basis_contract']['parts']
    proof = parts.get('source_quality', {})
    dates = []
    periods = {'days_between':'天', 'months_between':'月'}
    fields = {}
    if program is not None:
        for key, metric in program.metrics.items():
            expr = metric['expr']
            if isinstance(expr, dict) and expr.get('op') in periods:
                fields[key] = (metric['label'], periods[expr['op']])
    for key, project in basis['projects'].items():
        if program is None:
            negative = [f"首发至本期 {project['age']} 个月"] if int(project.get('age', 0)) < 0 else []
            locations = project['sources']['sales']
        else:
            values = project['metrics']
            negative = [f'{label} {values[k]} {unit}' for k,(label,unit) in fields.items()
                        if values.get(k) is not None and values[k] < 0]
            locations = project['sources']
        if negative:
            dates.append(dict(source=locations[0] if locations else key, item=key, fields='、'.join(negative),
                              amount=str(project['alloc'])))
    state['source_quality'] = dict(decisions=decision_summary(proof), dates=dates,
                                   excluded_count=len(proof.get('excluded', ())),
                                   objects=len(basis['projects']))


def report_rows(state):
    review = state.get('source_quality') or {}
    parts = (state.get('adaptive_basis_contract') or {}).get('parts', {})
    proof = parts.get('source_quality', {})
    rows = [['核对内容','原始位置','处理方式','核对说明']]
    removed = set(proof.get('excluded', ()))
    for decision in proof.get('decisions', ()):
        label = '相同明细' if decision['kind']=='duplicate' else '筛选标记 '+decision['marker']
        for index, group in enumerate(decision['groups'], 1):
            for source in group:
                disposition = '排除' if source in removed else '保留'
                rows.append([f'{label} · 第{index}组',source,disposition,decision['answer']])
    for note in review.get('dates', ()):
        rows.append(['日期顺序',note['source'],'按已有规则核算，建议核实',note['fields']+'。涉及金额 '+note['amount']])
    return rows if len(rows)>1 else []
