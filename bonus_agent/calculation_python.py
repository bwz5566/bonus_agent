"""Interpret a read-only subset of Python over verified, typed case rows.

The parser never imports or executes submitted source. Only these literal
operations on plain data exist. There are no host objects in the namespace.
"""
from __future__ import annotations

import ast
import json
import operator
import time
from decimal import Decimal, localcontext
from datetime import date

from .calculation_inquiry import _records
from .calculation_run import NeedEvidence, TechnicalStop, fingerprint


def require(test, message):
    if not test:
        raise ValueError(message)


def delta(month, start):
    m = str(month).replace("-", "")
    d = date.fromisoformat(start)
    if len(m) != 6 or not m.isdecimal() or not 1 <= int(m[4:]) <= 12:
        raise ValueError("月份必须为 YYYYMM。")
    return 12*(int(m[:4])-d.year)+int(m[4:])-d.month


def scalar(x):
    if isinstance(x, date):
        return x.isoformat()
    return x


def plain(x):
    return type(x) in (type(None), int, str, bool, Decimal)


def hashable(x):
    """Bound total structure as well as depth, including shared sub-tuples."""
    if plain(x):
        return True
    todo=[(x,0)]
    size=1
    while todo:
        item,depth=todo.pop()
        if plain(item):
            continue
        if type(item) is not tuple or depth>=8 or size+len(item)>96:
            return False
        size+=len(item)
        todo.extend((child,depth+1) for child in item)
    return True


def export_data(value):
    """Finite JSON with explicit decimal precision. No partial payloads."""
    seen, active = {}, set()
    def normalize(x):
        if plain(x):
            return str(x) if type(x) is Decimal else x
        require(id(x) not in active and len(active)<64,"结果存在循环引用或嵌套过深。")
        if id(x) in seen:
            return seen[id(x)]
        active.add(id(x))
        if type(x) is dict:
            if all(type(k) is str for k in x):
                converted={k:normalize(v) for k,v in x.items()}
            else:
                converted=[[normalize(k),normalize(v)] for k,v in x.items()]
        else:
            require(type(x) in (set,list,tuple),"结果需为数值、文字或可导出的容器。")
            converted=[normalize(v) for v in (sorted(x,key=repr) if type(x) is set else x)]
        active.remove(id(x))
        seen[id(x)]=converted
        return converted
    encoder = json.JSONEncoder(ensure_ascii=False,allow_nan=False, separators=(",",":"))
    result, size = [], 0
    for chunk in encoder.iterencode(normalize(value)):
        size += len(chunk)
        require(size <= 8_000_000 and len(result)<1_000_000,"查证结果过大，请按原表分组核对，未截断或采纳结果。")
        result.append(chunk)
    return json.loads("".join(result))


_ARITH = {ast.Add:operator.add, ast.Sub:operator.sub, ast.Mult:operator.mul,
          ast.Div:operator.truediv, ast.FloorDiv:operator.floordiv, ast.Mod:operator.mod}
_CMP = {ast.Eq:operator.eq, ast.NotEq:operator.ne, ast.Lt:operator.lt, ast.Gt:operator.gt,
        ast.LtE:operator.le, ast.GtE:operator.ge, ast.Is:operator.is_, ast.IsNot:operator.is_not,
        ast.In:lambda a,b:a in b,ast.NotIn:lambda a,b:a not in b}
_NODES = (ast.Module,ast.Assign,ast.AugAssign,ast.For,ast.If,ast.Continue,ast.Pass,ast.Expr,ast.Load,ast.Store,
          ast.Constant,ast.Name,ast.List,ast.Tuple,ast.Dict,ast.Set,ast.Subscript,ast.Slice,ast.Call,ast.Attribute,
          ast.ListComp,ast.DictComp,ast.SetComp,ast.GeneratorExp,ast.comprehension,ast.IfExp,
          ast.BoolOp,ast.And,ast.Or,ast.Compare,ast.UnaryOp,ast.Not,ast.USub,ast.UAdd,ast.BinOp,*_ARITH,*_CMP)


