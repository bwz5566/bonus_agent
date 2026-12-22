from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from bonus_agent.commission_revision import version_segments
from bonus_agent.commission_segments import combine_basis,combine_settlements,validate_partition_contract
from bonus_agent.adaptive_sources import compile_inputs
from bonus_core.engine.adaptive import CalculationProgram,ProgramError
from test_adaptive_program import fixture,op,ref,fld,param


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


def test_segmented_aggregation_with_actual_month_field_named_period_is_local():
    state={'adaptive_basis_contract':{'parts':{
        'scope_mapping':{'datasets':{'orders':{'fields':{'period':{'kind':'month'}}}},'population':{'dataset':'orders','keys':['period']}},
        'project_policy':{'metrics':{'sum_month':{'label':'按实际月汇总','expr':{'query':{'dataset':'$population','match':{'period':{'key':'period'}}}}}}}}}}
    segment={'period':'2027-01','months':['202701']};b={'projects':{'X':{'key_values':{'period':'202701'}}}}
    assert validate_partition_contract(segment,state,b)=='period'
    # The equivalent explicit same-month predicate is also local, even when
    # it is in the where tree instead of the query match dictionary.
    q=state['adaptive_basis_contract']['parts']['project_policy']['metrics']['sum_month']['expr']['query']
    q['match']={};q['where']=op('and',op('eq',fld('period'),{'key':'period'}),True)
    assert validate_partition_contract(segment,state,b)=='period'
    q['where']=op('or',op('eq',fld('period'),{'key':'period'}),True)
    with pytest.raises(ProgramError,match='跨项目/月份全集'):validate_partition_contract(segment,state,b)


def test_relative_month_normalization_needs_actual_source_and_preserves_business_filter():
    from bonus_agent.adaptive_compiler import normalize_full_period_population
    c,ds,params,plan,roster=fixture();pop=deepcopy(plan['population']);pop['keys'].insert(0,'month')
    other=op('ne',fld('revenue'),0);pop['where']=op('and',other,pop['where']);scope={'population':pop,'datasets':ds}
    original=deepcopy(scope);full={'R1':{'quote':'仅本核算期交易参与。'}}
    assert normalize_full_period_population(scope,full,'2027Q1')
    assert pop['where']==op('and',other,op('in_period',fld('month')))
    assert normalize_full_period_population(scope,full,'2027Q1')==[]
    with pytest.raises(ProgramError,match='最后一个月'):normalize_full_period_population(deepcopy(original),{},'2027Q1')
    end={'R2':{'quote':'仅计算本期最后一个月。'}}
    exact=deepcopy(original);assert normalize_full_period_population(exact,end,'2027Q1')==[] and exact==original
    with pytest.raises(ProgramError,match='最后一个月'):normalize_full_period_population(deepcopy(original),{**full,**end},'2027Q1')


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


