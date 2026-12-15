"""Physical dependencies and bounded source lookup for independent award review."""
from __future__ import annotations

from collections import Counter
import re

from bonus_agent.adaptive_questions import _question_dict, inventory_answer_ids
from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint


def previous_scope_input(payload, receipt, prior_identity, active, *, rate_ids=(), band_ids=(), scope_ids=()):
    """Recognize the exact older input, including all answers it originally saw.

    Formerly the whole answer list was passed to every packet. An earlier
    prefix may be retained only if it is still active verbatim, contains
    every currently required decision, and reproduces the original digest.
    Caller also verifies reviewer, source epoch, deep receipt and output.
    """
    if not prior_identity or not receipt.get('inputs') or receipt.get('scope_source_check'):
        return payload
    required = set(payload['answers'])
    # Intermediate versions already localized file bindings, but included
    # all rate choices. Replay that exact input only when the digest proves
    # the same ordered, still active answers and every current dependency.
    # A prior version may have included one global choice and already
    # filtered sheet answers. A later *local* choice must not hide that
    # original prefix. Never omit a current dependency or restore old text.
    tested=set()
    for extra in (scope_ids,band_ids,rate_ids,set(rate_ids)|set(band_ids),
                  set(scope_ids)|set(band_ids)|set(rate_ids),None):
        if extra is not None and not extra:
            continue
        candidates=[pair for pair in active if extra is None or pair in required or pair[0] in extra]
        for n in range(len(candidates), len(required), -1):
            prefix = candidates[:n]
            if not required.issubset(prefix):
                break
            if tuple(prefix) in tested:
                continue
            tested.add(tuple(prefix))
            if fingerprint({**payload,'identity':prior_identity,'answers':prefix})==receipt['inputs']:
                return {**payload,'answers':prefix}
    return payload


def _binding_locations(q, scope):
    """Only an actual selected, source-bound option is eligible for local routing.

    Free text can introduce a general policy even if the question cited one
    cell. Unlocated, changed and legacy decisions remain visible to all groups.
    """
    if (not scope or q.get('scope_fingerprint') != scope or not q.get('decision_key')
            or q.get('decision_type') != 'binding' or not q.get('answer')
            or q['answer'] not in (q.get('options') or ()) or q.get('withdrawn')):
        return ()
    evidence = q.get('evidence') or ()
    if not all(isinstance(e, dict) and e.get('ok') and e.get('kind') == 'original_quote'
               and e.get('file') and normalized(e.get('quote') or '') for e in evidence):
        return ()
    return evidence


def inventory_context(catalog, data, questions, scope):
    """Keep the physical inventory independent of document table column choices."""
    ids = inventory_answer_ids(questions)
    documents = data.get('documents', {})
    answers = {u['file'] for u in catalog.blocks.values()
               if u.get('authority', {}).get('kind') == 'question_answer'}
    # Synthetic answer records remain in rule_units. They are not uploads.
    answers.difference_update(p.name for p in catalog.paths)
    if answers:
        data = {**data, 'documents': {k:v for k,v in documents.items() if k not in answers}}
    tables = {t.file + ' / ' + t.location(1, 1): t for t in catalog.tables.values()
              if not t.sheet_name and t.rows}
    for item in questions:
        q = _question_dict(item)
        if q.get('id') not in ids:
            continue
        evidence = _binding_locations(q, scope)
        if evidence and all((t := tables.get(e['file'])) is not None
                            and normalized(e['quote']) in normalized(' | '.join(map(str, t.rows[0])))
                            for e in evidence):
            ids.discard(q['id'])
    return data, ids


def _terms(text):
    # Exact identifiers and character windows only retrieve passages. They
    # never determine a relation, a rate or a finance answer.
    words = re.findall(r'[a-z][a-z0-9_-]{2,}|[\u3400-\u9fff]{3,}', normalized(text).casefold())
    return {token for word in words for token in
            ([word] if word.isascii() else [word[i:i+3] for i in range(len(word)-2)])}


