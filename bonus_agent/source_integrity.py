"""Admission proof for the current physical rule-material reader.

A content hash identifies bytes, not their applicability. Every placement
must separately be represented in the actual source catalogue or have an
explicit source-bound disposition. Historical contracts use their own reader.
"""
from __future__ import annotations

import hashlib

from bonus_agent.parsing.docs import CURRENT_SOURCE_READER
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def require_readable_structures(catalog):
    issues=getattr(catalog,'unreadable_structures',[])
    if not issues:return
    first=issues[0];location=f'{first["file"]}/{first["where"]}'
    raise ProgramError(f'《{location}》有实际内容尚未完整读取：{first["reason"]}。'
        '请展开原件中的相关内容，提供可直接核对的文字/表格或清晰原件；不会按缺失内容算零。'
        + (f'另有{len(issues)-1}处待处理。' if len(issues)>1 else ''),
        owner='scope_mapping',kind='material',location=location,
        details={'failure_code':'source_structure_unreadable','actual_sources':issues,
                 'blocked_without_request':True,'local_attempts_exhausted':True})


def material_source_proof(catalog):
    """Seal every registered image occurrence against actual observation bytes.

    This proof is recomputed from the originals, not from model inventory
    labels. The scope's filtered view cannot hide an unread image.
    """
    require_readable_structures(catalog)
    if catalog.reader_version!=CURRENT_SOURCE_READER:
        raise ProgramError('新核算必须使用当前原件完整性读取器。',owner='scope_mapping',kind='contract')
    original=getattr(catalog,'_award_scope_original',None)
    blocks=original[1] if original else catalog.blocks
    by_location={(v['file'],v['where']):v.get('image_proof') for v in blocks.values() if v.get('image_proof')}
    decorations={(v['file'],v['where']):v for v in catalog.decorative_blocks}
    seen=set();proof=[];missing=[]
    for item in catalog.physical_images:
        key=(item['file'],item['where']);digest=item['digest'];location='/'.join(key)
        actual=catalog.image_sources.get(key)
        if key in seen or not digest or not actual or hashlib.sha256(actual[0]).hexdigest()!=digest:
            missing.append({**item,'reason':'缺少唯一真实图像位置或实际字节与记录指纹不一致'});continue
        seen.add(key);resolution=None
        if (observed:=by_location.get(key)) and observed.get('image_digest')==digest and observed.get('observation_digest') and observed.get('confirmed_by'):
            resolution={'kind':'transcribed','proof':observed}
        elif (decorated:=decorations.get(key)) and decorated.get('digest')==digest and decorated.get('visual_proof'):
            resolution={'kind':'decoration','proof':decorated['visual_proof']}
        else:
            for qid,q in catalog.authorized_image_exclusions.items():
                if q.get('source_digests',{}).get(location)==digest:
                    resolution={'kind':'finance_excluded','authority':qid,'source_scope':q['scope_fingerprint']}
                    break
        if resolution:proof.append({**item,**resolution})
        else:missing.append({**item,'reason':'无与该处实际图像指纹相符的完整转写、视觉排除证明或财务确认'})
    if missing:
        first=missing[0];location=f'{first["file"]}/{first["where"]}'
        raise ProgramError(f'尚有{len(missing)}处实际图像未核验，首处《{location}》：{first["reason"]}。'
            '请先确认这些实际图像的用途或提供完整文字，不能仅因图片小、重复或在有文字的页面而跳过。',
            owner='scope_mapping',kind='material',location=location,
            details={'failure_code':'material_source_incomplete','actual_sources':missing,'blocked_without_request':True})
    return {'reader':catalog.reader_version,'physical_source_digest':catalog.physical_source_digest,
            'images':proof}


def verify_saved_material_proof(catalog,saved):
    # Explicit legacy history is replayable; absence of a proof never
    # qualifies that contract for reuse by a new current-reader calculation.
    if 'source_reader_version' not in saved and 'material_source_proof' not in saved:return
    actual=material_source_proof(catalog)
    if saved.get('source_reader_version')!=catalog.reader_version or fingerprint(saved.get('material_source_proof'))!=fingerprint(actual):
        raise ProgramError('本版原件实际读取位置、图像证据或其确认范围已改变，不能沿用旧资金合同。请重新核验原件。',
            owner='scope_mapping',kind='material',details={'failure_code':'material_source_incomplete',
                'expected_proof':fingerprint(saved.get('material_source_proof')),'actual_proof':fingerprint(actual),
                'blocked_without_request':True})
