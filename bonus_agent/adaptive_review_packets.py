"""Bounded independent review packets for actual source-binding contracts.

The compiler owns coverage. Reviewers see a complete, addressable part of
the actual candidate and its actual evidence, not a newly fabricated partial
financial program. Every executable leaf is assigned to a review facet;
cross-dataset/population checks have an additional global facet. Patches are
applied to and validated against the *whole* candidate, and a final receipt
requires a real PASS for every facet of that final version.
"""
from __future__ import annotations

from copy import deepcopy
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError

MAPPING_NODES={'scope_mapping','reference_mapping','adaptive/roster/mapping'}
DEFAULT_FIELD_CHUNK=16
_MAPPING_RULE_EVIDENCE=('rules','source_binding_requirements','global_binding_assertions','required_basis_metrics','actual_population_boundary','program_owned_source_assertions','program_verified_reference_source_receipts')


def observation_review(value,*,owner,task,require_assessment=False):
    """One independent finding protocol, without contradictory status flags.

    A genuinely completed observation with an empty findings list explicitly
    means the reviewer found no inconsistency. This is *not* recovery of a
    legacy empty REVISE. Keep the actual model reply in the canonical receipt.
    An already explicit legacy PASS/REVISE still uses its established strict
    validation, never infer a verdict from prose or from absent fields.
    """
    def invalid(message):
        return ProgramError(message,owner=owner,kind='contract',details={'review_protocol':True,'task':task})
    if not isinstance(value,dict):raise invalid('独立差异核验回复必须为JSON对象')
    if 'questions' in value and value['questions']:
        if 'findings' in value or 'complete' in value or 'status' in value:raise invalid('实际待确认问题必须单独返回，不混合未完成的独立结论')
        return value
    if 'complete' not in value and 'findings' not in value:return value
    if set(value)-{'complete','findings','assessment'} or not {'complete','findings'}<=set(value) or value['complete'] is not True or not isinstance(value['findings'],list):
        raise invalid('独立差异核验必须明确complete=true并返回真实findings数组；不要混用PASS/REVISE或replacement')
    assessment=value.get('assessment')
    if (require_assessment or assessment is not None) and (not isinstance(assessment,str) or not assessment.strip()):
        raise invalid('深度核验必须提供assessment，说明实际核对依据及结论，不能仅返回空findings')
    findings=value['findings'];patches=[];reasons=[]
    if len(findings)>12:raise invalid('一次独立核验最多记录12个实际差异；先修影响当前合同的最小反例')
    for finding in findings:
        if not isinstance(finding,dict) or set(finding)-{'reason','patches','repair_advice'} or not {'reason','patches'}<=set(finding) or not isinstance(finding['reason'],str) or not finding['reason'].strip() or not isinstance(finding['patches'],list) or not finding['patches']:
            raise invalid('每个真实差异必须写实际反例reason和非空局部patches；没有反例时findings=[]')
        from bonus_agent.adaptive_audit import review_advice
        review_advice(finding,owner=owner,task=task)
        reasons.append(finding['reason']);patches.extend(finding['patches'])
    if len(patches)>12:raise invalid('实际差异补丁超过12项，需要更小核验职责或先修最重要的真实反例')
    result={'status':'REVISE' if findings else 'PASS','reason':'；'.join(reasons) if findings else assessment or '独立模型明确完成当前证据核验，未报告差异。','actual_observation':deepcopy(value)}
    if findings:result['patches']=patches
    if len(findings)==1 and findings[0].get('repair_advice'):result['repair_advice']=deepcopy(findings[0]['repair_advice'])
    return result


def observation_review_prompt(criteria,*,facet=None):
    scope=('只核对指定实际片段；其他实际字段/关联已作为只读上下文提供，不要把未展示字段当成缺失。' if facet else '只核对当前实际合同及当前责任节点。')
    return ('你是独立财务规则核验者。'+scope+'从提供的实际原件和候选识别会改变本节点取数、规则、金额或人员归属的真实差异。\n'
        '程序已核对的行范围、物理列存在性、类型和实际可执行条件仅作证据；不要逐项复述正确值或重新计算程序已证明的结构事实。真实业务意义、规则覆盖以及字段是否取对仍要独立核验。\n'
        '【本轮唯一回复结构】如果已经完整检查且没有发现差异，回复 {"complete":true,"findings":[],"assessment":"实际核验依据及为何成立"}。如果发现差异，回复 {"complete":true,"assessment":"核验依据及结论","findings":[{"reason":"实际原文或物理列、当前实际值与正确值的具体差异","patches":[{"op":"set","path":["实际对象","实际字段"],"value":修正值}],"repair_advice":{"cause":"根因","change":"如何修改","checks":["实际复验条件"]}}]}。'
        '每个差异必须有真实非空局部补丁；最多12项补丁。path为完整合同的实际键和从0开始的数组下标；remove删除指定现有字段，不写value。没有差异也要给出简短实际核验依据，不编差异或补丁。不要输出status、replacement、长分析或重复正确字段。'
        '真实业务口径待确认时，单独回复questions数组，不和核验结论混用。\n【本节点独立验收事项】以下是候选合同的验收标准，其中的候选编制格式不是本轮回复格式；本轮仅按上面的complete/findings或questions输出。\n'+criteria)


def project_program_owned_review(candidate,fields,*,owner='project_policy'):
    """Lossless review projection: editable draft plus exact read-only evidence.

    Only caller-declared, already verified dictionary leaves can be
    separated, including a dictionary leaf within a stable existing array
    element. A program-required list prefix stays visible with its actual
    indices; optional suffix members remain editable. Array indexes never
    shift, the full actual contract remains the approval identity, and every
    omitted leaf is actually transmitted with its physical source proof.
    """
    def fail(message,**detail):raise ProgramError(message,owner=owner,kind='coverage',details={'failure_code':'program_owned_review_projection',**detail})
    if not isinstance(candidate,dict) or not isinstance(fields,list) or not fields:fail('程序只读审核视图缺少真实完整合同或字段证明')
    view=deepcopy(candidate);paths=[]
    for proof in fields:
        if not isinstance(proof,dict) or set(proof) not in ({'path','value','source'},{'path','value','source','mode'}) or not isinstance(proof['source'],dict) or not proof['source'] or proof.get('mode','fixed') not in ('fixed','required_prefix'):
            fail('程序只读字段需有实际值、路径及真实来源证明')
        path=proof['path']
        if not isinstance(path,list) or not path or not isinstance(path[-1],str) or any(not ((isinstance(k,str) and bool(k)) or (type(k) is int and k>=0)) for k in path):
            fail('程序只读证明只能拆分实际字典字段，不能移动数组或创建新路径',path=path)
        if any(_prefix(path,p) or _prefix(p,path) for p in paths):fail('程序只读审核字段路径重叠',path=path)
        paths.append(path);parent=view
        try:
            for k in path[:-1]:parent=parent[k]
            if not isinstance(parent,dict):fail('已校验完整合同缺少实际字典字段',path=path)
            if proof['source'].get('kind') in ('actual_derived_classification_route','actual_proved_rule_route'):
                from bonus_agent.adaptive_rules import normalized
                actual_quote=parent.get('quote','');witnessed=proof['source']['quote']
                if not isinstance(actual_quote,str) or normalized(actual_quote).rstrip('。.;；')!=normalized(witnessed).rstrip('。.;；'):
                    fail('原文责任所在实际条款已改变；不得移动或替换已证明原文以保持相同标签',path=path)
            if proof.get('mode')=='required_prefix':
                required=proof['value'];actual=parent[path[-1]]
                if not isinstance(required,list) or not required or not isinstance(actual,list) or actual[:len(required)]!=required:
                    fail('实际列表缺少程序依据当前原件确定的必需只读前缀',path=path,required=required)
            else:
                if parent[path[-1]]!=proof['value']:fail('已校验完整合同的只读值与当前实际来源证明不一致',path=path)
                del parent[path[-1]]
        except (KeyError,TypeError,IndexError):fail('已校验合同缺少真实只读字段',path=path)
    reconstructed=deepcopy(view)
    for proof in fields:
        if proof.get('mode')=='required_prefix':continue
        parent=reconstructed
        for k in proof['path'][:-1]:parent=parent[k]
        parent[proof['path'][-1]]=deepcopy(proof['value'])
    if fingerprint(reconstructed)!=fingerprint(candidate):fail('只读审核视图无法无损恢复完整真实合同')
    return view,{'version':'program_owned_review_projection_v1','fields':deepcopy(fields),
        'full_candidate_digest':fingerprint(candidate),'editable_candidate_digest':fingerprint(view)}


