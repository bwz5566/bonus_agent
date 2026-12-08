"""Actual independent-review evidence and durable scoped repair tickets.

A reviewer's expected value is an opinion, never a calculation input. Only a
counterexample whose source, current object, target and observed value match
the actual running contract may invalidate accepted work. The same locator is
re-read before a later PASS, and the reviewer must resolve every open finding.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
import json
import re

from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint
from bonus_core.dsl.models import to_decimal
from bonus_core.engine.adaptive import ProgramError


class ReviewEvidenceError(ValueError):
    pass


def same_observation(actual,provided):
    """Exact typed agreement, allowing JSON decimal string representations."""
    if isinstance(actual,bool):return provided is actual or isinstance(provided,str) and provided.casefold()==str(actual).casefold()
    if isinstance(actual,(int,float,Decimal,Fraction)):
        if isinstance(provided,bool) or provided is None:return False
        try:
            x=actual if isinstance(actual,Fraction) else Fraction(to_decimal(actual))
            y=provided if isinstance(provided,Fraction) else Fraction(to_decimal(provided))
            return x==y
        except (ValueError,TypeError,ArithmeticError):return False
    if isinstance(actual,dict):return isinstance(provided,dict) and set(actual)==set(provided) and all(same_observation(v,provided[k]) for k,v in actual.items())
    if isinstance(actual,(tuple,list)):return isinstance(provided,(tuple,list)) and len(actual)==len(provided) and all(same_observation(a,b) for a,b in zip(actual,provided))
    if isinstance(actual,(date,datetime)):return provided==actual or provided==actual.isoformat() or provided==str(actual)
    return type(actual)==type(provided) and actual==provided


def source_rule(data,rule_id,quote,*,settlement=False):
    if settlement:
        rules=dict(data.get('rule_coverage',{}));rules.update(data.get('identity_source_rules',{}));rules.update({k:v.get('clause',{}) for k,v in data.get('coverage',{}).items()})
    else:rules=data.get('rule_coverage',{})
    rule=rules.get(rule_id) if isinstance(rule_id,str) else None
    if rule is None and isinstance(rule_id,str):
        # A current physically verified policy index may show an actual
        # note from a different upstream phase without resending all that
        # phase's rules to the recipient reviewer. Only its witnessed exact
        # source clause is eligible, not arbitrary IDs mentioned by a model.
        related={}
        for record in data.get('rule_coverage',{}).values():
            proof=record.get('actual_source_evidence',{})
            if proof.get('kind')!='policy_source_index' or not proof.get('dispatch_semantics'):continue
            for entry in proof.get('entries',[]):
                for actual in entry.get('related_original_rules',[]):
                    location=actual.get('source',{});where=str(location.get('where',''));page=re.search(r'第\s*(\d+)\s*页|(?:^|[/\s])(?:P|page|slide)\s*(\d+)(?=[.\s/]|$)',where,re.I)
                    quoted=actual.get('quote')
                    if (actual.get('id')==rule_id and location.get('file')==entry.get('file') and actual.get('phase') and page and
                        int(next(g for g in page.groups() if g is not None))==entry.get('page') and isinstance(quoted,str) and normalized(quoted) and normalized(quoted) in normalized(str(entry.get('actual_title','')))):
                        value={k:actual[k] for k in ('quote','source','phase')}
                        related[fingerprint(value)]=value
        if len(related)==1:rule=next(iter(related.values()))
    if not isinstance(rule,dict) or not isinstance(quote,str) or not normalized(quote) or normalized(quote) not in normalized(rule.get('quote','')):
        raise ReviewEvidenceError('复核引用的规则ID或真实连续原文不属于当前有效材料')
    return rule


def _project_view(data,basis):
    if basis is not None:return basis
    directory=data.get('metric_directory',{});ids=data.get('example_metric_ids',[]);projects={}
    for p in data.get('project_examples',[]):
        if not isinstance(p,dict) or 'key' not in p:continue
        values=p.get('metric_values',{})
        if isinstance(values,dict):
            if set(values)!=set(ids):raise ReviewEvidenceError('实际项目具名指标集合与审核目录不一致')
            pairs=values.items()
        elif isinstance(values,list) and len(values)==len(ids):pairs=zip(ids,values)  # historic array receipts only
        else:raise ReviewEvidenceError('实际项目旧审核值数量与目录不一致')
        metrics={directory.get(k,k):v for k,v in pairs}
        if len(metrics)!=len(ids):raise ReviewEvidenceError('实际审核指标目录存在重复真实指标')
        projects[p['key']]={**p,'metrics':metrics}
    return {'projects':projects,'metric_fields':{}}


def _settlement_view(data,settlement):
    if settlement is not None:return settlement
    fields=data.get('role_row_fields',[]);rows=[]
    for p in data.get('complete_projects',[]):
        for r in p.get('rows',[]):
            item={**r} if isinstance(r,dict) else dict(zip(fields,r));rows.append({'project':p['key'],**item})
    return {'people':data.get('recipient_amount_examples',[]),'rows':rows}


def _at(value,path):
    for k in path:
        if isinstance(value,dict) and isinstance(k,str) and k in value:value=value[k]
        elif isinstance(value,(tuple,list)) and type(k) is int and 0<=k<len(value):value=value[k]
        else:raise ReviewEvidenceError(f'当前合同中没有所指的实际路径 {path!r}')
    return value


def _select_project(projects,obj):
    if isinstance(obj,str) and obj in projects:return obj
    if isinstance(obj,dict):
        key=obj.get('key') or obj.get('project')
        if isinstance(key,str) and key in projects:return key
        found=[k for k,p in projects.items() if same_observation(p.get('key_values',{}),obj)]
        if len(found)==1:return found[0]
    raise ReviewEvidenceError('复核所指项目/订单不在当前实际核算对象中；请使用真实对象键')


def _metric_target(data,target,metrics,labels):
    if not isinstance(target,str) or not target:raise ReviewEvidenceError('需要实际指标ID或唯一标签')
    target=data.get('personal_metric_directory',{}).get(target,data.get('metric_directory',{}).get(target,target))
    if target in metrics:return target
    same=[k for k,v in labels.items() if v==target and k in metrics]
    if len(same)==1:return same[0]
    return None


def locate_counterexample(data,c,*,basis=None,settlement=None,state=None,person=False):
    """Return a stable exact locator. No guessing from a similar customer/name."""
    target=c['target'];obj=c['object'];state=state or {}
    b=_project_view(data,basis);s=_settlement_view(data,settlement)
    if isinstance(obj,dict) and obj.get('kind')=='contract' or isinstance(obj,str) and obj in ('全局合同','全局','contract'):
        task=obj.get('task') if isinstance(obj,dict) else c.get('task')
        path=obj.get('path') if isinstance(obj,dict) else c.get('path')
        specs=state.get('specs',{})
        if isinstance(task,str) and task in specs and isinstance(path,list) and path:
            _at(specs[task],path)
            return {'kind':'contract','task':task,'path':path,'target':target}
        # A global expression finding may identify an actual metric/alias
        # instead of its explicit path. Prefer its unique compilation group.
        mid=data.get('metric_directory',{}).get(target,target) if isinstance(target,str) else None
        if isinstance(mid,str):
            matches=[k for k,v in specs.items() if isinstance(v,dict) and isinstance(v.get('metrics'),dict) and mid in v['metrics']]
            groups=[k for k in matches if '/group/' in k]
            choices=groups or matches
            if len(choices)==1:return {'kind':'contract','task':choices[0],'path':['metrics',mid,'expr'],'target':mid,'metric':mid}
        raise ReviewEvidenceError('全局合同反例需要当前真实任务ID、路径或唯一实际指标；不能只称某项规则有误')
    if person:
        if isinstance(obj,dict) and {'project','role_id','person_id'}<=set(obj):
            matches=[r for r in s.get('rows',[]) if all(r.get(k)==obj[k] for k in ('project','role_id','person_id'))]
            if len(matches)!=1:raise ReviewEvidenceError('角色反例必须匹配当前实际项目、角色和人员编号的唯一记录')
            if not isinstance(target,str) or target not in matches[0]:raise ReviewEvidenceError('角色反例的字段不在实际分配记录中')
            return {'kind':'role','project':obj['project'],'role_id':obj['role_id'],'person_id':obj['person_id'],'field':target,'target':target}
        pid=obj.get('id') if isinstance(obj,dict) else obj
        dest=obj.get('destination') if isinstance(obj,dict) else None
        matches=[r for r in s.get('people',[]) if r.get('id')==pid and (dest is None or r.get('destination')==dest)]
        if len(matches)!=1:raise ReviewEvidenceError('人员反例必须指向当前唯一真实人员编号或待分配类别；同名人员不能猜测')
        row=matches[0]
        if isinstance(target,str) and target in row and target!='metrics':return {'kind':'person','id':row['id'],'destination':row.get('destination'),'field':target,'target':target}
        mid=_metric_target(data,target,row.get('metrics',{}),(s.get('person_basis') or {}).get('metric_fields',{}))
        if mid:return {'kind':'person','id':row['id'],'destination':row.get('destination'),'field':'metrics','metric':mid,'target':mid}
        raise ReviewEvidenceError('人员反例的指标不在当前实际人员计算结果中')
    key=_select_project(b.get('projects',{}),obj);row=b['projects'][key]
    mid=_metric_target(data,target,row.get('metrics',{}),b.get('metric_fields',{}))
    if mid:return {'kind':'project','key':key,'field':'metrics','metric':mid,'target':mid}
    if isinstance(target,str) and target in ('total','payable','alloc','round_delta') and target in row:
        return {'kind':'project','key':key,'field':target,'target':target,'metric':(b.get('funding') or {}).get(target)}
    if isinstance(target,str) and target in row.get('destinations',{}):return {'kind':'project','key':key,'field':'destinations','metric':target,'target':target}
    if isinstance(target,str) and target in row.get('key_values',{}):return {'kind':'project','key':key,'field':'key_values','metric':target,'target':target}
    raise ReviewEvidenceError('复核所指指标/字段不在该实际项目计算结果中')


def current_observation(locator,*,data=None,basis=None,settlement=None,state=None):
    data=data or {};state=state or {};kind=locator['kind']
    if kind=='contract':return _at(state.get('specs',{}),[locator['task'],*locator['path']])
    if kind=='project':
        row=_at(_project_view(data,basis)['projects'],[locator['key']])
    elif kind=='person':
        rows=[r for r in _settlement_view(data,settlement)['people'] if r.get('id')==locator['id'] and r.get('destination')==locator.get('destination')]
        if len(rows)!=1:raise ReviewEvidenceError('被指出的人员身份已不存在或不唯一，须核实真实规则与变化，不能自动关闭反例')
        row=rows[0]
    elif kind=='role':
        rows=[r for r in _settlement_view(data,settlement)['rows'] if all(r.get(k)==locator[k] for k in ('project','role_id','person_id'))]
        if len(rows)!=1:raise ReviewEvidenceError('被指出的实际角色记录已不存在或不唯一，须重新核实')
        row=rows[0]
    else:raise ReviewEvidenceError('未知反例对象类型')
    path=[locator['field']]
    if locator['field'] in ('metrics','destinations','key_values'):path.append(locator['metric'])
    return _at(row,path)


def verified_counterexample(data,review,*,basis=None,settlement=None,state=None,person=False):
    c=review.get('counterexample');required=('rule_id','quote','object','target','actual','expected')
    if not isinstance(c,dict) or any(k not in c for k in required) or any(c[k] is None or c[k]=='' for k in required[:4]):
        raise ReviewEvidenceError('复核反例缺实际条款、原文、对象、指标或实际值/建议值')
    rule=source_rule(data,c['rule_id'],c['quote'],settlement=person)
    loc=locate_counterexample(data,c,basis=basis,settlement=settlement,state=state,person=person)
    actual=current_observation(loc,data=data,basis=basis,settlement=settlement,state=state)
    if not same_observation(actual,c['actual']):raise ReviewEvidenceError(f'复核所报当前值与程序实际值不一致：报告 {c["actual"]!r}，实际 {actual!r}；不能据错误反例撤销合同')
    if same_observation(actual,c['expected']):raise ReviewEvidenceError('实际值与建议值相同，不构成差异')
    if person and loc['kind']=='person' and settlement and settlement.get('person_plan') and settlement.get('person_basis'):
        # An independently verified literal formula result is not a free
        # review parameter. A real error may still be in the source binding
        # or a missing distinct policy; demand that concrete upstream fact.
        spec=settlement['person_plan'];program=spec['program'];fund=program['funding'];metrics=program['metrics']
        mid=loc.get('metric') if loc['field']=='metrics' else {'entitled':fund['total'],'raw':fund['total'],'amount':fund['alloc'],'payable':fund['payable'],'attributed':spec['attributed_metric']}.get(loc['field'])
        bound=(state or {}).get('adaptive_roster_contract',{}).get('formula_bindings',{})
        candidates=[(rid,b) for rid,b in bound.items() if isinstance(b,dict) and b.get('target')=='person:'+str(mid) and not b.get('path') and rid in settlement.get('rule_coverage',{}) and settlement['rule_coverage'][rid]['clause'].get('formula')]
        attrib=spec['attributed_metric'];attrib_rules=metrics.get(attrib,{}).get('rules',[])
        if len(candidates)==1 and (c['rule_id']==candidates[0][0] or mid!=attrib and c['rule_id'] in attrib_rules):
            rid,binding=candidates[0];row=next(r for r in settlement['people'] if r['id']==loc['id'] and r.get('destination')==loc.get('destination'))
            operands={symbol:row.get('metrics',{}).get(expr['ref']) if isinstance(expr,dict) and 'ref' in expr else (settlement['person_basis'].get('parameter_evidence',{}).get(expr['param'],{}).get('value') if isinstance(expr,dict) and 'param' in expr else expr) for symbol,expr in binding['symbols'].items()}
            actual_rule=settlement['rule_coverage'][rid]['clause']['quote']
            raise ReviewEvidenceError(f'所指人员实际金额由完整字面公式「{actual_rule}」和其本人实际输入 {json.dumps(operands,ensure_ascii=False,default=str)} 经两路算术核验；归属合计与应得/实发并非同一指标。若仍判断有错，请指出真实错误的输入字段、关联路径或另一条未达成的实际规则；不要依据其他人员或初始归属金额直接替换已验证结果。')
    return {**deepcopy(c),'target':loc['target'],'locator':loc,'verified_actual':actual,'rule_source':rule.get('source',{}),'rule_phase':rule.get('phase')}


def _has_rule(value,rid):
    if isinstance(value,dict):return rid in value.get('rules',[]) or any(_has_rule(v,rid) for v in value.values())
    if isinstance(value,list):return any(_has_rule(v,rid) for v in value)
    return False


def repair_tasks(state,owner,counterexample):
    """Find the smallest actual contract(s) containing this metric/rule."""
    loc=counterexample['locator'];rid=counterexample['rule_id'];specs=state.get('specs',{});owners=state.get('task_owners',{})
    if loc['kind']=='contract' and owners.get(loc['task'],loc['task'])==owner:return [loc['task']]
    target=loc.get('metric') or loc.get('role_id') or counterexample['target']
    candidates={k:v for k,v in specs.items() if owners.get(k,k)==owner and isinstance(v,dict) and not k.endswith('/outline')}
    exact=[k for k,v in candidates.items() if any(isinstance(v.get(section),dict) and target in v[section] for section in ('metrics','parameters','schedules','datasets','roles'))]
    groups=[k for k in exact if k!=owner and ('/group/' in k or '/role/' in k)]
    if groups:return sorted(groups)
    if exact:return sorted(k for k in exact if k!=owner) or [owner]
    # Native source-derived metrics can be materialized outside a model group;
    # route to that actual source binding rather than inventing a new metric.
    if owner=='hold_policy' and 'adaptive/hold_policy/residual_bindings' in candidates:return ['adaptive/hold_policy/residual_bindings']
    if owner=='scope_mapping' and rid.split(':',1)[0] in state.get('adaptive_rule_unit_proofs',{}):
        proof=state['adaptive_rule_unit_proofs'][rid.split(':',1)[0]];task=proof.get('task')
        if task in candidates and loc.get('kind')=='contract':return [task]
    linked=[k for k,v in candidates.items() if k!=owner and _has_rule(v,rid)]
    groups=[k for k in linked if '/group/' in k or '/role/' in k]
    if groups:return sorted(groups)
    if linked:return sorted(linked)
    return [owner] if owner in specs else sorted(candidates) or [owner]


def open_review_ticket(state,review_name,owner,counterexample,*,epoch,round_number,reason,advice=None,graph=None):
    loc=counterexample['locator'];key=fingerprint({'epoch':epoch,'review':review_name,'owner':owner,'rule':counterexample['rule_id'],'locator':loc})[:24]
    records=state.setdefault('repair_tickets',{});old=records.get(key,{})
    tasks=repair_tasks(state,owner,counterexample);attempts=list(old.get('attempts',[]))
    # Durable state is JSON. Preserve decimal precision as the same string
    # representation used by the existing case ledger, never as float.
    counterexample=json.loads(json.dumps(counterexample,ensure_ascii=False,default=str))
    from bonus_agent.adaptive_recovery import candidate_progress
    attempts.append({'round':round_number,'observed':counterexample['verified_actual'],'contract_digests':{k:candidate_progress(state.get('specs',{}).get(k)) for k in tasks},'reason':reason})
    ticket={'id':key,'kind':'independent_counterexample','review':review_name,'epoch':epoch,'owner':owner,'tasks':tasks,'counterexample':counterexample,
        'initial_observation':old.get('initial_observation',counterexample['verified_actual']),'attempts':attempts,'status':'OPEN'}
    if advice is not None:
        from bonus_agent.adaptive_audit import repair_plan
        ticket['repair_plan']=repair_plan(graph or {},owner,tasks,advice=advice,diagnostic={'details':{'counterexample':counterexample}})
    records[key]=ticket
    return ticket


def ticket_diagnostic(ticket,reason):
    c=ticket['counterexample'];loc=c['locator']
    return ProgramError('独立复核发现已定位的实际差异：'+reason,owner=ticket['owner'],kind='coverage',
        metric=loc.get('metric') or c['target'],key=loc.get('key') or loc.get('id'),rules=[c['rule_id']],
        location=str(c.get('rule_source') or ''),details={'failure_code':'review_counterexample','ticket_id':ticket['id'],'counterexample':c,
            'repair_tasks':ticket['tasks'],'actual_attempts':len(ticket['attempts']),**({'repair_plan':ticket['repair_plan']} if ticket.get('repair_plan') else {}),
            'instruction':'以真实原文及程序实际值修复责任合同；建议值仅是核验反例，不是财务授权或计算输入'}).diagnostic()


def current_review_tickets(state,review_name,epoch,*,data,basis,settlement):
    active=[]
    for t in state.get('repair_tickets',{}).values():
        if t.get('review')!=review_name or t.get('epoch')!=epoch or t.get('status') not in ('OPEN','BLOCKED'):continue
        if t.get('kind')!='independent_counterexample':continue
        card={'id':t['id'],'counterexample':t['counterexample'],'initial_observation':t['initial_observation'],'tasks':t['tasks'],'attempts':len(t['attempts']),
            **({'repair_plan':t['repair_plan']} if t.get('repair_plan') else {})}
        try:card['current']=current_observation(t['counterexample']['locator'],data=data,basis=basis,settlement=settlement,state=state);card['current_available']=True
        except ReviewEvidenceError as exc:card.update(current_available=False,missing=str(exc))
        active.append(card)
    return active


def validate_review_resolutions(data,review,tickets,*,person=False):
    """An ordinary later PASS cannot supersede a verified open finding."""
    if not tickets:return []
    rows=review.get('repair_resolutions');expected={t['id']:t for t in tickets}
    if not isinstance(rows,list) or len(rows)!=len(expected) or any(not isinstance(r,dict) or not isinstance(r.get('id'),str) for r in rows) or {r['id'] for r in rows}!=set(expected):
        raise ReviewEvidenceError('独立复核尚未逐项解释已经定位的实际反例；PASS必须附全部 repair_resolutions')
    for r in rows:
        t=expected[r['id']]
        if not t['current_available'] or 'current' not in r or not same_observation(t['current'],r['current']):raise ReviewEvidenceError('修复结论没有核对同一个实际对象及其当前值，不能因改名或删除对象关闭反例')
        if r.get('status') not in ('corrected','retained_with_evidence') or not isinstance(r.get('reason'),str) or not r['reason'].strip():raise ReviewEvidenceError('每个实际反例须说明已纠正，或引用新真实依据证明原值应保留')
        source_rule(data,r.get('rule_id'),r.get('quote'),settlement=person)
        unchanged=same_observation(t['current'],t['initial_observation'])
        if r['status']=='corrected' and unchanged:raise ReviewEvidenceError('被指出的实际值并未改变，不能声称已修复')
        if r['status']=='retained_with_evidence' and (not unchanged or r.get('rule_id')==t['counterexample']['rule_id'] and normalized(r.get('quote','')) in normalized(t['counterexample']['quote'])):
            raise ReviewEvidenceError('保留原值必须给出不同的实际规则证据解释旧反例为何不成立，不能用同一反例的裸PASS取消争议')
    return rows
