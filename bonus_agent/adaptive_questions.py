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


def _named_parallel_row(unit,question,evidence,scope):
    """Route the original Q&A for review, never infer identical treatment.

    A multi-row clarification can have a single verified citation. Require
    consecutive full rows, equal fields apart from the leading label, and
    both distinct labels in the question AND the actual answer.
    """
    if (not scope or question.get('scope_fingerprint')!=scope or not question.get('decision_key')
            or question.get('decision_type') not in ('material','binding','policy')
            or unit.get('superseded_entirely') or unit.get('source_segment')
            or unit.get('active_text',unit.get('text'))!=unit.get('text')
            or evidence.get('ok') is not True or evidence.get('kind')!='original_quote'):
        return False
    file,sep,location=str(evidence['file']).rpartition(' / ')
    if not sep or not file or file!=unit.get('file'):return False
    a=re.fullmatch(r'第([0-9]{1,8})行',location)
    b=re.fullmatch(r'第([0-9]{1,8})行',str(unit.get('where','')))
    if not a or not b or abs(int(a[1])-int(b[1]))!=1:return False
    def row(value):
        text=unicodedata.normalize('NFKC',str(value)).strip()
        if not text.startswith('|') or not text.endswith('|') or '\n' in text or '\\|' in text:return
        fields=[' '.join(x.split()) for x in text[1:-1].split('|')]
        if len(fields)<3 or not all(fields):return
        label,_,suffix=fields[0].partition(' ')
        if len(label)<2 or not label.isalnum() or label.isnumeric():return
        return label,suffix,fields[1:]
    left,right=row(evidence['quote']),row(unit.get('text'))
    if not left or not right or left[1:]!=right[1:] or left[0]==right[0]:return False
    labels=left[0],right[0]
    prompt=unicodedata.normalize('NFKC',str(question.get('text','')))
    if not all(re.search(r'(?<![A-Za-z0-9_])'+re.escape(label)+r'(?![A-Za-z0-9_])',prompt) for label in labels):
        return False
    # Require an explicit list in the answer. Substring matches in longer
    # names or unrelated sentences are not evidence of a joint decision.
    answer=unicodedata.normalize('NFKC',str(question.get('answer','')))
    joiner=r'\s*(?:和|与|及|、|,|/|&)\s*'
    return any(re.search(r'(?<!\w)'+re.escape(a)+joiner+re.escape(b)+
                         r'(?=$|[^\w]|表|的|都|均|各|两|同|按)',answer)
               for a,b in (labels,labels[::-1]))


