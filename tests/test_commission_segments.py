from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from bonus_agent.commission_revision import version_segments
from bonus_agent.commission_segments import combine_basis,combine_settlements,validate_partition_contract
from bonus_agent.adaptive_sources import compile_inputs
from bonus_core.engine.adaptive import CalculationProgram,ProgramError
from test_adaptive_program import fixture,op,ref


def test_actual_effective_months_partition_and_latest_authority():
    old={'id':'a','field':'rate','from':'202701','value':'10%'}
    new={'id':'b','field':'rate','from':'202703','to':'202704','value':'20%'}
    segments=version_segments([old,new],'2027-01~2027-05')
    assert [s['months'] for s in segments]==[['202701','202702'],['202703','202704'],['202705']]
    assert [s['rules'][0]['id'] for s in segments]==['a','b','a']


def test_segmented_basis_uses_exact_actual_month_objects_and_rejects_global_dependency():
    c,ds,params,plan,roster=fixture();c.sheets['S2'].rows[-1]=(999,'202702','S','0008')
    plan['population']['keys'].insert(0,'month');branches=[]
    for month,factor in [('202701',1),('202702',2)]:
        p=deepcopy(plan);p['metrics']['gross']['expr']=op('mul',p['metrics']['gross']['expr'],factor)
        program=CalculationProgram(compile_inputs(c,ds,params,{},period=month),p,month);basis=program.basis()
        state={'adaptive_basis_contract':{'parts':{'scope_mapping':{'datasets':ds,'population':p['population']},'hold_policy':{'metrics':p['metrics']}}},'receipts':{'basis_review':{'status':'PASS'}}}
        branches.append(({'months':[month],'period':month,'rules':[{'fictional_multiplier':factor}]},state,program,basis))
    result=combine_basis(branches)
    assert len(result['projects'])==3 and result['pool']==sum((b[3]['pool'] for b in branches),D(0))
    damaged=deepcopy(branches[0][1]);damaged['adaptive_basis_contract']['parts']['hold_policy']['metrics']['gross']['expr']={'query':{'dataset':'$population','match':{}}}
    with pytest.raises(ProgramError,match='跨项目/月份全集'):validate_partition_contract(branches[0][0],damaged,branches[0][3])


def test_person_rounding_occurs_after_exact_cumulative_contributions():
    basis={'projects':{'jan':{'segment':'2027-01','alloc':D('.005'),'exact_alloc':[1,200]},'feb':{'segment':'2027-02','alloc':D('.005'),'exact_alloc':[1,200]}},'sums':{'alloc':D('.010')}}
    branches=[]
    for period,key in [('2027-01','jan'),('2027-02','feb')]:
        row={'project':key,'person_id':'ID-001','name':'虚构姓名','destination':'person','exact_raw':[1,200],'raw':D('.005')}
        s={'rows':[row],'people':[{'amount':D('.01')}], 'rounding':{'when':'after_sum','digits':2,'rules':[]}}
        branches.append(({'period':period},{},s))
    result=combine_settlements(branches,basis)
    assert result['people'][0]['raw']==D('.010') and result['people'][0]['amount']==D('.01') and result['residual']==0
    branches[1][2]['rounding']['when']='per_record'
    with pytest.raises(ProgramError,match='舍入时点'):combine_settlements(branches,basis)


def test_formal_runner_partitions_rule_versions_then_uses_one_real_parent_approval(tmp_path):
    import json
    from types import SimpleNamespace
    from openpyxl import load_workbook
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    files=_write_sources(tmp_path/'materials')
    ledger=next(x for x in files if x.name=='different.xlsx');wb=load_workbook(ledger);wb.active['B4']='202702';wb.save(ledger);wb.close()
    policy=next(x for x in files if x.suffix=='.md');original='奖金总额=净销售额×提成率×回款及时率系数';changed=original+'×0.5'
    policy.write_text(policy.read_text('utf8').replace('项目由办事处与合同编号组成','项目由月份、办事处与合同编号组成'),encoding='utf8')
    rule_store=tmp_path/'authorized_versions.json'
    rule_store.write_text(json.dumps({'versions':[{'id':'fictional-feb','field':'gross-formula','owner':'hold_policy','kind':'adaptive_clause',
        'label':'实际虚构2月规则','statement':changed,'value':changed,'original_quote':original,'original_unit_text':original,'from':'202702','to':'202702','by':'虚构测试财务'}]},ensure_ascii=False),encoding='utf8')
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=rule_store)
    contract=Contracts();contract.bad_gross=False;contract.plan['population']['keys'].insert(0,'month')
    def run():
        llm=FakeLLM(contract.primary,name='fixture-flash');llm.checker_llm=FakeLLM(contract.reviewer,name='fixture-pro')
        return run_agent(llm,files,tmp_path/'out',scenario=scenario,period='2027-01~2027-02',max_steps=500)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    out=tmp_path/'out';state=rv.state_of(cs.load_case(out));assert len(state['segment_records'])==2
    assert D(state['basis_view']['pool'])==D('128.78')
    for segment in state['segment_records']:assert not rv.state_of(cs.load_case(out/segment['relative'])).get('approval')
    approval=cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构测试财务')
    assert len(approval['segment_approvals'])==2
    final=run();assert final.status=='OK',final.error
    details=json.loads((out/'commission_details.json').read_text('utf8'))
    assert {p['id']:D(p['amount']) for p in details['settlement']['people'] if p['destination']=='person'}=={'A001':D('77.27'),'B001':D('30.72')}
    assert D(details['settlement']['pending'])==D('20.79')
    assert (out/'result.xlsx').is_file()
    final_state=rv.state_of(cs.load_case(out))
    for segment in final_state['segment_records']:
        child=rv.state_of(cs.load_case(out/segment['relative']));assert child['approval']['parent_authority']['parent_token']==approval['token']
