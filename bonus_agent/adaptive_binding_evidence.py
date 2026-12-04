"""Executable physical-source obligations shared by all ingestion stages.

The accepted unit is a *proved source binding*, not a model's clause ID on
an unrelated component.  Complete literal source directions may be derived
from the original text; uncertain prose stays with the normal model/review
contract.  Nothing here supplies an amount, default value or financial answer.
"""
from __future__ import annotations

from copy import deepcopy
import re

from openpyxl.utils.cell import column_index_from_string

from bonus_agent.adaptive_rules import normalized
from bonus_core.engine.adaptive import ProgramError


_LABEL = r'[A-Za-z\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]{0,48}'
_QUOTED = r'(?:「[^」]+」|“[^”]+”|"[^"]+")'
_NAME = r'(?:' + _QUOTED + '|' + _LABEL + ')'
_PERIOD = r'(?:当月|本月|本期|所属月份|项目月)'
_MAIN = r'(?:销售单|销售明细|订单明细|订单|交易明细|主表|主业务明细|原始明细)'
_ENTITY = r'(?:项目|合同|订单|主对象|交易|员工|人员)'
_COUNTS = {'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}
EFFECTS = frozenset(('primary_field_origin','reference_object_keys','preserve_source_null'))


def _name(s):
    return normalized(s).strip('「」“”"')


def source_binding_demand(quote):
    """Recognise only a complete, literal physical binding direction.

    The source name, physical heading, period qualifier and declared key
    count all come from the actual quote.  Do not strip an exception or a
    second operation to manufacture a recognized obligation.
    """
    q = re.sub(r'^(?:[-*]|\d+[.、)])', '', normalized(quote).strip('。.;；'))
    if re.search(r'例外|除外|示例|举例|例如|草案|旧规则|作废|废止|若|如果|除非',q):
        return None
    prefix = r'(?:'+_ENTITY+r'的)?'
    m = re.fullmatch(prefix + r'(?P<field>'+_NAME+r')从(?P<period>'+_PERIOD+r')?(?P<source>'+_MAIN+r')(?:中)?(?:获取|读取|取值|取)', q)
    if not m:
        m = re.fullmatch(prefix + r'(?P<field>'+_NAME+r')按(?P<period>'+_PERIOD+r')?(?P<source>'+_MAIN+r')(?:的)?(?P<heading>'+_NAME+r')列取', q)
    if m:
        field = _name(m['field']);heading = _name(m.groupdict().get('heading') or field)
        return {'kind':'primary_field_origin','field':field,'heading':heading,'heading_explicit':bool(m.groupdict().get('heading')),'source':m['source'],'period':m['period'] or ''}
    m = re.fullmatch(r'(?P<subjects>'+_NAME+r'(?:[、,，]'+_NAME+r')*)按'+_ENTITY+r'(?P<count>\d+|[一二两三四五六七八九十])(?:个)?(?:键|主键)(?:准确)?匹配',q)
    if m:
        subjects=[_name(x) for x in re.split('[、,，]',m['subjects'])]
        count=_COUNTS.get(m['count'],int(m['count']) if m['count'].isdigit() else 0)
        if count and len(set(subjects))==len(subjects):
            return {'kind':'reference_object_keys','subjects':subjects,'count':count}
    m = re.fullmatch(r'(?P<field>'+_NAME+r')空值(?:保留为空|保持为空|保持空白|保留空值)[,，](?:不|不得|不能)(?:自动)?(?:替换成|替换为|填为|填成|补为|补成)(?:零|0)',q)
    if m:return {'kind':'preserve_source_null','heading':_name(m['field'])}
    return None


def _physical_columns(catalog, dataset):
    """Per-partition header proof; a union of names is not sufficient."""
    from bonus_agent.adaptive_sources import physical_field_columns
    result={}
    for f in dataset.get('fields',{}):
        columns=[];complete=True
        for src in dataset.get('sources',[]):
            actual_columns=physical_field_columns(src,f)
            if not actual_columns:complete=False;break
            try:
                sheet=catalog.sheet(src);h=src['header_row'];headers=[normalized(v) if v is not None else '' for v in sheet.header_values(src)]
                for col in actual_columns:
                    i=column_index_from_string(col)-1;label=headers[i]
                    if not label:complete=False;break
                    actual=label+str(headers[:i+1].count(label)) if headers.count(label)>1 else label
                    columns.append({'sheet':src['sheet'],'file':sheet.file,'name':sheet.name,'header_row':h,'column':col,'heading':actual,
                        **({'header_rows':src['header_rows']} if 'header_rows' in src else {})})
            except (KeyError,IndexError,ValueError,TypeError,AttributeError):complete=False;break
            if not complete:break
        if columns and complete:result[f]=columns
    return result


def _matching_fields(catalog,dataset,heading):
    return {f:cols for f,cols in _physical_columns(catalog,dataset).items() if all(c['heading']==heading for c in cols)}


def _has_raw_heading(catalog,dataset,heading):
    for src in dataset.get('sources',[]):
        sheet=catalog.sheet(src);headers=[normalized(x) if x is not None else '' for x in sheet.header_values(src)]
        for i,label in enumerate(headers):
            actual=label+str(headers[:i+1].count(label)) if headers.count(label)>1 else label
            if actual==heading:return True
    return False


def _source_matches(columns,source):
    # '主表' refers to the actual selected population, not a filename. For
    # other source descriptions retain a physical name witness for every
    # partition. Only the literal source family aliases are interchangeable.
    if source in ('主表','主业务明细','原始明细'):return True
    family=next((s for s in ('销售','订单','交易') if source.startswith(s)),source)
    terms={'销售':('销售','sales'),'订单':('订单','order'),'交易':('交易','transaction')}.get(family,(family,))
    return all(any(term in normalized(c['file']+' '+c['name']).lower() for term in terms) for c in columns)


def _error(rule,message,*,owner,dataset=None,details=None):
    return ProgramError(message,owner=owner,kind='binding',dataset=dataset,rules=[rule['id']],
        location=rule.get('source',{}).get('file'),details={'failure_code':'source_binding_evidence',
            'actual_source_rule':rule['quote'],'demand':source_binding_demand(rule['quote']),**(details or {})})


def _cite(obj,rid):
    if rid not in obj.get('rules',[]):obj['rules']=[*obj.get('rules',[]),rid]


def _key_pairs(catalog,scope,dataset):
    main=scope['datasets'][scope['population']['dataset']];keys=scope['population']['keys'];grain=dataset.get('grain',{});own=grain.get('keys',[])
    left=_physical_columns(catalog,dataset);right=_physical_columns(catalog,main);pairs={}
    for k in keys:
        if k not in right:return None
        labels={c['heading'] for c in right[k]};kind=main['fields'][k]['kind']
        hits=[f for f in left if (dataset['fields'][f]['kind']==kind or {dataset['fields'][f]['kind'],kind}<={'id','text'})
              and (labels=={c['heading'] for c in left[f]} or kind=='month' and dataset['fields'][f]['kind']=='month')]
        if len(hits)!=1:return None
        pairs[hits[0]]=k
    if len(pairs)!=len(keys):return None
    # A declared unique reference grain cannot silently omit a required
    # object key. A genuine child/detail table may contain several rows per
    # object; the original word 'match' never implies that rows are unique.
    if grain.get('kind')=='unique' and not set(pairs)<=set(own):return None
    return pairs


def _physical_subject(catalog,data,subject):
    sources=data.get('sources',[])
    if not sources:return False
    try:return all(subject in normalized(catalog.sheet(s).file+' '+catalog.sheet(s).name) for s in sources)
    except (KeyError,TypeError,AttributeError):return False


def bind_source_evidence(catalog,scope,target_datasets,obligations,*,complete=False):
    """Attach all source-backed duties to actual physical producers.

    This function may annotate only the currently-owned candidate datasets.
    An already accepted upstream contract is read-only. If that producer is
    incomplete, raise its real owner's diagnostic instead of inventing a
    check or forcing the consumer to import the same table a second time.
    """
    main_id=scope['population']['dataset'];main=scope['datasets'][main_id]
    all_data={**scope['datasets'],**target_datasets};proofs={}
    def owner(name):return 'scope_mapping' if name in scope['datasets'] else 'reference_mapping'
    def attach(rule,name,component,path):
        if name not in target_datasets and rule['id'] not in component.get('rules',[]):
            raise _error(rule,'实际前置数据绑定已存在，但尚未登记当前原文义务；应由真实生产节点补全凭证',owner=owner(name),dataset=name,
                         details={'actual_producer':owner(name),'component_path':['datasets',name,*path]})
        if name in target_datasets:_cite(component,rule['id'])
    for rid,rule in obligations.items():
        if rule.get('source_effect') not in EFFECTS:continue  # exact historic contracts retain their original semantics
        demand=source_binding_demand(rule['quote'])
        if not demand or demand['kind']!=rule['source_effect']:
            raise _error(rule,'实际原文绑定义务与规范化类型不一致',owner='scope_mapping')
        kind=demand['kind']
        if kind=='primary_field_origin':
            exact=_matching_fields(catalog,main,demand['heading']);hits={f:cols for f,cols in exact.items() if _source_matches(cols,demand['source'])};method='literal_physical_heading'
            if not hits and len(exact)==1 and rid in main['fields'][next(iter(exact))].get('rules',[]):
                # Arbitrary workbook filenames are legitimate. Require an
                # explicit proposed source binding and its normal independent
                # scope review; do not infer source identity from a name.
                hits=exact;method='reviewed_primary_source_identity'
            if not hits and not demand['heading_explicit'] and not _has_raw_heading(catalog,main,demand['heading']):
                # A semantic field name is not always the original heading.
                # Only allow an explicit independently reviewed alias, never
                # when the actual literal column exists but was mapped wrong.
                hits={f:cols for f,cols in _physical_columns(catalog,main).items() if rid in main['fields'][f].get('rules',[])
                      and normalized(main['fields'][f].get('label',f))==demand['field']}
                method='reviewed_semantic_alias'
            months=[k for k in scope['population']['keys'] if main['fields'].get(k,{}).get('kind')=='month']
            period_fields=[f for f in _physical_columns(catalog,main) if main['fields'][f].get('kind') in (('month','date') if demand['period']=='本期' else ('month',))]
            if len(hits)!=1 or demand['period'] and not months and len(period_fields)!=1:
                raise _error(rule,'原文明示的主来源字段没有唯一、完整的物理列绑定，或缺少实际月份键；不能用已引用的规则ID代替取数',owner='scope_mapping',dataset=main_id,
                    details={'actual_matches':hits,'actual_month_keys':months,'actual_fields':list(main.get('fields',{}))})
            field,columns=next(iter(hits.items()));attach(rule,main_id,main['fields'][field],['fields',field])
            proofs[rid]={'kind':kind,'dataset':main_id,'field':field,'columns':columns,'method':method,'month_key':months[0] if len(months)==1 else None,'physical_period_fields':period_fields}
        elif kind=='reference_object_keys':
            # A named multi-table requirement must be satisfied by EACH
            # actual subject, not by a single representative reference.
            selected={subject:[(name,data) for name,data in all_data.items() if name!=main_id and _physical_subject(catalog,data,subject)] for subject in demand['subjects']}
            for subject,actual in selected.items():
                if not actual:
                    selected[subject]=[(name,data) for name,data in all_data.items() if name!=main_id and subject in normalized(data.get('label',''))
                        and rid in data.get('grain',{}).get('rules',[]) and data.get('sources')]
            if not complete and any(len(v)!=1 for v in selected.values()):continue
            if len(scope['population']['keys'])!=demand['count'] or any(len(v)!=1 for v in selected.values()):
                raise _error(rule,'原文明示的每个参考来源或完整主对象键尚未唯一绑定',owner='reference_mapping',details={'actual_keys':scope['population']['keys'],'actual_sources':{s:[n for n,_ in v] for s,v in selected.items()}})
            tables={}
            for subject,[(name,data)] in selected.items():
                if not (pairs:=_key_pairs(catalog,scope,data)):
                    raise _error(rule,'实际参考来源的唯一键没有完整匹配本期主对象键',owner=owner(name),dataset=name,details={'subject':subject,'actual_grain':data.get('grain'),'primary_keys':scope['population']['keys']})
                if data['grain'].get('kind')=='unique':attach(rule,name,data['grain'],['grain'])
                else:
                    same=[rel for rel in data.get('relationships',[]) if rel.get('target')==main_id and set(rel.get('fields',[]))==set(pairs)]
                    if same and any(dict(zip(rel['fields'],rel['target_fields']))!=pairs for rel in same):
                        raise _error(rule,'明细参考关系与实际完整主对象键不一致',owner=owner(name),dataset=name,details={'expected_pairs':pairs,'relationships':same})
                    if not same:
                        if name not in target_datasets:raise _error(rule,'前置明细参考表尚未登记完整实际关联键',owner=owner(name),dataset=name,details={'expected_pairs':pairs})
                        rel={'fields':list(pairs),'target':main_id,'target_fields':list(pairs.values()),'cardinality':'optional_many','rules':[rid]}
                        data.setdefault('relationships',[]).append(rel)
                        same=[rel]
                    for rel in same:attach(rule,name,rel,['relationships'])
                tables[subject]={'dataset':name,'keys':pairs,'physical_columns':{f:_physical_columns(catalog,data)[f] for f in pairs}}
            proofs[rid]={'kind':kind,'tables':tables}
        elif kind=='preserve_source_null':
            hits=[(name,f,cols) for name,data in all_data.items() for f,cols in _matching_fields(catalog,data,demand['heading']).items()]
            if len(hits)>1:
                explicitly=[(name,f,cols) for name,f,cols in hits if rid in all_data[name]['fields'][f].get('rules',[])]
                if len(explicitly)==1:hits=explicitly
            if not hits and not any(_has_raw_heading(catalog,data,demand['heading']) for data in all_data.values()):
                hits=[(name,f,cols) for name,data in all_data.items() for f,cols in _physical_columns(catalog,data).items()
                      if normalized(data['fields'][f].get('label',f))==demand['heading'] and rid in data['fields'][f].get('rules',[])]
            if not complete and len(hits)!=1:continue
            if len(hits)!=1:
                raise _error(rule,'要求保留空值的真实字段尚未唯一确定，不能把空白替换成零',owner='reference_mapping',details={'actual_matches':[(n,f) for n,f,_ in hits]})
            name,f,cols=hits[0];data=all_data[name];field=data['fields'][f]
            if f in data.get('grain',{}).get('keys',[]):
                raise _error(rule,'原文要求保留空值的字段同时被用作唯一键，需核实实际字段/粒度',owner=owner(name),dataset=name)
            # The literal policy determines nullable input conversion. It
            # does not supply a financial fallback; downstream formulas must
            # still implement their own evidenced null rule.
            if not field.get('nullable'):
                if name not in target_datasets:raise _error(rule,'前置实际物理字段错误地要求不能为空；须在生产节点保留原始空白',owner=owner(name),dataset=name,details={'field':f})
                field['nullable']=True
            for src,col in zip(data['sources'],cols):
                if any(skip.get('column')==col['column'] and any(v is None or v=='' for v in skip.get('values',[])) for skip in src.get('skip',[])):
                    raise _error(rule,'原文要求保留原始空值，但实际来源筛选删除了该字段的空白行',owner=owner(name),dataset=name,details={'column':col})
            attach(rule,name,field,['fields',f]);proofs[rid]={'kind':kind,'dataset':name,'field':f,'columns':cols,'nullable':True}
    return deepcopy(proofs)