def validate_projected_review_patch(review,projection,*,owner,task,candidate=None):
    if not isinstance(review,dict) or review.get('status')!='REVISE':return
    patches=review.get('patches')
    if not isinstance(patches,list) or 'replacement' in review:
        raise ProgramError('只读来源审核仅允许修改真实可编辑字段的局部补丁，不能替换完整执行合同',owner=owner,kind='contract',
            details={'review_protocol':True,'task':task})
    def blocked(path,proof):
        raise ProgramError('审核补丁指向程序按当前实际原件生成的只读证据或必需规则前缀。只可修订真实可编辑字段及规则前缀之后的补充项；请核对该实际原文，不得删除已验证的执行证据。',owner=owner,kind='contract',
            details={'review_protocol':True,'task':task,'path':path,'actual_program_owned_field':proof})
    for patch in patches:
        path=patch.get('path') if isinstance(patch,dict) else None
        if isinstance(path,list):
            for proof in projection['fields']:
                # Removing an earlier array element would shift a protected
                # dictionary leaf even when its new numeric path happens to
                # have an equal value. No array element is deleted by the
                # view itself; unrelated later/sibling fields stay editable.
                if patch.get('op')=='remove':
                    for i,part in enumerate(proof['path'][:-1]):
                        if type(part) is int and len(path)==i+1 and path[:i]==proof['path'][:i] and type(path[i]) is int and path[i]<=part:blocked(path,proof)
                if proof.get('mode')=='required_prefix':
                    prefix=proof['path'];required=proof['value']
                    if path==prefix:
                        value=patch.get('value')
                        if patch.get('op')!='set' or not isinstance(value,list) or value[:len(required)]!=required:blocked(path,proof)
                    elif _prefix(prefix,path):blocked(path,proof)
                    elif _prefix(path,prefix):
                        i=path[len(prefix)]
                        if type(i) is not int or i<len(required):blocked(path,proof)
                    continue
                if _prefix(path,proof['path']) or _prefix(proof['path'],path):
                    blocked(path,proof)
    if candidate is not None:
        # The patch resolver also accepts a uniquely provable envelope or
        # object shorthand. Verify the actual effect so those aliases never
        # bypass ownership checks; no patch is committed by this preview.
        from bonus_agent.commission_chain import apply_review_patches
        try:after=apply_review_patches(candidate,patches,owner=owner)
        except ProgramError:return  # the ordinary patch validator reports its precise format/path error
        for proof in projection['fields']:
            try:project_program_owned_review(after,[proof],owner=owner)
            except ProgramError:blocked(proof['path'],proof)


def mapping_review_needed(node,candidate):
    data=candidate.get('datasets') if isinstance(candidate,dict) else None
    return node in MAPPING_NODES and isinstance(data,dict) and bool(data) and all(isinstance(d,dict) for d in data.values()) and (
        len(data)>2 or sum(len(d.get('fields',{})) for d in data.values() if isinstance(d.get('fields'),dict))>24
        or sum(len(d.get('sources',[])) for d in data.values() if isinstance(d.get('sources'),list))>2)


def revalidated_authority_receipt(before,after,receipt,reviewer):
    """Keep actual reviewed mapping if only program-owned evidence changed.

    Call only after real reference validator has regenerated the proof from
    current source and verified the whole contract. Neither an executing
    mapping change nor a new financial formula may pass through this route.
    """
    if not isinstance(before,dict) or not isinstance(after,dict) or receipt.get('status')!='PASS' or receipt.get('reviewer')!=reviewer or receipt.get('output')!=fingerprint(before):return None
    a={k:v for k,v in before.items() if k!='authority_proofs'};b={k:v for k,v in after.items() if k!='authority_proofs'}
    if a!=b or before.get('authority_proofs')==after.get('authority_proofs') or not isinstance(after.get('authority_proofs'),dict):return None
    updated=deepcopy(receipt)
    if 'facet_review_digest' in updated:updated['prior_facet_review_digest']=updated.pop('facet_review_digest')
    updated.update(output=fingerprint(after),reviewed_mapping_projection=fingerprint(a),prior_reviewed_output=receipt['output'],
                   authority_proof_digest=fingerprint(after['authority_proofs']),confidence='actual_independent_mapping+program_authority_revalidated')
    return updated


def _leaves(value,path=()):
    if isinstance(value,dict) and value:
        for k,v in value.items():yield from _leaves(v,(*path,k))
    elif isinstance(value,list) and value:
        for i,v in enumerate(value):yield from _leaves(v,(*path,i))
    else:yield path


def _prefix(path,prefix):return tuple(path[:len(prefix)])==tuple(prefix)


def _rule_ids(value):
    if isinstance(value,dict):
        result={x for x in value.get('rules',[]) if isinstance(x,str)} if isinstance(value.get('rules'),list) else set()
        return result.union(*(_rule_ids(v) for v in value.values()))
    if isinstance(value,list):return set().union(*(_rule_ids(v) for v in value))
    return set()


def mapping_linked_rule_evidence(candidate,catalogue,shown_rules=()):
    """Exact citations in this fragment, distinct from phase ownership.

    A physical field can legitimately cite a rule owned by another source
    stage. The current slice is not the full case rule register. Never infer
    that a citation is absent from the current case just because it was not
    one of this facet's owned rules. Coverage validation still uses the full
    actual compiler obligations; this is read-only reviewer evidence.
    """
    if not isinstance(catalogue,dict):return {}
    selected=_rule_ids(candidate)-set(shown_rules)
    return {rid:{'unit':r.get('unit'),'quote':r['quote'],'source':deepcopy(r.get('source',{})),'responsible_phase':r.get('phase'),
                 'reference_only_in_this_packet':True}
            for rid in sorted(selected) if isinstance((r:=catalogue.get(rid)),dict) and isinstance(r.get('quote'),str) and r['quote']}


def _profile_id(profile):return profile.get('id') or profile.get('sheet_id') or profile.get('sheet')


def _physical_ids(value):
    if isinstance(value,dict):
        own={value['sheet']} if isinstance(value.get('sheet'),str) else set()
        return own.union(*(_physical_ids(v) for v in value.values()))
    if isinstance(value,list):return set().union(*(_physical_ids(v) for v in value))
    return set()


def _summary(ds):
    return {'label':ds.get('label'),'purpose':ds.get('purpose'),'fields':deepcopy(ds.get('fields',{})),
            'grain':ds.get('grain'),'relationships':ds.get('relationships',[]),'rules':ds.get('rules',[]),
            'sources':[{k:deepcopy(v) for k,v in s.items() if k in ('sheet','header_row','header_rows','start_row','end_row','columns','constants','skip','excluded_ranges','absent_fields','unpivot','row_scope')} for s in ds.get('sources',[])]}


def _physical_sources(ds):
    """_schema_summary keeps sheet IDs in sources and real specs in physical_bindings."""
    sources = ds.get('sources')
    if isinstance(sources, list) and sources and all(isinstance(src, dict) for src in sources):
        return sources
    physical = ds.get('physical_bindings')
    if not isinstance(physical, list) or not all(isinstance(src, dict) for src in physical):
        return []
    if sources and sources != [src.get('sheet') for src in physical]:
        return []
    return physical