@pytest.mark.parametrize('manual_stop',[False,True])
def test_formal_runner_partitions_rule_versions_then_uses_one_real_parent_approval(tmp_path,manual_stop):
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
    business_scope={'organization':'第二事业群/工程部','award':'提成奖','mode':'configured'}
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=rule_store,business_scope=business_scope)
    contract=Contracts();contract.bad_gross=False;contract.plan['population']['keys'].insert(0,'month')
    def run(**kwargs):
        llm=FakeLLM(contract.primary,name='fixture-flash');llm.checker_llm=FakeLLM(contract.reviewer,name='fixture-pro')
        return run_agent(llm,files,tmp_path/'out',scenario=scenario,period='2027-01~2027-02',max_steps=500,**kwargs)
    if manual_stop:
        stopped=run(should_stop=lambda: True)
        assert stopped.status=='STOPPED' and not stopped.failure_context and not stopped.results
        assert rv.state_of(cs.load_case(tmp_path/'out'))['events'][-1]['status']=='STOPPED'
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    out=tmp_path/'out';state=rv.state_of(cs.load_case(out));assert len(state['segment_records'])==2
    assert state['business_scope']==business_scope
    from bonus_agent.adaptive_audit import deep_receipt
    assert deep_receipt(state['receipts']['basis_review']) and len(state['receipts']['basis_review']['semantic_review']['child_reviews'])==2
    assert D(state['basis_view']['pool'])==D('128.78')
    for segment in state['segment_records']:
        child=rv.state_of(cs.load_case(out/segment['relative']))
        assert not child.get('approval') and child['business_scope']==business_scope
    approval=cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构测试财务')
    assert len(approval['segment_approvals'])==2
    final=run();assert final.status=='OK',final.error
    details=json.loads((out/'commission_details.json').read_text('utf8'))
    assert {p['id']:D(p['amount']) for p in details['settlement']['people'] if p['destination']=='person'}=={'A001':D('77.27'),'B001':D('30.72')}
    assert D(details['settlement']['pending'])==D('20.79')
    assert (out/'result.xlsx').is_file()
    final_state=rv.state_of(cs.load_case(out))
    assert deep_receipt(final_state['receipts']['settlement_review']) and final_state['business_scope']==business_scope
    for segment in final_state['segment_records']:
        child=rv.state_of(cs.load_case(out/segment['relative']));assert child['approval']['parent_authority']['parent_token']==approval['token'];assert child['business_scope']==business_scope


