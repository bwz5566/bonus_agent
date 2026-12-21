"""Shared durable repair ledger for the adaptive calculation path.

An execution failure is not progress because the model changes its wording or
the user clicks retry. Identity is tied to actual evidence, responsibility and
the executable/source version. Attempts and verified resolutions are preserved;
compatibility handoffs are projections, not a second retry authority.
"""
from __future__ import annotations

from copy import deepcopy
import json

from bonus_agent.adaptive_diagnostics import failure_code,semantic_failure_identity
from bonus_agent.recovery import fingerprint


def plain(value):return json.loads(json.dumps(value,ensure_ascii=False,default=str))


BASIS_OWNERS=('scope_mapping','reference_mapping','project_policy','coefficient_policy','hold_policy')
EXECUTION_OWNERS=(*BASIS_OWNERS,'roster','export')


def execution_stage(owner):
    """The restart boundary is independent of where a failure was noticed."""
    if owner in (*BASIS_OWNERS,'inventory','basis','basis_review'):return 'basis'
    if owner in ('roster','settlement','settlement_review'):return 'roster'
    if owner=='export':return 'export'
    return None


def _component_index(state):
    specs=state.get('specs',{});owners=state.get('task_owners',{});index={k:{} for k in ('datasets','metrics','parameters','schedules')}
    for task,value in specs.items():
        if not isinstance(value,dict) or task.endswith('/outline'):continue
        fragments=[value]
        if isinstance(value.get('fragment'),dict):fragments.append(value['fragment'])
        for f in fragments:
            for section,records in index.items():
                if not isinstance(f.get(section),dict):continue
                for name in f[section]:records.setdefault(name,[]).append(task)
    return specs,owners,index


def _specific(tasks,owners):
    tasks=list(dict.fromkeys(tasks));specific=[t for t in tasks if t!=owners.get(t,t)]
    return specific or tasks


def runtime_root(state,diagnostic):
    """Use actual producers for cross-boundary routing, never a similar ID.

    A query returning no rows, by itself, is not proof that the source map
    is wrong. Only a concrete binding problem, a program-supplied producer,
    or an independently located actual contract authorizes moving a repair.
    """
    details=diagnostic.get('details') or {};owner=diagnostic['owner'];specs,owners,index=_component_index(state)
    declared=details.get('actual_producer')
    if isinstance(declared,str) and declared in EXECUTION_OWNERS:
        return {'owner':declared,'tasks':[],'reason':'actual_producer_evidence'}
    roots=details.get('repair_producers')
    if isinstance(roots,list) and roots and all(x in EXECUTION_OWNERS for x in roots) and len(set(roots))==1:
        return {'owner':roots[0],'tasks':[],'reason':'actual_source_consumer_evidence'}
    if diagnostic.get('kind')=='binding' and details.get('local_attempts_exhausted'):
        dataset=diagnostic.get('dataset')
        if dataset in ('$project','$population'):return {'owner':'scope_mapping','tasks':['scope_mapping'],'reason':'actual_primary_dataset'}
        if isinstance(dataset,str):
            tasks=_specific(index['datasets'].get(dataset,[]),owners);phases={owners.get(t,t) for t in tasks}
            if len(phases)==1 and next(iter(phases)) in EXECUTION_OWNERS and owner not in phases:
                return {'owner':next(iter(phases)),'tasks':tasks,'reason':'actual_dataset_producer'}
    return {'owner':owner,'tasks':[],'reason':'actual_diagnostic_owner'}


def candidate_progress(value):
    """Ignore explanatory wording; keep fields, keys, expressions and rules."""
    def strip(v):
        if isinstance(v,dict):return {k:strip(x) for k,x in v.items() if k not in ('reason','meaning','message','questions') and not (k=='type' and x=='json_object')}
        if isinstance(v,list):return [strip(x) for x in v]
        return v
    return fingerprint(strip(value))


def packet_failure_kind(exc):
    """A packet can be subdivided only for an observed size/output failure.

    A rejected business interpretation, exhausted contract validation or
    disagreement about an effective value does not become correct by sending
    fewer neighbouring rules. Unknown provider outcomes are never split.
    """
    import re
    from bonus_agent.llm import LLMError,RunBudgetError
    from bonus_core.engine.adaptive import ProgramError
    if isinstance(exc,RunBudgetError):return 'budget'
    if isinstance(exc,ProgramError):
        d=exc.details
        if d.get('blocked_without_request'):return 'blocked'
        if d.get('failure_code')=='context_budget':return 'capacity'
        if exc.kind=='material':return 'material'
        # actual_output_protocol can accompany an already verified semantic
        # failure. It is not permission to discard the preceding root cause.
        return 'semantic'
    if isinstance(exc,LLMError):
        if getattr(exc,'protocol_details',None) or re.search(r'finish_reason=length|JSON.*(?:不完整|解析|截断)|没有 JSON 对象',str(exc),re.I):
            return 'output_protocol'
        return 'provider'
    return 'semantic'


def effective_repair_conflicts(before,requested,effective,*,limit=16):
    """Compare the actual reviewed change with the post-validator contract.

    Do not mistake explanatory wording or a normalized-away patch for real
    financial repair. A harmless representation change still needs review
    of its effective value; the program never infers a PASS from a diff.
    """
    missing=object();result=[]
    def same(a,b):return a is b if a is missing or b is missing else candidate_progress(a)==candidate_progress(b)
    def shown(v):
        if v is missing:return {'missing':True}
        raw=json.dumps(v,ensure_ascii=False,default=str)
        return plain(v) if len(raw)<=500 else {'digest':candidate_progress(v),'preview':raw[:300]}
    def walk(a,b,c,path):
        if len(result)>=limit or same(a,b):return
        if isinstance(a,dict) and isinstance(b,dict):
            for k in sorted(a.keys()|b.keys()):
                if k in ('reason','meaning','message','questions'):continue
                walk(a.get(k,missing),b.get(k,missing),c.get(k,missing) if isinstance(c,dict) else missing,[*path,k])
        elif isinstance(a,list) and isinstance(b,list) and len(a)==len(b):
            for i,(x,y) in enumerate(zip(a,b)):
                walk(x,y,c[i] if isinstance(c,list) and i<len(c) else missing,[*path,i])
        elif not same(b,c):
            result.append({'path':path,'before':shown(a),'requested':shown(b),'effective':shown(c),'kind':'normalized_change'})
    walk(before,requested,effective,[])
    if not result and candidate_progress(before)==candidate_progress(effective):
        result.append({'path':[],'kind':'no_executable_change','before':candidate_progress(before),
                       'requested':candidate_progress(requested),'effective':candidate_progress(effective)})
    return result


