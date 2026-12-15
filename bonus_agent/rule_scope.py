"""Keep award membership, calculation stage and evidence separate.

Only the scope compiler can decide which award owns a source. These links are
built from its current, validated result, never from a draft or model memory.
They stay with the source on extraction, audit, split and single-unit retry.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import re

from bonus_agent.recovery import fingerprint
from bonus_agent.source_review import compact
from bonus_core.engine.adaptive import ProgramError


def _raw(u):
    return u.get('active_text',u['text'])


def recipient_equation(unit):
    """An entire, explicit distribution equation, never a mere mention of staff."""
    if (unit.get('primary_grain')=='direct_recipient_primary' or unit.get('authority')
            or unit.get('superseded_entirely') or unit.get('table') or unit.get('illustrative_example')):
        return False
    raw=compact(_raw(unit))
    if re.search(r'示例|例如|试算|参考|取消|废止|旧版|不适用|假设|如果|当期不',raw):
        return False
    return bool(re.fullmatch(
        r'(?:\d+(?:\.\d+)*[.、]?)?(?:(?:总体|个人)?(?:核算|计算|分配)?公式:)?'
        r'(?:个人|员工|每人|本人)(?:实际|应得|应发|实发)?(?:提成奖?|奖金|奖励金额|分配额)'
        r'=(?:(?:项目|部门|团队|小组|岗位|区域)?(?:奖金包|奖金池|提成池)|个人奖金分配额度)'
        r'(?:[×*][\w.%]{1,36}){1,6}[。.；;]?',raw))


def _proof(uid,u):
    return {'id':uid,'file':u['file'],'where':u['where'],'quote':_raw(u)}


def _active(scope,units):
    for group,loc in scope.get('locations',{}).items():
        rec=scope.get('groups',{}).get(group,{})
        if rec.get('relation') not in ('target','shared'):
            continue
        for uid in loc.get('units',()):
            u=units.get(uid)
            if (u and u.get('file') and u['file']==loc.get('file') and not u.get('superseded_entirely')
                    and not u.get('illustrative_example') and not u.get('table')
                    and 0<len(_raw(u))<=450 and not re.search(r'[?？☐]|在此填写',_raw(u))):
                yield uid, group, rec


def _position(u):
    match=re.fullmatch(r'(.*?)(\d+)',str(u['where']))
    if match and (not match[1] or match[1].endswith('段落')):
        return (u['file'],match[1],int(match[2]))


def _thresholds(text):
    # Retrieval keys only. Even identical tier boundaries can compare
    # different measures (e.g. forecast orders vs actual shipments).
    return {Decimal(n)*{'':1,'K':1000,'万':10000}[scale.upper()]
            for n,scale in re.findall(r'(\d+(?:\.\d+)?)([Kk万]?)',compact(text))}


def _comparisons(text,links):
    label=re.search(r'(?:定义为|属于|为|^)(\w{1,8})级客户',compact(text))
    if not label or not (numbers:=_thresholds(text)):
        return []
    return [p for labels,values,p in links if label[1] in labels
            and numbers.issubset(values)][:2]


def _needs_award_context(uid, units, decisions, scope):
    """The answer is normally reviewed alone with its own question.

    If the target is already explicit (including in a later answer tied to
    this quote), its extraction already receives that evidence. Otherwise
    let it see the same scoped, read-only declarations as the original rule.
    """
    from bonus_agent.award_scope import VERSION
    u = units[uid]
    auth = u['authority']
    target = compact(scope.get('target',''))
    if (scope.get('version') != VERSION or auth.get('kind') != 'question_answer'
            or not auth.get('scope') or not target or target in compact(_raw(u))):
        return False
    for p in decisions:
        later = units[p['id']]['authority']
        if (p['id'] == uid or later.get('scope') != auth['scope']
                or later.get('owner') != 'scope_mapping' or target not in compact(p['quote'])):
            continue
        if any(isinstance(e,dict) and e.get('ok') and e.get('kind') == 'original_quote'
               and e.get('file') == u['file']+' / '+u['where']
               and e.get('quote') and e['quote'] in _raw(u) for e in (later.get('evidence') or ())):
            return False
    return True


def bind_rule_scope(units,scope):
    """Bind narrowly relevant evidence before looking up any reusable proof."""
    if not scope:
        return {}
    entries=list(_active(scope,units))
    positions=defaultdict(list)
    declarations=[]
    decisions=[]
    comparisons=[]
    for u in units.values():
        u.pop('review_scope',None)
    for uid,_,_ in entries:
        u=units[uid]
        text=compact(_raw(u))
        if pos:=_position(u):
            positions[pos].append(uid)
        if (u.get('authority') or {}).get('kind')=='question_answer':
            decisions.append(_proof(uid,u))
        elif re.search(r'(?:仅|只)(?:计算|核算|统计|测算|编制).{1,80}(?:奖金包|奖金池|提成池|团队总额)',text):
            declarations.append(_proof(uid,u))
        elif len(re.findall(r'(?:>=?|≥|<=?|≤)\d',text))>=2:
            labels=re.findall(r'["“「]([\w]{1,8})["”」]',text)
            if labels:
                comparisons.append((labels,_thresholds(text),_proof(uid,u)))
    signatures={}
    for uid,gid,record in entries:
        u=units[uid]
        if u.get('primary_grain')=='direct_recipient_primary':
            continue
        raw=_raw(u)
        if u.get('authority') and not _needs_award_context(uid,units,decisions,scope):
            continue
        personal=recipient_equation(u)
        related=personal or re.search(r'个人.{0,12}(?:奖金|提成|分配|贡献奖)|奖金包|奖金池|提成池|(?:岗位|考核).{0,8}(?:比例|系数|占比)',raw)
        comparisons_for_unit=[] if u.get('authority') else _comparisons(raw,comparisons)
        if not related and not comparisons_for_unit:
            continue
        context={'group':gid,'relation':record['relation'],'award':record['award']}
        if personal:
            context['recipient_equation']=True
        if comparisons_for_unit:
            context['comparison_sources']=comparisons_for_unit
        if related:
            if pos:=_position(u):
                previous=positions[(pos[0],pos[1],pos[2]-1)]
                if len(previous)==1 and len(_raw(units[previous[0]]))<=180:
                    context['preceding']=_proof(previous[0],units[previous[0]])
            refs=[p for p in declarations if p['id']!=uid]
            # Forward only real, in-scope answers whose named outputs occur
            # in this source or its scope declaration. Not a new authorization.
            vocabulary=compact(raw+''.join(p['quote'] for p in refs))
            for p in decisions:
                if p['id']==uid or (u.get('authority') and
                        units[p['id']]['authority'].get('scope')!=u['authority']['scope']):
                    continue
                names=re.findall(r'["“「]([^"”」]{1,40}(?:奖金包|奖金池|提成池))["”」]',p['quote'])
                stems=[re.sub(r'(奖金包|奖金池|提成池)$','',compact(n)) for n in names]
                if any(compact(n) in vocabulary for n in names) or (len(stems)>1 and all(
                        len(s)>=2 and s in vocabulary for s in stems)):
                    refs.append(p)
            if refs:
                context['references']=refs[:4]
        if u.get('authority') and not context.get('references'):
            continue
        u['review_scope']=context
        signatures[uid]=fingerprint(context)
    return signatures




def compact_scope_packet(packet):
    """Send each identical scope excerpt once. Do not change the audit input."""
    links={}
    updated={}
    for uid,u in packet['units'].items():
        ctx=u.get('review_scope',{})
        refs=ctx.get('references',[])
        if not refs:
            continue
        for p in refs:
            if p['id'] in links and links[p['id']]!=p:
                return packet
            links[p['id']]=p
        updated[uid]={**u,'review_scope':{**ctx,'references':[p['id'] for p in refs]}}
    if len(updated)<2:
        return packet
    return {**packet,'units':{**packet['units'],**updated},'linked_scope_sources':links}

def band_answer_groups(q,units,owner,scope):
    """Only a closed numeric choice anchored to every cited grade definition.

    This filters inputs to *award membership* checks. It never interprets,
    applies or approves a comparison as a calculation rule. Anything broader
    (free text, incomplete ranges, mixed subjects) remains globally visible.
    """
    answer=q.get('answer')
    evidence=q.get('evidence') or ()
    if (not scope or q.get('scope_fingerprint')!=scope or not q.get('decision_key')
            or q.get('withdrawn') or q.get('decision_type')!='policy'
            or not answer or answer not in (q.get('options') or ())
            or not re.search(r'端点|边界|上下限',q.get('text','')) or len(evidence)<2):
        return None
    choice=compact(answer)
    if not re.fullmatch(r'(?:统一)?(?:采用)?含(?:下限不含上限|上限不含下限):[0-9.kK万xX以上下为,≥≤<>=~\-–]+',choice):
        return None
    breaks=_thresholds(choice)
    if len(breaks)+1!=len(evidence):
        return None
    selected=set()
    labels=set()
    boundaries=set()
    for e in evidence:
        if not (isinstance(e,dict) and e.get('ok') and e.get('kind')=='original_quote' and e.get('quote')):
            return None
        quote=compact(e['quote'])
        label=re.search(r'(?:定义为|属于|为)(\w{1,8})级客户',quote)
        if not label or not (limits:=_thresholds(quote)):
            return None
        matches=[uid for uid,u in units.items() if uid in owner and not u.get('superseded_entirely')
                 and u['file']+' / '+u['where']==e.get('file') and quote in compact(_raw(u))]
        if len(matches)!=1:
            return None
        selected.add(owner[matches[0]])
        labels.add(label[1])
        boundaries.update(limits)
    if boundaries!=breaks or len(labels)!=len(evidence):
        return None
    for uid,gid in owner.items():
        u=units[uid]
        raw=compact(_raw(u))
        if ((u.get('authority') or {}).get('id')==q.get('id')
                or re.search(r'客户(?:等级|级别|评级|分级)|级客户',raw)
                or breaks.intersection(_thresholds(raw)) and any(
                    re.search(r'["“「]'+re.escape(label)+r'["”」]',raw) for label in labels)):
            selected.add(gid)
    return selected

def rejected_scope_change(scope,units,original,proposed,review):
    """Read a denied edit as a challenge, never apply the proposed patch."""
    if (not isinstance(proposed,dict) or not isinstance(proposed.get('units'),dict)
            or not isinstance(review.get('reason'),str) or not review['reason'].strip() or review.get('questions')):
        return None
    challenged=[]
    for uid,selected in proposed['units'].items():
        if (uid in units and isinstance(selected,dict) and selected.get('disposition')=='context'
                and selected.get('clauses')==[] and original['units'].get(uid,{}).get('disposition')=='operative'):
            challenged.append({'path':['units',uid,'disposition'],'requested':'context','effective':'operative'})
    return scope_dispute(scope,units,challenged,review['reason']) if challenged else None


def scope_dispute(scope,units,conflicts,reason):
    """Return irreconcilable attempted formula deletions to the scope owner.

    A disagreement is not a financial decision or permission to omit a
    formula. A scope recheck needs the physical group, not the chunk hash.
    """
    if not scope or not scope.get('target'):
        return None
    from bonus_agent.adaptive_rules import explicit_formulas
    challenged={path[1] for c in conflicts if len(path:=c.get('path',[]))==3
                and path[0]=='units' and path[2]=='disposition'
                and c.get('requested')=='context' and c.get('effective')=='operative'}
    if not challenged:
        return None
    disputes=[]
    tasks=[]
    for uid,gid,decision in _active(scope,units):
        if uid not in challenged:
            continue
        u=units[uid]
        if u.get('authority') or not explicit_formulas(_raw(u)):
            continue
        owners=[rev['task'] for rev in scope.get('reviews',[]) if gid in rev['groups'] and rev.get('task')]
        if len(owners)!=1 or gid in scope.get('large_group_proofs',{}):
            continue
        tasks.extend(owners)
        disputes.append({'group':gid,'file':u['file'],'where':u['where'],'decision':decision,
                         'actual_obligations':[{'unit':uid,'quote':_raw(u)}],
                         'review_scope':u.get('review_scope',{}),'review_objection':str(reason)[:480]})
    if not disputes:
        return None
    return ProgramError('奖项审核认定本条适用，公式复核却要求移除。需要回到对应的奖项范围核对原件。',
                        owner='scope_mapping',kind='coverage',rules=[d['actual_obligations'][0]['unit'] for d in disputes],
                        details={'failure_code':'award_scope_rule_dispute','target':scope['target'],
                                 'scope_conflicts':disputes,'repair_tasks':list(dict.fromkeys(tasks))})
