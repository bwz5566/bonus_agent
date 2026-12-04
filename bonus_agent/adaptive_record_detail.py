"""Complete physical-record workpapers from the already verified calculation.

The model may select an actual source key and an actual query occurrence. It
cannot provide record flags, row amounts or a second calculation expression.
Selected and excluded records are independently replayed against the frozen
query evidence and the decimal/rational contexts of the same primary object.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal as D, localcontext
from fractions import Fraction
import json
import math
import re

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError,contract,names,_same


BODY_ROWS=1_048_575
SCHEMA='verified-physical-record-views-v1'


def _record_span(text):
    return bool(re.search(r'逐(?:条|笔|行)|每(?:条|笔|行)|记录明细|行级明细',text) and
                re.search(r'是否(?:计入|纳入|参与|有效)|有效(?:记录|标记)|排除原因|剔除原因|筛选说明',text))


def record_output_rules(rules):
    """Separate actual detail rows in a mixed native output table.

    In particular the same Word/PDF block may contain employee-result,
    calculation-process and lower-record rows. Keep the original quotation,
    plus exact source spans defining only the latter obligation.
    """
    result={}
    for rid,r in rules.items():
        quote=r.get('quote','')
        if r.get('phase')!='export':continue
        parts=[p.strip() for p in re.split(r'\n|[；;]',quote) if p.strip()]
        spans=[p for p in parts if _record_span(p)]
        if not spans and _record_span(quote):spans=[quote]
        if spans:result[rid]={**r,'record_spans':spans}
    return result


def ordinary_output_rules(rules,record_rules=None):
    record_rules=record_rules if record_rules is not None else record_output_rules(rules);result={}
    for rid,r in rules.items():
        if rid not in record_rules:result[rid]=r;continue
        spans=set(record_rules[rid]['record_spans']);quote=r['quote']
        if quote in spans:continue
        remaining=[p.strip() for p in re.split(r'\n|[；;]',quote) if p.strip() and p.strip() not in spans]
        if remaining:result[rid]={**r,'quote':'\n'.join(remaining),'original_output_quote':quote}
    return result


def _expression_children(expr):
    if isinstance(expr,dict) and set(expr)=={'op','args'} and isinstance(expr['args'],list):
        for i,v in enumerate(expr['args']):yield ('args',i),v
    elif isinstance(expr,dict) and set(expr)=={'tier'}:
        t=expr['tier']
        if 'value' in t:yield ('tier','value'),t['value']
        for i,v in enumerate(t.get('selectors',[])):yield ('tier','selectors',i),v


def _query_occurrences(expr,path=()):
    if isinstance(expr,dict) and set(expr)=={'query'}:
        yield path,expr['query'];return  # nested query uses a different row context
    for part,v in _expression_children(expr):yield from _query_occurrences(v,path+part)


def _components(expr):
    result={'value':{'path':[],'expr':expr}}
    def visit(node,path):
        for part,v in _expression_children(node):
            child=path+part
            if isinstance(v,dict):
                result['c'+fingerprint(list(child))[:12]]={'path':list(child),'expr':v}
                visit(v,child)
    visit(expr,());return result


def query_catalog(program):
    entries={}
    main=program.population['dataset']
    for mid,m in program.metrics.items():
        for path,q in _query_occurrences(m['expr']):
            source=q['dataset'];dataset=main if source in ('$project','$population') else source
            if dataset not in program.inputs.datasets:continue
            qid='q'+fingerprint([mid,list(path),q])[:20]
            entries[qid]={'id':qid,'metric':mid,'label':m['label'],'dataset':dataset,'query':deepcopy(q),'path':list(path),'rule_ids':m.get('rules',[]),
                'components':_components(q.get('value'))}
    return entries


def financial_query_metrics(program):
    """Actual funding dependencies, not validation-only row counters."""
    f=program.funding;todo=[f[k] for k in ('total','payable','alloc')]+list(f['destinations']);seen=set()
    while todo:
        mid=todo.pop()
        if mid in seen:continue
        seen.add(mid);todo.extend(program.deps.get(mid,()))
    return seen


def _frozen_members(entry,program,mode):
    """Compare the already executed physical membership; zero is still used.

    This is a cheap source-trace comparison. _view independently replays
    every underlying query and its record contribution in both paths later.
    """
    basis=program._basis;used=set()
    for obj,data in basis['projects'].items():
        event=_event(data['traces'][entry['metric']],entry['query'],basis.get('trace_pool',{}))
        if event:
            used.update((obj,item['source']) for item in event['items'] if mode!='one_value' or item['value']==1)
    return used


def _query_membership_mode(entry):
    q=entry['query']
    return 'one_value' if q['aggregate']=='sum' and _explicit_binary_indicator(q.get('value')) else 'selected'


def _boolean_metric(program,mid):
    declared=program.metrics[mid].get('type')
    if declared:return declared=='bool'
    values=[p['metrics'][mid] for p in program._basis['projects'].values()]
    return bool(values) and all(type(v) is bool for v in values)


def normalize_financial_record_anchor(view,program,entries):
    """Reject an unrelated audit counter as the actual inclusion flag.

    An invalid-status count is a real query, but not proof that its selected
    rows earned a bonus. Correct it only when the actual financial DAG and
    frozen record membership prove a common inclusion set at the same
    record-to-object grain. No amount, sign, or expected answer is consulted.
    Distinct genuine record scopes are not arbitrarily unified.
    """
    if not getattr(program,'_basis',None):return None
    chosen=entries[view['anchor']['query']];financial=financial_query_metrics(program)
    def owner(entry):return fingerprint({'dataset':entry['dataset'],'match':_owner_query(entry['query'])['match']})
    candidates=[e for e in entries.values() if e['dataset']==view['dataset'] and e['metric'] in financial and owner(e)==owner(chosen)
                and not _boolean_metric(program,e['metric'])]
    if not candidates:return None  # existing exact owner/record checks still apply
    membership={e['id']:_frozen_members(e,program,_query_membership_mode(e)) for e in candidates}
    required=set().union(*membership.values());actual=_frozen_members(chosen,program,view['anchor']['mode'])
    if actual==required:return None
    # A single actual query must represent the full used membership. If the
    # financial calculations genuinely use distinct incomparable scopes, a
    # new display formula or an arbitrary choice would be misleading.
    covering=[e for e in candidates if membership[e['id']]==required]
    details={'dataset':view['dataset'],'selected_query':chosen['id'],'selected_metric':chosen['label'],'selected_rows':len(actual),'actual_used_rows':len(required),
             'financial_queries':[{'id':e['id'],'metric':e['label'],'actual_rows':len(membership[e['id']])} for e in candidates]}
    if not covering:raise _failure('真实计奖指标使用了不同记录集合，当前一个计入标记不能代表所有实际计算；需按真实原文明确记录视图的范围','record_detail_anchor_scope',**details)
    validation_only=chosen['metric'] not in financial and _boolean_metric(program,chosen['metric'])
    if not validation_only:
        raise _failure('明细计入查询与真实计奖使用的记录集合不同；不能把部分记录或其他核对查询当成实际计入标记','record_detail_anchor_scope',**details)
    # Prefer an actual record count over a monetary contribution. Equivalent
    # membership has been proven from the actual frozen rows, not values.
    def rank(e):
        q=e['query'];preferred=q['aggregate'] in ('count','count_distinct') or _query_membership_mode(e)=='one_value'
        return (not preferred,e['id'])
    selected=sorted(covering,key=rank)[0];view['anchor']={'query':selected['id'],'mode':_query_membership_mode(selected)}
    return {**details,'corrected_query':selected['id'],'corrected_metric':selected['label'],'proof':'实际资金依赖图与所有真实已使用记录的物理集合一致；原查询仅用于数据合法性/校验'}


def _subject(text):
    s=re.sub(r'\s+','',str(text or ''))
    s=re.sub(r'(?:明细|记录|清单|台账|数据|档案|表|汇总|计算)+$','',s)
    return s if len(s)>=2 else ''


def record_profiles(program,rules):
    entries=query_catalog(program);profiles={};required=defaultdict(list);financial=financial_query_metrics(program)
    for name,ds in program.inputs.datasets.items():
        diag=program.inputs.diagnostics.get(name,{})
        sources=diag.get('sources',[]);actual=[{**v,'funding_dependency':v['metric'] in financial} for v in entries.values() if v['dataset']==name]
        # Use actual physical sheet subjects only for mandatory source matches.
        # A model's invented dataset label cannot discharge an output rule.
        subjects={_subject(s.get('name')) for s in sources};subjects.discard('')
        for rid,r in rules.items():
            quote=re.sub(r'\s+','','\n'.join(r.get('record_spans',[r['quote']])))
            if any(subject in quote for subject in subjects):required[name].append(rid)
        if actual or name in required:
            profiles[name]={'fields':ds.fields,'sources':[{k:s.get(k) for k in ('file','name','header_row','columns','range')} for s in sources],
                'rows':len(ds.rows),'source_exclusions':len(diag.get('excluded',[])),
                'actual_unique_keys':diag.get('grain',{}).get('keys',[]),'queries':actual}
    return profiles,dict(required),entries


def validate_primary_record_obligations(program,obligations):
    """Do not approve a direct-person result missing a necessary source query."""
    required_rules=record_output_rules(obligations)
    if not required_rules:return
    profiles,required,_=record_profiles(program,required_rules)
    for ds,rids in required.items():
        if profiles[ds]['queries']:continue
        subjects={_subject(s.get('name')) for s in profiles[ds]['sources']};subjects.discard('')
        real={rid:r for rid,r in obligations.items() if r.get('phase') in ('project_policy','coefficient_policy','hold_policy') and any(x in r['quote'] for x in subjects)}
        # The direct-person source contract already established all real
        # computations are before approval. An absent record query cannot
        # be repaired by inventing a display-only calculation after approval.
        owner=next((phase for phase in ('project_policy','coefficient_policy','hold_policy') if any(r['phase']==phase for r in real.values())),'project_policy')
        raise ProgramError(f'原文要求核对实际记录集 {ds} 的计入状态，但当前人员直接核算没有任何对应的真实记录查询。不能在报表节点伪造记录标记；请先检查实际层级和计算范围。',
            owner=owner,kind='coverage',dataset=ds,rules=[rid for rid,r in real.items() if r['phase']==owner],details={'failure_code':'record_detail_missing_query',
                'actual_record_output_rules':{rid:required_rules[rid]['record_spans'] for rid in rids},'actual_calculation_rules':{rid:r['quote'] for rid,r in real.items()},'sources':profiles[ds]['sources']})


def _failure(message,code='record_detail_contract',**details):
    return ProgramError(message,owner='export',kind='coverage',details={'failure_code':code,**details})


def missing_record_query_error(dataset,output_rules,profile,obligations):
    """A report cannot create a missing financial query. Trace its producer."""
    subjects={_subject(s.get('name')) for s in profile.get('sources',[])};subjects.discard('')
    real={rid:r for rid,r in obligations.items() if r.get('phase') in ('project_policy','coefficient_policy','hold_policy','roster')
          and any(x in r['quote'] for x in subjects)}
    owners=sorted({r['phase'] for r in real.values()})
    owner=owners[0] if len(owners)==1 else 'export'
    return ProgramError(f'原文要求逐条输出实际记录集 {dataset}，但已核算指标未实际读取；不能由报表伪造计入状态，需回查实际计算依赖。',
        owner=owner,kind='coverage',dataset=dataset,rules=list(real) if len(owners)==1 else list(output_rules),
        details={'failure_code':'record_detail_missing_query','dataset':dataset,'sources':profile.get('sources',[]),
            'actual_record_output_rules':list(output_rules),'actual_calculation_rules':{rid:r['quote'] for rid,r in real.items()},
            'repair_producers':owners,**({'actual_producer':owner} if len(owners)==1 else {})})


def validate_view_specs(specs,program,rules):
    if not isinstance(specs,list) or not specs:raise _failure('实际逐条记录输出要求需要明细视图，不能只挂在汇总或追溯章节')
    profiles,required,entries=record_profiles(program,rules);covered=defaultdict(set);seen=set();datasets=set()
    for name,rids in required.items():
        if not profiles[name]['queries']:
            raise _failure(f'原文要求逐条输出 {name}，但实际已核算指标没有读取该记录集，不能编造计入状态。需核对原计算节点是否漏掉真实计算义务。',
                'record_detail_missing_query',dataset=name,rules=rids,sources=profiles[name]['sources'])
    for view in specs:
        contract(view,required=('id','label','dataset','record_keys','anchor','columns','rules'),label='记录明细视图',owner='export')
        ident,ds=view['id'],view['dataset']
        if not isinstance(ident,str) or not ident.strip() or ident in seen or not isinstance(view['label'],str) or not view['label'].strip():raise _failure('明细视图名称或ID无效/重复')
        seen.add(ident)
        if not isinstance(ds,str) or ds not in profiles or ds in datasets:raise _failure(f'实际记录数据集 {ds!r} 不存在、未用于计算或重复建视图',dataset=ds,available=list(profiles))
        datasets.add(ds)
        keys=names(view['record_keys'],'实际记录唯一键','export')
        if not set(keys)<=set(program.inputs.datasets[ds].fields):raise _failure('记录唯一键必须是该实际明细表的物理绑定字段',dataset=ds,actual_fields=list(program.inputs.datasets[ds].fields),record_keys=keys)
        actual_keys={}
        for row in program.inputs.datasets[ds].rows:
            value=tuple(row.values[k] for k in keys)
            if any(v in (None,'') for v in value) or value in actual_keys:
                raise _failure(f'明细记录键 {value} 为空或重复，不能按此键逐条核对。', 'record_detail_grain',dataset=ds,record_keys=keys,actual_source=row.source,other_source=actual_keys.get(value))
            actual_keys[value]=row.source
        a=contract(view['anchor'],required=('query','mode'),label='实际计入查询',owner='export');entry=entries.get(a['query']) if isinstance(a['query'],str) else None
        if not entry or entry['dataset']!=ds or a['mode'] not in ('selected','one_value'):
            raise _failure('计入状态只能引用当前已核算的真实本记录集查询；不得生成报表专用公式',dataset=ds,actual_queries=[v['id'] for v in profiles[ds]['queries']])
        if a['mode']=='one_value' and entry['query']['aggregate']!='sum':raise _failure('0/1计入模式必须引用实际0/1求和查询',dataset=ds,query=a['query'])
        if a['mode']=='selected' and entry['query']['aggregate']=='sum' and _explicit_binary_indicator(entry['query'].get('value')):
            raise _failure('此实际查询是条件成立记1、不成立记0的计数，必须选择one_value；不能把返回0的行标成已计入',dataset=ds,query=a['query'])
        normalize_financial_record_anchor(view,program,entries)
        if not isinstance(view['columns'],list):raise _failure('记录指标列需为列表')
        labels=set()
        for col in view['columns']:
            contract(col,required=('label','query','component'),label='实际行指标列',owner='export');entry=entries.get(col['query']) if isinstance(col['query'],str) else None
            if not isinstance(col['label'],str) or not col['label'].strip() or col['label'] in labels or not entry or entry['dataset']!=ds or not isinstance(col['component'],str) or col['component'] not in entry['components']:
                raise _failure('记录指标列只能引用该数据集真实查询值或已存在表达式子项，且列名不能重复',dataset=ds,column=col)
            labels.add(col['label'])
        refs=names(view['rules'],'逐条记录输出原文','export')
        if not set(refs)<=set(rules):raise _failure('记录明细引用了不存在或不属于逐条明细输出的规则',dataset=ds,rules=refs)
        covered[ds].update(refs)
    missing={ds:sorted(set(rids)-covered[ds]) for ds,rids in required.items() if not set(rids)<=covered[ds]}
    uncovered=set(rules)-set().union(*covered.values())
    if missing or uncovered:raise _failure('实际原文要求的每个记录集都必须输出；不能只选择其中一张明细表',missing_datasets=missing,missing_rules=sorted(uncovered))
    return entries


def _explicit_binary_indicator(expr):
    if not isinstance(expr,dict) or expr.get('op')!='if':return False
    def leaf(x):
        if isinstance(x,dict) and set(x)=={'num'}:
            try:x=D(str(x['num']))
            except Exception:return set()
        if type(x) is not bool and isinstance(x,(int,float,D)) and x in (0,1):return {int(x)}
        if isinstance(x,dict) and x.get('op')=='if':
            a,b=leaf(x['args'][1]),leaf(x['args'][2]);return a|b if a and b else set()
        return set()
    return leaf(expr)=={0,1}


def _local_context(ctx,row=None):return replace(ctx,row=row,trace=None)


def _path_status(program,root,path,ctx,*,exact=False):
    """Respect real lazy branches. Never execute an unused branch to report it."""
    node=root;i=0
    while i<len(path):
        if isinstance(node,dict) and node.get('op') in ('if','and','or','coalesce') and path[i]=='args' and i+1<len(path):
            ix=path[i+1];args=node['args'];op=node['op'];guard=None
            if op=='if' and ix in (1,2):
                cond=program.eval(args[0],ctx,exact=exact)
                if (ix==1)!=cond:guard=(args[0],cond)
            elif op in ('and','or','coalesce'):
                for prior in args[:ix]:
                    v=program.eval(prior,ctx,exact=exact)
                    if (op=='and' and not v) or (op=='or' and v) or (op=='coalesce' and v is not None):guard=(prior,v);break
            if guard is not None:return False,None,guard
        node=node[path[i]];i+=1
    return True,node,None


def _display(v):
    if v is None:return '空值'
    if type(v) is bool:return '是' if v else '否'
    return str(v)


def _operand(program,expr,ctx,fields):
    val=program.eval(expr,ctx)
    if isinstance(expr,dict) and set(expr)=={'field'}:label=fields.get(expr['field'],{}).get('label',expr['field'])
    elif isinstance(expr,dict) and set(expr)=={'ref'}:label=program.metrics[expr['ref']]['label']
    elif isinstance(expr,dict) and set(expr)=={'key'}:label=expr['key']
    elif isinstance(expr,dict):label=json.dumps(expr,ensure_ascii=False,default=str,separators=(',',':'))[:300]
    else:return _display(val)
    return f'{label}（实际 {_display(val)}）'


def _predicate_reason(program,expr,ctx,fields):
    if isinstance(expr,dict) and set(expr)=={'op','args'}:
        op=expr['op'];a=expr['args']
        if op in ('and','or'):
            parts=[]
            for x in a:
                if not program.eval(x,ctx):
                    parts.append(_predicate_reason(program,x,ctx,fields))
                    if op=='and':break
            if parts:return '；'.join(parts)
        if op in ('eq','ne','lt','le','gt','ge'):
            required={'eq':'等于','ne':'不等于','lt':'小于','le':'不超过','gt':'大于','ge':'不小于'}[op]
            return f'{_operand(program,a[0],ctx,fields)} 不满足要求：{required} {_operand(program,a[1],ctx,fields)}'
        if op=='in_period':return f'{_operand(program,a[0],ctx,fields)} 不属于实际核算期 {program.period.label}'
        if op=='in':return f'{_operand(program,a[0],ctx,fields)} 不在实际允许值 {[program.eval(x,ctx) for x in a[1:]]}'
    return f'实际筛选条件 {_operand(program,expr,ctx,fields)} 未通过'


def _owner_query(q):
    """An explicit conjunctive record-to-object equality is also a join."""
    result={k:deepcopy(v) for k,v in q.items() if k!='where'}
    def contextual(expr):
        if isinstance(expr,dict):return set(expr) in ({'key'},{'ref'}) or any(contextual(v) for v in expr.values())
        if isinstance(expr,list):return any(contextual(v) for v in expr)
        return False
    # Constant status/date predicates are record filters, not ownership.
    # Preserve the actual employee association even for rejected records.
    match=result['match']={f:e for f,e in result['match'].items() if contextual(e)}
    def terms(expr):
        if isinstance(expr,dict) and expr.get('op')=='and':
            for x in expr['args']:yield from terms(x)
        else:yield expr
    for t in terms(q.get('where')):
        if not isinstance(t,dict) or t.get('op')!='eq' or len(t.get('args',[]))!=2:continue
        a,b=t['args']
        for left,right in ((a,b),(b,a)):
            if isinstance(left,dict) and set(left)=={'field'} and isinstance(right,dict) and set(right) in ({'key'},{'ref'}):match.setdefault(left['field'],right)
    return result


def _event(events,q,pool):
    candidates=[]
    for ev in events:
        if ev['kind']=='query_ref':ev=pool[ev['id']]
        if ev['kind']=='query' and ev['query']==q:candidates.append(ev)
    if candidates and any(fingerprint(x)!=fingerprint(candidates[0]) for x in candidates[1:]):raise _failure('同一查询真实执行值存在不一致，不能将不同记录上下文合成一个标记','record_detail_grain')
    return candidates[0] if candidates else None


def _checked_event(program,basis,entry,obj,dc,fc):
    q=entry['query'];old=_event(basis['projects'][obj]['traces'][entry['metric']],q,basis.get('trace_pool',{}))
    if old is None:
        root=program.metrics[entry['metric']]['expr'];active,_,guard=_path_status(program,root,entry['path'],dc)
        exactive,_,_= _path_status(program,root,entry['path'],fc,exact=True)
        if active or exactive!=active:raise _failure('实际核算查询缺少完整执行回执，不能从报表推断是否计入','record_detail_missing_query',metric=entry['metric'],object=obj,query=entry['id'])
        return None,guard
    dtrace=[];ftrace=[];dv=program.query(q,replace(dc,trace=dtrace));fv=program.query(q,replace(fc,trace=ftrace),exact=True)
    dt=_event(dtrace,q,{});ft=_event(ftrace,q,{})
    if not dt or not ft or dt['rows']!=old['rows'] or ft['rows']!=old['rows'] or not _same(dv,old['result']) or not _same(fv,old['result']):
        raise _failure('记录计入集合或实际查询值与冻结计算回执不一致','record_detail_arithmetic',metric=entry['metric'],object=obj,query=entry['id'])
    di,fi,oi=dt['items'],ft['items'],old['items']
    if len(di)!=len(fi) or len(di)!=len(oi) or any(a['source']!=b['source'] or a['source']!=c['source'] or not _same(a['value'],b['value']) or not _same(a['value'],c['value']) for a,b,c in zip(di,fi,oi)):
        raise _failure('逐记录原始贡献与实际两条计算路径不一致','record_detail_arithmetic',metric=entry['metric'],object=obj)
    return old,None


def _physical_exclusions(catalog,program,dataset):
    from openpyxl.utils import column_index_from_string,get_column_letter
    diag=program.inputs.diagnostics.get(dataset,{});result=[]
    fields=program.inputs.datasets[dataset].fields
    for item in diag.get('excluded',[]):
        where=item['where'];prefix,sep,n=where.rpartition('!')
        sources=diag.get('sources',[]);view=item.get('source_view');projection=item.get('projection_column')
        matches=[s for s in sources if prefix==f'{s["file"]}/{s["name"]}']
        if type(view) is int:
            matches=[sources[view]] if 0<=view<len(sources) and sources[view] in matches else []
        nr=item.get('physical_row') if type(view) is int else int(n) if n.isdigit() else None
        if not sep or not isinstance(nr,int) or (projection+str(nr) if projection else str(nr))!=n or not matches or catalog is None:
            raise _failure('实际绑定时排除的物理行缺少可核对原始坐标，不能遗漏或编造明细','record_detail_grain',dataset=dataset,source=where)
        local=[s for s in matches if s['range'][0]<=nr<=s['range'][1]] or matches
        if any(s['columns']!=local[0]['columns'] for s in local):raise _failure('排除物理行对应多个不同字段绑定，需准确定位来源',dataset=dataset,source=where)
        src=local[0];sheet=catalog.sheets[src['sheet']];raw={};cells={}
        def take(field,col):
            ci=column_index_from_string(col)
            merge='group' if fields[field]['kind'] in ('id','text','date','month') else None
            ar,ac=sheet.merge_anchor(nr,ci,group_only=True) if merge else (nr,ci)
            # Excluded records are displayed as original evidence only.
            # Do not turn an unused formula/error into a required amount.
            raw[field]=sheet.preview_cell(nr,ci,display=True,merge=merge) if ci<=len(sheet.rows[nr-1]) else None
            cells[field]=f'{prefix}!{get_column_letter(ac)}{ar}'
        for field,col in src['columns'].items():take(field,col)
        for field,proof in src.get('actual_constant_fields',{}).items():raw[field]=proof['value'];cells[field]=proof['source']
        if u:=src.get('unpivot'):
            pivot=next((p for p in u['actual_columns'] if p['column']==projection),None)
            if not pivot:raise _failure('已排除宽表记录缺少真实展开列及表头凭据','record_detail_grain',dataset=dataset,source=where)
            raw[u['label']]=pivot['label'];cells[u['label']]=pivot['header_source']
            take(u['value'],projection)
        result.append({'source':where,'fields':raw,'cells':cells,'reason':'原始来源绑定排除：'+str(item['reason'])})
    return result


def _view(program,basis,spec,entries,catalog,ordinal):
    ds=spec['dataset'];dataset=program.inputs.datasets[ds];fields=dataset.fields;anchor=entries[spec['anchor']['query']];q=anchor['query']
    available=[v for v in entries.values() if v['dataset']==ds];columns=deepcopy(spec['columns']);labels={c['label'] for c in columns};explicit_qs={c['query'] for c in columns}
    bysource={row.source:row for row in dataset.rows}
    if len(bysource)!=len(dataset.rows):raise _failure('同一物理来源在记录集合重复','record_detail_grain',dataset=ds)
    owners=defaultdict(list);proof={};events={};join=_owner_query(q);contexts=program._contexts
    for obj,(dc,fc) in contexts.items():
        dm=[r.source for r,_ in program.selected_rows(join,dc)];fm=[r.source for r,_ in program.selected_rows(join,fc,exact=True)]
        if dm!=fm:raise _failure('实际明细关联在精确路径之间不一致','record_detail_arithmetic',dataset=ds,object=obj)
        for source in dm:owners[source].append(obj)
        old,guard=_checked_event(program,basis,anchor,obj,dc,fc);events[(anchor['id'],obj)]=(old,guard,{i['source']:i['value'] for i in old['items']} if old else {})
        values=events[(anchor['id'],obj)][2]
        if not set(values)<=set(dm):raise _failure('计入记录不属于实际关联出的主对象','record_detail_arithmetic',dataset=ds,object=obj)
        if old and spec['anchor']['mode']=='one_value':
            if any(type(v) is bool or v not in (0,1) for v in values.values()) or not _same(sum(values.values(),D(0)),old['result']):raise _failure('实际计入表达式不是每条0/1，不能把金额或权重误作计入标记',dataset=ds,object=obj,query=anchor['id'])
        if old and q['aggregate']=='count_distinct' and len(set(values.values()))!=len(values):raise _failure('实际去重计数并非逐条唯一记录计数，不能任意选择代表记录','record_detail_grain',dataset=ds,object=obj)
        proof[obj]={'matched':len(dm),'selected':sum(v==1 for v in values.values()) if spec['anchor']['mode']=='one_value' else len(values),'query_result':old['result'] if old else None}
    for source,objs in owners.items():
        if len(objs)!=1:raise _failure(f'物理记录 {source} 对应多个实际主对象，不能伪造单一计入状态。请选择真正的记录归属查询。','record_detail_grain',dataset=ds,actual_source=source,objects=objs[:8])
    multi_context=[]
    for e in available:
        # A second indicator can read the very same record globally or by
        # another grain. Only project-context-compatible queries can become
        # scalar columns; other actual uses remain in the complete query
        # trace. Do not silently grab the first result for multiple objects.
        mismatches=[]
        for obj,(dc,fc) in contexts.items():
            ek=(e['id'],obj)
            if ek not in events:
                old,g=_checked_event(program,basis,e,obj,dc,fc);events[ek]=(old,g,{i['source']:i['value'] for i in old['items']} if old else {})
            for source in events[ek][2]:
                if owners.get(source)!=[obj] and len(mismatches)<5:mismatches.append({'source':source,'query_object':obj,'record_owner':owners.get(source,[])})
        if mismatches:
            if e['id'] in explicit_qs:raise _failure('实际行指标使用另一主对象粒度或多个上下文，不能把同一记录的多个实际值作为一个单值输出','record_detail_grain',dataset=ds,query=e['id'],actual_uses=mismatches)
            multi_context.append({'query':e['id'],'metric':e['metric'],'actual_uses':mismatches,'reason':'不同粒度的实际查询值保留在完整计算查询，不伪造成单记录标量'});continue
        if any(c['query']==e['id'] and c['component']=='value' for c in columns):continue
        label=f'{e["label"]}·行贡献[{e["id"]}]'
        if label in labels:raise _failure('明细列标签与实际自动行贡献重复',dataset=ds,column=label)
        columns.append({'label':label,'query':e['id'],'component':'value'});labels.add(label)
    results=[];used_counts=defaultdict(int)
    for row in dataset.rows:
        obj=owners[row.source][0] if owners[row.source] else None;values={c['label']:None for c in columns};included=False
        reason='当前实际关联未找到主对象：'+str({f:row.values.get(f) for f in join['match']})
        if obj is not None:
            dc,fc=contexts[obj];drow=_local_context(dc,row);frow=_local_context(fc,row)
            old,guard,items=events[(anchor['id'],obj)]
            if old is None:
                reason='所属主对象实际未执行该查询：'+(_operand(program,guard[0],dc,fields)+f'，分支结果 {_display(guard[1])}' if guard else '该实际条件分支未使用')
            elif row.source not in items:
                if row.source in old['rows']:reason='实际查询命中，但求值为空，按已授权空值忽略规则未计入'
                else:
                    failed=[]
                    for f,expr in q['match'].items():
                        expected=program.eval(expr,dc);exact=program.eval(expr,fc,exact=True)
                        if (row.values[f]==expected)!=(row.values[f]==exact):raise _failure('实际记录关联值独立核对不一致','record_detail_arithmetic',actual_source=row.source)
                        if row.values[f]!=expected:failed.append(f'{fields[f].get("label",f)}（实际 {_display(row.values[f])}）不满足实际关联/筛选值 {_display(expected)}')
                    if failed:reason='；'.join(failed)
                    else:
                        if 'where' not in q or program.eval(q['where'],drow) or program.eval(q['where'],frow,exact=True):raise _failure('实际关联行既未计入也无法由真实筛选条件解释','record_detail_arithmetic',dataset=ds,actual_source=row.source)
                        reason=_predicate_reason(program,q['where'],drow,fields)
            elif spec['anchor']['mode']=='one_value' and items[row.source]==0:
                reason='实际逐记录计入表达式为0；未计入。'
                val=q.get('value',{})
                if isinstance(val,dict) and val.get('op')=='if' and not program.eval(val['args'][0],drow):reason+=' '+_predicate_reason(program,val['args'][0],drow,fields)
            else:included=True;used_counts[obj]+=1;reason='符合实际关联及筛选条件，已计入 '+anchor['label']
            for col in columns:
                e=entries[col['query']];ek=(e['id'],obj)
                old,_,items=events[ek]
                if row.source not in items:continue  # not evaluated/used by this actual query
                if col['component']=='value':values[col['label']]=1 if e['query']['aggregate'] in ('count','exists') else items[row.source];continue
                path=e['components'][col['component']]['path'];expr=e['query']['value']
                ok,x,_=_path_status(program,expr,path,drow);fok,fx,_=_path_status(program,expr,path,frow,exact=True)
                if ok!=fok:raise _failure('真实行内表达式分支独立核对不一致','record_detail_arithmetic',actual_source=row.source)
                if ok:
                    dv=program.eval(x,drow);fv=program.eval(fx,frow,exact=True)
                    if not _same(dv,fv):raise _failure('实际行指标精确复算不一致','record_detail_arithmetic',actual_source=row.source,column=col['label'])
                    values[col['label']]=dv
        elif q['dataset'] in ('$project','$population'):
            from bonus_core.engine.adaptive import Context
            ctx=Context(row=row)
            # Primary exclusions have their actual physical population predicate.
            if not program.eval(program.population['where'],ctx):reason='主对象范围排除：'+_predicate_reason(program,program.population['where'],ctx,fields)
        results.append({'source':row.source,'record_key':[row.values[k] for k in spec['record_keys']],'object':obj,'included':included,'reason':reason,
                        'fields':row.values,'cells':row.cells,'values':values})
    for ex in _physical_exclusions(catalog,program,ds):
        results.append({**ex,'record_key':[ex['fields'].get(k) for k in spec['record_keys']],'object':None,'included':False,'values':{c['label']:None for c in columns},'source_excluded':True})
    if any(used_counts[obj]!=p['selected'] for obj,p in proof.items()) or len({v['source'] for v in results})!=len(results):raise _failure('完整物理记录标记与实际冻结查询选择数或来源唯一性不闭合','record_detail_arithmetic',dataset=ds)
    pages=max(1,(len(results)+BODY_ROWS-1)//BODY_ROWS);sheets=[f'记录明细{ordinal}'+(f'_{i+1}' if pages>1 else '') for i in range(pages)]
    return {'id':spec['id'],'label':spec['label'],'dataset':ds,'record_keys':spec['record_keys'],'anchor':spec['anchor'],'rules':spec['rules'],
            'columns':columns,'fields':fields,'sheets':sheets,'rows':results,'other_query_contexts':multi_context,'checks':{'physical_records':len(results),'normalized_records':len(dataset.rows),
                 'source_excluded':len(results)-len(dataset.rows),'included':sum(r['included'] for r in results),'per_object':proof,'row_digest':fingerprint(results)}}


def build_record_details(program,basis,specs,rules,*,catalog=None):
    if program is None or not hasattr(program,'_contexts') or set(program._contexts)!=set(basis['projects']):
        raise _failure('缺少本次已冻结项目的真实计算上下文，不能凭报表名称推算记录状态','record_detail_missing_query')
    entries=validate_view_specs(specs,program,rules)
    with localcontext() as c:
        c.prec=40
        views=[_view(program,basis,s,entries,catalog,i) for i,s in enumerate(specs,1)]
    payload={'schema':SCHEMA,'contract_digest':fingerprint(specs),'views':views}
    return {**payload,'digest':fingerprint(payload)}


def verify_record_details(details,specs):
    if not isinstance(details,dict) or details.get('schema')!=SCHEMA or details.get('contract_digest')!=fingerprint(specs) or details.get('digest')!=fingerprint({k:v for k,v in details.items() if k!='digest'}):
        raise _failure('逐条记录报表缺少本次真实执行及完整物理行回执','record_detail_missing_query')
    if [v['id'] for v in details['views']]!=[s['id'] for s in specs]:raise _failure('实际明细视图与审核后的输出合同不一致')
    for view in details['views']:
        if view['checks']['physical_records']!=len(view['rows']) or view['checks']['row_digest']!=fingerprint(view['rows']):raise _failure('逐条记录输出证据数量/指纹不一致')
    return details


def _excel_detail_value(v):
    if isinstance(v,D):
        f=float(v)
        return v if math.isfinite(f) and D(format(f,'.15g'))==v else str(v)
    if isinstance(v,Fraction):return str(v)
    if type(v) is int and len(str(abs(v)))>15:return str(v)
    if isinstance(v,(dict,list,tuple)):v=json.dumps(v,ensure_ascii=False,default=str,separators=(',',':'))
    if isinstance(v,str) and len(v)>32760:raise _failure('实际记录来源或说明超过Excel单格容量；不能截断后声称完整输出','record_detail_export')
    return v


def workbook_record_pages(details):
    for view in details['views']:
        fs=list(view['fields']);cols=[c['label'] for c in view['columns']]
        headers=['物理来源','实际记录唯一键','所属主对象键','是否计入','计入/排除原因']+['原始:'+view['fields'][f].get('label',f)+' ['+f+']' for f in fs]+['计算:'+c for c in cols]
        if len(headers)>16384:raise _failure('实际逐条记录明细列超出Excel容量，不能删列放行','record_detail_export')
        for i,sheet in enumerate(view['sheets']):
            rows=[]
            for r in view['rows'][i*BODY_ROWS:(i+1)*BODY_ROWS]:
                raw=[r['source'],r['record_key'],r['object'],r['included'],r['reason']]+[r['fields'].get(f) for f in fs]+[r['values'][c] for c in cols]
                rows.append([_excel_detail_value(v) for v in raw])
            yield sheet,headers,rows


def record_cell_equal(actual,expected):
    if expected is None:return actual in (None,'')
    if isinstance(expected,D):
        if actual is None or type(actual) is bool:return False
        try:return D(str(actual))==expected
        except Exception:return False
    if type(expected) is bool:return type(actual) is bool and actual==expected
    if isinstance(expected,datetime):return actual==expected
    if isinstance(expected,date) and isinstance(actual,datetime):return actual.date()==expected
    return actual==expected
