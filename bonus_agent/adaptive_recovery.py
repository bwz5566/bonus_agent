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


def record_contract_failure(state,diagnostic,*,task,inputs,epoch,profile,round_number,kind,contract=None,tasks=()):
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


def resolve_runtime(state,owners,*,epoch,profile,round_number,proof):
    """Close only after actual full affected-stage execution, not an edit."""
    for t in state.get('repair_tickets',{}).values():
        if t.get('kind')=='runtime_contract' and t.get('epoch')==epoch and t.get('profile')==profile and t.get('owner') in owners and t.get('status')=='OPEN':
            t.update(status='VERIFIED',verified_round=round_number,resolution={'type':'actual_stage_execution','proof':proof})
            for task in set(t.get('tasks',[]))|{t['owner']}:
                raw=state.get('feedback',{}).get(task)
                try:d=json.loads(raw) if isinstance(raw,str) else raw
                except (ValueError,TypeError):d={}
                if isinstance(d,dict) and (d.get('details') or {}).get('ticket_id')==t['id']:state['feedback'].pop(task,None)


def blocked_runtime(state,*,epoch,profile,owners):
    for t in state.get('repair_tickets',{}).values():
        if t.get('epoch')!=epoch or t.get('status')!='BLOCKED' or t.get('owner') not in owners:continue
        if t.get('kind')=='runtime_contract' and t.get('profile')==profile:
            current=fingerprint({k:state.get('specs',{}).get(k) for k in t.get('tasks',[])})
            if current==t['attempts'][-1].get('contract'):return t
        if t.get('kind')=='independent_counterexample':return t
    return None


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
