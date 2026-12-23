"""Reasoned semantic audit policy and source-bound repair plans.

Exact arithmetic, physical evidence and schema checks remain program facts.
They are not independent judgments about the meaning of the business rules.
Review advice never authorizes new money, source values or a rule change.
"""
from __future__ import annotations

from copy import deepcopy
import json

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


VERSION='reasoned_semantic_audit_v1'


def audit_instructions(node,*,candidate=False,observation=False):
    text=('【独立深度审核要求】先依据实际原件独立推导正确的业务过程、对象、规则适用条件和依赖，再对照当前合同或结果。'
          '不得把关键词、近义表头、相似历史规则、金额恰好相等或程序PASS当作业务正确的证明。'
          '核对真实字段、期间、单位、粒度、边界、缺失、例外及下游资金影响；对有竞争解释或高风险的事项主动用实际证据反证，区分材料问题、规则冲突、模型绑定错误和程序错误。'
          '输出简短可审计的依据和结论，不输出冗长内部推理。')
    if node.startswith('adaptive/source_obligation_audit/'):
        return text+'在各units的reason写明从真实原文得到的作用对象、实际义务或为什么确实只是背景。保持本节点原JSON结构。'
    if observation:
        text+='在assessment写明本片段实际核验依据及结论，不能只写“无差异”。'
    else:
        text+='在reason说明具体核验依据以及为什么成立或不成立，不只写“通过”“匹配”。'
    if candidate or node in ('basis_review','settlement_review') or node.startswith(('adaptive/repair_root/','basis_review/facet/','settlement_review/facet/')):
        text+='发现差异时给出可执行的修改方向和复验方案：附repair_advice对象，包含cause（依据当前证据说明根因）、change（具体改哪个数据绑定/规则/公式或流程、怎样改）、checks（1至4项修改后需核对的实际验收条件）。'
        if observation:text+='在每个实际finding内附该对象；保持真实补丁结构。'
        elif candidate:text+='已明确的实际局部补丁仍需按候选路径提供；不能只返回建议而无实际变更。'
        else:text+='不能直接改金额或授予新口径；先给责任节点及真实路径/反例，后续由程序执行和验证。即使暂不能定位ROOT，也要说明实际缺什么以及怎样取得证据。'
    return text


def review_advice(reply,*,required=False,owner='project_policy',task='review'):
    """Validate the shape of advice, NOT its truth. Real counterexamples and
    executable patch validation remain separate, mandatory gates."""
    value=reply.get('repair_advice') if isinstance(reply,dict) else None
    if value is None and not required:return None
    def text(v,limit):return isinstance(v,str) and 0<len(v.strip())<=limit
    keys={'cause','change','checks'}
    # The advice is explanatory evidence, never an executable patch. Models
    # occasionally add null presentation placeholders or a redundant count
    # of actual checks even when all three required fields are valid. Do
    # not pay for another semantic review solely for those no-op fields.
    # Keep the original response in the audit log; use only the validated
    # canonical fields for planning. Unknown substantive fields or a wrong
    # count are still a protocol error, not silently discarded evidence.
    def harmless_extra(k,v):
        # Only redundant presentation fields in the explanatory note. A
        # nonempty filter or rule list must not change execution by omission.
        if k in ('skip', 'rules') and isinstance(v, list) and not v:
            return True
        return v is None or (k in ('checks_len','checks_count','check_count') and type(v) is int
            and isinstance(value.get('checks'),list) and v==len(value['checks']))
    if (not isinstance(value,dict) or not keys<=set(value) or any(not harmless_extra(k,v) for k,v in value.items() if k not in keys) or not text(value['cause'],500)
            or not text(value['change'],600) or not isinstance(value['checks'],list) or not 1<=len(value['checks'])<=4
            or any(not text(v,300) for v in value['checks'])):
        raise ProgramError('独立深度审核缺少可执行修改建议或具体复验条件：须提供repair_advice中的cause、change、checks',
            owner=owner,kind='contract',details={'review_protocol':True,'task':task,'received_advice':value})
    return {'cause':value['cause'].strip(),'change':value['change'].strip(),'checks':[v.strip() for v in value['checks']]}


