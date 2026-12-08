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


SOURCE_ANSWER_SCOPE_VERSION='physical_source_unit_v2'


def _question_dict(q):return q.model_dump(mode='json') if hasattr(q,'model_dump') else q


def source_answer_pairs(questions):
    """Actual scope answers in stable recorded order, never suggestions."""
    result=[]
    for item in questions:
        q=_question_dict(item)
        if isinstance(q,dict) and q.get('id') and q.get('answer') and not q.get('withdrawn') and (q.get('related')=='scope_mapping' or q.get('decision_owner')=='scope_mapping'):
            result.append((q['id'],q['answer']))
    return result


def source_unit_answer_ids(unit,questions):
    """A raw-source extraction sees only decisions cited for that source.

    Original evidence remains immutable; actual answer authority is a
    separate unit. Exact verified quote/location or actual cell row is the
    dependency. A legacy/unlocalized answer conservatively remains global.
    No keyword-similarity or expected-result memory is authority.
    """
    answer_ids={i for i,_ in source_answer_pairs(questions)};result=set()
    file=str(unit.get('file',''));where=str(unit.get('where',''));raw=normalized(unit.get('active_text',unit.get('text','')))
    authority=unit.get('authority') or {}
    for item in questions:
        q=_question_dict(item)
        if not isinstance(q,dict) or q.get('id') not in answer_ids:continue
        qid=q['id']
        if authority.get('kind')=='question_answer' and str(authority.get('id'))==qid:result.add(qid);continue
        evidence=[e for e in q.get('evidence',[]) if isinstance(e,dict) and e.get('ok') and e.get('file') and e.get('quote')]
        if not evidence:result.add(qid);continue  # fail closed on old unscoped evidence
        for e in evidence:
            loc=str(e['file']);quote=normalized(e['quote'])
            if e.get('kind')=='original_quote' and loc==file+' / '+where and (quote in raw or unit.get('source_segment')):
                result.add(qid);break
            if e.get('kind')=='physical_cell' and loc.startswith(file+'/'):
                # Native spreadsheet source units can be a whole physical
                # row or a cell. Only the actual sheet/row and literal value
                # link; a different file/row is not affected by this answer.
                cell=loc[len(file)+1:];m=re.fullmatch(r'(.+)!([A-Z]+)(\d+)',cell)
                if m and (where==m[1]+'!'+m[3] or where==cell) and quote in raw:result.add(qid);break
        # If the answer actually supersedes this unit, the unit's active
        # text/authority digest changes independently of this association.
    return result


def source_unit_answer_key(unit,questions):
    ids=source_unit_answer_ids(unit,questions)
    return fingerprint([(i,a) for i,a in source_answer_pairs(questions) if i in ids])


def compatible_source_answer_proof(proof,unit_key,global_key):
    if proof.get('answer_scope_version')==SOURCE_ANSWER_SCOPE_VERSION:return proof.get('answer_key')==unit_key
    # Old proofs that actually saw no answer can be retained for a unit with
    # no newly relevant answer. Old nonempty global context is not silently
    # upgraded to a new scoped proof when that context changes.
    return proof.get('answer_key')==global_key or proof.get('answer_key')==fingerprint([])==unit_key


def inventory_answer_ids(questions):
    """Material identity/purpose answers can affect inventory, not rates."""
    return {q['id'] for item in questions if isinstance((q:=_question_dict(item)),dict)
            and q.get('id') and q.get('answer') and not q.get('withdrawn') and q.get('decision_type') in ('material','binding')
            and (q.get('related')=='scope_mapping' or q.get('decision_owner')=='scope_mapping')}


def current_authority_documents(units,period):
    """Exact current-period authority and explicit precedence, not filenames."""
    authority={};p=normalized(period)
    for uid,u in units.items():
        q=normalized(u.get('active_text',u.get('text','')))
        if (not u.get('superseded_entirely') and re.search(r'(?:本|该)(?:文件|说明|文档).{0,45}(?:记录|汇总|说明).{0,55}(?:已取得|已经|已获|真实|实际).{0,16}财务确认',q)
                and re.search(r'待确认事项.{0,35}(?:以下|下列).{0,35}(?:已确认|已经确认).{0,15}为准',q)
                and re.search(r'(?:适用于|适用范围:)'+re.escape(p)+r'(?![\d~～\-至到年月份])',q)):
            authority[u['file']]={'unit':uid,'file':u['file'],'where':u['where'],'quote':u.get('active_text',u['text'])}
    return authority


