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


def routed_rule_sheet_evidence(cat,inventory,units,proposals,rules):
    """Prove that a rule-only worksheet is already in the actual rule graph.

    A reviewed inventory label alone is not proof: every nonempty physical
    row must have the current original unit and its reviewed disposition.
    Operative clauses stay routed to their actual calculation/roster owners.
    Mixed/partial/ambiguous data sheets have no such shortcut.
    """
    from bonus_agent.commission_sources import string
    by_location={}
    for uid,unit in units.items():
        if not unit.get('authority') and isinstance(unit.get('where'),str):
            by_location.setdefault((unit.get('file'),unit['where'],normalized(unit.get('text',''))),[]).append(uid)
    by_unit={}
    for rid,r in rules.items():by_unit.setdefault(r.get('unit'),{})[rid]=r.get('phase')
    result={}
    for sid,meta in inventory['sheets'].items():
        if meta.get('kind')!='rule' or sid not in cat.sheets:continue
        sh=cat.sheets[sid];rows=[];valid=True
        for n,line in enumerate(sh.rows,1):
            raw=' | '.join(string(sh.literal(n,col,display=True)) for col,v in enumerate(line,1) if v is not None).strip()
            if not raw:continue
            where=f'{sh.name}!{n}';matches=by_location.get((sh.file,where,normalized(raw)),[])
            if len(matches)!=1:valid=False;break
            uid=matches[0];p=proposals.get(uid);actual=by_unit.get(uid,{})
            if not isinstance(p,dict):valid=False;break
            disposition=p.get('disposition')
            if disposition in ('operative','output'):
                if not p.get('clauses') or not actual:valid=False;break
            elif disposition=='context':
                if p.get('clauses') or not p.get('reason'):valid=False;break
            else:valid=False;break
            rows.append({'physical_row':n,'unit':uid,'disposition':disposition,'actual_rule_owners':actual})
        if valid and rows and any(r['actual_rule_owners'] for r in rows):
            result[sid]={'file':sh.file,'sheet':sh.name,'inventory_kind':'rule','actual_nonempty_rows':len(rows),'actual_rule_rows':rows,
                         'rule_processing_retained':True,'eligible_for_context_sources':False,
                         'meaning':'原件逐非空行已进入本版规则识别与执行责任图；不是缺失业务数据表，不重新登记辅助用途。人员阶段的原文仍须由实际人员公式和独立审核完整覆盖。若原文需要实际制度表参数关联，照常建立lookup，不省略。'}
    return result


def normalize_routed_rule_sheet_context_proposals(proposed,proof):
    """Remove only a non-executable duplicate rule-sheet classification.

    No dataset, sheet, rule, result or approval is changed. Unknown, mixed,
    still-unverified and actual missing-data entries remain for validation.
    """
    if not isinstance(proposed,dict):return []
    changes=[]
    for sid in sorted(set(proposed)&set(proof)):
        if not proof[sid].get('rule_processing_retained') or proof[sid].get('eligible_for_context_sources') is not False:continue
        changes.append({'sheet':sid,'rejected_duplicate_context_declaration':proposed.pop(sid),'actual_rule_source_proof':proof[sid],
                        'datasets_and_rules_unchanged':True})
    return changes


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


def _same_physical_key_projection(cat,view,producer):
    """A key-only view is not an additional source-purpose authority.

    Prove exact physical lineage and key typing, not equal sample values.
    The original view and all its relationships remain in the calculation
    contract. Only its redundant citation as a supporting-source producer
    may be removed.
    """
    keys=view.get('grain',{}).get('keys',[])
    if view.get('grain',{}).get('kind')!='unique' or not keys or set(keys)!=set(view.get('fields',{})):return None
    left=view.get('sources',[]);right=producer.get('sources',[])
    if not left or len(left)!=len(right):return None
    evidence=[]
    for a in left:
        if set(a.get('columns',{}))!=set(keys) or any(not isinstance(a['columns'][k],str) for k in keys):return None
        matches=[]
        for b in right:
            if cat.sheet(a).id!=cat.sheet(b).id or {k:v for k,v in a.items() if k not in ('columns','row_scope')}!={k:v for k,v in b.items() if k not in ('columns','row_scope')}:continue
            if a.get('row_scope')!=b.get('row_scope') and (a.get('row_scope') or (b.get('row_scope') or {}).get('window')!='period'):continue
            pairs={}
            for field in keys:
                spec={k:v for k,v in view['fields'][field].items() if k!='rules'}
                candidates=[f for f,c in b.get('columns',{}).items() if c==a['columns'][field] and f in producer['fields']
                            and {k:v for k,v in producer['fields'][f].items() if k!='rules'}==spec]
                if len(candidates)!=1:break
                pairs[field]={'field':candidates[0],'column':a['columns'][field]}
            if len(pairs)!=len(keys) or len({p['field'] for p in pairs.values()})!=len(keys):continue
            if a.get('row_scope')!=b.get('row_scope'):
                field=b['row_scope'].get('field')
                if field not in {p['field'] for p in pairs.values()} or producer['fields'][field]['kind'] not in ('month','date'):continue
            sh=cat.sheet(a);matches.append({'sheet':sh.id,'file':sh.file,'physical_sheet':sh.name,
                'header_row':a['header_row'],'key_columns':pairs,'view_row_scope':a.get('row_scope'),'producer_row_scope':b.get('row_scope')})
        if len(matches)!=1:return None
        evidence.extend(matches)
    return evidence


