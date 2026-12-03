"""Executable names are constrained by the actual bound record grain.

A model's proposed identifier is not a declaration of a new primary key.
Only independently compiled, per-object scalar source attributes may repair an
unqualified key reference. All other record attributes retain their row scope.
The calculation engine remains the authority for expressions and coverage.
"""
from __future__ import annotations

from copy import deepcopy

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def build_symbol_contract(scope, program, attributes):
    population=scope['population'];dataset=population['dataset']
    keys=list(population['keys']);fields=scope['datasets'][dataset]['fields']
    groups,_=program.prepare_population()
    scalars={};row_only={}
    for field,spec in fields.items():
        if field in keys:continue
        name=f'source:{dataset}:{field}';metric=attributes.get(name)
        varying=0;example=None
        for key,rows in groups.items():
            if not rows:continue
            first=rows[0]
            other=next((r for r in rows[1:] if r.values[field]!=first.values[field]),None)
            if other is None:continue
            varying+=1
            if example is None:
                example={'primary_key':dict(zip(keys,map(str,key))),
                         'records':[{'value':str(r.values[field]),'source':str(r.source)} for r in (first,other)]}
        query=(metric or {}).get('expr',{}).get('query',{})
        # These are the real compiled source attributes from the physical
        # population probe, never a model-proposed "unique" aggregate.
        if (metric and metric.get('owner')=='scope_mapping' and not varying
                and query.get('dataset')=='$project' and query.get('aggregate')=='unique'
                and query.get('match')=={} and query.get('value')=={'field':field}
                and not query.get('where')):
            scalars[field]={'ref':name,'expr_digest':fingerprint(metric['expr'])}
        else:
            row_only[field]={'label':spec.get('label',field),'type':spec['kind'],
                             'varying_objects':varying,'reason':'multiple_values' if varying else 'no_proven_scalar'}
            if example is not None:row_only[field]['example']=example
    return {'dataset':dataset,'primary_keys':keys,'object_count':len(groups),'scalar_attributes':scalars,'row_only':row_only}


def compact_symbol_contract(contract):
    return {'primary_keys':contract['primary_keys'],
            'verified_scalar_refs':{k:v['ref'] for k,v in contract['scalar_attributes'].items()},
            'raw_row_fields_not_primary_keys':list(contract['row_only']),
            'scopes':{'key':'仅当前主对象实际键，不是任意列名',
                      'ref':'已编译指标，包括程序实际证明的唯一源属性',
                      'field':'仅当前行或query.value/where所查真实数据集的字段',
                      '$project':'当前对象通过筛选的原始记录，不是全体对象',
                      '$population':'全体通过主集合筛选的原始记录，按真实条件聚合',
                      'physical_dataset':'对应原始绑定表内真实记录；关联键使用实际字段，匹配值使用外层可见符号'}}


def normalize_key_references(fragment, contract, available_metrics, *, owner, rules=()):
    """Atomically replace only physically proved equivalent scalar symbols.

    A varying or unbound raw field is a pre-review compile error and needs a
    different expression/query, not a new primary key or an arbitrary value.
    References elsewhere in the fragment (including formula symbol bindings)
    are rewritten together so that formula coverage cannot be fabricated.
    """
    if not contract:return []
    keys=contract['primary_keys'];changes=[];candidate=deepcopy(fragment)
    def visit(node,path,metric,source_rules):
        if isinstance(node,dict):
            if set(node)=={'key'}:
                name=node['key']
                if isinstance(name,str) and name in keys:return
                scalar=contract['scalar_attributes'].get(name) if isinstance(name,str) else None
                available=available_metrics.get(scalar['ref']) if scalar else None
                if available and fingerprint(available.get('expr'))==scalar['expr_digest']:
                    before=deepcopy(node);node.clear();node['ref']=scalar['ref']
                    changes.append({'path':path,'from':before,'to':deepcopy(node)})
                    return
                proof=contract['row_only'].get(name) if isinstance(name,str) else None
                if proof and proof['varying_objects']:
                    cause=(f"字段 {name} 在 {proof['varying_objects']} 个实际对象内有多个值；"
                           '不得当成一个主对象键或任意挑选一行。')
                elif proof or scalar:
                    cause=f'字段 {name} 不是主对象键，当前依赖中也没有可证明等价的唯一标量。'
                else:cause=f'符号 {name} 不在实际主对象键或已经核验的原始列中。'
                raise ProgramError(cause,owner=owner,kind='contract',dataset=contract['dataset'],metric=metric,
                    rules=source_rules or rules,details={'failure_code':'typed_symbol_scope','actual_symbol':deepcopy(node),
                        'expression_path':path,'actual_primary_keys':keys,'raw_field_evidence':proof,
                        'available_scalar_refs':{k:v['ref'] for k,v in contract['scalar_attributes'].items()
                            if v['ref'] in available_metrics},
                        'scope_contract':compact_symbol_contract(contract)['scopes'],
                        'action':'核对本组真实关联维度及逐行/分组语义。使用对应实际表字段、筛选条件和正确范围聚合；不要扩充主键、改名冒充已有指标或猜一个值。'})
            for k,v in node.items():visit(v,[*path,k],metric,source_rules)
        elif isinstance(node,list):
            for i,v in enumerate(node):visit(v,[*path,i],metric,source_rules)
    for name,metric in candidate.get('metrics',{}).items():
        visit(metric['expr'],['metrics',name,'expr'],name,metric.get('rules'))
    for i,check in enumerate(candidate.get('checks',[])):
        visit(check['expr'],['checks',i,'expr'],check.get('id'),check.get('rules'))
    for rid,binding in candidate.get('formula_bindings',{}).items():
        visit(binding.get('symbols',{}),['formula_bindings',rid,'symbols'],binding.get('target'),[rid])
    if changes:fragment.clear();fragment.update(candidate)
    return changes


def typed_repair_context(fragment, diagnostic, data):
    """A bounded technical diagnosis packet, not a second full group review."""
    metric=diagnostic.get('metric');metrics=fragment.get('metrics',{})
    start=metrics.get(metric)
    if start is None:
        start=next((c for c in fragment.get('checks',[]) if c.get('id')==metric),{})
    datasets={diagnostic.get('dataset')};refs=set()
    def collect(expr):
        if isinstance(expr,dict):
            if set(expr)=={'ref'} and isinstance(expr['ref'],str):refs.add(expr['ref'])
            if set(expr)=={'query'} and isinstance(expr['query'],dict):datasets.add(expr['query'].get('dataset'))
            for x in expr.values():collect(x)
        elif isinstance(expr,list):
            for x in expr:collect(x)
    collect(start.get('expr',{}));local={}
    # Include only actual immediate dependencies of the failed expression.
    for name in list(refs):
        if name in metrics:local[name]=metrics[name];collect(metrics[name]['expr'])
    contracts=data.get('data_contracts',{})
    return {'actual_program_error':diagnostic,'failed_metric_or_check':start,'local_references':local,
            'actual_group':data.get('group',{}),'source_rules':data.get('rules',{}),
            'actual_symbol_scope':data.get('actual_symbol_scope',{}),
            'actual_data_contracts':{k:v for k,v in contracts.items() if k in datasets},
            'available_referenced_metrics':{k:v for k,v in data.get('available_metrics',{}).items() if k in refs},
            'note':'只诊断当前实际作用域。此处不做金额裁决、修改原文或代替独立复核；正式候选还须由编制者提交并通过程序及独立财务审核。'}