def confirmed_marker_evidence(units,period):
    """Find current explicit confirmation, not a filename or example.

    Only a document with actual current-batch confirmation/precedence
    statement for this exact period can resolve a tentative marker note.
    All business values are literal in the supplied original evidence.
    """
    authority=current_authority_documents(units,period);markers=[]
    if not authority:return markers
    pattern=r'「([^」]+)」列(?:值)?(?:为|等于|标记为)「([^」]+)」[^。；;]{0,80}?(?:不参与(?:核算|计算|统计)|不纳入(?:核算|计算|统计)|均排除|全部排除)'
    for uid,u in units.items():
        text=u.get('active_text',u.get('text',''));q=normalized(text)
        if u.get('file') not in authority or u.get('superseded_entirely') or re.search(r'例如|示例|是否|待确认|例外|豁免|除外',q):continue
        for m in re.finditer(pattern,text):
            heading,value=m[1].strip(),m[2].strip()
            # A different explicit authoritative directive about the same
            # marker must be resolved by finance, not this normalizer.
            contradiction=any(v.get('file') in authority and normalized(heading) in normalized(v.get('text','')) and normalized(value) in normalized(v.get('text',''))
                and re.search(r'仍参与|仍纳入|仍计算|不排除|不剔除|不得排除|不得剔除|不采用.{0,18}标记|例外|豁免',normalized(v.get('text',''))) for v in units.values())
            if not contradiction:markers.append({'unit':uid,'file':u['file'],'where':u['where'],'quote':m.group(0),'heading':heading,'value':value,'authority':authority[u['file']]})
    return markers


def attach_confirmed_marker_notes(catalog,units,period):
    """Supply the exact already-confirmed clause to its tentative unit."""
    # A Catalog can be reused during a local replay. Derived authority is a
    # current-period proof, never durable source text. Remove its previous
    # annotation even when the new period has no applicable confirmation.
    for uid,u in units.items():
        if u.pop('current_confirmed_marker_evidence',None) is not None:catalog.blocks[uid]=u
    markers=confirmed_marker_evidence(units,period);proofs={}
    for uid,u in units.items():
        text=normalized(u.get('active_text',u.get('text','')))
        if u.get('authority') or not re.search(r'是否(?:采用|使用|按|执行)|待确认',text) or not re.search(r'以.*(?:财务确认|确认及规则|已确认).{0,12}为准',text):continue
        matched=[m for m in markers if normalized('「'+m['heading']+'」列') in text and (normalized('标记'+m['value']) in text or normalized(m['value']+'标记') in text)
                and m['unit']!=uid]
        if not matched:continue
        u['current_confirmed_marker_evidence']=matched;catalog.blocks[uid]=u;proofs[uid]=matched
    return proofs


def already_confirmed_marker_question(catalog,question,evidence):
    """A repeated question is an inconsistent interpretation, not new consent."""
    if catalog is None or question.get('decision_type')!='policy' or question.get('answer'):return None
    q=normalized(str(question.get('text',''))+' '+str(question.get('missing','')))
    if not re.search(r'是否(?:采用|使用|按|执行)|是否.*(?:纳入|排除|参与)',q):return None
    matches=[]
    for u in catalog.blocks.values():
        if not u.get('current_confirmed_marker_evidence'):continue
        if not any(e.get('ok') and e.get('file')==u['file']+' / '+u['where'] and normalized(e.get('quote','')) in normalized(u['text']) for e in evidence):continue
        matches.extend(m for m in u['current_confirmed_marker_evidence'] if normalized(m['value']) in q)
    unique={fingerprint(m):m for m in matches}
    return list(unique.values()) if unique else None


def _questioned_native_endpoint_tables(catalog,question,evidence):
    """Identify the actual physical scope of a single endpoint question."""
    from bonus_agent.endpoint_policy import possible_endpoint_obligation
    if catalog is None or question.get('decision_type')!='policy' or question.get('answer') or question.get('withdrawn'):return None
    q=normalized(question.get('text',''))
    if not possible_endpoint_obligation(q):return None
    if not re.search(r'端点|端點|边界|邊界|上下界|上界|下界|等于|等於|左开|左開|左闭|左閉',q):return None
    if not re.search(r'归入|归属|归哪|哪一档|哪档|含上限|含下限|包含|是否含|口径|按哪|如何判定|如何处理',q):return None
    # A compound question may concern a second unresolved monetary decision;
    # endpoint authority must not silently decide that other issue.
    if re.search(r'超额累进还是|整档还是|是否累进|计算方法.{0,12}选择|基数取哪|是否(?:封顶|保底|扣减|冻结|归零)',q):return None
    matched=set()
    for tid,t in catalog.tables.items():
        for rn,row in enumerate(t.rows,1):
            row_text=normalized(' | '.join(str(v) for v in row))
            for cn,cell in enumerate(row,1):
                loc=t.location(rn,cn)
                for e in evidence:
                    if not e.get('ok') or e.get('file') not in (loc,t.file+' / '+loc):continue
                    actual=normalized(str(e.get('quote','')))
                    if actual and (actual==normalized(str(cell)) or actual in row_text):
                        matched.add(tid)
    if not matched:return None
    named=set(re.findall(r'(?<![A-Za-z0-9_])T\d+(?![A-Za-z0-9_])',q,re.I))
    named={x.upper() for x in named}
    if named and (not named<=set(catalog.tables) or not matched<=named):return None
    tables=named or matched
    pages={int(x) for x in re.findall(r'第(\d+)页',q)}
    pages.update(int(x) for x in re.findall(r'(?<![A-Za-z0-9_])P(\d+)(?![A-Za-z0-9_])',q,re.I))
    if pages:
        actual_pages={catalog.tables[t].page for t in tables}
        # If more pages are explicitly questioned, do not assume they are
        # the cited one. Resolve only the actual physically matching tables.
        if not pages<=actual_pages:return None
    return tables