def test_formal_segments_apply_full_period_person_adjustments_once(tmp_path):
    import json
    from types import SimpleNamespace
    from openpyxl import load_workbook
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import PersonalContracts,_write_sources
    paths=_write_sources(tmp_path/'materials');policy=paths[-1]
    ledger=next(x for x in paths if x.name=='different.xlsx');wb=load_workbook(ledger);wb.active['B4']='202702';wb.save(ledger);wb.close()
    original=policy.read_text('utf8').splitlines()[:8]
    original[0]=original[0].replace('项目由办事处与合同编号组成','项目由月份、办事处与合同编号组成')
    policy.write_text('\n'.join(original+[
        '每笔项目仅归属合作伙伴登记的员工，按唯一编号直接归属，不分权重。',
        '人员主表全员输出，整个核算期间全部项目按人员编号累计实际归属，读取姓名和个人计奖系数。',
        '人员应得=ROUND(归属合计×个人计奖系数,2)',
        '预发按唯一预发记录及人员编号汇总，多条累加，无记录为零。',
        '实际抵扣=min(人员应得,预发合计)',
        '本次实发=max(人员应得-预发合计,0)',
        '超预发=max(预发合计-人员应得,0)',
        '输出项目底稿：净销售额、agreement；输出人员核算底稿：员工编号、预发合计、个人计奖系数，并汇总各金额列。',
    ]),encoding='utf8')
    employees=policy.parent/'employees.csv';employees.write_text('ID,Name,Factor\nA001,同名甲,0.5\nB001,同名甲,1\nC001,无订单,1\n',encoding='utf8')
    advances=policy.parent/'advances.csv';advances.write_text('Record,ID,Amount\nR1,A001,20\nR2,A001,5\nR3,B001,3\n',encoding='utf8');paths += [employees,advances]
    rule_store=tmp_path/'authorized_versions.json';old=original[4]
    rule_store.write_text(json.dumps({'versions':[{'id':'fictional-feb','field':'gross-formula','owner':'hold_policy','kind':'adaptive_clause',
        'label':'实际虚构2月规则','statement':old+'×0.5','value':old+'×0.5','original_quote':old,'original_unit_text':old,'from':'202702','to':'202702','by':'虚构测试财务'}]},ensure_ascii=False),encoding='utf8')
    c=PersonalContracts();c.plan['population']['keys'].insert(0,'month');out=tmp_path/'out'
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=rule_store)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01~2027-02',max_steps=600)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    state=rv.state_of(cs.load_case(out));assert D(state['basis_view']['pool'])==D('128.78')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构测试财务')
    final=run();assert final.status=='OK',final.error
    detail=json.loads((out/'commission_details.json').read_text('utf8'));s=detail['settlement'];people={p['id']:p for p in s['people']}
    # Independently: 128.78 * 0.5 - (20 + 5) = 39.39; summing
    # monthly payouts would falsely apply the same advance twice.
    assert {k:D(p['amount']) for k,p in people.items()}=={'A001':D('39.39'),'B001':D(0),'C001':D(0)}
    assert D(people['A001']['attributed'])==D('128.78') and D(people['A001']['entitled'])==D('64.39')
    assert D(s['funding_bridge']['deductions']['applied'])==25
    assert D(s['funding_bridge']['rule_adjustment'])==D('64.39') and D(s['residual'])==0
    assert s['person_window_proof']['period']=='2027-01~2027-02'
    wb=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        assert '人员核算底稿' in wb.sheetnames and '人员资金衔接' in wb.sheetnames
        person_rows=list(wb['人员核算底稿'].values)
        assert len(person_rows)==4 and any(r[0]=='A001' and D(str(r[5]))==D('39.39') for r in person_rows[1:])
        advance_index=next(i for i,h in enumerate(person_rows[0]) if h.endswith('[advance]'))
        assert next(r for r in person_rows[1:] if r[0]=='A001')[advance_index]==25  # usable Excel numeric cell, not a formatted string
    finally:wb.close()
    # Use actual replayed branch contracts, not a synthesized final result,
    # to verify a real source or contract difference cannot be reconciled
    # by merely choosing one period or adding its already-paid amounts.
    from bonus_agent.commission_segments import replay_branch,_global_person_contract,_whole_person_scope,_person_semantic_digest
    from bonus_core.engine.adaptive import Dataset,Record
    finished=rv.state_of(cs.load_case(out));branches=[];input_map={}
    for r in finished['segment_records']:
        child,p,b,s=replay_branch(out,r,settlement=True);branches.append((r,child,s));input_map[r['period']]=p.inputs
    a,b=branches;proof=_whole_person_scope(a[2]);assert proof
    different=deepcopy(b[2]);rid=proof[0]['rule_id'];different['rule_coverage'][rid]['clause']['quote']='各月分别计算个人实发，再按姓名汇总全期发放。'
    with pytest.raises(ProgramError,match='全期只执行一次'):_whole_person_scope(different)
    changed=deepcopy(input_map);inp=changed[b[0]['period']];ds=inp.datasets['advances'];row=ds.rows[0]
    inp.datasets['advances']=Dataset(ds.fields,(Record({**row.values,'amount':row.values['amount']+1},row.source,row.cells),*ds.rows[1:]),ds.evidence)
    with pytest.raises(ProgramError) as exc:_global_person_contract(branches,changed,'2027-01~2027-02')
    assert exc.value.details['failure_code']=='segment_person_source_conflict' and exc.value.details['actual_input_conflicts'][0]['dataset']=='advances'
    changed=deepcopy(branches);changed[1][1]['adaptive_roster_contract']['person_plan']['contribution_amount']='rounded_record';changed[1][2]['person_plan']['contribution_amount']='rounded_record'
    with pytest.raises(ProgramError) as exc:_global_person_contract(changed,input_map,'2027-01~2027-02')
    assert exc.value.details['failure_code']=='segment_person_contract_conflict' and exc.value.details['contract_difference']['path']==['contribution_amount']
    # Merely renaming generated metric IDs does not require a financial
    # question or a second payout. Preserve actual DAG and source rules.
    original=a[2]['person_plan'];renamed=deepcopy(original);program=renamed['program'];names={mid:'alt_'+mid for mid in program['metrics']}
    def rename(expr):
        if isinstance(expr,dict):
            if set(expr)=={'ref'}:return {'ref':names[expr['ref']]}
            return {k:rename(v) for k,v in expr.items()}
        if isinstance(expr,list):return [rename(v) for v in expr]
        return expr
    program['metrics']={names[mid]:{**m,'label':'重命名 '+m['label'],'expr':rename(m['expr'])} for mid,m in program['metrics'].items()}
    for ch in program['checks']:ch['expr']=rename(ch['expr'])
    for k in ('total','payable','alloc'):program['funding'][k]=names[program['funding'][k]]
    program['funding']['destinations']={names[mid]:label for mid,label in program['funding']['destinations'].items()}
    for k in ('name_metric','attributed_metric'):renamed[k]=names[renamed[k]]
    assert _person_semantic_digest(original)==_person_semantic_digest(renamed)
    renamed['program']['metrics'][names['applied']]['expr']=op('max',ref(names['due']),ref(names['advance']))
    assert _person_semantic_digest(original)!=_person_semantic_digest(renamed)


