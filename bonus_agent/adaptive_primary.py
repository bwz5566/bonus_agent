"""Source-proven direct recipient as the primary calculation grain.

An employee mentioned in a policy is not sufficient evidence of this mode.
Require actual independent-per-recipient calculation and absence of a shared
allocation pool. The primary object can then be a person, rather than a
project whose amount is subsequently split. No names, rates or template fields
are prescribed by this adapter.
"""
from __future__ import annotations

import re
import unicodedata

from bonus_core.engine.adaptive import ProgramError,contract


DIRECT='direct_recipient_primary'
PRIMARY_CONTRACT_VERSION='reviewed_primary_grain_v1'
PRIMARY_ROLES=('independent','no_pool','handoff','include_all','final_payable')


def _text(value):
    return re.sub(r'\s+','',unicodedata.normalize('NFKC',str(value)))


def primary_source_spans(raw):
    # Preserve actual punctuation and original span boundaries. Joining
    # fragments with a fabricated newline made two independent real models
    # quote text that was not present in the physical source.
    return {i:m.group().strip() for i,m in enumerate(re.finditer(r'[^。！？；;\n]+(?:[。！？；;]|(?=\n)|$)',str(raw)),1) if m.group().strip()}


def primary_contract_context(units):
    """Select possible grain declarations, not the meaning of the clauses.

    This is a bounded semantic review of actual policy, not an inferred
    grain from a column name or a requirement to use a particular phrase.
    The already-proven older no-deduction shape retains its fast path.
    """
    person=r'员工|人员|个人|本人|收款人|职工|职员|member|employee|recipient|person|staff|worker'
    grain=r'独立|分别|逐名|逐人|按人|各自|主集合|主表|主对象|核算对象|计奖对象|individually|independent|separate|primary|per.person|each'
    accounting=r'预发|扣抵|抵扣|扣除|扣减|扣款|预付|代扣|deduct|offset|advance|withhold'
    rows={uid:{'file':u['file'],'where':u['where'],'text':u.get('active_text',u['text'])} for uid,u in units.items()
          if not any(u.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely','table'))}
    possible=any(re.search(person,v['text'],re.I) and re.search(grain,v['text'],re.I) for v in rows.values())
    if not possible:return {}
    if direct_witness(units) and not any(re.search(accounting,v['text'],re.I) for v in rows.values()):return {}
    # Include all actual clauses about calculation objects, ownership,
    # identity, full population, financial destinations and final earnings.
    # Omitted unrelated rate tables still receive the normal rule review.
    cues=person+'|'+grain+'|'+accounting+r'|奖金池|共享|分摊|归属|实发|应发|应得|发放|支付|到账|结算|可分配|计奖|总额|pool|redistribut|payment|payout|entitlement|allocation|earnings|settlement|paid'
    selected={}
    for uid,v in rows.items():
        spans=[{'span':i,'quote':q} for i,q in primary_source_spans(v['text']).items() if re.search(cues,q,re.I)]
        if spans:selected[uid]={**v,'spans':spans}
    return selected


def validate_primary_contract(units,decision):
    """Validate exact evidence for a separately, independently reviewed grain.

    The model supplies semantics, never fabricated amounts, rows or physical
    columns. The saved proof is re-created against the current source bytes.
    """
    contract(decision,required=('mode','reason','evidence'),label='核算对象合同',owner='scope_mapping')
    mode=decision['mode'];evidence=decision['evidence']
    if mode not in (DIRECT,'object_primary') or not isinstance(decision['reason'],str) or not decision['reason'].strip():
        raise ProgramError('请选择实际需要独立核算的对象，不要仅依据表名或人员列判断',owner='scope_mapping',kind='coverage')
    if not isinstance(evidence,dict) or set(evidence)-set(PRIMARY_ROLES):
        raise ProgramError('核算粒度合同须使用真实原文，不能自行定义新的证据类型',owner='scope_mapping',kind='contract')
    if mode==DIRECT and any(not evidence.get(k) for k in ('independent','no_pool','handoff','final_payable')):
        raise ProgramError('人员独立核算需要独立计奖对象、无跨人分池、本人归属，以及实际最终应发规则四种原文证据；仅有员工编号或人员汇总不够',owner='scope_mapping',kind='coverage')
    if mode!=DIRECT and any(evidence.values()):
        raise ProgramError('主对象先算、人员后归属时无需伪造人员独立计奖的证据类别；保留实际理由，evidence={}即可',owner='scope_mapping',kind='contract')
    if mode==DIRECT and any(not isinstance(evidence.get(k),list) or len(evidence[k])!=1 for k in ('no_pool','handoff','final_payable')):
        raise ProgramError('请为无跨人分池、本人直接归属及最终实发各选择一处最直接原文，不要把扣抵公式、关联字段或中间余额混入证据',owner='scope_mapping',kind='coverage')
    proof={'contract_version':PRIMARY_CONTRACT_VERSION,'mode':mode,'reason':decision['reason']}
    for role in PRIMARY_ROLES:
        values=evidence.get(role,[])
        if not isinstance(values,list):raise ProgramError(f'{role} 必须是原文证据列表',owner='scope_mapping',kind='contract')
        seen=set();items=[]
        for item in values:
            contract(item,required=('unit',),optional=('quote','span'),label='核算对象依据',owner='scope_mapping')
            uid=item['unit'];unit=units.get(uid) if isinstance(uid,str) else None;quote=item.get('quote')
            if 'span' in item:
                number=item['span'];spans=primary_source_spans(unit.get('active_text',unit['text'])) if unit else {}
                if type(number) is not int or number not in spans or quote is not None and _text(quote)!=_text(spans[number]):
                    raise ProgramError('核算对象依据的原文段号不存在或与所附引文冲突，请选actual_declarations中的真实span',owner='scope_mapping',kind='coverage',rules=[uid] if isinstance(uid,str) else [],location=f'{unit["file"]}/{unit["where"]}' if unit else None,details={'failure_code':'primary_grain_evidence','unit':uid,'span':number,'actual_spans':list(spans)})
                quote=spans[number]
            q=_text(quote) if isinstance(quote,str) else ''
            if not unit or not q or any(unit.get(k) for k in ('structural_header','superseded_entirely','table')) or q not in _text(unit.get('active_text',unit['text'])):
                raise ProgramError('核算对象依据未在当前真实有效材料中找到，请从实际单元逐字选择',owner='scope_mapping',kind='coverage',rules=[uid] if isinstance(uid,str) else [],location=f'{unit["file"]}/{unit["where"]}' if unit else None,details={'failure_code':'primary_grain_evidence','unit':uid,'quote':quote})
            if re.match(r'^(?:例如|举例|假设|示例|example|for example)',quote,re.I):
                raise ProgramError('示例不能替代真实核算对象规定',owner='scope_mapping',kind='coverage',rules=[uid])
            if (uid,q) in seen:raise ProgramError('同一核算对象证据重复登记',owner='scope_mapping',kind='contract',rules=[uid])
            # These spans will drive routing. A source amount or foreign-key
            # clause, even if true, cannot serve as an instruction to split
            # or hand off that amount to another person.
            if role=='no_pool' and not (re.search(r'无|没有|不|no|not|without',q,re.I) and re.search(r'共享|奖金池|奖励池|跨人|跨员工|重分|分摊|角色.{0,8}分配|pool|redistrib|share',q,re.I)):
                raise ProgramError('无共享奖金池的证据必须是该实际业务规定，真实预发或抵扣公式不是跨人分池规定',owner='scope_mapping',kind='coverage',rules=[uid])
            if role=='handoff' and not re.search(r'本人|各自|归属|直接.{0,20}(?:发|支付|到账)|own|recipient|direct.{0,20}(?:pay|assign)',q,re.I):
                raise ProgramError('本人直接归属的证据不能由仅声明原始字段或外键的条款代替',owner='scope_mapping',kind='coverage',rules=[uid])
            seen.add((uid,q));items.append({'unit':uid,'file':unit['file'],'where':unit['where'],'quote':quote})
        proof[role]=items
    return proof


def prepare_primary_draft(units,decision):
    """Validate the draft before review. Only object mode has no direct-pay evidence."""
    implicit_empty=(isinstance(decision,dict) and set(decision)=={'mode','reason'}
                    and decision['mode']=='object_primary')
    candidate={**decision,'evidence':{}} if implicit_empty else decision
    proof=validate_primary_contract(units,candidate)
    if proof['mode']!=DIRECT and direct_witness(units):
        raise ProgramError('核算粒度选择与本次实际独立人员计奖原文冲突',owner='scope_mapping',kind='coverage')
    if implicit_empty:
        # The same complete draft goes to the reviewer and its receipt.
        # Frozen contracts and explicit null/malformed evidence stay strict.
        decision['evidence']={}


def apply_primary_contract(units,decision):
    """Annotate only source-backed roles. Legacy frozen proofs are unchanged."""
    proof=validate_primary_contract(units,decision)
    if proof['mode']!=DIRECT:
        # An actual explicit old deterministic witness cannot be silently
        # overridden by a contrary model choice.
        if direct_witness(units):raise ProgramError('本次材料已明确员工为独立计奖对象，新的粒度选择与真实原文冲突',owner='scope_mapping',kind='coverage')
        return None
    final=proof['final_payable'][0]['quote'];lhs=_text(final).split('=',1)[0] if '=' in _text(final) else ''
    for uid,u in units.items():
        u['primary_grain']=DIRECT;u.pop('direct_handoff_quote',None)
        u['primary_grain_include_all']=bool(proof['include_all'])
        u['primary_grain_final_subject']=lhs
        u['primary_grain_roles']={role:[p['quote'] for p in proof[role] if p['unit']==uid] for role in PRIMARY_ROLES}
        if len(u['primary_grain_roles']['handoff'])==1:u['direct_handoff_quote']=u['primary_grain_roles']['handoff'][0]
    return proof


def _role_matches(source,quote,role):
    q=_text(quote).rstrip('。.;；')
    return any(_text(x).rstrip('。.;；') in q for x in source.get('primary_grain_roles',{}).get(role,[]))


def _primary_population_declaration(quote):
    """An evidence citation alone does not make an aggregation a population rule."""
    q=_text(quote)
    return bool(re.search(r'主集合|主对象|核算对象|计奖对象|primary(?:object|recipient)',q,re.I) or
                re.search(r'(?:逐名|逐人|逐位|每名|每位|每个|各自).{0,24}(?:独立|单独|分别).{0,12}(?:计奖|核算|计算)|(?:each|per).{0,30}(?:independent|separate|individual)',q,re.I))


def direct_terminal_rounding_scope(subject,quote):
    """A precise, exclusive rounding policy on the already named payout.

    This is a constraint on the real graph, never a second payout, per-row
    copy of a batch total, or a mandate to round intermediate values.
    Phrases containing further conditions remain ordinary obligations.
    """
    if not subject:return None
    q=_text(quote).rstrip('。.;；')
    pattern=(r'(?:仅|只)'+re.escape(subject)+
             r'(?:在|按)(?:员工|人员|个人)(?:粒度|维度)?(?:四舍五入|舍入)(?:保留)?(?:到|至)?(?:小数点后)?'
             r'([0-8零一二两三四五六七八])位小数[,，]'
             r'(?:前述|此前|其余|其他)(?:原值|计算原值|计算步骤|中间结果)(?:保留(?:全精度|完整精度|原值)|不舍入|保持原值)')
    if match:=re.fullmatch(pattern,q):
        digits=dict(zip('零一二三四五六七八',range(9)))|{'两':2}
        return int(match[1]) if match[1].isdigit() else digits[match[1]]
    return None


def direct_funding_binding_rules(proof,rules):
    """Actual total/closure declarations are enforced by the funding gate.

    They are not per-employee computation metrics to multiply by the number
    of employees. The full quote remains in the independently reviewed
    funding contract; the engine owns actual totals, deduction and rounding
    balances. Other business obligations still compile as actual metrics.
    """
    if not proof or not proof.get('contract_version'):return set()
    final=proof['final_payable'][0]['quote'];subject=_text(final).split('=',1)[0] if '=' in _text(final) else ''
    no_pool={_text(p['quote']).rstrip('。.;；') for p in proof['no_pool']}
    result=set()
    for rid,r in rules.items():
        if r.get('formula'):continue
        q=_text(r['quote']).rstrip('。.;；')
        if q in no_pool or direct_terminal_rounding_scope(subject,q) is not None or subject and subject in q and re.search(r'合计|汇总|总额关系|闭合|对账|舍入差额|roundingdifference|reconcil|total',q,re.I) and not re.search(r'另扣|额外扣|另加|补发|例外|上限|保底|乘以|除以|另算|再乘|追加',q):result.add(rid)
    return result


def validate_direct_stage_metrics(proof,metrics,phase):
    """Do not let an upstream metric re-declare the actual final payout.

    A different named intermediate such as a pre-rounding original value
    remains valid. The real terminal subject comes from the source span,
    not from a fixed employee/commission metric ID.
    """
    if phase=='hold_policy' or not proof or not proof.get('contract_version'):return
    final=proof['final_payable'][0]['quote'];raw=_text(final)
    if '=' not in raw:return
    subject=raw.split('=',1)[0]
    for mid,m in metrics.items():
        if m.get('type') in ('text','bool','date','month') or not re.match(re.escape(subject)+r'(?:$|[:(\[【])',_text(m.get('label',''))):continue
        raise ProgramError(f'原文终点「{subject}」已属于实际最终资金计算；上游组不能再次声明这一金额。请先完成真实未舍入余额，终点在后续责任节点编译一次。',owner=phase,kind='coverage',metric=mid,rules=m.get('rules',[]),details={'failure_code':'premature_final_metric','actual_final_source':proof['final_payable'],'current_metric':m.get('label'),'required_phase':'hold_policy'})


def _sentences(raw):
    return [x.strip() for x in re.split(r'(?<=[。！？])|[；;\n]',str(raw)) if x.strip()]


def _independent(quote):
    return bool(re.search(r'(?:每名|每位|每个|各名|各个)(?:员工|人员|个人).{0,16}(?:独立|分别)(?:计奖|计算|核算)|(?:最终|唯一|实际)计奖对象(?:是|为)(?:个人|员工|人员)|each\s+(?:employee|recipient|person).{0,25}(?:independently|separately)',quote,re.I))


def _no_pool(quote):
    return bool(re.search(r'没有.{0,20}(?:奖金池|员工间重分|跨员工分配)|不(?:设|设置|计算|进行|使用|采用|跨).{0,18}(?:奖金池|员工间重分|跨员工分配|员工间分配|角色分配)|不(?:跨员工|跨人员|在员工之间)分配|no\s+(?:shared\s+)?(?:bonus|commission|award)\s+pool|no\s+redistribution\s+between',quote,re.I))


def direct_handoff(quote):
    return bool(re.search(r'(?:最终|个人|员工|每人)?应得(?:即|就是|等同于)(?:本次|本期|最终)?(?:税前)?(?:应发|实发|发放)|(?:最终|每人|个人|员工)应发金额.{0,20}(?:直接|全额)(?:发放|归属)|final\s+entitlement\s+(?:is|equals)\s+(?:the\s+)?(?:payment|payout)',quote,re.I))


def direct_witness(units):
    independent=[];no_pool=[];handoff=[];all_people=[]
    for uid,u in units.items():
        if u.get('superseded_entirely') or u.get('structural_header') or u.get('table'):continue
        for quote in _sentences(u.get('active_text',u['text'])):
            if re.match(r'^(?:举例|例如|示例|假设|for example|example)',quote,re.I):continue
            proof={'unit':uid,'file':u['file'],'where':u['where'],'quote':quote}
            if _independent(quote):independent.append(proof)
            if _no_pool(quote):no_pool.append(proof)
            if direct_handoff(quote):handoff.append(proof)
            if re.search(r'(?:全部|所有|全体|全员).{0,12}(?:员工|人员).{0,30}(?:保留|输出)|(?:保留|输出)(?:全部|所有|全体|全员).{0,12}(?:员工|人员)|(?:零|0)(?:应发|奖金|金额).{0,18}(?:员工|人员).{0,12}(?:保留|输出)|all\s+employees.{0,50}(?:retain|include|output)',quote,re.I):all_people.append(proof)
    if not independent or not no_pool or not handoff:return None
    return {'mode':DIRECT,'independent':independent,'no_pool':no_pool,'handoff':handoff,'include_all':all_people}


def annotate_direct_primary(units):
    proof=direct_witness(units)
    if not proof:return None
    handoff={x['unit']:x['quote'] for x in proof['handoff']}
    for uid,u in units.items():
        u['primary_grain']=DIRECT
        if uid in handoff:u['direct_handoff_quote']=handoff[uid]
    return proof


def _final_money(quote):
    return bool(re.search(r'(?:最终|个人|员工|每人|每名员工|有资格者)(?:税前)?(?:应发|实发|应得|发放)(?:金额|奖金|额)?|最终(?:计奖|奖金|提成)(?:金额|额)?|final\s+(?:payout|payment|bonus|commission)',quote,re.I))


def direct_phase(clause,source,phase,level,operation,formula):
    if source.get('primary_grain')!=DIRECT:return phase,level,operation
    if source.get('authority') or clause.get('kind')=='output' or phase=='export':return phase,level,operation
    quote=clause['quote']
    typed='primary_grain_roles' in source
    if not formula and (_role_matches(source,quote,'handoff') if typed else direct_handoff(quote)):return 'roster','person','assignment'
    if not formula and (_role_matches(source,quote,'independent') and _primary_population_declaration(quote) if typed else _independent(quote)):return 'scope_mapping','source','population'
    if not formula and (_role_matches(source,quote,'no_pool') if typed else _no_pool(quote)):return 'hold_policy','primary','funding'
    if typed and source.get('primary_grain_include_all') and level=='source' and operation=='population' and re.search(r'资格|资质|eligible|eligibility|qualif',quote,re.I):
        # Eligibility changes payment, not the set of named employees to
        # retain (the actual independently reviewed policy says all).
        return 'project_policy','primary','calculation'
    # In a proven direct-recipient population, eligibility, row-level
    # factors and their aggregations are prerequisites of one primary
    # calculation graph. A fixed "project then coefficient" split creates
    # impossible forward references (e.g. eligibility after valid-count).
    # Keep physical bindings separate and the actual final payable formula
    # at funding, but compile all intermediate calculations in dependency
    # order within the same primary graph.
    child_record=bool(re.search(r'工单|订单|交易|质检|明细|记录|事件|任务|单据',quote)
                      and re.search(r'计入|不计|不累计|计件|(?:参与|纳入|排除)计奖|有效.{0,12}筛选|按.{0,18}日期归期|复核.{0,12}参与',quote)
                      and not re.search(r'表头|主键|外键|唯一键|字段名|物理列',quote))
    if not formula and child_record and (level=='source' or phase in ('scope_mapping','reference_mapping')) and operation in ('population','binding','validation'):
        return 'project_policy','primary','calculation' if typed and re.search(r'合计|汇总|求和|sum|aggregate',quote,re.I) else 'validation'
    if (_role_matches(source,quote,'final_payable') if typed else formula and _final_money(quote.split('=',1)[0].split('＝',1)[0])):return 'hold_policy','primary','funding'
    if typed and not formula and (subject:=source.get('primary_grain_final_subject')) and subject in _text(quote) and re.search(r'合计|汇总|总额关系|闭合|对账|舍入差额|四舍五入|保留(?:到|至)分|roundingdifference|reconcil',quote,re.I) and not re.search(r'另扣|额外扣|另加|补发|例外|仅展示|只显示',quote):
        return 'hold_policy','primary','validation' if operation=='validation' else 'funding'
    # Terminal-only cap/zero/rounding and whole-result reconciliation need the
    # actual final payout. They must not be compiled into a preceding named
    # intermediate or force that intermediate to equal the rounded payout.
    text=re.sub(r'\s+','',quote)
    terminal_policy=not formula and level in ('primary','person') and (
        re.search(r'上限.{0,12}作用于.{0,35}最终(?:金额|应发|实发|奖金|提成)',text)
        or re.search(r'归零.{0,12}封顶.{0,30}(?:最后|再).{0,16}(?:保留|舍入|四舍五入)',text)
        or re.search(r'只在.{0,42}最终(?:应发|实发|金额|奖金).{0,20}(?:保留|舍入).{0,35}其余',text)
        or operation=='validation' and re.search(r'逐人核对.{0,22}最终(?:金额|应发|实发)|仅凭.{0,16}(?:整批|整体|总额|合计).{0,20}(?:判定|通过)',text))
    if terminal_policy:return 'hold_policy','primary','validation' if operation=='validation' else 'funding'
    if phase=='roster' or level=='person':
        if operation=='population':return 'scope_mapping','source','population'
        if operation=='binding':return 'reference_mapping','source','binding'
        return 'project_policy','primary','calculation' if operation in ('assignment','funding') else operation
    if phase in ('project_policy','coefficient_policy','hold_policy') and level=='primary':
        return 'project_policy','primary','calculation' if operation in ('assignment','funding') else operation
    return phase,level,operation


def direct_scope_check(proof,program,basis):
    if not proof:return
    identities=[k for k in program.keys if program.sales.fields[k].get('kind')=='id']
    if len(identities)!=1:raise ProgramError('实际规则明确每名人员独立计奖，主集合需要一个真实人员唯一编号（可以另带实际月份键）。不能用姓名、项目编号或金额作为人员身份。',owner='scope_mapping',kind='coverage',details={'failure_code':'direct_primary_identity','actual_keys':program.keys,'id_fields':identities,'source_proof':proof['independent']})
    expected=program.sales.rows
    if proof.get('contract_version'):
        months=[k for k in program.keys if program.sales.fields[k].get('kind')=='month']
        if len(months)==1:expected=tuple(r for r in expected if program.period.contains(r.values[months[0]]) is True)
    if proof.get('include_all') and (len(expected)!=len(program._population_rows) or len(program._population_rows)!=len(basis['projects'])):
        raise ProgramError('实际制度要求保留全部本期人员（含零金额）；当前主集合存在被过滤或合并的人员，需将资格条件用于计奖金额而不是删除人员。',owner='scope_mapping',kind='coverage',details={'failure_code':'direct_primary_population','source_rows':len(expected),'population_rows':len(program._population_rows),'calculated_people':len(basis['projects']),'source_proof':proof['include_all']})


def direct_primary_recipient_contract(catalog,saved,basis,obligations,datasets):
    """Construct only the already-proved identity handoff, not another award.

    A reviewed person-primary contract, exact one-person key, and unique
    physical name/ID columns suffice for a one-to-one 100% handoff. A
    separate roster obligation, ambiguous name, or different data grain
    retains the ordinary reviewed roster-binding path.
    """
    from bonus_agent.adaptive_sources import physical_field_columns
    from openpyxl.utils import column_index_from_string
    primary=basis.get('primary_grain_proof') or {}
    if primary.get('mode')!=DIRECT or not primary.get('contract_version') or not primary.get('no_pool') or not primary.get('final_payable'):return None
    rules={rid:r for rid,r in obligations.items() if r.get('phase')=='roster'}
    def exact_quote(q):return _text(q).strip('。.;；')
    handoff={(e['unit'],exact_quote(e['quote'])) for e in primary.get('handoff',[])}
    if not rules or any(r.get('formula') or r.get('operation')!='assignment' or (r['unit'],exact_quote(r['quote'])) not in handoff for r in rules.values()):return None
    pop=saved.get('parts',{}).get('scope_mapping',{}).get('population',{});did=pop.get('dataset');ds=datasets.get(did,{})
    keys=pop.get('keys',[]);fields=ds.get('fields',{});grain=ds.get('grain',{})
    ids=[k for k in keys if fields.get(k,{}).get('kind')=='id']
    if keys!=basis.get('key_fields') or len(ids)!=1 or grain.get('kind')!='unique' or set(grain.get('keys',[]))!=set(keys) or not ds.get('sources'):return None
    identity=ids[0];candidates={}
    def physical(source,field):
        cols=physical_field_columns(source,field)
        if field not in source.get('columns',{}) or len(cols)!=1:return None
        try:
            col=cols[0];index=column_index_from_string(col) if isinstance(col,str) else col
            sheet=catalog.sheet(source);heading=sheet.header_label(source,index,verify=True)
            return {'file':sheet.file,'sheet':sheet.id,'header_row':source['header_row'],'column':col,'header':str(heading)}
        except (ProgramError,KeyError,ValueError,TypeError,IndexError):return None
    for field,f in fields.items():
        if field in keys or f.get('kind') not in ('text','id'):continue
        sources=[]
        for src in ds['sources']:
            name=physical(src,field);idcol=physical(src,identity)
            if not name or not idcol or name['column']==idcol['column']:break
            heading=re.sub(r'[\s_-]+','',unicodedata.normalize('NFKC',name['header'])).casefold()
            if not re.fullmatch(r'(?:(?:员工|人员|职员|职工|个人|收款人|参与者|受益人|工人)?姓名|(?:员工|人员|职员|职工|个人)名称|name|fullname|employeename|staffname|personname|recipientname|workername)',heading):break
            sources.append({'name':name,'identity':idcol})
        if len(sources)==len(ds['sources']):candidates[field]=sources
    if len(candidates)!=1:return None
    name,sources=next(iter(candidates.items()));rids=sorted(rules)
    roster={'roles':{'source_primary_recipient':{'label':'员工本人（最终应得直接归属）','rate':1,'rules':rids,
                'recipients':{'kind':'columns','dataset':did,'match':{k:{'key':k} for k in keys},'pairs':[{'name':name,'id':identity}],
                    'missing_share':'single','default_share':1,'missing':'error','duplicates':'error','rules':rids}}},
            'rounding':{'when':'none','digits':basis['funding']['summary_digits'],'rules':[]},
            'rules':rids,'parameters':{},'schedules':{},'formula_bindings':{},'distribution_kind':'direct','person_program_required':False}
    proof={'kind':'verified_primary_identity_handoff','dataset':did,'primary_keys':keys,'identity_field':identity,'name_field':name,
        'actual_sources':sources,'handoff_rules':{rid:rules[rid]['quote'] for rid in rids},'no_pool':primary['no_pool']}
    return {'roster':roster,'proof':proof}


def direct_funding_check(proof,program,obligations,formula_bindings):
    if not proof:return {}
    from bonus_agent.recovery import fingerprint
    f=program.funding
    # A direct recipient has no second cross-person allocation. It can still
    # have a real prepayment, tax or other expressly authorized deduction and
    # a separate rounding result. The common engine verifies their exact
    # funding balance and actual rounding relationship.
    typed=bool(proof.get('contract_version'))
    if not typed and (f['destinations'] or len({fingerprint(program.resolve_metric_alias({'ref':f[k]})) for k in ('total','payable','alloc')})!=1):
        raise ProgramError('实际制度明确个人独立计奖、无共享奖金池；已算的个人最终应发就是总额的唯一来源。不能再次分配、另造暂扣或重复应用中间扣款。',owner='hold_policy',kind='coverage',details={'failure_code':'direct_primary_funding','actual_funding':f,'source_proof':proof['no_pool']})
    rounding_proofs={}
    if typed:
        terminal_rules={rid for rid,r in obligations.items() if any(r['unit']==e['unit'] and _text(e['quote']).rstrip('。.;；') in _text(r['quote']) for e in proof['final_payable'])}
        terminal={b['target'] for rid,b in formula_bindings.items() if rid in terminal_rules and b.get('target') in program.metrics}
        # If the reviewed final payout is a natural-language policy, it must
        # still be the actual metric; a literal formula must use its binding.
        if not terminal:terminal={mid for mid,m in program.metrics.items() if any(rid in terminal_rules and not obligations[rid].get('formula') for rid in m.get('rules',[]))}
        if not terminal:raise ProgramError('人员最终应发原文未落实到实际金额指标，不能确认总额',owner='hold_policy',kind='coverage',rules=sorted(terminal_rules),details={'failure_code':'direct_primary_funding','actual_final_source':proof['final_payable']})
    else:terminal={b['target'] for rid,b in formula_bindings.items() if rid in obligations and obligations[rid].get('formula') and _final_money(obligations[rid]['quote']) and b.get('target') in program.metrics}
    if terminal and not any(program.resolve_metric_alias({'ref':target})==program.resolve_metric_alias({'ref':f['alloc']}) for target in terminal):
        raise ProgramError('最终分配金额没有引用原文实际个人最终应发公式，不能使用中间奖金、扣减前金额或岗位上限代替。',owner='hold_policy',kind='coverage',metric=f['alloc'],details={'failure_code':'direct_primary_funding','actual_final_metrics':sorted(terminal)})
    if typed:
        # Explicitly named funding sums are not interchangeable with an
        # already-rounded net amount. Resolve those actual subjects through
        # reviewed literal bindings or source-linked named metrics.
        roles={'total':r'核算总额|计奖总额|计提总额|奖励总额|奖金总额','deduction':r'扣抵金额|实际扣抵|扣款总额|扣减总额|暂扣金额','alloc':r'实际发放|实发总额|实际支付|发放总额'}
        def describes(mid,subject):
            expected=program.resolve_metric_alias({'ref':mid});s=_text(subject)
            for rid,b in formula_bindings.items():
                target=b.get('target');r=obligations.get(rid,{})
                if r.get('formula'):
                    for name,value in b.get('symbols',{}).items():
                        if _text(name)==s and isinstance(value,dict) and set(value)=={'ref'} and value['ref'] in program.metrics and program.resolve_metric_alias(value)==expected:return True
                if target not in program.metrics or program.resolve_metric_alias({'ref':target})!=expected:continue
                if re.search(re.escape(s)+r'\s*[=＝|]',_text(r.get('quote',''))):return True
            for target,m in program.metrics.items():
                if program.resolve_metric_alias({'ref':target})!=expected:continue
                if _text(m['label']).startswith(s) and any(s in _text(obligations.get(r,{}).get('quote','')) for r in m.get('rules',[])):return True
            return False
        final=_text(proof['final_payable'][0]['quote'])
        terminal_subject=final.split('=',1)[0] if '=' in final else ''
        def verify_rounding_scope(rid,digits):
            from bonus_agent.adaptive_rounding_contract import _round_nodes,_digits,_live_metrics
            root=f['alloc']
            while isinstance(program.metrics[root]['expr'],dict) and set(program.metrics[root]['expr'])=={'ref'}:
                root=program.metrics[root]['expr']['ref']
            actual=program.metrics[root]['expr']
            financial=_live_metrics(program,[f[k] for k in ('total','payable','alloc')]+list(f['destinations']))
            extras=[(mid,path) for mid in sorted(financial) for path,_ in _round_nodes(program.metrics[mid]['expr']) if (mid,path)!=(root,[])]
            if not isinstance(actual,dict) or actual.get('op')!='round' or _digits(program,actual['args'][1])!=digits or extras:
                raise ProgramError(f'原文明确定义只有「{terminal_subject}」在员工粒度舍入{digits}位，其余原值保留完整精度；当前资金图没有落实该唯一末端舍入或提前舍入了上游金额。',owner=program.metrics[extras[0][0]].get('owner','hold_policy') if extras else 'hold_policy',kind='coverage',metric=extras[0][0] if extras else root,rules=[rid],details={'failure_code':'direct_terminal_rounding','actual_source':obligations[rid]['quote'],'actual_final_expression':actual,'other_rounding_paths':extras,'required_digits':digits})
            return {'kind':'exclusive_terminal_rounding','metric':root,'digits':digits,'actual_expression':actual,'extra_financial_rounding_nodes':0,'path':['metrics',root,'expr']}
        # The model may preserve a formula and its exclusive precision
        # sentence in one literal source clause. Check that same graph even
        # then; do not replace the formula's existing frozen coverage path.
        for rid in terminal_rules:
            if not obligations[rid].get('formula'):continue
            for piece in _sentences(obligations[rid]['quote']):
                if (digits:=direct_terminal_rounding_scope(terminal_subject,piece)) is not None:
                    verify_rounding_scope(rid,digits)
        for rid in direct_funding_binding_rules(proof,obligations):
            q=_text(obligations[rid]['quote'])
            if (digits:=direct_terminal_rounding_scope(terminal_subject,q)) is not None:
                rounding_proofs[rid]=verify_rounding_scope(rid,digits)
            for role,label_pattern in roles.items():
                for match in re.finditer(r'(?:'+label_pattern+r')(?:为|等于|=)([^,，。；;=]{1,30}?)(?:合计|总和|汇总)',q):
                    subject=match[1];candidates=list(f['destinations']) if role=='deduction' else [f[role]]
                    if not any(describes(mid,subject) for mid in candidates):
                        raise ProgramError(f'原文明确本次资金汇总应使用「{subject}」的逐人实际金额，但当前资金映射没有对应实际指标。',owner='hold_policy',kind='coverage',rules=[rid],details={'failure_code':'direct_primary_funding','actual_quote':obligations[rid]['quote'],'required_subject':subject,'funding_role':role,'actual_funding':f})
    return rounding_proofs


def direct_settlement_check(proof,program,basis,settlement,roster):
    if not proof:return
    keys=[k for k in program.keys if program.sales.fields[k].get('kind')=='id']
    if len(keys)!=1 or roster.get('person_plan') or roster.get('distribution_kind')!='direct':
        raise ProgramError('本规则是每名员工独立计奖，归属阶段必须直接关联该名员工，不能再执行一套人员计算或角色权重分配。',owner='roster',kind='coverage',details={'failure_code':'direct_primary_identity'})
    key_field=keys[0];seen=set()
    for row in settlement['rows']:
        key=row['project'];actual=str(basis['projects'][key]['key_values'][key_field]);pid=str(row['person_id'])
        if key in seen or pid!=actual or row['destination']!='person' or row['share']!=1 or row['role_rate']!=1:
            raise ProgramError(f'实际员工 {actual} 的直接归属与人员名单不一致（当前 {pid}）；不可把一个人的金额给另一个人。',owner='roster',kind='balance',key=key,details={'failure_code':'direct_primary_identity','actual_id':actual,'recipient_id':pid})
        seen.add(key)
    if seen!=set(basis['projects']):raise ProgramError('直接个人计奖的归属未覆盖实际全部人员（包括零金额人员）',owner='roster',kind='coverage')