def _actual_primary_key_bindings(population,datasets,external,catalogue):
    """The complete current key directory, independent of packet boundaries."""
    if not isinstance(population,dict) or not isinstance(population.get('keys'),list):return None
    ident=population.get('dataset');ds=datasets.get(ident) or (external.get(ident) if isinstance(external,dict) else None)
    if not isinstance(ds,dict) or not (views:=_physical_sources(ds)):
        return None
    keys=population['keys'];sources=[];ids=set(population.get('rules',[]))
    for field in keys:
        value=ds.get('fields',{}).get(field,{})
        if isinstance(value,dict):ids.update(value.get('rules',[]))
    for idx,src in enumerate(views):
        item={'source_index':idx,**{k:deepcopy(src[k]) for k in ('sheet','header_row','header_rows') if k in src}}
        for kind in ('columns','constants','absent_fields'):
            if isinstance(src.get(kind),dict):item[kind]={f:deepcopy(src[kind][f]) for f in keys if f in src[kind]}
        sources.append(item)
    return {'dataset':ident,'keys':list(keys),'sources':sources,
            'rules':{rid:{k:deepcopy(catalogue[rid][k]) for k in ('quote','phase','source') if k in catalogue[rid]} for rid in sorted(ids) if isinstance(catalogue.get(rid),dict)},
            'note':'这是当前完整候选真正的主对象键及物理来源；其他字段只是实际取数/比较/属性，不能因同名或引用同一规则就当作主键。仍须逐项核查实际原文。'}


def actual_primary_relation_coverage(catalog, local_data, local_specs, primary_specs, population, basis, period):
    """Report actual key comparisons, not a guessed relationship authority.

    Only compare a real declared complete key against the already admitted
    primary-object domain. The engine's normalized source rows are used as
    read; extra reference rows never become primary objects. This also works
    when a reference header differs from the canonical field name.
    """
    from collections import defaultdict
    from openpyxl.utils import column_index_from_string
    from bonus_core.data.period import Period
    if not isinstance(population,dict) or not isinstance(basis,dict):return {}
    target=population.get('dataset');primary=primary_specs.get(target,{})
    keys=population.get('keys',[]);objects=basis.get('projects',{})
    if not isinstance(keys,list) or not keys or any(not isinstance(k,str) for k in keys) or basis.get('key_fields')!=keys or not isinstance(objects,dict) or not objects:return {}
    if any(not isinstance(o,dict) or not isinstance(o.get('key_values'),dict) or not set(keys)<=set(o['key_values']) for o in objects.values()):return {}
    window=Period.parse(period)
    def physical_columns(spec,fields):
        result=[]
        for src in spec.get('sources',[]):
            sheet=catalog.sheets.get(src.get('sheet'));h=src.get('header_row')
            if sheet is None or type(h) is not int:continue
            cols={}
            for field in fields:
                col=src.get('columns',{}).get(field)
                if isinstance(col,dict):col=col.get('column')
                if not isinstance(col,str):continue
                try:heading=sheet.header_label(src,column_index_from_string(col),verify=True)
                except (ValueError,TypeError,KeyError,IndexError,ProgramError):continue
                cols[field]={'cell':f'{sheet.file}/{sheet.name}!{col}{h}','heading':str(heading)}
            if cols:result.append({'sheet':sheet.id,'columns':cols})
        return result
    def present(value):return value is not None and value!=''
    proofs={}
    for name,spec in sorted(local_specs.items()):
        actual=local_data.get(name)
        if actual is None:continue
        for i,rel in enumerate(spec.get('relationships',[])):
            if not isinstance(rel,dict):continue
            fields=rel.get('fields',[]);target_fields=rel.get('target_fields',[])
            if not isinstance(fields,list) or not isinstance(target_fields,list) or any(not isinstance(f,str) for f in fields+target_fields):continue
            if (rel.get('target')!=target or len(fields)!=len(keys) or len(set(fields))!=len(keys)
                    or len(target_fields)!=len(keys) or set(target_fields)!=set(keys) or not set(fields)<=set(actual.fields)):
                continue
            domain={tuple(o['key_values'][f] for f in target_fields):o for o in objects.values()}
            if len(domain)!=len(objects) or any(not all(map(present,k)) for k in domain):continue
            temporal=[f for f,t in zip(fields,target_fields) if spec.get('fields',{}).get(f,{}).get('kind') in ('month','date')
                      and primary.get('fields',{}).get(t,{}).get('kind') in ('month','date')]
            scope_field=temporal[0] if len(temporal)==1 and window is not None else None
            index=defaultdict(list);outside=unknown=missing=0
            for row in actual.rows:
                if scope_field:
                    within=window.contains(row.values[scope_field])
                    if within is None:unknown+=1;continue
                    if not within:outside+=1;continue
                key=tuple(row.values.get(f) for f in fields)
                if not all(map(present,key)):missing+=1;continue
                index[key].append(row.source)
            shared=set(domain)&set(index)
            examples=[{'key':list(k),'reference_record':index[k][0],
                'primary_record':(domain[k].get('sources') or [None])[0]} for k in sorted(shared,key=repr)[:3]]
            local_columns=physical_columns(spec,fields);primary_columns=physical_columns(primary,target_fields)
            proofs[f'{name}:{i}']={'dataset':name,'relationship_index':i,'target':target,
                'fields':list(fields),'target_fields':list(target_fields),'actual_rule_ids':list(rel.get('rules',[])),
                'actual_reference_columns':local_columns,'actual_primary_columns':primary_columns,
                'current_primary_objects':len(domain),'primary_objects_matched':len(shared),'primary_objects_unmatched':len(domain)-len(shared),
                'distinct_reference_keys':len(index),'reference_keys_not_in_primary_domain':len(set(index)-set(domain)),
                'primary_objects_with_multiple_reference_rows':sum(len(index[k])>1 for k in shared),
                'reference_rows_in_comparison':sum(map(len,index.values())),'reference_rows_outside_period':outside,
                'reference_rows_unknown_period':unknown,'reference_rows_missing_key':missing,'actual_period_field':scope_field,
                'actual_period':window.label if scope_field else None,'actual_same_key_examples':examples,
                'key_evidence_digest':fingerprint({'primary':sorted(domain,key=repr),'reference':sorted(index,key=repr)}),
                'read_only':'按引擎真实原值和当前已参加核算的主对象完整键逐项比较；不是批准新关联、未来保证或金额。额外辅助记录不得新增主对象，当前适用原文及真正冲突仍须独立核验。'}
    return proofs


