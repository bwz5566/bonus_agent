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


def test_changed_basis_without_new_digest_cannot_be_persisted(tmp_path):
    basis=fixture_basis();digest=fingerprint(basis);basis['pool']='999.00'
    with pytest.raises(ArtifactIntegrityError,match='声明金额指纹不一致'):
        StateProjection(tmp_path).project({'mode':'sales_commission_v2','basis_view':basis,'basis_digest':digest})
