"""Lossless, bounded independent final financial-review packets.

Primary paths partition the *actual* full review input. Repeated summaries
are read-only context, never substitutes for original rule/evidence items.
All facets need actual independent deep receipts for the same full input.
"""
from collections import defaultdict
from copy import deepcopy
from bonus_agent.context import estimate_tokens
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError

RULE_FIELDS={'rule_coverage','coverage','actual_source_assertions','actual_acceptance_checklist','identity_source_rules'}
SHARED={'funding','totals','funding_sums','global_settlement_totals','rounding','review_scope','source_files','metric_directory','example_metric_ids','role_row_fields','identity_checks'}
GLOBAL={'funding_expressions','project_examples','approved_project_amounts','checks','actual_funding_reconciliation_proofs','actual_shared_rounding_proof','actual_report_record_count_proof'}
PERSON={'complete_projects','recipient_amount_examples','native_role_source_proof','actual_supporting_source_dispositions','actual_direct_attribution_proof','actual_primary_identity_handoff','actual_recipient_worked_examples'}


def _get(data,path):
    for k in path:data=data[k]
    return data


def _select(value,paths):
    if () in paths:return deepcopy(value)
    grouped=defaultdict(list)
    for path in paths:grouped[path[0]].append(path[1:])
    if isinstance(value,dict):return {k:_select(v,grouped[k]) for k,v in value.items() if k in grouped}
    if isinstance(value,list):return [_select(value[i],grouped[i]) for i in sorted(grouped)]
    raise ValueError('invalid primary review paths')


def _phase(item):
    if not isinstance(item,dict):return 'sources'
    return str(item.get('phase') or (item.get('clause') or {}).get('phase') or 'sources')


def _references(expr):
    if isinstance(expr,dict):
        if set(expr)=={'ref'} and isinstance(expr['ref'],str):yield expr['ref']
        else:
            for x in expr.values():yield from _references(x)
    elif isinstance(expr,list):
        for x in expr:yield from _references(x)


def _rule_context(data,rule_ids):
    metrics=data.get('funding_expressions',{});relevant={k for k,v in metrics.items() if set(v.get('rules',[]))&rule_ids};todo=list(relevant)
    while todo:
        mid=todo.pop()
        for dep in _references(metrics[mid].get('expr')):
            if dep in metrics and dep not in relevant:relevant.add(dep);todo.append(dep)
    if not relevant:return {}
    ids=data.get('example_metric_ids',[]);idx=[i for i,k in enumerate(ids) if k in relevant]
    examples=[]
    for row in data.get('project_examples',[]):
        if isinstance(row.get('metric_values'),dict):
            examples.append({**row,'metric_values':{k:row['metric_values'][k] for k in ids if k in relevant and k in row['metric_values']}})
        elif isinstance(row.get('metric_values'),list) and len(row['metric_values'])==len(ids):
            examples.append({**row,'metric_values':[row['metric_values'][i] for i in idx]})
    return {'funding_expressions':{k:v for k,v in metrics.items() if k in relevant},'example_metric_ids':[ids[i] for i in idx],
            'project_examples':examples}


def verify_final_partition(data,facets,*,owner='basis_review'):
    paths=[tuple(p) for f in facets for p in f['owned_paths']]
    if not paths or len(paths)!=len(set(paths)) or any(a!=b and (a==b[:len(a)] or b==a[:len(b)]) for i,a in enumerate(paths) for b in paths[i+1:]):
        raise ProgramError('最终独立审核片段原文路径重复或重叠',owner=owner,kind='coverage')
    full=fingerprint(data)
    if fingerprint(_select(data,paths))!=full:
        raise ProgramError('最终独立审核片段未完整覆盖实际输入',owner=owner,kind='coverage')
    for f in facets:
        primary=_select(data,[tuple(p) for p in f['owned_paths']]);meta=f['input']['final_review_facet']
        if meta['full_input_digest']!=full or meta['primary_digest']!=fingerprint(primary) or meta['id']!=f['id'] or meta['owned_paths']!=f['owned_paths'] or meta['facet_count']!=len(facets) or fingerprint(f['input'])!=f['input_digest'] or any(f['input'].get(k)!=v for k,v in primary.items()):
            raise ProgramError('最终审核片段与实际输入指纹或原文值不一致',owner=owner,kind='coverage')
    return full


