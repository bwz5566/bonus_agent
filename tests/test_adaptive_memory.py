"""Cross-case source memory is a revalidated hint, never an old result."""
from decimal import Decimal as D
import json
from types import SimpleNamespace

from bonus_agent.agent import run_agent
from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts,_write_sources


def _run(c,files,out,scenario):
    flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    return run_agent(flash,files,out,scenario=scenario,period='2027-01',max_steps=300),flash


class MemoryContracts(Contracts):
    def __init__(self):super().__init__();self.bad_gross=False;self.rule_requests=0;self.current_reviews=0
    def reply(self,msg):
        if json.loads(msg[-1]['content'])['current_node'].startswith('adaptive/rules/'):self.rule_requests+=1
        return super().reply(msg)
    def reviewer(self,msg):
        p=json.loads(msg[-1]['content'])
        if p['current_node'].startswith('adaptive/rules/'):
            # Interpret from the new case's source units; the fixture must not
            # require that Flash always compiled every source before review.
            self.handle_units(p['input']);self.current_reviews+=1
        return super().reviewer(msg)


def test_memory_is_retrieved_for_exact_rule_sources_and_switch_really_disables_it(tmp_path):
    store=tmp_path/'scenario'/'adaptive_memory.json'
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None,use_memory=True,memory_store=store)
    files1=_write_sources(tmp_path/'first_materials');out1=tmp_path/'first';c1=MemoryContracts()
    first,_=_run(c1,files1,out1,scenario);assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    s1=rv.state_of(cs.load_case(out1));cs.confirm_totals(out1,SCHEME,rv.receipt_token(s1),'虚构测试财务')
    finished,_=_run(c1,files1,out1,scenario);assert finished.status=='OK',finished.error
    mem=json.loads(store.read_text('utf8'));assert mem['sources'];assert 'projects' not in mem and 'people' not in mem
    files2=_write_sources(tmp_path/'new_materials');transaction=next(f for f in files2 if f.name=='transactions.csv');transaction.write_text(transaction.read_text('utf8').replace(',1000',',1500',1),encoding='utf8')
    c2=MemoryContracts();out2=tmp_path/'second';second,flash=_run(c2,files2,out2,scenario)
    assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    s2=rv.state_of(cs.load_case(out2));assert D(s2['basis_view']['pool'])>D(s1['basis_view']['pool'])
    assert any(e['node'].endswith('/当前原件经验候选') for e in s2['events']) and c2.rule_requests<c1.rule_requests and c2.current_reviews>0
    assert not s2.get('approval')  # old total confirmation was not reused
    # Same inputs but an explicit no-memory switch really bypasses retrieval.
    scenario.use_memory=False;c3=MemoryContracts();out3=tmp_path/'third';third,_=_run(c3,files2,out3,scenario)
    assert third.status=='AWAITING_TOTAL_CONFIRMATION',third.error
    s3=rv.state_of(cs.load_case(out3));assert not s3['adaptive_memory']['enabled'] and not any(e['node'].endswith('/当前原件经验候选') for e in s3['events'])
    assert D(s3['basis_view']['pool'])==D(s2['basis_view']['pool'])


def test_user_can_withdraw_incorrect_advisory_memory_without_erasing_or_resurrecting_it(tmp_path,monkeypatch):
    from bonus_agent.adaptive_memory import AdaptiveMemory,source_unit_key
    from bonus_agent.recovery import fingerprint
    monkeypatch.setattr(rv,'approval_matches',lambda state:True)  # synthetic acceptance fixture only
    unit={'file':'fictional_policy.docx','where':'2','text':'本批按实际有效记录核算。'};files={'fictional_policy.docx':'a'*64}
    proposal={'disposition':'operative','reason':'实际口径','clauses':[{'quote':unit['text'],'meaning':'按有效记录核算','kind':'policy'}]}
    receipt={'status':'PASS','reviewer':'fixture-pro','output':fingerprint(proposal)}
    state={'status':'OK','files':files,'profile':'synthetic','period':'2027-05','receipts':{'basis_review':{'status':'PASS'},'settlement_review':{'status':'PASS'}},
           'adaptive_rule_unit_proofs':{'R1':{'digest':fingerprint(unit),'proposal':proposal,'receipt':receipt}},'repair_tickets':{}}
    path=tmp_path/'memory'/'adaptive_memory.json';mem=AdaptiveMemory(path,'fictional')
    assert mem.remember_case(state,{'R1':unit})['sources']==1
    key=source_unit_key(unit,files);assert mem.source_candidates({'R1':unit},files)[0]['R1']==proposal
    assert mem.withdraw([('sources',key)],'旧经验理解不准确','测试用户')==1
    reloaded=AdaptiveMemory(path,'fictional');assert reloaded.source_candidates({'R1':unit},files)[0]=={}
    assert reloaded.data['sources'][key]['proposal']==proposal and reloaded.data['sources'][key]['withdrawn']['by']=='测试用户'
    assert reloaded.remember_case(state,{'R1':unit})['sources']==0
    assert AdaptiveMemory(path,'fictional').data['sources'][key]['status']=='withdrawn'