def request_evidence(request):
    if (not isinstance(request,dict) or request.get('semantic_review_policy')!=VERSION or request.get('thinking') is not True
            or request.get('reasoning_effort') not in (None,'high')):return None
    return {k:request[k] for k in ('semantic_review_policy','thinking','reasoning_effort','model','request_id','response_id','simulated') if k in request}


def review_evidence(events,task,response,*,candidate=None):
    """Find evidence of the actually returned review, never just a model name."""
    digest=fingerprint(response)
    for e in reversed(events):
        if e.get('node')!=task+'/独立复核' or e.get('status')!='PASS' or fingerprint(e.get('result'))!=digest:continue
        if candidate is not None and e.get('review_base_digest')!=fingerprint(candidate):continue
        request=e.get('request') or {};projection=request.get('actual_review_projection')
        if projection is not None:
            from bonus_agent.adaptive_review_packets import project_program_owned_review
            actual=candidate if candidate is not None else e.get('review_base')
            if not isinstance(projection,dict) or e.get('review_base_digest')!=fingerprint(actual):continue
            try:_,rechecked=project_program_owned_review(actual,projection.get('fields'),owner='project_policy')
            except ProgramError:continue
            if rechecked!=projection:continue
        if proof:=request_evidence(request):
            if projection is not None:proof.update(program_owned_projection_digest=fingerprint(projection),reviewed_full_candidate_digest=projection['full_candidate_digest'])
            return {**proof,'response_digest':digest,'decision':response.get('status','source_obligations')}
    return None


def deep_receipt(receipt):
    e=receipt.get('semantic_review') if isinstance(receipt,dict) else None
    if isinstance(e,dict) and e.get('mode')=='section_review_v1':
        rows=e.get('facets')
        if not isinstance(rows,list) or not rows or e.get('facet_digest')!=fingerprint(rows):
            return False
        if any(not isinstance(r,dict) or not r.get('input_digest') or not r.get('units')
               or not deep_receipt({'status':'PASS','semantic_review':r.get('semantic_review')}) for r in rows):
            return False
        if len({r.get('id') for r in rows})!=len(rows):return False
    if isinstance(e,dict) and 'section_review' in e:
        if not deep_receipt({'status':'PASS','semantic_review':e['section_review']}):return False
    return isinstance(e,dict) and receipt.get('status')=='PASS' and e.get('semantic_review_policy')==VERSION and e.get('thinking') is True and e.get('reasoning_effort') in (None,'high') and e.get('decision')=='PASS' and bool(e.get('response_digest') or e.get('facet_digest'))


def retainable_source_review(receipt):
    """Reject legacy synthetic rule receipts which could have come from REVISE.

    A real older accepted source review may remain historical evidence. The
    old archive helper also minted PASS for unapproved replacements, however,
    and a derived copy of those unproven receipts must be reviewed anew.
    """
    if not isinstance(receipt,dict) or receipt.get('status')!='PASS':return False
    if (receipt.get('confidence')=='same_source_real_independent_response_revalidated'
            or receipt.get('historical_response')
            or str(receipt.get('historical_task','')).startswith('adaptive/recovered_rule/')):
        return deep_receipt(receipt)
    return True


def combined_deep_evidence(children,*,owner):
    """A parent exact union records every actual independent child review;
    it is not a fabricated new model response for the combined amount."""
    if not children or any(not deep_receipt(receipt) for _,receipt in children):
        raise ProgramError('跨制度区间缺少当前实际深度独立审核凭证',owner=owner,kind='coverage',details={'failure_code':'review_thinking_required'})
    proofs=[{'period':period,'semantic_review':deepcopy(receipt['semantic_review'])} for period,receipt in children]
    return {'semantic_review_policy':VERSION,'thinking':True,'decision':'PASS','facet_digest':fingerprint(proofs),
            'mode':'child_deep_reviews_and_exact_union','child_reviews':proofs}


def affected_nodes(graph,owner):
    result={owner}
    while True:
        expanded=result|{k for k,deps in graph.items() if result.intersection(deps)}
        if expanded==result:return sorted(result)
        result=expanded


