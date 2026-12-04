"""Explicitly reviewed, source-backed treatment of supplementary worksheets.

An input inventory is not a requirement to import every historical helper
column. A sheet can remain supporting material only as an explicit mapping
decision, with actual competing producer and source-rule evidence. The real
calculation/roster contracts still have to satisfy every operative clause.
"""
from __future__ import annotations

from pathlib import Path
import re
from bonus_agent.adaptive_binding_evidence import _physical_columns
from bonus_agent.adaptive_rules import normalized
from bonus_agent.commission_history import _header
from bonus_core.engine.adaptive import ProgramError,contract,names


def unused_data_sheets(inventory,datasets):
    used={s['sheet'] for d in datasets.values() for s in d['sources']}
    return {sid for sid,d in inventory['sheets'].items() if d['kind'] in ('data','mixed')}-used


def _cited(d):
    refs=set(d.get('rules',[]))|set(d.get('grain',{}).get('rules',[]))
    for f in d.get('fields',{}).values():refs.update(f.get('rules',[]))
    for rel in d.get('relationships',[]):refs.update(rel.get('rules',[]))
    return refs


def _overlap(cat,sheet,ds):
    keys=set(ds.get('grain',{}).get('keys',[]))|{f for rel in ds.get('relationships',[]) for f in rel.get('fields',[])};physical=_physical_columns(cat,ds)
    actual={_header(v) for h in sheet.header_candidates(6) for v in sheet.header_values({'header_row':h}) if v is not None}
    measures={x for x in actual if re.search(r'金额|销售额|出货额|收入|预算|费率|比例|系数|单价|数量|余额|amount|revenue|ratio|rate|budget|quantity',x,re.I)}
    value_labels={_header(c['heading']) for f,columns in physical.items() if f not in keys and ds['fields'][f]['kind'] not in ('month','date','id') for c in columns}
    numeric_labels={_header(c['heading']) for f,columns in physical.items() if f not in keys and ds['fields'][f]['kind'] in ('money','number','ratio') for c in columns}
    value_labels.discard('')
    # A budget/amount table is not accounted for by sharing only a customer
    # name or a region column. Prefer the actual value axes. Named roster
    # authority is handled explicitly below because an older roster may
    # show amounts whereas the current one contains actual allocation shares.
    shared=measures&numeric_labels if measures else actual&value_labels
    # Generic headings alone do not identify a business source. In
    # particular, an obsolete roster's "金额" is not an inventory amount.
    return sorted(shared-{'金额','amount','数值','value','比例','ratio','rate','费率','数量','quantity','名称','name'})


def _recipient_overlap(cat,sheet,ds,rules):
    from bonus_agent.adaptive_reference_evidence import explicit_recipient_sources
    if not all(isinstance(s,dict) for s in ds['sources']):return [],[]
    actual={normalized(v) for h in sheet.header_candidates(6) for v in sheet.header_values({'header_row':h}) if v is not None}
    shared=[];ids=[]
    for a in explicit_recipient_sources(cat,rules):
        if not all(cat.sheet(s).file==a['file'] for s in ds['sources']):continue
        q=normalized(a['quote']);headers={c['heading'] for f,cs in _physical_columns(cat,ds).items() if ds['fields'][f]['kind']=='text' for c in cs}
        hits={h for h in headers&actual if len(h)>2 and h in q}
        if hits:shared.extend(hits);ids.append(a['rule'])
    return sorted(set(shared)),sorted(set(ids))


def _recipient_subject_requirements(cat,sheet,rules):
    from bonus_agent.adaptive_reference_evidence import explicit_recipient_sources
    actual={normalized(v) for h in sheet.header_candidates(6) for v in sheet.header_values({'header_row':h}) if v is not None}
    result=[]
    for a in explicit_recipient_sources(cat,rules):
        if a['file']==sheet.file:continue
        # Source-specific role wording and real role headings, not the
        # existence of a generic person's or customer's name column.
        ref_heads={normalized(v) for sh in cat.sheets.values() if sh.file==a['file'] for h in sh.header_candidates(6) for v in sh.header_values({'header_row':h}) if v is not None}
        q=normalized(a['quote'])
        if any(len(h)>2 and h in q and re.search(r'经理|负责人|执行人|角色|人员|职员|岗位|manager|owner|employee|role',h,re.I) for h in actual&ref_heads):result.append(a['rule'])
    return set(result)


