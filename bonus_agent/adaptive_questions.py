"""Source-checked, answerable financial questions (not technical repair tasks)."""
from __future__ import annotations

from difflib import SequenceMatcher
import re
import unicodedata

from openpyxl.utils import column_index_from_string,get_column_letter
from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint


def question_scope(files,period,rules,revision):
    # A purely technical or report/recipient-only revision is not a new
    # business source. An explicit rule or material/period change is.
    # Superseded decisions are additionally withdrawn by the revision ledger.
    return fingerprint({'files':files,'period':period,'rules':rules})


def _norm(x):return re.sub(r'[^\w%]', '',unicodedata.normalize('NFKC',str(x))).casefold()


def verified_question_evidence(catalog,claims):
    """Only actual continuous quotes or real physical cell values are proof."""
    if isinstance(claims,dict):claims=[claims]
    result=[]
    if not isinstance(claims,list) or catalog is None:return result
    for claim in claims:
        if not isinstance(claim,dict):continue
        raw=None;quote=claim.get('quote');sid=claim.get('id')
        if isinstance(sid,str):raw=catalog.blocks.get(sid) or catalog.blocks.get(sid.rsplit(':',1)[0])
        if raw is None and claim.get('file') and claim.get('where') and isinstance(quote,str):
            matches=[x for x in catalog.blocks.values() if x.get('file')==claim['file'] and x.get('where')==claim['where'] and normalized(quote) in normalized(x.get('text',''))]
            if len(matches)==1:raw=matches[0]
        if raw is not None and isinstance(quote,str) and normalized(quote) and normalized(quote) in normalized(raw['text']):
            result.append({'file':raw['file']+' / '+raw['where'],'quote':quote,'ok':True,'kind':'original_quote'});continue
        sheet=claim.get('sheet') or sid
        if not isinstance(sheet,str) or sheet not in catalog.sheets:continue
        s=catalog.sheets[sheet];r=claim.get('row');col=claim.get('column')
        try:
            c=column_index_from_string(col) if isinstance(col,str) else col
            actual=s.literal(r,c,display=True);given=claim.get('value',quote)
            if given is None or normalized(str(given))!=normalized(str(actual)):continue
        except (ValueError,TypeError,IndexError):continue
        result.append({'file':f'{s.file}/{s.name}!{get_column_letter(c)}{r}','quote':str(actual),'ok':True,'kind':'physical_cell'})
    return list({fingerprint(x):x for x in result}.values())


def evidence_identity(evidence):
    return sorted((str(e.get('file','')),normalized(str(e.get('quote','')))) for e in evidence if e.get('ok'))


def decision_identity(node,scope,question,evidence):
    return fingerprint({'owner':node,'scope':scope,'evidence':evidence_identity(evidence),
        'missing':_norm(question.get('missing','')),'options':sorted(_norm(x) for x in question.get('options',[]))})[:24]


def same_business_decision(existing,question,*,owner,scope,evidence):
    """Conservative cross-wording dedup, including already answered items."""
    if existing.withdrawn or (existing.decision_owner or existing.related)!=owner:return False
    if existing.scope_fingerprint and existing.scope_fingerprint!=scope:return False
    if existing.decision_key and existing.decision_key==decision_identity(owner,scope,question,evidence):return True
    if evidence_identity(existing.evidence)!=evidence_identity(evidence) or not evidence_identity(evidence):return False
    if sorted(_norm(x) for x in existing.options)!=sorted(_norm(x) for x in question.get('options',[])):return False
    a=existing.diagnosis.get('missing') or existing.text;b=question.get('missing') or question['text']
    if set(re.findall(r'\d+(?:\.\d+)?',a))!=set(re.findall(r'\d+(?:\.\d+)?',b)):return False
    fields=lambda s:{_norm(x) for x in re.findall(r'[「“"]([^」”"]+)[」”"]',s)}
    if fields(a)!=fields(b):return False
    x,y=_norm(a),_norm(b)
    if x==y:return True
    return min(len(x),len(y))>=10 and SequenceMatcher(None,x,y,autojunk=False).ratio()>=.86


def decision_owner(node,question,state):
    from bonus_agent.adaptive_rules import PHASES
    if node in PHASES:return node
    # Final reviewer is not a formula phase. Resolve the actual cited rule
    # unambiguously; do not take an arbitrary model-proposed responsibility.
    claims=question.get('source') or question.get('evidence') or [];claims=[claims] if isinstance(claims,dict) else claims
    proposals=(state.get('adaptive_basis_contract') or {}).get('clause_proposals',{})
    owners=set()
    for claim in claims:
        if not isinstance(claim,dict):continue
        ident=claim.get('id');quote=normalized(claim.get('quote',''))
        if not isinstance(ident,str) or not quote:continue
        uid=ident.rsplit(':',1)[0] if ':' in ident else ident
        for clause in proposals.get(uid,{}).get('clauses',[]):
            if quote in normalized(clause.get('quote','')) and clause.get('phase') in PHASES:owners.add(clause['phase'])
    if len(owners)==1:return next(iter(owners))
    if node=='settlement_review':return 'roster'
    return ''


def attach_question_authority(catalog,questions,scope):
    """A real batch-scoped answer is a source, not a suggested answer.

    Only the answer text is operative; the original question and alternatives
    remain explanatory metadata. Material-upload acknowledgements and old
    unscoped questions are not promoted into business rules.
    """
    from bonus_agent.adaptive_rules import PHASES
    attached=[]
    if not scope:return attached
    for q in questions:
        if hasattr(q,'model_dump'):q=q.model_dump(mode='json')
        a=q.get('answer');owner=q.get('decision_owner') or q.get('related');qid=q.get('id')
        if not isinstance(a,str) or not a.strip() or not qid or q.get('withdrawn') or q.get('scope_fingerprint')!=scope or q.get('decision_type') not in ('policy','binding','identity') or owner not in PHASES:continue
        if not q.get('decision_key') or not any(e.get('ok') for e in q.get('evidence',[]) if isinstance(e,dict)):continue
        a=a.strip()
        if re.fullmatch(r'(?:确认|同意|是的|是|否|不|可以|好|已补充|已上传|已提供|收到|继续)[。！!\s]*',a):continue
        ident='Rans_'+qid
        catalog.blocks[ident]={'file':'本批实际财务答复','where':qid,'text':a,'title':q.get('text',''),
            'authority':{'id':qid,'kind':'question_answer','owner':owner,'value':a,'statement':a,'scope':scope,
                'decision_key':q['decision_key'],'question':q.get('text',''),'answered_by':q.get('answered_by',''),'answered_at':q.get('answered_at',''),
                'evidence':q.get('evidence',[])},'phase':owner}
        attached.append(ident)
    return attached