def effective_conflict_key(item):
    return fingerprint({k:item.get(k) for k in ('path','kind','requested','effective')})


def effective_repair_error(task,owner,conflicts,plan,units=None):
    from bonus_core.engine.adaptive import ProgramError
    section = 'assignments' if task.startswith('adaptive/rule_ownership/') else 'units'
    ids = list(dict.fromkeys(v['path'][1] for v in conflicts if len(v.get('path', [])) > 1
                            and v['path'][0] == section and isinstance(v['path'][1], str)))
    source_ids = dict.fromkeys(rid.rsplit(':', 1)[0] if section == 'assignments' else rid for rid in ids)
    sources=[{'unit':uid,'file':u.get('file'),'where':u.get('where'),'text':u.get('active_text',u.get('text',''))}
             for uid in source_ids if isinstance(u:=(units or {}).get(uid),dict)]
    first=conflicts[0] if conflicts else {}
    location=f'{sources[0]["file"]}/{sources[0]["where"]}' if sources else task
    return ProgramError('独立审核的修改经过本地校验后没有按请求实际生效；同一实际字段冲突再次出现。'
        '已保留原值、请求修正值和实际生效值，不能把未生效修订当作通过，也不能靠拆小同一规则解决。',
        owner=owner,kind='contract',rules=ids,location=location,
        details={'failure_code':'effective_repair_conflict','task':task,'effective_repair_conflicts':conflicts,
                 'actual_source_units':sources,'repair_plan':plan,'actual_path':first.get('path'),
                 'local_attempts_exhausted':True,'blocked_without_request':True,'effective_repair_exhausted':True})


def _source_witness(uid,unit,state):
    # The group/task name is deliberately absent. Physical source and its
    # current actual semantic metadata/authority are the anchor.
    physical={k:v for k,v in unit.items() if k not in ('id',)}
    return {'unit':uid,'file':unit.get('file'),'where':unit.get('where'),
            'digest':fingerprint({'source':physical,'file_hash':state.get('files',{}).get(unit.get('file'))})}


def source_semantic_witnesses(state,chunk,diagnostic):
    d=diagnostic.get('details') or {};ids=set()
    for value in [*(diagnostic.get('rules') or []),d.get('source_unit'),d.get('unit')]:
        if isinstance(value,str):
            if value in chunk:ids.add(value)
            elif value.rsplit(':',1)[0] in chunk:ids.add(value.rsplit(':',1)[0])
    for v in d.get('effective_repair_conflicts',[]):
        path=v.get('path') or []
        if len(path)>1 and path[0]=='units' and path[1] in chunk:ids.add(path[1])
    for v in d.get('actual_source_units',[]):
        if v.get('unit') in chunk:ids.add(v['unit'])
    return [_source_witness(uid,u,state) for uid,u in chunk.items() if not ids or uid in ids]


def source_semantic_context(state,chunk,*,epoch,profile):
    current={_source_witness(uid,u,state)['digest'] for uid,u in chunk.items()}
    return [t for t in state.get('repair_tickets',{}).values() if t.get('kind')=='source_semantic'
            and t.get('epoch')==epoch and t.get('profile')==profile and t.get('status') in ('OPEN','BLOCKED')
            and t.get('source_witnesses') and {w['digest'] for w in t['source_witnesses']}<=current]


def record_source_semantic_failure(state,chunk,diagnostic,*,epoch,profile,round_number):
    """A bounded handoff keyed to real source, not a transient packet ID."""
    import re
    witnesses=source_semantic_witnesses(state,chunk,diagnostic)
    fact=semantic_failure_identity(diagnostic);fact.pop('owner',None);fact.pop('rules',None)
    if isinstance(fact.get('actual_error'),str):
        fact['actual_error']=re.sub(r'adaptive/rules/[0-9a-f]+','<actual-rule-task>',fact['actual_error'])
    d=diagnostic.get('details') or {}
    if d.get('effective_repair_conflicts'):
        fact['actual_conflicts']=sorted(effective_conflict_key(v) for v in d['effective_repair_conflicts'])
        fact.pop('actual_error',None)
    key=fingerprint({'epoch':epoch,'profile':profile,'sources':sorted(w['digest'] for w in witnesses),'failure':fact})[:24]
    records=state.setdefault('repair_tickets',{});old=records.get(key,{})
    attempts=list(old.get('attempts',[]))
    from bonus_agent.adaptive_limits import LOCAL_SAME_INPUT_ROUND_LIMIT
    progress=d.get('candidate_progress')
    repeated=any(a.get('progress')==progress for a in attempts)
    attempts.append({'round':round_number,'task':d.get('task'),'diagnostic':plain(diagnostic),'progress':progress})
    t={'id':key,'kind':'source_semantic','profile':profile,'epoch':epoch,'task':d.get('task') or 'scope_mapping',
       'owner':'scope_mapping','failure_code':failure_code(diagnostic),'source_witnesses':witnesses,
       'diagnostic':plain(diagnostic),'attempts':attempts,
       'status':'BLOCKED' if repeated or len(attempts)>LOCAL_SAME_INPUT_ROUND_LIMIT or d.get('effective_repair_exhausted') or d.get('blocked_without_request') else 'OPEN'}
    records[key]=t
    return t


def source_semantic_block(ticket):
    from bonus_core.engine.adaptive import ProgramError
    d=ticket['diagnostic'];details={**(d.get('details') or {}),'source_semantic_ticket_id':ticket['id'],
        'actual_attempts':len(ticket['attempts']),'local_attempts_exhausted':True,'blocked_without_request':True}
    return ProgramError(d['identified'],owner=d['owner'],kind=d.get('kind','contract'),rules=d.get('rules',[]),
        dataset=d.get('dataset'),metric=d.get('metric'),key=d.get('key'),location=d.get('location'),details=details)