def _semantic_overlap(cat,headers,refs,rules,ds):
    # Typed monetary/rate axes use their exact observed physical headers;
    # text-only overlap must be about an actually cited source requirement,
    # not merely a shared generic business attribute.
    numeric={_header(c['heading']) for f,cols in _physical_columns(cat,ds).items() if ds['fields'][f]['kind'] in ('money','ratio','number') for c in cols}
    return [h for h in headers if _header(h) in numeric or any(normalized(h) in normalized(rules[r]['quote']) for r in refs)]


def _authority_refs(cat,ds,rules,ids):
    """Physical overlap is not sufficient to choose a source over another.

    Require a real original direction naming the selected source/field
    producer. A generic relationship or same-named column alone does not
    establish a supporting-source disposition.
    """
    from bonus_agent.adaptive_binding_evidence import source_binding_demand
    out=[]
    for rid in ids:
        r=rules[rid];q=normalized(r['quote']);sources=[cat.sheet(s) for s in ds['sources']]
        def prohibited(name):return bool(re.search(r'(?:不得|不能|禁止|不使用|不采用|勿用|仅供参考)[^。;]{0,12}'+re.escape(name),q))
        exact=all(normalized('《'+s.file+'》') in q and not prohibited(normalized('《'+s.file+'》')) for s in sources)
        named=all(any(len(n)>=3 and n in q for n in (normalized(Path(s.file).stem),normalized(s.name)) if n.lower()!='sheet1') for s in sources)
        origin=source_binding_demand(r['quote'])
        actual_origin=bool(origin and origin['kind']=='primary_field_origin' and r.get('source_effect')=='primary_field_origin'
            and any(rid in f.get('rules',[]) for f in ds['fields'].values()))
        if exact or actual_origin or named and re.search(r'按|取|读取|采用|对应|匹配|查找|预算|份额|比例',q):out.append(rid)
    return out


def context_source_options(cat,inventory,datasets,rules):
    """Candidate observation only; no sheet is omitted by this function."""
    results={}
    for sid in sorted(unused_data_sheets(inventory,datasets)):
        sh=cat.sheets[sid];matches=[];role_requirements=_recipient_subject_requirements(cat,sh,rules)
        for n,d in datasets.items():
            headers=_overlap(cat,sh,d);ids=sorted(_cited(d)&set(rules))
            roster_headers,roster_ids=_recipient_overlap(cat,sh,d,rules)
            if role_requirements and not role_requirements<=set(roster_ids):continue
            if roster_headers:headers=sorted(set(headers)|set(roster_headers));ids=sorted(set(ids)|set(roster_ids))
            ids=_authority_refs(cat,d,rules,ids);headers=_semantic_overlap(cat,headers,ids,rules,d)
            if headers and ids:matches.append({'dataset':n,'shared_actual_value_headers':headers[:12],
                'rule_sources':{r:rules[r]['quote'] for r in ids[:8]}})
        results[sid]={'file':sh.file,'sheet':sh.name,'kind':inventory['sheets'][sid]['kind'],'possible_actual_producers':matches[:8]}
    return results


