"""Formal-entry and actual file publication regression tests (no provider calls)."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent import commission_chain as chain, adaptive_export
from bonus_agent.agent import run_agent
from bonus_agent.infra.atomic import publish_staged
from bonus_agent.llm import FakeLLM
from bonus_agent.recovery import fingerprint
from test_adaptive_commission_workflow import Contracts, _write_sources


@pytest.mark.parametrize('changed_at',['settlement_review','workbook','model_route'])
def test_formal_route_stops_if_execution_version_changes_after_approval(tmp_path,monkeypatch,changed_at):
    out=tmp_path/'out';paths=_write_sources(tmp_path/'materials')
    fixture=Contracts();fixture.bad_gross=False
    changed=False
    actual_profile=chain.execution_profile
    # Use the real workflow, and inject only the observation of a changed
    # executable fingerprint. A separate release probe mutates actual bytes.
    def profile(mode=chain.MODE):
        p=actual_profile(mode)
        return fingerprint([p,'new version']) if changed and changed_at!='model_route' else p
    monkeypatch.setattr(chain,'execution_profile',profile)
    llm=FakeLLM(fixture.primary,name='fixture-flash')
    def reviewer(messages):
        nonlocal changed
        packet=json.loads(messages[-1]['content'])
        if packet.get('current_node')=='settlement_review' and changed_at in ('settlement_review','model_route'):
            changed=True
            if changed_at=='model_route':llm.checker_llm.think_timeout=987654
        return fixture.reviewer(messages)
    llm.checker_llm=FakeLLM(reviewer,name='fixture-pro')
    sc=SimpleNamespace(execution=chain.ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(llm,paths,out,scenario=sc,period='2027-01',max_steps=250)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    stored=rv.state_of(cs.load_case(out))
    cs.confirm_totals(out,chain.SCHEME,rv.receipt_token(stored),'fictional test approval')
    before=cs.load_case(out)['total_confirmations']
    if changed_at=='workbook':
        real_write=adaptive_export.write_adaptive_workbook
        def write(*args,**kwargs):
            nonlocal changed
            result=real_write(*args,**kwargs)
            if args[2] is not None:changed=True
            return result
        monkeypatch.setattr(adaptive_export,'write_adaptive_workbook',write)
    # Ensure the regression also preserves an existing, already displayed
    # workbook rather than overwriting it with the rejected candidate.
    old=(out/'总额预核算.xlsx').read_bytes()
    (out/'result.xlsx').write_bytes(old)
    final=run();case=cs.load_case(out);state=rv.state_of(case)
    assert changed and final.status=='FAILED',final.error
    assert state['adaptive_diagnostic']['details']['failure_code']=='execution_version_changed'
    assert case['total_confirmations']==before
    assert (out/'result.xlsx').read_bytes()==old
    assert 'excel' not in final.outputs
    assert not (out/'engine_results.json').exists()


def test_group_publication_rolls_back_existing_bytes_when_postcheck_fails(tmp_path):
    out=tmp_path/'out';out.mkdir();staged=out/'candidate';staged.mkdir()
    old=out/'result.xlsx';old.write_bytes(b'old approved bytes')
    a=staged/'result.xlsx';a.write_bytes(b'new candidate bytes')
    b=staged/'results.json';b.write_bytes(b'new metadata')
    checks=[]
    def verify():
        checks.append(True)
        if len(checks)==2:raise ValueError('execution version changed')
    with pytest.raises(ValueError,match='execution version changed'):
        publish_staged(staged,out,{'excel':a,'json':b},verify)
    assert old.read_bytes()==b'old approved bytes'
    assert not (out/'results.json').exists()