def resolve_source_semantic(state,chunk,task,reply,*,epoch,profile,round_number):
    from bonus_agent.adaptive_audit import deep_receipt
    receipt=state.get('receipts',{}).get(task,{})
    if not deep_receipt(receipt) or receipt.get('output')!=fingerprint(reply):return
    if not isinstance(reply,dict) or set(reply.get('units',{}))!=set(chunk):return
    for t in source_semantic_context(state,chunk,epoch=epoch,profile=profile):
        t.update(status='VERIFIED',verified_round=round_number,resolution={'type':'actual_source_independent_review',
                 'receipt':fingerprint(receipt),'task':task})


def diagnostic_rule_ids(state,diagnostic):
    """A rejected parameter/group may not yet have its own rule links.

    Use the actual compiling group and original source-unit diagnostic to
    recover its real upstream obligations. Never treat a similarly named
    parameter or an arbitrary model-proposed ID as source evidence.
    """
    d=diagnostic.get('details') or {};index=state.get('adaptive_rule_obligation_index',{})
    group=d.get('failed_group') if isinstance(d.get('failed_group'),dict) else {}
    ids=[]
    for values in (diagnostic.get('rules'),d.get('ownership_candidates'),group.get('rules'),d.get('missing')):
        if isinstance(values,list):ids.extend(r for r in values if isinstance(r,str))
    uid=d.get('source_unit')
    if isinstance(uid,str):ids.extend(r for r,v in index.items() if v.get('unit')==uid)
    return list(dict.fromkeys(ids))


def _source_tasks(state,diagnostic):
    """Actual accepted extraction producers and their relevant source units."""
    proofs=state.get('adaptive_rule_unit_proofs',{});index=state.get('adaptive_rule_obligation_index',{})
    d=diagnostic.get('details') or {};units={index.get(r,{}).get('unit',r.split(':',1)[0]) for r in diagnostic_rule_ids(state,diagnostic)}
    if isinstance(d.get('source_unit'),str):units.add(d['source_unit'])
    tasks={}
    for uid in sorted(units):
        proof=proofs.get(uid,{})
        if task:=proof.get('task'):tasks.setdefault(task,[]).append(uid)
    return tasks


def pending_source_rechecks(state,units):
    """Case-local rejected interpretations follow physical source evidence,
    not a temporary batch ID. An unrelated or changed original never
    inherits this old feedback. Historical memory itself is not deleted.
    """
    result={}
    for uid,unit in units.items():
        p=state.get('adaptive_source_rechecks',{}).get(uid,{})
        if p.get('status')!='RECHECK_REQUIRED':continue
        if p.get('source_digest')!=fingerprint({k:unit.get(k) for k in ('file','where','text')}):continue
        if p.get('source_sha')!=state.get('files',{}).get(unit.get('file')):continue
        result[uid]=deepcopy(p)
    return result


def mark_source_rechecked(state,uid,receipt):
    if receipt.get('status')!='PASS':return
    p=state.get('adaptive_source_rechecks',{}).get(uid)
    if p and p.get('status')=='RECHECK_REQUIRED':
        p.update(status='RECHECKED',new_source_receipt=fingerprint(receipt))


def repair_dependency_snapshot(state,diagnostic,tasks):
    """Fingerprint the real producer chain behind a ticket.

    Changing an unrelated reviewed rule or merely clicking retry does not
    reopen it. Changing a relevant bound field, source relation or metric
    is a genuine new dependency state and must permit local revalidation.
    """
    specs,owners,index=_component_index(state);details=diagnostic.get('details') or {};todo=list(tasks);seen=set()
    def add(section,name):
        if isinstance(name,str):todo.extend(_specific(index[section].get(name,[]),owners))
    if diagnostic.get('dataset') in ('$project','$population'):todo.append('scope_mapping')
    else:add('datasets',diagnostic.get('dataset'))
    add('metrics',diagnostic.get('metric'))
    if diagnostic.get('owner')=='reference_mapping' or 'reference_mapping' in tasks:todo.append('scope_mapping')
    source_tasks=_source_tasks(state,diagnostic)
    todo.extend(source_tasks)
    actual_calculation_rules=set((details.get('actual_calculation_rules') or {}).keys()) if isinstance(details.get('actual_calculation_rules'),dict) else set()
    if actual_calculation_rules:
        for task,spec in specs.items():
            if owners.get(task,task) not in details.get('repair_producers',[]):continue
            def cited(v):
                if isinstance(v,dict):
                    listed=v.get('rules');listed=listed if isinstance(listed,list) else []
                    return bool(actual_calculation_rules.intersection(x for x in listed if isinstance(x,str))) or any(cited(x) for k,x in v.items() if k!='rules')
                if isinstance(v,list):return any(cited(x) for x in v)
                return False
            if cited(spec):todo.append(task)
    if isinstance(details.get('observed_task'),str):todo.append(details['observed_task'])
    def visit(v):
        if isinstance(v,dict):
            for k,x in v.items():
                if k in ('dataset','target') and isinstance(x,str):add('datasets',x)
                elif k=='ref':add('metrics',x)
                elif k=='param':add('parameters',x)
                elif k=='schedule':add('schedules',x)
                if k not in ('rules','label','reason','meaning'):visit(x)
        elif isinstance(v,list):
            for x in v:visit(x)
    while todo:
        task=todo.pop()
        if not isinstance(task,str) or task in seen:continue
        seen.add(task);visit(specs.get(task))
    def relevant(t):
        spec=specs.get(t)
        if t in source_tasks and isinstance(spec,dict) and isinstance(spec.get('units'),dict):
            return {'units':{u:spec['units'].get(u) for u in source_tasks[t]}}
        return spec
    return {t:candidate_progress(relevant(t)) for t in sorted(seen)}