def validate_context_sources(cat,inventory,datasets,rules,proposed):
    """Validate only a real candidate for independent source-purpose review.

    No acceptance by count, title, or prior-case context. An explicit actual
    source requirement and global full-table rule always wins over a proposed
    omission. A supporting source is not claimed to have identical amounts.
    """
    if proposed is None:proposed={}
    if not isinstance(proposed,dict):raise ProgramError('辅助材料用途说明须为实际工作表ID到证明的对象',owner='roster',kind='contract')
    missing=unused_data_sheets(inventory,datasets);result={}
    for sid,item in proposed.items():
        if sid not in missing or inventory['sheets'][sid]['kind']!='data':
            raise ProgramError('仅尚未绑定的纯数据工作表可提出辅助用途；不能排除已用、混合规则或不存在的原件',owner='roster',kind='binding',details={'failure_code':'source_disposition','sheet':sid})
        contract(item,required=('reason','covered_by','rule_ids'),label=f'{sid} 辅助材料用途',owner='roster')
        producers=names(item['covered_by'],f'{sid} 实际生产数据集',owner='roster');ids=names(item['rule_ids'],f'{sid} 实际规则来源',owner='roster')
        if any(x not in datasets for x in producers) or any(x not in rules for x in ids) or not isinstance(item['reason'],str) or not item['reason'].strip():
            raise ProgramError('辅助材料用途没有真实已绑定数据集和原文依据',owner='roster',kind='coverage',rules=ids,details={'failure_code':'source_disposition','sheet':sid})
        sh=cat.sheets[sid];linked=[];mandatory=[]
        for rid,r in rules.items():
            q=normalized(r['quote'])
            # Current explicit file or sheet citation cannot become context
            # merely because another table happens to share some headers.
            exact=normalized('《'+sh.file+'》') in q or len(sh.name)>4 and normalized(sh.name) in q and r['phase'] not in ('export',)
            if exact or r.get('binding_assertions') or r.get('source_effect') in ('physical_schema_manifest','input_quality_contract','global_layout','workbook_manifest'):
                mandatory.append(rid)
        if mandatory:
            raise ProgramError('原文对该实际工作表或全部业务表存在直接义务，不能作为不参与计算的辅助材料排除',owner='roster',kind='coverage',rules=mandatory[:10],details={'failure_code':'source_disposition','sheet':sid,'file':sh.file,'actual_sheet':sh.name})
        covered_role_authorities=set();role_requirements=_recipient_subject_requirements(cat,sh,rules)
        for name in producers:
            d=datasets[name];headers=_overlap(cat,sh,d);refs=sorted(set(ids)&_cited(d));authority=_authority_refs(cat,d,rules,refs)
            roster_headers,roster_ids=_recipient_overlap(cat,sh,d,rules)
            if roster_headers and set(ids)&set(roster_ids):
                headers=sorted(set(headers)|set(roster_headers));refs=sorted(set(refs)|(set(ids)&set(roster_ids)));authority=sorted(set(authority)|(set(ids)&set(roster_ids)))
                covered_role_authorities.update(set(ids)&set(roster_ids))
            headers=_semantic_overlap(cat,headers,authority,rules,d)
            if not headers or not refs or not authority:
                raise ProgramError('辅助材料声明没有实际共同字段及选定生产来源的直接原文依据，不能以无关已绑定表代替',owner='roster',kind='coverage',dataset=name,rules=ids,details={'failure_code':'source_disposition','sheet':sid,'actual_shared_headers':headers,'actual_linked_rules':refs,'actual_authority_rules':authority})
            linked.append({'dataset':name,'actual_shared_value_headers':headers,'actual_rule_ids':refs,
                           'actual_authority_rule_ids':authority,
                           'bound_sources':[{'file':cat.sheet(s).file,'sheet':cat.sheet(s).name,'columns':s.get('columns',{})} for s in d['sources']]})
        if not role_requirements<=covered_role_authorities:
            raise ProgramError('这个辅助表含有实际角色来源字段，必须用本批原文指定的真实名单和角色字段证明其用途；无关金额/库存表不能代替',owner='roster',kind='coverage',rules=sorted(role_requirements-covered_role_authorities),details={'failure_code':'source_disposition','sheet':sid})
        result[sid]={'file':sh.file,'sheet':sh.name,'reviewed_reason':item['reason'],'actual_producers':linked,
                     'status':'supporting_source_not_a_calculation_dependency','not_a_value_equivalence_claim':True}
    return result
