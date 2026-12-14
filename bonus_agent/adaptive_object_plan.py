"""Cross-phase calculation grain evidence, before any expensive mapping review.

Keep producer ownership separate from read-only dependencies. A later rule
can constrain the primary population without being executed in that node.
Only explicit source wording plus an exact physical schema can force a
particular table; ambiguous materials stay subject to normal model review.
"""
from __future__ import annotations

import re

from bonus_agent.adaptive_rules import normalized
from bonus_agent.adaptive_source_assertions import physical_schema_manifest, reference_lookup_statement, _headers
from bonus_core.engine.adaptive import ProgramError


_OBJECT_FIRST = re.compile(r'(?:先|首先)(?:在|按|以)([\u3400-\u9fffA-Za-z0-9_\-]{1,30}?)(?:层|粒度|维度|逐笔|逐项)(?:独立|分别)?(?:计算|核算|计奖)')
_OBJECT_EACH = re.compile(r'^(?:每份|每笔|每个|每项)([\u3400-\u9fffA-Za-z0-9_\-]{1,30}?)(?:独立|分别)(?:核算|计算|计奖)(?:后|再|然后)')


def source_plan(catalog, inventory, rules):
    """Extract bounded, actual source dependencies; never invent a business grain."""
    ordering=[];related=[];labels={};schemas={};lookups={}
    for rid,rule in rules.items():
        quote=rule['quote'];q=normalized(quote)
        source=rule.get('source') or {}
        if not source.get('file') or not source.get('where'):continue
        origin={'rule':rid,'quote':quote,'source':source,'owner':rule['phase']}
        # Use actual executable rule quotations, not headings, examples or
        # amounts from a reference workbook. Do not infer from a people field.
        if not re.match(r'^(?:例如|举例|假设|示例)',q):
            if m:=_OBJECT_FIRST.search(q) or _OBJECT_EACH.search(q):
                labels.setdefault(m[1],[]).append(origin);ordering.append(origin)
            elif re.search(r'(?:先|再|然后|之后).{0,40}(?:计算|核算|计奖|汇总|归属|发放|分配)',q) and re.search(r'层|粒度|维度|逐|按|每',q):
                ordering.append(origin)
            elif rule['phase'] in ('project_policy','roster','export') and (
                re.search(r'(?:每笔|每个|每项|逐).{0,30}(?:汇总|求和|计算|核算)',q)
                or re.search(r'(?:没有|无|未匹配).{0,45}(?:为0|取0|包括零|保留)',q)
                or re.search(r'(?:全部|所有).{0,25}(?:输出|保留).{0,20}(?:零|0)',q)):
                related.append(origin)
        if rule.get('source_effect')=='physical_schema_manifest':
            for schema in physical_schema_manifest(quote,allow_row=True) or []:
                schemas.setdefault(schema['table'],[]).append({**schema,'evidence':origin})
        if rule.get('source_effect')=='reference_lookup' and (spec:=reference_lookup_statement(quote)):
            lookups[rid]={**spec,'evidence':origin}
    physical={}
    for name,entries in schemas.items():
        forms={(tuple(e['fields']),tuple(e['keys'])) for e in entries}
        if len(forms)!=1:continue  # real conflicting documents are not a proof
        sheets=[sid for sid,s in catalog.sheets.items() if normalized(s.name)==name and inventory['sheets'].get(sid,{}).get('kind') in ('data','mixed')]
        if len(sheets)==1:physical[name]={'sheet':sheets[0],**entries[0]}
    proof=None
    if len(labels)==1:
        label,origins=next(iter(labels.items()))
        if label in physical:
            proof={'entity':label,**physical[label],'calculation_order_evidence':origins}
    # Only relevant cross-phase dependencies travel to scope and global review.
    # Original rules remain owned by their existing executable nodes.
    result={}
    if ordering:result['calculation_order']=ordering[:20]
    if related:result['related_scope_and_zero_cases']=related[:20]
    if physical:result['declared_physical_schemas']=physical
    for rid,spec in lookups.items():
        # A query by an order key can belong to a detail table even if the
        # payout population is contracts. Its binding is due at reference_mapping.
        primary=proof and spec['entity']==proof['entity']
        result.setdefault('primary_reference_lookups' if primary else 'reference_lookups',{})[rid]=spec
    if proof:result['exact_primary_object']=proof
    return result


def _bound_key(catalog,dataset,header):
    return [name for name in dataset['fields'] if (cols:=_headers(catalog,dataset,name)) and all(h==header for h,_ in cols)]


def verify_source_plan(catalog, inventory, rules, scope):
    """Recheck the actual current candidate before review, and on frozen replay.

    No automatic policy substitution: a wrong primary table requires a
    corrected real model contract. Missing auxiliary datasets may still be
    supplied by the next node. Existing bound datasets cannot claim a grain
    different from the exact source schema.
    """
    plan=source_plan(catalog,inventory,rules)
    population=scope['population'];datasets=scope['datasets'];primary=population['dataset'];main=datasets[primary]
    def fail(message,*,evidence,dataset=primary,**details):
        e=evidence['evidence'] if 'evidence' in evidence else evidence
        source=e['source']
        raise ProgramError(message,owner='scope_mapping',kind='binding',dataset=dataset,
            location=source['file']+'/'+source['where'],rules=[e['rule']],details={'failure_code':'cross_phase_primary_contract',
            'actual_source':e['quote'],'actual_material_conflict':False,**details})
    if expected:=plan.get('exact_primary_object'):
        actual_sheets=[s['sheet'] for s in main['sources']]
        if set(actual_sheets)!={expected['sheet']}:
            fail('实际原文明确先对该业务对象独立计算；本节点选错基础对象。请先更正population.dataset，不要仅修改错误数据集的键或筛选条件。',
                 evidence=expected['calculation_order_evidence'][0],expected_entity=expected['entity'],expected_physical_sheet=expected['sheet'],
                 actual_primary_dataset=primary,actual_physical_sheets=actual_sheets,required_key_headers=expected['keys'])
        keys=[_bound_key(catalog,main,h) for h in expected['keys']]
        if any(len(k)!=1 for k in keys) or set(population['keys'])!={k[0] for k in keys if len(k)==1}:
            fail('主对象键未对应原文明确的实际物理唯一键。',evidence=expected,expected_key_headers=expected['keys'],
                 candidate_fields=keys,actual_population_keys=population['keys'])
    for schema in plan.get('declared_physical_schemas',{}).values():
        for did,ds in datasets.items():
            if set(s['sheet'] for s in ds['sources'])!={schema['sheet']}:continue
            keys=[_bound_key(catalog,ds,h) for h in schema['keys']];grain=ds['grain']
            if any(len(k)!=1 for k in keys) or grain['kind']!='unique' or grain['duplicates']!='error' or set(grain['keys'])!={k[0] for k in keys if len(k)==1}:
                fail('已绑定实际工作表的唯一键结构与原文目录不一致；先修正本表grain，不要重新编制其他数据集。',evidence=schema,dataset=did,
                     expected_key_headers=schema['keys'],actual_grain=grain,candidate_fields=keys)
    for spec in plan.get('primary_reference_lookups',{}).values():
        if len(_bound_key(catalog,main,spec['key']))!=1:
            fail('原文指定从该基础对象字段查询参考值，当前主集合无法提供真实物理查询键；应先核对主对象选择和物理键绑定。',
                 evidence=spec,expected_entity=spec['entity'],expected_key_header=spec['key'],actual_primary_dataset=primary)
    return plan