class ScopeEvidence:
    def __init__(self, groups, units, questions, scope, *, target=None):
        self.groups = groups
        self.unit_groups = {uid:gid for gid, group in groups.items() for uid in group['members']}
        self.local = {}
        self.passages = []
        self.frequency = Counter()
        locations = {}
        sheets = {}
        for gid, group in groups.items():
            for uid in group['members']:
                unit = units[uid]
                loc = unit['file'] + ' / ' + unit['where']
                text = unit.get('active_text', unit['text'])
                if group.get('spreadsheet') and '!' in unit['where']:
                    key = (unit['file'], unit['where'].rsplit('!', 1)[0])
                    sheets.setdefault(key, set()).add(gid)
                    locations.setdefault(loc, []).append((key, text))
                elif group.get('table') and unit.get('table') == group['table']:
                    locations.setdefault(loc, []).append((gid, text))
                if (group.get('authority') or group.get('form_prompt_only') or '在此填写' in text
                        or not group.get('choice', {}).get('checked', True)
                        or unit.get('superseded_entirely') or unit.get('illustrative_example')
                        or len(text) > 450 or not text.strip()):
                    continue
                terms = _terms(text)
                if not terms:
                    continue
                self.frequency.update(terms)
                self.passages.append((gid, uid, unit['file'], unit['where'], text, terms))
        for item in questions:
            q = _question_dict(item)
            evidence = _binding_locations(q, scope)
            if not evidence:
                continue
            selected = set()
            for e in evidence:
                links = {key for key, raw in locations.get(e['file'], ())
                         if normalized(e['quote']) in normalized(raw)}
                if len(links) != 1:
                    break
                key = links.pop()
                selected.update(sheets.get(key, {key}))
            else:
                # A decision can apply to multiple physical sources. Its
                # independent authority record must also see the actual answer.
                selected.update(gid for gid, group in groups.items() if group.get('authority')
                                and any(units[uid].get('authority', {}).get('id') == q['id']
                                        for uid in group['members']))
                self.local[q['id']] = selected
        from bonus_agent.source_review import local_rate_groups
        localized=local_rate_groups(groups, units, [_question_dict(q) for q in questions], scope)
        self.rate_ids=set(localized)
        self.local.update(localized)
        from bonus_agent.rule_scope import band_answer_groups
        self.band_ids=set()
        for item in questions:
            q=_question_dict(item)
            if affected:=band_answer_groups(q,units,self.unit_groups,scope):
                self.local[q['id']]=affected
                self.band_ids.add(q['id'])

        # An empty rate/amount alternative is not a zero. Present it as
        # an empty slot to the very first independent scope review, before
        # a draft can turn it into an invented parameter. A real reply wins.
        from bonus_agent.source_review import empty_form_prompts
        from bonus_agent.adaptive_questions import source_unit_answer_ids
        self.empty_groups = {self.unit_groups[uid] for uid in empty_form_prompts(units,{})
                             if uid in self.unit_groups and len(groups[self.unit_groups[uid]]['members']) == 1
                             and not source_unit_answer_ids(units[uid],questions)}
        from bonus_agent.scope_decisions import verified_choices, closed_choice
        self.decisions = {}
        self.scope_ids = set()
        current = {q['id']:choice for item in questions if (q:=_question_dict(item))
                   and (choice:=closed_choice(q,target,scope))}
        choices = verified_choices(groups,units,target) if current else {}
        for gid, choice in choices.items():
            qid = choice['id']
            if qid not in current or any(choice[k]!=v for k,v in current[qid].items()):
                continue
            self.decisions[gid] = choice
            origins = {gid, choice['authority_group']}
            selected = set(origins)
            for key, group in groups.items():
                if (any(hint.get('group') in origins for hint in group.get('adjacent_context',()))
                        or choice['unit'] in group.get('title_sources',{})):
                    selected.add(key)
            self.local[qid] = selected
            self.scope_ids.add(qid)

    def packet_groups(self, packet):
        return {group.get('physical_group', gid) for gid, group in packet.items()}

    def answer_ids(self, packet, questions, excerpts=()):
        present = self.packet_groups(packet)
        present.update(self.unit_groups.get(x['id']) for x in excerpts)
        if not present or not present.issubset(self.groups):
            return None
        return {q['id'] for item in questions if (q := _question_dict(item)).get('id')
                and q.get('answer') and not q.get('withdrawn')
                and (q['id'] not in self.local or self.local[q['id']] & present)}

    def lookup(self, packet, questions, target):
        """Bring a short, diverse set of actual source excerpts to the reviewer."""
        current = self.packet_groups(packet)
        query = set()
        for q in questions:
            if not isinstance(q, dict):
                continue
            # A model's own diagnosis often names unrelated prior decisions.
            # Retrieve by the concrete question and the cited source instead.
            value = re.sub(r'《[^》]+》', ' ', str(q.get('text', ''))[:800])
            query.update(_terms(value))
            claims = q.get('source') or q.get('evidence') or []
            for claim in [claims] if isinstance(claims, dict) else claims:
                if isinstance(claim, dict):
                    query.update(_terms(str(claim.get('quote', ''))[:600]))
        query.difference_update(_terms(target))
        if not query:
            return []
        ranked = []
        for gid, uid, file, where, text, terms in self.passages:
            if gid in current:
                continue
            common = query & terms
            if not common:
                continue
            score = sum((12 if t.isascii() else 1) / self.frequency[t]**0.5 for t in sorted(common))
            if len(text) < 85:
                score *= 1.4
            if re.search(r'范围|仅计算|用于|仅限|只计|核算对象', text):
                score *= 1.65
            if text.count('|') >= 2 and re.search(r'\d', text):
                score *= .38
            elif '|' in text and _terms(text.split('|')[0]) & common:
                score *= 2
            if re.search(r'是否|如何|应该|[?？]|位置：', text):
                score *= .4
            if normalized(target) in normalized(text):
                score *= 1.8
            if self.groups[gid].get('choice', {}).get('checked'):
                score *= 2
            ranked.append((score, uid, file, where, text))
        seen = set()
        counts = Counter()
        evidence = []
        remaining = 2000
        for _, uid, file, where, text in sorted(ranked, reverse=True):
            cost = len(text) + len(file) + len(where) + len(uid)
            if cost > remaining or counts[file] >= 4 or (file, text) in seen:
                continue
            evidence.append({'id':uid, 'file':file, 'where':where, 'quote':text})
            remaining -= cost
            seen.add((file, text))
            counts[file] += 1
            if len(evidence) >= 8:
                break
        return evidence
