"""Lossless, bounded independent final financial-review packets.

Primary paths partition the *actual* full review input. Repeated summaries
are read-only context, never substitutes for original rule/evidence items.
All facets need actual independent deep receipts for the same full input.
"""
from collections import defaultdict
from copy import deepcopy
import re
from bonus_agent.context import estimate_tokens
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError

RULE_FIELDS={'rule_coverage','coverage','actual_source_assertions','actual_acceptance_checklist','identity_source_rules'}
SHARED={'funding','totals','funding_sums','global_settlement_totals','rounding','review_scope','source_files','metric_directory','example_metric_ids','role_row_fields','identity_checks'}
GLOBAL={'funding_expressions','project_examples','approved_project_amounts','checks','actual_funding_reconciliation_proofs','actual_shared_rounding_proof','actual_report_record_count_proof'}
PERSON={'complete_projects','recipient_amount_examples','native_role_source_proof','actual_supporting_source_dispositions','actual_direct_attribution_proof','actual_primary_identity_handoff','actual_recipient_worked_examples','actual_recipient_source_pair_projections'}


def _recipient_projection_context(data,paths):
    """The complete actual roster is indispensable context for a partial view.

    This compact relation is derived from executed all-object coverage, not
    the representative amount examples. Never silently discard it merely
    because other optional context consumes a token budget.
    """
    bundle=data.get('actual_recipient_source_pair_projections')
    if bundle is None:return None
    if not isinstance(bundle,dict) or bundle.get('kind')!='supplemental_missing_roster_columns_not_full_roster' or not isinstance(bundle.get('complete_context'),dict):
        raise ProgramError('人员补充列审核证据缺少全部实际角色、原文及资金覆盖的依赖上下文',owner='settlement_review',kind='coverage')
    complete=bundle['complete_context'];related=set(complete.get('actual_recipient_rule_sources',{}))
    if not any(p[0] in ('actual_recipient_source_pair_projections','native_role_source_proof') or
               p[0] in ('coverage','rule_coverage') and len(p)>1 and p[1] in related for p in paths):return None
    return complete


def _packet_has_recipient_context(packet,required):
    if 'complete_recipient_projection_context' in packet:return packet['complete_recipient_projection_context']==required
    bundle=packet.get('actual_recipient_source_pair_projections')
    return isinstance(bundle,dict) and bundle.get('complete_context')==required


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


def _file_codes(value,directory):
    """Only compressed file IDs actually present in this packet."""
    if isinstance(value,dict):
        if isinstance(value.get('file'),str) and value['file'] in directory:yield value['file']
        for v in value.values():yield from _file_codes(v,directory)
    elif isinstance(value,list):
        for v in value:yield from _file_codes(v,directory)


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


def _resolution_ids(primary):
    return ([r['id'] for r in primary.get('financial_revision',{}).get('requests',[])],
            [r['id'] for r in primary.get('repair_tickets',[])])


def _feedback_source_context(scoped,requests,required,*,target_tokens):
    """Every true request keeps its own indispensable original sources.

    Other raw source paths are still independently covered by evidence-only
    facets. A source can be read-only context for multiple request owners.
    """
    sources=scoped.get('source_evidence',{});chosen={}
    query=' '.join(str(r.get(k,'')) for r in requests for k in ('description','evidence','observed'))
    terms=set(re.findall(r'[A-Za-z0-9_.-]+',query))|{query[i:i+2] for i in range(max(0,len(query)-1)) if all('\u4e00'<=c<='\u9fff' for c in query[i:i+2])}
    def rank(sid):
        block=sources[sid];text=str(block.get('file',''))+' '+str(block.get('where',''))+' '+str(block.get('text',''))
        return (-int(sid in terms),-sum(t in text for t in terms),sid)
    for request in requests:
        for group in required.get(request['id'],[]):
            candidates=[k for k in group if k in sources]
            if not candidates:raise ProgramError('真实财务反馈的必需原件证据未进入审核输入',owner='basis_review',kind='coverage',details={'request':request['id'],'required_source_ids':group})
            # Every independent required group has actual original evidence;
            # alternatives may be added below if the bounded packet permits.
            k=min(candidates,key=rank);chosen[k]=deepcopy(sources[k])
    # An exact material-specific decision must not be broadened to native
    # rules from the same page. Other evidence remains in its own audit.
    scoped_image_reply=bool(chosen) and all(r.get('actual_material_decision',{}).get('kind')=='verified_image_exclusion_reply' for r in requests)
    if not scoped_image_reply:
        for k in sorted(sources,key=rank):
            if k in chosen:continue
            if estimate_tokens(chosen)+estimate_tokens({k:sources[k]})>target_tokens and chosen:continue
            chosen[k]=deepcopy(sources[k])
    result={'source_evidence':chosen}
    for key in ('revision','constraint','current_totals','previous_totals','project_review_scope','previous_target_projects','actual_project_indicators','actual_target_role_rows','actual_people','target_keys_missing_from_current_basis'):
        if key in scoped and estimate_tokens(result)+estimate_tokens({key:scoped[key]})<=target_tokens:result[key]=deepcopy(scoped[key])
    return result


