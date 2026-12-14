"""Regressions for node-specific assignment, retries and financial publication."""
from types import SimpleNamespace

import pytest

from bonus_agent import commission_grid as grid, commission_grid_review as review
from bonus_agent.commission_sources import Catalog


def test_assignment_feedback_identifies_omitted_routes_and_extraneous_tables():
    # Different routes can share a column. A table ID is never a substitute
    # for an explicit assignment per route.
    routes=['T73','T85','T18']
    with pytest.raises(grid.Unsupported) as error:
        grid.require_routes(routes,{'T85':['T9',2],'T9':['T9',2]},'gross','毛利列')
    assert all(t in str(error.value) for t in ('T73','T18','T9','gross'))
    grid.require_routes(routes,{k:['T9',2] for k in routes},'gross','毛利列')


@pytest.mark.parametrize('field,value',[
    ('business_scope',{'organization':'其他事业群','award':'提成奖','mode':'configured'}),
    ('business_scope',{'organization':'第三事业群','award':'专项奖','mode':'configured'}),
    ('award_target','季度奖'),('revision_id','changed'),('active_rules',[{'text':'改变达成规则'}]),
    ('initial_instruction','调整毛利规则'),('partition_parent_period','2025-01~2025-06')])
def test_no_implicit_business_scope_or_overriding_revision(monkeypatch,field,value):
    state={'business_scope':{'organization':'第三事业群','award':'提成奖','mode':'configured'},field:value}
    monkeypatch.setattr(grid,'source_text',lambda _:pytest.fail('should not enter structure discovery'))
    assert not grid.discover(Catalog([]),'202501',state)


def test_grid_retry_returns_only_failed_node_then_requires_real_review(monkeypatch):
    flash=SimpleNamespace(name='test-flash')
    checker=SimpleNamespace(name='test-pro')
    state=dict(identity='case-id',business_scope={},receipts={},events=[])
    calls=[]
    def ask(model,task,data,prompt,**kwargs):
        calls.append((model.name,task,kwargs))
        if kwargs.get('review'):
            return dict(status='PASS',reason='checked')
        if model is flash:
            return {'gross':{'P1':['P1',2]}}
        return {'gross':{'S3':['P1',2],'S8':['P1',3]}}
    def validate(value):
        grid.require_routes(['S3','S8'],value['gross'],'gross','毛利参数')
        return value
    def fail(*args,**kwargs):
        pytest.fail('technical assignment should not require a financial decision')
    engine=review.GridCompiler(None,'202503',state,({}, {}, [], {}, {}),ask,flash,checker,lambda *a:None,fail)
    packet=({'gross_template':{'S3':[],'S8':[]},'tables':{}},'仅核验毛利')
    with pytest.raises(review.ChainError,match='回执'):
        engine.build('coefficient_policy',packet,validate)
    assert [r[0] for r in calls]==['test-flash','test-flash','test-pro','test-pro']
    assert calls[1][2]['feedback']['required_gross_keys']==['S3','S8']
    assert calls[-1][2]['review'] and calls[-1][2]['think']
    assert len(set(t for _,t,_ in calls))==1
    assert not state['grid_decisions'] and not state['receipts']


def test_replay_rejects_changed_compiled_parameters_before_money(monkeypatch):
    import bonus_agent.source_integrity as integrity
    from bonus_agent.adaptive_compiler import replay_basis
    cat=Catalog([])
    saved={'native':grid.VERSION,'source_reader_version':cat.reader_version,'material_source_proof':{},
           'parts':{'choices':{'project_policy':{},'coefficient_policy':{},'hold_policy':{}},
                    'operator':grid.VERSION,'monthly':{'202601':{'offset':'0.4'}}}}
    monkeypatch.setattr(integrity,'material_source_proof',lambda cat:{})
    monkeypatch.setattr(grid,'source_index',lambda *a:{})
    monkeypatch.setattr(grid,'signals',lambda *a:({},[],{},{}))
    for name in ('project_policy','coefficient_policy','hold_policy'):
        monkeypatch.setattr(grid,name,lambda *a:{})
    monkeypatch.setattr(grid,'bind_months',lambda *a:{'202601':{'offset':'0.3'}})
    monkeypatch.setattr(grid,'compute_grid',lambda *a:pytest.fail('must not use changed contract'))
    with pytest.raises(grid.Unsupported,match='已审参数'):
        replay_basis(cat,saved,'202601')


def test_monthly_sources_are_separate_for_same_customer_and_area(monkeypatch):
    import bonus_agent.commission_report_sources as reporting
    def fake_source(cat,basis,specs,period,**kwargs):
        assert list(basis['projects'])==[period+'|a']
        return dict(groups={('customer_budget','a'):[period],('region_budget','east'):[period],
                            ('gross',period+'|a'):[period]},history={'a':{period:[]}},
                    current_sales={'a':specs['amount']},customers=['a'],debt={},
                    projects={period+'|a':{'customer_key':'a'}},policies={})
    monkeypatch.setattr(grid,'annual_ledger',lambda *args:{})
    monkeypatch.setattr(reporting,'build_report_sources',fake_source)
    parts={'202409':{'amount':7},'202410':{'amount':42}}
    basis={'projects':{p+'|a':{'month':p} for p in parts}}
    result=reporting.build_monthly_report_sources(None,basis,parts)
    assert result['current_sales']=={'202409|a':7,'202410|a':42}
    for month in parts:
        assert result['groups']['region_budget',month+'|east']==[month]
        assert result['groups']['gross',month+'|a']==[month]
        assert result['projects'][month+'|a']['customer_key']==month+'|a'
    basis['projects']['outside']={'month':'202411'}
    with pytest.raises(ValueError,match='覆盖范围'):
        reporting.build_monthly_report_sources(None,basis,parts)


def test_canonical_manifest_handles_unsorted_ids_without_relaxing_financial_checks(tmp_path):
    from bonus_agent.commission_artifacts import (StateProjection,hydrate_state,PREVIEW,REF,ArtifactIntegrityError)
    from bonus_agent.recovery import fingerprint
    basis={'projects':{'east':{'alloc':'1'},'central':{'alloc':'2'}},
           'objects':{'east':{},'central':{}},'totals':{'fund':'3'},'pool':'3'}
    state=dict(mode='sales_commission_v2',basis_digest=fingerprint(basis),basis_view=basis)
    projected=StateProjection(tmp_path).project(state)
    assert projected[PREVIEW]['objects']==['central','east']
    assert hydrate_state(tmp_path,projected)['basis_view']==basis
    def legacy(objects,amount='3'):
        p={**projected[PREVIEW],'objects':objects,'pool':amount}
        return {**projected,PREVIEW:p,REF:{**projected[REF],'preview_digest':fingerprint(p)}}
    assert hydrate_state(tmp_path,legacy(['east','central']))['basis_view']==basis
    for bad in [legacy(['east','east']),legacy(['east']),legacy(['east','central'],'10')]:
        with pytest.raises(ArtifactIntegrityError):
            hydrate_state(tmp_path,bad)