def test_formal_multiple_months_in_an_effective_rule_interval_all_enter_basis(tmp_path):
    import json
    from types import SimpleNamespace
    from openpyxl import load_workbook
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    paths=_write_sources(tmp_path/'materials');policy=paths[-1]
    ledger=next(x for x in paths if x.name=='different.xlsx');wb=load_workbook(ledger);wb.active['B4']='202703';wb.active.append([100,'202702','S','0008']);wb.save(ledger);wb.close()
    policy.write_text(policy.read_text('utf8').replace('项目由办事处与合同编号组成','项目由月份、办事处与合同编号组成'),encoding='utf8')
    old='奖金总额=净销售额×提成率×回款及时率系数'
    store=tmp_path/'authorized_versions.json';store.write_text(json.dumps({'versions':[{'id':'fictional-mar','field':'gross-formula','owner':'hold_policy','kind':'adaptive_clause',
        'label':'虚构3月规则','statement':old+'×0.5','value':old+'×0.5','original_quote':old,'original_unit_text':old,'from':'202703','to':'202703','by':'虚构测试财务'}]},ensure_ascii=False),encoding='utf8')
    c=Contracts();c.bad_gross=False;c.plan['population']['keys'].insert(0,'month')
    # The fake compiler deliberately writes eq(month, period.month), which
    # selects just the last month of a multi-month interval. Actual source
    # explicitly says all selected-period transactions participate.
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=store);out=tmp_path/'out'
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01~2027-03',max_steps=600)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    state=rv.state_of(cs.load_case(out));basis=state['basis_view'];assert D(basis['pool'])==D('132.78')
    assert {p['key_values']['month'] for p in basis['projects'].values()}=={'202701','202702','202703'}
    assert len(basis['projects'])==4


