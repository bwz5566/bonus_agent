"""Keep distinct, actual source clauses in their own independent review stages.

An original sentence can contain several obligations. Its full quotation is
context, not permission to require a later deliverable in an earlier contract.
The program only asks for another review of a mis-scoped citation; it never
decides the missing business fact or marks the candidate as approved.
"""
from __future__ import annotations

from bonus_agent.adaptive_rules import PHASES, normalized
from bonus_agent.recovery import fingerprint


REVIEW_GUIDANCE = (
    'actual_clause_review_scope逐项列出同一原件中已明确拆分的真实责任。'
    'current只列本组当前义务，other保留真实前置或后续义务；原文全文仅作上下文。'
    '后续义务必须在其责任节点执行、独立审核，不表示现在已经完成。'
    '不要仅因后续名单、人员汇总或报表字段尚未编制而要求本组实现或向财务提问。'
    '若真实当前计算依赖尚未具备的材料，仍须指出当前义务的精确ID、该条款的实际原文及对当前金额或范围的具体影响。'
    '不得使用整段跨责任引文冒充当前单条义务，也不得忽略真实当前业务歧义。'
    '此责任证明不等于通过；必须独立核验当前实际候选。'
)


def clause_review_scope(catalog, index, owned_rules, owner):
    """Prove disjoint clauses from the same physical source and actual routes."""
    if owner not in PHASES or not isinstance(index, dict) or not isinstance(owned_rules, dict):
        return {}
    sources = {}
    for rid, rule in owned_rules.items():
        actual = index.get(rid)
        if (not isinstance(actual, dict) or not isinstance(rule, dict) or actual.get('phase') != owner
                or actual.get('quote') != rule.get('quote')):
            continue
        unit = actual.get('unit')
        block = catalog.blocks.get(unit, {}) if catalog is not None else {}
        src = actual.get('source') or {}
        if not block or (src.get('file'), src.get('where')) != (block.get('file'), block.get('where')):
            continue
        raw = normalized(block.get('text', ''))
        quote = normalized(actual['quote'])
        if not quote or raw.count(quote) != 1:
            continue
        start = raw.index(quote)
        disjoint = {}
        for sid, sibling in index.items():
            if (not isinstance(sibling, dict) or sibling.get('unit') != unit or sibling.get('source') != src
                    or sibling.get('phase') not in PHASES or sibling['phase'] == owner):
                continue
            part = normalized(sibling.get('quote', ''))
            if not part or raw.count(part) != 1:
                continue
            pos = raw.index(part)
            if pos < start + len(quote) and start < pos + len(part):
                continue
            disjoint[sid] = {'quote': sibling['quote'], 'phase': sibling['phase'],
                'relation': 'later' if PHASES.index(sibling['phase']) > PHASES.index(owner) else 'earlier'}
        if not disjoint:
            continue
        record = sources.setdefault(unit, {'source': src, 'original_digest': fingerprint(block['text']),
                                          'current': {}, 'other': {}})
        record['current'][rid] = {'quote': actual['quote'], 'phase': owner}
        record['other'].update(disjoint)
    return {'owner': owner, 'units': sources} if sources else {}


def overbroad_phase_question(catalog, scope, question):
    """A single verified citation mixes a current clause and a distinct later one.

    This is only a reason to re-review the question with exact current
    responsibility. An exact current citation, independent material evidence,
    or another genuine ambiguity remains a normal blocking question.
    """
    if not scope or not isinstance(question, dict) or question.get('decision_type') not in ('binding', 'identity'):
        return None
    claims = question.get('source')
    if isinstance(claims, dict):
        claims = [claims]
    if not isinstance(claims, list) or len(claims) != 1 or question.get('evidence'):
        return None
    claim = claims[0]
    if not isinstance(claim, dict) or not isinstance(claim.get('quote'), str):
        return None
    rid, cited = claim.get('id'), normalized(claim['quote'])
    for unit, entry in scope['units'].items():
        current = entry['current'].get(rid)
        if not current:
            continue
        block = catalog.blocks.get(unit, {})
        if fingerprint(block.get('text', '')) != entry['original_digest']:
            return None
        exact = normalized(current['quote'])
        if not cited or cited == exact or exact not in cited or cited not in normalized(block.get('text', '')):
            return None
        described = normalized(' '.join(str(question.get(k, '')) for k in ('text', 'identified', 'missing')))
        later = {sid: s for sid, s in entry['other'].items()
                 if s['relation'] == 'later' and normalized(s['quote']) in cited and normalized(s['quote']) in described}
        if later:
            return {'owner': scope['owner'], 'unit': unit, 'source': entry['source'],
                    'current_rule': rid, 'current_quote': current['quote'], 'later_clauses': later,
                    'overbroad_quote': claim['quote'], 'original_digest': entry['original_digest'],
                    'action': 're_review_same_candidate_not_financial_answer'}
    return None


def previous_phase_question(catalog, previous, question):
    """Reopen a historical *unanswered* mis-scoped question for review.

    The caller also enforces identical physical/financial scope. Require the
    real recorded independent response and exact current original quotation.
    Never withdraw a human answer or a different/unsupported question.
    """
    if (not isinstance(question, dict) or question.get('answer') or question.get('withdrawn')
            or previous.get('status') != 'NEEDS_CONFIRMATION' or question.get('related') not in PHASES):
        return None
    if question not in previous.get('questions', []):
        return None
    from bonus_agent.adaptive_audit import request_evidence
    from bonus_agent.adaptive_questions import verified_question_evidence
    owner = question['related']; index = previous.get('adaptive_rule_obligation_index', {})
    for event in reversed(previous.get('events', [])):
        node = event.get('node', '')
        if (event.get('round') != question.get('round') or not node.endswith('/独立复核')
                or previous.get('task_owners', {}).get(node.removesuffix('/独立复核')) != owner
                or event.get('status') != 'PASS'):
            continue
        request = event.get('request', {})
        if (not request_evidence(request) or request.get('simulated') or not request.get('response_received')
                or not request.get('response_id') or not isinstance(event.get('review_base'), dict)
                or event.get('review_base_digest') != fingerprint(event['review_base'])):
            continue
        for raw in event.get('result', {}).get('questions', []) or []:
            if not isinstance(raw, dict) or any(raw.get(k) != question.get(k) for k in ('text', 'options', 'decision_type')):
                continue
            if any(raw.get(k) != question.get('diagnosis', {}).get(k) for k in ('identified', 'missing', 'impact')):
                continue
            if verified_question_evidence(catalog, raw.get('source')) != question.get('evidence'):
                continue
            owned = {rid: r for rid, r in index.items() if r.get('phase') == owner}
            proof = overbroad_phase_question(catalog, clause_review_scope(catalog, index, owned, owner), raw)
            if proof:
                return {**proof, 'question_id': question['id'], 'task': node.removesuffix('/独立复核'),
                        'previous_response_id': request['response_id'], 'candidate_digest': event['review_base_digest']}
    return None
