"""Exact structural reconciliation of multiple original funding formulas.

The same original money can be expressed as a combined freeze and as several
separate destinations. Only identities that hold symbolically in *every*
Boolean branch are recognized; equal current samples are not proof. Each
identity is also installed as an actual per-object dual-path engine check.
"""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
from itertools import combinations

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def _ref(name):return {'ref':name}


def _sum(names):
    return _ref(names[0]) if len(names)==1 else {'op':'add','args':[_ref(x) for x in names]}


class _Unknown(Exception):pass
class _NeedPredicate(Exception):pass


def symbolic_identity(left,right,metrics,*,max_predicates=8,max_cases=64):
    from bonus_agent.adaptive_rules import _signature
    predicates={};branches=[]
    def canonical(expr):return fingerprint(_signature(expr))
    def boolean(expr,seen=()):
        positive=True
        while isinstance(expr,dict):
            if set(expr)=={'ref'}:
                mid=expr['ref'];m=metrics.get(mid,{})
                if m.get('type')!='bool' or mid in seen:raise _Unknown
                seen=(*seen,mid);expr=m['expr'];continue
            op=expr.get('op');args=expr.get('args',[])
            if op=='not' and len(args)==1:positive=not positive;expr=args[0];continue
            if op in ('eq','ne') and len(args)==2 and sum(type(x) is bool for x in args)==1:
                a,b=args;flag=b if type(b) is bool else a
                expr=a if type(b) is bool else b;positive=positive==(flag if op=='eq' else not flag);continue
            break
        if type(expr) is bool:return None,expr==positive
        if expr is None:raise _Unknown
        key=canonical(expr);predicates[key]=deepcopy(expr)
        if len(predicates)>max_predicates:raise _Unknown
        return key,positive
    def combine(parts):
        out=defaultdict(Fraction)
        for coeff,terms in parts:
            for atom,value in terms.items():out[atom]+=coeff*value
        return {k:v for k,v in out.items() if v}
    def linear(value,env,seen=()):
        if isinstance(value,bool) or value is None:raise _Unknown
        if isinstance(value,(int,float,Decimal,Fraction)) or isinstance(value,dict) and set(value)=={'num'}:
            raw=value['num'] if isinstance(value,dict) else value
            number=raw if isinstance(raw,Fraction) else Fraction(Decimal(str(raw)))
            return {'constant':number} if number else {}
        if not isinstance(value,dict):raise _Unknown
        if set(value)=={'ref'}:
            mid=value['ref'];m=metrics.get(mid,{})
            if mid in seen or m.get('type')!='number':raise _Unknown
            return linear(m['expr'],env,(*seen,mid))
        op=value.get('op');args=value.get('args',[])
        if op=='if' and len(args)==3:
            key,positive=boolean(args[0]);truth=positive if key is None else (env[key]==positive if key in env else None)
            if truth is None:raise _NeedPredicate(key)
            return linear(args[1] if truth else args[2],env,seen)
        if op in ('add','sub') and args:
            return combine((Fraction(-1) if op=='sub' and i else Fraction(1),linear(v,env,seen)) for i,v in enumerate(args))
        # Multiplication, division, thresholds, rounding and source queries
        # are opaque structural atoms. Never cancel based on sample amounts,
        # substitute rounded money for raw, or assume unproved nonlinear laws.
        return {'atom:'+canonical(value):Fraction(1)}
    def compare(env):
        if len(branches)>=max_cases:raise _Unknown
        try:a,b=linear(left,env),linear(right,env)
        except _NeedPredicate as exc:
            key=exc.args[0]
            return compare({**env,key:False}) and compare({**env,key:True})
        if a!=b:return False
        branches.append({'conditions':dict(sorted(env.items())),'identical_terms':len(a)})
        return True
    try:
        if not compare({}):return None
    except (_Unknown,ProgramError,ValueError,KeyError,TypeError,ArithmeticError):return None
    return {'version':'exact_piecewise_funding_identity_v1','left':deepcopy(left),'right':deepcopy(right),
        'actual_boolean_predicates':predicates,'all_branch_cases':branches,'all_signed_linear_terms_equal':True}


