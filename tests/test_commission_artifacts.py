"""Hot manifests are small; approval/history still reference exact full evidence."""
import json

import pytest

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.commission_artifacts import ArtifactIntegrityError, StateProjection, STORE, REF, PREVIEW, hydrate_state
from bonus_agent.recovery import fingerprint


def fixture_basis():
    return {'pool':'100.00','totals':{'可分配':'100.00'},'objects':['P-TEST'],
            'projects':{'P-TEST':{'alloc':'100.00','metrics':{'base':'100.00'}}},
            'trace_pool':{'queries':{'example':{'rows':['真实虚构来源'*30 for i in range(10000)]}}}}


def test_artifact_is_shared_and_history_recovers_exact_basis(tmp_path):
    basis=fixture_basis();digest=fingerprint(basis)
    state={'mode':'sales_commission_v2','basis_view':basis,'basis_digest':digest,'status':'AWAITING_TOTAL_CONFIRMATION'}
    writer=StateProjection(tmp_path);hot=writer.project(state)
    path=tmp_path/STORE/(digest+'.json');mtime=path.stat().st_mtime_ns
    assert REF in hot and 'basis_view' not in hot and len(json.dumps(hot))<3000
    assert fingerprint(hydrate_state(tmp_path,hot)['basis_view'])==digest
    assert writer.project(state)==hot and path.stat().st_mtime_ns==mtime
    case={'rounds':[{'n':1}],'workspace':{'workflow':{'fixed_commission':hot}}}
    casefile=cs.save_case(tmp_path,case);history=cs.archive(tmp_path,1,{'case':casefile})
    assert 'basis_view' not in rv.state_of(cs.load_case(tmp_path,lightweight=True))
    assert rv.state_of(cs.load_case(tmp_path,lightweight=True))[PREVIEW]['projects']['P-TEST']['alloc']=='100.00'
    assert rv.state_of(cs.load_case(history))['basis_view']==basis
    assert casefile.stat().st_size<3000 and len(list((tmp_path/STORE).glob('*.json')))==1


def test_existing_manifest_missing_or_corrupt_evidence_fails_closed(tmp_path):
    basis=fixture_basis();digest=fingerprint(basis)
    state={'mode':'sales_commission_v2','basis_view':basis,'basis_digest':digest,'status':'APPROVED','approval':{'digest':digest}}
    case={'rounds':[{'n':1}],'workspace':{'workflow':{'fixed_commission':state}}}
    cs.save_case(tmp_path,case)
    path=tmp_path/STORE/(digest+'.json');data=path.read_bytes()
    # Same length, different bytes; never silently fall back to an older approved manifest.
    path.write_bytes(data.replace(b'100.00',b'200.00',1))
    with pytest.raises(ArtifactIntegrityError,match='指纹不一致'):cs.load_case(tmp_path)
    path.unlink()
    with pytest.raises(ArtifactIntegrityError,match='缺失'):cs.load_case(tmp_path,lightweight=True)


