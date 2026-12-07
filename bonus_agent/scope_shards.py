"""Bounded, complete evidence review of a single oversized physical group.

Slice only at actual source boundaries. Independently review each slice,
then a bounded tree of summaries. A physical table remains one scope group;
changing a packet boundary must never authorize changing its applicability.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re

from bonus_agent.adaptive_audit import deep_receipt
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


MAX_PACKET_CHARS=12000
SLICE_TEXT_CHARS=9000
MERGE_FAN_IN=4
VERSION='physical_group_shards_v1'


def packet_chars(packet):
    return len(json.dumps(packet,ensure_ascii=False,default=str))


def oversized(gid,group):
    return packet_chars({gid:group})>MAX_PACKET_CHARS


def _fail(message,gid,group,**details):
    raise ProgramError(message,owner='scope_mapping',kind='coverage',
        location=f'{group["file"]}/{group["where"]}',
        details={'failure_code':'award_scope_shard_proof','group':gid,**details})


def _fragments(gid,group):
    """Contiguous actual spans; no token/character truncation of a rule."""
    for uid,raw in group['members'].items():
        raw=str(raw)
        if not raw:continue
        start=0
        # A native row is atomic: a condition in one cell and its rate in
        # another cell must not become independent scope decisions. A raw
        # rendered table can be segmented only between its physical rows.
        if group.get('table') and uid.startswith(str(group['table'])+'R'):
            ends=[len(raw)]
        else:
            pattern=r'\n+' if group.get('table') else r'[。！？；;\n]+'
            ends=sorted(set([m.end() for m in re.finditer(pattern,raw)]+[len(raw)]))
        while start<len(raw):
            # JSON escaping is part of the real payload cost.
            candidates=[end for end in ends if start<end<=start+SLICE_TEXT_CHARS and
                        packet_chars(raw[start:end])<=SLICE_TEXT_CHARS]
            if not candidates:
                _fail('这一处实际原文的连续条款/表格行本身超过可控读取范围，不能把一个不可分割的条件截成两条规则。',
                    gid,group,failure_code='award_scope_unit_too_large',actual_unit=uid,actual_start=start,
                    actual_chars=len(raw),blocked_without_request=True)
            end=max(candidates)
            yield {'unit':uid,'start':start,'end':end,'text':raw[start:end]}
            start=end


def _context(gid,group):
    # Presentation metadata is only a preview. ALL actual rule text is in
    # the fragments below. The original header is repeated for orientation;
    # it is not an alternative source of a quote.
    header=next(iter(group['members'].values()),'') if group.get('table') else ''
    return {'file':group['file'],'where':group['where'],'physical_group':gid,
            'whole_source_digest':fingerprint(group),'context_only_title_preview':str(group.get('title',''))[:300],
            **({'context_only_header_preview':str(header)[:500]} if header else {}),
            **{k:group[k] for k in ('authority','spreadsheet') if k in group}}


def slice_plan(gid,group):
    """Construct actual bounded packets; the span manifest is replayable."""
    context=_context(gid,group);packets={};spans=[]
    def pack(n,items):
        sid=f'{gid}:part:{n}'
        members={f'{v["unit"]}@{v["start"]}:{v["end"]}':v['text'] for v in items}
        return sid,{**context,'members':members,'source_spans':{
            f'{v["unit"]}@{v["start"]}:{v["end"]}':{k:v[k] for k in ('unit','start','end')} for v in items}}
    n=1
    for fragment in _fragments(gid,group):
        sid,attempt=pack(n,[*spans,fragment])
        if spans and packet_chars({sid:attempt})>MAX_PACKET_CHARS:
            old_sid,old=pack(n,spans);packets[old_sid]=old;n+=1;spans=[]
        spans.append(fragment)
        sid,current=pack(n,spans)
        if packet_chars({sid:current})>MAX_PACKET_CHARS:
            _fail('实际原文片段连同必要物理坐标仍超出可控审核范围。',gid,group,
                  failure_code='award_scope_unit_too_large',actual_unit=fragment['unit'],blocked_without_request=True)
    if spans:
        sid,p=pack(n,spans);packets[sid]=p
    if not packets:_fail('超长规则组没有可核对的实际原文片段。',gid,group)
    return packets


def _validate_small(packet,target,proposal,validate_decisions):
    validate_decisions(packet,target,proposal)
    for gid,rec in proposal['groups'].items():
        # A long but exact real quote is not a semantic error. Retain the
        # complete independently reviewed decision; only its later summary
        # is bounded by the program. Never retry a valid quote just to trim it.
        if len(rec['award'])>100:
            raise ProgramError('请填写实际奖项名称或简洁适用范围，不要用整段制度说明代替奖项名称。',
                owner='scope_mapping',kind='contract',details={'failure_code':'award_scope_shard_summary','group':gid})
    return proposal


def _slice_evidence(part,decision):
    quote=decision['quote'].strip()
    for fragment,raw in part['members'].items():
        at=raw.find(quote)
        if at>=0:
            span=part['source_spans'][fragment]
            return {'unit':span['unit'],'start':span['start']+at,'end':span['start']+at+len(quote),'quote':quote}
    raise ValueError('missing actual slice evidence')


def _summary(id,decision,evidence,receipt):
    # Full original decision/quote remains in the slice/merge record and
    # is verified against the actual complete source and review receipt.
    # The next bounded merge only needs a genuine source excerpt and the
    # already-reviewed relation. This preview is NOT truncated rule input.
    actual=evidence['quote']
    quote=actual[:400]
    if len(actual)>400:
        ends=[m.end() for m in re.finditer(r'[。！？；;\n]+',quote)]
        if ends:quote=quote[:max(ends)]
    quote=quote.strip()
    # evidence.quote is itself a stripped actual substring, so its prefix
    # preserves the exact physical offset (no invented string).
    compact={**decision,'quote':quote,'reason':decision['reason'][:300]}
    witness={**evidence,'quote':quote,'end':evidence['start']+len(quote)}
    return {'id':id,'decision':compact,'evidence':witness,'receipt_digest':fingerprint(receipt),
            'full_decision_digest':fingerprint(decision),'summary_is_preview':len(actual)>len(quote) or len(decision['reason'])>300}


def _expected_relation(gid,group,children):
    relations={c['decision']['relation'] for c in children}
    included=relations.intersection(('target','shared'))
    if included and 'other' in relations:
        first=next(c for c in children if c['decision']['relation'] in ('target','shared'))
        other=next(c for c in children if c['decision']['relation']=='other')
        _fail('同一张实际规则表/原文组的不同片段被独立核对为本奖项与其他奖项，不能任意删除其中几行或把整张表算入本奖。',
            gid,group,failure_code='award_scope_mixed_group',actual_scope_conflicts=[
                {**c['evidence'],'relation':c['decision']['relation'],'award':c['decision']['award']} for c in (first,other)])
    return 'target' if 'target' in relations else 'shared' if 'shared' in relations else 'other' if 'other' in relations else 'context'


def _merge_packet(gid,group,node_id,children):
    expected=_expected_relation(gid,group,children)
    packet={node_id:{**_context(gid,group),'members':{c['id']:c['decision']['quote'] for c in children},
                      'verified_child_observations':children,'program_compatible_relation':expected}}
    if packet_chars(packet)>MAX_PACKET_CHARS:
        _fail('范围汇合摘要超过可控长度；不能丢弃已核验的实际片段。',gid,group,
              failure_code='award_scope_unit_too_large',blocked_without_request=True)
    return packet,expected


def _merge_validate(gid,group,packet,target,expected,proposal,validate_decisions):
    _validate_small(packet,target,proposal,validate_decisions)
    node_id=next(iter(packet));decision=proposal['groups'][node_id]
    if decision['relation']!=expected:
        _fail('范围汇合不得改变已独立复核的实际片段适用关系；若有真实反例须回到具体原文重新核对。',
            gid,group,expected=expected,actual=decision['relation'])
    children=packet[node_id]['verified_child_observations']
    if expected=='other' and decision['award'] not in {v['decision']['award'] for v in children if v['decision']['relation']=='other'}:
        _fail('范围汇合引用了未在真实片段审核中识别的其他奖项。',gid,group)
    if not any(c['decision']['relation']==expected and decision['quote'].strip() in c['evidence']['quote'] for c in children):
        _fail('范围汇合须引用支持本次真实适用关系的实际原文，不能用无关背景证明适用。',gid,group)
    return proposal


def _merge_evidence(children,decision):
    quote=decision['quote'].strip()
    for c in children:
        if c['decision']['relation']!=decision['relation']:continue
        raw=c['evidence']['quote']
        at=raw.find(quote)
        if at>=0:
            e=c['evidence'];return {'unit':e['unit'],'start':e['start']+at,'end':e['start']+at+len(quote),'quote':quote}
    raise ValueError('missing actual merge evidence')


def _span_matches(evidence,span):
    if evidence.get('unit')!=span['unit']:return False
    if 'start' not in evidence or 'end' not in evidence:return True
    return evidence['start']<span['end'] and span['start']<evidence['end']


def repair_tasks_for_evidence(slices,records,merges,evidence,root_task):
    """Invalidate the actual reviewed producers and their consumer path.

    A conflict at a merge is not evidence that its already-accepted slice
    receipts were correct. Reopening just that merge would reuse the same
    conflicting source decisions forever. Match physical spans, not titles
    or the temporary grouping IDs, and retain unrelated source receipts.
    """
    affected={sid for sid,part in slices.items() if any(
        _span_matches(witness,span) for witness in evidence for span in part['source_spans'].values())}
    tasks=[records[sid]['task'] for sid in slices if sid in affected and sid in records]
    for merge in merges:
        if affected.intersection(merge['children']):
            affected.add(merge['id']);tasks.append(merge['task'])
    return list(dict.fromkeys([*tasks,root_task]))


def _slice_rechecks(rechecks,part):
    units={v['unit'] for v in part['source_spans'].values()};selected={}
    for gid,record in rechecks.items():
        obligations=[v for v in record.get('actual_obligations',[]) if v.get('unit') in units]
        mixed=record.get('actual_scope_conflicts',[])
        if obligations:selected[gid]={**{k:record.get(k) for k in ('group','file','where','decision')},'actual_obligations':obligations}
        if mixed and any(_span_matches(v,span) for v in mixed for span in part['source_spans'].values()):
            selected[gid]={'group':gid,'actual_scope_conflicts':mixed,
                'action':'实际全组存在适用关系冲突；参考两处真实原文重新核对本片段，不据其他片段自动改变本片段规则'}
    return selected


def compile_large_group(compiler,gid,group,task,target,rechecks,validate_decisions):
    slices=slice_plan(gid,group);records={};merges=[];children=[]
    slice_prompt=(
        '本任务只核对一个完整物理规则组的实际原文片段，不决定整组是否排除。根据本片段真实条件、对象、奖励目的、金额来源和适用范围，'
        '逐片回答target/shared/context/other。context仅非执行背景；决定参数适用范围的标题或条件是本奖或共同规则。'
        'context_only预览仅用于理解相邻标题，quote必须是members中的实际连续原文。完整组其余片段随后独立核验，'
        '不能从局部猜全组。发现片段内部不同奖项或真实不明/冲突，提出有实际原文位置和金额影响的业务问题；source引用source_spans中的真实unit及原文，不引用临时片段ID。'
        '输出{"groups":{"真实片段ID":{"relation":"target/shared/context/other","award":"真实奖项名称或适用范围","quote":"实际片段连续原文（最多400字）","reason":"实际理由（最多400字）"}}}。不编公式。')
    for sid,part in slices.items():
        packet={sid:part};name=f'{task}/slice/{fingerprint(sid)[:12]}'
        actual_rechecks=_slice_rechecks(rechecks,part)
        result=compiler.ask(name,'scope_mapping',{'target_award':target,'period':compiler.period,'groups':packet,'scope_part':'physical_slice',
             **({'actual_context_conflicts':actual_rechecks} if actual_rechecks else {})},slice_prompt,
             lambda v,p=packet:_validate_small(p,target,v,validate_decisions))
        decision=result['groups'][sid];receipt=deepcopy(compiler.state['receipts'][name]);evidence=_slice_evidence(part,decision)
        records[sid]={'packet_digest':fingerprint(packet),'source_spans':deepcopy(part['source_spans']),
                      'decision':decision,'receipt':receipt,'task':name}
        children.append(_summary(sid,decision,evidence,receipt))
    def merge(node_id,items,name):
        try:packet,expected=_merge_packet(gid,group,node_id,items)
        except ProgramError as exc:
            if exc.details.get('failure_code')=='award_scope_mixed_group':
                exc.details['repair_tasks']=repair_tasks_for_evidence(
                    slices,records,merges,exc.details['actual_scope_conflicts'],task)
            raise
        result=compiler.ask(name,'scope_mapping',{'target_award':target,'period':compiler.period,'groups':packet,
            'scope_part':'whole_group' if node_id==gid else 'verified_summary_merge'},
            '核对同一物理规则组已经独立审核的局部证据及真实引文。真实片段逐一保留，不准删减或改变它们的适用关系。'
            'program_compatible_relation是程序根据全部子证据得到的兼容关系；独立核对它与实际原文证据一致才通过。'
            '若有适用范围实质矛盾，明确具体原文和需要的业务确认，source使用verified_child_observations的evidence.unit及真实quote，不将本奖与其他奖混算。'
            'quote从支持该关系的members真实连续引文中选择，不能从摘要猜原文。输出同样groups结构，reason、quote各最多400字，不编公式。',
            lambda v:_merge_validate(gid,group,packet,target,expected,v,validate_decisions))
        decision=result['groups'][node_id];receipt=deepcopy(compiler.state['receipts'][name])
        merges.append({'id':node_id,'children':[v['id'] for v in items],'packet_digest':fingerprint(packet),
                       'decision':decision,'receipt':receipt,'task':name})
        return _summary(node_id,decision,_merge_evidence(items,decision),receipt)
    level=0
    while len(children)>MERGE_FAN_IN:
        level+=1;next_level=[]
        for i in range(0,len(children),MERGE_FAN_IN):
            part=children[i:i+MERGE_FAN_IN]
            if len(part)==1:next_level.extend(part);continue
            ident=f'{gid}:merge:{level}:{i//MERGE_FAN_IN}'
            next_level.append(merge(ident,part,f'{task}/merge/{level}/{i//MERGE_FAN_IN}'))
        children=next_level
    merge(gid,children,task)
    proof={'version':VERSION,'source_digest':fingerprint(group),'slices':records,'merges':merges}
    return merges[-1]['decision'],proof,merges[-1]['receipt']


def verify_large_group(gid,group,target,proof,validate_decisions):
    """Rebuild every actual input, verify tree coverage and review receipts."""
    if not isinstance(proof,dict) or proof.get('version')!=VERSION or proof.get('source_digest')!=fingerprint(group):
        _fail('大型规则组范围证明与当前实际原件不一致。',gid,group)
    planned=slice_plan(gid,group);slices=proof.get('slices',{})
    if not isinstance(slices,dict) or set(slices)!=set(planned):_fail('大型规则组有实际原文片段缺失或重复。',gid,group)
    available={};leaves={}
    def checked(id,packet,rec,validator):
        if not isinstance(rec,dict):_fail('实际片段审核记录结构不完整。',gid,group,part=id)
        decision=rec.get('decision');receipt=rec.get('receipt',{});candidate={'groups':{id:decision}}
        validator(candidate)
        if rec.get('packet_digest')!=fingerprint(packet) or not deep_receipt(receipt) or receipt.get('output')!=fingerprint(candidate):
            _fail('原文片段/汇合缺少与实际内容一致的独立深度审核回执。',gid,group,part=id)
        return decision,receipt
    for sid,part in planned.items():
        if not isinstance(slices[sid],dict) or slices[sid].get('source_spans')!=part['source_spans']:
            _fail('大型规则组实际分片的来源坐标与当前原件不一致。',gid,group)
        packet={sid:part};decision,receipt=checked(sid,packet,slices[sid],lambda v:_validate_small(packet,target,v,validate_decisions))
        available[sid]=_summary(sid,decision,_slice_evidence(part,decision),receipt);leaves[sid]=[sid]
    ordered=list(planned);last=None
    merges=proof.get('merges',[])
    if not isinstance(merges,list):_fail('实际范围汇合证明结构不完整。',gid,group)
    for rec in merges:
        if not isinstance(rec,dict):_fail('实际范围汇合记录结构不完整。',gid,group)
        ident=rec.get('id');ids=rec.get('children',[])
        if not isinstance(ident,str) or not ident or ident in available or not isinstance(ids,list) or not 1<=len(ids)<=MERGE_FAN_IN or any(not isinstance(x,str) for x in ids) or len(set(ids))!=len(ids) or not set(ids)<=set(available):
            _fail('范围汇合存在不存在、重复或已经消费的原文片段。',gid,group)
        children=[available[x] for x in ids];actual=[sid for x in ids for sid in leaves[x]]
        start=ordered.index(actual[0])
        if actual!=ordered[start:start+len(actual)]:_fail('范围汇合改变了实际原文片段顺序或覆盖。',gid,group)
        packet,expected=_merge_packet(gid,group,ident,children)
        decision,receipt=checked(ident,packet,rec,lambda v:_merge_validate(gid,group,packet,target,expected,v,validate_decisions))
        for x in ids:available.pop(x);leaves.pop(x)
        available[ident]=_summary(ident,decision,_merge_evidence(children,decision),receipt);leaves[ident]=actual;last=rec
    if set(available)!={gid} or leaves.get(gid)!=ordered or not last or last.get('id')!=gid:
        _fail('大型规则组未形成包含全部真实片段的最终范围审核。',gid,group)
    return last['decision'],last['receipt']
