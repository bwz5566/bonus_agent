"""Regressions for node-specific assignment, retries and financial publication."""
from types import SimpleNamespace

import pytest

from bonus_agent import commission_grid as grid, commission_grid_review as review
from bonus_agent.commission_sources import Catalog



def test_pending_grid_candidate_is_recompiled_and_independently_reviewed_on_resume():
    state=dict(identity='same',business_scope={},receipts={},events=[])
    flash=SimpleNamespace(name='flash')
    pro=SimpleNamespace(name='pro')
    calls=[]
    validated=[]
    def ask(model,*_,**kw):
        calls.append(model.name)
        if kw.get('review'):raise TimeoutError('review connection closed')
        return {'source':'actual'}
    def build(prompt='current'):
        compiler=review.GridCompiler(None,'202603',state,({}, {}, [], {}, {}),ask,flash,pro,
                                     lambda *a:None,lambda *a:pytest.fail())
        def validate(d):
            validated.append(d)
            return d
        with pytest.raises(TimeoutError):
            compiler.build('hold_policy',({},prompt),validate)
        assert state['receipts']=={}
    build()
    build()
    assert calls==['flash','pro','pro'] and len(validated)==2
    state['grid_pending']['hold_policy']['proposal']['source']='modified'
    build()
    assert calls[-2:]==['flash','pro']
    build('new material')
    assert calls[-2:]==['flash','pro']


def test_unsupported_claim_gets_capability_check_but_genuine_gap_still_falls_back():
    state=dict(identity='demo',business_scope={},receipts={},events=[])
    calls=[]
    def ask(model,task,data,prompt,**kwargs):
        calls.append((model,kwargs))
        return {'status':'UNSUPPORTED','reason':'年度封顶需要累计发放的金额'}
    compiler=review.GridCompiler(None,'202603',state,({}, {}, [], {}, {}),ask,
                                 SimpleNamespace(name='flash'),SimpleNamespace(name='pro'),
                                 lambda *args:None,lambda *a:pytest.fail())
    with pytest.raises(grid.Unsupported,match='年度封顶'):
        compiler.build('hold_policy',({},'read actual rule'),lambda d:pytest.fail())
    assert [m.name for m,_ in calls]==['flash','pro']
    assert calls[1][1]['think'] is True
    assert not state['receipts']