def _actual_structure_columns(catalog, ident, ds, population):
    """Read-only physical context for structure review. Never infer a binding from a label."""
    if catalog is None:
        return None
    import json
    import re
    from openpyxl.utils import column_index_from_string, get_column_letter
    from bonus_agent.source_workbook import FormulaCell

    # Prioritize the keys the structural reviewer needs. Direct columns only:
    # constants, absent fields and unpivot labels have different evidence.
    keys = set((ds.get('grain') or {}).get('keys', []))
    if isinstance(population, dict) and population.get('dataset') == ident:
        keys.update(population.get('keys', []))
    for rel in ds.get('relationships') or []:
        if isinstance(rel, dict):
            keys.update(rel.get('fields', []))
    sources = ds['sources']
    proof = {
        'read_only': '按当前候选读取的原件表头，header_cells 为实际表头坐标，合并表头标出锚点。'
                     '字段名与表头不同本身不构成冲突。按原文核对业务含义，列绑定由字段片负责。'
                     'omitted 是未展示的直接列绑定数，不代表缺列。',
        'sources': [], 'omitted': sum(len(src['columns']) for src in sources),
    }
    def size(obj):
        return len(json.dumps(obj, ensure_ascii=False).encode('utf8'))

    remaining = 8192 - size(proof)
    groups = {}
    count = 0
    for priority in (True, False):
        for i, src in enumerate(sources):
            sheet = catalog.sheets.get(src.get('sheet'))
            if sheet is None or sheet.id != src.get('sheet') or type(src.get('header_row')) is not int:
                continue
            try:
                rows = sheet.header_indices(src)
            except ValueError:
                continue
            for field, binding in sorted(src['columns'].items()):
                if (field in keys) != priority:
                    continue
                col = binding.get('column') if isinstance(binding, dict) else binding
                if not isinstance(col, str) or not re.fullmatch(r'[A-Z]{1,3}', col):
                    continue
                try:
                    ci = column_index_from_string(col)
                    cells = []
                    for row in rows:
                        if ci > len(sheet.rows[row-1]):
                            continue
                        r, c = sheet.merge_anchor(row, ci)
                        raw = sheet.rows[r-1][c-1]
                        if isinstance(raw, FormulaCell) and sheet.resolver is None:
                            raise ValueError('未核验的公式表头')
                        cell = f'{get_column_letter(c)}{r}'
                        if raw not in (None, '') and cell not in cells:
                            cells.append(cell)
                    heading = sheet.header_label(src, ci, verify=True)
                except (ValueError, TypeError, KeyError, IndexError, ProgramError):
                    continue
                if not cells or heading in (None, ''):
                    continue
                entry = {'column': col, 'header_cells': cells, 'heading': str(heading)}
                group = groups.get(i) or {'source_index': i, 'sheet': sheet.id, 'file': sheet.file,
                                          'name': sheet.name, 'bindings': {}}
                # Include group metadata and separators. Never truncate an original heading.
                cost = size({field: entry}) + (0 if i in groups else size(group) + 2)
                if cost > remaining:
                    continue
                remaining -= cost
                groups[i] = group
                group['bindings'][field] = entry
                count += 1
                if count >= 48:
                    break
            if count >= 48:
                break
        if count >= 48:
            break
    if not groups:
        return None
    proof['sources'] = [groups[i] for i in sorted(groups)]
    proof['omitted'] -= count
    return proof


def _literal_headers(catalog, src):
    """Read current header layers, without resolving unrelated formulas or trusting their caches."""
    from openpyxl.utils import get_column_letter
    from bonus_agent.source_workbook import unresolved
    sheet = catalog.sheets.get(src.get('sheet'))
    if sheet is None or sheet.id != src.get('sheet') or type(src.get('header_row')) is not int:
        return {}
    try:
        rows = sheet.header_indices(src)
        headers = {}
        for col in range(1, max(len(sheet.rows[r - 1]) for r in rows) + 1):
            anchors = (sheet.merge_anchor(r, col) for r in rows if col <= len(sheet.rows[r - 1]))
            if any(unresolved(sheet.rows[r - 1][c - 1]) for r, c in anchors):
                continue
            headers[get_column_letter(col)] = sheet.header_label(src, col, verify=True)
        return headers
    except (ValueError, TypeError, IndexError, ProgramError):
        return {}


def _actual_same_header_field_roles(ident,ds,population,profiles,catalogue,actual_catalog=None):
    """Show read-only sibling columns even if their fields are in other facets."""
    from bonus_agent.adaptive_rules import normalized
    from bonus_agent.adaptive_reference_evidence import reference_observation
    from openpyxl.utils import column_index_from_string
    groups=[];primary=set(population.get('keys',[])) if isinstance(population,dict) and population.get('dataset')==ident else set()
    grain=ds.get('grain_contract') or ds.get('grain') or {}
    grain=set(grain if isinstance(grain,list) else grain.get('keys',[]))
    observations={rid:ref for rid,item in catalogue.items() if isinstance(item,dict) and (ref:=reference_observation(item.get('quote','')))}
    for i,src in enumerate(_physical_sources(ds)):
        if actual_catalog is not None:
            header=_literal_headers(actual_catalog,src)
        else:
            # Keep the existing two-bound-field preview for legacy callers only.
            profile=next((p for p in profiles if _profile_id(p)==src.get('sheet')),None)
            if not profile:
                continue
            header=next((h.get('cells') for h in profile.get('header_candidates',[]) if isinstance(h,dict) and h.get('row')==src.get('header_row') and isinstance(h.get('cells'),dict)),None)
        if not header:continue
        occurrences={}
        for col,label in header.items():
            if not isinstance(col,str) or not isinstance(label,str) or not normalized(label):continue
            try:column_index_from_string(col)
            except ValueError:continue
            occurrences.setdefault(normalized(label),[]).append(col)
        for heading,actual_columns in sorted(occurrences.items(),key=lambda x:min(map(column_index_from_string,x[1]))):
            if len(actual_columns)<2:continue
            actual_columns.sort(key=column_index_from_string);bindings=[]
            for field,binding in sorted(src.get('columns',{}).items()):
                col=binding.get('column') if isinstance(binding,dict) else binding
                if col not in actual_columns:continue
                bindings.append({'field':field,'column':col,'occurrence':actual_columns.index(col)+1,
                                 'is_population_key':field in primary,'is_dataset_key':field in grain})
            bound={b['column'] for b in bindings}
            selected={b['column'] for b in bindings if b['is_population_key']}
            if len(bound)<2 and not (actual_catalog is not None and selected):
                continue
            comparison=[]
            for rid,obs in sorted(observations.items()):
                if obs['heading']==heading and set(obs['columns'])<=set(actual_columns):
                    item={'rule':rid,'quote':catalogue[rid]['quote'],'historically_observed_column':obs['selected'],
                          'counts_are_targets':False}
                    if len(selected)==1 and selected.issubset(obs['columns']):
                        item.update(selected_column=next(iter(selected)),alternate_columns=[c for c in obs['columns'] if c not in selected])
                    comparison.append(item)
            groups.append({'dataset':ident,'source_index':i,'sheet':src['sheet'],'header_row':src.get('header_row'),'heading':heading,
                           'physical_columns':actual_columns,'unbound_columns':[c for c in actual_columns if c not in bound],
                           'fields':bindings,'actual_comparison_rules':comparison})
    return groups


def _actual_unpivot_labels(catalog,ds,period):
    if catalog is None:return []
    from bonus_agent.adaptive_sources import _unpivot_view
    results=[]
    for index,src in enumerate(ds.get('sources',[])):
        if not src.get('unpivot'):continue
        # The complete actual candidate was validated before segmentation.
        # Reuse the real physical header conversion, not an inferred parser.
        sheet=catalog.sheets.get(src.get('sheet'))
        if sheet is None:continue
        u,cols=_unpivot_view(sheet,src,ds['fields'],period,'reference_mapping')
        results.append({'source_index':index,'sheet':sheet.id,'label_field':u['label'],'value_field':u['value'],
            'label_kind':ds['fields'][u['label']]['kind'],'actual_columns':[{'column':v['column'],'header_source':v['header_source'],
            'actual_heading':v['heading'],'actual_converted_label':v['label']} for v in cols],
            'label_is_field_id_not_parser':True})
    return results