def owned_review_rows(facet,response,field):
    """Only an actual request/ticket owner may return its final finding."""
    meta=facet['input']['final_review_facet'];expected=meta['feedback_request_ids' if field=='feedback_findings' else 'repair_ticket_ids']
    if not expected:return []
    rows=response.get(field)
    if not isinstance(rows,list) or any(not isinstance(x,dict) for x in rows) or len(rows)!=len(expected) or {x.get('id') for x in rows}!=set(expected):
        raise ProgramError(f'当前独立片段必须且仅回应其实际ID {expected} 的 {field}，不得虚构或遗漏其他ID',owner='basis_review',kind='contract')
    return rows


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
        required_context=_recipient_projection_context(data,[tuple(p) for p in f['owned_paths']])
        if required_context is not None and not _packet_has_recipient_context(f['input'],required_context):
            raise ProgramError('人员补充列分片缺少本版真实完整角色来源及缺值规则；不得据部分投影否定全量归属',owner=owner,kind='coverage')
        if 'source_counts' not in primary and 'source_counts' in f['input'] and f['input']['source_counts']!=data.get('source_counts'):
            raise ProgramError('参考数据计数上下文缺少实际源记录及完整键消费证据，或与本版实际来源不一致',owner=owner,kind='coverage')
        feedback_ids,ticket_ids=_resolution_ids(primary)
        directory=data.get('source_files') or {}
        sources=f['input'].get('source_files') or {};local=f['input'].get('facet_source_files') or {}
        if any(code not in directory or directory[code]!=name for code,name in local.items()) or any((local.get(code) or sources.get(code))!=directory[code] for code in set(_file_codes(f['input'],directory))):
            raise ProgramError('最终审核片段缺少实际引用的文件名映射或与原目录不一致',owner=owner,kind='coverage')
        if meta.get('feedback_request_ids')!=feedback_ids or meta.get('repair_ticket_ids')!=ticket_ids:
            raise ProgramError('最终审核片段的反馈/反例ID不属于实际拥有的请求',owner=owner,kind='coverage')
        if feedback_ids:
            scoped=data['financial_revision'];context=f['input'].get('financial_feedback_context',{});sources=context.get('source_evidence',{})
            if (not isinstance(sources,dict) or any(k not in scoped.get('source_evidence',{}) or scoped['source_evidence'][k]!=v for k,v in sources.items()) or
                any(k!='source_evidence' and scoped.get(k)!=v for k,v in context.items()) or
                any(not set(group).intersection(sources) for rid in feedback_ids for group in scoped.get('required_evidence_ids',{}).get(rid,[]))):
                raise ProgramError('财务反馈片段缺少真实必需来源或其只读证据与实际原件不一致',owner=owner,kind='coverage')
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
        elif k=='financial_revision' and isinstance(v,dict) and v.get('requests'):
            # Requests and their required groups are indivisible identities.
            # All other paths retain their own (possibly split) evidence audit.
            required=v.get('required_evidence_ids',{});owned_ids=set()
            for i,request in enumerate(v['requests']):
                rid=request['id'];owned_ids.add(rid);group='financial_feedback_request:'+fingerprint(rid)[:12]
                buckets[group].append((k,'requests',i))
                if rid in required:buckets[group].append((k,'required_evidence_ids',rid))
            for field,value in v.items():
                if field=='requests':continue
                if field=='required_evidence_ids' and value:
                    for rid in value:
                        if rid not in owned_ids:add('financial_feedback_evidence',(k,field,rid))
                else:add('financial_feedback_evidence',(k,field))
        elif k=='repair_tickets' and isinstance(v,list) and v:
            for i,ticket in enumerate(v):buckets['repair_ticket_request:'+fingerprint(ticket['id'])[:12]].append((k,i))
        elif k in ('financial_revision','repair_tickets','unresolved_dispute','authorized_recipient_overrides'):add('financial_feedback_evidence',(k,))
        else:add('other_actual_evidence',(k,))
    # Exact order is stable; first review the whole actual funding closure.
    groups=sorted(buckets,key=lambda k:(0 if k=='global_financial_flow' else 1 if k.startswith('rules:') else 2,k))
    raw=[]
    for group in groups:
        if group.startswith(('financial_feedback_request:','repair_ticket_request:')):
            raw.append((group,buckets[group]));continue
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
        # Reserve indispensable actual dependencies BEFORE adding optional
        # examples or the wider native proof. If the complete owned bundle
        # already contains them, don't transmit them a second time.
        if (required_context:=_recipient_projection_context(data,paths)) is not None and not _packet_has_recipient_context(packet,required_context):
            packet['complete_recipient_projection_context']=deepcopy(required_context)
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
        elif group.startswith('financial_feedback_request:'):
            local=primary['financial_revision'];packet['financial_feedback_context']=_feedback_source_context(data['financial_revision'],local['requests'],local.get('required_evidence_ids',{}),target_tokens=max(2500,target_tokens))
        elif group.startswith('repair_ticket_request:'):
            rule_ids={t.get('counterexample',{}).get('rule_id') for t in primary['repair_tickets']}
            context(_rule_context(data,rule_ids))
            for name in ('rule_coverage','coverage','identity_source_rules'):
                if name in data:context({name:data[name]})
        # Large source directories are themselves partitioned. A rule slice
        # still needs the exact local IDs it contains, never a partial
        # directory that makes a real source look as if it were missing.
        directory=data.get('source_files') or {};present=packet.get('source_files') or {}
        missing={code:directory[code] for code in sorted(set(_file_codes(packet,directory))) if present.get(code)!=directory[code]}
        if missing:packet['facet_source_files']=missing
        fid=group.replace(':','_')+'_'+fingerprint(paths)[:12]
        feedback_ids,ticket_ids=_resolution_ids(primary)
        meta={'id':fid,'scope':group,'full_input_digest':full,'primary_digest':fingerprint(primary),'owned_paths':[list(p) for p in paths],
            'facet_count':len(raw),'read_only_context_keys':sorted(set(packet)-set(primary)),
            'feedback_request_ids':feedback_ids,'repair_ticket_ids':ticket_ids,
            'instruction':'只核对本片拥有的真实路径及相关只读上下文。列表若分片按owned_paths的真实原始下标，不是全表；其他原文/对象由其他片独立审核。source_files及facet_source_files还原本片实际来源文件名；原文中保留的完整文件名无需再次分配短ID。全部片段才构成完整财务复核。'}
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


