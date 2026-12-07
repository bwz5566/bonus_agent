"""Case-local scope for one award in a mixed incentive policy.

The user chooses the award, not a set of inferred financial parameters.
Models independently review the applicability of every physical rule group.
Only verified groups enter the shared compiler. Original files, excluded
group evidence, and their coordinates stay in the frozen scope contract.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from bonus_agent.adaptive_audit import deep_receipt
from bonus_agent.parsing.docs import md_table
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


LEGACY_VERSION = 'single_award_scope_v1'
PHYSICAL_VERSION = 'single_award_scope_v2'
VERSION = 'single_award_scope_v3'


def normalize_target(value):
    text = str(value or '').strip()
    if len(text) > 100 or any(ord(ch) < 32 for ch in text):
        raise ValueError('请填写一个明确的奖项名称（不超过100字），不要填写多个奖项或整份计算要求。')
    return text


def _fail(message, **details):
    raise ProgramError(message, owner='scope_mapping', kind='coverage',
                       details={'failure_code': 'award_scope', **details})


def group_manifest(catalog, units, *, version=VERSION):
    """Group complete native matrices and whole physical prose sources.

    Never allow one row of a native rate table, or its duplicate Markdown
    rendering, to be silently reclassified as a different award. Mixed
    inseparable groups must be clarified, not cut by guessed text offsets.
    """
    assigned = {}
    groups = {}
    for tid, table in catalog.tables.items():
        if table.sheet_name:
            continue  # spreadsheet data/parameter obligations retain existing gates
        members = [uid for uid, u in units.items() if u.get('table') == tid]
        if not members:
            continue
        # Word/PDF render the table both as a raw block and cell-wise evidence.
        # Tie them using the real physical location and exact rendered text.
        if table.file.lower().endswith(('.docx', '.pdf')):
            place = table.source_location or str(table.page)
            for uid, u in units.items():
                parent = (u.get('source_segment') or {}).get('parent', uid)
                source = catalog.blocks.get(parent, u)
                if (not u.get('table') and source.get('file') == table.file
                        and source.get('where') == place
                        and source.get('text', '').strip() == md_table(table.rows).strip()):
                    members.append(uid)
        if not members:
            continue
        groups[tid] = {'file': table.file, 'where': table.location(1, 1),
                       'title': table.title, 'table': tid,
                       'members': {uid: units[uid]['text'] for uid in members}}
        if version in (PHYSICAL_VERSION,VERSION):
            groups[tid]['title_sources']={uid:text for uid,text in table.title_sources}
        for uid in members:
            if uid in assigned:
                _fail('原件规则表位置重复，不能安全划分奖项。', unit=uid)
            assigned[uid] = tid
    for uid, u in units.items():
        if uid in assigned:
            continue
        parent = (u.get('source_segment') or {}).get('parent', uid)
        gid = parent
        g = groups.setdefault(gid, {'file': u['file'], 'where': u['where'],
                                    'title': u.get('title', ''), 'members': {}})
        g['members'][uid] = u['text']
        if u.get('authority'):
            g['authority'] = True
        # A spreadsheet rule may also be a physical input. Do not hide it
        # from the shared source/field coverage contract in this first stage.
        if any(s.file == u['file'] for s in catalog.sheets.values()):
            g['spreadsheet'] = True
    # Keep the original reading order rather than sending all matrices ahead
    # of their surrounding eligibility and scope paragraphs.
    rank = {uid: i for i, uid in enumerate(units)}
    ordered = dict(sorted(groups.items(), key=lambda kv: min(rank[uid] for uid in kv[1]['members'])))
    entries = list(ordered.items())
    for i, (gid, group) in enumerate(entries):
        adjacent = []
        for j in (i-1, i+1):
            if 0 <= j < len(entries) and entries[j][1]['file'] == group['file']:
                oid, near = entries[j]
                text = ' '.join(near['members'].values())
                adjacent.append({'group': oid, 'where': near['where'], 'context_only': text[-220:] if j < i else text[:220]})
        if adjacent:group['adjacent_context'] = adjacent
    return ordered


def _packet_groups(groups, *, max_chars=12000, max_groups=24):
    from bonus_agent.scope_shards import packet_chars
    packet = {}
    for gid, group in groups.items():
        if packet_chars({gid:group})>max_chars:
            _fail('单个物理组必须先生成完整实际原文分片，不能直接送入超长范围审核请求。',group=gid,
                  failure_code='award_scope_unit_too_large',blocked_without_request=True)
        if packet and (packet_chars({**packet,gid:group}) > max_chars or len(packet) >= max_groups):
            yield packet
            packet = {}
        packet[gid] = group
    if packet:
        yield packet


def scope_work_packets(groups):
    from bonus_agent.scope_shards import oversized
    small={}
    for gid,group in groups.items():
        if oversized(gid,group):
            for packet in _packet_groups(small):yield packet,False
            small={}
            yield {gid:group},True
        else:small[gid]=group
    for packet in _packet_groups(small):yield packet,False


def validate_decisions(groups, target, proposal):
    if not isinstance(proposal, dict) or set(proposal) != {'groups'} or not isinstance(proposal['groups'], dict) or set(proposal['groups']) != set(groups):
        _fail('奖项适用范围必须覆盖本组每一个真实原文位置，不能漏项或凭空增加。', expected=list(groups))
    for gid, rec in proposal['groups'].items():
        group = groups[gid]
        if not isinstance(rec, dict) or set(rec) != {'relation', 'award', 'quote', 'reason'}:
            _fail('奖项范围需逐组给出关系、奖项名称、原文证据和具体原因。', group=gid)
        relation = rec['relation']
        if relation not in ('target', 'shared', 'context', 'other') or any(not isinstance(rec[k], str) or not rec[k].strip() for k in ('award', 'quote', 'reason')):
            _fail('奖项范围或证据不完整；不确定的实际业务问题应先提出确认。', group=gid)
        # Evidence is exact, not a similar-string search. Semantic meaning is
        # deliberately left to the independent deep review, not this check.
        if not any(rec['quote'].strip() in text for text in group['members'].values()):
            _fail('奖项范围引用不在实际原文中。', group=gid, where=group['where'])
        if relation == 'target' and rec['award'] != target:
            _fail('选中目标与真实案卷的奖项目标不同。', group=gid, target=target)
        if relation == 'other':
            if rec['award'] == target or group.get('authority') or group.get('spreadsheet'):
                _fail('不得排除目标奖、实际财务答复或整表业务/规则义务；混合表请提供明确的本奖项规则范围。', group=gid)
    return proposal


def restore_catalog(catalog):
    """Each new source proof starts from the full actual catalogue."""
    if original := getattr(catalog, '_award_scope_original', None):
        catalog.tables, catalog.blocks = original[0].copy(), deepcopy(original[1])
        del catalog._award_scope_original
        del catalog._award_scope_allowed
        for key in ('_award_scope_contract','_award_scope_context','_award_scope_context_tables','_award_scope_context_parents'):
            if hasattr(catalog,key):delattr(catalog,key)


def restrict_units(catalog, units):
    allowed = getattr(catalog, '_award_scope_allowed', None)
    return units if allowed is None else {uid: u for uid, u in units.items() if uid in allowed}


def calculation_units(catalog,units):
    """Review apparent context for duties, but never use it as authority."""
    context=getattr(catalog,'_award_scope_context',frozenset())
    return {uid:u for uid,u in units.items() if uid not in context} if context else units


def validate_scope_obligations(catalog,obligations):
    scope=getattr(catalog,'_award_scope_contract',None)
    context=getattr(catalog,'_award_scope_context',frozenset())
    if not scope or not context:return
    conflicts=[]
    for gid,loc in scope['locations'].items():
        rules=[{'id':rid,'unit':v['unit'],'quote':v['quote'],'phase':v.get('phase'),'operation':v.get('operation')}
               for rid,v in obligations.items() if v['unit'] in context and v['unit'] in loc['units']]
        if rules:conflicts.append({'group':gid,'file':loc['file'],'where':loc['where'],'decision':scope['groups'][gid],
                                  'actual_obligations':rules})
    if conflicts:
        first=conflicts[0];where=f'{first["file"]}/{first["where"]}'
        tasks=[review.get('task',f'adaptive/award_scope/{n}') for n,review in enumerate(scope['reviews'],1)
               if set(review['groups']).intersection(x['group'] for x in conflicts)]
        from bonus_agent.scope_shards import repair_tasks_for_evidence
        for conflict in conflicts:
            proof=scope.get('large_group_proofs',{}).get(conflict['group'])
            if not proof:continue
            root=next((r.get('task',f'adaptive/award_scope/{n}') for n,r in enumerate(scope['reviews'],1)
                       if conflict['group'] in r['groups']),None)
            if root:tasks.extend(repair_tasks_for_evidence(proof['slices'],proof['slices'],proof['merges'],conflict['actual_obligations'],root))
        tasks=list(dict.fromkeys(tasks))
        raise ProgramError(f'《{where}》在奖项范围审核时被列为“仅背景”，但原文编制又识别出实际义务「{first["actual_obligations"][0]["quote"]}」。'
            f'必须先核对它是否适用于本次“{scope["target"]}”，不能直接将背景中的金额、条件或费率用于本奖。',
            owner='scope_mapping',kind='coverage',location=where,rules=[r['id'] for x in conflicts for r in x['actual_obligations']],
            details={'failure_code':'award_scope_context_conflict','target':scope['target'],'scope_conflicts':conflicts,
                     'repair_tasks':tasks,'source_digest':scope['source_digest']})


def finalize_scope(catalog,obligations):
    """The reviewed non-operative context stays in the audit, not bindings."""
    validate_scope_obligations(catalog,obligations)
    context=getattr(catalog,'_award_scope_context',frozenset())
    if not context:return
    context_tables=getattr(catalog,'_award_scope_context_tables',frozenset())
    parents=getattr(catalog,'_award_scope_context_parents',frozenset())
    catalog._award_scope_allowed=frozenset(set(catalog._award_scope_allowed)-set(context))
    catalog.tables={k:t for k,t in catalog.tables.items() if k not in context_tables}
    catalog.blocks={k:u for k,u in catalog.blocks.items() if k not in context and k not in parents}


def apply_scope(catalog, units, scope):
    """Re-prove the exact scope before using it in a frozen calculation."""
    if not isinstance(scope, dict) or scope.get('version') not in (VERSION,PHYSICAL_VERSION,LEGACY_VERSION):
        _fail('缺少当前版本的独立奖项范围合同。')
    target = normalize_target(scope.get('target'))
    strict=scope['version']!=LEGACY_VERSION
    groups = group_manifest(catalog, units,version=scope['version'])
    if not target or scope.get('source_digest') != fingerprint(groups):
        _fail('奖项范围与当前实际材料不一致，须重新核对所有适用条款。', target=target)
    choices = scope.get('groups')
    validate_decisions(groups, target, {'groups': choices})
    if scope.get('locations') != {gid: {'file': g['file'], 'where': g['where'], 'units': list(g['members'])} for gid, g in groups.items()}:
        _fail('奖项范围登记的来源位置与实际原件不一致。')
    large_receipts={}
    if scope['version']==VERSION:
        from bonus_agent.scope_shards import oversized,verify_large_group
        expected={gid for gid,g in groups.items() if oversized(gid,g)}
        proofs=scope.get('large_group_proofs',{})
        if not isinstance(proofs,dict) or set(proofs)!=expected:
            _fail('大型物理规则组缺少完整分片与汇合审核证明。',expected=sorted(expected))
        for gid in expected:
            decision,receipt=verify_large_group(gid,groups[gid],target,proofs[gid],validate_decisions)
            if fingerprint(decision)!=fingerprint(choices[gid]):
                _fail('大型物理规则组最终适用决定与实际汇合审核不一致。',group=gid)
            large_receipts[gid]=receipt
    reviewed = set()
    for review in scope.get('reviews', []):
        ids = review.get('groups', [])
        receipt = review.get('receipt', {})
        if not ids or len(ids) != len(set(ids)) or reviewed.intersection(ids) or not set(ids) <= set(groups) or not deep_receipt(receipt) or receipt.get('output') != fingerprint({'groups': {gid: choices[gid] for gid in ids}}) or review.get('source_digest') != fingerprint({gid: groups[gid] for gid in ids}):
            _fail('奖项范围缺少与当前原文及实际分组一致的独立深度审核凭证。')
        if any(gid in large_receipts for gid in ids) and (len(ids)!=1 or fingerprint(receipt)!=fingerprint(large_receipts[ids[0]])):
            _fail('大型规则组范围回执不是当前真实分片汇合的最终审核记录。')
        reviewed.update(ids)
    if reviewed != set(groups) or not any(v['relation'] == 'target' for v in choices.values()):
        _fail('未找到本次奖项的已审核真实规则，或仍有未独立审核的来源。', target=target)
    excluded = {uid for gid, v in choices.items() if v['relation'] == 'other' for uid in groups[gid]['members']}
    allowed = set(units) - excluded
    # Isolate the actual native parameter sources as well as textual rules.
    # Otherwise a subsequent formula might still select an excluded table.
    excluded_tables = {groups[gid]['table'] for gid, v in choices.items() if v['relation'] == 'other' and groups[gid].get('table')}
    catalog._award_scope_original = (catalog.tables.copy(), deepcopy(catalog.blocks))
    catalog._award_scope_allowed = frozenset(allowed)
    parents = {(units[uid].get('source_segment') or {}).get('parent', uid) for uid in excluded}
    catalog.tables = {k: t for k, t in catalog.tables.items() if k not in excluded_tables}
    catalog.blocks = {k: u for k, u in catalog.blocks.items() if k not in excluded and k not in parents}
    active = restrict_units(catalog, units)
    if strict:
        catalog._award_scope_contract=scope
        context={uid for gid,rec in choices.items() if rec['relation']=='context' for uid in groups[gid]['members']}
        catalog._award_scope_context=frozenset(context)
        catalog._award_scope_context_tables=frozenset(groups[gid]['table'] for gid,rec in choices.items() if rec['relation']=='context' and groups[gid].get('table'))
        catalog._award_scope_context_parents=frozenset((units[uid].get('source_segment') or {}).get('parent',uid) for uid in context)
        # Page prose is only a presentation hint; retain a fragment solely
        # when its entire physical group was verified target/shared.
        effective_parents={(units[uid].get('source_segment') or {}).get('parent',uid)
                          for uid in allowed-context}
        rebuilt={}
        for tid,t in catalog.tables.items():
            if t.sheet_name:rebuilt[tid]=t;continue
            sources=tuple((uid,text) for uid,text in t.title_sources if uid in effective_parents)
            rebuilt[tid]=replace(t,title=' | '.join(text for _,text in sources),title_sources=sources)
        catalog.tables=rebuilt
        for u in active.values():
            if (tid:=u.get('table')) in rebuilt:u['title']=rebuilt[tid].title
    # Scope is earlier than semantic grain/axis/report inference. The initial
    # full-document inventory can have annotated ALL units from an explicitly
    # independent employee award. Recompute these source-derived annotations
    # from the retained originals, not that other business's definitions.
    for u in [*catalog.blocks.values(), *active.values()]:
        if u.pop('native_table_caption', None) and not u.get('document_title'):
            u.pop('structural_header', None)
        for k in ('primary_grain', 'primary_grain_include_all', 'primary_grain_final_subject',
                  'primary_grain_roles', 'direct_handoff_quote', 'native_reference_axis_contract',
                  'native_interval_row_contract', 'report_field_list'):
            u.pop(k, None)
    from bonus_agent.adaptive_primary import annotate_direct_primary
    from bonus_agent.adaptive_rules import mark_contiguous_report_fields, native_comparison_table_caption
    from bonus_agent.adaptive_compiler import annotate_native_reference_axis_contracts
    executable=calculation_units(catalog,active)
    mark_contiguous_report_fields(executable)
    annotate_direct_primary(executable)
    for uid, u in active.items():
        if caption := native_comparison_table_caption(u, catalog):
            u.update(structural_header=True, native_table_caption=caption)
        catalog.blocks[uid] = u
    annotate_native_reference_axis_contracts(catalog, executable)
    return active


def compile_scope(compiler, units, target):
    from bonus_agent.scope_shards import compile_large_group
    groups = group_manifest(compiler.catalog, units)
    decisions = {}; reviews = [];large_proofs={}
    for n, (packet,large) in enumerate(scope_work_packets(groups), 1):
        task = f'adaptive/award_scope/{n}'
        rechecks={gid:v for gid,v in compiler.state.get('award_scope_rechecks',{}).items() if gid in packet}
        if large:
            gid,group=next(iter(packet.items()))
            try:decision,proof,receipt=compile_large_group(compiler,gid,group,task,target,rechecks,validate_decisions)
            except ProgramError as exc:
                if exc.details.get('failure_code')=='award_scope_mixed_group':
                    exc.details.update(target=target,source_digest=fingerprint(group))
                    exc.details.setdefault('repair_tasks',[task])
                raise
            decisions[gid]=decision;large_proofs[gid]=proof
            reviews.append({'groups':[gid],'source_digest':fingerprint(packet),'receipt':receipt,'task':task})
            continue
        result = compiler.ask(task, 'scope_mapping', {'target_award': target, 'period': compiler.period, 'groups': packet,
            **({'actual_context_conflicts':rechecks} if rechecks else {})},
            '本次只核算用户明确选择的一个奖项。先依据原文的奖励目的、对象、触发事件、期间、奖金来源、相互引用、发放和归属条件，判断每个完整物理规则组的实际适用范围。'
            'target=直接规定本奖项；shared=真实适用于本奖项的公共规则或资格/分配；context=仅背景/结构，仍保留；other=只适用于另一个独立奖项、不会改变本奖项金额、资格或资金去向。'
            '不得依据奖项关键词相似度、文件名或历史结果判断。尤其注意同一笔已有奖金的内部分配不是新增奖池、共享资格不能排除。'
            'context只能表示不产生执行义务的背景（标题、纯结构）。决定实际参数适用对象的标题也是本奖或共同规则证据，应标target/shared，不能列为context。actual_context_conflicts若存在，是后续编制发现的真实执行义务与本节点旧判断冲突。重新独立核对原文：明确适用则target/shared，确认只属于另一奖则other；不能为避免重算继续忽略实际义务。确有业务歧义要问财务。'
            '完整表格及其所有原文行作为一个组，不能按局部行删减。如果同组混合规则不能明确分离、跨奖项依赖或不确定共同条款，提出有原件位置、具体例子及金额影响的真实业务问题；不能猜测。'
            '逐组返回{"groups":{"实际组ID":{"relation":"target/shared/context/other","award":"target时必须为用户所选名称，other时写实际其他奖项，shared/context时写实际适用范围","quote":"组内连续原文","reason":"按原文说明为什么适用或不适用"}}}。adjacent_context是相邻原件上下文，不是该组可引用文字。仅本奖项的范围判断，不编公式。',
            lambda v, p=packet: validate_decisions(p, target, v))
        decisions.update(result['groups'])
        reviews.append({'groups': list(packet), 'source_digest': fingerprint(packet), 'receipt': deepcopy(compiler.state['receipts'][task]),'task':task})
    if not any(v['relation'] == 'target' for v in decisions.values()):
        from bonus_agent.commission_sources import ChainError
        found = list(dict.fromkeys(v['award'] for v in decisions.values() if v['relation']=='other'))
        # A missing target after a complete independent review is a real
        # material/scope ambiguity, not a reason to replay the same reviewer.
        raise ChainError(f'本案选择“{target}”，但完整制度核对没有找到明确属于它的计奖规则。'
            + (f'已识别的其他独立奖项：{"、".join(found[:8])}。' if found else '')
            + f'请确认原件中的哪个具体奖项就是“{target}”，或补充该奖项的实际制度。',
            finance=True,owner='scope_mapping',examples=[f'{groups[k]["file"]} / {groups[k]["where"]}：{v["quote"][:160]}'
                for k,v in decisions.items() if v['relation']=='other'][:3])
    scope = {'version': VERSION, 'target': target, 'source_digest': fingerprint(groups),
             'groups': decisions, 'reviews': reviews,'large_group_proofs':large_proofs,
             'locations': {gid: {'file': g['file'], 'where': g['where'], 'units': list(g['members'])} for gid, g in groups.items()}}
    active = apply_scope(compiler.catalog, units, scope)
    compiler.state['award_scope_contract'] = deepcopy(scope)
    compiler.event('adaptive/award_scope/verified', True, {'target': target, 'scope_digest': fingerprint(scope),
        'included_groups': sum(v['relation'] != 'other' for v in decisions.values()),
        'excluded_groups': sum(v['relation'] == 'other' for v in decisions.values()),
        'reason': '全部真实来源组已独立审核；非本奖项原文及参数表仅保留追溯，不进入当前计算。'})
    return active, scope