def verified_wide_view_question(catalog,state,node,question,evidence,period):
    """Only withdraw a technical representation question with an actual draft.

    The long view must already bind the very same physical header and amount
    columns; its locally validated full draft and event must corroborate it.
    Real questions about missing values, choice of source, or business policy
    are not resolved by this proof and no financial answer is generated.
    """
    import re
    from bonus_agent.adaptive_rules import normalized
    if node not in ('scope_mapping','reference_mapping','adaptive/roster/mapping') or question.get('answer') or question.get('decision_type')!='binding':return None
    text=str(question.get('text',''));opts=question.get('options') or []
    if not isinstance(opts,list) or len(opts)!=2 or not re.search(r'当前候选|候选字段|候选.{0,20}绑定',text):return None
    if not any(re.search(r'长表|拆成|拆行|展开|逆透视',str(o)) for o in opts) or not any(re.search(r'保留宽表|保留原.{0,4}列|维持宽表',str(o)) for o in opts):return None
    if any(re.search(r'归零|舍入|费率|扣款|暂扣|跨期|分配|剔除|排除|额外|忽略|替换来源|按.{0,12}平均',str(o)) for o in opts):return None
    pending=state.get('adaptive_mapping_pending',{}).get(node) or {};candidate=pending.get('candidate')
    if not isinstance(candidate,dict) or fingerprint(candidate)!=pending.get('digest'):return None
    if not any(e.get('node')==node+'/分片待审核合同' and e.get('status')=='PASS' and e.get('result',{}).get('candidate_digest')==pending['digest'] for e in state.get('events',[])):return None
    actual=[]
    for ident,ds in candidate.get('datasets',{}).items():
        if not re.search(r'(?<![\w])'+re.escape(ident)+r'(?![\w])',text):continue
        for proof in _actual_unpivot_labels(catalog,ds,period):
            if proof['label_kind']!='month' or not all(f in text for f in (proof['label_field'],proof['value_field'])):continue
            cols=proof['actual_columns'];locations={v['header_source']:v['actual_heading'] for v in cols}
            if not evidence or not all(e.get('ok') and e.get('kind')=='physical_cell' and e.get('file') in locations and normalized(e.get('quote',''))==normalized(locations[e['file']]) for e in evidence):continue
            if len(cols)<2:continue
            actual.append({'dataset':ident,'candidate_digest':pending['digest'],**proof,'representation_only':True})
    return actual[0] if len(actual)==1 else None


def mapping_relationship_context(datasets,external,catalogue,catalog=None):
    """Every globally reviewed relationship retains its own exact rule evidence.

    Cross-source names need not be identical. The original rule can explicitly
    pair differently named physical columns. Give the global reviewer those
    actual citations and bounded original value examples from the two columns,
    not the full unrelated rule register or an invented value match.
    """
    from openpyxl.utils.cell import column_index_from_string
    all_specs={**(external if isinstance(external,dict) else {}),**datasets}
    evidence=[];rule_ids=set();value_cache={}
    def column_values(dataset,field):
        key=(dataset,field)
        if key in value_cache:return value_cache[key]
        ds=all_specs.get(dataset) or {};rows={};headers=[]
        sources=ds.get('physical_bindings') or ds.get('sources') or []
        if catalog is not None:
            for src in sources:
                if not isinstance(src,dict) or src.get('sheet') not in catalog.sheets:continue
                col=src.get('columns',{}).get(field)
                if isinstance(col,dict):col=col.get('column')
                if not isinstance(col,str):continue
                sheet=catalog.sheets[src['sheet']];ci=column_index_from_string(col);h=src.get('header_row')
                if type(h)is not int or not 1<=h<=len(sheet.rows):continue
                header=sheet.header_label(src,ci,verify=True)
                loc=f'{sheet.file}/{sheet.name}!{col}'
                headers.append({'column':loc+str(h),'heading':str(header)})
                start=src.get('start_row',h+1);end=min(src.get('end_row',len(sheet.rows)),len(sheet.rows))
                # Values are physical examples, not a new full join/selection
                # or cardinality calculation. Ignore any declared excluded row.
                skip=[]
                for item in src.get('skip',[]):
                    if isinstance(item,dict) and isinstance(item.get('column'),str):
                        skip.append((column_index_from_string(item['column']),{str(v).strip() for v in item.get('values',[])}))
                for ri in range(start,end+1):
                    raw=sheet.rows[ri-1]
                    if any(a<=len(raw) and str(raw[a-1]).strip() in vals for a,vals in skip):continue
                    if ci>len(raw) or raw[ci-1] in (None,''):continue
                    val=raw[ci-1];normalized=str(val).strip().casefold()
                    if normalized and normalized not in rows:rows[normalized]={'cell':loc+str(ri),'raw':str(val)}
        result={'headers':headers,'raw_values':rows};value_cache[key]=result;return result

    for ident,ds in sorted(datasets.items()):
        for rel in ds.get('relationships') or []:
            target=rel.get('target') if isinstance(rel,dict) else None
            if target not in all_specs:continue
            fields=rel.get('fields',[]);targets=rel.get('target_fields',[])
            if len(fields)!=len(targets) or not fields:continue
            refs=set(rel.get('rules',[]));rule_ids.update(refs)
            samples=[]
            for field,other in zip(fields,targets):
                # Same-ID columns already have structural review. The actual
                # discrepancy needs the physical values of differently named
                # fields; no numeric aggregate or financial parameter is made.
                if field==other:continue
                a=column_values(ident,field);b=column_values(target,other)
                if not a['headers'] or not b['headers']:continue
                common=sorted(set(a['raw_values'])&set(b['raw_values']))
                samples.append({'local_field':field,'target_field':other,
                    'local_headers':a['headers'],'target_headers':b['headers'],
                    'same_text_examples':[{'local':a['raw_values'][k],'target':b['raw_values'][k]} for k in common[:4]],
                    'local_distinct_raw_example_count':len(a['raw_values']),'target_distinct_raw_example_count':len(b['raw_values']),
                    'sample_meaning':'实际物理列的原始文本示例；示例按去首尾空格和大小写整理寻找同值，不是核算匹配率、项目全集或规则授权；真实关系依当前类型、期间和规则独立核验。'})
            evidence.append({'dataset':ident,'fields':fields,'target':target,'target_fields':targets,'cardinality':rel.get('cardinality'),
                             'actual_rule_ids':sorted(refs),**({'actual_physical_key_examples':samples} if samples else {})})
    if not evidence:return None
    actual=mapping_linked_rule_evidence({'rules':sorted(rule_ids)},catalogue)
    return {'relationships':evidence,'actual_relationship_rules':actual,
            'read_only':'原文引用与物理值均来自当前候选涉及的实际原件；表头不同不等于关联错。按每条关系自身的实际引文和物理值检查，不因该引文分到其他审核片段而提出不存在的材料疑义。'}


