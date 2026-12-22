"""Actual effective-period branches and exact whole-batch consolidation.

Segments are selected from authorized version intervals, never from desired
amounts. Independent compiler branches keep their own original evidence.
Only a proven month-grain contract without an unresolved cross-branch
dependency may be combined by this adapter; other semantics need an explicit
global calculation contract, not a guessed sum of monthly results.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from pathlib import Path
import json
import re

from bonus_core.engine.adaptive import ProgramError,Inputs,PERIOD_VALUES,apply_person_program,exact_contribution,_decimal,_round,_same
from bonus_agent.recovery import fingerprint


def _items(value):
    if isinstance(value,dict):
        yield value
        for v in value.values():yield from _items(v)
    elif isinstance(value,list):
        for v in value:yield from _items(v)


def _same_month_query(query,fields,month_key):
    key={'key':month_key}
    def month_field(expr):return isinstance(expr,dict) and set(expr)=={'field'} and fields.get(expr['field'],{}).get('kind')=='month'
    if any(v==key and fields.get(k,{}).get('kind')=='month' for k,v in (query.get('match') or {}).items()):return True
    def predicate(node):
        if not isinstance(node,dict) or set(node)!={'op','args'} or not isinstance(node['args'],list):return False
        if node['op']=='and':return any(predicate(x) for x in node['args'])
        if node['op']!='eq' or len(node['args'])!=2:return False
        a,b=node['args'];return (a==key and month_field(b)) or (b==key and month_field(a))
    return predicate(query.get('where'))


def partition_history_where(population,fields,period):
    """Physical eligibility with ONLY the selected object-month guard removed.

    A native historical rule has its own explicit as-of-object-month window.
    Keep all actual exclusions. Any additional relative-period/ambiguous
    filter is not a common history contract and cannot be widened here.
    """
    from bonus_core.data.period import Period
    from bonus_core.engine.adaptive import enforce_population_period
    pop=deepcopy(population);window=Period.parse(period)
    months=[k for k in pop['keys'] if fields.get(k,{}).get('kind')=='month']
    if window is None or len(months)!=1:return None
    month=months[0];enforce_population_period(pop,fields);field={'field':month}
    guard={'op':'in_period','args':[field]};eq={'op':'eq','args':[field,{'period':'month'}]};reverse={'op':'eq','args':list(reversed(eq['args']))}
    def terms(expr):
        if isinstance(expr,dict) and expr.get('op')=='and':
            for item in expr['args']:yield from terms(item)
        else:yield expr
    keep=[];removed=False
    for item in terms(pop['where']):
        if item==guard or window.months==1 and (item==eq or item==reverse):removed=True;continue
        if any(n.get('op')=='in_period' or (set(n)=={'period'} and isinstance(n['period'],str) and n['period'] in PERIOD_VALUES) for n in _items(item)):return None
        if item is not True and item not in keep:keep.append(item)
    if not removed:return None
    return (keep[0] if len(keep)==1 else {'op':'and','args':keep}) if keep else True


def _validate_segment_expression(segment,fields,month_key,expression,*,label,metric,rules,owner):
    for node in _items(expression):
        q=node.get('query')
        if isinstance(q,dict) and q.get('dataset')=='$population' and not _same_month_query(q,fields,month_key):
            raise ProgramError(f'{segment["period"]} 的指标 {label} 读取跨项目/月份全集，需要明确全期历史范围与各版本适用关系后才能分段；不能缩小分母。',
                owner=owner,kind='coverage',metric=metric,rules=rules,details={'failure_code':'segment_global_dependency','actual_query':q,'segment':segment['period']})
        # A real column named "period" in a match mapping is NOT a period
        # expression. Only the typed relative-period operand is one.
        if node.get('op')=='in_period' or (set(node)=={'period'} and isinstance(node['period'],str) and node['period'] in PERIOD_VALUES):
            raise ProgramError(f'{segment["period"]} 的指标 {label} 使用相对核算期，尚不能证明应取本段还是全期；需明确该指标实际期间。',
                owner=owner,kind='coverage',metric=metric,rules=rules,details={'failure_code':'segment_global_dependency','segment':segment['period'],'actual_expression':node})


def validate_segment_metrics(scope,period,metrics,*,owner):
    """Early candidate-side check; the root repeats it after actual replay."""
    pop=scope['population'];fields=scope['datasets'].get(pop.get('dataset'),{}).get('fields',{})
    keys=pop.get('keys',[]);months=[k for k in keys if isinstance(k,str) and fields.get(k,{}).get('kind')=='month'] if isinstance(keys,list) else []
    if len(months)!=1:raise ProgramError('不同制度生效期间必须存在唯一真实主对象月份字段，才能确认每一笔业务实际适用规则',owner='scope_mapping',kind='coverage',details={'failure_code':'segment_scope','month_keys':months,'actual_keys':keys})
    for mid,m in metrics.items():
        try:_validate_segment_expression({'period':period},fields,months[0],m.get('expr'),label=m.get('label',mid),metric=mid,rules=m.get('rules',[]),owner=m.get('owner',owner))
        except ProgramError as exc:
            exc.details.update(actual_primary_dataset=pop['dataset'],actual_eligibility_filter=deepcopy(pop['where']),actual_month_key=months[0],
                repair_scope='同月汇总须真实匹配对象月；历史累计按实际原文使用完整物理历史及原排除条件和对象月截止，不随意改为全表或本段。真实不明确时提问。')
            raise


def validate_partition_contract(segment,state,basis):
    saved=state['adaptive_basis_contract'];scope=saved['parts']['scope_mapping'];pop=scope['population']
    main=scope['datasets'][pop['dataset']];months=[k for k in pop['keys'] if main['fields'].get(k,{}).get('kind')=='month']
    if len(months)!=1:
        raise ProgramError(f"{segment['period']} 的主对象键没有唯一实际月份，不能证明不同生效版本各自只计算适用对象。",owner='scope_mapping',kind='coverage',
            details={'failure_code':'segment_scope','actual_keys':pop['keys'],'month_keys':months,'segment':segment['period']})
    month_key=months[0]
    for key,p in basis['projects'].items():
        value=str(p['key_values'][month_key]).replace('-','')
        if value not in segment['months']:raise ProgramError(f'项目 {key} 不属于已授权规则期间 {segment["period"]}',owner='scope_mapping',kind='coverage',key=key)
    # Do not accidentally turn a yearly-average or cross-month denominator
    # into a segment-relative denominator. Same-month $population queries are
    # provably local; anything broader needs a separate global contract.
    for part_name,part in saved['parts'].items():
        if part_name in ('scope_mapping','reference_mapping'):continue
        for metric,m in part.get('metrics',{}).items():
            _validate_segment_expression(segment,main['fields'],month_key,m.get('expr'),label=m.get('label',metric),metric=metric,rules=m.get('rules',[]),owner=m.get('owner','project_policy'))
    return month_key


def validate_partition_attribution(segment,state,basis):
    # A personnel-only error must not invalidate already verified basis.
    month_key=validate_partition_contract(segment,state,basis)
    scope=state['adaptive_basis_contract']['parts']['scope_mapping'];main=scope['datasets'][scope['population']['dataset']]
    for rid,role in (state.get('adaptive_roster_contract') or {}).get('roles',{}).items():
        rec=role.get('recipients',{});exprs=[role.get('rate'),rec.get('where'),rec.get('match'),rec.get('default_share')]
        for expr in exprs:_validate_segment_expression(segment,main['fields'],month_key,expr,label=role.get('label',rid),metric=rid,rules=role.get('rules',[]),owner='roster')


def _common_history_proof(branches):
    """A shared actual source history is valid only under common eligibility.

    A rule-version change to e.g. the rate need not truncate earlier sales.
    If source inclusion itself changed, no branch may silently use its own
    eligibility rule for dates governed by another version.
    """
    active=[]
    for segment,state,program,basis in branches:
        saved=state['adaptive_basis_contract'];scope=saved['parts']['scope_mapping']
        for mid,m in saved['parts'].get('coefficient_policy',{}).get('metrics',{}).items():
            if mid.startswith('source_period_average:') and any(isinstance(n.get('query'),dict) and n['query'].get('dataset')==scope['population']['dataset'] for n in _items(m.get('expr'))):
                active.append({'period':segment['period'],'metric':mid,'rules':m.get('rules',[])})
    if not active:return None
    common=None
    for segment,state,program,basis in branches:
        saved=state['adaptive_basis_contract'];scope=saved['parts']['scope_mapping'];pop=scope['population'];ds=scope['datasets'][pop['dataset']]
        where=partition_history_where(pop,ds['fields'],segment['period'])
        parent=saved.get('partition_parent_period')
        if where is None or not parent:
            raise ProgramError(f'{segment["period"]} 未能证明完整历史与当前制度区间适用范围不同，不能把本段筛选直接扩成历史范围。',owner='coefficient_policy',kind='coverage',details={'failure_code':'segment_global_dependency','actual_filter':pop['where'],'segment':segment['period'],'history_metrics':active})
        candidate=(parent,where,program.sales)
        if common is None:common=candidate
        if candidate!=common:
            raise ProgramError(f'{segment["period"]} 的实际历史明细绑定、排除条件或父核算期间与其他区间不同。历史平均不能任选一版规则覆盖以前月份。',owner='coefficient_policy',kind='coverage',
                details={'failure_code':'segment_history_source_conflict','segment':segment['period'],'other_filter':common[1],'actual_filter':where,'actual_history_rows':len(program.sales.rows),'other_history_rows':len(common[2].rows),'history_metrics':active})
    parent,where,source=common
    return {'parent_period':parent,'history_metrics':active,'eligibility_filter':where,'source_rows':len(source.rows),'source_digest':fingerprint(asdict(source)),
            'proof':'完整物理历史及实际排除条件一致，按每个对象的实际月份截断，不按规则区间截断'}


def combine_basis(branches):
    """Merge actual branch program values, using exact funding arithmetic."""
    if not branches:raise ProgramError('没有完整已验收的规则区间',owner='scope_mapping',kind='coverage')
    history_proof=_common_history_proof(branches)
    projects={};objects={};evidence=[];exact=defaultdict(F);labels={};metric_fields={};checks={'projects':0,'population_rows':0,'arithmetic_checks':0,'funding_checks':0,'excluded':[]}
    digits=None;key_fields=None;covered=set();physical_sources={};risk={}
    with localcontext() as ctx:
        ctx.prec=40
        for segment,state,program,basis in branches:
            validate_partition_contract(segment,state,basis)
            if covered.intersection(segment['months']):raise ProgramError('规则生效月份重复进入核算',owner='scope_mapping',kind='coverage')
            covered.update(segment['months']);f=basis['funding']
            if digits is None:digits=f['summary_digits'];key_fields=basis['key_fields']
            if digits!=f['summary_digits'] or key_fields!=basis['key_fields']:
                raise ProgramError('各生效区间的项目身份粒度或总额展示精度不一致；需要明确全期身份及汇总口径',owner='hold_policy',kind='coverage',details={'failure_code':'segment_summary_policy'})
            dest={mid:'destination:'+label for mid,label in f['destinations'].items()}
            if len(set(dest.values()))!=len(dest):raise ProgramError('同一期间两种资金去向具有相同显示名，无法无歧义跨期合并',owner='hold_policy',kind='coverage')
            for mid,name in dest.items():labels[name]=f['destinations'][mid];exact[name]+=F(0)
            for field in ('total','payable','alloc','round_delta'):exact[field]+=F(0)
            for key,p in basis['projects'].items():
                if key in projects:raise ProgramError(f'同一业务对象跨区间重复：{key}',owner='scope_mapping',kind='duplicate',key=key)
                for source in p.get('sources',[]):
                    if source in physical_sources and physical_sources[source]!=key:
                        raise ProgramError(f'同一实际原始行在两个项目/制度区间被重复计入：{source}',owner='scope_mapping',kind='duplicate',key=key,location=source)
                    physical_sources[source]=key
                ec=program._contexts[key][1].metrics
                values={name:F(ec[f[name]]) for name in ('total','payable','alloc')};values['round_delta']=values['alloc']-values['payable']
                values.update({name:F(ec[mid]) for mid,name in dest.items()})
                if values['total']-sum((values[name] for name in dest.values()),F(0))!=values['payable'] or any(not _same(D(p[k]),values[k]) for k in ('total','payable','alloc','round_delta')):
                    raise ProgramError('区间资金明细与独立精确路径不一致',owner='hold_policy',kind='balance',key=key)
                for k,v in values.items():exact[k]+=v
                projects[key]={**p,'segment':segment['period'],'exact_alloc':[values['alloc'].numerator,values['alloc'].denominator],
                               'destinations':{dest[mid]:p['destinations'][mid] for mid in dest}}
                objects[key]=basis['objects'][key]
            for k in ('projects','population_rows','arithmetic_checks','funding_checks'):checks[k]+=basis['checks'][k]
            checks['excluded'].extend(basis['checks'].get('excluded',[]))
            metric_fields.update({segment['period']+'/'+k:v for k,v in basis['metric_fields'].items()})
            for mid,v in basis.get('indicator_confidence',{}).items():risk[segment['period']+'/'+mid]=v
            evidence.append({'period':segment['period'],'months':segment['months'],'rules_digest':fingerprint(segment['rules']),
                             'basis_digest':fingerprint(basis),'basis_review':state['receipts']['basis_review'],'projects':len(basis['projects'])})
        sums={k:_decimal(v) for k,v in exact.items()}
        totals={'可分配金额':_decimal(_round(exact['alloc'],digits,True))}
        totals.update({label:_decimal(_round(exact[k],digits,True)) for k,label in labels.items()})
        totals['提成总额']=_decimal(_round(exact['total'],digits,True))
        return {'projects':projects,'objects':objects,'key_fields':key_fields,'pool':sums['alloc'],'sums':sums,'totals':totals,
            'funding':{'total':'total','payable':'payable','alloc':'alloc','destinations':labels,'labels':{'total':'提成总额','alloc':'可分配金额'},'summary_digits':digits},
            'checks':checks,'metric_fields':metric_fields,'indicator_confidence':risk,'segment_evidence':evidence,
            'exact_sums':{k:[v.numerator,v.denominator] for k,v in exact.items()},**({'full_history_proof':history_proof} if history_proof else {})}


def _person_rule_facts(clause):
    # Exact original meaning is represented by the source, actual wording,
    # parsed formula and executable responsibility, not a model paraphrase.
    return {k:clause[k] for k in ('id','unit','source','quote','formula','kind','phase','level','operation','binding_assertions','defined_formula_symbols') if k in clause}


def _whole_person_scope(s):
    """Only actual independently reviewed, explicitly full-period clauses.

    '汇总人员' alone is not enough: some policies apply caps, adjustments or
    rounding monthly before a later cumulative report. Require the actual
    accounting period and accumulation grain in the same source witness,
    reject a contradictory independently monthly settlement rule.
    """
    full=r'(?:全期|整个(?:本次)?核算(?:期间|期)|完整核算(?:期间|期)|本次核算期间(?:内)?(?:全部|所有|全量))'
    per_month=r'(?:按月|逐月|每月|各月|各区间)[^,，。；;]{0,24}(?:计奖|实发|抵扣|封顶|舍入|结算|发放|个人系数|人员系数|员工系数)'
    proof=[];conflicts=[]
    for rid,v in s.get('rule_coverage',{}).items():
        clause=_person_rule_facts(v.get('clause',{}));quote=clause.get('quote','');text=re.sub(r'\s+','',quote)
        if any(not re.search(r'(?:不得|不应|不允许|禁止|无需|不能|不)$',text[:m.start()]) for m in re.finditer(per_month,text)):
            conflicts.append({'rule_id':rid,'clause':clause})
        if (any(c.get('path',[])[:1]==['person_plan'] for c in v.get('components',[]))
                and re.search(full,text) and re.search(r'(?:按|以)(?:实际)?(?:人员|员工|个人)(?:编号|编码|ID|唯一身份|身份|唯一编号)',text,re.I)
                and re.search(r'累计|汇总|合计|合并',text)
                and re.search(r'项目|订单|归属|业务明细|交易明细',text)
                and not re.search(r'(?:累计|汇总|合计|合并)(?:各月|每月|已计算的)?(?:实发|发放|已发)(?:金额|奖金)?',text)):
            proof.append({'rule_id':rid,'clause':clause})
    if not proof or conflicts:
        raise ProgramError('各区间已有独立人员计奖公式，但原文尚不能证明全期只执行一次，或与按月分别计奖的规则冲突。需要明确人员累计、系数和抵扣的实际适用期间，不能将单月实发相加。',owner='roster',kind='coverage',
                           details={'failure_code':'segment_person_program','scope_evidence':proof,'conflicting_scope':conflicts,'missing':'原文明确全期按唯一人员身份累计后统一执行人员规则'})
    return proof


def _person_rule_set(s):
    return {rid:_person_rule_facts(v['clause']) for rid,v in s.get('rule_coverage',{}).items()
            if any(c.get('path',[])[:1]==['person_plan'] for c in v.get('components',[]))}


def _person_semantic_digest(spec):
    """Prove harmless generated metric-ID/label changes, not guessed algebra.

    References are replaced by hashes of their actual expression DAG. All
    source/parameter names, operand order, identity, precision, funding
    destinations and rule bindings are preserved. Different formulas or
    missing metrics can never be merged on coincidentally equal payouts.
    """
    program=spec['program'];metrics=program['metrics'];cache={};visiting=set()
    def expr(x):
        if isinstance(x,dict):
            if set(x)=={'ref'}:return {'verified_metric':metric(x['ref'])}
            return {k:expr(v) for k,v in x.items()}
        if isinstance(x,list):return [expr(v) for v in x]
        return x
    def metric(mid):
        if mid in cache:return cache[mid]
        if mid in visiting or mid not in metrics:raise ProgramError('全期人员合同存在循环或不完整的指标引用',owner='roster',kind='contract',metric=mid)
        visiting.add(mid);m=metrics[mid]
        result=fingerprint({'expr':expr(m['expr']),'type':m.get('type'),'rules':sorted(m.get('rules',[])),'owner':m.get('owner','roster')})
        visiting.remove(mid);cache[mid]=result;return result
    f=deepcopy(program['funding']);f['rules']=sorted(f['rules'])
    for k in ('total','payable','alloc'):f[k]=metric(f[k])
    f['destinations']=sorted((metric(mid),label) for mid,label in f['destinations'].items())
    pop=deepcopy(program['population']);pop['rules']=sorted(pop['rules'])
    if pop.get('empty_policy'):pop['empty_policy']['rules']=sorted(pop['empty_policy']['rules'])
    checks=sorted(fingerprint({'expr':expr(c['expr']),'rules':sorted(c['rules']),'owner':c.get('owner','roster')}) for c in program.get('checks',[]))
    return fingerprint({'population':pop,'metrics':sorted(metric(mid) for mid in metrics),'checks':checks,'funding':f,
        'identity_key':spec['identity_key'],'name_metric':metric(spec['name_metric']),'attributed_metric':metric(spec['attributed_metric']),
        'contribution_amount':spec['contribution_amount'],'rules':sorted(spec['rules'])})


def _first_difference(left,right,path=()):
    if left==right:return None
    if isinstance(left,dict) and isinstance(right,dict):
        for key in sorted(set(left)|set(right)):
            if key not in left or key not in right:return {'path':list(path+(key,)),'previous':left.get(key),'current':right.get(key)}
            if diff:=_first_difference(left[key],right[key],path+(key,)):return diff
    if isinstance(left,list) and isinstance(right,list) and len(left)==len(right):
        for i,(a,b) in enumerate(zip(left,right)):
            if diff:=_first_difference(a,b,path+(i,)):return diff
    return {'path':list(path),'previous':left,'current':right}


def _input_conflicts(left,right):
    result=[]
    for name in sorted(set(left.datasets)|set(right.datasets)):
        a=left.datasets.get(name);b=right.datasets.get(name)
        if a==b:continue
        entry={'dataset':name,'previous_rows':len(a.rows) if a else None,'current_rows':len(b.rows) if b else None}
        if a and b:
            if a.fields!=b.fields:entry['field_difference']=_first_difference(a.fields,b.fields)
            for x,y in zip(a.rows,b.rows):
                if x!=y:
                    entry.update(previous_source=x.source,current_source=y.source,value_difference=_first_difference(x.values,y.values));break
        result.append(entry)
        if len(result)>=3:break
    for key in ('parameters','schedules','parameter_evidence'):
        a=getattr(left,key);b=getattr(right,key)
        if a!=b:result.append({'input_kind':key,'difference':_first_difference(a,b)})
    return result


def _person_inputs(inputs,spec):
    """Only source data and parameters actually read by the personnel DAG."""
    program=spec['program'];datasets={program['population']['dataset']};params=set();schedules=set()
    for obj in _items(program):
        if set(obj)=={'query'}:datasets.add(obj['query']['dataset'])
        if set(obj)=={'param'}:params.add(obj['param'])
        if isinstance(obj.get('schedule'),str):schedules.add(obj['schedule'])
    datasets-={'$project','$population','approved_contributions'}
    return Inputs({k:inputs.datasets[k] for k in sorted(datasets)},
                  {k:inputs.parameters[k] for k in sorted(params)},
                  {k:inputs.schedules[k] for k in sorted(schedules)},
                  {k:inputs.parameter_evidence[k] for k in sorted(params|schedules) if k in inputs.parameter_evidence},
                  {k:inputs.diagnostics[k] for k in sorted(datasets) if k in inputs.diagnostics})


def _global_person_contract(branches,inputs_by_period,period):
    """Merge only a single coherent, actual source-backed employee contract.

    Each branch independently reviewed its executable person DAG. We never
    sum its partial payouts or silently choose one of two different policies.
    Re-read the same physical source data, compare every used relation and
    parameter, then run the same DAG once on the exact cumulative input.
    """
    if not period or not inputs_by_period:raise ProgramError('缺少实际全期核算期间或独立核验的人员源数据',owner='roster',kind='coverage',details={'failure_code':'segment_person_program'})
    common=None;common_inputs=None;witness=None;common_rules=None;semantic=None;receipts=[]
    for segment,state,s in branches:
        label=segment['period'];spec=(state.get('adaptive_roster_contract') or {}).get('person_plan')
        if not spec or s.get('person_plan')!=spec or not s.get('person_basis') or not s.get('funding_bridge'):
            raise ProgramError(f'{label} 的独立人员程序或复算证据不完整，不能与其他区间合并。',owner='roster',kind='coverage',details={'failure_code':'segment_person_program','segment':label})
        if state.get('receipts',{}).get('settlement_review',{}).get('status')!='PASS':
            raise ProgramError(f'{label} 人员合同尚未通过独立核验',owner='roster',kind='coverage',details={'failure_code':'segment_person_program','segment':label})
        proof=_whole_person_scope(s);rules=_person_rule_set(s);actual_inputs=inputs_by_period.get(label)
        if actual_inputs is None:raise ProgramError(f'{label} 缺少当前复算的实际人员源数据',owner='roster',kind='coverage')
        try:used=_person_inputs(actual_inputs,spec)
        except KeyError as exc:raise ProgramError(f'{label} 人员层实际引用来源 {exc} 不完整',owner='roster',kind='binding') from exc
        actual_semantic=_person_semantic_digest(spec)
        if common is None:common=deepcopy(spec);common_inputs=used;witness=proof;common_rules=rules;semantic=actual_semantic
        if actual_semantic!=semantic or proof!=witness or rules!=common_rules:
            raise ProgramError(f'{label} 的人员规则、实际运算结构或全期原文依据与其他区间不一致，需要明确共同全期合同；不会按金额相同推断规则相同。',owner='roster',kind='coverage',
                details={'failure_code':'segment_person_contract_conflict','segment':label,'other_contract_digest':fingerprint(common),'current_contract_digest':fingerprint(spec),'actual_scope':proof,'other_scope':witness,
                         'contract_difference':_first_difference(common,spec),'source_rule_difference':_first_difference(common_rules,rules)})
        if used!=common_inputs:
            differences=[k for k in ('datasets','parameters','schedules','parameter_evidence','diagnostics') if getattr(used,k)!=getattr(common_inputs,k)]
            raise ProgramError(f'{label} 与其他区间读取的实际人员基础数据或参数不同（{", ".join(differences)}），无法证明是同一份全期合同。需要先统一源人员数据、预发/绩效范围和适用单位。',owner='roster',kind='coverage',
                details={'failure_code':'segment_person_source_conflict','segment':label,'different_inputs':differences,'actual_input_conflicts':_input_conflicts(common_inputs,used)})
        receipts.append({'period':label,'contract':fingerprint(spec),'semantic_contract':actual_semantic,'review':state['receipts']['settlement_review']})
    return common,common_inputs,{'period':period,'scope_witnesses':witness,'segment_reviews':receipts,'program_digest':fingerprint(common),
        'rules_digest':fingerprint(common_rules),'person_source_digest':fingerprint(asdict(common_inputs)),'semantic_contract':semantic,
        'basis':'精确归属明细全期按真实人员身份汇总后执行一次共同人员程序'}


def combine_settlements(branches,basis,*,period=None,inputs_by_period=None):
    """Aggregate exact contributions before the single global rounding step."""
    rows=[];names={};raw=defaultdict(F);amounts=defaultdict(F);project_raw=defaultdict(F);rounding=None;proof=[];segment_output=[]
    personal=any(state.get('adaptive_roster_contract',{}).get('person_plan') or s.get('person_basis') or s.get('funding_bridge') for _,state,s in branches)
    full_contract=_global_person_contract(branches,inputs_by_period,period) if personal else None
    for segment,state,s in branches:
        if evidence:=s.get('_segment_output_evidence'):segment_output.append({'period':segment['period'],**evidence})
        r=s['rounding'];policy=(r['when'],r['digits'])
        if rounding is None:rounding=policy
        if rounding!=policy:raise ProgramError('各有效区间的人员舍入时点/位数不同，需要明确本次跨期汇总的财务口径',owner='roster',kind='coverage',details={'failure_code':'segment_person_rounding','previous':rounding,'current':policy})
        when,digits=policy
        for row in s['rows']:
            if row['project'] not in basis['projects'] or basis['projects'][row['project']]['segment']!=segment['period']:
                raise ProgramError('角色记录不属于本次已确认的实际规则期间',owner='roster',kind='balance')
            exact=row.get('exact_raw')
            if not isinstance(exact,list) or len(exact)!=2:raise ProgramError('缺少逐角色独立精确贡献，不允许按已经舍入的月人员金额累计',owner='roster',kind='arithmetic')
            value=exact_contribution(row);ident=(row['destination'],row['person_id'])
            if ident in names and names[ident]!=row['name']:raise ProgramError(f'同一人员身份 {ident[1]} 跨期对应不同姓名：{names[ident]} / {row["name"]}',owner='roster',kind='data')
            names[ident]=row['name'];raw[ident]+=value;amounts[ident]+=_round(value,digits,True) if when=='per_record' else value
            project_raw[row['project']]+=value;rows.append({**row,'segment':segment['period']})
        proof.append({'period':segment['period'],'rounding':r,'rows':len(s['rows'])})
    if rounding is None:raise ProgramError('没有经过验收的实际人员区间',owner='roster')
    when,digits=rounding
    with localcontext() as ctx:
        ctx.prec=40
        for key,p in basis['projects'].items():
            if project_raw[key]!=F(*p['exact_alloc']):raise ProgramError(f'项目 {key} 未完整归属实际人员及待分配',owner='roster',kind='balance',key=key)
        people=[{'id':pid,'name':names[(dest,pid)],'destination':dest,'raw':_decimal(raw[(dest,pid)]),
                 'amount':_decimal(v if when=='none' else _round(v,digits,True))} for (dest,pid),v in sorted(amounts.items())]
        allocated=sum((p['amount'] for p in people if p['destination']=='person'),D(0));pending=sum((p['amount'] for p in people if p['destination']=='pending'),D(0))
        result={'rows':rows,'people':people,'allocated':allocated,'pending':pending,'residual':basis['sums']['alloc']-allocated-pending,
                'rounding':{'when':when,'digits':digits,'rules_by_segment':proof},'checks':{'projects':len(basis['projects']),'role_rows':len(rows),
                'people':sum(p['destination']=='person' for p in people),'pending_categories':sum(p['destination']=='pending' for p in people)}}
        if full_contract:
            spec,inputs,scope=full_contract
            result=apply_person_program(inputs,basis,result,spec,period)
            result['person_window_proof']=scope
        if segment_output:result['segment_output_evidence']=segment_output
        return result


def _branch(out,record):
    path=(Path(out)/record['relative']).resolve();root=(Path(out)/'segments').resolve()
    if not path.is_relative_to(root):raise ProgramError('规则区间案卷引用无效',owner='scope_mapping',kind='contract')
    return path


def replay_branch(out,record,*,settlement=False):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.commission_chain import execution_profile,ADAPTIVE_MODE,basis_contract_digest
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.adaptive_rules import attach_authorized_rules,attach_image_authority
    from bonus_agent.adaptive_questions import attach_question_authority
    from bonus_agent.adaptive_images import attach_reviewed_images
    from bonus_agent.adaptive_compiler import replay_basis,replay_settlement,replay_output_evidence
    from bonus_agent.adaptive_audit import deep_receipt
    child=_branch(out,record);case=cs.load_case(child);state=rv.state_of(case) or {}
    if not state or state.get('period') not in (record['period'],record['period'].replace('-','')) or state.get('profile')!=execution_profile(ADAPTIVE_MODE):
        raise ProgramError(f"{record['period']} 区间需要当前版本重验",owner='scope_mapping',kind='coverage')
    if record.get('parent_period') and (state.get('partition_parent_period')!=record['parent_period'] or state.get('adaptive_basis_contract',{}).get('partition_parent_period')!=record['parent_period']):
        raise ProgramError('区间全期历史合同不属于本次已选父案卷核算期间',owner='scope_mapping',kind='coverage',details={'failure_code':'segment_global_dependency','segment':record['period']})
    rv.validate_current(child,case,final=settlement)
    if state.get('active_rules',[])!=record['rules'] or not deep_receipt(state.get('receipts',{}).get('basis_review',{})):
        raise ProgramError('区间有效规则或实际深度独立总额复核凭据不完整',owner='basis_review',kind='coverage')
    if settlement and not deep_receipt(state.get('receipts',{}).get('settlement_review',{})):
        raise ProgramError('区间缺少实际深度独立人员审核凭据',owner='roster',kind='coverage')
    paths=[Path(x['path']) for x in case['rounds'][-1]['source_inputs']]
    if cs.fingerprint(paths)!=state['files']:raise ProgramError('区间原始材料已改变',owner='scope_mapping',kind='material')
    cat=Catalog.for_saved_contract(paths,state);attach_authorized_rules(cat,state.get('active_rules',[]));attach_image_authority(cat,state.get('questions',[]),state.get('question_scope'))
    attach_question_authority(cat,state.get('questions',[]),state.get('question_scope'));attach_reviewed_images(cat,state)
    if settlement:
        _,rnd,_,actual_document=cs.verified_details(child)
        if rnd!=case['rounds'][-1]:
            raise ProgramError('区间复核期间核算版本已变化，请重新核对本轮明细。',owner='export',kind='coverage')
        overrides=rv.recipient_overrides(rv.load(child),state['period'])
        p,b,s,obligations=replay_settlement(cat,deepcopy(state['adaptive_basis_contract']),deepcopy(state['adaptive_roster_contract']),state['period'],overrides=overrides,exact_records=True)
        validate_partition_attribution(record,state,b)
        actual=actual_document['settlement']
        # Non-person historical contracts did not publish rational records;
        # a distinct person program now does. Compare the exact published
        # representation, without dropping any existing rational proof.
        comparable=s if any('exact_raw' in row for row in actual['rows']) else {**s,'rows':[{k:v for k,v in row.items() if k!='exact_raw'} for row in s['rows']]}
        if fingerprint(comparable)!=fingerprint(actual):raise ProgramError('区间个人结果的精确复算与正式结果不一致',owner='roster',kind='arithmetic')
        if evidence:=replay_output_evidence(cat,p,b,s,obligations,state):
            if any(fingerprint(v)!=fingerprint(actual_document.get(k)) for k,v in evidence.items()):raise ProgramError('区间逐条记录及实际结果说明与正式输出不一致',owner='export',kind='arithmetic')
            s['_segment_output_evidence']=evidence
        return state,p,b,s
    p,b,*_=replay_basis(cat,deepcopy(state['adaptive_basis_contract']),state['period'])
    if fingerprint(b)!=state.get('basis_digest') or (record.get('basis_digest') and record['basis_digest']!=state['basis_digest']) or (record.get('contract_digest') and record['contract_digest']!=basis_contract_digest(state)):
        raise ProgramError('区间完整金额或业务合同指纹不一致',owner='basis_review',kind='arithmetic')
    return state,p,b


def _segment_output_pages(settlement):
    from bonus_agent.adaptive_record_detail import workbook_record_pages,_excel_detail_value,BODY_ROWS
    for i,ev in enumerate((settlement or {}).get('segment_output_evidence',[]),1):
        period=ev['period']
        if details:=ev.get('record_details'):
            labels={name:v['label'] for v in details['views'] for name in v['sheets']}
            for j,(name,headers,rows) in enumerate(workbook_record_pages(details),1):
                if len(headers)>=16384:raise ProgramError('跨期记录明细加上制度期间列后超出实际Excel容量，不能截断字段',owner='export',kind='coverage',details={'failure_code':'record_detail_export'})
                yield f'区间{i}明细{j}',period,labels[name],['实际制度期间',*headers],[[period,*r] for r in rows]
        if outcome:=ev.get('outcome_explanations'):
            rows=[[period,key,_excel_detail_value(r['amount']),r['reason']] for key,r in outcome['rows'].items()]
            for j,start in enumerate(range(0,max(len(rows),1),BODY_ROWS),1):
                yield f'区间{i}结果说明'+(f'_{j}' if len(rows)>BODY_ROWS else ''),period,'区间实际主对象金额说明',['实际制度期间','实际主对象键','本规则区间金额','实际原因'],rows[start:start+BODY_ROWS]


def write_combined(path,basis,settlement=None):
    """Single cumulative workbook; original detailed segment files remain intact."""
    import xlsxwriter
    from openpyxl import load_workbook
    from tempfile import NamedTemporaryFile
    import os,math
    from datetime import date
    path=Path(path)
    with NamedTemporaryFile(dir=path.parent,suffix='.xlsx',delete=False) as temp:target=Path(temp.name)
    try:
        with xlsxwriter.Workbook(str(target),{'strings_to_formulas':False,'strings_to_urls':False}) as book:
            header=book.add_format({'bold':True,'bg_color':'#204965','font_color':'white','text_wrap':True})
            def sheet(name,fields):
                ws=book.add_worksheet(name);ws.write_row(0,0,fields,header);ws.freeze_panes(1,0);ws.set_column(0,len(fields)-1,20);return ws
            def cell(v):return float(v) if isinstance(v,D) else (json.dumps(v,ensure_ascii=False,default=str) if isinstance(v,(dict,list)) else v)
            def exact_detail_cell(v):
                # Preserve usable numeric Excel cells whenever their exact
                # value fits Excel's 15-digit representation. For higher
                # precision auxiliary metrics retain the exact decimal text.
                if isinstance(v,D):
                    n=float(v)
                    return n if math.isfinite(n) and D(format(n,'.15g'))==v else str(v)
                return v if v is None or isinstance(v,(str,bool,int)) else str(v)
            summary=sheet('核算汇总',['实际金额项目','本期金额'])
            totals=dict(basis['totals'])
            personal=(settlement or {}).get('person_basis')
            bridge_rows=[];person_detail_rows=[]
            if settlement:
                totals.update({('人员本期实发' if personal else '人员已归属'):settlement['allocated'],'待分配':settlement['pending'],'人员汇总尾差':settlement['residual']})
                if personal:
                    bridge=settlement['funding_bridge']
                    bridge_rows=[('项目已确认可分配',bridge['approved_basis']),('人员累计实际归属',bridge['named_attributed']),('待分配',bridge['pending']),
                        ('人员应得',bridge['entitled']),('人员规则调整',bridge['rule_adjustment'])]
                    bridge_rows.extend(('人员扣减：'+bridge['destination_labels'][mid],amount) for mid,amount in bridge['deductions'].items())
                    bridge_rows.extend([('人员本期实发',bridge['paid']),('归属舍入差',bridge['attribution_residual']),('人员实发舍入差',bridge['personal_round_delta']),('全过程尾差',bridge['residual'])])
            for i,(k,v) in enumerate(totals.items(),1):summary.write_row(i,0,[k,cell(v)])
            dest=basis['funding']['destinations'];metric_columns=list(basis['metric_fields'])
            project=sheet('项目核算底稿',['实际项目键','适用规则期间','提成总额','未舍入可分配','项目可分配金额','项目舍入差']+list(dest.values())+[basis['metric_fields'][k]+' ['+k.split('/',1)[0]+']' for k in metric_columns])
            for i,(key,p) in enumerate(basis['projects'].items(),1):
                values=[key,p['segment'],p['total'],p['payable'],p['alloc'],p['round_delta']]+[p['destinations'].get(k,D(0)) for k in dest]
                values.extend(p['metrics'].get(k.split('/',1)[1]) if k.startswith(p['segment']+'/') else None for k in metric_columns)
                project.write_row(i,0,[cell(v) for v in values])
            scope=sheet('制度适用区间',['期间','月份','实际制度版本指纹','独立核验金额指纹','项目数'])
            for i,s in enumerate(basis['segment_evidence'],1):scope.write_row(i,0,[s['period'],','.join(s['months']),s['rules_digest'],s['basis_digest'],s['projects']])
            if settlement:
                roles=sheet('角色分配',['实际项目键','规则期间','角色','人员唯一ID','姓名或去向','角色比例','个人份额','精确原始金额','去向','来源'])
                for i,r in enumerate(settlement['rows'],1):roles.write_row(i,0,[cell(v) for v in (r['project'],r['segment'],r['role'],r['person_id'],r['name'],r['role_rate'],r['share'],str(F(*r['exact_raw'])),r['destination'],r['source'])])
                people=sheet('人员汇总',['人员唯一ID','姓名或去向','去向','累计实际归属' if personal else '全期累计原值','本期金额'])
                for i,r in enumerate(settlement['people'],1):people.write_row(i,0,[r['id'],r['name'],r['destination'],str(r.get('attributed',r['raw'])),cell(r['amount'])])
                if personal:
                    bridge_sheet=sheet('人员资金衔接',['实际资金项目','全期金额'])
                    for i,(label,value) in enumerate(bridge_rows,1):bridge_sheet.write_row(i,0,[label,cell(value)])
                    fields=list(personal['metric_fields'])
                    detail=sheet('人员核算底稿',['人员唯一ID','姓名','累计实际归属','人员应得','未舍入实发','本期实发']+[personal['metric_fields'][mid]+' ['+mid+']' for mid in fields])
                    for r in settlement['people']:
                        if r['destination']!='person':continue
                        values=[r['id'],r['name'],r['attributed'],r['entitled'],r['payable'],r['amount']]
                        values.extend(exact_detail_cell(r['metrics'][mid]) for mid in fields)
                        person_detail_rows.append(values);detail.write_row(len(person_detail_rows),0,[cell(v) for v in values])
            if (settlement or {}).get('segment_output_evidence'):
                # A shared historical row may actually be read by more than
                # one effective rule. Keep its per-interval output evidence;
                # never fabricate a single cross-period row status.
                index=sheet('区间明细索引',['实际制度期间','实际明细名称','工作表','物理记录数'])
                datefmt=book.add_format({'num_format':'yyyy-mm-dd'})
                for j,(name,period,label,headers,records) in enumerate(_segment_output_pages(settlement),1):
                    index.write_row(j,0,[period,label,name,len(records)]);view=sheet(name,headers)
                    for ri,row in enumerate(records,1):
                        for ci,v in enumerate(row):
                            if isinstance(v,date):view.write_datetime(ri,ci,v,datefmt)
                            elif v is not None:view.write(ri,ci,cell(v))
        # Compare every published monetary row, not just file existence.
        wb=load_workbook(target,read_only=True,data_only=True)
        try:
            from bonus_agent.adaptive_export import _money_equal
            if (settlement or {}).get('segment_output_evidence'):
                from bonus_agent.adaptive_record_detail import record_cell_equal
                from itertools import zip_longest
                expected_index=[]
                for name,period,label,headers,records in _segment_output_pages(settlement):
                    expected_index.append((period,label,name,len(records)));source=iter(wb[name].values)
                    if tuple(next(source,()))!=tuple(headers):raise ProgramError('跨期逐条记录实际字段回读不一致',owner='export',kind='check')
                    for got,want in zip_longest(source,records):
                        if got is None or want is None or len(got)!=len(want) or any(not record_cell_equal(a,b) for a,b in zip(got,want)):raise ProgramError('实际制度区间逐条记录或金额原因回读不一致',owner='export',kind='check')
                if list(wb['区间明细索引'].values)[1:]!=expected_index:raise ProgramError('跨期间完整实际明细索引回读不一致',owner='export',kind='check')
            digits=basis['funding']['summary_digits'];got=list(wb['项目核算底稿'].iter_rows(min_row=2,values_only=True))
            if len(got)!=len(basis['projects']):raise ProgramError('跨期报表项目数量回读不一致',owner='export',kind='check')
            for row,(key,p) in zip(got,basis['projects'].items()):
                if row[0]!=key or row[1]!=p['segment'] or any(not _money_equal(row[i],p[field],digits) for i,field in ((2,'total'),(3,'payable'),(4,'alloc'))):raise ProgramError('跨期报表实际项目金额回读不一致',owner='export',kind='check',key=key)
            got=list(wb['核算汇总'].iter_rows(min_row=2,values_only=True))
            report_digits=max(digits,settlement['rounding']['digits'] if settlement else digits,personal['funding']['summary_digits'] if personal else digits)
            if len(got)!=len(totals) or any(row[0]!=key or not _money_equal(row[1],value,report_digits) for row,(key,value) in zip(got,totals.items())):raise ProgramError('跨期报表总额回读不一致',owner='export',kind='check')
            if settlement:
                got=list(wb['人员汇总'].iter_rows(min_row=2,values_only=True))
                digits=personal['funding']['summary_digits'] if personal else settlement['rounding']['digits']
                if len(got)!=len(settlement['people']) or any(tuple(row[:3])!=(p['id'],p['name'],p['destination']) or not _money_equal(row[4],p['amount'],digits) for row,p in zip(got,settlement['people'])):raise ProgramError('全期人员金额回读不一致',owner='export',kind='check')
                if personal:
                    got=list(wb['人员资金衔接'].iter_rows(min_row=2,values_only=True))
                    if len(got)!=len(bridge_rows) or any(row[0]!=label or not _money_equal(row[1],value,digits) for row,(label,value) in zip(got,bridge_rows)):raise ProgramError('全期人员实际资金去向回读不一致',owner='export',kind='check')
                    got=list(wb['人员核算底稿'].iter_rows(min_row=2,values_only=True))
                    if len(got)!=len(person_detail_rows) or any(tuple(row[:2])!=tuple(v[:2]) or any(not _money_equal(row[j],v[j],digits) for j in range(2,6)) or tuple(row[6:])!=tuple(v[6:]) for row,v in zip(got,person_detail_rows)):
                        raise ProgramError('全期人员逐指标核算底稿回读不一致',owner='export',kind='check')
        finally:wb.close()
        os.replace(target,path)
    finally:target.unlink(missing_ok=True)


def approve_segmented(out,case,scheme,digest,by):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.commission_chain import execution_profile,basis_contract_digest,ADAPTIVE_MODE
    from bonus_agent.scenarios.identity import scheme_name
    from bonus_agent.adaptive_audit import deep_receipt
    from bonus_agent.infra.atomic import write_text
    from datetime import datetime
    import time
    state=rv.state_of(case);rv.validate_current(out,case)
    if scheme!=scheme_name(state) or not by.strip() or state.get('profile')!=execution_profile(ADAPTIVE_MODE):raise cs.ConfirmError('需要本版正式财务确认，当前程序或方案已变化')
    if state.get('status')!='AWAITING_TOTAL_CONFIRMATION' or rv.receipt_token(state)!=digest or not deep_receipt(state.get('receipts',{}).get('basis_review',{})):raise cs.ConfirmError('没有本版经过各区间深度审核的完整待确认跨期总额')
    try:
        branches=[(r,*replay_branch(out,r)) for r in state['segment_records']]
        basis=combine_basis(branches)
    except (ProgramError,ValueError,OSError) as exc:raise cs.ConfirmError(f'跨期逐项复算失败：{exc}') from exc
    if fingerprint(basis)!=state['basis_digest']:raise cs.ConfirmError('全期金额与各实际规则区间独立复算不一致')
    if state['profile']!=execution_profile(ADAPTIVE_MODE):raise cs.ConfirmError('跨期复算期间执行程序改变，请按新版本重新核验；历史审批保留')
    record={'status':'PASS','scheme':scheme,'digest':state['basis_digest'],'token':digest,'contract':basis_contract_digest(state),
            'identity':state['identity'],'by':by,'at':datetime.now().isoformat(timespec='seconds'),'round':case['rounds'][-1]['n'],
            'segment_approvals':{r['period']:r['basis_digest'] for r in state['segment_records']}}
    state['approval']=record;state['status']='APPROVED';state['checkpoint_at']=time.time()
    case.setdefault('total_confirmations',[]).append(record);cs.save_case(out,case)
    rv.status_update(out,rv.active(rv.load(out)),'APPROVED',case['rounds'][-1]['n'])
    return record


def run_segmented(llm,files,material_files,out,*,scenario,period,segments,ledger,rule_store,old,answers,resume,max_tokens,max_steps,run_budget,on_step,should_stop,by):
    """Use the same real compiler/reviewer/engine for each actual interval.

    One parent approval binds every branch. Child continuation is authorized
    only by that recorded human approval, never by the model or by a target
    amount. Unconfirmed children are not delivered as final parent outputs.
    """
    import time,yaml
    from types import SimpleNamespace
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import AgentResult,Workspace,run_agent,_code_version
    from bonus_agent.auto import Inventory
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME,execution_profile,model_route_profile,basis_contract_digest,prior_approved_basis,approve_fixed,require_execution_version
    from bonus_agent.scenarios.identity import scheme_for_run,scheme_name
    from bonus_agent.commission_export import result_object
    from bonus_agent.extract_rules import Question
    from bonus_agent.recovery import RunBudget
    from bonus_agent.infra.atomic import write_text,publish_staged
    from tempfile import TemporaryDirectory
    from bonus_agent.commission_artifacts import StateProjection
    from bonus_agent.llm import CalculationStopped,LLMError,RunBudgetError
    from bonus_agent.adaptive_audit import deep_receipt,combined_deep_evidence
    if out is None:raise ProgramError('不同规则生效期间需要可恢复的案卷目录',owner='scope_mapping',kind='contract')
    out=Path(out);previous=rv.state_of(old) or {};hashes=cs.fingerprint(files);profile=execution_profile(ADAPTIVE_MODE)
    route=fingerprint(model_route_profile(llm))
    def verify_publication(stage):
        require_execution_version(ADAPTIVE_MODE,llm,profile,route,stage)
        if cs.fingerprint(files)!=hashes:raise ProgramError('跨期计算期间实际输入材料改变，候选报表不发布。',
            owner='scope_mapping',kind='material',details={'failure_code':'publication_source_changed','blocked_without_request':True})
    scheme=scheme_for_run(scenario,previous,resume=resume);scheme_identity={'scheme':scheme} if scheme!=SCHEME else {}
    business_scope=getattr(scenario,'business_scope',{}) or (previous.get('business_scope') or {} if resume else {})
    if previous and resume and business_scope!=(previous.get('business_scope') or {}):
        raise ProgramError('分段核算的所属组织或奖项已变化，请新建案卷，不能覆盖原有规则和审批。',owner='scope_mapping',kind='contract')
    if business_scope:scheme_identity['business_scope']=deepcopy(business_scope)
    identity=fingerprint({'files':hashes,'period':period,'segments':segments,'profile':profile,'model':model_route_profile(llm),'revision':rv.active_id(ledger),**scheme_identity})
    revision=rv.active(ledger);rnd=cs.new_round(old,hashes,out=out);budget=run_budget or RunBudget(llm.usage.prompt_tokens+llm.usage.completion_tokens,max_tokens)
    budget.tighten(max_tokens);budget.bind(llm);started=time.monotonic();u0=vars(llm.usage).copy();steps=[];outputs={};verified_files={};results={};error='';diagnosis={}
    if resume and previous.get('identity')==identity and previous.get('segment_plan')==segments:state=deepcopy(previous)
    else:
        state={'mode':ADAPTIVE_MODE,'profile':profile,'identity':identity,'period':period,'files':hashes,'source_order':[p.name for p in files],
            'rule_store':rule_store,'segment_plan':deepcopy(segments),'segment_records':[], 'segment_questions':{},'questions':[],
            'active_rules':list({v['id']:v for seg in segments for v in seg['rules']}.values()),'revision_id':rv.active_id(ledger),
            'specs':{},'receipts':{},'node_receipts':{},'events':[],'confirmation_version':2,**scheme_identity}
        for segment in segments:
            sid=fingerprint([identity,segment])[:20];state['segment_records'].append({**deepcopy(segment),'id':sid,'relative':f'segments/{sid}','parent_period':period})
    ws=Workspace(llm,Inventory(files,[],[],{}));ws.workflow={'fixed_commission':state};ws.round=rnd['n'];ws.summary=f'{period} 按实际制度生效区间分段、全期人员原值累计核算';ws.report_required=True
    approved=bool(prior_approved_basis(state,old) and rv.approval_matches(state));state['status']='RUNNING'
    questions={q['id']:Question.model_validate(q) for q in state.get('questions',[])}
    if answers is None and (out/'questions.yaml').is_file() and resume:answers=yaml.safe_load((out/'questions.yaml').read_text('utf8')) or []
    cs.apply_answers(list(questions.values()),answers)
    parent_projection=StateProjection(out)
    def checkpoint():
        state['questions']=[q.model_dump(mode='json') for q in questions.values()];state['checkpoint_at']=time.time()
        write_text(out/'commission_checkpoint.json',json.dumps(parent_projection.project(state),ensure_ascii=False,separators=(',',':'),default=str))
    def progress(record,n,step):
        from copy import copy
        step=copy(step);step.tool=f'{record["period"]} / {step.tool}';steps.append(step)
        if on_step:on_step(len(steps),step)
    def collect_questions(record,child_state):
        for raw in child_state.get('questions',[]):
            root_id='seg-'+record['id']+'-'+raw['id'];q={**raw,'id':root_id,'text':f'【规则适用期间 {record["period"]}】'+raw['text']}
            questions[root_id]=Question.model_validate(q);state['segment_questions'][root_id]={'segment':record['id'],'child_id':raw['id']}
    def run_child(record):
        require_execution_version(ADAPTIVE_MODE,llm,profile,route,'进入区间 '+record['period'])
        if should_stop and should_stop():raise CalculationStopped('已手动停止，保留已经完成的区间')
        if problem:=budget.check(llm):raise RunBudgetError(problem)
        if len(steps)>=max_steps:raise ProgramError(f'达到最大步数 {max_steps}，保留已完成的规则区间',owner='scope_mapping',kind='contract')
        child=_branch(out,record);child.mkdir(parents=True,exist_ok=True)
        rules_path=child/'effective_rule_versions.json';write_text(rules_path,json.dumps({'versions':record['rules']},ensure_ascii=False,default=str))
        child_scenario=SimpleNamespace(id=getattr(scenario,'id','sales_commission'),execution=ADAPTIVE_MODE,files=[],rule_store=rules_path,use_memory=getattr(scenario,'use_memory',False),
            memory_store=getattr(scenario,'memory_store',None),memory_requested=getattr(scenario,'memory_requested',None),period_confirmation=getattr(scenario,'period_confirmation',''),award_scheme=scheme_name(state),
            business_scope=deepcopy(business_scope),registered_confirmations=deepcopy(getattr(scenario,'registered_confirmations',{})))
        child_answers=[]
        for qid,link in state['segment_questions'].items():
            q=questions.get(qid)
            if link['segment']==record['id'] and q and q.answer and not q.withdrawn:
                child_answers.append({'id':link['child_id'],'answer':q.answer,'answered_by':q.answered_by,'answered_at':q.answered_at})
        result=run_agent(llm,files,child,scenario=child_scenario,period=record['period'],answers=child_answers,resume=True,max_steps=max_steps-len(steps),
            max_tokens=budget.max_tokens,run_budget=budget,on_step=lambda n,s:progress(record,n,s),should_stop=should_stop,by=by,
            partition_parent_period=period,partition_material_files=material_files)
        child_state=rv.state_of(cs.load_case(child)) or {};collect_questions(record,child_state)
        record.update(status=result.status,last_round=result.round,error=result.error)
        checkpoint()
        return result,child_state
    basis=None;settlement=None
    try:
        if revision and revision.get('status')=='REVISION_PENDING' and any(r['kind'] not in ('rule_change','material_correction') for r in revision.get('requests',[])):
            raise ProgramError('跨区间财务异议需定位到实际生效区间及原规则或材料；当前未提供可自动应用的分段修订合同，历史结果不作为本版交付。',owner='scope_mapping',kind='coverage',details={'failure_code':'segment_revision_scope'})
        branches=[]
        for record in state['segment_records']:
            child=_branch(out,record);child_case=cs.load_case(child);child_state=rv.state_of(child_case) or {}
            if not (child_state.get('basis_digest') and child_state.get('profile')==profile and deep_receipt(child_state.get('receipts',{}).get('basis_review',{}))):
                result,child_state=run_child(record)
                if result.status not in ('AWAITING_TOTAL_CONFIRMATION','APPROVED','OK'):
                    state['status']=result.status;error=result.error;diagnosis=result.failure_context;break
            if child_state.get('basis_digest'):
                record['basis_digest']=child_state['basis_digest'];record['contract_digest']=basis_contract_digest(child_state)
                child_state,p,b=replay_branch(out,record);branches.append((record,child_state,p,b))
                record['status']='BASIS_REVIEWED';checkpoint()
        if len(branches)==len(segments):
            basis=combine_basis(branches);digest=fingerprint(basis)
            if approved and (state.get('basis_digest')!=digest or state['approval'].get('segment_approvals')!={r['period']:r['basis_digest'] for r in state['segment_records']}):
                state.pop('approval',None);approved=False
            state['basis_view']=json.loads(json.dumps(basis,ensure_ascii=False,default=str));state['basis_digest']=digest
            state['receipts']['basis_review']={'status':'PASS','reviewer':'各实际制度区间独立模型+全期精确合并','confidence':'independent_branch_reviews_and_exact_union',
                 'review':'每个实际月键只在适用制度区间计算一次；每段独立深度复核，完整精确资金图合并','segments':[{k:r[k] for k in ('period','basis_digest','contract_digest')} for r in state['segment_records']],
                 'semantic_review':combined_deep_evidence([(r['period'],s['receipts']['basis_review']) for r,s,_,_ in branches],owner='basis_review')}
            with TemporaryDirectory(prefix='.basis_candidate_',dir=out) as directory:
                staged=Path(directory);path=staged/'总额预核算.xlsx';write_combined(path,basis)
                outputs.update(publish_staged(staged,out,{'basis':path},lambda:verify_publication('跨期总额发布'),verified=verified_files))
            if not approved:state['status']='AWAITING_TOTAL_CONFIRMATION';ws.done=True
            else:
                settled=[];person_inputs={}
                for record in state['segment_records']:
                    child=_branch(out,record);child_case=cs.load_case(child);child_state=rv.state_of(child_case)
                    if not rv.approval_matches(child_state):
                        with cs.case_lock(child):
                            child_case=cs.load_case(child);child_state=rv.state_of(child_case)
                            authority={'parent_period':period,'parent_identity':state['identity'],'parent_token':state['approval']['token'],'parent_basis_digest':digest,
                                       'approved_segment_digest':record['basis_digest'],'human':state['approval']['by'],'at':state['approval']['at']}
                            approve_fixed(child,child_case,scheme_name(child_state),rv.receipt_token(child_state),state['approval']['by'],parent_authority=authority)
                    if child_state.get('status')!='OK' or not deep_receipt(child_state.get('receipts',{}).get('settlement_review',{})):
                        result,child_state=run_child(record)
                        if result.status!='OK':state['status']=result.status;error=result.error;diagnosis=result.failure_context;break
                    child_state,p,b,s=replay_branch(out,record,settlement=True)
                    if fingerprint(b)!=record['basis_digest']:raise ProgramError('人员阶段改变已经确认的规则区间总额',owner='roster',kind='balance')
                    settled.append((record,child_state,s));person_inputs[record['period']]=p.inputs;record['status']='OK';checkpoint()
                if len(settled)==len(segments):
                    settlement=combine_settlements(settled,basis,period=period,inputs_by_period=person_inputs)
                    state['receipts']['settlement_review']={'status':'PASS','reviewer':'各规则区间独立深度复核+精确归属累计','review':'逐项目原值归属守恒，实际身份和共同舍入口径经全期累计重验',
                        'semantic_review':combined_deep_evidence([(r['period'],s['receipts']['settlement_review']) for r,s,_ in settled],owner='settlement_review')}
                    if scope:=settlement.get('person_window_proof'):
                        state['receipts']['settlement_review'].update(reviewer='各区间独立复核同一人员合同+全期人员程序双路径精确复算',
                            review='按实际原文全期累计归属后执行一次共同人员计奖、抵扣和舍入合同；不累计任何区间人员实发',person_window_proof=scope,final_digest=fingerprint(settlement))
                    final=result_object(basis,settlement,state);candidate_results={scheme_name(state):{'R0':final}}
                    with TemporaryDirectory(prefix='.result_candidate_',dir=out) as directory:
                        staged=Path(directory)
                        candidate={'excel':staged/'result.xlsx','details':staged/'commission_details.json'}
                        write_combined(candidate['excel'],basis,settlement)
                        write_text(candidate['details'],json.dumps({'basis':basis,'settlement':settlement},ensure_ascii=False,default=str,separators=(',',':')))
                        for name,obj in [('engine_results',{scheme_name(state):{'R0':final.to_dict()}}),('results',cs.digest(candidate_results))]:
                            candidate[name]=staged/(name+'.json');write_text(candidate[name],json.dumps(obj,ensure_ascii=False,default=str))
                        outputs.update(publish_staged(staged,out,candidate,lambda:verify_publication('跨期人员及最终报表发布'),verified=verified_files))
                    results=candidate_results
                    state['status']='OK';ws.done=True
    except CalculationStopped:
        state['status']='STOPPED'
    except (ProgramError,LLMError,RunBudgetError,ValueError,OSError) as exc:
        error=str(exc);state['status']='FAILED';diagnosis={'identified':error,'item':'规则区间及全期合并','missing':'实际期间/全期计算合同或具体报错证据未通过检查','impact':'不发布未完整核验的跨期结果'}
        from bonus_agent.adaptive_recovery import record_stop
        from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
        category='budget' if isinstance(exc,RunBudgetError) else 'provider' if isinstance(exc,LLMError) else 'storage' if isinstance(exc,OSError) else 'contract'
        if isinstance(exc,ProgramError):
            state['adaptive_diagnostic']=exc.diagnostic();guidance=describe_adaptive_failure(state['adaptive_diagnostic']);diagnosis.update(cause=guidance['cause'],missing=guidance['problem'],repair=guidance['repair'])
        record_stop(state,epoch=identity,profile=profile,round_number=rnd['n'],category=category,owner=getattr(exc,'owner','segment_execution'),message=error,details=getattr(exc,'details',{}))
    if state['status']=='RUNNING':state['status']='FAILED';error=error or '规则区间尚未完整验收'
    if error:state['error']=error
    else:state.pop('error',None)
    report={'segments':[{k:r.get(k) for k in ('period','status','basis_digest','error')} for r in state['segment_records']]}
    outcome='FAIL' if error else 'PASS'
    if state['status']=='STOPPED':
        outcome='STOPPED'
        report['reason']='user_request'
    state['events'].append({'round':rnd['n'],'node':'segment_execution','status':outcome,'result':report})
    ws.questions=list(questions.values());pending=[q.model_dump(mode='json') for q in ws.questions if not q.answer and q.blocking and not q.withdrawn];checkpoint()
    usage={k:max(0,getattr(llm.usage,k,0)-u0.get(k,0)) for k in ('calls','prompt_tokens','completion_tokens','cached_tokens')};usage.update(steps=len(steps),secs=round(time.monotonic()-started),budget=budget.snapshot())
    outputs['chain']=out/'commission_chain.json';write_text(outputs['chain'],json.dumps(parent_projection.project(state),ensure_ascii=False,default=str,separators=(',',':')))
    outputs['questions']=out/'questions.yaml';write_text(outputs['questions'],yaml.safe_dump(state['questions'],allow_unicode=True,sort_keys=False))
    rnd.update(period=period,model=llm.name,code=_code_version(),execution_profile=profile,status=state['status'],error=error,usage=usage,failure_context=diagnosis,summary=ws.summary,
               pending=[q['id'] for q in pending],source_inputs=[{'name':p.name,'path':str(p),'hash':hashes[p.name]} for p in files],inputs=[str(p) for p in files],
               outputs=cs.output_manifest(outputs,verified_files),drafts={},digest=cs.digest(results) if results else None,financial_digest=cs.financial_digest(results) if results else None,revision_id=rv.active_id(ledger))
    record=old or {'created':rnd['at'],'rounds':[]};record['rounds'].append(rnd);record['workspace']=cs.snapshot(ws,fixed_projection=parent_projection.project(state));cs.save_round(out,record,outputs)
    rv.status_update(out,revision,state['status'],rnd['n'],basis_digest=state.get('basis_digest'),confirmation_token=rv.receipt_token(state),error=error)
    ar=AgentResult(ws,steps,None,next(iter(results.values()))['R0'] if results else None,error,results=results,outputs=outputs,round=rnd['n'],usage=usage,pending=pending,failure_context=diagnosis)
    return ar
