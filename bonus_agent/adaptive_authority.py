"""Program-owned evidence for source authority/applicability obligations.

An instruction to use an applicable decision is not a row-level assertion
or a new formula. Close only the procedural obligation with actual current
source authority; the underlying substantive rules remain in their normal
calculation phases and still require full executable coverage.
"""
from __future__ import annotations

from pathlib import Path
import re
from bonus_agent.adaptive_questions import current_authority_documents
from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint


TOPICS=(('快照',r'快照'),('平均窗口',r'月平均|日平均|期间平均|平均窗口|平均.{0,8}(?:期间|窗口|月份)'),
        ('舍入',r'舍入|四舍五入|到分'),('费率',r'费率|提成率|计奖率'),
        ('冻结',r'冻结|暂扣|回款状态'),('人员身份',r'人员身份|姓名|员工编号'))


def _active(unit):return str(unit.get('active_text',unit.get('text','')))


def _topics(text):return {name for name,pattern in TOPICS if re.search(pattern,normalized(text))}


def _evidence(uid,unit,quote=None):
    actual=_active(unit);quote=actual if quote is None else quote
    if not normalized(quote) or normalized(quote) not in normalized(actual):return None
    return {'unit':uid,'file':unit['file'],'where':unit['where'],'quote':quote,'source_digest':fingerprint(actual)}


def _operative_decisions(units,obligations,authorities,topic,*,file=None):
    results=[]
    for rid,rule in obligations.items():
        unit=units.get(rule['unit'],{});quote=str(rule.get('quote',''));q=normalized(quote)
        if unit.get('file') not in authorities or (file and unit.get('file')!=file) or unit.get('superseded_entirely'):continue
        if topic not in _topics(q) or re.search(r'是否|待确认|示例|举例|须依据|应有明确证据',q):continue
        if not re.search(r'用于|适用|采用|按.{0,100}(?:计算|累计|汇总|四舍五入|除|匹配|冻结|处理|执行)|四舍五入|取值',q):continue
        if re.match(r'^(?:不得|不应|不能|禁止)',q):continue
        if proof:=_evidence(rule['unit'],unit,quote):results.append({'decision_rule':rid,**proof})
    return results


def _months(text):
    q=normalized(text);result={int(v) for v in re.findall(r'(?:^|[^\d])(?:\d{4}[-年]?)?(0?[1-9]|1[0-2])月',q)}
    result.update(int(v) for v in re.findall(r'(?<!\d)\d{4}[-年]?(0[1-9]|1[0-2])(?!\d)',q))
    return result