def normalize_redundant_context_producers(cat,inventory,datasets,rules,proposed):
    """Keep only the independently provable source-purpose citations.

    A model may cite an existing key projection or another material's value
    axis alongside the real selected producer. Removing that *extra citation*
    is allowed only when all claimed source rules and each actual shared
    value axis remain covered by already valid producers, or when exact
    physical key-view lineage is proven. Never remove a dataset, source,
    substantive rule or mandatory worksheet; the ordinary validator must
    accept the entire resulting disposition before any normalization.
    """
    if not isinstance(proposed,dict):return []
    changes=[]
    for sid,item in proposed.items():
        if not isinstance(item,dict) or not isinstance(item.get('reason'),str) or not item['reason'].strip():continue
        requested=item.get('covered_by');ids=item.get('rule_ids')
        if not isinstance(requested,list) or len(requested)<2 or any(not isinstance(n,str) or n not in datasets for n in requested) or len(set(requested))!=len(requested):continue
        if not isinstance(ids,list) or not ids or any(not isinstance(r,str) or r not in rules for r in ids):continue
        valid={};invalid={}
        for name in requested:
            try:
                proof=validate_context_sources(cat,inventory,datasets,rules,{sid:{**item,'covered_by':[name]}})
                valid[name]=proof[sid]['actual_producers'][0]
            except ProgramError as exc:
                if exc.details.get('failure_code')!='source_disposition' or exc.dataset!=name:
                    invalid={};break  # mandatory, ambiguous or incomplete role coverage is not redundant
                invalid[name]=exc.diagnostic()
        if not valid or not invalid or len(valid)+len(invalid)!=len(requested):continue
        if not set(ids)<={r for proof in valid.values() for r in proof['actual_rule_ids']}:continue
        shared={h for proof in valid.values() for h in proof['actual_shared_value_headers']};discarded=[]
        for name,error in invalid.items():
            details=error['details']
            if details.get('actual_linked_rules') or details.get('actual_authority_rules'):break
            same=[(other,p) for other in valid if (p:=_same_physical_key_projection(cat,datasets[name],datasets[other]))]
            if len(same)==1:
                other,physical=same[0];discarded.append({'dataset':name,'kind':'same_physical_key_only_projection',
                    'actual_retaining_producer':other,'physical_key_lineage':physical,'actual_rejection':error})
            elif (headers:=set(details.get('actual_shared_headers',[]))) and headers<=shared:
                discarded.append({'dataset':name,'kind':'unsupported_duplicate_value_axis_citation',
                    'actual_retaining_producers':[other for other,p in valid.items() if headers.intersection(p['actual_shared_value_headers'])],
                    'actual_shared_headers_preserved':sorted(headers),'actual_rejection':error})
            else:break
        if len(discarded)!=len(invalid):continue
        kept=[n for n in requested if n in valid]
        reason=('实际辅助表的用途仅由已核验生产来源证明：'+'；'.join(
            '《'+'、'.join(dict.fromkeys(x['file'] for x in valid[n]['bound_sources']))+'》实际共同字段 '+ '、'.join(valid[n]['actual_shared_value_headers'])+
            '（真实授权 '+ '、'.join(valid[n]['actual_authority_rule_ids'])+'）' for n in kept)+
            '。本表保留作辅助追溯，不作为计算或人员份额输入；只证明实际来源用途，不声明单元格或金额相等。上游数据集及原文义务全部保留。')
        replacement={**item,'reason':reason,'covered_by':kept}
        try:validate_context_sources(cat,inventory,datasets,rules,{sid:replacement})
        except ProgramError:continue
        changes.append({'sheet':sid,'original_producers':list(requested),'actual_retained_producers':kept,
            'discarded_evidence_only_citations':discarded,'actual_rule_ids':list(ids),
            'original_reason':item['reason'],'verified_reason':reason,'datasets_unchanged':True})
        item.update(replacement)
    return changes


