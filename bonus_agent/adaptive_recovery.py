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
    for rid in diagnostic.get('rules') or []:
        if isinstance(rid,str):
            task=state.get('adaptive_rule_unit_proofs',{}).get(rid.split(':',1)[0],{}).get('task')
            if task:todo.append(task)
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
    return {t:candidate_progress(specs.get(t)) for t in sorted(seen)}


def runtime_progress(state,diagnostic,tasks):
    details=diagnostic.get('details') or {};dependencies=repair_dependency_snapshot(state,diagnostic,tasks)
    observed=details.get('candidate_progress')
    # A rejected raw request was never committed to specs. Its actual
    # fingerprint, not the non-existent accepted contract, records progress.
    return fingerprint({'dependencies':dependencies,'rejected_candidate':observed}),dependencies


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
    for task in deps:
        if task in targets or task not in specs or owners.get(task,task) not in EXECUTION_OWNERS:continue
        if task.startswith('adaptive/rules/') or task=='adaptive/source_inventory':continue
        spec=specs[task];selected={}
        # Give only actual relevant components, with complete values. Never
        # truncate a JSON contract in the middle or merge prior prompts.
        for section in ('datasets','metrics','parameters','schedules'):
            records=spec.get(section,{})
            if not isinstance(records,dict):continue
            for name,value in records.items():
                explicit=name in (diagnostic.get('dataset'),diagnostic.get('metric'))
                linked=any(rid in json.dumps(value,ensure_ascii=False,default=str) for rid in diagnostic.get('rules',[]) if isinstance(rid,str))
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
    source_rules={rid:state.get('adaptive_rule_sources',{}).get(rid.split(':',1)[0]) for rid in diagnostic.get('rules',[]) if isinstance(rid,str) and rid.split(':',1)[0] in state.get('adaptive_rule_sources',{})}
    return {'failure':diagnostic,'actual_failed_tasks':targets,'actual_producers':candidate,
            'actual_source_rules':source_rules,'dependency_snapshot':deps,'action':'仅定位真实依赖中的责任路径，不生成金额、规则或代码；已有合同的变更必须走原编译和独立审核。'}


def validate_root_selection(packet,response):
    if not isinstance(response,dict) or response.get('status')!='ROOT':return None
    task=response.get('task');path=response.get('path');candidate=packet['actual_producers'].get(task)
    if not candidate or not isinstance(path,list) or not path or not isinstance(response.get('reason'),str) or not response['reason'].strip():return None
    value=candidate['contract']
    try:
        for p in path:
            if isinstance(value,dict) and isinstance(p,str):value=value[p]
            elif isinstance(value,list) and type(p) is int and 0<=p<len(value):value=value[p]
            else:return None
    except (KeyError,IndexError,TypeError):return None
    from bonus_agent.adaptive_review import same_observation
    if 'actual' not in response or not same_observation(value,response['actual']):return None
    return {'owner':candidate['owner'],'tasks':[task],'reason':'independently_located_actual_dependency','path':path,'actual':plain(value),'explanation':response['reason']}


def invalidate_for_repair(state,graph,owner,tasks,diagnostic):
    """One dependency invalidation path after a validated repair decision.

    Keep original evidence/specs/archives. Only revoke the active receipts
    and frozen results whose actual inputs are affected. Repairs never
    authorize a financial change or fabricate a user's total approval.
    """
    affected={owner}
    while True:
        expanded=affected|{k for k,deps in graph.items() if affected.intersection(deps)}
        if expanded==affected:break
        affected=expanded
    feedback=json.dumps(diagnostic,ensure_ascii=False,default=str)
    for task in tasks:
        state.setdefault('receipts',{}).pop(task,None);state.get('prior_accepted_specs',{}).pop(task,None)
        state.setdefault('feedback',{})[task]=feedback
    if owner=='scope_mapping':
        state['adaptive_rule_unit_proofs']={k:v for k,v in state.get('adaptive_rule_unit_proofs',{}).items() if v.get('task') not in tasks}
    state.setdefault('feedback',{})[owner]=feedback
    for k in affected:
        state.get('node_receipts',{}).pop(k,None)
        if k in ('basis_review','settlement_review'):state.setdefault('receipts',{}).pop(k,None)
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
    unchanged=bool(attempts and attempts[-1].get('contract')==contract and kind=='runtime_contract')
    same_observation=bool(attempts and attempts[-1].get('round')==round_number and attempts[-1].get('inputs')==inputs and attempts[-1].get('contract')==contract)
    if not same_observation or kind=='runtime_contract':attempts.append(attempt)
    limit=2
    # Runtime: 1st detection can initiate a repair; a repeated identical
    # contract immediately stops, otherwise at most two actual repair paths.
    blocked=unchanged or (len(attempts)>limit if kind=='runtime_contract' else len(attempts)>=limit)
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
        if len(episode['attempts'])>4:
            t['status']='BLOCKED';episode['status']='BLOCKED'
        t['episode_id']=episode_id
    records[key]=t
    if kind=='local_contract':
        state.setdefault('local_repair_handoffs',{})[task]=handoff_view(t)
    return t


def handoff_view(ticket):
    return {'inputs':ticket['inputs'],'signature':ticket['signature'],'round':ticket['attempts'][-1]['round'],
        'repeat_count':len(ticket['attempts']),'failure_code':ticket['failure_code'],'diagnostic':deepcopy(ticket['diagnostic']),
        'ticket_id':ticket['id']}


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
