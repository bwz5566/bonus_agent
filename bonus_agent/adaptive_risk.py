"""Evidence risk is a repair search order, never a financial default or probability."""
from __future__ import annotations

from collections import deque

from bonus_agent.recovery import fingerprint


def _references(value,field):
    if isinstance(value,dict):
        if field in value and isinstance(value[field],str):yield value[field]
        for child in value.values():yield from _references(child,field)
    elif isinstance(value,list):
        for child in value:yield from _references(child,field)


def metric_registry(state,basis=None):
    """Current executable producer, direct dependencies and observed risk.

    A definition without a valid receipt is not represented as reviewed;
    absent runtime observations are marked unknown rather than 100%. The
    completed basis's metric grades come from actual queries/arithmetic.
    """
    metrics={};producers={};specs=state.get('specs',{});receipts=state.get('receipts',{})
    for task,spec in specs.items():
        if not isinstance(spec,dict) or task.endswith('/outline'):continue
        fragment=spec.get('fragment')
        source=spec.get('metrics') or (fragment.get('metrics') if isinstance(fragment,dict) else {}) or {}
        if not isinstance(source,dict):continue
        for mid,m in source.items():
            if not isinstance(m,dict) or 'expr' not in m:continue
            metrics[mid]=m
            receipt=receipts.get(task,{})
            producers.setdefault(mid,[]).append({'task':task,'owner':state.get('task_owners',{}).get(task,task),
                'definition_digest':fingerprint(m),'status':'PASS' if receipt.get('status')=='PASS' and receipt.get('output')==fingerprint(spec) else 'UNVERIFIED'})
    for part in (state.get('adaptive_basis_contract') or {}).get('parts',{}).values():
        if isinstance(part,dict):
            for mid,m in (part.get('metrics') or {}).items():
                if (basis is not None or mid not in metrics) and isinstance(m,dict) and 'expr' in m:metrics[mid]=m
    observed=(basis or {}).get('indicator_confidence',{})
    result={}
    for mid,m in metrics.items():
        digest=fingerprint(m);risks=observed.get(mid);tasks=[t for t in producers.get(mid,[]) if t['definition_digest']==digest]
        reviewed=any(t['status']=='PASS' for t in tasks)
        reasons=[] if risks else ['本次尚无全部对象的运行证据']
        if not reviewed:reasons.append('当前生产节点未见有效通过回执')
        result[mid]={'label':m.get('label',mid),'rule_ids':list(m.get('rules') or []),'dependencies':sorted(set(_references(m['expr'],'ref')) & set(metrics)-{mid}),
            'definition_digest':digest,'producers':tasks,'score':risks.get('min_score') if risks else None,
            'risk_projects':risks.get('risk_projects') if risks else None,'examples':(risks or {}).get('examples',[])[:2],
            'reasons':reasons,'reviewed':reviewed}
    return result


def record_basis_risk(state,basis,digest):
    from bonus_agent.commission_chain import source_binding_epoch
    state['indicator_risk']={'basis_digest':digest,'review_status':'PENDING','meaning':'实际证据检查优先级，不是正确概率',
                             'source_epoch':source_binding_epoch(state),
                             'metrics':metric_registry(state,basis)}


def repair_risk_candidates(state,*,metric=None,rules=(),limit=6):
    """Inspect the proven target and its actual ancestors, not unrelated low scores."""
    from bonus_agent.commission_chain import source_binding_epoch
    current=metric_registry(state);record=state.get('indicator_risk') or {}
    observed=record.get('metrics',{}) if record.get('source_epoch')==source_binding_epoch(state) else {}
    for mid,v in current.items():
        old=observed.get(mid,{})
        if old.get('definition_digest')==v['definition_digest']:
            for k in ('score','risk_projects','examples'):v[k]=old.get(k)
            v['reasons'].append('同实际来源和公式的此前运行观察，仍需修复后重验')
    roots=[metric] if metric in current else [mid for mid,v in current.items() if set(rules)&set(v['rule_ids'])]
    if not roots:return []
    queue=deque((name,0) for name in roots);distances={}
    while queue:
        name,dist=queue.popleft()
        if name in distances or name not in current:continue
        distances[name]=dist
        queue.extend((dep,dist+1) for dep in current[name]['dependencies'])
    ranking=sorted(distances,key=lambda n:(0 if n==metric else 1,not (current[n]['score'] is None or not current[n]['reviewed']),
                                             current[n]['score'] if current[n]['score'] is not None else -1,distances[n],n))
    return [{'metric':n,'distance':distances[n],**current[n],
             'priority_reason':'实际反例指标' if n==metric else '实际规则/计算依赖的待核查证据；低分或未知不是已证明错误'} for n in ranking[:limit]]
