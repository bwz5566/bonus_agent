"""Compile a finite award expression language to CalculationProgram.

Use Python's parser for precedence only. No Python code, attributes, functions
or names from a model are evaluated. Cells are bound by the source adapter.
"""
from __future__ import annotations

import ast
from fractions import Fraction
from collections import defaultdict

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
            return self.lower(body, row)
        except ProgramError as exc:
            if not exc.metric:
                exc.metric = metric
            exc.details.update(expression=expression)
            raise
        except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
            raise ProgramError(f'{metric or "筛选条件"}的表达式无法解析，{str(exc)[:160]}',
                               metric=metric, kind='contract', details={'expression':expression}) from None

    def lower(self, n, row):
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
            require(not row and len(n.args)==1, f'{fn} 需要一个主表字段。')
            table,col=self.field(n.args[0])
            require(table==self.main, '跨表求和必须明确匹配条件。')
            return query('$project',fn,col,{})
        if fn=='case':
            require(len(n.args)>=3 and len(n.args)%2==1,'CASE 需按条件、结果成对填写，最后提供未命中的处理。')
            result=sub(n.args[-1])
            for test,val in reversed(list(zip(n.args[:-1:2],n.args[1:-1:2]))):
                result=op('if',sub(test),sub(val),result)
            return result
        require(fn in OPERATORS, f'没有这个运算 {fn}，请使用支持的运算组合。')
        return op(fn,*map(sub,n.args))


def build(inputs, plan, period, evidence):
    """Validate the entire graph before evaluating it on any material rows."""
    contract(plan,required=('main','keys','where','metrics','outputs','digits','sources'),
             optional=('person','checks'),label='核算计划')
    main=plan['main']
    require(isinstance(main,str) and main in inputs.datasets,'找不到指定的主表。',owner='scope_mapping')
    def check_refs(refs):
        require(isinstance(refs,list) and refs and all(isinstance(x,str) and x in evidence for x in refs),
                f'请引用案卷中真实的规则编号。当前引用为 {str(refs)[:150]}。')
        return list(dict.fromkeys(refs))
    refs=check_refs(plan['sources'])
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
    metrics['_sum']=dict(label='奖金合计',expr=amount[0] if len(amount)==1 else op('add',*amount),rules=refs)
    funds=dict(total='_sum',payable='_sum',alloc='_sum',destinations={},
               labels={'total':'奖金合计','alloc':'本期核算金额'},summary_digits=plan['digits'],rules=refs)
    checks=[]
    require(isinstance(plan.get('checks',[]),list),'核对要求须为列表。')
    for i,c in enumerate(plan.get('checks',[])):
        contract(c,required=('expr','message','sources'),label='业务校验')
        checks.append(dict(id=f'check{i}',expr=parser.parse(c['expr']),message=c['message'],rules=check_refs(c['sources'])))
    program=CalculationProgram(inputs,dict(population=pop,metrics=metrics,funding=funds,checks=checks),period)
    needed=set(outs)
    if person:needed.add(person)
    from bonus_core.engine.adaptive import _expression_refs
    for check in checks:
        needed.update(_expression_refs(check['expr'],'ref'))
    for k in reversed(program.order):
        if k in needed:needed.update(program.deps[k])
    unused=set(metrics)-needed-{'_sum'}
    require(not unused,f'指标 {sorted(unused)} 未进入金额、归属或核验，检查是否漏接。')
    return program


def calculate(program, plan):
    basis=program.basis()
    parts={}
    for k in plan['outputs']:
        exact=sum((Fraction(f.metrics[k]) for _,f in program._contexts.values()),Fraction(0))
        parts[plan['metrics'][k]['label']]=_decimal(_round(exact,plan['digits'],True))
    basis['components']=parts
    basis['totals']={**parts,'奖金合计':basis['totals']['奖金合计']}
    basis['checks']['component_rounding']=basis['totals']['奖金合计']-sum(parts.values())
    return basis