def runtime_progress(state,diagnostic,tasks):
    details=diagnostic.get('details') or {};dependencies=repair_dependency_snapshot(state,diagnostic,tasks)
    observed=details.get('candidate_progress')
    # A rejected raw request was never committed to specs. Its actual
    # fingerprint, not the non-existent accepted contract, records progress.
    return fingerprint({'dependencies':dependencies,'rejected_candidate':observed}),dependencies


class LocalFailureProgress:
    """Finite local work: new real defects earn room, not new wording.

    The durable handoff/runtime ledger still limits repeated sessions of
    the same counterexample. This envelope distinguishes a sequence of
    different concrete compiler failures within a single invocation.
    """
    from bonus_agent.adaptive_limits import LOCAL_FAILURE_BACKSTOP as hard_limit
    def __init__(self,*,extend_on_executable_progress=True):
        from bonus_agent.adaptive_limits import LOCAL_INITIAL_ATTEMPTS
        # A wrong planning-only outline can fall back to deterministic
        # residual planning; do not pay six times for renamed wrong groups.
        self.allowance=LOCAL_INITIAL_ATTEMPTS if extend_on_executable_progress else 3
        self.failures={};self.last=None;self.observations=0
        self.extend_on_executable_progress=extend_on_executable_progress

    def can_attempt(self,index):return index<min(self.allowance,self.hard_limit)

    def observe(self,diagnostic,candidate):
        from bonus_agent.adaptive_limits import LOCAL_DISTINCT_VERSIONS_PER_ISSUE,STRUCTURAL_ATTEMPTS
        fact=semantic_failure_identity(diagnostic)
        if not self.extend_on_executable_progress:
            d=diagnostic.get('details') or {}
            # Actual wrong/remaining rule IDs establish a stable planning
            # defect even when the model invents a fresh group identifier.
            if 'invalid_rule_ids' in d and 'remaining_rule_ids' in d:
                fact.pop('actual_error',None)
                fact['invalid_rule_ids']=d['invalid_rule_ids']
                fact['remaining_rule_ids']=d['remaining_rule_ids']
        issue=fingerprint(fact)
        progress=candidate_progress(candidate);key=(issue,progress)
        self.observations+=1
        previous=self.failures.get(issue,[])
        repeated=progress in previous
        if self.extend_on_executable_progress and not repeated and self.last is not None and self.last[1]!=progress:
            self.allowance=min(self.hard_limit,self.allowance+1)
        elif not self.extend_on_executable_progress and not previous and self.last is not None and self.last[1]!=progress:
            self.allowance=min(STRUCTURAL_ATTEMPTS,self.allowance+1)
        self.failures.setdefault(issue,[]).append(progress);self.last=key
        return (not repeated and len(self.failures[issue])<(LOCAL_DISTINCT_VERSIONS_PER_ISSUE if self.extend_on_executable_progress else 3)
                and self.observations<self.hard_limit)


def remember_rejected_candidate(state,task,candidate,diagnostic,*,inputs,epoch,round_number,review=None,raw_digest=None):
    """Retain the actual locally rejected bytes, never a passing contract.

    Store only the latest candidate per task, with its real source/answer
    epoch, execution profile and task input. Events retain earlier attempts.
    The root reviewer may inspect this record, but zero approvals/results
    are derived from it; any correction goes through normal compilation.
    """
    if not isinstance(candidate,dict):return None
    actual=plain(candidate);record={'task':task,'owner':diagnostic.get('owner'),'candidate':actual,
        'digest':fingerprint(actual),'inputs':inputs,'epoch':epoch,'profile':state.get('profile'),
        'round':round_number,'diagnostic':plain(diagnostic),'failure':fingerprint(semantic_failure_identity(diagnostic)),
        'raw_candidate_digest':raw_digest}
    if isinstance(review,dict):record['review']=plain({k:v for k,v in review.items() if k in ('status','reason','patches')})
    stored=state.setdefault('adaptive_rejected_candidates',{})
    stored.pop(task,None);stored[task]=record
    # Keep the active fault set bounded; the original request/review/failure
    # events are the durable underlying audit, not a growing prompt cache.
    while len(stored)>16:stored.pop(next(iter(stored)))
    return record


def current_rejected_candidate(state,task,diagnostic=None):
    from bonus_agent.commission_chain import source_binding_epoch
    row=state.get('adaptive_rejected_candidates',{}).get(task,{})
    if (not isinstance(row.get('candidate'),dict) or row.get('profile')!=state.get('profile')
            or row.get('epoch')!=source_binding_epoch(state) or row.get('inputs')!=state.get('task_inputs',{}).get(task)
            or row.get('digest')!=fingerprint(row['candidate'])):return None
    if diagnostic is not None and row.get('failure')!=fingerprint(semantic_failure_identity(diagnostic)):return None
    return deepcopy(row)


def _bounded_failed_contract(record,remaining):
    actual=record['candidate'];encoded=json.dumps(actual,ensure_ascii=False,default=str)
    if len(encoded)<=min(remaining,16000):return actual,[]
    selected={};omitted=[];budget=min(remaining,16000)
    # Whole actual subobjects, never sliced JSON or a synthetic replacement
    # for a missing field. Explicitly include empty checks and other lists.
    diag=record.get('diagnostic',{});details=diag.get('details') or {};ids=diagnostic_rule_ids({},diag)
    targets={diag.get('dataset'),diag.get('metric')};priority=('checks','population') if diag.get('kind')=='coverage' else ('population','checks')
    keys=sorted(actual,key=lambda k:(priority.index(k) if k in priority else len(priority),list(actual).index(k)))
    for key in keys:
        value=actual[key]
        if key in ('datasets','metrics','parameters','schedules') and isinstance(value,dict):
            selected[key]={}
            names=sorted(value,key=lambda n:(0 if n in targets else 1 if any(r in json.dumps(value[n],ensure_ascii=False,default=str) for r in ids) else 2,list(value).index(n)))
            for name in names:
                component=value[name]
                cost=len(json.dumps(component,ensure_ascii=False,default=str))+len(str(name))+16
                if cost<=budget:selected[key][name]=component;budget-=cost
                else:omitted.append([key,name])
        else:
            cost=len(json.dumps(value,ensure_ascii=False,default=str))+len(str(key))+16
            if cost<=budget:selected[key]=value;budget-=cost
            else:omitted.append([key])
    return selected,omitted