def _financial_reach(metrics,funding):
    def refs(v):
        if isinstance(v,dict):
            if set(v)=={'ref'}:yield v['ref']
            else:
                for x in v.values():yield from refs(x)
        elif isinstance(v,list):
            for x in v:yield from refs(x)
    todo=[funding[x] for x in ('total','payable','alloc')]+list(funding['destinations']);reachable=set()
    while todo:
        mid=todo.pop()
        if mid in reachable or mid not in metrics:continue
        reachable.add(mid);todo.extend(refs(metrics[mid]['expr']))
    return reachable


def _hold_formulae(metrics,bindings,rules):
    return [(rid,b['target']) for rid,b in bindings.items() if rid in rules and rules[rid]['phase']=='hold_policy' and rules[rid].get('formula') and b.get('target') in metrics and metrics[b['target']].get('type')=='number']


def possible_funding_equivalences(metrics,bindings,rules,*,limit=20):
    """Small actual symbolic witnesses for the financial mapping reviewer."""
    mids=[k for k,v in metrics.items() if v.get('type')=='number' and v.get('owner')=='hold_policy']
    if len(mids)>limit:return {}
    result={}
    for rid,target in _hold_formulae(metrics,bindings,rules):
        others=[x for x in mids if x!=target];matches=[]
        for group in [*(tuple([x]) for x in others),*combinations(others,2)]:
            if proof:=symbolic_identity(_ref(target),_sum(group),metrics):
                matches.append({'actual_formula_target':target,'actual_equal_metrics':list(group),'proof':proof})
                if len(matches)>=3:break
        if matches:result[rid]=matches
    return result


def normalize_equivalent_rounding_source(metrics,funding):
    """Canonicalize a provably equal raw balance to the actual round input.

    This preserves the executor's strict no-hidden-money-at-rounding rule.
    A distinct raw expression that merely has the same current amounts is
    never a substitute. The caller revalidates the normalized real mapping.
    """
    if not isinstance(funding,dict):return None
    alloc=funding.get('alloc');payable=funding.get('payable')
    if not isinstance(alloc,str) or not isinstance(payable,str) or alloc not in metrics or payable not in metrics:return None
    tree=metrics[alloc]['expr'];seen={alloc}
    while isinstance(tree,dict) and set(tree)=={'ref'}:
        mid=tree['ref']
        if mid in seen or mid not in metrics:return None
        seen.add(mid);tree=metrics[mid]['expr']
    args=tree.get('args',[]) if isinstance(tree,dict) and tree.get('op')=='round' else []
    if len(args)!=2 or not isinstance(args[0],dict) or set(args[0])!={'ref'}:return None
    raw=args[0]['ref']
    if raw==payable or raw not in metrics or raw in funding.get('destinations',{}):return None
    proof=symbolic_identity(_ref(payable),_ref(raw),metrics)
    if proof is None:return None
    funding['payable']=raw
    return {'requested_payable':payable,'actual_rounding_source':raw,'actual_alloc':alloc,'proof':proof}


def funding_equivalences(metrics,bindings,rules,funding,checks):
    """Use only actual selected funding endpoints. Install real checks."""
    if not isinstance(funding,dict) or not all(k in funding for k in ('total','payable','alloc','destinations')) or not isinstance(funding['destinations'],dict):return {},[]
    reachable=_financial_reach(metrics,funding)
    dest=list(funding['destinations']);targets=[(k,[funding[k]]) for k in ('payable','total','alloc')]
    targets.extend(('destination',[x]) for x in dest)
    if len(dest)>1:targets.append(('all_destinations',dest))
    result={};generated=[];used={c['id'] for c in checks}
    for rid,target in _hold_formulae(metrics,bindings,rules):
        if target in reachable:continue
        for kind,names in targets:
            if not (proof:=symbolic_identity(_ref(target),_sum(names),metrics)):continue
            cid='source_funding_equivalence:'+rid
            while cid in used:cid+='_'  # preserve actual model checks
            used.add(cid)
            check={'id':cid,'expr':{'op':'eq','args':[_ref(target),_sum(names)]},'message':f'{rid} 原文等价资金公式与实际资金去向逐对象对账不一致','rules':[rid],'owner':'hold_policy'}
            generated.append(check);result[rid]={'target':target,'funding_role':kind,'actual_funding_metrics':names,
                'symbolic_identity':proof,'actual_executable_check':check}
            break
    return result,generated
