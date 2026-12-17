"""New public entry and old version compatibility use actual routing receipts."""
from pathlib import Path
from decimal import Decimal as D
import json

from bonus_agent import case as cs,commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import uses_fixed,ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from bonus_agent.scenarios import Registry
from bonus_agent.scenarios.context import prepare_author_case
from bonus_agent.scenarios.identity import scheme_name
from test_adaptive_commission_workflow import Contracts,_write_sources
import pytest
from openpyxl import load_workbook


@pytest.mark.parametrize('sid',[None,'other_bonus','eng_dev_bonus','annual_bonus','sales_commission'])
def test_all_new_public_author_contexts_use_one_executor(tmp_path,sid):
    reg=Registry(home=tmp_path/'scenarios')
    scenario=prepare_author_case(reg,sid,[],tmp_path/'new',period='2027-01',use_memory=False)
    assert scenario.execution=='adaptive' and uses_fixed(scenario,tmp_path/'new',True)
    assert not scenario.use_memory
    if sid is None:assert scenario.memory_store is None
    if sid!='sales_commission':assert scenario.award_scheme!='提成奖'


def test_old_workspace_keeps_real_legacy_route_and_new_round_can_migrate(tmp_path):
    reg=Registry(home=tmp_path/'scenarios');out=tmp_path/'old';out.mkdir()
    cs.save_case(out,{'created':'2027-01-01','rounds':[],'workspace':{'workflow':{'enabled':True},'datasets':{}}})
    assert prepare_author_case(reg,None,[],out,resume=True) is None
    s=prepare_author_case(reg,'annual_bonus',[],out,resume=True)
    assert s.execution=='generic' and not uses_fixed(s,out,True)
    s=prepare_author_case(reg,'annual_bonus',[],out,resume=False)
    assert s.execution=='adaptive' and uses_fixed(s,out,False)


def test_old_unscoped_commission_case_keeps_original_namespace(tmp_path):
    reg=Registry(home=tmp_path/'scenarios');out=tmp_path/'old_commission';out.mkdir()
    cs.save_case(out,{'created':'2027-01-01','rounds':[],'workspace':{'workflow':{'fixed_commission':{'mode':ADAPTIVE_MODE,'status':'APPROVED','period':'202701','files':{}}}}})
    old=prepare_author_case(reg,'sales_commission',[],out,period='2027-01',resume=True)
    assert not old.business_scope
    assert old.rule_store==reg.data_dir('sales_commission')/'commission_rules'/'versions.json'
    new=prepare_author_case(reg,'sales_commission',[],tmp_path/'new',period='2027-01')
    assert new.business_scope['organization']=='第三事业群' and new.rule_store!=old.rule_store


def test_independent_department_actual_entry_keeps_scope_through_approval_and_calculation(tmp_path):
    from bonus_agent.scenarios import ScenarioError
    files=_write_sources(tmp_path/'materials');out=tmp_path/'case';reg=Registry(home=tmp_path/'scenarios')
    ctx=prepare_author_case(reg,'department_commission',files,out,organization_scope='工程部',use_memory=True,period='2027-01')
    c=Contracts();c.bad_gross=False;llm=FakeLLM(c.primary,name='fixture-flash');llm.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    result=run_agent(llm,files,out,scenario=ctx,period='2027-01',max_steps=300)
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=rv.state_of(cs.load_case(out));assert state['business_scope']==ctx.business_scope
    assert state['rule_store'] is None and not state['adaptive_memory']['enabled']
    with pytest.raises(ScenarioError,match='所属事业群/部门不同'):
        prepare_author_case(reg,'department_commission',files,out,organization_scope='生产部',period='2027-01')
    cs.confirm_totals(out,scheme_name(state),rv.receipt_token(state),'测试财务')
    resume=prepare_author_case(reg,'department_commission',files,out,period='2027-01')
    assert resume.business_scope==ctx.business_scope and not resume.use_memory
    done=run_agent(llm,files,out,scenario=resume,period='2027-01',max_steps=300)
    assert done.status=='OK',done.error
    final=rv.state_of(cs.load_case(out));assert final['business_scope']==ctx.business_scope and rv.approval_matches(final)
    assert D(final['basis_view']['pool'])==D('108.80')
    for filename in ('总额预核算.xlsx','result.xlsx'):
        book=load_workbook(out/filename,read_only=True,data_only=True)
        try:
            values=dict(list(book['版本与审批'].values)[1:]);assert values['所属事业群/部门']=='工程部' and values['核算奖项']=='提成奖'
            assert '不共享规则和记忆' in values['规则适用范围']
        finally:book.close()