def mapping_review_facets(data,candidate,*,field_chunk=DEFAULT_FIELD_CHUNK,rule_chunk=12,actual_rule_catalogue=None,actual_catalog=None,actual_period=None):

    """Return a complete plan, or None when the supplied shape is unsupported.

    Structural/field packets preserve real array indexes and field paths.
    Global review receives the actual mapping summaries, physical inventory,
    and every real original rule (chunked, never truncated). A global issue
    may propose a minimal patch anywhere in the real full candidate, but all
    affected facets then require a new actual review.
    """
    datasets=candidate.get('datasets') if isinstance(candidate,dict) else None
    if not isinstance(datasets,dict) or not datasets:return None
    if any(not isinstance(ds,dict) or not isinstance(ds.get('fields'),dict) or not all(isinstance(f,dict) for f in ds['fields'].values())
           or not isinstance(ds.get('sources'),list) or not all(isinstance(s,dict) and isinstance(s.get('columns'),dict) and isinstance(s.get('absent_fields',{}),dict) and isinstance(s.get('constants',{}),dict) for s in ds['sources']) for ds in datasets.values()):return None
    if field_chunk<1 or rule_chunk<1:raise ValueError('review packet size must be positive')
    # Preserve original downstream binding obligations too. A rule assigned to
    # later calculation may require a specific physical source/field now.
    evidence_keys=_MAPPING_RULE_EVIDENCE
    evidence={k:v for k in evidence_keys if isinstance((v:=data.get(k)),dict)}
    rules=evidence.get('rules',{});all_rule_ids=set().union(*(set(v) for v in evidence.values()))
    profiles=data.get('physical_sheets',[]);profiles=profiles if isinstance(profiles,list) else []
    if not all(isinstance(x,dict) for x in profiles):return None
    summary={ident:_summary(ds) for ident,ds in datasets.items()}
    external=data.get('already_bound',{})
    population=deepcopy(candidate.get('population',data.get('population')))
    catalogue={**rules,**(actual_rule_catalogue or {})}
    facets=[];covered=[];reviewed_rules=set()
    def subset(ids):return {rid:deepcopy(rule) for rid,rule in rules.items() if rid in ids}
    def add(ident,kind,fragment,context,prefixes,*,global_scope=False,rule_ids=()):
        # These are sets of responsibilities/allowed paths, not business
        # sequences. Hash-randomised set order used to change the actual
        # request fingerprint after a process restart, charging for already
        # reviewed identical fragments. Canonicalise only derivative indexes;
        # keep the candidate's original source rows, lists and key order.
        rid=sorted(set(rule_ids));reviewed_rules.update(rid)
        prefixes=sorted(prefixes,key=lambda p:tuple((type(k).__name__,str(k)) for k in p))
        covered.extend(tuple(x) for x in prefixes)
        # Exact field/source citations from the actual current rule register,
        # not a second full set of all business rules. Keep global summary
        # IDs visible as an index without duplicating their full quotations.
        context=deepcopy(context)
        context.pop('actual_linked_rule_references',None)
        if linked:=mapping_linked_rule_evidence(fragment,actual_rule_catalogue,context.get('rules',{})):
            context['actual_linked_rule_references']=linked
        if global_scope and isinstance(actual_rule_catalogue,dict):
            known=_rule_ids(candidate)&set(actual_rule_catalogue)
            if known:context['actual_candidate_rule_index']={r:actual_rule_catalogue[r].get('phase') for r in sorted(known)}
        facets.append({'id':ident,'kind':kind,'candidate':fragment,'input':context,'allowed_paths':[list(x) for x in prefixes],
                       'global_scope':global_scope,'rule_ids':rid})
    def compact_external(value,ids=None):
        if not isinstance(value,dict):return value
        return {k:{f:v[f] for f in ('label','purpose','grain','grain_contract','relationships','fields','sources','physical_bindings','rules') if f in v} if isinstance(v,dict) else v for k,v in value.items() if ids is None or k in ids}
    base={'period':data.get('period'),'actual_population':population}
    if primary:=_actual_primary_key_bindings(population,datasets,external,catalogue):base['actual_primary_key_bindings']=primary
    verified=data.get('program_verified_candidate_evidence') or {}
    if verified and verified.get('candidate_digest')!=fingerprint(candidate):
        data={k:v for k,v in data.items() if k!='program_verified_candidate_evidence'};verified={}
    relation_proofs=verified.get('actual_primary_key_relationships',{})
    primary_roles=[]
    primary_id=population.get('dataset') if isinstance(population,dict) else None
    if actual_catalog is not None and primary_id not in datasets and isinstance(external,dict):
        prior=external.get(primary_id)
        if isinstance(prior,dict):
            primary_roles=_actual_same_header_field_roles(primary_id,prior,population,profiles,catalogue,actual_catalog)
    for ident,ds in sorted(datasets.items()):
        root=('datasets',ident);related_sheets=_physical_ids(ds)
        for rel in ds.get('relationships') or []:
            if isinstance(rel,dict) and rel.get('target') in summary:related_sheets.update(s.get('sheet') for s in summary[rel['target']]['sources'])
        targets={rel.get('target') for rel in ds.get('relationships') or [] if isinstance(rel,dict)}
        if isinstance(population,dict):targets.add(population.get('dataset'))
        prior_sources=compact_external(external,targets)
        related_sheets.update(_physical_ids(prior_sources))
        source_profiles=[deepcopy(s) for s in profiles if _profile_id(s) in related_sheets]
        actual_rules=_rule_ids(ds);structure_summary={k:deepcopy(summary[ident][k]) for k in ('label','purpose','grain','relationships','rules')}
        structure_summary['field_catalogue']={k:{f:v[f] for f in ('label','kind','nullable','unit') if f in v} for k,v in ds['fields'].items()}
        structure_summary['bound_source_fields']=[{'source':s.get('sheet'),'fields':sorted(s.get('columns',{})),'constants':sorted(s.get('constants',{})),'absent_fields':sorted(s.get('absent_fields',{}))} for s in ds['sources']]
        context={**base,'already_bound':prior_sources,'dataset_id':ident,'physical_sheets':source_profiles,'actual_dataset_schema':structure_summary,
            'rules':subset(actual_rules),'other_dataset_keys':{k:{'grain':v['grain'],'fields':sorted(v['fields']),'sources':[s.get('sheet') for s in v['sources']]} for k,v in summary.items() if k!=ident}}
        if relevant:={k:v for k,v in relation_proofs.items() if v.get('dataset')==ident}:
            context['actual_primary_key_relationships']=deepcopy(relevant)
        if expanded:=_actual_unpivot_labels(actual_catalog,ds,actual_period or data.get('period')):context['actual_unpivot_label_values']=expanded
        structure={k:deepcopy(v) for k,v in ds.items() if k not in ('fields','sources')}
        source_structures=[{k:deepcopy(v) for k,v in s.items() if k not in ('columns','constants','absent_fields')} for s in ds['sources']]
        prefixes=[(*root,k) for k in ds if k not in ('fields','sources')]
        if not ds['fields']:prefixes.append((*root,'fields'))
        structure_context = dict(context)
        if bindings := _actual_structure_columns(actual_catalog, ident, ds, population):
            structure_context['actual_structure_column_bindings'] = bindings
        if len(source_structures)>2:
            # Dataset-level semantics and actual per-source range/exclusion
            # facts have different review duties. Preserve array indexes in
            # each physical packet without repeating all physical previews.
            header_only=[{k:deepcopy(v) for k,v in s.items() if k!='preview'} for s in source_profiles]
            add('structure_'+fingerprint(ident)[:14],'structure',{'datasets':{ident:structure}},
                {**structure_context,'physical_sheets':header_only,'actual_source_structures':source_structures},prefixes,rule_ids=actual_rules&set(rules))
            for i,source_part in enumerate(source_structures):
                sid=source_part.get('sheet');source_paths=[(*root,'sources',i,k) for k in source_part]
                structural_sources=[deepcopy(s) if j==i else {'sheet':s.get('sheet')} for j,s in enumerate(source_structures)]
                src_context={**context,'physical_sheets':[p for p in source_profiles if _profile_id(p) in _physical_ids(ds['sources'][i])],
                    'reviewed_source_index':i,'other_source_indexes_read_only':True,'actual_source_sheet':sid}
                add('source_'+fingerprint([ident,i,sid])[:14],'source',{'datasets':{ident:{'sources':structural_sources}}},src_context,source_paths,rule_ids=actual_rules&set(rules))
        else:
            structure['sources']=source_structures
            prefixes.extend((*root,'sources',i,k) for i,s in enumerate(source_structures) for k in s)
            if not ds['sources']:prefixes.append((*root,'sources'))
            add('structure_'+fingerprint(ident)[:14],'structure',{'datasets':{ident:structure}},structure_context,prefixes,rule_ids=actual_rules&set(rules))
        fields=sorted(ds['fields'])
        header_roles=_actual_same_header_field_roles(ident,ds,population,source_profiles,catalogue,actual_catalog)
        if actual_catalog is not None and ident==primary_id:
            primary_roles=header_roles
        # A physically bound unknown field is not silently omitted; the
        # complete validator must catch it before segmented review.
        if any((set(s.get('columns',{}))|set(s.get('constants',{}))|set(s.get('absent_fields',{})))-set(fields) for s in ds['sources']):return None
        for offset in range(0,len(fields),field_chunk):
            names=fields[offset:offset+field_chunk];part={'fields':{f:deepcopy(ds['fields'][f]) for f in names},'sources':[]};prefixes=[(*root,'fields',f) for f in names]
            for i,s in enumerate(ds['sources']):
                projected={k:deepcopy(s[k]) for k in ('sheet','header_row','start_row','end_row') if k in s}
                for key in ('columns','constants','absent_fields'):
                    if key not in s:continue
                    projected[key]={f:deepcopy(v) for f,v in s[key].items() if f in names}
                    prefixes.extend((*root,'sources',i,key,f) for f in names if f in s[key])
                    if not s[key] and offset==0:prefixes.append((*root,'sources',i,key))
                part['sources'].append(projected)
            selected=_rule_ids(part)|set(ds.get('rules',[]))
            # Keep full actual headers, source range/keys, and the relevant
            # original clauses. The fragment's other fields are intentionally
            # absent; their identities remain in the read-only summary.
            read_only={k:summary[ident][k] for k in ('label','purpose','grain','relationships')}
            read_only['field_catalogue']={k:{f:v[f] for f in ('label','kind','nullable','unit') if f in v} for k,v in ds['fields'].items()}
            group_roles=[g for g in header_roles if set(names)&{x['field'] for x in g['fields']}]
            add('fields_'+fingerprint([ident,names])[:14],'fields',{'datasets':{ident:part}},
                {**context,'actual_dataset_schema':read_only,'rules':subset(selected),'reviewed_fields':names,
                 **({'actual_same_header_field_roles':group_roles} if group_roles else {})},prefixes,rule_ids=selected&set(rules))
    root_part={k:deepcopy(v) for k,v in candidate.items() if k!='datasets'}
    # Keep actual header candidates even for a source missing from the proposed
    # binding. Otherwise no independent reviewer can detect an omitted table.
    inventory=[{k:deepcopy(v) for k,v in p.items() if k in ('id','sheet','sheet_id','file','name','physical_sheet_name','contract_sheet_value','rows','row_count','material_kind','header_candidates')} for p in profiles]
    global_context={**base,'already_bound':compact_external(external),'all_actual_dataset_bindings':summary,'physical_inventory':inventory}
    if relationships:=mapping_relationship_context(datasets,external,catalogue,actual_catalog):
        global_context['actual_relationship_evidence']=relationships
    for key,val in data.items():
        if key not in {'period','physical_sheets','already_bound','population','actual_same_header_field_roles',*evidence}:
            global_context[key]=deepcopy(val)
    if root_part.get('checks'):
        from bonus_agent.source_address_hints import REFERENCE_QUERY_HELP
        global_context['check_expression_protocol']=REFERENCE_QUERY_HELP
    # Carry only the primary-key groups across global rule chunks. Quotes stay
    # in their own packets. An observed historical column is not an approval.
    for group in primary_roles:
        if not any(b['is_population_key'] for b in group['fields']):
            continue
        history=[{k:x[k] for k in ('rule','historically_observed_column','counts_are_targets')}
                 for x in group['actual_comparison_rules']]
        global_context.setdefault('actual_same_header_field_roles',[]).append({**group,'actual_comparison_rules':history})
    if 'actual_same_header_field_roles' in global_context:
        global_context['same_header_note']='is_population_key 标明当前候选主键。历史观察不代表本次确认或匹配结果，须按本批原件、规则和实际完整键核对。'
    # The complete population/checks and cross-object associations are not
    # inferred by unioning isolated field verdicts.
    rule_list=sorted(all_rule_ids)
    batches=[rule_list[i:i+rule_chunk] for i in range(0,len(rule_list),rule_chunk)] or [[]]
    for i,ids in enumerate(batches):
        add('global_'+str(i),'global',deepcopy(root_part),{**global_context,**{k:{rid:deepcopy(v[rid]) for rid in ids if rid in v} for k,v in evidence.items()}},
            [(k,) for k in root_part],global_scope=True,rule_ids=ids)
    missing=[list(path) for path in _leaves(candidate) if not any(_prefix(path,p) for p in covered)]
    if missing or reviewed_rules!=all_rule_ids:return None
    return facets


