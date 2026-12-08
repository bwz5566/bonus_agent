"""Program-owned admission receipts for scenario-registered batch decisions.

Text claiming a historical confirmation is not evidence of registration.
Only the formal scenario loader supplies a registration, and the runner
checks the whole actual input cohort again. A receipt never approves money.
"""
from pathlib import Path
from copy import deepcopy

from bonus_core.data.period import Period

VERSION = 'registered_batch_confirmation_v1'


def verify_registrations(entries, hashes, material_names, period, scope, *, parent_period=None):
    """Bind actual uploaded files, staged guide, exact period and organization."""
    if not entries:
        return {}
    current=Period.parse(period);parent=Period.parse(parent_period) if parent_period else current
    raw=list(material_names)
    if not current or not parent or not parent.start<=current.start<=current.end<=parent.end or len(raw)!=len(set(raw)):
        raise ValueError('已登记确认材料的实际期间或材料名单不唯一。')
    result={}
    for doc,entry in entries.items():
        label=entry.get('period');guide=entry.get('guide_name');registered=entry.get('material_hashes')
        expected_names=set(raw)|({guide} if guide else set())
        if (not isinstance(doc,str) or Path(doc).name!=doc or doc in expected_names or (guide and guide in raw)
                or not isinstance(registered,dict) or set(registered)!=expected_names
                or any(k not in hashes or hashes[k]!=v for k,v in registered.items())
                or doc not in hashes or hashes[doc]!=entry.get('document_sha256')
                or Period.parse(label)!=parent or entry.get('business_scope')!=(scope or {})):
            raise ValueError(f'《{doc}》仅对已登记的组织、期间和完全相同的原件生效；当前至少一项不一致。请重新核对实际材料及场景。')
        result[doc]={'version':VERSION,'period':parent.label,'verified_period':current.label,
            'material_hashes':deepcopy(registered),'raw_material_names':sorted(raw),'guide_name':guide,
            'document_sha256':entry['document_sha256'],'input_hashes':deepcopy(hashes),'business_scope':deepcopy(scope or {})}
    return result


def restore_registrations(catalog,saved,period):
    """Recheck the sealed program receipt on exact original bytes in replay."""
    from bonus_agent.case import fingerprint
    from bonus_core.engine.adaptive import ProgramError
    expected=saved.get('registered_confirmation_proofs') or {}
    if not expected:return {}
    actual={};live=getattr(catalog,'registered_confirmation_proofs',None)
    try:
        hashes=fingerprint(catalog.paths)
        for doc,proof in expected.items():
            actual.update(verify_registrations({doc:proof},hashes,proof['raw_material_names'],period,proof['business_scope'],
                parent_period=saved.get('partition_parent_period')))
        if actual!=expected or (live is not None and live!=actual):raise ValueError('实际登记凭证与当前原件或场景版本不一致。')
    except (ValueError,KeyError,TypeError,OSError) as exc:
        raise ProgramError('已保存的本批确认文件登记凭证不再与实际原件、期间及范围一致；不能复用该合同。',
            owner='reference_mapping',kind='material',details={'failure_code':'registered_confirmation_changed','actual_reason':str(exc)}) from exc
    return actual