@pytest.mark.parametrize("policy_mode", ["original", "active", "calendar"])
def test_formal_effective_rule_intervals_use_actual_whole_history_not_segment_average(tmp_path, policy_mode):
    import json
    from types import SimpleNamespace
    from openpyxl import load_workbook
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    paths=_write_sources(tmp_path/'materials');policy=paths[-1]
    csv=next(x for x in paths if x.name=='transactions.csv');csv.write_text(csv.read_text('utf8').replace('Office','客户').replace('Net','净收入'),encoding='utf8')
    ledger=next(x for x in paths if x.name=='different.xlsx');wb=load_workbook(ledger);ws=wb.active;ws['A2']='净收入';ws['C2']='客户';ws['B4']='202703';ws.append([100,'202702','S','0008'])
    if policy_mode != "original":
        ws.append([300, "202703", "N", "0007"])
    wb.save(ledger);wb.close()
    base='奖金总额=净销售额×提成率×回款及时率系数';original=base+'×(月平均出货金额/1000)'
    raw=policy.read_text('utf8').replace('项目由办事处与合同编号组成','项目由月份、客户与合同编号组成').replace('本期交易的净收入求和','每个项目的净收入求和').replace(base,original)
    denominator = "自然月数，不按实际有出货的月份数" if policy_mode == "calendar" else "实际有出货的月份数"
    policy.write_text(raw+f'\n月平均出货：该客户本年1月到本月出货金额合计除以{denominator}。',encoding='utf8')
    rule_store=tmp_path/'authorized_versions.json';rule_store.write_text(json.dumps({'versions':[{'id':'fictional-mar','field':'gross-formula','owner':'hold_policy','kind':'adaptive_clause',
        'label':'虚构3月规则','statement':original+'×0.5','value':original+'×0.5','original_quote':original,'original_unit_text':original,'from':'202703','to':'202703','by':'虚构测试财务'}]},ensure_ascii=False),encoding='utf8')
    class HistoryContracts(Contracts):
        def handle_units(self,data):
            result=super().handle_units(data)
            for uid,u in data['units'].items():
                if u['text'].startswith('月平均出货'):
                    self.rules['history']=(uid+':1',uid,u['text']);result['units'][uid]={'disposition':'operative','reason':'实际年累计月份定义','clauses':[{'quote':u['text'],'meaning':'历史项目月均出货','phase':'coefficient_policy','kind':'policy'}]}
            return result
        def reply(self,msg):
            payload=json.loads(msg[-1]['content']);node=payload['current_node']
            if node.startswith('adaptive/coefficient_policy/group/remaining_'):
                m=deepcopy(self.plan['metrics']['collect_factor']);m['rules']=[self.rid('coeff')];return self._fragment({'collect_factor':m})
            result=super().reply(msg)
            if node=='adaptive/hold_policy/group/amounts':
                mid='source_period_average:orders:office:month:revenue'
                args=[ref('sales_net'),param('commission'),ref('collect_factor'),op('div',ref(mid),1000)]
                if self.gross_multiplier:args.append({'num':self.gross_multiplier})
                result['metrics']['gross']['expr']=op('mul',*args);result['formula_bindings'][self.rid('gross')]['symbols']['月平均出货金额']=ref(mid)
            return result
    c=HistoryContracts();c.bad_gross=False;c.plan['population']['keys'].insert(0,'month')
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=rule_store);out=tmp_path/'out'
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01~2027-03',max_steps=600)
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    basis=rv.state_of(cs.load_case(out))['basis_view']
    mid='source_period_average:orders:office:month:revenue'
    expected={('202701','N'):D(1200),('202701','S'):D(800),('202702','S'):D(450),('202703','S'):D(633)}
    extra = D(0)
    if policy_mode != "original":
        # N has no February shipments. The March policy halves that month's incentive.
        average = D(1500) / (3 if policy_mode == "calendar" else 2)
        expected['202703', 'N'] = average
        extra = D(300) * D('0.1') * D('0.8') * average / 1000 * D('0.5') * D('0.8')
    assert D(basis['pool']) == D('132.21') + extra
    assert {(p['key_values']['month'],p['key_values']['office']):D(p['metrics'][mid]) for p in basis['projects'].values()} == expected
    assert basis['full_history_proof']['source_rows']==len(expected)+1 and basis['full_history_proof']['parent_period']=='2027Q1'
    cs.confirm_totals(out,SCHEME,rv.receipt_token(rv.state_of(cs.load_case(out))),'虚构测试财务')
    final=run();assert final.status=='OK',final.error
    detail=json.loads((out/'commission_details.json').read_text('utf8'));s=detail['settlement']
    assert {p['id']:D(p['amount']) for p in s['people'] if p['destination']=='person'}=={'A001':D('79.33')+extra*D('.6'),'B001':D('36.86')+extra*D('.4')}
    assert D(s['pending'])==D('16.02')
    from bonus_agent.commission_segments import replay_branch
    finished=rv.state_of(cs.load_case(out));branches=[(r,*replay_branch(out,r)) for r in finished['segment_records']]
    altered=deepcopy(branches[1][1]);scope=altered['adaptive_basis_contract']['parts']['scope_mapping'];scope['population']['where']=op('and',scope['population']['where'],op('gt',fld('revenue'),0))
    with pytest.raises(ProgramError) as exc:combine_basis([branches[0],(branches[1][0],altered,branches[1][2],branches[1][3])])
    assert exc.value.details['failure_code']=='segment_history_source_conflict'