def compact_global_tail(facets, *, retained=None):
    """Join a tiny rule overflow only when the full review context is unchanged.

    The splitter has already proved coverage. Retain every citation, including
    read-only links that the other packet shows as an owned rule. Never reuse
    a verdict from one of the inputs as a verdict on their union.
    """
    import json

    if len(facets) < 2:
        return facets
    a, b = facets[-2:]
    if any(f.get("kind") != "global" or f.get("global_scope") is not True for f in (a, b)):
        return facets
    left, right = a.get("rule_ids"), b.get("rule_ids")
    if (not isinstance(left, list) or not isinstance(right, list)
            or len(left) != 12 or len(right) not in (1, 2)
            or not all(isinstance(rid, str) and rid for rid in left + right)
            or left + right != sorted(set(left + right))):
        return facets
    if retained and (retained(a) or retained(b)):
        return facets

    def common(packet, varying):
        return {k: v for k, v in packet.items() if k not in varying}

    # Both facets must bind exactly the same complete candidate, paths and
    # source views. Unknown future context fields also have to match.
    varying = {"id", "input", "rule_ids"}
    if (not isinstance(a.get("candidate"), dict) or not isinstance(a.get("allowed_paths"), list)
            or fingerprint(common(a, varying)) != fingerprint(common(b, varying))):
        return facets
    x, y = a.get("input"), b.get("input")
    if not isinstance(x, dict) or not isinstance(y, dict) or not x.get("all_actual_dataset_bindings"):
        return facets
    links = "actual_linked_rule_references"
    varying = {*_MAPPING_RULE_EVIDENCE, links}
    if fingerprint(common(x, varying)) != fingerprint(common(y, varying)):
        return facets
    evidence = set(x) & set(_MAPPING_RULE_EVIDENCE)
    if evidence != set(y) & set(_MAPPING_RULE_EVIDENCE):
        return facets
    for ctx, ids in ((x, left), (y, right)):
        if not isinstance(ctx.get(links, {}), dict) or any(not isinstance(ctx[k], dict) for k in evidence):
            return facets
        if set().union(*(ctx[k] for k in evidence)) != set(ids):
            return facets

    # A linked quote is omitted by the splitter only if the same original
    # rule is present in this packet's rules. Reject stale or divergent links.
    joined = {}
    for ctx, other in ((x, y), (y, x)):
        for rid, link in ctx.get(links, {}).items():
            if not isinstance(rid, str) or not isinstance(link, dict):
                return facets
            if rid in joined and fingerprint(joined[rid]) != fingerprint(link):
                return facets
            if rid not in other.get(links, {}):
                rule = other.get("rules", {}).get(rid)
                if (not isinstance(rule, dict) or not rule.get("quote")
                        or any(fingerprint(rule.get(k)) != fingerprint(link.get(k))
                               for k in ("quote", "source", "unit"))
                        or rule.get("phase") != link.get("responsible_phase")):
                    return facets
            joined[rid] = link

    context = dict(x)
    for key in evidence:
        context[key] = {**x[key], **y[key]}
    if joined:
        context[links] = {k: joined[k] for k in sorted(joined)}
    result = dict(a, id="global_tail_" + fingerprint((a, b))[:14], input=context, rule_ids=left + right)

    def size(packet):
        return len(json.dumps(packet, ensure_ascii=False, default=str).encode("utf-8"))

    if size(result) > min(28 * 1024, max(size(a), size(b)) * 115 // 100):
        return facets
    return [*facets[:-2], deepcopy(result)]


def compact_reference_reviews(facets, candidate, *, retained=None):
    """Review one small physical table at a time, preserving every original path.

    The ordinary splitter and coverage check run first. Never combine a global
    check, multiple tables, ambiguous bindings, or a previously reviewed slice.
    """
    import json

    def merge(left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            merged = dict(left)
            for key, value in right.items():
                merged[key] = merge(left[key], value) if key in left else value
            return merged
        if fingerprint(left) != fingerprint(right):
            raise ValueError("different evidence")
        return left

    def simple_month_axis(ds, source, group, sa, sb):
        """A real, complete single-row header and its prior conversion must agree."""
        from openpyxl.utils import column_index_from_string
        from bonus_agent.source_months import month_heading
        from bonus_agent.adaptive_rules import normalized

        try:
            spec, sid, row = source["unpivot"], source["sheet"], source["header_row"]
            label, value, cols = spec["label"], spec["value"], spec["columns"]
            direct = source["columns"]
            if (spec.keys() - {"label", "value", "columns", "label_row", "rules"}
                    or spec.get("label_row", row) != row or source.get("header_rows", [row]) != [row]
                    or not isinstance(cols, list) or not 2 <= len(cols) <= 12
                    or not direct or set(direct) != set(ds["fields"]) - {label, value}
                    or label == value or ds["fields"][label]["kind"] != "month" or value not in ds["fields"]
                    or source.get("constants") or source.get("absent_fields") or sa.get("actual_same_header_field_roles")):
                return False
            (axis,) = sa["actual_unpivot_label_values"]
            if (sa["actual_unpivot_label_values"] != sb["actual_unpivot_label_values"]
                    or axis["source_index"] != 0 or group["source_index"] != 0 or axis["sheet"] != sid
                    or group["sheet"] != sid or axis["label_field"] != label or axis["value_field"] != value
                    or axis["label_kind"] != "month" or axis["label_is_field_id_not_parser"] is not True
                    or set(group["bindings"]) != set(direct)):
                return False
            (profile,) = [p for p in sa["physical_sheets"] if _profile_id(p) == sid]
            if profile["file"] != group["file"] or profile.get("physical_sheet_name", profile.get("sheet")) != group["name"]:
                return False
            (headers,) = [h["cells"] for h in profile["header_candidates"] if h["row"] == row]
            names = [normalized(h) for h in headers.values()]
            bound = list(direct.values()) + cols
            if (len(bound) != len(set(bound)) or any(not normalized(headers[c])
                    or names.count(normalized(headers[c])) != 1 for c in bound)):
                return False
            for field, col in direct.items():
                item = group["bindings"][field]
                if item["column"] != col or item["header_cells"] != [f"{col}{row}"] or item["heading"] != headers[col]:
                    return False
            first = column_index_from_string(cols[0])
            previous = None
            for i, (col, item) in enumerate(zip(cols, axis["actual_columns"], strict=True)):
                if (column_index_from_string(col) != first + i or item["column"] != col
                        or item["header_source"] != f'{group["file"]}/{group["name"]}!{col}{row}'
                        or item["actual_heading"] != headers[col]):
                    return False
                converted = month_heading(headers[col]).value(sa["period"])
                month = int(converted[:4]) * 12 + int(converted[4:])
                if converted != item["actual_converted_label"] or (previous is not None and month != previous + 1):
                    return False
                previous = month
            return True
        except (ValueError, LookupError, TypeError, AttributeError):
            return False

    def pair(a, b):
        if a["kind"] != "structure" or b["kind"] != "fields" or a["global_scope"] or b["global_scope"]:
            return None
        sa, sb = a["input"], b["input"]
        ident = sa["dataset_id"]
        ds = candidate["datasets"][ident]
        if (sb["dataset_id"] != ident or not 1 <= len(ds["fields"]) <= 6
                or len(ds["sources"]) != 1 or set(sb["reviewed_fields"]) != set(ds["fields"])
                or sb.get("actual_same_header_field_roles")):
            return None
        source = ds["sources"][0]
        proof = sa.get("actual_structure_column_bindings")
        if not proof or proof["omitted"] or len(proof["sources"]) != 1:
            return None
        bindings = proof["sources"][0]["bindings"]
        if "unpivot" in source:
            if not simple_month_axis(ds, source, proof["sources"][0], sa, sb):
                return None
        elif (set(source["columns"]) != set(ds["fields"]) or set(bindings) != set(ds["fields"]) or
              len({v["heading"].strip().casefold() for v in bindings.values()}) != len(bindings)):
            return None
        if retained and (retained(a) or retained(b)):
            return None
        # The original headers, previews and cited rules must agree. Keep
        # the full source, including the column mapping of every field.
        try:
            evidence = merge(sa, sb)
            structure = a["candidate"]["datasets"][ident]
            fields = b["candidate"]["datasets"][ident]
            combined = dict(structure, fields=fields["fields"],
                            sources=[merge(structure["sources"][0], fields["sources"][0])])
        except ValueError:
            return None
        if fingerprint(combined) != fingerprint(ds):
            return None
        rules = sorted(set(a["rule_ids"]) | set(b["rule_ids"]))
        if len(rules) > 8:
            return None
        result = dict(id="small_table_" + fingerprint(ident)[:14], kind="small_table",
                      candidate={"datasets": {ident: combined}}, input=evidence,
                      allowed_paths=a["allowed_paths"] + b["allowed_paths"],
                      global_scope=False, rule_ids=rules)
        def size(packet):
            return len(json.dumps(packet, ensure_ascii=False, default=str).encode("utf8"))

        # A longer shared source excerpt can dominate both packets. Allow
        # at most 25% growth over the larger slice, still bounded at 40 KiB.
        ceiling = max(20000, min(40 * 1024, max(size(a), size(b)) * 5 // 4))
        if size(result) > ceiling:
            return None
        return deepcopy(result)

    result = []
    for facet in facets:
        combined = pair(result[-1], facet) if result else None
        if combined:
            result[-1] = combined
        else:
            result.append(facet)
    return result


def validate_facet_review(facet,review,full_candidate,*,owner):
    """No full replacement, cross-packet unscoped changes or giant patches."""
    if not isinstance(review,dict) or review.get('status')!='REVISE':return
    patches=review.get('patches')
    if 'replacement' in review or not isinstance(patches,list) or not patches or len(patches)>12:
        raise ProgramError('分片复核只能返回至多12项实际局部补丁，不能整表替换；若有更多错误，先提交最小真实反例并重新审核受影响片段',owner=owner,kind='contract',details={'review_protocol':True,'facet':facet['id']})
    for p in patches:
        path=p.get('path') if isinstance(p,dict) else None
        if not isinstance(path,list) or not path or not isinstance(path[0],str) or path[0] not in full_candidate:
            raise ProgramError('分片复核必须引用完整候选中的实际根路径',owner=owner,kind='contract',details={'review_protocol':True,'facet':facet['id'],'path':path})
        if path[0] in ('authority_proofs','source_check_proofs','workflow_overview_proofs'):
            raise ProgramError('实际依据与来源核对回执由程序从当前真实原件重新验证，模型不能修改或创建该证明；发现真实反例时应修改实际取数/规则绑定或提交具体冲突',owner=owner,kind='contract',details={'review_protocol':True,'facet':facet['id'],'path':path})
        if path==['datasets'] or path[0]=='datasets' and len(path)==2 and path[-1] in full_candidate.get('datasets',{}):
            raise ProgramError('分片复核不得整份替换或删除已有数据集；只改实际有问题的原件字段、来源或条件',owner=owner,kind='contract',details={'review_protocol':True,'facet':facet['id'],'path':path})
        if not facet['global_scope'] and not any(_prefix(path,allowed) for allowed in facet['allowed_paths']):
            raise ProgramError('分片复核不得更改未负责的其他字段或数据集；全局一致性问题交给全局复核',owner=owner,kind='contract',details={'review_protocol':True,'facet':facet['id'],'path':path,'allowed_paths':facet['allowed_paths']})