def root_diagnostic_packet(state,diagnostic,*,limit=8):
    """Bounded technical escalation across actual dependencies only.

    This is not a second whole-case agent. The reviewer may identify an
    existing producer/path or report that evidence is insufficient. A root
    proposal never edits a formula or grants a financial decision.
    """
    details=diagnostic.get('details') or {};owner=diagnostic['owner']
    if details.get('review_protocol') or diagnostic.get('kind') not in ('binding','coverage','contract','data','check','arithmetic','balance'):return None
    targets=select_runtime_repair_tasks(state,diagnostic);deps=repair_dependency_snapshot(state,diagnostic,targets)
    specs,owners,_=_component_index(state);candidate={};remaining=24000
    source_tasks=_source_tasks(state,diagnostic);rule_ids=diagnostic_rule_ids(state,diagnostic)
    # The failed consumer itself may never have made it into specs. Passing
    # only accepted upstream producers makes same-node root repair impossible.
    observed=details.get('observed_task') or details.get('task') or owner
    if observed in targets and (failed:=current_rejected_candidate(state,observed,diagnostic)):
        selected,omitted=_bounded_failed_contract(failed,remaining)
        if selected:
            review=failed.get('review',{})
            if len(json.dumps(review,ensure_ascii=False,default=str))>4000:
                review={'status':review.get('status'),'digest':fingerprint(review),'omitted':'完整审核补丁已保存于案卷；此诊断包仅提供实际修订后的合同'}
            candidate[observed]={'owner':failed['owner'],'contract':selected,'digest':failed['digest'],
                'status':'REJECTED','omitted_paths':omitted,'review':review,'actual_round':failed['round']}
            remaining-=len(json.dumps(candidate[observed],ensure_ascii=False,default=str))
    for task in deps:
        if len(candidate)>=limit or remaining<=0:break
        if task in targets or task not in specs or owners.get(task,task) not in EXECUTION_OWNERS:continue
        spec=specs[task];selected={}
        if task in source_tasks:
            # A downstream failure is allowed to challenge a previously
            # accepted source interpretation. Expose only the actual linked
            # unit(s) and require the original stored independent receipt.
            receipt=state.get('receipts',{}).get(task,{})
            if receipt.get('status')!='PASS' or receipt.get('output')!=fingerprint(spec) or not isinstance(spec.get('units'),dict):continue
            units={u:spec['units'][u] for u in source_tasks[task] if u in spec['units'] and state['adaptive_rule_unit_proofs'][u].get('proposal')==spec['units'][u]}
            if not units:continue
            selected={'units':units};encoded=json.dumps(selected,ensure_ascii=False,default=str)
            if len(encoded)>min(remaining,10000):continue
            remaining-=len(encoded)
            candidate[task]={'owner':owners.get(task,task),'contract':selected,'digest':fingerprint(spec),'source_units':list(units)}
            if len(candidate)>=limit:break
            continue
        if task.startswith('adaptive/rules/') or task=='adaptive/source_inventory':continue
        # Give only actual relevant components, with complete values. Never
        # truncate a JSON contract in the middle or merge prior prompts.
        for section in ('datasets','metrics','parameters','schedules'):
            records=spec.get(section,{})
            if not isinstance(records,dict):continue
            for name,value in records.items():
                explicit=name in (diagnostic.get('dataset'),diagnostic.get('metric'))
                linked=any(rid in json.dumps(value,ensure_ascii=False,default=str) for rid in rule_ids)
                if explicit or linked or task=='scope_mapping' and section=='datasets':
                    encoded=json.dumps(value,ensure_ascii=False,default=str)
                    if len(encoded)<=min(remaining,10000):selected.setdefault(section,{})[name]=value;remaining-=len(encoded)
        if not selected:
            encoded=json.dumps(spec,ensure_ascii=False,default=str)
            if len(encoded)>min(remaining,8000):continue
            selected=spec;remaining-=len(encoded)
        candidate[task]={'owner':owners.get(task,task),'contract':selected,'digest':fingerprint(spec)}
        if len(candidate)>=limit:break
    if not candidate:return None
    source_rules={rid:state.get('adaptive_rule_sources',{}).get(rid.split(':',1)[0]) for rid in rule_ids if rid.split(':',1)[0] in state.get('adaptive_rule_sources',{})}
    return {'failure':diagnostic,'actual_failed_tasks':targets,'actual_producers':candidate,
            'actual_source_rules':source_rules,'actual_responsibilities':{r:state['adaptive_rule_obligation_index'][r] for r in rule_ids if r in state.get('adaptive_rule_obligation_index',{})},
            'dependency_snapshot':{**deps,**{t:v['digest'] for t,v in candidate.items() if v.get('status')=='REJECTED'}},
            'action':'REJECTED为真实失败候选而非通过合同。优先核对本身缺失的实际执行组件及审核补丁；也可定位真实上游依赖。仅定位责任路径，不生成金额、规则或代码；修改须回到原编译和独立审核。'}


def validate_root_selection(packet,response):
    if not isinstance(response,dict) or response.get('status')!='ROOT':return None
    task = response.get('task')
    if not isinstance(task, str) or not task:
        return None
    path = response.get('path')
    candidate = packet['actual_producers'].get(task)
    if not candidate or not isinstance(path, list) or not path:
        return None
    if not isinstance(response.get('reason'), str) or not response['reason'].strip():
        return None
    # A reviewer may copy the full address from the evidence packet. Strip
    # only the exact wrapper for this task, never a real contract key. All
    # omissions and value checks below use the same contract-relative path.
    if path[:3] == ['actual_producers', task, 'contract'] and 'actual_producers' not in candidate['contract']:
        path = path[3:]
    elif path[0] == 'contract' and 'contract' not in candidate['contract']:
        path = path[1:]
    if not path:
        return None
    if any(path[:len(p)]==p or p[:len(path)]==path for p in candidate.get('omitted_paths',[])):return None
    value=candidate['contract']
    try:
        for p in path:
            if isinstance(value,dict) and isinstance(p,str):value=value[p]
            elif isinstance(value,list) and type(p) is int and 0<=p<len(value):value=value[p]
            else:return None
    except (KeyError,IndexError,TypeError):return None
    from bonus_agent.adaptive_review import same_observation
    if 'actual' not in response or not same_observation(value,response['actual']):return None
    result={'owner':candidate['owner'],'tasks':[task],'reason':'independently_located_actual_dependency','path':path,'actual':plain(value),'explanation':response['reason']}
    if response.get('repair_advice'):
        from bonus_agent.adaptive_audit import review_advice
        result['repair_advice']=review_advice(response,owner=candidate['owner'],task=task)
    if candidate.get('source_units'):
        result['source_units']=[path[1]] if len(path)>1 and path[0]=='units' and path[1] in candidate['source_units'] else candidate['source_units']
    return result


