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
        if rule.get('source_effect')=='self_document_nonreplacement_guard':continue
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


def self_document_registered_scope_limit(quote):
    """Recognize a complete batch-registration boundary, not the registration.

    A historical decision compilation can be restricted to an exact set of
    registered input fingerprints as well as a period. No amount/approval
    rule is swallowed; extra financial statements must retain their own duty.
    """
    from bonus_core.data.period import Period
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
    period=r'\d{4}(?:[-年/.]?\d{1,2}月?|[Qq][1-4])?(?:(?:~|～|至|到|—)\d{4}[-年/.]?\d{1,2}月?)?'
    m=re.fullmatch(r'(?:只|仅|僅)适用于(?:核算|计算|计奖)期间(?P<period>'+period+r')[,，]且(?:本批|本次)'
        r'(?P<count>[1-9]\d{0,4})份(?:原始)?(?:上传)?材料(?P<guide>(?:和|及|与)场景说明)?的(?:文件)?(?:指纹|哈希)'
        r'(?:全部|均)与(?:登记|注册|已确认)版本一致的(?:案卷|批次)[。;；]'
        r'其他期间、制度(?:修订|变更)、(?:原始)?(?:数据|材料)变动时重新核对适用范围[。;；]'
        r'(?:本|该)(?:文件|说明|文档)(?:整理|记录|汇总)(?:此前|先前)已(?:收到|取得)的财务答复(?:和|及|与)已核对的原文定位[,，]'
        r'不是参考答案[,，]不确认任何本期核算结果[,，](?:也|并)?不替代本案(?:总额确认|金额确认)(?:或|及|和)独立复核',q)
    if not m:return None
    try:window=Period.parse(m['period'])
    except ValueError:return None
    return {'kind':'self_document_registered_scope_limit','declared_period':window.label,'raw_material_count':int(m['count']),
        'includes_guide':bool(m['guide']),'requires_actual_registration':True,'does_not_approve_amounts':True,'not_primary_population_filter':True}


def self_document_nonreplacement_guard(quote):
    """A supplement's explicit non-replacement limit is not a money action.

    Require the complete document-subject, exclusive supplemental topic,
    negative replacement predicate and existing-policy noun scope. A word
    such as "冻结" or "计算基数" in that scope is a named topic, not a new
    instruction to freeze or calculate funds. Mixed/conditional financial
    instructions are deliberately excluded from this source-only proof.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
    m=re.fullmatch(r'(?P<document>(?:本|该|該)(?:补充|補充)?(?:说明|說明|文件|文档|文檔|通知|材料|规则|規則|约定|約定))'
        r'(?:仅|僅|只)(?:用于|用於)?(?:补充|補充|说明|說明|明确|明確|澄清)(?P<topic>[^,，。；;]{1,45})[,，;；]'
        r'(?:并|並)?(?:不|不得|不能)(?:替代|取代|改变|改變|修改|调整|調整|覆盖|覆蓋|变更|變更)'
        r'(?P<policy>(?:现行|現行|原有|原|已确认|已確認)?(?:制度|政策|规则|規則|办法|辦法|规定|規定))'
        r'(?:中|内|內)?(?:的)?(?P<other>[^,，。；;]{1,100})',q)
    if not m:return None
    # Only bounded title/noun phrases, not hidden definitions, numeric
    # assignments, exceptions, conditions or an additional imperative.
    noun_ending=r'(?:时点|時點|时间|時間|时机|時機|方式|方法|口径|口徑|基数|基數|比例|费率|費率|系数|系數|单位|單位|精度|范围|範圍|条件|條件|标准|標準|规则|規則|规定|規定|字段|格式|流程|要求|资格|資格|归属|歸屬|冻结|凍結|暂扣|暫扣|发放|發放|汇总|匯總|计算|計算|分配|身份|名单|名單|周期|期限|扣款)'
    forbidden=r'\d|[=%％+*/<>]|必须|必須|须|須|应当|應當|一律|全部|另行|额外|額外|同时|同時|此外|但是|但|否则|否則|如果|若|当|當|则|則|除外|豁免|等于|等於|改为|改為|设为|設為|取值|计入|計入|扣除|补发|補發|冻结(?:奖金|提成)|凍結(?:獎金|提成)'
    def noun(x):return bool(re.fullmatch(r'[A-Za-z\u3400-\u9fff]{0,36}'+noun_ending,x) and not re.search(forbidden,x))
    if not noun(m['topic']):return None
    tail=re.fullmatch(r'(?P<topics>.*?)(?:等)?(?:其他|其它|其餘)?(?:口径|口徑|规则|規則|规定|規定|条款|條款|政策|办法|辦法|要求)',m['other'])
    if not tail:return None
    protected=[x for x in re.split(r'、|以及|及|和|与|與',tail['topics']) if x]
    if not all(noun(x) for x in protected):return None
    return {'kind':'self_document_nonreplacement_guard','document_subject':m['document'],
            'supplemented_topic':m['topic'],'existing_policy':m['policy'],'protected_topics':protected,
            'does_not_replace_other_rules':True,'introduces_no_new_financial_action':True}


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
        if rule.get('source_effect')=='self_document_registered_scope_limit':
            from bonus_agent.registered_confirmations import VERSION
            from bonus_core.data.period import Period
            limit=self_document_registered_scope_limit(quote);actual=unit.get('registered_confirmation_proof') or {}
            try:current=Period.parse(period)
            except ValueError:current=None
            if (limit and actual.get('version')==VERSION and actual.get('period')==limit['declared_period']
                    and current and actual.get('verified_period')==current.label
                    and len(actual.get('raw_material_names',[]))==limit['raw_material_count']
                    and (not limit['includes_guide'] or actual.get('guide_name'))
                    and actual.get('input_hashes',{}).get(unit.get('file'))==actual.get('document_sha256')):
                proof.update(kind=limit['kind'],boundary=limit,registration=actual,does_not_approve_amounts=True,
                    verification='程序已对本批实际登记组织、期间、上传材料、场景说明及确认文件的指纹重新核对。只证明说明的适用范围；各业务条款仍需分别绑定、计算、独立复核及本版总额确认。')
                proofs[rid]=proof
            continue
        if rule.get('source_effect')=='self_document_nonreplacement_guard':
            guard=self_document_nonreplacement_guard(quote)
            if guard:
                proof.update(kind=guard['kind'],boundary=guard,
                    verification='实际补充说明只约束自身解释范围，不新增资金动作或更改其他制度。各实际比例、计算、扣减及其他规则仍由原件各自的真实义务独立核验和执行；本声明不授权填补缺失规则。')
                proofs[rid]=proof
            continue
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