def trial_formulas(packet):
    """Only offer the current caller's actual metric expressions, never a proposed replacement."""
    if not isinstance(packet,dict):
        return {}
    source=packet.get("expressions",packet.get("actual_expressions"))
    if source is None and isinstance(packet.get("program"),dict):
        source=packet["program"].get("metrics")
    if isinstance(source,dict):
        return {k:v[1] for k,v in source.items() if isinstance(v,(list,tuple)) and len(v)>=2
                and isinstance(v[1],str)}
    if isinstance(source,list):
        return {v[0]:v[2] for v in source if isinstance(v,(list,tuple)) and len(v)>=3
                and isinstance(v[0],str) and isinstance(v[2],str)}
    return {}


WORD_HELP = (" 可在只读 Python 中用 word('R编号') 核实本案 Word 独立段落，返回 text、controls、"
             "text_runs、bold_runs。控件 kind 为 checkbox 时 checked 是原始状态，None 表示未知。"
             "段内无控件、加粗或占位文字都不能单独证明已选择。")


class Inspector:
    def __init__(self, inv, binding, read, *, execution=None, report=None, selection=None, word=None):
        self.inv, self.binding, self.read = inv, binding, read
        self.word=word
        self.report=report
        self.selection=selection
        self.formulas=trial_formulas(execution)
        self.examples=[]
        self.trees={}
        self.engine=None
        self.coverage = {}
        self.env = {}
        self.mutable = {}
        self.source = {}
        self.fuel = 9_000_000
        self.storage = 36_000_000
        self.deadline = time.monotonic() + 75
        self.line = 0

    def cost(self, n=1, space=0):
        self.fuel -= n
        self.storage -= space
        if self.fuel < 0 or self.storage < 0 or time.monotonic() > self.deadline:
            raise ValueError("单次查证超出资源范围，请减少重复扫描、按键建索引或分组查证。")

    def own(self, x):
        self.cost(space=80+16*len(x))
        self.mutable[id(x)]=x
        return x

    def trial(self, name, metrics, keys=None):
        """Evaluate one current scalar expression under explicit hypothetical inputs."""
        from bonus_core.engine.adaptive import Context, ProgramError
        from .calculation_conditions import _interpreter
        from .calculation_expression import expression
        require(type(name) is str and name in self.formulas,"只能试算本步实际提供的指标代号。")
        def inputs(values):
            require(type(values) is dict and all(type(k) is str and plain(v) for k,v in values.items()),
                    "试算输入应为代号和单值的字典。")
            self.cost(len(values),space=sum(96+4*len(k)+(4*len(v) if type(v) is str else 0)
                                            for k,v in values.items()))
            return {k:Decimal(self.number(v)) if type(v) in (Decimal,int) else v for k,v in values.items()}
        ctx=Context(metrics=inputs(metrics),keys=inputs({} if keys is None else keys))
        formula=self.formulas[name]
        self.cost(100+len(formula),space=512+len(formula)*4)
        if name not in self.trees:
            tree=expression(formula)
            todo=[tree]
            refs,fields=set(),set()
            while todo:
                term=todo.pop()
                if not isinstance(term,dict):
                    continue
                if "op" in term:
                    todo.extend(term["args"])
                elif "ref" in term:
                    refs.add(term["ref"])
                elif "key" in term:
                    fields.add(term["key"])
                else:
                    require(set(term)=={"num"},"只支持普通标量公式。跨表查询、期间或阶梯须单独查证。")
            self.trees[name]=tree,refs,fields
        tree,refs,fields=self.trees[name]
        require(ctx.metrics.keys()==refs and ctx.keys.keys()==fields,
                f"请按实际公式填写 M 指标 {sorted(refs)} 及 K 键 {sorted(fields)}，空值显式填 None。")
        if self.engine is None:
            self.engine=_interpreter(self.inv.get("scope",{}).get("period"),["key"])
        try:
            with localcontext() as decimal_context:
                decimal_context.prec=40
                value=scalar(self.engine.eval(tree,ctx))
            require(plain(value),"该指标无法作为标量试算。")
            if type(value) is str:
                self.cost(space=4*len(value))
            if type(value) in (Decimal,int):
                self.number(value)
            result={"status":"value","value":value}
        except (ProgramError,ArithmeticError) as exc:
            result={"status":"error","detail":str(exc)[:240]}
        self.examples.append(dict(metric=name,expression=formula,metrics=ctx.metrics,keys=ctx.keys,outcome=result))
        return result

    def rows(self, alias, *cols):
        if len(cols)==1 and type(cols[0]) in (list,tuple):
            cols=tuple(cols[0])
        spec = self.binding["tables"][alias]
        choices = spec.get("parts", [spec])[0]["fields"]
        cols = cols or tuple(choices)
        require(all(isinstance(c,str) and c in choices and c!="_loc" for c in cols),
                "rows 使用已绑定的表、字段代号。")
        ident = (alias, cols)
        if ident not in self.source:
            parts, data = {}, []
            for location, row in _records(self.read,self.inv,self.binding,alias,cols,bound=True):
                self.cost(len(cols),160+32*len(cols))
                data.append(dict(_loc=location,**{k:scalar(v) for k,v in row.items()}))
                part = location.rsplit("第",1)[0]
                parts[part] = parts.get(part,0)+1
            require(data,"原表无可查证记录。")
            self.source[ident] = data
            self.coverage[len(self.source)] = dict(table=alias,columns=list(cols),count=len(data),sources=parts)
        return self.source[ident]

    def delivered(self, kind, *args):
        require(self.report is not None,"本阶段还没有可核对的计算结果。")
        require(all(type(x) is str for x in args),"请指定本版结果视图或工作表和区域。")
        key=("report",kind,args)
        if key not in self.source:
            if kind=="cells":
                require(len(args)==2,"cells 需要工作表和区域。")
                rows=self.report.cells(*args,self.cost)
            else:
                require(len(args)==1 and args[0] in self.report.tables,"视图不属于本步核算结果。")
                rows=self.report.tables[args[0]]
                self.cost(len(rows),space=len(rows)*16)
            self.source[key]=rows
            self.coverage[len(self.source)] = dict(view=kind,selection=list(args),count=len(rows),
                result_id=self.report.index["result_id"],sha256=self.report.index["sha256"])
        return self.source[key]

    def number(self,x):
        require(type(x) in (Decimal,int,bool),"此操作需要数值。")
        if type(x) is int:
            require(x.bit_length()<=420,"整数超过范围。")
        elif type(x) is Decimal:
            require(x.is_finite() and len(x.as_tuple().digits)<=128 and abs(x.as_tuple().exponent)<=128,
                    "小数超过范围。")
        return x

    def combine(self, op, a, b):
        if isinstance(op,ast.Add) and isinstance(a,str) and isinstance(b,str):
            self.cost(space=4*(len(a)+len(b)))
            require(len(a)+len(b)<=8192,"文字太长。")
            return a+b
        if isinstance(op,ast.Div):
            a=Decimal(self.number(a))
        return self.number(_ARITH[type(op)](self.number(a),self.number(b)))

    def items(self, x):
        require(type(x) in (list,tuple,dict,set,str), f"需要可遍历的数据集合，实际是 {type(x).__name__}。")
        self.cost(len(x))
        return x

    def invoke(self,node):
        f = node.func
        args = [self.expr(a) for a in node.args]
        if isinstance(f,ast.Attribute):
            base, name = self.expr(f.value), f.attr
            if type(base) is dict:
                if name=="get" and args:
                    require(hashable(args[0]),"字典查找键应为简单值或元组，列表请先用 tuple 转为元组。")
                    return base.get(*args)
                if name=="setdefault" and id(base) in self.mutable and len(args) in (1,2) and hashable(args[0]):
                    self.cost(space=64)
                    return base.setdefault(*args)
                if name in ("items","keys","values") and not args:
                    self.cost(len(base),64*len(base))
                    return list({"items":base.items,"keys":base.keys,"values":base.values}[name]())
            if type(base) is list and name=="append" and len(args)==1 and id(base) in self.mutable:
                self.cost(space=32)
                base.append(args[0])
                return None
            if type(base) is set and name=="add" and len(args)==1 and hashable(args[0]) and id(base) in self.mutable:
                self.cost(space=64)
                base.add(args[0])
                return None
            if type(base) is str and name in {"strip","lower","upper","casefold"} and not args:
                self.cost(space=8*len(base))
                return {"strip":str.strip,"lower":str.lower,"upper":str.upper,"casefold":str.casefold}[name](base)
            if type(base) is str and name in {"startswith","endswith"} and len(args)==1 and type(args[0]) is str:
                return (str.startswith if name=="startswith" else str.endswith)(base,args[0])
            raise ValueError("方法不支持或试图改写只读原表。")
        require(isinstance(f,ast.Name),"只支持查证函数。")
        name=f.id
        if name=="rows":
            return self.rows(*args)
        if name=="word":
            require(self.word and len(args)==1 and type(args[0]) is str,"word 需要本案 Word 段落的 R 编号。")
            key=("word",args[0])
            if key not in self.source:
                row=self.word(args[0])
                extra = sum(len(str(v))+12 for k in ("cells","headings") for v in row.get(k,[]))
                size = len(row["text"])+extra
                controls = len(row["controls"] or [])
                self.cost(controls+size,256+160*controls+4*size)
                self.source[key]=row
                self.coverage[len(self.source)]=dict(view="word",count=1,source=row["source"],
                                                     reference=args[0],sha256=row["sha256"])
            return self.source[key]
        if name=="population":
            require(self.selection is not None and args,"当前还没有已核对的筛选结果。")
            fields=tuple(args[1]) if len(args)==2 and type(args[1]) in (list,tuple) else tuple(args[1:])
            require(type(args[0]) is str and all(type(x) is str for x in fields),"需要选择范围和主表字段代号。")
            key=("membership",args[0],fields)
            if key not in self.source:
                data=self.selection.rows(args[0],fields,self.cost)
                self.source[key]=data
                self.coverage[len(self.source)]=dict(view=name,selection=[args[0],*fields],count=len(data),
                    membership=self.selection.receipt["membership"],plan_digest=self.selection.receipt["plan_digest"])
            return self.source[key]
        if name in ("results","cells"):
            return self.delivered(name,*args)
        if name=="trial":
            require(self.formulas,"本步未提供实际表达式，不能试算。可查原表或说明缺少的公式。")
            return self.trial(*args)
        if name=="month_diff" and all(plain(v) for v in args):
            return delta(*args)
        if name in ("dict","set","list") and not args:
            return self.own({"dict":dict,"set":set,"list":list}[name]())
        if name in ("min","max") and len(args)>1 and all(plain(v) for v in args):
            return (min if name=="min" else max)(args)
        require(len(args)==1, f"请核对函数 {name} 和参数个数。")
        a=args[0]
        if name=="len" and type(a) in (str,dict,list,set,tuple):
            return len(a)
        if name in ("int","str","Decimal","abs","bool") and plain(a):
            if name=="str":
                return str(a)
            if name=="bool":
                return bool(a)
            if type(a) is str:
                require(len(a)<170,"数字过长。")
            return self.number({"int":int,"Decimal":Decimal,"abs":abs}[name](a))
        require(name in ("min","max","sorted","set","sum","any","all","tuple","list"),
                f"未知查证函数 {name}。请用已支持的函数或拆成 for 循环。")
        vals = self.items(a)
        if name in ("min","max","sorted","set","sum","any","all","tuple","list"):
            self.cost(len(vals),16*len(vals))
            if name=="list":
                return self.own(list(vals))
            if name=="tuple":
                return tuple(vals)
            require(all(hashable(v) for v in vals),"汇总项需为简单值或短键。")
            if name=="set":
                return self.own(set(vals))
            if name=="sum":
                return self.number(sum(self.number(v) for v in vals))
            return {"min":min,"max":max,"sorted":sorted,"any":any,"all":all}[name](vals)
        raise ValueError(f"未知查证函数 {name}。")

    def assign(self,target,value):
        if isinstance(target,ast.Name):
            self.env[target.id]=value
            return
        if isinstance(target,(ast.Tuple,ast.List)):
            require(type(value) in (tuple,list) and len(target.elts)==len(value),"解包字段数不符。")
            for child,x in zip(target.elts,value):
                self.assign(child,x)
            return
        if isinstance(target,ast.Subscript):
            dest, key = self.expr(target.value), self.expr(target.slice)
            if type(dest) is list and id(dest) in self.mutable and type(key) is int:
                dest[key]=value
                return
            require(type(dest) is dict and id(dest) in self.mutable and hashable(key),
                    "只能修改本次新建的索引字典。")
            self.cost(space=64)
            dest[key]=value
            return
        raise ValueError("不允许这种赋值。")

    def expr(self,n):
        self.cost()
        if isinstance(n,ast.Name):
            return self.env[n.id]
        if isinstance(n,ast.Constant):
            if isinstance(n.value,float):
                return self.literals[n]
            require(plain(n.value),"仅支持标量常量。")
            return self.number(n.value) if type(n.value) is int else n.value
        if isinstance(n,ast.Call):
            return self.invoke(n)
        if isinstance(n,ast.Subscript):
            base=self.expr(n.value)
            require(type(base) in (list,tuple,str,dict),"不能从该值读取字段。")
            if isinstance(n.slice,ast.Slice):
                selector = slice(*(self.expr(v) if v else None for v in (n.slice.lower,n.slice.upper,n.slice.step)))
                self.cost(space=16*len(range(*selector.indices(len(base)))))
                return base[selector]
            index=self.expr(n.slice)
            require(hashable(index),"无效索引。")
            return base[index]
        if isinstance(n,ast.BinOp):
            return self.combine(n.op,self.expr(n.left),self.expr(n.right))
        if isinstance(n,ast.UnaryOp):
            v=self.expr(n.operand)
            if isinstance(n.op,ast.Not):
                return not v
            return -self.number(v) if isinstance(n.op,ast.USub) else self.number(v)
        if isinstance(n,ast.BoolOp):
            for part in n.values:
                value=self.expr(part)
                if bool(value)==isinstance(n.op,ast.Or):
                    break
            return value
        if isinstance(n,ast.Compare):
            a=self.expr(n.left)
            for op,other in zip(n.ops,n.comparators):
                b=self.expr(other)
                if isinstance(op,(ast.In,ast.NotIn)):
                    require(hashable(a) and type(b) in (dict,set,list,tuple,str),"成员检查只支持标量或短键。")
                    if type(b) in (list,tuple,str):
                        self.cost(len(b))
                        require(type(b) is str or all(hashable(x) for x in b),"请按简单值或键比较。")
                elif isinstance(op,(ast.Is,ast.IsNot)):
                    require(b is None or type(b) is bool,"is 仅用于 None 或布尔值。")
                else:
                    require(hashable(a) and hashable(b),"只支持标量或短键比较。")
                if not _CMP[type(op)](a,b):
                    return False
                a=b
            return True
        if isinstance(n,ast.IfExp):
            return self.expr(n.body if self.expr(n.test) else n.orelse)
        if isinstance(n,(ast.List,ast.Tuple,ast.Set)):
            values=[self.expr(v) for v in n.elts]
            if isinstance(n,ast.Tuple):
                self.cost(space=64+16*len(values))
                return tuple(values)
            if isinstance(n,ast.Set):
                require(all(hashable(x) for x in values),"集合元素需为标量或短键。")
                return self.own(set(values))
            return self.own(values)
        if isinstance(n,ast.Dict):
            result=self.own({})
            for key,v in zip(n.keys,n.values):
                k=self.expr(key)
                require(hashable(k),"无效字典键。")
                self.cost(space=64)
                result[k]=self.expr(v)
            return result
        if isinstance(n,(ast.ListComp,ast.GeneratorExp,ast.DictComp,ast.SetComp)):
            require(len(n.generators)==1,"请将多层推导式拆成单层或 for 循环。")
            gen=n.generators[0]
            old=self.env
            self.env=old.copy()
            dest=self.own({} if isinstance(n,ast.DictComp) else set() if isinstance(n,ast.SetComp) else [])
            try:
                for v in self.items(self.expr(gen.iter)):
                    self.assign(gen.target,v)
                    if all(self.expr(clause) for clause in gen.ifs):
                        self.cost(space=64)
                        if isinstance(n,ast.DictComp):
                            k=self.expr(n.key)
                            require(hashable(k),"无效字典键。")
                            dest[k]=self.expr(n.value)
                        elif isinstance(n,ast.SetComp):
                            x=self.expr(n.elt)
                            require(hashable(x),"无效集合值。")
                            dest.add(x)
                        else:
                            dest.append(self.expr(n.elt))
            finally:
                self.env=old
            return dest
        raise ValueError("表达式不支持，请使用简单的 Python 数据处理语句。")

    def block(self,body):
        for n in body:
            self.line=n.lineno
            self.cost()
            if isinstance(n,ast.Assign):
                value=self.expr(n.value)
                for dest in n.targets:
                    self.assign(dest,value)
            elif isinstance(n,ast.AugAssign):
                self.assign(n.target,self.combine(n.op,self.expr(n.target),self.expr(n.value)))
            elif isinstance(n,ast.For):
                require(not n.orelse,"不支持 for-else。")
                for x in self.items(self.expr(n.iter)):
                    self.assign(n.target,x)
                    self.block(n.body)
            elif isinstance(n,ast.If):
                if self.block(n.body if self.expr(n.test) else n.orelse):
                    return True
            elif isinstance(n,ast.Continue):
                return True
            elif isinstance(n,ast.Expr):
                self.expr(n.value)
            elif not isinstance(n,ast.Pass):
                raise ValueError("仅支持赋值、for、if 和查证函数。")
        return False

    def run(self,code):
        try:
            require(type(code) is str and 0<len(code)<=12000, "请提供 1–12000 字符的 Python 源码。")
            tree=ast.parse(code)
            self.literals={}
            for n in ast.walk(tree):
                require(isinstance(n,_NODES),f"查证不支持 {type(n).__name__}。")
                if isinstance(n,ast.Constant) and type(n.value) is float:
                    self.literals[n]=self.number(Decimal(ast.get_source_segment(code,n)))
                if isinstance(n,ast.Name):
                    require(not n.id.startswith("__"),"不能访问内部名称。")
                if isinstance(n,ast.Attribute):
                    require(not n.attr.startswith("_"),"不能访问内部属性。")
                if isinstance(n,ast.comprehension):
                    require(not n.is_async and isinstance(n.target,(ast.Name,ast.Tuple)), "不支持这种推导式。")
            with localcontext() as ctx:
                ctx.prec=48
                require(not self.block(tree.body),"continue 只能在 for 内使用。")
                require((self.coverage or self.examples) and "result" in self.env,
                        "必须通过 rows 读取本案数据并赋值 result。" if not self.formulas
                        else "请用 rows 查原表或 trial 试算现有公式，并赋值 result。")
                value=self.env["result"]
                if self.examples:
                    value=dict(result=value,simulations=self.examples,
                               notice="模拟输入，仅验证当前单个表达式，不能证明原表事实、业务口径或整条计算正确。")
                value=export_data(value)
            return dict(code=code,reads=list(self.coverage.values()),output=value,
                        digest=fingerprint([list(self.coverage.values()),value]))
        except TechnicalStop:
            raise
        except (ValueError,KeyError,TypeError,IndexError,SyntaxError,ArithmeticError,RuntimeError) as exc:
            line=self.line or getattr(exc,"lineno",0) or 0
            source=code.splitlines() if isinstance(code,str) else []
            fragment=source[line-1].strip()[:160] if 0<line<=len(source) else ""
            raise NeedEvidence(f"Python 查证第{line}行未完成。{fragment}。{str(exc)[:240]}") from exc