def invalidate_for_repair(state,graph,owner,tasks,diagnostic):
    """One dependency invalidation path after a validated repair decision.

    Keep original evidence/specs/archives. Only revoke the active receipts
    and frozen results whose actual inputs are affected. Repairs never
    authorize a financial change or fabricate a user's total approval.
    """
    from bonus_agent.adaptive_audit import affected_nodes
    affected=set(affected_nodes(graph,owner))
    feedback=json.dumps(diagnostic,ensure_ascii=False,default=str)
    for task in tasks:
        state.setdefault('receipts',{}).pop(task,None);state.get('prior_accepted_specs',{}).pop(task,None)
        state.get('adaptive_review_pending',{}).pop(task,None)
        state.setdefault('feedback',{})[task]=feedback
    if owner=='scope_mapping':
        selected=(diagnostic.get('details') or {}).get('root_evidence')
        units=set(selected.get('source_units',[])) if isinstance(selected,dict) else set()
        if not units:
            units={uid for t,ids in _source_tasks(state,diagnostic).items() if t in tasks for uid in ids}
        # Keep the rejected source producer visible for audit but make its
        # interpretation and independent source audit ineligible for reuse
        # in the affected source unit, even after a new chunk is formed.
        for uid,proof in state.get('adaptive_rule_unit_proofs',{}).items():
            if proof.get('task') not in tasks or units and uid not in units:continue
            source=state.get('adaptive_rule_sources',{}).get(uid)
            if not isinstance(source,dict):continue
            rec={'status':'RECHECK_REQUIRED','source_digest':fingerprint({k:source.get(k) for k in ('file','where','text')}),
                 'source_sha':state.get('files',{}).get(source.get('file')),'previous_task':proof['task'],
                 'previous_proposal':fingerprint(proof.get('proposal')),'diagnostic':plain(diagnostic)}
            state.setdefault('adaptive_source_rechecks',{})[uid]=rec
        state['adaptive_rule_unit_proofs']={k:v for k,v in state.get('adaptive_rule_unit_proofs',{}).items() if v.get('task') not in tasks or units and k not in units}
    state.setdefault('feedback',{})[owner]=feedback
    for k in affected:
        state.get('node_receipts',{}).pop(k,None)
        if k in ('basis_review','settlement_review'):state.setdefault('receipts',{}).pop(k,None)
    if 'export' in affected:
        for key in ('adaptive_output_contract','adaptive_output_coverage','adaptive_report_validation'):
            state.pop(key,None)
    if execution_stage(owner)=='basis':
        for key in ('approval','prior_approved_basis','basis_view','basis_digest','basis_report_receipt','adaptive_basis_contract','adaptive_roster_contract','prior_settlement_review','retained_complete_basis','retained_complete_roster'):
            state.pop(key,None)
    elif execution_stage(owner)=='roster':
        for key in ('adaptive_roster_contract','prior_settlement_review','retained_complete_roster'):
            state.pop(key,None)
    return sorted(affected)


class ExactValidationMemo:
    """Bounded per-invocation memo of an executed identical numeric prefix.

    No cross-case, cross-run or cross-source financial memory. The caller
    supplies a fingerprint of the actual frozen dependencies and options.
    Only successful local execution can be stored. The caller must still
    run current plan-queue, source, contract and rule-coverage checks.
    Independent model review/approval are never generated by this cache.
    """
    def __init__(self,limit=16):self.limit=limit;self._entries={}
    @staticmethod
    def key(context,candidate):return fingerprint({'context':context,'candidate':candidate})
    def restore(self,context,candidate):
        entry=self._entries.get(self.key(context,candidate))
        return deepcopy(entry) if entry is not None else None
    def remember(self,context,candidate,proof):
        self._entries[self.key(context,candidate)]=deepcopy(proof)
        while len(self._entries)>self.limit:self._entries.pop(next(iter(self._entries)))


def select_runtime_repair_tasks(state,diagnostic):
    """Select the actually failed/producing contract, not its entire phase.

    Inventory and independent source receipts are different contracts from
    physical population/reference binding. A missing mapping rule must not
    discard every previously reviewed source unit just because their owner
    label is also scope_mapping. Only an actual source/task counterexample
    can reopen its own source extraction batch.
    """
    owner=diagnostic['owner'];details=diagnostic.get('details') or {};specs=state.get('specs',{});owners=state.get('task_owners',{})
    tasks=details.get('repair_tasks')
    if isinstance(tasks,list) and tasks and all(isinstance(t,str) and t for t in tasks):
        return list(dict.fromkeys(tasks))
    task=details.get('task')
    if isinstance(task,str) and (task==owner or owners.get(task)==owner):return [task]
    if owner=='scope_mapping' and (uid:=details.get('source_unit')):
        proof=state.get('adaptive_rule_unit_proofs',{}).get(uid,{})
        if proof.get('task'):return [proof['task']]
    if owner in ('scope_mapping','reference_mapping'):
        return [owner]
    candidates={k:v for k,v in specs.items() if owners.get(k,k)==owner and isinstance(v,dict)}
    metric=diagnostic.get('metric')
    if metric:
        producers=[k for k,v in candidates.items() if any(metric in (v.get(field) or {}) for field in ('metrics','parameters','schedules'))]
        if producers:return producers
    rule_ids=set(diagnostic.get('rules') or [])
    def cited(value):
        if isinstance(value,dict):
            listed=value.get('rules');listed=listed if isinstance(listed,list) else []
            return bool(rule_ids.intersection(x for x in listed if isinstance(x,str))) or any(cited(v) for k,v in value.items() if k!='rules')
        if isinstance(value,list):return any(cited(v) for v in value)
        return False
    if rule_ids:
        producers=[k for k,v in candidates.items() if not k.endswith('/outline') and cited(v)]
        if producers:return producers
    # For older contracts without a distinct source/producer record retain
    # their existing bounded owner-level repair. No broad source reset.
    return list(candidates) or [owner]