def test_verified_download_checks_bytes_on_every_read_but_unpacks_once(tmp_path, monkeypatch):
    import os
    basis = fixture_basis()
    state = {'mode': 'sales_commission_v2', 'basis_view': basis, 'basis_digest': fingerprint(basis)}
    projected = StateProjection(tmp_path).project(state)
    file = tmp_path / STORE / (state['basis_digest'] + '.json')
    original = file.read_bytes()
    report = tmp_path / 'result.xlsx'
    report.write_bytes(b'valid-data')
    last = dict(n=1, status='OK', outputs={'excel': [report.name, cs.sha256(report)]})
    case = {'rounds': [last], 'workspace': {'workflow': {'fixed_commission': projected}}}
    path = tmp_path / cs.CASE_FILE
    path.write_text(json.dumps(case), encoding='utf8')
    active = []
    monkeypatch.setattr(rv, 'validate_current', lambda *args, **kw: active.append(kw['final']))
    load = json.loads
    decodes = []

    def check(obj, *args, **kwargs):
        if obj == original:
            decodes.append(True)
        return load(obj, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', check)
    for _ in range(3):
        assert cs.verified_workbook(tmp_path) == b'valid-data'
    assert active == [True, True, True]
    assert len(decodes) == 1
    assert rv.state_of(cs.load_case(tmp_path))['basis_view'] == basis
    assert len(decodes) == 2  # full reads, including approval, always materialize evidence
    stat = file.stat()
    file.write_bytes(original.replace(b'100.00', b'200.00', 1))
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(ArtifactIntegrityError, match='指纹不一致'):
        cs.verified_workbook(tmp_path)
    file.write_bytes(original)
    projected[PREVIEW]['pool'] = '999.99'
    projected[REF]['preview_digest'] = fingerprint(projected[PREVIEW])
    path.write_text(json.dumps(case), encoding='utf8')
    with pytest.raises(ArtifactIntegrityError, match='摘要'):
        cs.verified_workbook(tmp_path)


def test_changed_basis_without_new_digest_cannot_be_persisted(tmp_path):
    basis=fixture_basis();digest=fingerprint(basis);basis['pool']='999.00'
    with pytest.raises(ArtifactIntegrityError,match='声明金额指纹不一致'):
        StateProjection(tmp_path).project({'mode':'sales_commission_v2','basis_view':basis,'basis_digest':digest})


@pytest.fixture
def page_files(tmp_path, monkeypatch):
    from collections import deque
    from bonus_agent import commission_artifacts as artifacts
    proofs = deque(maxlen=2)
    monkeypatch.setattr(artifacts, '_proofs_for_pages', proofs)
    monkeypatch.setattr(artifacts, '_MIN_TRACE_BYTES', 128)
    details, report = tmp_path / 'commission_details.json', tmp_path / 'result.xlsx'
    report.write_bytes(b'workbook')
    basis = {'projects': {'P': {'alloc': '100.00'}},
             'trace_pool': {'query': {'rows': ['x' * 2048], 'quoted': '\n    } "trace_pool": {'}},
             'totals': {'x': True, 'y': 1, 'z': None, 'zero': '0.00'}}
    obj = {'basis': basis, 'settlement': {'rows': [{'name': '测试甲', 'amount': '100.00'}]}}
    raw = json.dumps(obj, ensure_ascii=False, indent=2).encode()
    details.write_bytes(raw)
    outputs = {k: [p.name, cs.sha256(p)] for k, p in [('details', details), ('excel', report)]}
    return outputs, obj, raw, proofs


def test_amount_pages_reuse_only_validated_byte_ranges(tmp_path, page_files, monkeypatch):
    outputs, full, raw, proofs = page_files
    expected = json.loads(raw)
    del expected['basis']['trace_pool']
    sizes, decode = [], json.loads

    def record(data, *args, **kwargs):
        sizes.append(len(data))
        return decode(data, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', record)
    for _ in range(3):
        result = cs.read_checked_details(tmp_path, outputs, amounts_only=True)
        assert json.dumps(result) == json.dumps(expected)
        result['settlement']['rows'].clear()
    assert sizes[0] == len(raw) and len(sizes) == 3 and max(sizes[1:]) < len(raw) - 2048
    assert len(proofs) == 1 and proofs[0][0] == outputs['details'][1]
    assert len(proofs[0]) == 3 and all(type(x) is int for x in proofs[0][1:])
    assert cs.read_checked_details(tmp_path, outputs) == full
    assert sizes[-1] == len(raw)


@pytest.mark.parametrize('changed', ['evidence', 'amount', 'workbook', 'missing'])
def test_amount_pages_still_recheck_every_output(tmp_path, page_files, changed):
    import os
    outputs, _, raw, proofs = page_files
    cs.read_checked_details(tmp_path, outputs, amounts_only=True)
    assert proofs
    details = tmp_path / outputs['details'][0]
    stat = details.stat()
    if changed in ('amount', 'evidence'):
        details.write_bytes(raw.replace(b'100.00', b'999.00') if changed == 'amount'
                            else raw.replace(b'x' * 2048, b'y' * 2048))
        os.utime(details, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif changed == 'workbook':
        (tmp_path / 'result.xlsx').write_bytes(b'bad-book')
    else:
        details.unlink()
    with pytest.raises(cs.DeliveryError) as error:
        cs.read_checked_details(tmp_path, outputs, amounts_only=True)
    assert error.value.reason == ('missing' if changed == 'missing' else 'changed')


def test_nonstandard_detail_json_falls_back_to_full_decode(tmp_path, page_files):
    outputs, full, raw, proofs = page_files
    path = tmp_path / outputs['details'][0]
    for payload in (json.dumps(full).encode(), raw + b' ', raw.replace(b'\n', b'\r\n')):
        path.write_bytes(payload)
        outputs['details'][1] = cs.sha256(path)
        for _ in range(2):
            assert cs.read_checked_details(tmp_path, outputs, amounts_only=True)['settlement'] == full['settlement']
        assert not proofs


def test_amount_projection_does_not_erase_another_objects_trace_pool(tmp_path, page_files):
    outputs, full, _, proofs = page_files
    path = tmp_path / outputs['details'][0]
    ordered = {'extension': {'trace_pool': {'external': 'y' * 2048}}, **full}
    path.write_bytes(json.dumps(ordered, ensure_ascii=False, indent=2).encode())
    outputs['details'][1] = cs.sha256(path)
    for _ in range(2):
        result = cs.read_checked_details(tmp_path, outputs, amounts_only=True)
        assert result['extension'] == ordered['extension']
        assert result['settlement'] == full['settlement'] and 'trace_pool' not in result['basis']
        assert not proofs


def test_replacing_a_verified_round_uses_the_new_amounts(tmp_path, page_files):
    outputs, _, raw, proofs = page_files
    path = tmp_path / outputs['details'][0]
    for n in (100, 200, 300, 100):
        path.write_bytes(raw.replace(b'100.00', f'{n}.00'.encode()))
        outputs['details'][1] = cs.sha256(path)
        for _ in range(2):
            result = cs.read_checked_details(tmp_path, outputs, amounts_only=True)
            assert result['basis']['projects']['P']['alloc'] == f'{n}.00'
            assert result['settlement']['rows'][0]['amount'] == f'{n}.00'
    assert len(proofs) == 2 and proofs[-1][0] == outputs['details'][1]
