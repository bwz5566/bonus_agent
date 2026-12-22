"""Immutable amount/evidence snapshots, separate from hot execution state.

The existing basis digest is the content address. A reference is never an
authorization: financial readers reload and verify the complete object. Web
browsers may use a small, explicitly display-only projection; all write and
approval paths use full verified evidence. Old inline states remain readable.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock
import hashlib
import json
import re
import stat
from pathlib import Path

from bonus_agent.infra.atomic import write_text
from bonus_agent.recovery import fingerprint

REF='basis_view_ref'
PREVIEW='basis_view_preview'
STORE='commission_artifacts'


class ArtifactIntegrityError(ValueError):
    pass


class ArtifactReadError(ArtifactIntegrityError):
    """The service cannot access the evidence. No content mismatch was proven."""


def _path(out,ref):
    if not isinstance(ref,str) or not re.fullmatch(r'[0-9a-f]{64}',ref):
        raise ArtifactIntegrityError('核算证据引用不是合法内容指纹')
    out=Path(out)
    # Historical manifests share the immutable store of their owning case.
    if out.parent.name=='history':out=out.parent.parent
    return out/STORE/(ref+'.json')


def _file_digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def _preview(basis):
    # The immutable JSON is serialized with sort_keys=True. Project IDs in
    # a map have no order, while a real list of objects is order-sensitive.
    objects=basis['objects']
    return {'pool':basis['pool'],'totals':basis['totals'],'objects':sorted(objects) if isinstance(objects,dict) else list(objects),
            'projects':{key:{'alloc':p['alloc']} for key,p in basis['projects'].items()}}


def _check_reference(out,state):
    ref=state.get(REF)
    if not isinstance(ref,dict) or ref.get('version')!=1 or ref.get('digest')!=state.get('basis_digest'):
        raise ArtifactIntegrityError('项目证据引用与当前金额版本不一致，不能沿用确认')
    path=_path(out,ref['digest']);preview=state.get(PREVIEW)
    if not isinstance(preview,dict) or fingerprint(preview)!=ref.get('preview_digest'):
        raise ArtifactIntegrityError('项目金额展示摘要损坏，与证据引用不匹配')
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ArtifactReadError('项目核算证据缺失，请恢复本版原件。')
    except FileNotFoundError:
        raise ArtifactReadError(f'本版项目完整核算证据缺失，请恢复本版文件 {path.name}。') from None
    except OSError:
        raise ArtifactReadError('核算服务无法检查本版项目核算证据。请核对存储位置及服务账号的读取权限。') from None
    if info.st_size != ref.get('bytes'):
        raise ArtifactIntegrityError(f'本版项目完整核算证据长度不一致。请恢复本版文件 {path.name}。')
    return path,ref


class StateProjection:
    """One writer per run. A basis view is assigned once per basis generation.

    The chain creates a detached jsonable snapshot at that boundary, then
    only reads it or replaces/removes it. Cache by that object identity, not
    by a model-provided digest, so every new generation is independently
    hashed before the first hot manifest can reference it.
    """
    def __init__(self,out):
        self.out=Path(out);self._basis=None;self._ref=None;self._preview=None

    def project(self,state):
        if state.get('mode')!='sales_commission_v2':return state
        if REF in state and 'basis_view' not in state:
            _check_reference(self.out,state);return state
        result={k:v for k,v in state.items() if k not in ('basis_view',REF,PREVIEW)}
        basis=state.get('basis_view')
        if basis is None:return result
        if basis is not self._basis or state.get('basis_digest')!=(self._ref or {}).get('digest'):
            # This serialization is exactly recovery.fingerprint's authority.
            raw=json.dumps(basis,ensure_ascii=False,sort_keys=True,default=str)
            data=raw.encode('utf-8');digest=hashlib.sha256(data).hexdigest()
            if digest!=state.get('basis_digest'):
                raise ArtifactIntegrityError('本次项目完整证据与声明金额指纹不一致；禁止保存为已核验版本')
            path=_path(self.out,digest)
            if path.exists():
                if _file_digest(path)!=digest:raise ArtifactIntegrityError(f'已存在的不可变核算证据损坏：{path.name}')
            else:write_text(path,raw)
            preview=_preview(basis)
            self._basis=basis;self._preview=preview
            self._ref={'version':1,'digest':digest,'bytes':len(data),'preview_digest':fingerprint(preview)}
        result[REF]=dict(self._ref);result[PREVIEW]=self._preview
        return result


# Only successful equality proofs live here. No JSON, amounts, permissions
# or approval decisions are stored. Workers always hash the entire file.
_verified = deque(maxlen=128)
_proof_lock = Lock()
_PARALLEL_READ_BYTES = 8 * 1024 * 1024
_verification_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bonus-evidence")

# Read-only MCP amount pages. Each entry contains only a verified SHA-256
# and the start/end offsets of a redundant evidence block, never its data.
_proofs_for_pages = deque(maxlen=128)
_proofs_for_recipients = deque(maxlen=128)
_MIN_TRACE_BYTES = 8 * 1024 * 1024
_CAPTURE_CHUNK = 1024 * 1024


def detail_window(digest, *, recipients_only=False):
    """Take a snapshot of a proven omission. Eviction cannot shift an in-flight read."""
    with _proof_lock:
        proofs = _proofs_for_recipients if recipients_only else _proofs_for_pages
        return next(((a, b) for key, a, b in proofs if key == digest), None)


def capture_amount_page(path, window):
    """Hash every byte, retaining only the two sides of a previously proved range."""
    left, right = window
    hasher = hashlib.sha256()
    payload = bytearray()
    offset = 0
    chunk = memoryview(bytearray(_CAPTURE_CHUNK))
    with path.open("rb") as stream:
        while count := stream.readinto(chunk):
            block = chunk[:count]
            hasher.update(block)
            if offset < left:
                payload.extend(block[:left-offset])
            if offset + count > right:
                payload.extend(block[max(0, right-offset):])
            offset += count
    return hasher.hexdigest(), payload


def decode_amount_page(raw: bytes, verified_digest: str):
    """Called only with the exact bytes just checked by check_output_files.

    Decode the full document first. A subsequent request can skip constructing
    the shared trace tree only if removing one byte range produces exactly the
    canonical JSON of the full document with that tree emptied. No offsets
    supplied by the file, model or client are trusted.
    """
    span = detail_window(verified_digest)
    if span:
        left, right = span
        data = json.loads(raw[:left] + raw[right:])
    else:
        data = json.loads(raw)
    basis = data.get('basis') if isinstance(data, dict) else None
    if isinstance(basis, dict):
        if not span and isinstance(basis.get('trace_pool'), dict) and len(raw) >= _MIN_TRACE_BYTES:
            basis['trace_pool'] = {}
            _prove_page_range(raw, verified_digest, data)
        basis.pop('trace_pool', None)
    return data


def _prove_page_range(raw, digest, data):
    # These delimiters only propose a range. Old or non-canonical encodings
    # retain full decoding. Bound extra work for unusually large projections.
    marker = b'\n    "trace_pool": {'
    start = raw.find(marker)
    if start < 0:
        return
    left = start + len(marker)
    end = raw.find(b'\n    }', left)
    if end < 0:
        return
    right = end + len(b'\n    ')
    if right - left < _MIN_TRACE_BYTES or len(raw) - (right - left) > 48 * 1024 * 1024:
        return
    try:
        expected = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    except (UnicodeError, ValueError, RecursionError):
        return
    if raw[:left] + raw[right:] != expected:
        return
    with _proof_lock:
        proof = (digest, left, right)
        if proof not in _proofs_for_pages:
            _proofs_for_pages.append(proof)
    # Person and allocation pages never use the project graph. Prove the
    # *whole* retained document, including UTF-8 names and original row order.
    # Extra fields / unusual layout fall back to the ordinary amount reader.
    if list(data) != ['basis', 'settlement'] or not isinstance(data['settlement'], dict):
        return
    start = len(b'{\n  "basis": {')
    end = raw.rfind(b'},\n  "settlement": {', right)
    if end <= start:
        return
    compact = json.dumps({'basis': {}, 'settlement': data['settlement']},
                         ensure_ascii=False, indent=2).encode('utf-8')
    if raw[:start] + raw[end:] == compact:
        with _proof_lock:
            proof = (digest, start, end)
            if proof not in _proofs_for_recipients:
                _proofs_for_recipients.append(proof)


def _proof(path, ref):
    return (path, ref['digest'], ref['preview_digest'])


def verify_for_delivery(out, state):
    """Require the same evidence as hydrate_state without constructing a second tree.

    This applies only to read-only delivery. A changed preview, an evicted
    proof or a cold process must go through the complete comparison first.
    """
    if not state or REF not in state:
        return
    path, ref = _check_reference(out, state)
    with _proof_lock:
        known = _proof(path, ref) in _verified
    try:
        if not known:
            hydrate_state(out, state)
        elif _file_digest(path) != ref['digest']:
            raise ArtifactIntegrityError(f'项目核算证据与审批时记录的内容指纹不一致。请恢复本版文件 {path.name}。')
    except OSError:
        raise ArtifactReadError('核算服务无法读取本版项目核算证据。请核对文件是否被占用、存储位置及服务账号的读取权限。') from None


def read_with_verified_evidence(out, state, read_files):
    """Only for side-effect-free reads. Never send any bytes until both checks finish."""
    if not state or REF not in state:
        return read_files()
    path, ref = _check_reference(out, state)
    # First reads can materialize large JSON trees. Keep those sequential.
    with _proof_lock:
        warm = _proof(path, ref) in _verified
    if not warm or ref["bytes"] < _PARALLEL_READ_BYTES:
        verify_for_delivery(out, state)
        return read_files()
    # Re-hash on every call. One bounded pool for the process, no cross-request
    # reuse of either file contents or successful delivery decisions.
    proof = _verification_pool.submit(verify_for_delivery, out, state)
    try:
        value = read_files()
    except BaseException:
        if not proof.cancel():
            wait([proof])
        raise
    proof.result()
    return value


def hydrate_state(out,state,*,lightweight=False):
    if not state or REF not in state:return state
    path,ref=_check_reference(out,state)
    if lightweight:return state
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=ref['digest']:
        raise ArtifactIntegrityError(f'本版项目完整核算证据指纹不一致：{path.name}；不能据此确认金额')
    basis=json.loads(raw)
    preview=state[PREVIEW]
    # A legacy preview can still carry the original sheet order. Only
    # canonicalize it after both original digests have been verified.
    ids=preview.get('objects')
    if isinstance(basis['objects'],dict) and isinstance(ids,list) and all(isinstance(k,str) for k in ids):
        preview={**preview,'objects':sorted(ids)}
    if _preview(basis)!=preview:raise ArtifactIntegrityError('项目摘要与完整证据不一致')
    with _proof_lock:
        key = _proof(path, ref)
        if key not in _verified:
            _verified.append(key)
    return {**{k:v for k,v in state.items() if k not in (REF,PREVIEW)},'basis_view':basis}


def transform_case(out,case,*,write=False,lightweight=False):
    if not case:return case
    workspace=case.get('workspace',{});flow=workspace.get('workflow',{});state=flow.get('fixed_commission')
    if not state:return case
    transformed=StateProjection(out).project(state) if write else hydrate_state(out,state,lightweight=lightweight)
    if transformed is state:return case
    return {**case,'workspace':{**workspace,'workflow':{**flow,'fixed_commission':transformed}}}


def browse_basis(state):
    """Display only. Do not pass the projection to computation or approval."""
    return state.get('basis_view') or state.get(PREVIEW) or {}