def semantic_ticket_id(*,profile,epoch,task,diagnostic,kind):
    return fingerprint({'profile':profile,'epoch':epoch,'task':task,'kind':kind,'failure':semantic_failure_identity(diagnostic)})[:24]


def record_contract_failure(state,diagnostic,*,task,inputs,epoch,profile,round_number,kind,contract=None,tasks=(),dependencies=None):
    """Record an actual failed local session or executed runtime contract.

    Local failures are bounded across rounds for the identical task inputs;
    runtime failures additionally require a real contract change to spend an
    extra attempt. A changed rule/source/executable version is a new scope.
    """
    if kind not in ('local_contract','runtime_contract'):raise ValueError('unknown repair kind')
    from bonus_agent.adaptive_limits import RUNTIME_DISTINCT_REPAIR_LIMIT,LOCAL_SAME_INPUT_ROUND_LIMIT,EPISODE_DISTINCT_REPAIR_LIMIT
    if kind=='local_contract' and contract is None:contract=(diagnostic.get('details') or {}).get('candidate_progress')
    key=semantic_ticket_id(profile=profile,epoch=epoch,task=task,diagnostic=diagnostic,kind=kind)
    records=state.setdefault('repair_tickets',{});old=records.get(key,{})
    if kind=='local_contract' and old.get('inputs')!=inputs:
        # A genuinely new input to the same task has its own observations,
        # but retain the previous proof and history as a superseded ticket.
        key=fingerprint((key,inputs))[:24];old=records.get(key,{})
    attempts=list(old.get('attempts',[]))
    if not attempts and kind=='local_contract':
        legacy=state.get('local_repair_handoffs',{}).get(task,{})
        if legacy.get('inputs')==inputs and legacy.get('signature')==fingerprint(semantic_failure_identity(diagnostic)):
            attempts=[{'round':legacy.get('round',0),'inputs':inputs,'contract':None,'diagnostic':plain(legacy.get('diagnostic',diagnostic)),'migration':True} for _ in range(legacy.get('repeat_count',0))]
    attempt={'round':round_number,'inputs':inputs,'contract':contract,'diagnostic':plain(diagnostic)}
    if dependencies is not None:attempt['dependencies']=deepcopy(dependencies)
    same_observation=bool(attempts and attempts[-1].get('round')==round_number and attempts[-1].get('inputs')==inputs and attempts[-1].get('contract')==contract)
    unchanged=(kind=='runtime_contract' or not same_observation) and any(a.get('contract')==contract for a in attempts)
    if not same_observation or kind=='runtime_contract':attempts.append(attempt)
    # A real new contract version earns additional repair capacity; a
    # repeated executable version (including A -> B -> A) is still a stop.
    # Unknown progress is not evidence that clicking retry changed anything.
    limit=RUNTIME_DISTINCT_REPAIR_LIMIT if kind=='runtime_contract' else LOCAL_SAME_INPUT_ROUND_LIMIT
    blocked=unchanged or len(attempts)>limit or same_observation and old.get('status')=='BLOCKED'
    t={'id':key,'kind':kind,'profile':profile,'epoch':epoch,'task':task,'inputs':inputs,
       'owner':diagnostic.get('owner'),'tasks':list(tasks) or [task], 'failure_code':failure_code(diagnostic),
       'signature':fingerprint(semantic_failure_identity(diagnostic)),'diagnostic':plain(diagnostic),
       'attempts':attempts,'status':'BLOCKED' if blocked else 'OPEN'}
    if dependencies is not None:
        t['dependency_snapshot']=deepcopy(dependencies)
        missing=(diagnostic.get('details') or {}).get('missing',[])
        t['required_rule_ids']=[rid for rid in missing if isinstance(rid,str)] if diagnostic.get('kind')=='coverage' and isinstance(missing,list) else []
        t['required_source_witnesses']={rid:deepcopy(state.get('adaptive_rule_obligation_index',{})[rid]) for rid in t['required_rule_ids'] if rid in state.get('adaptive_rule_obligation_index',{})}
        for witness in t['required_source_witnesses'].values():
            witness['unit_text']=state.get('adaptive_rule_sources',{}).get(witness['unit'],{}).get('text',witness['quote'])
        t['required_source_witnesses'].update(old.get('required_source_witnesses',{}))
        # Changing the owner or selecting another task must not buy an
        # unlimited number of retries for the very same source/object fact.
        fact=semantic_failure_identity(diagnostic);fact.pop('owner',None)
        episode_id=fingerprint({'epoch':epoch,'profile':profile,'actual_failure':fact})[:24]
        episode=state.setdefault('repair_episodes',{}).setdefault(episode_id,{'attempts':[],'status':'OPEN'})
        episode['attempts'].append({'ticket':key,'owner':diagnostic.get('owner'),'tasks':list(t['tasks']),'contract':contract})
        if len(episode['attempts'])>EPISODE_DISTINCT_REPAIR_LIMIT:
            t['status']='BLOCKED';episode['status']='BLOCKED'
        t['episode_id']=episode_id
    records[key]=t
    if kind=='local_contract':
        state.setdefault('local_repair_handoffs',{})[task]=handoff_view(t)
    return t


def handoff_view(ticket):
    return {'inputs':ticket['inputs'],'signature':ticket['signature'],'round':ticket['attempts'][-1]['round'],
        'repeat_count':len(ticket['attempts']),'failure_code':ticket['failure_code'],'diagnostic':deepcopy(ticket['diagnostic']),
        'ticket_id':ticket['id'],'status':ticket['status']}