def candidate_changes(before,after,*,limit=12):
    """A bounded, actual structural difference, not a guessed change."""
    result=[]
    def shown(v):
        raw=json.dumps(v,ensure_ascii=False,default=str)
        return v if len(raw)<=320 else {'digest':fingerprint(v),'preview':raw[:240]+'…'}
    def walk(a,b,path):
        if len(result)>=limit or fingerprint(a)==fingerprint(b):return
        if isinstance(a,dict) and isinstance(b,dict):
            for k in sorted(a.keys()|b.keys()):
                if len(result)>=limit:break
                if k not in a:result.append({'path':[*path,k],'operation':'add','after':shown(b[k])})
                elif k not in b:result.append({'path':[*path,k],'operation':'remove','before':shown(a[k])})
                else:walk(a[k],b[k],[*path,k])
        elif isinstance(a,list) and isinstance(b,list) and len(a)==len(b):
            for i,(x,y) in enumerate(zip(a,b)):
                walk(x,y,[*path,i])
                if len(result)>=limit:break
        else:result.append({'path':path,'operation':'replace','before':shown(a),'after':shown(b)})
    walk(before,after,[])
    return result


def repair_plan(graph,owner,tasks,*,advice=None,diagnostic=None,changes=(),local=False):
    """Plan execution from the validated owner and the actual dependency DAG.

    The model's proposed change is advisory; the actual compiler, rule
    evidence validators, approval gate and independent review decide success.
    """
    tasks=list(dict.fromkeys(tasks));affected=affected_nodes(graph,owner);d=diagnostic or {};details=d.get('details') or {}
    actual=details.get('counterexample') or details.get('root_evidence') or d.get('identified')
    recommendation=advice['change'] if advice else ('按已定位实际路径修改合同中下列字段，不改无关字段。' if changes else
        '针对已记录的真实反例重新核对并修订责任合同；先证明错误的字段、规则或依赖，不以期望金额替代计算。')
    checks=advice['checks'] if advice else ['核对同一实际原件、对象、合同路径或指标；原反例应消失，或以独立真实原文证明原值正确。']
    steps=[{'stage':'核实根因','action':advice['cause'] if advice else (('实际发现：'+str(d['identified'])+'。') if d.get('identified') else '')+'针对实际反例与当前原件、计算依赖核准原因，保留原件和旧版本。'},
           {'stage':'修改责任合同','action':recommendation,'tasks':tasks},
           {'stage':'局部复算','action':'重新执行真实取数、规则覆盖、类型/单位、表达式和受影响对象的程序检查。'},
           {'stage':'独立深度复核','action':'由独立审核模型核实修改后的实际合同及原反例，未解决不得放行。','checks':list(checks)}]
    if not local:
        steps.append({'stage':'下游重验','action':'仅重新执行实际受影响节点，保留无关已通过节点；资金改变须重新确认总额，报表修改不改变已确认金额。','affected':affected})
    return {'version':VERSION,'responsible_phase':owner,'tasks':tasks,'affected_nodes':affected,'mode':'local_contract' if local else 'dependency_repair',
            'recommendation':recommendation,'verification_conditions':list(checks),'steps':steps,
            **({'actual_counterexample':deepcopy(actual)} if actual else {}),**({'model_advice':deepcopy(advice)} if advice else {}),
            **({'actual_changes':list(changes)} if changes else {})}


def repair_summary(plan):
    """Plain-language explanation for finance, separate from model JSON."""
    if not isinstance(plan,dict) or plan.get('version')!=VERSION:return {}
    steps=[f"{n}. {s['stage']}：{s['action']}" for n,s in enumerate(plan.get('steps',[]),1) if isinstance(s,dict) and s.get('stage') and s.get('action')]
    recommendation=plan.get('recommendation','')
    if changes:=plan.get('actual_changes'):
        def show(v):return json.dumps(v,ensure_ascii=False,default=str)[:180]
        actual=[' / '.join(map(str,c['path']))+'：'+(
            '新增 '+show(c.get('after')) if c['operation']=='add' else '删除 '+show(c.get('before')) if c['operation']=='remove' else show(c.get('before'))+' → '+show(c.get('after'))) for c in changes[:5]]
        recommendation+='\n实际修改位置：'+'；'.join(actual)
    if plan.get('execution_blocked'):
        steps=['1. 先补查证据：'+recommendation,'2. 独立深度复核证据是否足以定位真实责任合同。','3. 只有责任路径和实际反例通过校验后，才执行修改、复算及下游审核。']
    return {'recommendation':recommendation,'repair_steps':steps,'verification_conditions':plan.get('verification_conditions',[])}
