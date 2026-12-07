"""Physical, exhaustive categorical evidence for a literal two-branch formula.

No domain-specific field IDs or category names are assumed. A source header
must uniquely identify the original condition, the scalar must really read
that source, and every included object must belong to the two literal
classes. Unknown/new states are never treated as a paid/eligible default.
"""
from collections import Counter
from copy import deepcopy
from openpyxl.utils.cell import column_index_from_string
from bonus_core.engine.adaptive import ProgramError


def _labels(definition):
    token=definition.get('condition_token')
    if not token:return None
    for a,b in (('存在未','全部已'),('不符合','符合')):
        names=[]
        for c in definition['conditions']:
            if c.endswith(a+token):names.append(('未' if a=='存在未' else a)+token)
            elif c.endswith(b+token):names.append(('已' if b=='全部已' else b)+token)
            else:break
        if len(names)==2 and len(set(names))==2:return names
    return None


def actual_paired_category_contracts(catalog,scope,metrics,pairs,program):
    from bonus_agent.adaptive_rules import normalized
    if not pairs:return {}
    pop=scope['population'];dataset=pop['dataset'];ds=scope['datasets'][dataset]
    groups=program.prepare_population()[0];result={}
    for rid,definition in pairs.items():
        labels=_labels(definition)
        if labels is None:continue
        token=normalized(definition['condition_token']);headers={token,token+'状态','是否'+token,token+'情况',token+'标记',token+'标识'}
        choices=[]
        for field,spec in ds['fields'].items():
            if spec['kind'] not in ('text','id') or field in pop['keys']:continue
            mid=f'source:{dataset}:{field}';metric=metrics.get(mid,{})
            query=metric.get('expr',{}).get('query',{}) if isinstance(metric.get('expr'),dict) else {}
            if metric.get('type')!='text' or metric.get('owner')!='scope_mapping' or query.get('dataset')!='$project' or query.get('aggregate')!='unique' or query.get('match')!={} or query.get('value')!={'field':field} or set(query)-{'dataset','aggregate','match','value','empty','nulls','duplicates'}:continue
            physical=[]
            for src in ds['sources']:
                column=src['columns'].get(field)
                if isinstance(column,dict):column=column.get('column')
                if not isinstance(column,str):break
                sheet=catalog.sheet(src);raw=sheet.header_values(src)[column_index_from_string(column)-1]
                if raw is None or normalized(raw) not in headers:break
                physical.append({'file':str(sheet.file),'sheet':str(sheet.name),'header_row':src['header_row'],'column':column,'header':str(raw)})
            if not physical or len(physical)!=len(ds['sources']):continue
            values=Counter();unknown=[]
            for key,rows in groups.items():
                observed={r.values[field] for r in rows}
                value=next(iter(observed)) if len(observed)==1 else None
                values[value]+=1
                if value not in labels and len(unknown)<4:unknown.append({'key':list(key),'actual_values':sorted(observed,key=str),'source':str(rows[0].source) if rows else ''})
            choices.append({'metric':mid,'field':field,'true_source':physical,'query':deepcopy(query),'source_categories':labels,
                'actual_domain':[{'value':v,'objects':n} for v,n in sorted(values.items(),key=lambda x:str(x[0]))],
                'actual_objects':len(groups),'exhaustive':bool(groups) and not unknown,'uncovered_examples':unknown,
                'source_conditions':list(definition['conditions']),'rule_id':rid})
        # Do not decide between two real, different source columns by name or
        # coincidentally equal observed values. Ambiguous columns stay in the
        # independently reviewed binding path.
        if len(choices)==1:result[rid]=choices[0]
    return result


def category_pair_branches(definition,actual,metrics,proof):
    if not proof:return None
    mid=proof['metric'];labels=proof['source_categories']
    def index(predicate):
        if not isinstance(predicate,dict) or predicate.get('op') not in ('eq','ne') or len(predicate.get('args',[]))!=2:return None
        a,b=predicate['args'];ref={'ref':mid}
        literal=b if a==ref else a if b==ref else None
        if literal not in labels:return None
        i=labels.index(literal);return i if predicate['op']=='eq' else 1-i
    predicate,yes,no=actual['args'];i=index(predicate)
    if i is None:return None
    if labels!=_labels(definition) or proof['source_conditions']!=definition['conditions'] or metrics.get(mid,{}).get('expr')!={'query':proof['query']}:
        raise ProgramError('实际条件字段与当前原件的已核验来源不一致',kind='coverage')
    if not proof['exhaustive']:
        raise ProgramError('当前项目实际状态存在原文两类以外的值或空白，未覆盖对象不能套用另一类金额公式',kind='material',
            metric=mid,details={'failure_code':'paired_category_uncovered','actual_category_evidence':proof})
    second=None
    # A fail-closed explicit second category guard is also a complete pair.
    # Its null/unknown path is not a third business formula; the current
    # actual source must prove that every object hits one of the two branches.
    if isinstance(no,dict) and no.get('op')=='if':
        args=no.get('args',[])
        if len(args)!=3 or args[2] is not None or index(args[0])!=1-i:
            raise ProgramError('第二个实际状态保护必须明确匹配同一来源的互补类别，未覆盖值不得默认金额',kind='coverage')
        second=args[0];no=args[1]
    condition={'mode':'physical_exhaustive_categories','metric':mid,'predicate':predicate,'true_source_condition':definition['conditions'][i],
        'false_source_condition':definition['conditions'][1-i],'source_rules':[proof['rule_id']],'actual_category_evidence':deepcopy(proof)}
    if second is not None:condition['second_category_guard']=second
    return i,yes,no,condition