def review_sections(state, node, sections, ask, event, reviewer, *, target=11500):
    """Review each source unit once. Only a truncated, metered section can split.

    Context holds the indivisible decision and its dependencies. Evidence values
    are whole examples, table rows or source blocks, never substring slices.
    A receipt is bound to the actual content sent, not a mutable chunk number.
    """
    from bonus_agent.adaptive_audit import VERSION, deep_receipt, review_evidence
    from bonus_agent.llm import LLMError
    from bonus_agent.commission_sources import ChainError

    cache = state.setdefault('section_reviews', {})
    splits = state.setdefault('section_splits', {})
    verified, records, reasons = [], [], []
    expected = [(key, uid) for key, (_, _, _, units) in sections.items() for uid in units]
    if not sections or any(not row[3] for row in sections.values()):
        raise ChainError('审核计划没有可核对的原件或明细，已停止。')
    full = fingerprint(sections)
    for key, (owner, prompt, context, units) in sections.items():
        answers = [(q.get('id'),q.get('text'),q.get('answer')) for q in state.get('questions',())
                   if q.get('decision_owner',q.get('related'))==owner and q.get('answer') and not q.get('withdrawn')]
        # A stable binary split ensures that a failure in a late leaf never
        # invalidates its siblings or causes a replay of successful branches.
        todo = [list(units)]
        while todo:
            ids = todo.pop()
            data = dict(section=key, context=context, evidence={uid:units[uid] for uid in ids})
            digest = fingerprint([node, owner, data, prompt, reviewer, answers,
                                  state.get('initial_instruction'), state.get('model_route_fingerprint'), VERSION])
            task = f'{node}/facet/{key}_{digest[:16]}'
            def subdivide():
                sizes = [estimate_tokens({uid:units[uid]}) for uid in ids]
                cost = sum(sizes)
                cut = 1
                left = sizes[0]
                while cut < len(ids)-1 and left*2 < cost:
                    left += sizes[cut]
                    cut += 1
                todo.extend([ids[cut:], ids[:cut]])
            if len(ids)>1 and (digest in splits or estimate_tokens([data,prompt,answers])>target):
                subdivide()
                continue
            saved = cache.get(digest, {})
            reply = saved.get('response')
            proof = review_evidence(state['events'],task,reply) if reply else None
            if not (deep_receipt(saved) and saved.get('semantic_review')==proof
                    and saved.get('input_digest')==digest):
                try:
                    reply = ask(task,data,prompt,owner)
                except (LLMError,ProgramError) as exc:
                    details = getattr(exc,'protocol_details',{}) or {}
                    cutoff = details.get('finish_reason')=='length' and not details.get('usage_unknown')
                    oversized = getattr(exc,'details',{}).get('failure_code')=='context_budget'
                    if len(ids)==1 or not (cutoff or oversized):
                        raise
                    splits[digest] = 'length' if cutoff else 'context_budget'
                    event(task+'/细分',True,{'reason':splits[digest],'units':len(ids)})
                    subdivide()
                    continue
                if reply.get('status')!='PASS' or reply.get('questions'):
                    return reply, None
                if (not isinstance(reply.get('reason'),str) or not reply['reason'].strip()
                        or any(reply.get(k) for k in ('patches','replacement','findings','counterexample','repair_advice','redo'))):
                    raise ChainError(f'{key} 审核缺少依据或同时提出了修改要求，不能判为通过。',owner=owner)
                proof = review_evidence(state['events'],task,reply)
                saved = dict(status='PASS',input_digest=digest,response=deepcopy(reply),semantic_review=proof)
                if not deep_receipt(saved):
                    raise ChainError(f'{key} 缺少独立审核回执，不能确认金额。',owner=owner)
                cache[digest] = saved
                event(task+'/片段通过',True,dict(input_digest=digest, units=len(ids), owner=owner))
            verified.extend((key, uid) for uid in ids)
            records.append(dict(id=task, input_digest=digest, section=key, units=ids,
                                semantic_review=deepcopy(proof)))
            reasons.append(f"{key} {reply['reason']}")
    if verified != expected or fingerprint(sections)!=full:
        raise ChainError('分段审核没有完整覆盖同一版本的证据，不能确认金额。')
    evidence = dict(semantic_review_policy=VERSION,thinking=True,decision='PASS',
                    mode='section_review_v1',full_input_digest=full,
                    facets=records,facet_digest=fingerprint(records))
    if any(row['semantic_review'].get('simulated') for row in records):
        evidence['simulated'] = True
    return {'status':'PASS','reason':'\n'.join(reasons)}, evidence