def authority_requirement_kind(quote):
    """Recognize a procedural obligation *before* a model assigns a phase.

    Recognition is not proof of authorization. An unknown topic or missing
    effective-period document remains a real unresolved authority question.
    No financial directive, quantity, exclusion or arithmetic is removed.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
    # Authority applies to a single operative statement, not every other
    # condition written in the same paragraph. In particular, a document
    # scope limit followed by a source-evidence gate must remain two rules.
    if re.search(r'[。；;\n]',q):return None
    need=re.fullmatch(r'(.{2,100})(?:须|必须|应)(?:依据|以)(?:适用)?(?:规则|制度|政策)(?:或|及)财务确认(?:为准)?',q)
    if need and not re.search(r'且|同时|此外|但|除外|一律|归零|不得|不计|不发|[=%％<>]',need[1]):
        return {'kind':'current_financial_authority','subjects':re.split(r'及|和|与|、',need[1])}
    limited=re.fullmatch(r'.{0,25}《([^》]+)》(?:明确)?(?:只|仅)适用于([^,。;；]+)[,，](?:不|不得)自动(?:扩大|扩展|延伸|适用)(?:到|至|于).+',q)
    if limited:return {'kind':'document_scope_limit','document':limited[1],'declared_scope':limited[2]}
    if re.fullmatch(r'未确认的?.{0,40}(?:业务)?口径(?:应|须|必须)有明确证据[,，]不得(?:根据|依据|按)(?:验收|参考|预期)(?:金额|答案|结果)倒推',q):
        return {'kind':'source_evidence_guard'}
    return None


def self_document_scope_limit(quote):
    """A document's own period/automatic-reuse limit is not a row filter.

    Recognize only the complete explicit self-reference and no independent
    financial action. The actual declaration cannot itself authorize a
    wider period; that requires a separately proved current authority.
    """
    from bonus_core.data.period import Period
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
    period=r'\d{4}[-年/.]?\d{1,2}月?(?:(?:~|～|至|到|—|–)\d{4}[-年/.]?\d{1,2}月?)?'
    m=re.fullmatch(r'(?:适用范围|適用範圍)[:：](?:本|该|該)(?:验证包|驗證包|说明|說明|文件|文档|文檔|材料|规则|規則)(?:的)?(?P<period>'+period+r')(?:核算|计算|計算|计奖|計獎)[;；。,.，](?:不|不得)自动(?:适用于|扩大到|扩展到|延伸到)其他(?:批次|期间|月份|规则|規則)(?:(?:或|及|和)其他(?:批次|期间|月份|规则|規則))*',q)
    if not m:return None
    try:window=Period.parse(m['period'])
    except ValueError:return None
    if not window:return None
    return {'kind':'self_document_scope_limit','declared_scope':m['period'],'declared_period':window.label,
        'not_primary_population_filter':True,'explicit_extension_required':True}


def source_authority_proofs(units,obligations,period):
    """Return only source-backed procedural rule proofs, never guessed values.

    A narrowly recognized authority requirement with missing/conflicting
    evidence remains an unresolved real obligation; it is not converted to
    background, a constant-true check or an implied financial answer.
    """
    authorities=current_authority_documents(units,period);proofs={}
    for rid,rule in obligations.items():
        if rule.get('phase')!='reference_mapping' or rule.get('operation')!='validation' or rule.get('formula') or rule.get('binding_assertions'):continue
        unit=units.get(rule.get('unit'),{});quote=str(rule.get('quote',''));q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
        original=_evidence(rule['unit'],unit,quote) if unit and not unit.get('superseded_entirely') else None
        if not original:continue
        proof={'rules':[rid],'requirement':original,'period':str(period)}
        if rule.get('source_effect')=='confirmed_marker_provenance':
            markers=unit.get('current_confirmed_marker_evidence') or [];decisions=[]
            for marker in markers:
                actual=units.get(marker.get('unit'),{});source_file=actual.get('file')
                if source_file not in authorities or actual.get('superseded_entirely') or not _evidence(marker['unit'],actual,marker['quote']):break
                matching=[(dr,r) for dr,r in obligations.items() if r.get('unit')==marker['unit'] and r.get('phase')=='scope_mapping'
                          and r.get('operation')=='population' and normalized(marker['quote']) in normalized(r['quote'])]
                if not matching:break
                decisions.extend({'decision_rule':dr,**_evidence(r['unit'],actual,r['quote'])} for dr,r in matching)
            else:
                if decisions:
                    proof.update(kind='confirmed_marker_provenance',decisions=decisions,
                        authority=authorities[decisions[0]['file']],verification='历史来源备注中的待确认标记已有本期真实原文决定；实际剔除仍由对应主集合规则执行，不新增第二个筛选或复用历史用户答复')
                    proofs[rid]=proof
            continue
        need=re.fullmatch(r'([^。；;]{2,100})(?:须|必须|应)(?:依据|以)(?:适用)?(?:规则|制度|政策)(?:或|及)财务确认(?:为准)?',q)
        if need:
            if re.search(r'且|同时|此外|但|除外|一律|归零|不得|不计|不发|[=%％<>]',need[1]):continue
            subjects=re.split(r'及|和|与|、',need[1]);topics=[_topics(s) for s in subjects]
            if any(len(t)!=1 for t in topics):continue
            decisions=[]
            for topic in dict.fromkeys(next(iter(t)) for t in topics):
                matches=_operative_decisions(units,obligations,authorities,topic)
                if len(matches)!=1:break  # conflicting/ambiguous authority is not resolved by a guess
                decisions.extend(matches)
            else:
                if decisions and len({d['file'] for d in decisions})==1:
                    proof.update(kind='current_financial_authority',authority=authorities[decisions[0]['file']],decisions=decisions,
                                 verification='实际当期权威声明及每个要求的实际业务决定均存在；对应计算义务仍全部执行')
                    proofs[rid]=proof
            continue
        limited=re.fullmatch(r'[^。；;]{0,25}《([^》]+)》(?:明确)?(?:只|仅)适用于([^,。;；]+)[,，](?:不|不得)自动(?:扩大|扩展|延伸|适用)(?:到|至|于)[^。；;]+',q)
        if limited:
            name,scope=limited.groups();months=_months(scope);topics=_topics(name)
            if len(months)!=1 or len(topics)!=1:continue
            month=next(iter(months));topic=next(iter(topics))
            historical=[_evidence(uid,u) for uid,u in units.items() if normalized(Path(u.get('file','')).stem)==normalized(name)
                         and re.search(r'适用范围|只适用|仅适用',normalized(_active(u))) and month in _months(_active(u))
                         and re.search(r'不自动|不得自动|仅适用|只适用',normalized(_active(u)))]
            if len(historical)!=1:continue
            # A wider selected period requires actual explicit authorization
            # of this topic, not a silent extension of the older document.
            extensions=[]
            for filename,authority in authorities.items():
                text=normalized(authority['quote'])
                if topic not in _topics(text) or month not in _months(text) or not re.search(r'原.{0,70}(?:仅|只)适用.{0,70}(?:确认|修订).{0,20}(?:扩展|扩大|延伸)',text):continue
                decisions=_operative_decisions(units,obligations,authorities,topic,file=filename)
                if decisions:extensions.append((authority,decisions))
            if len(extensions)==1:
                proof.update(kind='explicit_scope_extension',old_scope=historical[0],authority=extensions[0][0],decisions=extensions[0][1],
                             verification='旧说明原有适用范围已核对；当期实际财务明确扩展该口径，不自动扩展其他规则')
                proofs[rid]=proof
            elif (re.fullmatch(r'\d{4}[-年](?:0[1-9]|1[0-2])',str(period)) and int(str(period)[-2:])==month
                  and re.search(r'(?<!\d)'+str(period)[:4]+r'[-年]?0?'+str(month)+r'(?!\d)',normalized(historical[0]['quote']))):
                proof.update(kind='original_scope_limit',old_scope=historical[0],verification='所选期间即实际原说明限定月份，没有扩大适用范围')
                proofs[rid]=proof
            continue
        if re.fullmatch(r'未确认的?.{0,40}(?:业务)?口径(?:应|须|必须)有明确证据[,，]不得(?:根据|依据|按)(?:验收|参考|预期)(?:金额|答案|结果)倒推',q):
            # The existing source compiler verifies every operative quote;
            # the case supplies reference results separately, never to the
            # model. This is a procedural evidence gate, not an amount rule.
            if all(_evidence(x['unit'],units[x['unit']],x['quote']) for x in obligations.values() if x.get('unit') in units) and all(x.get('unit') in units for x in obligations.values()):
                proof.update(kind='source_evidence_guard',source_obligations=len(obligations),
                             source_digest=fingerprint({k:(v['unit'],v['quote']) for k,v in obligations.items()}),
                             verification='所有有效条款均引用实际原文；真实业务疑义必须确认，参考金额不能作为规则依据')
                proofs[rid]=proof
    # The same old source may state its own limit, and another actual
    # document can reference that limit. They are two original obligations
    # on provenance, not two filters of the current primary population.
    # Reuse only an exact, independently established extension of this very
    # historical source and retain its substantive decisions separately.
    from bonus_core.data.period import Period
    try:current=Period.parse(str(period))
    except ValueError:current=None
    for rid,rule in obligations.items():
        if rule.get('source_effect')!='self_document_scope_limit' or rule.get('phase')!='reference_mapping' or rule.get('operation')!='validation':continue
        unit=units.get(rule.get('unit'),{});limit=self_document_scope_limit(rule.get('quote',''))
        original=_evidence(rule['unit'],unit,rule['quote']) if limit and unit and not unit.get('superseded_entirely') else None
        if not original or not current:continue
        old=Period.parse(limit['declared_scope']);proof={'rules':[rid],'requirement':original,'period':str(period),
            'declared_period':old.label,'not_primary_population_filter':True}
        if old.start<=current.start and current.end<=old.end:
            proof.update(kind='self_document_original_scope',old_scope=original,verification='实际所选期间在该说明自己明示的范围内；这是文档适用性核验，不改变主业务记录筛选。')
            proofs[rid]=proof;continue
        extensions=[(other,v) for other,v in proofs.items() if v.get('kind')=='explicit_scope_extension'
            and v.get('old_scope',{}).get('unit')==rule['unit'] and v['old_scope'].get('file')==unit['file']
            and v['old_scope'].get('source_digest')==original['source_digest'] and v.get('period')==str(period)]
        if len(extensions)!=1:continue  # No guessing an extension from a similar topic or another batch.
        other,extension=extensions[0]
        proof.update(kind='self_document_scope_extension',old_scope=original,authority=extension['authority'],decisions=extension['decisions'],
            linked_scope_authority_rule=other,verification='当前真实权威明确扩展该原说明的口径，原说明范围限制不限制本批主集合；实际新旧口径仍各自按权威规则核验，不扩大其他制度。')
        proofs[rid]=proof
    return proofs
