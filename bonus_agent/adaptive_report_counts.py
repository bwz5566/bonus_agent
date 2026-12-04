"""Actual output record counts derived from verified query membership.

This is a report requirement, not another award or funding formula. A model
selects the corresponding real, already verified record set; the program
clones the exact dataset/match/filter and performs the common count operator.
The saved contract is recompiled before approval/replay.
"""
from copy import deepcopy
import re
from decimal import Decimal

from bonus_agent.adaptive_report_layout import direct_primary_table_fields,explicit_project_columns,norm
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError,contract
from bonus_core.data.numeric import finite_decimal


def missing_report_record_counts(rules,metrics,*,direct_primary):
    labels=[norm(m['label']) for m in metrics.values()]
    result=[];seen=set();fields=explicit_project_columns({rid:r for rid,r in rules.items() if r.get('phase')=='export'})
    if direct_primary:fields+=direct_primary_table_fields(rules)
    for field in fields:
        label=norm(field['label'])
        # Physical record counts, not quantities, distinct keys, coefficients
        # or amounts. Other report forms retain the ordinary layout compiler.
        if label in seen or not re.search(r'(?:记录|明细|行)(?:数|条数)$',label):continue
        if any(n==label or re.match(re.escape(label)+r'[:(\[【]',n) for n in labels):continue
        seen.add(label);result.append(field)
    return result


def _constant_number(expr):
    if expr is None:return True
    if isinstance(expr,dict):
        if set(expr)!={'num'}:return False
        expr=expr['num']
    if type(expr) not in (int,float,Decimal,str):return False
    try:finite_decimal(expr);return True
    except (ValueError,TypeError,ArithmeticError):return False


def _unconditional_record_query(expr,path=()):
    """Find the physical membership through a lossless expression route.

    A verified SUM may use COALESCE(SUM(...), 0) rather than empty=zero,
    or round/scale its result. Those numeric wrappers do not change the
    record selection. A condition, another query, or a dynamic fallback
    is not a transparent wrapper and must not be guessed as the same set.
    """
    if not isinstance(expr,dict):return None
    if set(expr)=={'query'}:return expr['query'],list((*path,'query'))
    if set(expr)!={'op','args'} or not isinstance(expr['args'],list):return None
    op,args=expr['op'],expr['args'];indexes=[]
    if op=='coalesce' and len(args)>=2 and all(_constant_number(x) for x in args[1:]):indexes=[0]
    elif op in ('round','neg','abs') and args and all(_constant_number(x) for x in args[1:]):indexes=[0]
    elif op in ('add','sub','mul','div') and len(args)>=2:
        indexes=[i for i,x in enumerate(args) if all(_constant_number(y) for j,y in enumerate(args) if i!=j)]
    if len(indexes)!=1:return None
    i=indexes[0];return _unconditional_record_query(args[i],(*path,'args',i))


def report_count_candidates(metrics):
    result={}
    for mid,m in metrics.items():
        found=_unconditional_record_query(m.get('expr'))
        if found is None:continue
        q,path=found
        if not isinstance(q,dict) or q.get('aggregate') not in ('sum','count','avg','min','max'):continue
        # Summing a conditional row value can hide a different membership.
        # Only a real filtered set with a literal field value (or a count
        # itself) is eligible for this exact shared-membership operator.
        if q['aggregate']!='count' and (not isinstance(q.get('value'),dict) or set(q['value'])!={'field'}):continue
        result[mid]={'label':m['label'],'query':deepcopy(q),'rules':list(m.get('rules',[])),
            **({'query_path':path} if path!=['query'] else {})}
    return result