def final_review_facets(data,*,target_tokens=14000):
    if not isinstance(data,dict) or not data:raise ValueError('actual review input required')
    phases={rid:_phase(v) for field in ('rule_coverage','coverage') for rid,v in data.get(field,{}).items()}
    buckets=defaultdict(list)
    def add(bucket,path):
        value=_get(data,path)
        if estimate_tokens(value)>target_tokens and isinstance(value,(dict,list)) and value:
            for k in value if isinstance(value,dict) else range(len(value)):add(bucket,(*path,k))
        else:buckets[bucket].append(path)
    for k,v in data.items():
        if k in RULE_FIELDS and isinstance(v,dict) and v:
            for rid in v:add('rules:'+phases.get(rid,_phase(v[rid])),(k,rid))
        elif k in SHARED or k in GLOBAL:add('global_financial_flow',(k,))
        elif k in PERSON:add('recipient_attribution',(k,))
        elif k in ('source_counts','actual_handoff_rules','confidence_priority','separate_event_rules'):add('source_and_handoff',(k,))
        elif k in ('financial_revision','repair_tickets','unresolved_dispute','authorized_recipient_overrides'):add('financial_feedback',(k,))
        else:add('other_actual_evidence',(k,))
    # Exact order is stable; first review the whole actual funding closure.
    groups=sorted(buckets,key=lambda k:(0 if k=='global_financial_flow' else 1 if k.startswith('rules:') else 2,k))
    raw=[]
    for group in groups:
        batch=[];cost=0
        for path in buckets[group]:
            size=estimate_tokens({'path':path,'value':_get(data,path)})
            if batch and cost+size>target_tokens:raw.append((group,batch));batch=[];cost=0
            batch.append(path);cost+=size
        if batch:raw.append((group,batch))
    shared={k:deepcopy(v) for k,v in data.items() if k in SHARED and estimate_tokens(v)<=2500}
    full=fingerprint(data);facets=[]
    for group,paths in raw:
        primary=_select(data,paths);packet={**deepcopy(shared),**primary}
        def context(extra):
            addable={k:deepcopy(v) for k,v in extra.items() if k not in primary}
            proposed={**packet,**addable}
            if estimate_tokens(proposed)<=max(10000,int(target_tokens*1.6)):packet.update(addable)
        if group.startswith('rules:'):
            rids={str(p[1]) for p in paths if p[0] in RULE_FIELDS and len(p)>1}
            context(_rule_context(data,rids))
            if group in ('rules:scope_mapping','rules:reference_mapping','rules:sources') and 'source_counts' in data:context({'source_counts':data['source_counts']})
        elif group=='global_financial_flow':
            # Original hold rules are also independently reviewed in their
            # own slices; the global money audit sees their actual context.
            for name in ('rule_coverage','coverage'):
                if name in data:context({name:{k:v for k,v in data[name].items() if _phase(v)=='hold_policy'}})
            for name in ('funding_expressions','project_examples','approved_project_amounts','complete_projects'):
                if name in data:context({name:data[name]})
        elif group=='recipient_attribution':
            for name in ('identity_source_rules','native_role_source_proof','approved_project_amounts','role_row_fields'):
                if name in data:context({name:data[name]})
        fid=group.replace(':','_')+'_'+fingerprint(paths)[:12]
        meta={'id':fid,'scope':group,'full_input_digest':full,'primary_digest':fingerprint(primary),'owned_paths':[list(p) for p in paths],
            'facet_count':len(raw),'read_only_context_keys':sorted(set(packet)-set(primary)),
            'instruction':'只核对本片拥有的真实路径及相关只读上下文。列表若分片按owned_paths的真实原始下标，不是全表；其他原文/对象由其他片独立审核。全部片段才构成完整财务复核。'}
        packet['final_review_facet']=meta
        facets.append({'id':fid,'owned_paths':meta['owned_paths'],'input':packet,'input_digest':fingerprint(packet)})
    verify_final_partition(data,facets)
    return facets


def combined_final_review_evidence(data,facets,children,*,owner):
    from bonus_agent.adaptive_audit import VERSION,deep_receipt
    full=verify_final_partition(data,facets,owner=owner)
    if len(children)!=len(facets):raise ProgramError('最终独立审核尚有真实片段未通过',owner=owner,kind='coverage')
    records=[]
    for facet,child in zip(facets,children):
        if child.get('id')!=facet['id'] or child.get('input_digest')!=facet['input_digest'] or not deep_receipt(child):
            raise ProgramError('最终独立审核片段缺少本版实际深度审核回执',owner=owner,kind='coverage')
        records.append({'id':facet['id'],'input_digest':facet['input_digest'],'primary_digest':facet['input']['final_review_facet']['primary_digest'],
            'owned_paths':facet['owned_paths'],'semantic_review':deepcopy(child['semantic_review'])})
    result={'semantic_review_policy':VERSION,'thinking':True,'decision':'PASS','mode':'bounded_final_review_exact_partition',
        'full_input_digest':full,'facet_digest':fingerprint(records),'facets':records}
    if any(r['semantic_review'].get('simulated') for r in records):result['simulated']=True
    return result
