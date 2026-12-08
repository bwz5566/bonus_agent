"""Current, registered closed-list authority without guessing payment states."""
from collections import Counter
from copy import deepcopy
import re

from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


VERSION='actual_registered_debt_list_v1'


def _registered_policy(raw):
    """An actual registered decision explicitly uses the debt list itself.

    It must also contain the real finance quotation. An unregistered claim,
    a status-only policy, or a genuine exception is not closed-list proof.
    """
    q=normalized(raw)
    if re.search(r'例外|豁免|除外|不冻结|不暂扣|另行冻结|仅在状态',q):return None
    use=r'按(?:本批|本期|实际|现有)?(?:欠款|未回款|未付款|未支付)(?:项目)?(?:清单|名单)(?:标记)?冻结'
    if not re.search(r'(?:^|[。；;])[-*]?(?:欠款|未回款|未付款|未支付)?'+use+r'(?=[,。；;]|$)',q):return None
    answer=re.search(r'财务(?:原)?(?:答复|确认)\s*[:：]\s*[“"]([^”"]{1,140})[”"]',str(raw))
    if not answer or not re.match(use+r'(?:[,。]|$)',normalized(answer[1])):return None
    included=[m[1] for m in re.finditer(r'(?:包括|包含|含)标注[“"]([^”"]{1,60})[”"]的记录',q)]
    return {'actual_finance_quote':answer[1],'explicit_included_statuses':included,'actual_policy':raw}


def _actual_rule_block(catalog,rule):
    source=rule.get('source',{});q=normalized(rule.get('quote','')).rstrip('。.;；')
    if not q:return None
    hits=[b['text'] for b in catalog.blocks.values() if b.get('file')==source.get('file') and b.get('where')==source.get('where')
          and q in normalized(b.get('text',''))]
    return hits[0] if len(set(hits))==1 else None


def registered_list_membership_contract(catalog,scope,datasets,obligations,program,*,target_key=None):
    """Prove membership from real registration, complete keys and list rows.

    Every present row of the current months has to have the printed unpaid
    status or an explicitly included status. An absent object is not a row
    with an unknown status. Check actual rules for conflicting exceptions;
    never create a new status mapping or a new finance decision.
    """
    registrations=getattr(catalog,'registered_confirmation_proofs',{}) or {}
    if not registrations or not program.period:return None
    from bonus_agent.registered_confirmations import restore_registrations
    parents={r.get('period') for r in registrations.values()}
    if len(parents)!=1 or any(r.get('verified_period')!=program.period.label for r in registrations.values()):return None
    try:registered=restore_registrations(catalog,{'registered_confirmation_proofs':registrations,'partition_parent_period':next(iter(parents))},program.period.label)
    except ProgramError:return None
    authorities={};policies={}
    for rid,r in obligations.items():
        file=r.get('source',{}).get('file')
        if file not in registered:continue
        q=normalized(r.get('quote',''))
        if not re.search(r'按.{0,18}(?:欠款|未回款|未付款|未支付)(?:项目)?(?:清单|名单).{0,12}冻结',q):continue
        raw=_actual_rule_block(catalog,r)
        if raw and (policy:=_registered_policy(raw)):
            authorities[rid]=r['quote'];policies[rid]={'source':deepcopy(r['source']),'registration_digest':fingerprint(registered[file]),**policy}
    if not authorities:return None
    for rid,r in obligations.items():
        q=normalized(r.get('quote',''))
        if rid in authorities or not re.search(r'欠款|未回款|未付款|尾款|未支付|清单',q):continue
        if re.search(r'不冻结|不暂扣|照常发放|豁免|例外|除外|另行冻结',q) and not re.search(r'未列.{0,12}不冻结|不在.{0,12}清单',q):return None
    from bonus_agent.adaptive_compiler import _complete_object_match,_physical_field_names
    from openpyxl.utils import column_index_from_string
    pop=scope['population'];primary=scope['datasets'][pop['dataset']];keys=pop['keys']
    month_indexes=[i for i,k in enumerate(keys) if primary['fields'][k]['kind']=='month']
    if len(month_indexes)!=1:return None
    mi=month_indexes[0];groups=program.prepare_population()[0]
    if not groups:return None
    current_months={k[mi] for k in groups};choices=[]
    for name,data in datasets.items():
        if name==pop['dataset'] or not (match:=_complete_object_match(catalog,scope,data)):continue
        physical=[catalog.sheet(src) for src in data['sources']];printed={};conditions=set()
        for rid,r in obligations.items():
            q=normalized(r.get('quote','')).rstrip('。.;；')
            m=re.fullmatch(r'(?:项目|订单|合同|主对象)(?:存在|有)(未回款|未付款|未支付),(?:整个|整笔|全部)(?:项目|订单|合同|主对象)冻结(?:奖金|提成|奖励)(?:发放|支付)?',q)
            if not m:continue
            source=r.get('source',{})
            for sheet in physical:
                loc=re.fullmatch(re.escape(sheet.name)+r'!([A-Z]+)(\d+)',str(source.get('where','')),re.I)
                if source.get('file')!=sheet.file or not loc:continue
                actual=sheet.literal(int(loc[2]),column_index_from_string(loc[1]),display=True)
                if normalized(actual).rstrip('。.;；')!=q:continue
                printed[rid]=r['quote'];conditions.add(m[1])
        if len(conditions)!=1:continue
        unpaid=next(iter(conditions));heads=_physical_field_names(catalog,data)
        status_names={unpaid,'欠款状态','回款状态','付款状态','支付状态',unpaid+'状态','未回款标记','未付款标记'}
        status=[f for f,v in data['fields'].items() if f not in match and v.get('kind')=='text' and heads[f]&status_names]
        if len(status)!=1 or name not in program.inputs.datasets:continue
        field=status[0];inverse={v['key']:k for k,v in match.items()}
        allowed={unpaid,*[x for policy in policies.values() for x in policy['explicit_included_statuses']]}
        members=set();counts=Counter();unknown=[];examples=[];current_rows=0
        for row in program.inputs.datasets[name].rows:
            key=tuple(row.values[inverse[k]] for k in keys)
            if key[mi] not in current_months:continue
            current_rows+=1;actual=row.values[field];value=normalized(actual) if actual is not None else ''
            if value not in allowed:
                unknown.append({'key':list(key),'status':actual});continue
            members.add(key);counts[value]+=1
            if len(examples)<6:examples.append({'key':list(key),'status':actual})
        if unknown or len(members)!=current_rows:continue
        selected=set(groups)&members
        proof={'version':VERSION,'dataset':name,'complete_physical_match':match,'authority_rules':authorities,'actual_registered_policies':policies,
            'worksheet_rules':printed,'physical_sources':[{'file':x.file,'sheet':x.name} for x in physical],
            'physical_status_field':field,'actual_allowed_statuses':sorted(allowed),'actual_current_list_status_counts':dict(counts),
            'actual_list_rows':current_rows,'actual_objects':len(groups),'matched_objects':len(selected),'nonmember_objects':len(groups)-len(selected),
            'unmatched_list_objects':len(members-set(groups)),'member_key_digest':fingerprint(sorted(members,key=str)),
            'actual_member_examples':examples,'authority_proved':True,'meaning':'实际已登记财务口径明确按本期欠款清单冻结；原表逐行状态均为原文已覆盖的欠款状态。按完整项目键名单成员判断，未匹配项目不是清单中的未知状态，不新增项目或支付规则。'}
        if target_key is not None:
            proof['actual_target']={'key':list(target_key),'in_actual_population':target_key in groups,'matching_list_rows':int(target_key in members),
                                    'matched_list_status':next((e['status'] for e in examples if tuple(e['key'])==target_key),None)}
            if target_key in members:
                proof['actual_target']['matched_list_status']=next(row.values[field] for row in program.inputs.datasets[name].rows if tuple(row.values[inverse[k]] for k in keys)==target_key)
        choices.append(proof)
    return choices[0] if len(choices)==1 else None


