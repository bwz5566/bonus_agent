"""Source-specific finance choices and retry identity for award applicability."""
from __future__ import annotations

from bonus_agent.adaptive_questions import decision_identity, source_unit_answer_ids
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


SCOPE = 'award_scope_context_conflict'
FORMULA = 'award_scope_rule_dispute'
MISSING = '需要确定这条规定实际属于哪个奖项或仅是非执行背景。'
OTHER = '只适用于其他奖项，不参与本奖项核算'
OPTIONS = {
    SCOPE: ['本奖项适用这条规定（含共同规则）', OTHER, '仅为背景/说明或示例，不产生本次核算义务'],
    FORMULA: ['属于本奖项，用于总额确认后的分配', '属于本奖项，影响本次总额', OTHER],
}


def scope_prompt(code, target, location, quote):
    if code == FORMULA:
        return f'《{location}》写着「{quote}」。本次核算“{target}”。这条公式影响本次总额、仅用于后续分配，还是属于其他奖项？'
    return f'《{location}》写着「{quote}」。本案仅核算“{target}”。范围审核将这段列为背景，而规则审核认为它会影响实际计算。请确认，这条规定是否适用于本奖项？'


def closed_choice(q, target, scope, *, pending=False):
    """Recognize the program's question, including older saved cases, by exact evidence."""
    evidence = q.get('evidence') or []
    if (not target or not scope or not isinstance(evidence,list)
            or q.get('scope_fingerprint') != scope or q.get('withdrawn')
            or (q.get('decision_owner') or q.get('related')) != 'scope_mapping'
            or q.get('decision_type') != 'policy' or not q.get('id') or len(evidence) != 1):
        return None
    e = evidence[0]
    if (not isinstance(e, dict) or not e.get('ok') or e.get('kind') != 'original_quote'
            or not isinstance(e.get('quote'),str) or not e['quote'].strip()
            or not isinstance(e.get('file'),str) or ' / ' not in e['file']):
        return None
    file, where = e['file'].rsplit(' / ', 1)
    for code, options in OPTIONS.items():
        if (q.get('options') != options or q.get('text') != scope_prompt(code, target, file+'/'+where, e['quote'])
                or q.get('decision_key') != decision_identity('scope_mapping', scope, {'missing':MISSING, 'options':options}, evidence)):
            continue
        if pending and not q.get('answer'):
            return code
        answer = q.get('answer')
        if answer not in options:
            return None
        return {'id':q['id'], 'unit_location':e['file'], 'quote':e['quote'], 'answer':answer,
                'relations':['other'] if answer == OTHER else ['context'] if answer == OPTIONS[SCOPE][2] else ['target','shared']}
    return None


def verified_choices(groups, units, target):
    """Apply only whole, unique, current paragraphs. Never exclude a mixed group by one quote."""
    locations = {}
    for gid,g in groups.items():
        for uid in g['members']:
            u = units[uid]
            locations.setdefault(u['file']+' / '+u['where'], []).append((gid, uid))
    result = {}
    for gid,g in groups.items():
        if not g.get('authority'):
            continue
        for uid in g['members']:
            a = units[uid].get('authority') or {}
            if a.get('kind') != 'question_answer' or a.get('value') != units[uid]['text']:
                continue
            # Stored authorities can be replayed without the original UI. Reconstruct
            # only the exact program envelope that reproduces its decision key.
            q = dict(id=a.get('id'), decision_owner=a.get('owner'), decision_type='policy',
                     scope_fingerprint=a.get('scope'), text=a.get('question'), evidence=a.get('evidence'),
                     decision_key=a.get('decision_key'), answer=a.get('value'))
            for options in OPTIONS.values():
                choice = closed_choice({**q, 'options':options},target,a.get('scope'))
                if choice:
                    break
            if not choice:
                continue
            matches = locations.get(choice['unit_location'], [])
            if len(matches) != 1:
                continue
            source, key = matches[0]
            group, u = groups[source], units[key]
            if (len(group['members']) != 1 or group.get('table') or group.get('spreadsheet')
                    or any(u.get(k) for k in ('authority','source_segment','superseded_entirely','illustrative_example'))
                    or group.get('form_prompt_only') or group.get('choice',{}).get('checked') is False
                    or u.get('active_text',u['text']).strip() != choice['quote'].strip()
                    or u['text'].strip() != choice['quote'].strip()):
                continue
            if source in result and result[source]['answer'] != choice['answer']:
                raise ProgramError(f'《{choice["unit_location"]}》同一条原文有两份相互冲突的答复，请核对后修订。',
                                   owner='scope_mapping',kind='material',details={'actual_material_conflict':True})
            result[source] = {**choice,'authority_group':gid,'unit':key}
    return result


def applied_choices(groups, units, decisions):
    """Receipts for answers whose *only* effect is the verified membership decision.

    An original paragraph still gets its own review. Neither a formula phase
    selection nor a single extra word of free text is discharged by membership.
    Never infer the effect by searching the user's answer for a phrase.
    """
    result = {}
    for gid, d in decisions.items():
        if d['answer'] not in OPTIONS[SCOPE]:
            continue
        aid = d['authority_group']
        group = groups[aid]
        if (not group.get('authority') or len(group['members']) != 1
                or group.get('table') or group.get('spreadsheet')):
            continue
        uid = next(iter(group['members']))
        u = units[uid]
        if (uid != aid or u.get('source_segment') or u.get('superseded_entirely')
                or u.get('active_text',u['text']) != d['answer']):
            continue
        result[uid] = {'group':gid, 'unit':d['unit'], 'id':d['id'], 'location':d['unit_location'],
                       'answer':d['answer'], 'relations':d['relations'],
                       'authority_digest':fingerprint(u['authority'])}
    return result


def untried_conflicts(state, code, conflicts):
    """One automatic retry per physical obligation and its actual decision context."""
    seen = state.setdefault('award_scope_recheck_attempts',{})
    questions = state.get('questions',[])
    result = []
    for item in conflicts:
        new = []
        for rule in item['actual_obligations']:
            src = dict(file=item['file'],where=item['where'],text=rule['quote'])
            ids = source_unit_answer_ids(src,questions)
            answers = sorted((q['id'],q['answer']) for q in questions if q.get('id') in ids and q.get('answer') and not q.get('withdrawn'))
            key = fingerprint([code,state.get('award_target'),state.get('question_scope'),
                               src,rule['unit'],answers])
            if key in seen:
                continue
            seen[key] = True
            new.append(rule)
        if new:
            result.append({**item,'actual_obligations':new})
    return result


def blank_scope_question(q, target, scope, *, blocks=None):
    """A display hint without blocks. Withdrawal always re-reads the raw paragraph."""
    from bonus_agent.source_review import empty_form_prompts
    if q.get('answer') or closed_choice(q,target,scope,pending=True) != SCOPE:
        return False
    e = q['evidence'][0]
    file, where = e['file'].rsplit(' / ', 1)
    if not where.isdecimal():
        return False
    u = {'file':file,'where':where,'text':e['quote']}
    if blocks is not None:
        actual = [x for x in blocks.values() if x['file']==file and x['where']==where]
        if len(actual)!=1 or actual[0]['text'].strip()!=e['quote'].strip():
            return False
        u = actual[0]
    return bool(empty_form_prompts({'original':u},{}))