def literal_shared_record_count_bindings(rules,metrics,*,direct_primary):
    """Reuse an expressly named and unique record set without another guess.

    Both the requested count and the already reviewed aggregation must be
    linked by the actual source text, not just similar metric labels. The
    ordinary model-binding path remains available for ambiguous or differently
    worded sets. The final independent basis review sees the actual count
    expression and these real source clauses.
    """
    required=missing_report_record_counts(rules,metrics,direct_primary=direct_primary)
    candidates=report_count_candidates(metrics);bindings={};proof={}
    if not required:return None
    for field in required:
        label=field['label'];match=re.fullmatch(r'(.{2,40}?)(记录|明细|行)(?:数|条数)',norm(label))
        if not match:return None
        qualification,entity=match[1],match[2];subject=qualification+entity
        eligible=[]
        for mid,candidate in candidates.items():
            if not re.search(r'(?<![不未非])'+re.escape(qualification),norm(candidate['label'])):continue
            source_rules={rid:rules[rid]['quote'] for rid in candidate['rules'] if rid in rules}
            named=[rid for rid,q in source_rules.items() if re.search(r'(?<![不未非])'+re.escape(subject),norm(q))]
            definitions=[rid for rid,q in source_rules.items() if
                re.search(r'(?<![不未非])'+re.escape(qualification)+r'[^。；;]{0,35}(?:金额|基数|积分|数量|得分|价值)',norm(q))
                and entity in norm(q) and re.search(r'合计|汇总|求和|累计',norm(q))]
            if not named or not definitions:continue
            q=candidate['query'];membership={k:deepcopy(q[k]) for k in ('dataset','match','where') if k in q}
            eligible.append((mid,candidate,membership,named,definitions,source_rules))
        if not eligible or len({fingerprint(x[2]) for x in eligible})!=1:return None
        mid,candidate,membership,named,definitions,source_rules=min(eligible,key=lambda x:x[0])
        bindings[label]={'source_metric':mid,'reason':'实际原文同一具名记录集合和金额汇总定义已唯一对应；程序只复用真实匹配与筛选执行计数。'}
        proof[label]={'kind':'literal_shared_record_membership','source_metric':mid,'query_path':candidate.get('query_path',['query']),
            'membership':membership,'report_rule':field['rule'],'source_rules':{rid:source_rules[rid] for rid in dict.fromkeys([*named,*definitions])}}
    return {'bindings':bindings},proof


def compile_report_record_counts(rules,metrics,decision,*,direct_primary):
    required=missing_report_record_counts(rules,metrics,direct_primary=direct_primary)
    contract(decision,required=('bindings',),optional=('compiled_counts',),label='输出记录数实际来源',owner='hold_policy')
    by_label={x['label']:x['rule'] for x in required};bindings=decision['bindings'];candidates=report_count_candidates(metrics)
    if not isinstance(bindings,dict) or set(bindings)!=set(by_label):
        raise ProgramError('须逐项绑定实际要求且尚未生成的记录数字段，不得省略或创造计数要求',owner='hold_policy',kind='coverage',details={'requested_fields':list(by_label)})
    result={}
    for label,b in bindings.items():
        contract(b,required=('source_metric','reason'),label='同一实际记录集合计数',owner='hold_policy')
        rid=by_label[label];mid=b['source_metric'];candidate=candidates.get(mid) if isinstance(mid,str) else None
        if not candidate or not isinstance(b['reason'],str) or not b['reason'].strip():
            raise ProgramError('记录数需要对应已经核验的真实记录集合，不能根据金额反推数量或凭空增加筛选条件',owner='hold_policy',kind='coverage',rules=[rid],details={'failure_code':'report_record_count','requested_field':label,'actual_source_metric':mid})
        source=candidate['query'];q=deepcopy(source);q['aggregate']='count';q.pop('value',None);q.pop('duplicates',None);q['empty']='zero';q['nulls']='ignore'
        target='report_record_count:'+fingerprint({'rule':rid,'label':label,'source_metric':mid})[:16]
        if target in metrics:raise ProgramError('输出记录数实际指标ID冲突',owner='hold_policy',kind='contract',rules=[rid])
        result[target]={'label':label,'expr':{'query':q},'type':'number','owner':'hold_policy','rules':list(dict.fromkeys([rid,*candidate['rules']]))}
    if 'compiled_counts' in decision and decision['compiled_counts']!=compiled_count_evidence(result):
        raise ProgramError('已登记的输出计数证明与实际匹配筛选重新编译不一致',owner='hold_policy',kind='coverage',details={'failure_code':'report_record_count'})
    return result


def compiled_count_evidence(compiled):
    """Mechanical evidence presented to the independent reviewer."""
    return {m['label']:{'metric':mid,'actual_count_query':deepcopy(m['expr']['query']),
        'rules':m['rules'][:]} for mid,m in compiled.items()}