def verified_registered_debt_question(catalog,previous,question):
    """Withdraw only a disproved current-object question, not a new answer."""
    q=normalized(question.get('text',''))
    if (question.get('related') not in ('coefficient_policy','hold_policy') or not re.search(r'欠款|未回款|未付款',q) or '状态' not in q
            or not re.search(r'冻结|不发',q) or not re.search(r'取值|状态(?:值)?不明确|不是.{0,40}状态|状态.{0,10}(?:未知|超出)',q)):return None
    from bonus_agent.adaptive_audit import deep_receipt
    from bonus_agent.adaptive_compiler import _compile_prefix,_empty_fragment
    from bonus_agent.case import fingerprint as file_fingerprints
    try:
        if file_fingerprints(catalog.paths)!=previous.get('files'):return None
        specs=previous['specs'];receipts=previous['receipts'];scope=specs['scope_mapping'];reference=specs['reference_mapping']
        if any(not deep_receipt(receipts[k]) or receipts[k].get('output')!=fingerprint(specs[k]) for k in ('scope_mapping','reference_mapping')):return None
        rules=previous['adaptive_rule_obligation_index']
        cited=[x.get('quote','') for x in question.get('evidence',[]) if x.get('ok') and x.get('kind')=='original_quote']
        matching=[r for r in rules.values() if re.search(r'欠款|未回款|未付款',r['quote']) and re.search(r'冻结|不发',r['quote'])
                  and any(normalized(x).rstrip('。') in normalized(r['quote']).rstrip('。') or normalized(r['quote']).rstrip('。') in normalized(x).rstrip('。') for x in cited if x) and _actual_rule_block(catalog,r)]
        if not matching:return None
        datasets={**scope['datasets'],**reference['datasets']}
        program=_compile_prefix(catalog,datasets,scope['population'],_empty_fragment(),previous['period'],calculate=False,allow_unbound=True)
        groups=program.prepare_population()[0];targets=[key for key in groups if len(key)>1 and normalized('/'.join(map(str,key))) in q]
        if len(targets)!=1:return None
        proof=registered_list_membership_contract(catalog,scope,datasets,rules,program,target_key=targets[0])
        if not proof:return None
        proof['actual_question_source_rules']=[{'quote':r['quote'],'source':r['source']} for r in matching]
        return proof
    except (ProgramError,KeyError,TypeError,ValueError,OSError):return None