def complete_unique_context_proposals(cat,inventory,datasets,rules,proposed):
    """Repair missing/invalid *proposals* using a unique actual producer.

    Material closure is mandatory, but a model may omit a sheet or cite the
    wrong actual original rule during repair. Only propose a disposition if
    there is exactly one current source-purpose option and the complete
    existing source validator accepts it. A directly required sheet, an
    ambiguous producer, or a missing real field cannot be disposed this way.
    This is not independent approval and cannot replace source-purpose review.
    """
    from copy import deepcopy
    if not isinstance(proposed,dict):return []
    changes=[]
    for sid,options in context_source_options(cat,inventory,datasets,rules).items():
        prior=proposed.get(sid)
        if prior is not None:
            try:validate_context_sources(cat,inventory,datasets,rules,{sid:prior})
            except ProgramError as exc:rejected=exc.diagnostic()
            else:continue
        else:rejected={'failure_code':'missing_material_disposition','sheet':sid}
        candidates=options['possible_actual_producers']
        if len(candidates)!=1:continue
        selected=candidates[0];name=selected['dataset'];ids=sorted(selected['rule_sources'])
        if not ids:continue
        item={'reason':f'《{options["file"]}》「{options["sheet"]}」是待独立审核的辅助来源用途候选；当前唯一具直接原文授权的生产数据集为 {name}，实际共同字段 '+
                '、'.join(selected['shared_actual_value_headers'])+'，已核对真实生产来源条款 '+ '、'.join(ids)+
                '。本表仍保留；仅证明来源用途，不声明单元格或金额相等，既有数据集及全部业务规则不删除。',
              'covered_by':[name],'rule_ids':ids}
        try:proof=validate_context_sources(cat,inventory,datasets,rules,{sid:item})[sid]
        except ProgramError:continue
        proposed[sid]=item
        changes.append({'sheet':sid,'actual_rejected_proposal':deepcopy(prior),'actual_rejection':rejected,
                        'current_proposed_disposition':deepcopy(item),'actual_validated_source_proof':proof,
                        'requires_independent_source_purpose_review':True,'datasets_unchanged':True})
    return changes


def material_disposition_review_evidence(cat,inventory,datasets,rules,proposed):
    """Current exact candidate evidence, distinct from possible mappings.

    The reviewer must see all physical sheets, the selected producers' exact
    original authority and actual shared fields. A supporting sheet need not
    be named as an input by the original rule; that would make it mandatory.
    A competing actual required source or missing field remains challengeable.
    """
    proof=validate_context_sources(cat,inventory,datasets,rules,proposed)
    unbound=unused_data_sheets(inventory,datasets)
    if set(proof)!=unbound:raise ProgramError('尚有实际业务表未完成材料用途登记',owner='roster',kind='coverage',details={'failure_code':'source_disposition','missing_sheets':sorted(unbound-set(proof))})
    actual={}
    for sid,record in proof.items():
        sources=[]
        for producer in record['actual_producers']:
            authority={rid:{'quote':rules[rid]['quote'],'source':rules[rid].get('source',{})} for rid in producer['actual_authority_rule_ids']}
            sources.append({**producer,'actual_producer_authority':authority})
        actual[sid]={**record,'actual_producers':sources,'must_be_accounted_for_in_complete_inventory':True,
                     'authority_names_producer_not_supporting_sheet':True,'actual_direct_mandatory_source_rule_absent':True}
    return {'actual_required_data_sheets':sorted(sid for sid,v in inventory['sheets'].items() if v['kind'] in ('data','mixed')),
            'actually_bound_sheets':sorted({s['sheet'] for d in datasets.values() for s in d['sources']}),
            'actual_supporting_sources':actual,'complete_material_disposition':True,'independent_review_still_required':True,
            'meaning':'完整材料闭合的当前程序证据：所有实际数据表均已绑定或登记辅助用途。直接原文授权指向实际生产数据集，而非必须读取的辅助表；辅助表不直接参与金额。不能仅删除条目使物理表未登记；若发现必须直接读取的新实际原文或缺失字段，提出具体反例和实际替代绑定。'}
