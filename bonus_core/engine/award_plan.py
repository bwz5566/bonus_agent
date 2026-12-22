"""Compile a finite award expression language to CalculationProgram.

Use Python's parser for precedence only. No Python code, attributes, functions
or names from a model are evaluated. Cells are bound by the source adapter.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from fractions import Fraction
from collections import Counter, defaultdict

from bonus_core.data.numeric import RATIO_UNITS, UNIT_SCALE, normalized_field_unit, rate_spans, states_rate
from bonus_core.engine.adaptive import (CalculationProgram, Inputs, OPERATORS, ProgramError,
                                        _decimal, _round, contract)

BINARY = {ast.Add: 'add', ast.Sub: 'sub', ast.Mult: 'mul', ast.Div: 'div',
          ast.Gt: 'gt', ast.GtE: 'ge', ast.Lt: 'lt', ast.LtE: 'le', ast.Eq: 'eq', ast.NotEq: 'ne'}
QUERIES = {'get': 'unique', 'sum_by': 'sum', 'min_by': 'min', 'max_by': 'max',
           'count_by': 'count', 'avg_by': 'avg', 'has': 'exists'}


def require(test, reason, *, metric=None, owner='project_policy', **details):
    if not test:
        raise ProgramError(reason, metric=metric, owner=owner, kind='contract', details=details)


def op(key, *args):
    return {'op': key, 'args': list(args)}


def query(name, agg, field, match):
    q = dict(dataset=name, aggregate=agg, match=match, empty='error', nulls='error')
    if agg not in ('exists', 'count'):
        q['value'] = {'field':field}
    if agg == 'unique':
        q['duplicates'] = 'identical'
    return {'query': q}


class Expression:
    def __init__(self, inputs: Inputs, main: str):
        self.inputs, self.main = inputs, main
        self.reads = defaultdict(set)
        self.definitions = {}
        self.row_dependencies = defaultdict(set)
        self.stack = []

    def field(self, node):
        require(isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name),
                '字段必须是来源编号和列字母，例如 S1.C。')
        table, col = node.value.id, node.attr
        require(table in self.inputs.datasets and col in self.inputs.datasets[table].fields,
                f'没有绑定 {table}.{col}，请核对原表列和绑定清单。', owner='scope_mapping', table=table, column=col)
        self.reads[table].add(col)
        return table, col

    def parse(self, expression, *, row=False, metric=None):
        require(isinstance(expression,str) and 0 < len(expression) <= 12000, '需要一条可读公式，过长请拆成几个指标。', metric=metric)
        try:
            body = ast.parse(expression.strip(), mode='eval').body
            require(sum(1 for _ in ast.walk(body)) <= 1200, '单项公式过大，请拆出中间指标。')
            self.raw = expression.strip()
            self.owner=metric
            self.remaining=6000
            return self.lower(body, row)
        except ProgramError as exc:
            if not exc.metric:
                exc.metric = metric
            exc.details.update(expression=expression)
            raise
        except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
            raise ProgramError(f'{metric or "筛选条件"}的表达式无法解析，{str(exc)[:160]}',
                               metric=metric, kind='contract', details={'expression':expression}) from None

    def _member(self, name):
        # A row alias inside sum(price * units) belongs to the source row,
        # not to a made-up unique value for the entire employee/project.
        require(name in self.definitions,f'逐行计算缺少指标 {name} 的定义。')
        require(name not in self.stack and len(self.stack)<36,f'逐行表达式循环或过深，检查 {name} 的依赖。')
        self.row_dependencies[self.owner].add(name)
        original=self.raw
        self.stack.append(name)
        try:
            self.raw=self.definitions[name].strip()
            return self.lower(ast.parse(self.raw,mode='eval').body,'member')
        finally:
            self.raw=original
            self.stack.pop()

    def lower(self, n, row):
        self.remaining-=1
        require(self.remaining>=0,'逐行计算展开后过大，请减少重复引用。')
        sub = lambda child: self.lower(child, row)
        if isinstance(n, ast.Constant):
            if isinstance(n.value, (str, bool)) or n.value is None:
                return n.value
            require(type(n.value) in (int, float), '只允许十进制数字、文字、布尔值和空值。')
            raw = ast.get_source_segment(self.raw, n)
            import re
            require(re.fullmatch(r'(?:\d{1,32}(?:\.\d{0,32})?|\.\d{1,32})',raw), '数字须写成普通十进制。')
            return {'num':raw}
        if isinstance(n, ast.Name):
            if row=='member':return self._member(n.id)
            require(not row, '明细筛选必须使用本表原始字段，不能使用后续计算的指标。')
            return {'ref':n.id}
        if isinstance(n, ast.Attribute):
            table, col = self.field(n)
            require(table == self.main, f'跨表读取 {table}.{col} 需要用 get 明确匹配键。')
            return {'field':col} if row else query('$project','unique',col,{})
        if isinstance(n, ast.UnaryOp) and isinstance(n.op,(ast.USub,ast.Not)):
            return op('neg' if isinstance(n.op,ast.USub) else 'not', sub(n.operand))
        if isinstance(n, ast.BinOp) and type(n.op) in BINARY:
            return op(BINARY[type(n.op)],sub(n.left),sub(n.right))
        if isinstance(n, ast.BoolOp):
            return op('and' if isinstance(n.op, ast.And) else 'or', *map(sub,n.values))
        if isinstance(n, ast.Compare):
            result = []
            left = n.left
            for cmp,right in zip(n.ops,n.comparators):
                if isinstance(cmp,(ast.In,ast.NotIn)) and isinstance(right,(ast.List,ast.Tuple)):
                    item = op('in',sub(left),*map(sub,right.elts))
                    result.append(op('not',item) if isinstance(cmp,ast.NotIn) else item)
                else:
                    require(type(cmp) in BINARY,'比较使用 == != < <= > >= 或 in 列表。')
                    result.append(op(BINARY[type(cmp)],sub(left),sub(right)))
                left = right
            return result[0] if len(result)==1 else op('and',*result)
        if isinstance(n, ast.IfExp):
            return op('if',sub(n.test),sub(n.body),sub(n.orelse))
        require(isinstance(n, ast.Call) and isinstance(n.func,ast.Name),'无法识别的公式结构，只允许清单中定义的计算。')
        fn=n.func.id.lower()
        if fn in QUERIES:
            require(not row and len(n.args)==1 and n.keywords, f'{fn} 需要一个值列和至少一个精确匹配条件。')
            table,col=self.field(n.args[0])
            filters={}
            for arg in n.keywords:
                key=arg.arg
                require(key and key in self.inputs.datasets[table].fields and key not in filters,
                        f'{table} 匹配条件中的列 {key} 有误或被重复指定。',owner='scope_mapping')
                self.reads[table].add(key)
                filters[key]=sub(arg.value)
            return query('$population' if table == self.main else table,QUERIES[fn],col,filters)
        require(not n.keywords,f'{fn} 不接受带名称的参数。')
        if fn in ('sum','avg'):
            if row=='member' and self.stack and len(n.args)==1:
                raise ProgramError(f'不能嵌套汇总。指标 {self.stack[0]} 已包含组内 {fn}，不能再把它当成逐行值汇总。',
                                   kind='contract',details=dict(failure_code='nested_group_aggregate',
                                                                alias=self.stack[0],aggregate=fn))
            require(not row and len(n.args)==1, f'{fn} 需要一条主表逐行表达式，不能嵌套汇总。')
            q=query('$project',fn,None,{})
            q['query']['value']=self.lower(n.args[0],'member')
            return q
        if fn=='case':
            require(len(n.args)>=3 and len(n.args)%2==1,'CASE 需按条件、结果成对填写，最后提供未命中的处理。')
            result=sub(n.args[-1])
            for test,val in reversed(list(zip(n.args[:-1:2],n.args[1:-1:2]))):
                result=op('if',sub(test),sub(val),result)
            return result
        require(fn in OPERATORS, f'没有这个运算 {fn}，请使用支持的运算组合。')
        return op(fn,*map(sub,n.args))


@dataclass
class _UnitTrace:
    columns: set = field(default_factory=set)
    shifts: dict = field(default_factory=dict)
    constant: Fraction | None = None


def _fixed_number(kind, values):
    """Evaluate only constant arithmetic in the audit, never a row or lookup."""
    nums = [v.constant for v in values]
    if kind == 'if':
        return nums[1] if nums[1] == nums[2] else None
    if not nums or None in nums:
        return None
    if kind == 'abs':
        return abs(nums[0])
    if kind == 'neg':
        return -nums[0]
    if kind == 'round':
        return _round(nums[0], nums[1], True) if nums[1].denominator == 1 and 0 <= nums[1] <= 8 else None
    if kind in ('min', 'max'):
        return (min if kind == 'min' else max)(nums)
    if kind not in ('add', 'sub', 'mul', 'div'):
        return None
    result = nums[0]
    for operand in nums[1:]:
        if kind == 'add':
            result += operand
        elif kind == 'sub':
            result -= operand
        elif kind == 'mul':
            result *= operand
        elif operand:
            result /= operand
        else:
            return None  # leave division by zero to the normal, branch-aware evaluator
        # A chain of constant-only metric aliases can repeatedly square a
        # number. Do not expand it indefinitely for an optional static check.
        if max(result.numerator.bit_length(), result.denominator.bit_length()) > 512:
            return None
    return result


def _check_unit_flow(program, evidence):
    """Trace scaled fields and pending multipliers, never keys or predicates."""
    program.rate_checks = {}
    scales = {}
    for sid, dataset in program.inputs.datasets.items():
        for col, field in dataset.fields.items():
            unit = normalized_field_unit(field)
            if unit in UNIT_SCALE and unit != 'raw':
                scales[sid, col] = unit, Fraction(UNIT_SCALE[unit])
    if not scales:
        return

    main = program.population['dataset']
    origins = {}
    # Track only decimal shifts up to the largest supported unit. Ordinary
    # prices, ratios involving fields and predicate constants are not units.
    limit = max(len(str(max(s.numerator, s.denominator))) - 1 for _, s in scales.values())
    shifts = {Fraction(10) ** n for n in range(-limit, limit + 1) if n}
    full = {s for _, s in scales.values()}

    def literal(value, mid):
        key = abs(value)
        return _UnitTrace(shifts={key: ((mid, key),)} if key in shifts else {}, constant=value)

    def combine(pending, value, mid):
        """Combine contiguous decimal shifts only. Never pick a subset of a product."""
        if not value.shifts and value.constant not in (None, 1, -1):
            # A different literal, such as a price of 2, ends the sequence.
            # Preserve complete unit conversions waiting for a source.
            return {key: v for key, v in pending.items() if key in full}
        if len(pending) == len(value.shifts) == 1:
            left, right = next(iter(pending)), next(iter(value.shifts))
            product = left * right
            if product == 1:
                return {}
            if product in shifts:
                if (left > 1) != (right > 1):
                    return {product: ((mid, product),)}
                # If one whole conversion is already present it must still
                # be checked (e.g. 0.01 followed by a second 0.01).
                if product in full or not {left, right} & full:
                    result = {product: pending[left] + value.shifts[right]}
                    for key, parts in (pending | value.shifts).items():
                        if key in full:
                            result[key] = parts
                    return result
        return {**pending, **value.shifts}

    def conflict(sid, col, mid, parts, expr):
        unit, _ = scales[sid, col]
        field = program.inputs.datasets[sid].fields[col]
        sample = field.get('unit_sample', {})
        multiplier = UNIT_SCALE[unit]
        if unit in RATIO_UNITS and isinstance(evidence, dict):
            # A second business rate can be legitimate, even if it equals
            # the unit scale. Require a cited rule and an independent review.
            def matches(names, amount):
                cited = {k for name in names for k in program.metrics.get(name, {}).get('rules', [])}
                return sorted(k for k in cited if states_rate(evidence.get(k), amount))
            matching = matches([mid] + [name for name, _ in parts], multiplier)
            rates = [(multiplier, matching)]
            if not matching and len(parts) > 1:
                # Two independent rates can legitimately multiply to 1%.
                rates = [(_decimal(v), matches((mid, owner), _decimal(v))) for owner, v in parts]
                for amount, needed in Counter(rate for rate, _ in rates).items():
                    candidates = {s for factor, names in rates if amount == factor for s in names}
                    if sum(1 for s in candidates for _ in rate_spans(evidence[s], amount)) < needed:
                        rates = []
                        break
            if rates and all(sources for _, sources in rates):
                group = len(program.rate_checks) + 1
                for amount, sources in rates:
                    checks = program.rate_checks
                    checks[f'r{len(checks)+1}'] = dict(metric=mid, binding=f'{sid}.{col}', factor=str(amount),
                        sources=sources, sample=sample, **({'product': group} if len(rates)>1 else {}))
                return
        example = (f"例如 {sample['cell']} 的 {sample['raw']} 读入后为 {sample['normalized']}。"
                   if sample else '')
        message = (f"{sid}.{col}「{field['label']}」读入时已完成单位换算。{example}"
                   f"指标「{mid}」又乘以 {multiplier}，可能重复换算。")
        if unit in RATIO_UNITS:
            message += ("若还有独立费率，请分别引用写出各项费率和用途的条款或直接读取费率列。"
                        "同一个费率不能用一处原文反复计提。"
                        "若只是把百分数换成小数，请去掉重复换算。")
        else:
            message += "请用读入值直接计算，核对制度中的独立费率和门槛。"
        raise ProgramError(message, metric=mid, dataset=sid, location=sample.get('cell'),
            details=dict(stage='formula', failure_code='possible_double_scale', field='column_unit',
                         binding=f'{sid}.{col}', table=sid, column=col, required_unit=unit,
                         actual_heading=field['label'], actual_expr=expr, sample=sample))

    def trace(expr, table, mid):
        if not isinstance(expr, dict):
            return _UnitTrace()
        if 'ref' in expr:
            return origins[expr['ref']]
        if 'num' in expr:
            return literal(Fraction(expr['num']), mid)
        if 'field' in expr:
            key = table, expr['field']
            return _UnitTrace({key} if key in scales else set())
        if 'query' in expr:
            q = expr['query']
            for key_expr in q['match'].values():
                trace(key_expr, table, mid)
            target = main if q['dataset'] in ('$project', '$population') else q['dataset']
            value = trace(q.get('value'), target, mid)
            # Even sum(10) depends on how many rows qualified.
            if value.constant is not None and q['aggregate'] == 'sum':
                return _UnitTrace()
            return _UnitTrace(value.columns, value.shifts)
        kind, args = expr.get('op'), expr.get('args', [])
        values = [trace(arg, table, mid) for arg in args]
        fixed = _fixed_number(kind, values)
        if fixed is not None and (kind != 'mul' or abs(fixed) in (0, 1)):
            return literal(fixed, mid)
        if kind == 'if':
            return _UnitTrace(values[1].columns | values[2].columns)
        if kind in ('min', 'max', 'add', 'sub', 'coalesce'):
            return _UnitTrace(set().union(*(v.columns for v in values)))
        if kind in ('abs', 'neg', 'round'):
            return values[0]
        if kind == 'div':
            divisor = values[1].constant
            if not divisor:
                return _UnitTrace()  # never infer a rate from a live denominator
            owner = args[1].get('ref', mid)
            values[1] = literal(1 / divisor, owner)
        elif kind != 'mul':
            return _UnitTrace()
        # A*share/100, A*(share/100) and (A/100)*share have the same risk.
        # Retain only known scale constants, not arbitrary expression trees.
        sources = set().union(*(v.columns for v in values))
        pending = {}
        for value in values:
            pending = combine(pending, value, mid)
        if fixed is not None and abs(fixed) in shifts:
            pending.setdefault(abs(fixed), ((mid, abs(fixed)),))
        for factor, parts in list(pending.items()):
            for sid, col in sorted(sources):
                _, scale = scales[sid, col]
                if factor == 1 / scale:
                    sources.discard((sid, col))
                elif factor == scale:
                    conflict(sid, col, mid, parts, expr)
                else:
                    continue
                pending.pop(factor, None)
        return _UnitTrace(sources, pending, fixed)

    trace(program.population['where'], main, 'where')
    for mid in program.order:
        origins[mid] = trace(program.metrics[mid]['expr'], main, mid)
    for check in program.checks:
        trace(check['expr'], main, check['id'])


def _output_dependencies(program, outputs):
    """Find when one summand is also the basis for another.

    Intern expressions once in evaluation order. This follows metric aliases
    without expanding a shared subgraph, and recognizes a repeated formula
    even if one author inlined it. A threshold or join key is not a payout.
    """
    if len(outputs) < 2:
        return []
    symbols, edges, roots = {}, {}, {}

    def symbol(expr):
        children = ()
        if not isinstance(expr, dict):
            key = ('literal', type(expr), expr)
        elif 'ref' in expr:
            return roots[expr['ref']]
        elif 'num' in expr:
            key = ('number', Fraction(expr['num']))
        elif 'field' in expr:
            key = ('field', expr['field'])
        elif 'query' in expr:
            q = expr['query']
            lookup = tuple((k, symbol(v)) for k, v in sorted(q['match'].items()))
            value = symbol(q.get('value'))
            key = ('query', q['dataset'], q['aggregate'], lookup, value)
            if 'value' in q:
                children = (value,)
        else:
            op = expr['op']
            args = tuple(map(symbol, expr['args']))
            key = ('op', op, args)
            if op == 'if':
                children = args[1:]
            elif op == 'round':
                children = args[:1]
            elif op in ('add','sub','mul','div','neg','abs','min','max','coalesce'):
                children = args
        code = symbols.setdefault(key, len(symbols))
        edges[code] = children
        return code

    for name in program.order:
        roots[name] = symbol(program.metrics[name]['expr'])
    pairs = []
    for derived in outputs:
        todo, visited = list(edges[roots[derived]]), set()
        while todo:
            key = todo.pop()
            if key not in visited:
                visited.add(key)
                todo.extend(edges[key])
        for base in outputs:
            if base == derived:
                continue
            expr = program.metrics[base]['expr']
            if not isinstance(expr, dict) or 'num' in expr:
                continue
            root = roots[base]
            if root in visited or (expr.get('op') == 'round' and edges[root][0] in visited):
                pairs.append((base, derived))
    return pairs


def build(inputs, plan, period, evidence):
    """Validate the entire graph before evaluating it on any material rows."""
    contract(plan,required=('main','keys','where','metrics','outputs','digits','sources'),
             optional=('person','checks','rounding_sources'),label='核算计划')
    main=plan['main']
    require(isinstance(main,str) and main in inputs.datasets,'找不到指定的主表。',owner='scope_mapping')
    def check_refs(refs):
        require(isinstance(refs,list) and refs and all(isinstance(x,str) and x in evidence for x in refs),
                f'请引用案卷中真实的规则编号。当前引用为 {str(refs)[:150]}。')
        return list(dict.fromkeys(refs))
    refs=check_refs(plan['sources'])
    rounding=plan.get('rounding_sources',[])
    require(isinstance(rounding,list) and all(
                isinstance(r,str) and r not in inputs.datasets and isinstance(evidence,dict)
                and isinstance(evidence.get(r),str) and evidence[r].strip() for r in rounding)
            and len(set(rounding))==len(rounding),
            'rounding_sources 需逐项引用本批实际的舍入原文或答复编号，不得重复或引用数据表。没有单独依据时填空数组。')
    keys=plan['keys']
    require(isinstance(keys,list) and keys and all(isinstance(k,str) and k in inputs.datasets[main].fields for k in keys),
            '请指定主表中的唯一键列。逐行计算时使用 ROW。',owner='scope_mapping')
    parser=Expression(inputs,main)
    filt=parser.parse(plan['where'],row=True,metric='where')
    pop=dict(dataset=main,keys=keys,where=filt,rules=refs)
    require(isinstance(plan['metrics'],dict) and plan['metrics'],'请提供至少一个计算指标。')
    metrics={}
    for name,item in plan['metrics'].items():
        require(isinstance(name,str) and name.isidentifier() and not name.startswith('_') and name not in ('True','None','False'),
                f'指标名 {name} 无效，请使用简短变量名。')
        contract(item,required=('label','expr','sources'),label=name)
        require(isinstance(item['label'],str) and item['label'].strip(),f'{name} 缺少指标说明。')
        require(isinstance(item['expr'],str) and 0<len(item['expr'])<=12000,f'{name} 需提供有效的公式文本。')
        parser.definitions[name]=item['expr']
    for name,item in plan['metrics'].items():
        metrics[name]=dict(label=item['label'],expr=parser.parse(item['expr'],metric=name),rules=check_refs(item['sources']))
    outs=plan['outputs']
    require(isinstance(outs,list) and outs and all(isinstance(k,str) and k in metrics for k in outs) and len(set(outs))==len(outs),
            '奖金组成项需逐项对应已有指标，且不得重复计算。')
    def members(expr,seen):
        if not isinstance(expr,dict):return None
        if expr.get('op')=='add':
            children=[members(arg,seen) for arg in expr['args']]
            if all(children):return set().union(*children)
        if 'ref' in expr:
            name=expr['ref']
            if name in outs:return {name}
            if name in metrics and name not in seen:return members(metrics[name]['expr'],seen|{name})
        return None
    for k in outs:
        folded=members(metrics[k]['expr'],{k})
        require(not folded or k in folded,
                f'奖金项 {k} 重复引用了已计入的奖金项 {sorted(folded or [])}。程序会自动合计，只保留可相加的独立组成项。',metric=k,stage='goal')
    labels=[metrics[k]['label'] for k in outs]
    require(len(set(labels))==len(outs) and not set(labels)&{'奖金合计','本期核算金额'},'各奖金组成项请使用不同名称。')
    person=plan.get('person')
    if person is not None:
        require(isinstance(person,str) and person in metrics,'人员归属请引用真实的人员标识指标。')
    amount=[{'ref':k} for k in outs]
    # Preserve old signed plans on replay. Newly compiled totals cite their
    # components and precision, separately from the population predicate.
    total_rules=list(dict.fromkeys(r for k in outs for r in metrics[k]['rules'])) if 'rounding_sources' in plan else refs
    metrics['_sum']=dict(label='奖金合计',expr=amount[0] if len(amount)==1 else op('add',*amount),rules=total_rules)
    funds=dict(total='_sum',payable='_sum',alloc='_sum',destinations={},
               labels={'total':'奖金合计','alloc':'本期核算金额'},summary_digits=plan['digits'],
               rules=list(dict.fromkeys(total_rules+rounding)))
    checks=[]
    require(isinstance(plan.get('checks',[]),list),'核对要求须为列表。')
    for i,c in enumerate(plan.get('checks',[])):
        contract(c,required=('expr','message','sources'),label='业务校验')
        checks.append(dict(id=f'check{i}',expr=parser.parse(c['expr']),message=c['message'],rules=check_refs(c['sources'])))
    # Inline aliases are retained in the source contract and query trace.
    # Only evaluate an alias at group level if a group expression needs it.
    for k,aliases in parser.row_dependencies.items():
        if k in metrics:
            metrics[k]['rules']=list(dict.fromkeys(metrics[k]['rules']+[r for a in sorted(aliases) for r in metrics[a]['rules']]))
    needed=set(outs)
    if person:needed.add(person)
    from bonus_core.engine.adaptive import _expression_refs
    for check in checks:
        needed.update(_expression_refs(check['expr'],'ref'))
    todo=list(needed)
    while todo:
        k=todo.pop()
        require(k in metrics and k!='_sum',f'未找到可用的计算指标 {k}。')
        edges=_expression_refs(metrics[k]['expr'],'ref')-needed
        needed.update(edges)
        todo.extend(edges)
    inline=set().union(*(parser.row_dependencies[k] for k in needed|{None}))
    unused=set(metrics)-needed-inline-{'_sum'}
    require(not unused,f'指标 {sorted(unused)} 未进入金额、归属或核验，检查是否漏接。')
    final={k:m for k,m in metrics.items() if k in needed or k=='_sum'}
    program=CalculationProgram(inputs,dict(population=pop,metrics=final,funding=funds,checks=checks),period)
    _check_unit_flow(program,evidence)
    program.output_dependencies=_output_dependencies(program,outs)
    return program


def calculate(program, plan):
    basis=program.basis()
    parts={}
    for k in plan['outputs']:
        exact=sum((Fraction(f.metrics[k]) for _,f in program._contexts.values()),Fraction(0))
        parts[plan['metrics'][k]['label']]=_decimal(_round(exact,plan['digits'],True))
    basis['components']=parts
    basis['totals']={**parts,'奖金合计':basis['totals']['奖金合计']}
    # The approval card, MCP, workbook and the published result must use the
    # same payable precision. Keep unrounded contributions in projects/sums.
    if basis['pool'] != basis['totals']['奖金合计']:
        basis['pool']=basis['totals']['奖金合计']
    basis['checks']['component_rounding']=basis['totals']['奖金合计']-sum(parts.values())
    return basis
