"""Actual output record counts derived from verified query membership.

This is a report requirement, not another award or funding formula. A model
selects the corresponding real, already verified record set; the program
clones the exact dataset/match/filter and performs the common count operator.
The saved contract is recompiled before approval/replay.
"""
from copy import deepcopy
import re

from bonus_agent.adaptive_report_layout import direct_primary_table_fields,explicit_project_columns,norm
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError,contract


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


def report_count_candidates(metrics):
    result={}
    for mid,m in metrics.items():
        expr=m.get('expr');q=expr.get('query') if isinstance(expr,dict) and set(expr)=={'query'} else None
        if not isinstance(q,dict) or q.get('aggregate') not in ('sum','count','avg','min','max'):continue
        # Summing a conditional row value can hide a different membership.
        # Only a real filtered set with a literal field value (or a count
        # itself) is eligible for this exact shared-membership operator.
        if q['aggregate']!='count' and (not isinstance(q.get('value'),dict) or set(q['value'])!={'field'}):continue
        result[mid]={'label':m['label'],'query':deepcopy(q),'rules':list(m.get('rules',[]))}
    return result


def compile_report_record_counts(rules,metrics,decision,*,direct_primary):
    required=missing_report_record_counts(rules,metrics,direct_primary=direct_primary)
    contract(decision,required=('bindings',),label='输出记录数实际来源',owner='hold_policy')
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
    return result
