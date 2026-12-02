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


def question_example(question):
    """Readable illustration; never manufacture a real financial outcome."""
    provided=question.get('examples') or question.get('example')
    def plain(value):
        if isinstance(value,str):return value.strip()
        if isinstance(value,list):return '；'.join(x for v in value if (x:=plain(v)))
        if isinstance(value,dict):return '；'.join(f'{k}：{plain(v)}' for k,v in value.items() if plain(v))
        return str(value) if value is not None else ''
    text=plain(provided)
    if text:return text
    options=[str(x) for x in question.get('options',[]) if str(x).strip()]
    if len(options)>=2:
        return f'以同一条需要确认的记录为例：选择「{options[0]}」就按这一种口径处理；选择「{options[1]}」会按另一种口径处理。具体受影响的金额或归属以核算验证为准，不用假定金额来代替规则。'
    if question.get('decision_type')=='material':return '例如，缺少所需的实际表或凭证时，相关记录不能完成核对；补齐后继续核算受影响的部分，不猜填数值。'
    return ''


def contradicted_missing_parameter_table(catalog,question):
    """Find physical evidence contradicting a claim that an entire table is absent.

    This is not a guessed financial answer. Only an unanswered *material*
    question naming an actual file and an exact parameter-table header can
    be contradicted. Partial missing rows, ambiguous applicability or an
    unknown table remain normal business questions.
    """
    if not catalog or not isinstance(question,dict) or question.get('decision_type')!='material' or question.get('answer'):return None
    text=normalized(question.get('text',''))
    if not re.search(r'(?:表格|表)(?:未随材料提供|未随附件提供|未提供|未上传|没有提供|未找到|整体缺失)',text):return None
    details=question.get('diagnosis') or {}
    request=normalized(' '.join(str(x or '') for x in (question.get('text'),question.get('missing'),question.get('identified'),details.get('missing'),details.get('identified'))))
    candidates=[]
    for tid,table in catalog.tables.items():
        if normalized(table.file) not in request or len(table.rows)<2:continue
        for index,head in enumerate(table.rows[0]):
            header=normalized(head)
            if index==0 or not header or header+'表' not in text:continue
            values=[];keys=set();valid=True
            for row in table.rows[1:]:
                if index>=len(row) or not row or not normalized(row[0]) or not re.fullmatch(r'[+-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:%|‰|元)?',normalized(row[index])):
                    valid=False;break
                key=normalized(row[0]);values.append(str(row[index]));keys.add(key)
            if valid and values and len(keys)==len(values):
                candidates.append({'table':tid,'file':table.file,'header':str(head),'rows':len(values),'locations':[table.location(r,index+1) for r in range(2,len(table.rows)+1)],
                    'evidence_digest':fingerprint({'header':table.rows[0],'rows':table.rows[1:]})})
    return candidates[0] if len(candidates)==1 else None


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
