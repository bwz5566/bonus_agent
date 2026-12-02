"""Source-proven direct recipient as the primary calculation grain.

An employee mentioned in a policy is not sufficient evidence of this mode.
Require actual independent-per-recipient calculation and absence of a shared
allocation pool. The primary object can then be a person, rather than a
project whose amount is subsequently split. No names, rates or template fields
are prescribed by this adapter.
"""
from __future__ import annotations

import re

from bonus_core.engine.adaptive import ProgramError


DIRECT='direct_recipient_primary'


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
    if direct_handoff(quote) and not formula:return 'roster','person','assignment'
    if not formula and _independent(quote):return 'scope_mapping','source','population'
    if not formula and _no_pool(quote):return 'hold_policy','primary','funding'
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
        return 'project_policy','primary','validation'
    if formula and _final_money(quote.split('=',1)[0].split('＝',1)[0]):return 'hold_policy','primary','funding'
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
    if proof.get('include_all') and (len(program.sales.rows)!=len(program._population_rows) or len(program._population_rows)!=len(basis['projects'])):
        raise ProgramError('实际制度要求保留全部人员（含零金额）；当前主集合存在被过滤或合并的人员，需将资格条件用于计奖金额而不是删除人员。',owner='scope_mapping',kind='coverage',details={'failure_code':'direct_primary_population','source_rows':len(program.sales.rows),'population_rows':len(program._population_rows),'calculated_people':len(basis['projects']),'source_proof':proof['include_all']})


def direct_funding_check(proof,program,obligations,formula_bindings):
    if not proof:return
    from bonus_agent.recovery import fingerprint
    f=program.funding
    if f['destinations'] or len({fingerprint(program.resolve_metric_alias({'ref':f[k]})) for k in ('total','payable','alloc')})!=1:
        raise ProgramError('实际制度明确个人独立计奖、无共享奖金池；已算的个人最终应发就是总额的唯一来源。不能再次分配、另造暂扣或重复应用中间扣款。',owner='hold_policy',kind='coverage',details={'failure_code':'direct_primary_funding','actual_funding':f,'source_proof':proof['no_pool']})
    terminal={b['target'] for rid,b in formula_bindings.items() if rid in obligations and obligations[rid].get('formula') and _final_money(obligations[rid]['quote']) and b.get('target') in program.metrics}
    if terminal and not any(program.resolve_metric_alias({'ref':target})==program.resolve_metric_alias({'ref':f['alloc']}) for target in terminal):
        raise ProgramError('最终分配金额没有引用原文实际个人最终应发公式，不能使用中间奖金、扣减前金额或岗位上限代替。',owner='hold_policy',kind='coverage',metric=f['alloc'],details={'failure_code':'direct_primary_funding','actual_final_metrics':sorted(terminal)})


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