def test_cross_period_record_output_preserves_each_actual_rule_context(tmp_path):
    import json,csv
    from types import SimpleNamespace
    from openpyxl import load_workbook
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    paths=_write_sources(tmp_path/'materials');policy=paths[-1];record_rule='逐条输出交易明细记录是否计入、计算指标及排除原因。'
    policy.write_text(policy.read_text('utf8').replace('项目由办事处与合同编号组成','项目由月份、办事处与合同编号组成')+'\n'+record_rule,encoding='utf8')
    file=next(x for x in paths if x.name=='transactions.csv')
    with file.open(encoding='utf8',newline='') as s:rows=list(csv.reader(s))
    with file.open('w',encoding='utf8',newline='') as s:
        writer=csv.writer(s);writer.writerows([rows[0]+['Record'],*[r+[f'R{i}'] for i,r in enumerate(rows[1:],1)]])
    ledger=next(x for x in paths if x.name=='different.xlsx');wb=load_workbook(ledger);wb.active['E2']='Record';wb.active['E3']='R3';wb.active['E4']='R4';wb.active['B4']='202702';wb.save(ledger);wb.close()
    old='奖金总额=净销售额×提成率×回款及时率系数';rule_store=tmp_path/'authorized_versions.json'
    rule_store.write_text(json.dumps({'versions':[{'id':'fictional-feb','field':'gross-formula','owner':'hold_policy','kind':'adaptive_clause',
        'label':'虚构2月规则','statement':old+'×0.5','value':old+'×0.5','original_quote':old,'original_unit_text':old,'from':'202702','to':'202702','by':'虚构测试财务'}]},ensure_ascii=False),encoding='utf8')
    class Details(Contracts):
        def handle_units(self,data):
            result=super().handle_units(data)
            for uid,u in data['units'].items():
                if u['text']==record_rule:
                    self.rules['details']=(uid+':1',uid,u['text']);result['units'][uid]={'disposition':'output','reason':'actual record requirement','clauses':[{'quote':u['text'],'meaning':'records','phase':'export','kind':'output'}]}
            return result
        def reply(self,msg):
            p=json.loads(msg[-1]['content']);d=p['input']
            if p['current_node']=='adaptive/export/record_views':
                e=next(x for x in d['datasets']['orders']['queries'] if x['metric']=='sales_net')
                return {'views':[{'id':'records','label':'销售源记录','dataset':'orders','record_keys':['record_id'],'anchor':{'query':e['id'],'mode':'selected'},'columns':[],'rules':[self.rid('details')]}]}
            return super().reply(msg)
    c=Details();c.bad_gross=False;c.plan['population']['keys'].insert(0,'month');c.ds['orders']['fields']['record_id']={'kind':'id','nullable':False}
    for src in c.ds['orders']['sources']:src['columns']['record_id']='E'
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro');scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=rule_store);out=tmp_path/'out'
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01~2027-02',max_steps=600)
    a=run();assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error;state=rv.state_of(cs.load_case(out));assert D(state['basis_view']['pool'])==D('128.78')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构测试财务');a=run();assert a.status=='OK',a.error
    result=json.loads((out/'commission_details.json').read_text('utf8'))['settlement'];proof=result['segment_output_evidence']
    assert len(proof)==2
    included={ev['period']:{r['fields']['record_id'] for r in ev['record_details']['views'][0]['rows'] if r['included']} for ev in proof}
    assert list(included.values())==[{'R1','R2','R3'},{'R4'}]
    assert all(len(ev['record_details']['views'][0]['rows'])==4 for ev in proof)
    wb=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        index=list(wb['区间明细索引'].values);assert len(index)==3
        assert all(len(list(wb[r[2]].values))==5 for r in index[1:])
    finally:wb.close()
