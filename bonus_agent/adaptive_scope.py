"""Deterministic primary-scope repairs witnessed by actual physical bindings.

This layer never creates business rows, calculates an expected answer, or
chooses a business policy. Only equivalent numeric predicates and exact
physical projections may be canonicalized; the full compiler still validates
all original obligations, fields, rows, periods, and grouping afterwards.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re

from bonus_agent.recovery import fingerprint


def expression_fields(expr):
    if isinstance(expr,dict):
        if set(expr)=={'field'} and isinstance(expr['field'],str):return {expr['field']}
        return set().union(*(expression_fields(v) for v in expr.values()))
    if isinstance(expr,list):return set().union(*(expression_fields(v) for v in expr))
    return set()


def _local_predicate(expr):
    if isinstance(expr,dict):return not any(k in expr for k in ('query','agg','lookup','ref')) and all(_local_predicate(v) for v in expr.values())
    if isinstance(expr,list):return all(_local_predicate(v) for v in expr)
    return True


def _same_field_contract(a,b):
    return isinstance(a,dict) and isinstance(b,dict) and {k:v for k,v in a.items() if k not in ('rules','label')}=={k:v for k,v in b.items() if k not in ('rules','label')}


def normalize_primary_projection(scope,rules):
    """A key-only projection of the same raw rows is not an aggregate table.

    The repair is admitted only if the requested filter cannot execute on
    the chosen projection, and there is exactly one actual detail dataset
    with the same physical sources/ranges/filters and the same key bindings.
    A genuinely unique master, different source snapshot/relationship, or
    ambiguous alternative is never guessed or removed.
    """
    pop=scope.get('population',{});datasets=scope.get('datasets',{});chosen=pop.get('dataset') if isinstance(pop,dict) else None
    if not isinstance(datasets,dict) or not isinstance(chosen,str) or not all(isinstance(v,dict) for v in datasets.values()):return None
    alias=datasets.get(chosen)
    if not isinstance(alias,dict) or not isinstance(pop.get('keys'),list) or not _local_predicate(pop.get('where')):return None
    if not all(isinstance(x,str) for x in pop['keys']):return None
    if not {'label','fields','sources','grain','rules'}<=set(alias) or set(alias)-{'label','fields','sources','grain','rules','relationships','purpose'}:return None
    if alias.get('purpose','business')!='business' or not isinstance(alias.get('rules'),list) or not isinstance(pop.get('rules'),list):return None
    keys=set(pop['keys']);fields=alias.get('fields',{});needed=keys|expression_fields(pop.get('where'))
    if not isinstance(fields,dict) or not all(isinstance(v,dict) and isinstance(v.get('rules',[]),list) for v in fields.values()):return None
    if needed<=set(fields) or not keys<=set(fields) or alias.get('purpose')=='lookup' or alias.get('relationships'):return None
    grain=alias.get('grain',{})
    if not isinstance(grain,dict) or not {'kind','keys','duplicates'}<=set(grain) or set(grain)-{'kind','keys','duplicates','rules'} or grain.get('duplicates') not in ('error','identical'):return None
    grain_rules=grain.get('rules',[])
    if not isinstance(grain.get('keys'),list) or not all(isinstance(k,str) for k in grain['keys']) or not isinstance(grain_rules,list) or not all(isinstance(r,str) for r in grain_rules):return None
    if grain.get('kind')=='unique':
        if set(grain.get('keys',[]))!=keys or not grain_rules:return None
        # The original clauses must actually define grouping/identity, not
        # assert that each physical raw row is already unique.
        quotes=[str(rules.get(r,{}).get('quote','')) for r in grain_rules]
        if not all(q and re.search(r'组合|拼接|归为|归属|归类|项目编号|订单编号|合同编号|同一(?:项目|订单|合同|对象)|相同.{0,25}(?:项目|订单|合同|对象)',q)
                   and not re.search(r'原始.{0,25}(?:唯一|不得重复|不能重复)|物理.{0,25}(?:唯一|不得重复)|每行.{0,20}唯一',q) for q in quotes):return None
    elif grain.get('kind')!='detail':return None
    # An independent relationship may legitimately need the projection.
    if any(not isinstance(ds.get('relationships',[]),list) for ds in datasets.values()):return None
    if any(rel.get('dataset')==chosen or rel.get('target')==chosen or rel.get('from')==chosen or rel.get('to')==chosen
           for ds in datasets.values() for rel in (ds.get('relationships') or []) if isinstance(rel,dict)):return None
    def source_key(src):
        # Preserve all actual physical row constraints; only column
        # projections and per-nonshared absent-field evidence may differ.
        return fingerprint({k:v for k,v in src.items() if k not in ('columns','absent_fields')})
    def physical_sources(ds):
        srcs=ds.get('sources',[])
        if not isinstance(srcs,list) or not all(isinstance(s,dict) and isinstance(s.get('columns'),dict) and isinstance(s.get('absent_fields',{}),dict) for s in srcs):return {}
        v={source_key(s):s for s in srcs}
        return v if srcs and len(v)==len(srcs) else {}
    original=physical_sources(alias)
    if not original:return None
    matches=[]
    for ident,ds in datasets.items():
        if ident==chosen or not isinstance(ds.get('grain'),dict) or ds['grain'].get('kind')!='detail' or ds.get('purpose','business')!='business' or not isinstance(ds.get('rules'),list):continue
        dest_fields=ds.get('fields',{})
        if not isinstance(dest_fields,dict) or not (needed|set(fields))<=set(dest_fields) or not all(_same_field_contract(f,dest_fields[k]) and isinstance(dest_fields[k].get('rules',[]),list) for k,f in fields.items()):continue
        actual=physical_sources(ds)
        if not actual or set(actual)!=set(original):continue
        same=True
        for signature,s in original.items():
            t=actual[signature]
            for field in fields:
                if s.get('columns',{}).get(field)!=t.get('columns',{}).get(field) or s.get('absent_fields',{}).get(field)!=t.get('absent_fields',{}).get(field):same=False;break
            if not same:break
        if same:matches.append(ident)
    if len(matches)!=1:return None
    dest=matches[0];actual=datasets[dest]
    actual['rules']=list(dict.fromkeys(actual.get('rules',[])+alias.get('rules',[])))
    for key,f in fields.items():
        if f.get('rules'):actual['fields'][key]['rules']=list(dict.fromkeys(actual['fields'][key].get('rules',[])+f['rules']))
    pop['rules']=list(dict.fromkeys(pop.get('rules',[])+grain_rules));pop['dataset']=dest
    del datasets[chosen]
    return {'old_projection':chosen,'actual_detail_dataset':dest,'missing_filter_fields':sorted(needed-set(fields)),
        'physical_sources':[s.get('sheet') for s in alias['sources']],'key_fields':pop['keys'],'grouping_rules':grain_rules,
        'proof':'实际相同物理来源、行范围、筛选及全部共有字段绑定；真实明细包含所需过滤字段，按原主键由引擎分组，不生成伪聚合源。'}


def normalize_exact_numeric_predicates(expr,fields):
    """Canonicalize exact identities on non-null real numeric fields.

    x != -x iff x != 0; |x| != 0 iff x != 0. No sign restriction is
    introduced. Nullable/non-numeric fields and arbitrary algebra stay
    unchanged, so errors and different business predicates are not hidden.
    """
    def numeric_field(v):
        return isinstance(v,dict) and set(v)=={'field'} and isinstance(v['field'],str) and isinstance(fields.get(v['field']),dict) and fields[v['field']].get('kind') in ('number','money','ratio') and fields[v['field']].get('nullable') is False
    def literal_zero(v):
        try:
            if type(v) is bool:return False
            if isinstance(v,(int,float,Decimal)):return Decimal(str(v))==0
            if isinstance(v,dict) and set(v)=={'num'}:return Decimal(str(v['num']))==0
            if isinstance(v,dict) and set(v)=={'op','args'} and v.get('op') in ('neg','abs') and isinstance(v.get('args'),list) and len(v['args'])==1:return literal_zero(v['args'][0])
        except (InvalidOperation,ValueError,TypeError):pass
        return False
    def unary(v,op,operand):return isinstance(v,dict) and set(v)=={'op','args'} and v.get('op')==op and v.get('args')==[operand]
    def canonical_zero(op,f):return {'op':op,'args':[deepcopy(f),0]}
    def walk(v):
        if isinstance(v,list):return [walk(x) for x in v]
        if not isinstance(v,dict):return v
        if 'query' in v:return deepcopy(v)  # a different actual row scope
        result={k:walk(x) for k,x in v.items()}
        if set(result)!={'op','args'} or not isinstance(result['args'],list):return result
        op=result['op'];args=result['args']
        if op in ('eq','ne') and len(args)==2:
            for a,b in (args,args[::-1]):
                if numeric_field(a) and (literal_zero(b) or unary(b,'neg',a)):return canonical_zero(op,a)
                if isinstance(a,dict) and set(a)=={'op','args'} and a.get('op') in ('abs','neg') and isinstance(a['args'],list) and len(a['args'])==1 and numeric_field(a['args'][0]) and literal_zero(b):return canonical_zero(op,a['args'][0])
        if op=='not' and len(args)==1 and isinstance(args[0],dict) and set(args[0])=={'op','args'} and args[0].get('op') in ('eq','ne') and isinstance(args[0].get('args'),list):
            sub=args[0].get('args',[])
            if len(sub)==2 and numeric_field(sub[0]) and literal_zero(sub[1]):return canonical_zero('ne' if args[0]['op']=='eq' else 'eq',sub[0])
        if op in ('and','or'):
            # Pure predicate expressions with the same structure have the
            # same truth value; preserve short-circuit order for all others.
            seen=set();dedup=[]
            for a in args:
                h=fingerprint(a)
                if h not in seen:seen.add(h);dedup.append(a)
            if len(dedup)==1 and len(args)>1:return dedup[0]
            if len(dedup)==2:
                def signed(p):
                    if not isinstance(p,dict) or set(p)!={'op','args'} or p.get('op') not in ('lt','le','gt','ge') or not isinstance(p.get('args'),list) or len(p['args'])!=2:return None
                    a,b=p['args'];name=p['op']
                    if numeric_field(a) and literal_zero(b):return a,name
                    if numeric_field(b) and literal_zero(a):return b,{'lt':'gt','le':'ge','gt':'lt','ge':'le'}[name]
                    return None
                left,right=map(signed,dedup)
                if left and right and left[0]==right[0]:
                    if op=='or' and {left[1],right[1]}=={'lt','gt'}:return canonical_zero('ne',left[0])
                    if op=='and' and {left[1],right[1]}=={'le','ge'}:return canonical_zero('eq',left[0])
            result['args']=dedup
        return result
    result=walk(expr)
    return result,({'before':expr,'after':result,'proof':'非空数值字段的精确代数/布尔等价；不改变正、负、零值或其他实际参与条件。'} if result!=expr else None)
