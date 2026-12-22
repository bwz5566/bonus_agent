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