def already_confirmed_endpoint_question(catalog,question,evidence,period,*,verified_policies=None):
    """Resolve only a repeated endpoint question tied to actual native axes.

    The original rule, not a model recommendation or synthetic user answer,
    must explicitly determine every questioned physical interval table.
    """
    from bonus_agent.endpoint_policy import verified_endpoint_source_policies
    tables=_questioned_native_endpoint_tables(catalog,question,evidence)
    if not tables:return None
    proofs=(verified_endpoint_source_policies(catalog,period,table_ids=tables) if verified_policies is None
            else {t:verified_policies[t] for t in tables if t in verified_policies})
    if set(proofs)!=tables:return None
    conventions={f['default_shared'] for p in proofs.values() for f in p['forms']}
    if len(conventions)!=1:return None  # distinct axis defaults are not one policy answer
    sources={fingerprint(d):d for p in proofs.values() for f in p['forms'] for d in f['actual_authority']}
    return {'tables':proofs,'actual_authority':list(sources.values()),'direction':next(
        f['direction'] for p in proofs.values() for f in p['forms']),
        'applied_to_current_period':str(period),'source_evidence':list(evidence),'source_only_not_user_answer':True}


def deferred_progressive_endpoint_question(catalog,question,evidence,period,*,verified_policies=None):
    """Defer an amount-invariant hypothetical boundary, not a real rate choice.

    The caller must be in source extraction. A later actual discrete-rate
    consumer can still raise the same business question with its actual value.
    """
    from bonus_agent.endpoint_policy import verified_progressive_amount_endpoints
    tables=_questioned_native_endpoint_tables(catalog,question,evidence)
    if not tables:return None
    if question.get('actual_rate_consumer') or re.search(r'输出档位|输出整档|档位分类|档位标签|原始档位费率|整档费率作为',normalized(question.get('text',''))):return None
    proofs=(verified_progressive_amount_endpoints(catalog,period,table_ids=tables) if verified_policies is None
            else {t:verified_policies[t] for t in tables if t in verified_policies})
    if set(proofs)!=tables:return None
    actual={fingerprint(d):d for p in proofs.values() for d in p['actual_authority']}
    return {'tables':proofs,'actual_authority':list(actual.values()),'applied_to_current_period':str(period),
            'source_evidence':list(evidence),'source_only_not_user_answer':True,'endpoint_policy_confirmed':False,
            'action':'仅连续的累进金额不需要本次决定；保留实际未标注端点。后续如果真实整档费率/类别消费在同一边界存在不同结果，必须独立核对原文或发起财务确认。'}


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


def internal_review_packet_question(question,node):
    """A missing reviewer packet is a program problem, never a finance choice.

    Require explicit machine-only review fields and requests for them. Merely
    mentioning a technical ID in a genuine source/amount question is not enough.
    """
    if node not in ('basis_review','settlement_review'):return None
    fields=re.compile(r'\b(?:financial_revision(?:\.requests|\.source_evidence)?|required_evidence_ids|feedback_findings|repair_tickets|repair_resolutions|final_review_facet|owned_paths|specific_counterexample)\b')
    text=str(question.get('text',''));missing=str(question.get('missing') or (question.get('diagnosis') or {}).get('missing',''))
    options=question.get('options') or [];options=[options] if isinstance(options,str) else options
    actual=sorted(set(fields.findall(text+' '+missing+' '+' '.join(map(str,options)))))
    if not fields.search(text) or not fields.search(missing) or not re.search(r'本片|片段|审核输入|复核输入|请求清单|返回.{0,12}字段',text+' '+missing):return None
    if options and not all(fields.search(str(o)) for o in options):return None
    if not re.search(r'提供|补齐|豁免|缺少|没有|未见|返回',text+' '+missing):return None
    return {'node':node,'internal_fields':actual,'reason':'审核分片缺少内部请求、证据或回执协议；这不是业务材料或奖金口径，必须由程序重新组装'}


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
        # Native PPT/DOCX/Excel parameter tables are physical evidence too.
        # Verify the exact coordinate and value; a model cannot cite a
        # different rate/heading from the same page to justify a decision.
        tid=claim.get('table')
        if isinstance(tid,str) and tid in catalog.tables:
            t=catalog.tables[tid];r,c=claim.get('row'),claim.get('column')
            try:
                actual=t.cell(r,c);given=claim.get('value',quote)
                if given is None or normalized(str(given))!=normalized(str(actual)):continue
            except (ValueError,TypeError,IndexError):continue
            result.append({'file':t.location(r,c),'quote':str(actual),'ok':True,'kind':'physical_cell'});continue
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