def local_handoff(state,task,inputs):
    matches=[t for t in state.get('repair_tickets',{}).values() if t.get('kind')=='local_contract' and t.get('task')==task and t.get('inputs')==inputs and t.get('status') in ('OPEN','BLOCKED')]
    if matches:return handoff_view(max(matches,key=lambda t:t['attempts'][-1]['round']))
    # Existing case snapshots created before the common ledger may still have
    # their actual persisted handoff. Never lose its bounded retry allowance.
    old=state.get('local_repair_handoffs',{}).get(task,{})
    return old if old.get('inputs')==inputs else {}


def resolve_local(state,task,inputs,*,receipt,round_number):
    if not isinstance(receipt,dict) or receipt.get('status')!='PASS':return
    for t in state.get('repair_tickets',{}).values():
        if t.get('kind')=='local_contract' and t.get('task')==task and t.get('inputs')==inputs and t.get('status') in ('OPEN','BLOCKED'):
            t.update(status='VERIFIED',verified_round=round_number,resolution={'type':'local_contract_revalidated','receipt':fingerprint(receipt)})
    state.get('local_repair_handoffs',{}).pop(task,None)
    if state.get('adaptive_rejected_candidates',{}).get(task,{}).get('inputs')==inputs:
        state['adaptive_rejected_candidates'].pop(task,None)


def repair_coverage_satisfied(ticket,proof):
    """Close by actual source span, not just temporary R-unit numbering."""
    for rid in ticket.get('required_rule_ids',[]):
        witness=ticket.get('required_source_witnesses',{}).get(rid)
        if witness:
            from bonus_agent.adaptive_rules import source_spans_missing
            source=witness.get('source',{})
            candidates=[item.get('clause',{}) for item in proof.get('verified_coverage',{}).values()]
            same=[c for c in candidates if all(c.get('source',{}).get(k)==source.get(k) for k in ('file','where'))]
            if source_spans_missing({'text':witness.get('unit_text',witness['quote'])},same,[witness['quote']]):return False
        elif rid not in proof.get('verified_rule_ids',[]):return False
    return True


def resolve_runtime(state,owners,*,epoch,profile,round_number,proof):
    """Close only after actual full affected-stage execution, not an edit."""
    for t in state.get('repair_tickets',{}).values():
        if t.get('kind')=='runtime_contract' and t.get('epoch')==epoch and t.get('profile')==profile and t.get('owner') in owners and t.get('status')=='OPEN':
            if t.get('required_rule_ids') and not repair_coverage_satisfied(t,proof):continue
            durable=({k:v for k,v in proof.items() if k!='verified_coverage'}|({'coverage_digest':fingerprint(proof['verified_coverage'])} if 'verified_coverage' in proof else {}) if isinstance(proof,dict) else proof)
            t.update(status='VERIFIED',verified_round=round_number,resolution={'type':'actual_stage_execution','proof':durable})
            if episode:=state.get('repair_episodes',{}).get(t.get('episode_id')):episode['status']='VERIFIED'
            for task in set(t.get('tasks',[]))|{t['owner']}:
                raw=state.get('feedback',{}).get(task)
                try:d=json.loads(raw) if isinstance(raw,str) else raw
                except (ValueError,TypeError):d={}
                if isinstance(d,dict) and (d.get('details') or {}).get('ticket_id')==t['id']:state['feedback'].pop(task,None)


def blocked_runtime(state,*,epoch,profile,owners):
    for t in state.get('repair_tickets',{}).values():
        if t.get('epoch')!=epoch or t.get('status')!='BLOCKED' or t.get('owner') not in owners:continue
        if t.get('kind')=='runtime_contract' and t.get('profile')==profile:
            if 'dependency_snapshot' in t:
                current=repair_dependency_snapshot(state,t['diagnostic'],t.get('tasks',[]))
                if current==t['dependency_snapshot']:return t
                # An actual producer changed, so re-evaluate the original
                # condition. Keep the original attempts; no free retry reset.
                t.update(status='OPEN',reopened_dependencies={'before':t['dependency_snapshot'],'after':current})
                continue
            current=fingerprint({k:state.get('specs',{}).get(k) for k in t.get('tasks',[])})
            if current==t['attempts'][-1].get('contract'):return t
        if t.get('kind')=='independent_counterexample':return t
    return None


def unresolved_coverage(state,*,epoch,profile,owners):
    return [t for t in state.get('repair_tickets',{}).values() if t.get('kind')=='runtime_contract' and t.get('epoch')==epoch
            and t.get('profile')==profile and t.get('owner') in owners and t.get('status') in ('OPEN','BLOCKED') and t.get('required_rule_ids')]


def supersede_repairs(state,dirty,revision):
    for t in state.get('repair_tickets',{}).values():
        if t.get('status') in ('OPEN','BLOCKED') and (t.get('owner') in dirty or t.get('review') in dirty):
            t.update(status='SUPERSEDED',superseded_by=revision)
    for task,h in list(state.get('local_repair_handoffs',{}).items()):
        t=state.get('repair_tickets',{}).get(h.get('ticket_id'),{})
        if t.get('status')=='SUPERSEDED' or task in dirty:state['local_repair_handoffs'].pop(task,None)


def record_stop(state,*,epoch,profile,round_number,category,owner,message,details=None):
    """Persist real non-contract stops without treating a provider outage as a formula problem."""
    evidence=plain(details or {});key=fingerprint({'epoch':epoch,'profile':profile,'category':category,'owner':owner,'message':str(message)})[:24]
    records=state.setdefault('repair_tickets',{});old=records.get(key,{})
    records[key]={'id':key,'kind':'execution_stop','epoch':epoch,'profile':profile,'owner':owner,'failure_code':category,
        'status':'WAITING_EXTERNAL' if category in ('provider','budget','storage','material') else 'BLOCKED',
        'diagnostic':{'identified':str(message),'owner':owner,'kind':category,'details':evidence},
        'attempts':list(old.get('attempts',[]))+[{'round':round_number,'evidence':evidence}]}
    return records[key]