def source_unit_answer_ids(unit,questions,*,scope=None):
    """Route relevant financial answers to the original-source reader.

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
            if _named_parallel_row(unit,q,e,scope):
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


def source_unit_answer_key(unit,questions,*,scope=None):
    ids=source_unit_answer_ids(unit,questions,scope=scope)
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
    from bonus_agent.rule_routing import literal_marker_groups
    authority=current_authority_documents(units,period);markers=[]
    if not authority:return markers
    for uid,u in units.items():
        text=u.get('active_text',u.get('text',''));q=normalized(text)
        if u.get('file') not in authority or u.get('superseded_entirely') or re.search(r'例如|示例|是否|待确认|例外|豁免|除外',q):continue
        for tests,excerpt in literal_marker_groups(text,period=period):
            if len(tests)!=1:continue
            heading,value=tests[0]
            # A different explicit authoritative directive about the same
            # marker must be resolved by finance, not this normalizer.
            contradiction=any(normalized(heading) in other and normalized(value) in other
                and re.search(r'仍参与|仍纳入|仍计算|不排除|不剔除|不得排除|不得剔除|不采用.{0,18}标记|例外|豁免|除外',other)
                for v in units.values() if v.get('file') in authority and not v.get('superseded_entirely')
                for other in [normalized(v.get('active_text',v.get('text','')))])
            if not contradiction:markers.append({'unit':uid,'file':u['file'],'where':u['where'],'quote':excerpt,'heading':heading,'value':value,'authority':authority[u['file']]})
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


def _recipient_share_rule(unit):
    """Find an actual named table and literal missing-share column condition."""
    if unit.get('superseded_entirely') or unit.get('structural_header'):return None
    raw=unit.get('active_text',unit.get('text',''));text=normalized(raw)
    files=set(re.findall(r'《([^》]+\.(?:xlsx|xlsm|csv))》',raw,re.I))
    if len(files)!=1:return None
    patterns=set()
    for m in re.finditer(r'(?<![A-Za-z])([A-Z]{1,3})(?:列)?(?:为)?空(?:值)?(?:时)?按([A-Z]{1,3}(?:[/、,与和及][A-Z]{1,3})+)(?:列)?(?:中|内)?(?:的)?(?:现有)?(?:姓名|人名)',text,re.I):
        share=m[1].upper();names=tuple(x.upper() for x in re.split(r'[/、,与和及]',m[2]))
        if share not in names and len(set(names))==len(names):patterns.add((share,names))
    if len(patterns)!=1:return None
    share,names=next(iter(patterns))
    if not re.search(r'(?:若|当|如果)'+share+r'(?:列)?(?:为)?空(?:值)?(?:时)?且(?:有|出现|存在)?(?:多个|两名以上|两个及以上|两个以上)(?:不同)?(?:姓名|人名)(?:但|且)(?:没有|缺少|无|未填)(?:明确|个人|分配)*(?:比例|份额)',text,re.I):return None
    if not re.search(r'单一(?:姓名|人名|人员|人)100%|(?:仅|只有|唯一)(?:一名|一个)(?:姓名|人员|人名)?[^。;]{0,10}100%',text) or not re.search(r'不猜测|不得猜测|不擅自分配|不得自行分配',text):return None
    return {'file':next(iter(files)),'share_column':share,'name_columns':list(names),'source_quote':raw}


def _actual_recipient_share_population(catalog,uid,unit,period):
    rule=_recipient_share_rule(unit)
    if not rule or catalog is None:return None
    from bonus_core.data.period import Period
    from bonus_agent.commission_sources import ChainError,string
    from bonus_core.engine.adaptive import ProgramError
    try:window=Period.parse(period)
    except (ValueError,TypeError):return None
    if window is None:return None
    share=column_index_from_string(rule['share_column']);names=[column_index_from_string(x) for x in rule['name_columns']]
    candidates=[]
    for sid,sheet in catalog.sheets.items():
        if sheet.file!=rule['file']:continue
        for h in sorted(set(range(1,min(len(sheet.rows),12)+1))|set(sheet.header_candidates(8))):
            try:
                labels=[normalized(sheet.literal(h,col,display=True) or '') for col in names]
                heads=sheet.rows[h-1]
                proportion=normalized(sheet.literal(h,share,display=True) or '')
                base=[re.sub(r'\d+$','',v) for v in labels]
                dates=[i+1 for i,v in enumerate(heads) if re.fullmatch(r'日期|月份|年月|月度|期间|核算月份|核算期间|所属月份|归属月份|业务月份|计奖月份|业务日期|订单日期|month|period|date',normalized(v or ''),re.I)]
            except (ChainError,ProgramError,TypeError,ValueError,AttributeError):continue
            if (len(dates)==1 and dates[0] not in [share,*names] and len(set(labels))==len(labels) and len(set(base))==1 and base[0] and
                all(re.search(r'\d+$',x) for x in labels) and re.search(r'比例|份额|占比|share|rate',proportion,re.I)):
                candidates.append((sid,sheet,h,dates[0]))
    if len(candidates)!=1:return None
    sid,sheet,h,month=candidates[0];columns={month,share,*names}
    # For ambiguous merged body values a role or period may be inherited.
    # We cannot prove a missing-share branch untriggered without that rule.
    if any(r2>h and any(c1<=c<=c2 for c in columns) for c1,r1,c2,r2 in sheet.merges):return None
    included=missing=one=none=0;checked=[]
    try:
        for number,row in enumerate(sheet.rows[h:],h+1):
            if all(v is None or isinstance(v,str) and not v.strip() for v in row):continue
            value=sheet.literal(number,month,display=False);contains=window.contains(value)
            if contains is None:return None
            if not contains:continue
            included+=1;ratio=sheet.literal(number,share,display=True);values=[sheet.literal(number,c,display=True) for c in names]
            checked.append([number,value,ratio,values])
            if string(ratio):continue
            missing+=1;people=set()
            for v in values:
                if not string(v):continue
                # A list in a single physical name cell, or a numeric ID
                # without a name identity, is not a proven single name.
                if not isinstance(v,str) or re.search(r'[,，、;；/|&+]|\s',v.strip()):return None
                people.add(unicodedata.normalize('NFKC',v).strip())
            if len(people)>1:return None
            if people:one+=1
            else:none+=1
    except (ChainError,ProgramError,TypeError,ValueError,AttributeError):return None
    if not included:return None
    return {'version':'actual_recipient_share_trigger_v1','source':{'unit':uid,'file':unit['file'],'where':unit['where'],'quote':rule['source_quote']},
            'roster_file':sheet.file,'sheet':sheet.name,'sheet_id':sid,'header_row':h,'period':window.label,'period_column':get_column_letter(month),
            'name_columns':rule['name_columns'],'share_column':rule['share_column'],'eligible_rows':included,'missing_share_rows':missing,
            'one_name_rows':one,'no_name_rows':none,'triggered_rows':0,'actual_data_digest':fingerprint(checked),
            'decision_confirmed':False,'actual_pool_not_changed':True,
            'conclusion':'已逐行核对当前期间完整名单（含全部可能被项目匹配的行），空份额且多个不同姓名条件没有实际触发。保留原条件及实际发生时的财务确认义务，不为未来数据选择默认比例。'}


def annotate_recipient_share_branch_proofs(catalog,units,period):
    if period is None:return
    for uid,unit in units.items():
        unit.pop('current_recipient_share_branch_proof',None)
        if proof:=_actual_recipient_share_population(catalog,uid,unit,period):unit['current_recipient_share_branch_proof']=proof


def deferred_untriggered_recipient_share_question(catalog,question,evidence,period):
    """Withdraw a hypothetical missing-share question, never assign a share."""
    if (catalog is None or question.get('answer') or question.get('withdrawn') or
        question.get('decision_type') not in ('identity','binding','policy')):return None
    text=normalized(question.get('text',''))
    if not re.search(r'多个不同(?:姓名|人名)|(?:两个|两名|多个|两位)不同(?:姓名|人名|人员)',text):return None
    if not re.search(r'(?:没有|无|缺少|未填)(?:明确|个人|分配)*(?:比例|份额)',text):return None
    if re.search(r'同时[^。?？]{0,30}(?:费率单位|比例单位|计算基数|封顶|保底|扣减|冻结|其他规则)',text):return None
    if re.search(r'同一[^。;]{0,15}(?:多行|两行|不同记录|重复)|跨行|多个记录|多条名单',text):return None
    proofs=[]
    for uid,unit in catalog.blocks.items():
        raw=normalized(unit.get('active_text',unit.get('text','')))
        if not any(e.get('kind')=='original_quote' and e.get('ok') and e.get('file')==unit.get('file','')+' / '+unit.get('where','') and normalized(e.get('quote','')) in raw for e in evidence):continue
        rule=_recipient_share_rule(unit)
        if not rule:continue
        share=rule['share_column'];names=r'[/、,与和及]'.join(map(re.escape,rule['name_columns']))
        if not re.search(r'(?<![A-Za-z])'+share+r'(?:列)?(?:为)?空(?:值)?',text,re.I) or not re.search(names,text,re.I):continue
        if proof:=_actual_recipient_share_population(catalog,uid,unit,period):proofs.append(proof)
    return proofs[0] if len(proofs)==1 else None


def _questioned_native_endpoint_tables(catalog,question,evidence):
    """Identify the actual physical scope of a single endpoint question."""
    from bonus_agent.endpoint_policy import possible_endpoint_obligation,quoted_band_choice,verified_band_choice
    if catalog is None or question.get('decision_type')!='policy' or question.get('answer') or question.get('withdrawn'):return None
    q=normalized(question.get('text',''))
    choice=quoted_band_choice(q)
    if not choice:
        if not possible_endpoint_obligation(q):return None
        if not re.search(r'端点|端點|边界|邊界|上下界|上界|下界|等于|等於|左开|左開|左闭|左閉',q):return None
        if not re.search(r'归入|归属|归哪|哪一档|哪档|含上限|含下限|包含|是否含|口径|按哪|如何判定|如何处理|取档|取檔|选档|選檔|套用.{0,8}档',q):return None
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
    if choice and (len(tables)!=1 or not verified_band_choice(catalog,next(iter(tables)),q,choice,evidence)):return None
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


def already_explicit_endpoint_question(catalog,question,evidence,period,*,verified_policies=None):
    """Each questioned native axis itself proves its actual shared ends."""
    from bonus_agent.endpoint_policy import verified_explicit_native_endpoints
    tables=_questioned_native_endpoint_tables(catalog,question,evidence)
    if not tables:return None
    actual=verified_explicit_native_endpoints(catalog,table_ids=tables)
    if set(actual)!=tables:return None
    if verified_policies is not None and any(verified_policies.get(t)!=p for t,p in actual.items()):return None
    locations={loc for t in tables for rn,row in enumerate(catalog.tables[t].rows,1) for cn in range(1,len(row)+1)
               for loc in (catalog.tables[t].location(rn,cn),catalog.tables[t].file+' / '+catalog.tables[t].location(rn,cn))}
    if any(e.get('ok') and e.get('file') not in locations for e in evidence):
        return None  # do not suppress a real dispute with another source
    sources={fingerprint(d):d for p in actual.values() for d in p['actual_authority']}
    return {'tables':actual,'actual_authority':list(sources.values()),'applied_to_current_period':str(period),
            'source_evidence':list(evidence),'source_only_not_user_answer':True,'new_default_inferred':False}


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
        # Native table headings can be structural context (not a prose
        # block), but remain real citable raw cells/rows. Interpret only an
        # actual table/row ID with a continuous quote of that very row.
        if isinstance(sid,str) and isinstance(quote,str) and (native:=re.fullmatch(r'(T\d+)R(\d+)(?::\d+)?',sid)) and native[1] in catalog.tables:
            t=catalog.tables[native[1]];rn=int(native[2])
            if 1<=rn<=len(t.rows):
                actual=' | '.join(str(v) if v is not None else '' for v in t.rows[rn-1]);q=normalized(quote)
                if q and any(ch.isalnum() for ch in q) and q in normalized(actual):
                    result.append({'file':t.location(rn,1),'quote':quote,'ok':True,'kind':'physical_row'});continue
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


def _physical_choice(options):
    """Identify a simple, single-target source choice. Never infer a column."""
    if not isinstance(options,list) or len(options)<2:return None
    columns=[];targets=set();sheets=set()
    for option in options:
        if not isinstance(option,str):return None
        text=unicodedata.normalize('NFKC',option).strip()
        refs=re.findall(r'(?<![A-Za-z])([A-Z]{1,3})\s*列',text)
        if len(refs)!=1 or text.count('作为')!=1 or re.search(r'不取|不使用|排除|改为|不要|不作为|不得|放弃',text):return None
        if column_index_from_string(refs[0])>16384:return None
        columns.append(refs[0])
        sheets.update(re.findall(r'(?<![A-Za-z0-9])S[0-9]+(?![A-Za-z0-9])',text))
        field=text.split('作为',1)[1].strip()
        # Only a single, explicit field label or an ID followed by its label.
        if not re.fullmatch(r'(?:[A-Za-z_][A-Za-z0-9_]*/)?[\w]+',field):return None
        targets.add(field.split('/')[-1])
    if len(set(columns))!=len(columns) or len(targets)!=1 or len(sheets)>1:return None
    return columns,targets.pop(),sheets


def _verified_binding_cells(items):
    if not items or not all(isinstance(e,dict) and e.get('ok') is True and e.get('kind')=='physical_cell'
                            and e.get('file') and str(e.get('quote','')).strip() for e in items):return None
    return sorted((e['file'],str(e['quote'])) for e in items)


def repeated_binding_feedback(catalog,question,evidence,existing,*,scope,owner):
    """An exact repeated decision can be checked against the current answer.

    A free-text answer is never parsed as an option. Only present it to the
    independent reviewer, without inferring its intent or changing the check.
    """
    if (owner not in ('scope_mapping','reference_mapping') or not scope
            or getattr(catalog,'quality_scope',None)!=scope or question.get('decision_type')!='binding'
            or not question.get('missing') or not question.get('text')):return None
    cells=_verified_binding_cells(evidence)
    options=question.get('options')
    if not cells or not isinstance(options,list) or not all(isinstance(o,str) for o in options):return None
    key=decision_identity(owner,scope,question,evidence)
    matches=[]
    for item in existing:
        q=_question_dict(item)
        if not q.get('withdrawn') and q.get('decision_key')==key and q.get('scope_fingerprint')==scope:
            matches.append(q)
    if len(matches)!=1:return None
    prior=matches[0]
    if ((prior.get('decision_owner') or prior.get('related'))!=owner or prior.get('decision_type')!='binding'
            or prior.get('text')!=question['text'] or prior.get('diagnosis',{}).get('missing')!=question['missing']
            or sorted(prior.get('options',[]))!=sorted(options) or _verified_binding_cells(prior.get('evidence'))!=cells):
        return None
    answer=str(prior.get('answer') or '').strip()
    qid=prior.get('id')
    block=catalog.blocks.get('Rans_'+str(qid),{})
    auth=block.get('authority') or {}
    if (not qid or not answer or block.get('superseded_entirely') or block.get('active_text',answer)!=answer
            or block.get('text')!=answer or auth.get('kind')!='question_answer' or auth.get('id')!=qid
            or auth.get('scope')!=scope or auth.get('owner')!=owner or auth.get('decision_key')!=key
            or auth.get('value')!=answer or auth.get('question')!=prior['text']
            or _verified_binding_cells(auth.get('evidence'))!=cells):return None
    return {'prior_binding':{'id':qid,'question':prior['text'],'answer':answer},'source_cells':evidence,
            'action':'本批同一原件和同一问题已有原答复。按完整原文核对候选是否执行该答复，错误时提出修正。'
                     '若答复不足或存在新冲突，请具体说明新增证据及影响。仍须独立复核。'}


def binding_answer_feedback(questions,citations,existing,*,scope,owner):
    """Give the reviewer one chance to reconcile a confirmed physical choice.

    This is evidence for another independent review, never an answer, a patch,
    a change of rule ownership, or a waiver of a new business conflict.
    """
    phases=('scope_mapping','reference_mapping')
    if owner not in phases or not scope or len(questions)!=1 or len(citations)!=1:return None
    question=questions[0];evidence=citations[0]
    if not isinstance(question,dict) or question.get('decision_type')!='binding':return None
    cells=_verified_binding_cells(evidence)
    choice=_physical_choice(question.get('options'))
    if not cells or not choice:return None
    cols,target,sheets=choice
    # At least one of the offered columns must be in the cited cells.
    if not any(any(re.search(fr'!{col}[1-9][0-9]*$',file) for col in cols) for file,_ in cells):return None
    records=[]
    for item in existing:
        q=_question_dict(item)
        if (q.get('withdrawn') or not q.get('answer') or q.get('decision_type')!='binding'
                or (q.get('decision_owner') or q.get('related')) not in phases
                or q.get('scope_fingerprint')!=scope or _verified_binding_cells(q.get('evidence'))!=cells):continue
        old=_physical_choice(q.get('options'))
        if not old or old[1]!=target or set(old[0])!=set(cols):continue
        if sheets and old[2] and old[2]!=sheets:continue
        answer=q['answer'].split('；补充说明：',1)[0].strip()
        if answer not in q['options']:return None
        records.append({'id':q['id'],'question':q['text'],'answer':q['answer'],
                        'selected_column':old[0][q['options'].index(answer)]})
    if len(records)!=1:return None
    return {'current_question':question.get('text'),'confirmed_binding':records[0],
            'source_cells':evidence,'target':target,
            'action':'本批同一物理单元格、同一字段和备选列已有明确答复。核对候选与原答复，按所选列判断条件，'
                     '另一列值不同本身不构成新冲突。如绑定错误请修正。如另有原文冲突，说明新的证据和影响，仍可提问。'}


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
    # Data dispositions never become model rules. Replay needs the actual
    # case-scoped answers to validate the physical records again.
    catalog.quality_scope=scope
    catalog.quality_questions=[q.model_dump(mode='json') if hasattr(q,'model_dump') else q for q in questions]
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


def _answer_physical_cells(catalog,units,unit,seen=()):
    """Resolve exact recorded evidence through earlier answers to raw cells."""
    auth=unit.get('authority') or {};qid=auth.get('id')
    if auth.get('kind')!='question_answer' or not qid or qid in seen:return []
    result=[]
    for e in auth.get('evidence',[]):
        if not e.get('ok') or not e.get('quote') or e.get('kind') not in ('original_quote','physical_cell'):return []
        loc=e.get('file','');quote=normalized(e['quote'])
        parents=[u for u in units.values() if u.get('authority',{}).get('kind')=='question_answer'
            and u['authority'].get('scope')==auth.get('scope') and loc==u['file']+' / '+u['where']
            and quote in normalized(u['text'])]
        if len(parents)==1:
            cells=_answer_physical_cells(catalog,units,parents[0],(*seen,qid))
            if not cells:return []
            result.extend(cells);continue
        matches=[]
        for sid,sheet in catalog.sheets.items():
            prefixes=(sheet.file+' / '+sheet.name+'!',sheet.file+'/'+sheet.name+'!')
            for prefix in prefixes:
                if not loc.startswith(prefix):continue
                coordinate=loc[len(prefix):];m=re.fullmatch(r'([A-Z]+)(\d+)',coordinate)
                if not m:continue
                row=int(m[2]);col=column_index_from_string(m[1])
                if not 1<=row<=len(sheet.rows) or col>len(sheet.rows[row-1]):continue
                raw=sheet.literal(row,col,display=True)
                if normalized(raw)==quote:matches.append({'sheet':sid,'file':sheet.file,'worksheet':sheet.name,'cell':coordinate,'quote':e['quote']})
        if len(matches)!=1:return []
        result.extend(matches)
    return result


def annotate_reference_coefficient_answers(catalog,units,layouts):
    """Prove a clarification belongs to an existing reference-factor family.

    Require the current answer's exact physical evidence (or a scoped earlier
    answer leading to it), an actual named measurement column, the same
    measurement axis in real native interval tables, and an existing original
    rule about the coefficient. This routes responsibility, not rates or
    formulas. Distinct additional decisions remain independently routed.
    """
    term=lambda x:normalized(x).translate(str.maketrans('係數達發項務','系数达发项务'))
    for unit in units.values():
        unit.pop('reference_coefficient_answer_consumer',None)
    for uid,unit in units.items():
        auth=unit.get('authority') or {}
        if auth.get('kind')!='question_answer' or unit.get('role_category_alias_authority'):continue
        if not auth.get('scope') or not auth.get('decision_key') or auth.get('value')!=unit.get('text'):continue
        q=term(auth.get('question',''));answer=term(unit['text'])
        if not re.search(r'系数',answer):continue
        if re.search(r'(?:同时|另外|额外|另行|再另)[^。；;]{0,40}(?:发放|支付|奖励|扣减|扣除|增加|翻倍|分配|调整)(?:[^。；;]{0,30})(?:奖金|提成|金额|元|比例)',answer):continue
        cells=_answer_physical_cells(catalog,units,unit)
        if not cells or len({e['sheet'] for e in cells})!=1:continue
        sid=cells[0]['sheet'];sheet=catalog.sheets[sid]
        if not sheet.rows:continue
        fields=[]
        for i,header in enumerate(sheet.rows[0],1):
            f=term(header)
            if not f or len(f)<2 or f in {'金额','比例','比率','系数','费率','分数','数值','指标','数量','单位'} or f not in q or f not in answer:continue
            native=[{'table':tid,'file':catalog.tables[tid].file,'title':catalog.tables[tid].title,
                     'table_digest':fingerprint(catalog.tables[tid].rows),'forms':[{'id':form['id'],'axis':form['axis'],'rate_label':form['rate_label']} for form in t['forms']]}
                for tid,t in layouts.items() if t['percent_axis'] and t['forms']
                and all(f in term(form['axis']) and '系数' in term(form['rate_label']) for form in t['forms'])]
            if not native:continue
            originals=[{'unit':k,'file':u['file'],'where':u['where'],'quote':u.get('active_text',u['text'])}
                for k,u in units.items() if not u.get('authority') and not u.get('table') and not u.get('superseded_entirely')
                and f in term(u.get('active_text',u['text'])) and '系数' in term(u.get('active_text',u['text']))
                and re.search(r'查不到|未匹配|缺失|为空|空值|匹配|最低档|区间|档位',term(u.get('active_text',u['text'])))]
            if not originals:continue
            # This answer must discuss only this family. A source-local
            # identity assertion may contain a cited cell rather than the
            # measurement name; an unrelated separate duty is not moved.
            if any(f not in segment and '系数' not in segment and not any(e['cell'] in segment for e in cells)
                   for segment in re.split(r'[。\n]+',answer) if segment):continue
            fields.append((i,str(header),native,originals))
        if len(fields)!=1:continue
        i,header,native,originals=fields[0]
        unit['reference_coefficient_answer_consumer']={
            'kind':'actual_reference_measurement_coefficient_consumer','question_id':auth['id'],
            'decision_key':auth['decision_key'],'scope':auth['scope'],'answer_digest':fingerprint(unit['text']),
            'asking_owner':auth['owner'],'execution_owner':'coefficient_policy','physical_field':header,
            'physical_header':{'sheet':sid,'file':sheet.file,'worksheet':sheet.name,'cell':get_column_letter(i)+'1'},
            'physical_evidence':cells,'actual_native_intervals':native,'actual_original_policy_sources':originals}


def proven_reference_coefficient_answer(unit):
    p=unit.get('reference_coefficient_answer_consumer');a=unit.get('authority') or {}
    if (isinstance(p,dict) and p.get('kind')=='actual_reference_measurement_coefficient_consumer'
            and p.get('execution_owner')=='coefficient_policy' and a.get('kind')=='question_answer'
            and p.get('question_id')==a.get('id') and p.get('decision_key')==a.get('decision_key')
            and p.get('scope')==a.get('scope') and p.get('asking_owner')==a.get('owner')
            and a.get('value')==unit.get('text') and p.get('answer_digest')==fingerprint(unit.get('text'))):
        return p
    return None


def annotate_readonly_report_answers(units):
    """Prove an actual scoped, explicit raw-report-only answer from its evidence.

    A question raised while exporting can still reveal a real financial error.
    Do NOT lock all export answers. This narrow proof needs an exact original
    raw-column declaration, exact requested names, and an explicit answer
    limiting the decision to display and preserving the verified calculation.
    The later actual-source projection must separately prove physical cells.
    """
    from bonus_agent.adaptive_report_layout import split_fields
    from bonus_agent.adaptive_rules import explicit_formulas,explicit_binding_assertions
    raw_heading=re.compile(r'^\s*(?:\d+[.、]\s*)?原始(?:列|字段)\s*[：:](?P<fields>.+)$')
    for unit in units.values():
        unit.pop('readonly_report_answer',None)
        a=unit.get('authority') or {};text=unit.get('text','');n=normalized(text)
        if a.get('kind')!='question_answer' or a.get('owner')!='export' or a.get('value')!=text or not a.get('scope'):continue
        boundary=re.match(r'^(?:仅|只)(?:用于|供|作(?:为)?)(?:最终|本次|本批|当前)?(?:报表|结果表|输出)(?:的)?原始(?:列|字段)(?:的)?(?:展示|显示|列示)(?:[，,。；;]|$)',n)
        if not boundary or not re.search(r'不(?:会)?(?:改变|修改|影响|调整)[^。；;]{0,35}(?:金额|核算|计奖|舍入|选行)',n):continue
        if explicit_formulas(text) or explicit_binding_assertions(text):continue
        # Reject affirmative new arithmetic/payment actions, even when the
        # answer happens to mention a report. These must stay with semantic
        # review and the responsible financial node.
        if re.search(r'重新(?:计算|核算|分配)|改按|改为|新增|额外(?:扣|计|加)|上调|下调|提高|降低|免扣|免冻|不再(?:扣|冻)|补发|冻结|扣减|暂扣|发放|扣除|(?:四舍五入|舍入)(?:到|至)|(?:按|乘以)\d+(?:\.\d+)?%',n):continue
        evidence=[]
        for e in a.get('evidence',[]):
            if not e.get('ok') or e.get('kind')!='original_quote' or not e.get('quote'):evidence=[];break
            loc=e.get('file','');quote=normalized(e['quote'])
            actual=[]
            for uid,other in units.items():
                if other.get('authority') or other.get('superseded_entirely') or not other.get('report_field_list'):continue
                actual_text=other.get('active_text',other.get('text',''));m=raw_heading.fullmatch(actual_text.strip())
                if not m or loc not in (other['file']+' / '+other['where'],other['file']+'/'+other['where']):continue
                if quote not in normalized(actual_text):continue
                qheading=raw_heading.fullmatch(e['quote'].strip())
                labels=split_fields(qheading['fields'] if qheading else e['quote'])
                source_labels={normalized(x) for x in split_fields(m['fields'])}
                if not labels or not all(normalized(x) in source_labels and normalized(x) in n and normalized(x) in normalized(a.get('question','')) for x in labels):continue
                actual.append({'unit':uid,'file':other['file'],'where':other['where'],'actual_quote':actual_text,'question_quote':e['quote'],'fields':labels})
            if len(actual)!=1:evidence=[];break
            evidence.append(actual[0])
        if not evidence:continue
        unit['readonly_report_answer']={'kind':'actual_readonly_report_answer','question_id':a['id'],'scope':a['scope'],
            'answer_digest':fingerprint(text),'evidence_digest':fingerprint(a['evidence']),'source_evidence':evidence,
            'execution_owner':'export','explicit_scope':boundary[0],
            'meaning':'当前原件明确原始报表列，用户明确只展示且不改变已核算金额；整条答复的字段指向、读行范围、唯一值及不猜值均是报表义务，不是重新筛选/计算业务。实际物理字段仍须在报表节点独立证明。'}


def proven_readonly_report_answer(unit):
    a=unit.get('authority') or {};p=unit.get('readonly_report_answer')
    if (not isinstance(p,dict) or p.get('kind')!='actual_readonly_report_answer' or a.get('kind')!='question_answer'
            or a.get('owner')!='export' or p.get('question_id')!=a.get('id') or p.get('scope')!=a.get('scope')
            or p.get('answer_digest')!=fingerprint(unit.get('text','')) or a.get('value')!=unit.get('text')
            or p.get('evidence_digest')!=fingerprint(a.get('evidence',[])) or p.get('execution_owner')!='export'
            or not p.get('source_evidence')):return None
    return p


def answer_route_flexible(unit):

    """A substantive answer may be independently routed clause by clause.

    Bare values/identity choices retain their recorded context. Formal rule
    revisions still have a fixed responsible owner. A proven exact native
    consumer is stronger than a model's phase label.
    """
    from bonus_agent.adaptive_role_units import proven_category_answer
    a=unit.get('authority') or {}
    return bool(unit.get('question_execution_route_version')=='reviewed_answer_clause_v1'
        and a.get('kind')=='question_answer' and not proven_category_answer(unit)
        and not proven_reference_coefficient_answer(unit) and not proven_readonly_report_answer(unit)
        and re.search(r'计算|核算|读取|匹配|取值|分配|归属|冻结|扣减|舍入|输出|汇总|排除|计入|使用|采用',normalized(unit.get('text',''))))


def execution_authority_owner(unit):
    from bonus_agent.adaptive_role_units import proven_category_answer
    if p:=proven_category_answer(unit):return p['execution_owner']
    if p:=proven_reference_coefficient_answer(unit):return p['execution_owner']
    if p:=proven_readonly_report_answer(unit):return p['execution_owner']
    if answer_route_flexible(unit):return None
    return (unit.get('authority') or {}).get('owner')