def test_other_award_real_engine_uses_actual_scheme_and_report_after_human_gate(tmp_path):
    files=_write_sources(tmp_path/'materials');out=tmp_path/'case';reg=Registry(home=tmp_path/'scenarios');ctx=prepare_author_case(reg,'other_bonus',files,out,use_memory=False,period='2027-01')
    c=Contracts();c.bad_gross=False;llm=FakeLLM(c.primary,name='fixture-flash');llm.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    ar=run_agent(llm,files,out,scenario=ctx,period='2027-01',max_steps=300)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    s=rv.state_of(cs.load_case(out));scheme=scheme_name(s)
    assert s['mode']==ADAPTIVE_MODE and scheme==ctx.award_scheme and scheme!='提成奖'
    assert not (out/'result.xlsx').exists()
    with pytest.raises(cs.ConfirmError):cs.confirm_totals(out,'提成奖',rv.receipt_token(s),'测试财务')
    cs.confirm_totals(out,scheme,rv.receipt_token(s),'测试财务')
    ar=run_agent(llm,files,out,scenario=ctx,period='2027-01',max_steps=300)
    assert ar.status=='OK',ar.error
    current=rv.state_of(cs.load_case(out));assert current['approval']['scheme']==scheme and rv.approval_matches(current)
    assert D(current['basis_view']['pool'])==D('108.80')
    assert set(json.loads((out/'engine_results.json').read_text(encoding='utf8')))=={scheme}
    w=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        assert '奖金核算底稿' in w.sheetnames and '提成奖核算底稿' not in w.sheetnames
        assert w['奖金核算底稿']['A1'].value=='核算对象键'
    finally:w.close()


def test_new_web_other_award_upload_and_approved_result_one_user(tmp_path):
    pytest.importorskip('fastapi')
    from fastapi.testclient import TestClient
    from bonus_agent.web import create_app
    from test_adaptive_program import fixture
    from copy import deepcopy
    # Web upload order is independent of the fixture's initial S-number
    # order. The simulated model must read actual inventory source IDs, as
    # the real model does, not require a production file-order workaround.
    class WebContracts(Contracts):
        def __init__(self):
            super().__init__();catalog,*_=fixture();self.source_files={sid:s.file for sid,s in catalog.sheets.items()}
            self.original=(deepcopy(self.ds),deepcopy(self.params),deepcopy(self.plan),deepcopy(self.roster))
        def reply(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='award/goal':
                # The uploaded policy explicitly splits two roles, with a pending balance.
                return dict(mode='distribution',outputs=['合同奖励'],tables=['S1'],rules=['R1'],
                            reason='项目核算后按合作伙伴、售后服务分配，未指定实名的部分待分配')
            if p['current_node']=='adaptive/source_inventory':
                actual={s['file']:s['id'] for s in p['input']['sheets']};mapping={sid:actual[name] for sid,name in self.source_files.items()}
                def remap(x):
                    if isinstance(x,dict):return {k:mapping.get(v,v) if k=='sheet' and isinstance(v,str) else remap(v) for k,v in x.items()}
                    if isinstance(x,list):return list(map(remap,x))
                    return x
                self.ds,self.params,self.plan,self.roster=map(remap,self.original)
            if p['current_node'].startswith('adaptive/award_scope/'):
                return {'groups':{gid:{'relation':'target','award':p['input']['target_award'],
                    'quote':next(iter(g['members'].values())),'reason':'该测试的唯一独立合同奖励规则'} for gid,g in p['input']['groups'].items()}}
            return super().reply(msg)
    contracts=WebContracts();contracts.bad_gross=False
    def models():
        primary=FakeLLM(contracts.primary,name='fixture-flash')
        primary.checker_llm=FakeLLM(contracts.reviewer,name='fixture-pro')
        return primary
    app=create_app(tmp_path/'web',models,max_steps=300);store=app.state.store
    store.users.add('owner','password-123',['editor','approver'],'单一测试财务')
    client=TestClient(app)
    assert client.post('/login',data={'username':'owner','password':'password-123'},follow_redirects=False).status_code==303
    token=client.cookies['bonus_session'];csrf=store.csrf(token)
    def post(url,data=None,files=None):return client.post(url,data={'csrf':csrf,**(data or {})},files=files,follow_redirects=False)
    assert post('/cases',{'name':'未指定奖项','scenario':'other_bonus','mode':'author','period':'2027-01'}).status_code==400
    response=post('/cases',{'name':'新通用奖金','scenario':'other_bonus','mode':'author','period':'2027-01','award_target':'合同奖励'})
    assert response.status_code==303
    cid=response.headers['location'].split('/')[-1].split('?')[0];meta=store.meta(cid)
    assert meta['execution']=='adaptive' and meta['scenario']=='other_bonus' and meta['award_target']=='合同奖励' and not meta['memory']
    inputs=_write_sources(tmp_path/'materials');out=store.dir(cid)/'out'
    assert post(f'/cases/{cid}/materials',files=[('files',(p.name,p.read_bytes())) for p in inputs]).status_code==303
    assert post(f'/cases/{cid}/run').status_code==303
    job=app.state.runner.jobs[cid];job.thread.join(60);assert job.result=='AWAITING_TOTAL_CONFIRMATION',(job.status,job.message)
    state=rv.state_of(cs.load_case(out));scheme=scheme_name(state)
    page=client.get(f'/cases/{cid}').text
    assert '确认本版本总额并继续人员分配' in page and scheme in page and not (out/'result.xlsx').exists()
    assert post(f'/cases/{cid}/confirm-totals',{'scheme':scheme,'digest':rv.receipt_token(state)}).status_code==303
    job=app.state.runner.jobs[cid];job.thread.join(60)
    current=rv.state_of(cs.load_case(out));assert current['status']=='OK',(job.status,job.message,current.get('status'))
    assert rv.approval_matches(current) and current['approval']['by']=='单一测试财务'
    assert D(current['basis_view']['pool']) == D('108.80')
    assert (out/'result.xlsx').exists() and set(json.loads((out/'engine_results.json').read_text('utf8')))=={scheme}
    assert '本版奖金核算链路已逐节点验收' in client.get(f'/cases/{cid}').text
