"""Fault injection and source invariants for the real adaptive entry.

These tests are deliberately independent of the failing finance batch. A
synthetic model produces source contracts only. Missing evidence must not
turn into an invented amount, arbitrary citation or new financial approval.
"""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

from bonus_agent.adaptive_binding_evidence import bind_source_evidence,source_binding_demand
from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_core.engine.adaptive import ProgramError


def source_clause(text):
    return {'quote':text,'meaning':text,'level':'source','operation':'binding','kind':'policy'}


def binding_fixture(field='分类',period='当月',source='订单明细'):
    cat=Catalog([])
    for n in (1,2):cat.sheets[f'S{n}']=Sheet(f'S{n}',f'{source}{n}.xlsx','明细',[('月份','合同编号',field,'另一个字段'),(f'20270{n}','C1','A','B')])
    main={'fields':{'m':{'kind':'month','nullable':False},'cid':{'kind':'id','nullable':False},'actual':{'kind':'text','nullable':True},'other':{'kind':'text','nullable':True}},
          'sources':[{'sheet':f'S{n}','header_row':1,'columns':{'m':'A','cid':'B','actual':'C','other':'D'}} for n in (1,2)],'grain':{'kind':'detail','keys':[],'duplicates':'error'}}
    scope={'datasets':{'raw':main},'population':{'dataset':'raw','keys':['m','cid'],'where':True,'rules':[]}}
    text=f'{field}从{period}{source}获取';units={'A':{'file':'rule.md','where':'1','text':text}}
    return cat,scope,units,text


@settings(max_examples=24,deadline=None)
@given(field=st.sampled_from(['业务品类','渠道','归属部门','合同类型','客户等级']),
       period=st.sampled_from(['当月','本月','本期']),source=st.sampled_from(['订单明细','销售明细','交易明细']),
       wrong_partition=st.integers(0,1))
def test_literal_source_binding_is_independent_of_model_context_or_citation(field,period,source,wrong_partition):
    cat,scope,units,text=binding_fixture(field,period,source)
    a={'A':{'disposition':'context','reason':'模型误判为说明','clauses':[]}}
    b={'A':{'disposition':'operative','reason':'模型识别为绑定','clauses':[source_clause(text)]}}
    ca,ra,_=canonicalize_reviewed_rule_proposals(cat,units,a)
    cb,rb,_=canonicalize_reviewed_rule_proposals(cat,units,b)
    assert ca==cb and ra==rb
    draft=deepcopy(scope);proof=bind_source_evidence(cat,draft,draft['datasets'],ra)
    assert proof['A:1']['field']=='actual'
    assert draft['datasets']['raw']['fields']['actual']['rules']==['A:1']
    assert proof['A:1']['month_key']=='m'
    assert bind_source_evidence(cat,draft,draft['datasets'],ra)==proof
    # A rule ID on the right *label* does not prove its real physical column
    # in every partition. Do not let a model hide the missing column.
    bad=deepcopy(scope);d=bad['datasets']['raw'];d['fields']['other']['rules']=['A:1']
    d['sources'][wrong_partition]['columns']['actual']='D'
    with pytest.raises(ProgramError) as e:bind_source_evidence(cat,bad,bad['datasets'],ra)
    assert e.value.owner=='scope_mapping' and e.value.details['failure_code']=='source_binding_evidence'


def test_reference_key_and_nullable_demands_prove_every_actual_subject():
    cat,scope,_,_=binding_fixture()
    texts=['名单、折扣率按合同两键匹配','折扣率空值保留为空，不自动替换成零','分类从当月订单明细获取']
    units={'U':{'file':'rule.md','where':'1','text':'。'.join(texts)+'。'}}
    variants=[{'disposition':'context','reason':'错误背景','clauses':[]},
              {'disposition':'operative','reason':'原文','clauses':[source_clause(x) for x in texts]}]
    c1,r1,_=canonicalize_reviewed_rule_proposals(cat,units,{'U':variants[0]});c2,r2,_=canonicalize_reviewed_rule_proposals(cat,units,{'U':variants[1]})
    assert c1==c2 and r1==r2 and len(r1)==3
    bind_source_evidence(cat,scope,scope['datasets'],r1)
    refs={}
    for n,subject in enumerate(('名单','折扣率'),3):
        cat.sheets[f'S{n}']=Sheet(f'S{n}',subject+'.xlsx','原始',[('月份','合同编号',subject),('202701','C1',None)])
        refs[subject]={'fields':{'p':{'kind':'month','nullable':False},'c':{'kind':'id','nullable':False},'v':{'kind':'text','nullable':False}},
            'sources':[{'sheet':f'S{n}','header_row':1,'columns':{'p':'A','c':'B','v':'C'}}],'grain':{'kind':'unique','keys':['p','c'],'duplicates':'error'}}
    p=bind_source_evidence(cat,scope,refs,r1,complete=True)
    assert set(p['U:1']['tables'])=={'名单','折扣率'}
    assert refs['折扣率']['fields']['v']['nullable'] is True and 'U:2' in refs['折扣率']['fields']['v']['rules']
    # A correct first table cannot discharge the second table's obligation.
    wrong=deepcopy(refs);wrong['折扣率']['grain']['keys']=['c']
    with pytest.raises(ProgramError,match='唯一键'):bind_source_evidence(cat,scope,wrong,r1,complete=True)
    wrong=deepcopy(refs);wrong['折扣率']['sources'][0]['skip']=[{'column':'C','values':[None]}]
    with pytest.raises(ProgramError,match='空白行'):bind_source_evidence(cat,scope,wrong,r1,complete=True)
    # An actual reference detail may contain more than one row per object;
    # matching by the full key must not invent a uniqueness restriction.
    detail=deepcopy(refs);detail['名单']['grain']={'kind':'detail','keys':[],'duplicates':'error'}
    bind_source_evidence(cat,scope,detail,r1,complete=True)
    assert detail['名单']['relationships'][0]['cardinality']=='optional_many'
    assert set(detail['名单']['relationships'][0]['target_fields'])=={'m','cid'}


def test_physical_obligation_does_not_silently_rewrite_accepted_upstream():
    cat,scope,units,text=binding_fixture();_,rules,_=canonicalize_reviewed_rule_proposals(cat,units,{'A':{'disposition':'operative','reason':'原文','clauses':[source_clause(text)]}})
    before=deepcopy(scope)
    with pytest.raises(ProgramError,match='前置数据绑定') as ex:bind_source_evidence(cat,scope,{},rules,complete=True)
    assert ex.value.owner=='scope_mapping' and scope==before


def test_semantic_alias_requires_explicit_reviewed_candidate_and_cannot_hide_a_literal_column():
    cat,scope,units,text=binding_fixture(field='分类');_,rules,_=canonicalize_reviewed_rule_proposals(cat,units,{'A':{'disposition':'operative','reason':'原文','clauses':[source_clause(text)]}})
    for sheet in cat.sheets.values():sheet.rows[0]=('月份','合同编号','Category','另一个字段')
    main=scope['datasets']['raw'];main['fields']['actual']['label']='分类'
    with pytest.raises(ProgramError):bind_source_evidence(cat,scope,scope['datasets'],rules)
    main['fields']['actual']['rules']=['A:1']
    proof=bind_source_evidence(cat,scope,scope['datasets'],rules)
    assert proof['A:1']['method']=='reviewed_semantic_alias' and all(c['heading']=='Category' for c in proof['A:1']['columns'])
    # The original heading becomes available in one partition; a claimed
    # alias no longer proves the complete physical contract.
    cat.sheets['S1'].rows[0]=('月份','合同编号','Category','分类')
    with pytest.raises(ProgramError):bind_source_evidence(cat,scope,scope['datasets'],rules)


@pytest.mark.parametrize('text',['分类从当月订单明细获取，特殊客户按名单替代','分类从当月订单明细获取但不含退货','如果无名单，分类从当月订单明细获取','例如，分类从当月订单明细获取'])
def test_incomplete_origin_grammar_never_swallows_additional_conditions(text):
    assert source_binding_demand(text) is None


def test_rejected_candidate_and_changed_actual_dependency_control_retry():
    from bonus_agent.adaptive_recovery import (runtime_progress,record_contract_failure,blocked_runtime,resolve_runtime,candidate_progress)
    state={'specs':{'scope_mapping':{'datasets':{'main':{'fields':{'region':{'rules':['other']}}}}},'unrelated':{'x':1}},'task_owners':{}}
    diagnostic={'owner':'reference_mapping','kind':'coverage','rules':['U:1'],'details':{'missing':['U:1'],'observed_task':'reference_mapping','candidate_progress':candidate_progress({'datasets':{'r':{'columns':{'k':'A'}}}})}}
    def record(diag):
        progress,deps=runtime_progress(state,diag,['reference_mapping'])
        return record_contract_failure(state,diag,task='reference_mapping',inputs='same',epoch='e',profile='p',round_number=1,kind='runtime_contract',contract=progress,tasks=['reference_mapping'],dependencies=deps)
    first=record(diagnostic);assert first['status']=='OPEN'
    changed=deepcopy(diagnostic);changed['details']['candidate_progress']=candidate_progress({'datasets':{'r':{'columns':{'k':'B'}}}})
    second=record(changed);assert second['status']=='OPEN' and second['attempts'][0]['contract']!=second['attempts'][1]['contract']
    blocked=record(changed);assert blocked['status']=='BLOCKED'
    state['specs']['unrelated']['x']=2
    assert blocked_runtime(state,epoch='e',profile='p',owners=['reference_mapping'])['id']==blocked['id']
    state['specs']['scope_mapping']['datasets']['main']['fields']['region']['rules'].append('U:1')
    assert blocked_runtime(state,epoch='e',profile='p',owners=['reference_mapping']) is None
    assert state['repair_tickets'][blocked['id']]['status']=='OPEN'
    resolve_runtime(state,['reference_mapping'],epoch='e',profile='p',round_number=2,proof={'verified_rule_ids':[]})
    assert state['repair_tickets'][blocked['id']]['status']=='OPEN'
    resolve_runtime(state,['reference_mapping'],epoch='e',profile='p',round_number=2,proof={'verified_rule_ids':['U:1']})
    assert state['repair_tickets'][blocked['id']]['status']=='VERIFIED'


def test_root_escalation_can_only_select_an_actual_dependency_path():
    from bonus_agent.adaptive_recovery import root_diagnostic_packet,validate_root_selection
    state={'specs':{'scope_mapping':{'datasets':{'orders':{'fields':{'actual':{'kind':'text'}}}}},
                    'reference_mapping':{'datasets':{'other':{}}},'irrelevant':{'data':1}},'task_owners':{}}
    d={'owner':'reference_mapping','kind':'binding','dataset':'orders','rules':[],'details':{'local_attempts_exhausted':True}}
    packet=root_diagnostic_packet(state,d)
    assert set(packet['actual_producers'])=={'scope_mapping'}
    r={'status':'ROOT','task':'scope_mapping','path':['datasets','orders','fields','actual','kind'],'actual':'text','reason':'实际字段证据'}
    assert validate_root_selection(packet,r)['tasks']==['scope_mapping']
    assert validate_root_selection(packet,{**r,'actual':'money'}) is None
    assert validate_root_selection(packet,{**r,'task':'irrelevant'}) is None
    assert validate_root_selection(packet,{**r,'path':['missing']}) is None


def test_repair_closure_requires_same_source_span_even_if_ids_change():
    from bonus_agent.adaptive_recovery import repair_coverage_satisfied
    source={'file':'policy.md','where':'3'};text='先按合同匹配。保留真实空值。'
    ticket={'required_rule_ids':['old:1'],'required_source_witnesses':{'old:1':{'quote':text,'unit_text':text,'source':source}}}
    a={'clause':{'quote':'先按合同匹配','source':source}};b={'clause':{'quote':'保留真实空值','source':source}}
    assert not repair_coverage_satisfied(ticket,{'verified_rule_ids':['old:1'],'verified_coverage':{'old:1':a}})
    assert repair_coverage_satisfied(ticket,{'verified_coverage':{'new:7':a,'new:8':b}})
    assert not repair_coverage_satisfied(ticket,{'verified_coverage':{'new:7':a,'new:8':{'clause':{**b['clause'],'source':{**source,'where':'4'}}}}})


@pytest.mark.parametrize('detector',['runtime','independent_review'])
def test_roster_detected_upstream_source_error_recalculates_and_requires_new_approval(tmp_path,monkeypatch,detector):
    """An actual wrong source column is discovered after a synthetic approval.

    The production scheduler must return to the source producer, NOT retry
    the roster or keep the old amount. The fixture's model only supplies a
    corrected mapping in response to the observed real column mismatch.
    """
    from decimal import Decimal as D
    from openpyxl import load_workbook
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from test_adaptive_commission_workflow import Contracts,_write_sources
    paths=_write_sources(tmp_path/'materials');quality=next(p for p in paths if p.name=='quality.xlsx')
    book=load_workbook(quality);sheet=book.active;sheet['C1']='LegacyCollection';sheet['C2']='30%';sheet['C3']='40%';book.save(quality);book.close()
    class WrongColumn(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.repaired=False
        def reply(self,msg):
            p=json.loads(msg[-1]['content']);v=super().reply(msg)
            if p['current_node']=='reference_mapping':
                if 'LegacyCollection' in p.get('specific_counterexample',''):self.repaired=True
                if not self.repaired:v['datasets']['collection']['sources'][0]['columns']['ratio']='C'
            return v
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if detector=='independent_review' and p['current_node']=='settlement_review':
                rid,_,quote=self.rules['ref']
                if not self.repaired:
                    return json.dumps({'status':'REVISE','owner':'reference_mapping','reason':'实际读取 LegacyCollection 而非本批 Collection','repair_advice':{'cause':'实际比例绑定取了历史列而非当前列','change':'保留合同关联键，将回款比例改绑当前Collection原始列','checks':['按原件逐合同回读比例','重新核算受影响奖金并确认资金']},'counterexample':{'rule_id':rid,'quote':quote,'object':{'kind':'contract','task':'reference_mapping','path':['datasets','collection','sources',0,'columns','ratio']},'target':'ratio','actual':'C','expected':'B'}},ensure_ascii=False)
                if tickets:=p['input'].get('repair_tickets'):
                    return json.dumps({'status':'PASS','reason':'实际来源重新核验','repair_resolutions':[{'id':t['id'],'status':'corrected','current':'B','rule_id':rid,'quote':quote,'reason':'当前物理列已纠正为实际 Collection'} for t in tickets]},ensure_ascii=False)
            return super().reviewer(msg)
    original=AdaptiveCompiler.build_roster
    def detect(self,basis,*args,**kwargs):
        # Real executed metric/query and real physical source disprove the
        # current mapping. The injection changes only detection timing.
        binding=self.state['specs']['reference_mapping']['datasets']['collection']['sources'][0]['columns']['ratio']
        if binding=='C':
            raise ProgramError('实读 LegacyCollection，而本批回款比例来自 Collection 列',owner='reference_mapping',kind='binding',dataset='collection',
                 details={'actual_producer':'reference_mapping','actual_column':'C','required_column':'B'})
        return original(self,basis,*args,**kwargs)
    if detector=='runtime':monkeypatch.setattr(AdaptiveCompiler,'build_roster',detect)
    c=WrongColumn();primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    old=rv.state_of(cs.load_case(out));assert D(old['basis_view']['pool'])==D('54.4')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(old),'虚构验收财务')
    second=run();assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    state=rv.state_of(cs.load_case(out));assert c.repaired and D(state['basis_view']['pool'])==D('108.8')
    assert not state.get('approval') and not (out/'result.xlsx').exists()
    assert any(e['node']=='adaptive/repair_restart' and e['result']['noticed_in']=='roster' and e['result']['restart_from']=='basis' for e in state['events'])
    assert any(t.get('status')==('VERIFIED' if detector=='runtime' else 'OPEN') and t.get('owner')=='reference_mapping' for t in state['repair_tickets'].values())
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构验收财务')
    final=run();assert final.status=='OK',final.error
    assert any(t.get('status')=='VERIFIED' and t.get('owner')=='reference_mapping' for t in rv.state_of(cs.load_case(out))['repair_tickets'].values())


def test_export_can_reopen_roster_without_reconfirming_unchanged_basis(tmp_path,monkeypatch):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from test_adaptive_commission_workflow import Contracts,_write_sources
    original=AdaptiveCompiler.build_report;calls=[]
    def detect_once(self,*args,**kwargs):
        calls.append(True)
        if len(calls)==1:raise ProgramError('虚构故障注入：报表发现实际人员合同需重新核验',owner='roster',kind='binding',dataset='staff')
        return original(self,*args,**kwargs)
    monkeypatch.setattr(AdaptiveCompiler,'build_report',detect_once)
    paths=_write_sources(tmp_path/'materials');c=Contracts();c.bad_gross=False;primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250);assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    before=rv.state_of(cs.load_case(out));cs.confirm_totals(out,SCHEME,rv.receipt_token(before),'虚构验收财务')
    approval=rv.state_of(cs.load_case(out))['approval']
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250);assert ar.status=='OK',ar.error
    state=rv.state_of(cs.load_case(out));assert len(calls)==2 and state['approval']==approval
    assert any(e['node']=='adaptive/repair_restart' and e['result']['restart_from']=='roster' for e in state['events'])


@settings(max_examples=24,deadline=None)
@given(primary=st.sampled_from(['订单奖励','合同奖金','项目基数','交易补贴']),
       recipient=st.sampled_from(['人员应得额','员工奖励额','个人提成']),
       reverse=st.booleans(),sep=st.sampled_from(['和','及','与','、']))
def test_shared_rounding_source_does_not_depend_on_model_layer_or_clause_count(primary,recipient,reverse,sep):
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    names=[primary,recipient];names.reverse() if reverse else None
    raw='ROUND 使用十进制四舍五入，恰好半分时向上进位，例如 0.125 元为 0.13 元。只在'+sep.join(names)+'两处舍入，其余步骤保留原值；最终金额显示两位小数。'
    units={'U':{'file':'rule.docx','where':'3','text':raw}}
    bad={'units':{'U':{'disposition':'operative','reason':'错误数据阶段','clauses':[{'quote':raw,'meaning':raw,'kind':'policy','level':'source','operation':'parameter'}]}}}
    bg={'units':{'U':{'disposition':'context','reason':'错误背景','clauses':[]}}}
    a=preflight_rule_candidate(units,bad);b=preflight_rule_candidate(units,bg)
    assert bad==bg and a['digest']==b['digest']
    effects=a['units']['U']['effects'];assert len(effects)==2
    assert effects[0]['detail']['primary_target']==primary and effects[0]['detail']['person_target']==recipient
    assert effects[0]['effect']=='shared_rounding_contract' and effects[1]['effect']=='shared_rounding_display'


def _rounding_program(person=False,*,additional=False,multiply_only=False,display=2):
    from bonus_core.engine.adaptive import CalculationProgram,Inputs,Dataset,Record
    target='应得额' if person else '合同奖金';owner='roster' if person else 'project_policy'
    expr={'op':'mul','args':[{'num':'3.005'},{'num':'1'}]}
    metrics={'base':{'label':'原值','expr':{'op':'round','args':[expr,3]} if additional else expr,'rules':['F'],'owner':owner},
             'sum':{'label':target,'expr':{'ref':'base'} if multiply_only else {'op':'round','args':[{'ref':'base'},2]},'rules':['F'],'owner':owner}}
    p=CalculationProgram(Inputs({'d':Dataset({'id':{'kind':'id','nullable':False}},(Record({'id':'A'},'a'),))}),
        {'population':{'dataset':'d','keys':['id'],'where':True,'rules':['F']}, 'metrics':metrics,
         'funding':{'total':'sum','payable':'sum','alloc':'sum','destinations':{},'labels':{'total':'总额','alloc':'归属'},'summary_digits':display,'rules':['F']}},'2027-01')
    return p,{'F':{'target':'person:sum' if person else 'sum','symbols':{}}}


def test_shared_rounding_is_proved_at_both_actual_calculation_layers():
    from bonus_agent.adaptive_rounding_contract import validate_shared_rounding
    raw='ROUND 使用十进制四舍五入，恰好半分时向上进位，例如 0.125 元为 0.13 元。只在合同奖金和员工应得额两处舍入，其余步骤保留原值'
    for person in (False,True):
        p,bindings=_rounding_program(person);owner='roster' if person else 'project_policy'
        rules={'U:1':{'phase':'roster','source_effect':'shared_rounding_contract','quote':raw},
               'U:2':{'phase':'roster','source_effect':'shared_rounding_display','quote':'最终金额显示两位小数'},
               'F':{'phase':owner,'quote':('应得额' if person else '合同奖金')+'=ROUND(原值,2)','formula':'ROUND(原值,2)'}}
        proof=validate_shared_rounding(p,rules,bindings,person=person,attribution={'when':'none'})
        assert proof['U:1']['extra_rounding_nodes']==0 and proof['U:1']['grain']==('person' if person else 'primary')
        assert proof['U:1']['formula_rule']=='F' and proof['U:1']['digits']==2
        assert p.basis()['totals']['总额'] == __import__('decimal').Decimal('3.01')
        for bad in ({'additional':True},{'multiply_only':True},{'display':3}):
            q,bb=_rounding_program(person,**bad)
            with pytest.raises(ProgramError) as exc:validate_shared_rounding(q,rules,bb,person=person,attribution={'when':'none'})
            assert exc.value.details['failure_code']=='shared_rounding_source'
        if person:
            with pytest.raises(ProgramError,match='中间人员归属'):validate_shared_rounding(p,rules,bindings,person=True,attribution={'when':'after_sum'})


def test_global_schema_and_source_declarations_prove_existing_scope_without_fake_reference_checks():
    from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals,preflight_rule_candidate
    from bonus_agent.adaptive_source_assertions import apply_quality_contracts,source_assertion_receipts
    from bonus_agent.adaptive_sources import compile_inputs
    from bonus_agent.adaptive_rules import coverage
    cat=Catalog([])
    cat.sheets['S1']=Sheet('S1','交易.xlsx','订单',[('订单号','合同额','审批状态'),('A',20,'已审批'),('B',30,'待审批')])
    cat.sheets['S2']=Sheet('S2','交易.xlsx','员工',[('员工编号','计奖系数','预发金额'),('E','0.8',0)])
    cat.sheets['S3']=Sheet('S3','费率.xlsx','品类',[('品类编码','提成率'),('C','0.2')])
    raw={'Q':'唯一键不允许为空或重复；所有关联键必须存在且唯一匹配；必填金额、日期、费率、系数不得为空。合同额和预发金额不得为负，费率与系数在0至1之间。审批状态只允许“已审批”“待审批”。违反上述要求应说明具体表、行和字段，先补正材料，不应默认为0或继续给出完整发放结论。',
         'C':'数据包含2笔订单、1名员工和1个品类。以下口径是本批唯一计算规则。',
         'M':'交易.xlsx 包含订单和员工两张表。所有表的第1行为表头，第2行起为数据；金额单位均为人民币元。',
         'A':'验收重点包括逐单舍入、重名人员按编号区分和无订单人员保留。'}
    units={k:{'text':v,'file':'规则.docx','where':k} for k,v in raw.items()}
    draft={k:{'disposition':'context','reason':'任意模型分段','clauses':[]} for k in raw}
    checked={'units':draft};preflight_rule_candidate(units,checked)
    _,rules,_=canonicalize_reviewed_rule_proposals(cat,units,checked['units'])
    assert {'input_quality_contract','declared_source_counts','current_rule_scope','workbook_manifest','global_layout','acceptance_checklist'}<=set(x.get('source_effect') for x in rules.values())
    def field(kind,**kwargs):return {'kind':kind,'nullable':False,**kwargs}
    def d(s,fields,key):return {'label':s,'rules':['Q:1'],'fields':fields,'sources':[{'sheet':s,'header_row':1,'columns':dict(zip(fields,'ABC')),'start_row':2}], 'grain':{'kind':'unique','keys':[key],'duplicates':'error'}}
    ds={'transactions':d('S1',{'key':field('id'),'cash':field('money',unit='raw'),'state':field('text')},'key'),
        'staff':d('S2',{'id':field('id'),'weight':field('ratio',unit='raw'),'advance':field('money',unit='raw')},'id'),
        'rates':d('S3',{'key':field('id'),'rate':field('ratio',unit='raw')},'key')}
    from bonus_agent.adaptive_compiler import _validate_global_bindings
    inventory={'sheets':{k:{'kind':'data'} for k in cat.sheets}}
    layout=_validate_global_bindings(cat,inventory,rules,ds,owner='reference_mapping',complete=True)
    quality=apply_quality_contracts(cat,ds,rules,owner='scope_mapping',complete=True)
    assert ds['rates']['fields']['rate']['maximum']==ds['staff']['fields']['weight']['maximum']==1
    assert ds['transactions']['fields']['state']['allowed']==['已审批','待审批']
    assert ds['transactions']['fields']['cash']['minimum']==0
    inputs=compile_inputs(cat,ds,{}, {},period='2027-01')
    evidence=source_assertion_receipts(cat,inventory,rules,ds,inputs,layout,quality)
    proof=coverage(rules,{'scope_mapping':{'datasets':ds},'reference_mapping':{'datasets':{},'checks':[]}},phases=['reference_mapping'],program_evidence=evidence)
    assert set(proof)==set(rules) and all(r.get('execution_evidence') for r in proof.values())
    before=deepcopy(ds);apply_quality_contracts(cat,ds,rules,owner='reference_mapping',complete=True);assert before==ds
    # A bogus rate on the OTHER table must fail even though the coefficient
    # table is in range and the model had supplied no max on the rate field.
    cat.sheets['S3'].rows[1]=('C','1.2')
    with pytest.raises(ProgramError):compile_inputs(cat,ds,{}, {},period='2027-01')
    cat.sheets['S3'].rows[1]=('C','0.2')
    cat.sheets['S1'].rows.append(('C',40,'已审批'))
    inputs=compile_inputs(cat,ds,{}, {},period='2027-01')
    with pytest.raises(ProgramError) as ex:source_assertion_receipts(cat,inventory,rules,ds,inputs,layout,quality)
    assert ex.value.details['actual_material_conflict'] and ex.value.details['actual']==3 and ex.value.details['expected']==2


@settings(max_examples=15,deadline=None)
@given(a=st.integers(1,80),b=st.integers(1,80),first=st.sampled_from(['订单','交易','工单','合同']),second=st.sampled_from(['员工','人员','客户','产品']))
def test_declared_input_counts_are_read_from_actual_source_not_fixed_fixture(a,b,first,second):
    from bonus_agent.adaptive_source_assertions import assertion_spans
    effect=assertion_spans(f'数据包含{a}笔{first}和{b}名{second}。')[0]
    assert effect[2]=='declared_source_counts' and effect[3]==[{'subject':first,'count':a},{'subject':second,'count':b}]
    assert not assertion_spans(f'数据包含{a}笔{first}和{b}名{second}，超出部分扣除奖励。')


def test_parameter_locator_repairs_preserve_source_numbers_and_never_override_literal_formula():
    from bonus_agent.adaptive_compiler import _canonical_parameter_sources
    from bonus_agent.adaptive_sources import read_parameters
    from bonus_agent.adaptive_rules import parse_literal_formula,_same_literal_tree
    cat=Catalog([])
    cat.blocks['A']={'file':'实际规则.docx','where':'5','text':'基数=MAX(净额,0)。若净额为负则基数为0。'}
    cat.blocks['B']={'file':'实际规则.docx','where':'6','text':'奖金=ROUND(基数*费率,2)。奖金先四舍五入到分。'}
    rules={'A:1':{'unit':'A','quote':cat.blocks['A']['text']},'B:1':{'unit':'B','quote':cat.blocks['B']['text']}}
    p={'zero':{'source':{'file':'实际规则.docx','where':'5','quote':'若净额为负则基数为0'},'value':0,'kind':'number','unit':'raw','rules':['A:1']},
       'digits':{'source':{'value':2},'kind':'number','unit':'raw','rules':['B:1']}}
    repairs=_canonical_parameter_sources(p,rules,catalog=cat);assert len(repairs)==2
    values,_=read_parameters(cat,p);assert values=={'zero':0,'digits':2}
    assert p['zero']['source']=={'block':'A','quote':'若净额为负则基数为0','value':0}
    assert p['digits']['source']['block']=='B' and 'value' not in p['zero']
    assert not _canonical_parameter_sources(p,rules,catalog=cat)
    bad=deepcopy(p);bad['digits']['source']['value']=3
    _canonical_parameter_sources(bad,rules,catalog=cat)
    with pytest.raises(ProgramError):read_parameters(cat,bad)
    different={'x':{'source':{'file':'错误文件.docx','where':'5','quote':'若净额为负则基数为0'},'value':0,'kind':'number','unit':'raw','rules':['A:1']}}
    assert not _canonical_parameter_sources(different,rules,catalog=cat)
    with pytest.raises(ProgramError):read_parameters(cat,different)
    expected=parse_literal_formula('ROUND(基数,2)',{'基数':{'ref':'base'},'2':{'param':'digits'}})
    assert expected['args'][1]=={'num':'2'}
    actual={'op':'round','args':[{'ref':'base'},{'param':'digits'}]}
    assert _same_literal_tree(actual,expected,{'digits':2})
    assert not _same_literal_tree(actual,expected,{'digits':3})


def test_local_parameter_and_schedule_scopes_apply_to_roles_and_independent_person_program():
    from bonus_agent.adaptive_compiler import namespace_local_parameter_collisions
    base={'parameters':{'p':{'source':{'block':'A','quote':'值=1','value':1}}},'schedules':{'s':{'layout':{'table':'T1'}}}}
    roster={'parameters':{'p':{'source':{'block':'B','quote':'值=2','value':2}}},'schedules':{},
        'roles':{'r':{'rate':{'param':'p'},'recipients':{'default_share':{'param':'p'}}}},'formula_bindings':{'x':{'symbols':{'p':{'param':'p'}}}}}
    original=deepcopy(base);r=namespace_local_parameter_collisions(roster,base);assert len(r)==1 and base==original
    rid=next(iter(roster['parameters']));assert rid!='p' and roster['roles']['r']['rate']=={'param':rid}
    assert roster['roles']['r']['recipients']['default_share']=={'param':rid} and roster['formula_bindings']['x']['symbols']['p']=={'param':rid}
    person={'parameters':{'p':{'source':{'block':'C','quote':'值=3','value':3}}},'schedules':{'s':{'layout':{'table':'T2'}}},
        'program':{'metrics':{'m':{'expr':{'op':'add','args':[{'param':'p'},{'tier':{'schedule':'s','base':{'param':'p'}}}]}}},'checks':[{'expr':{'param':'p'}}]},
        'formula_bindings':{'y':{'target':'person:m','symbols':{'x':{'param':'p'}}}}}
    occupied={k:{**base[k],**roster[k]} for k in ('parameters','schedules')};p=namespace_local_parameter_collisions(person,occupied)
    assert len(p)==2 and base==original
    pid=next(iter(person['parameters']));sid=next(iter(person['schedules']));assert pid not in ('p',rid) and sid!='s'
    assert person['program']['metrics']['m']['expr']['args']==[{'param':pid},{'tier':{'schedule':sid,'base':{'param':pid}}}]
    assert person['program']['checks'][0]['expr']=={'param':pid} and person['formula_bindings']['y']['symbols']['x']=={'param':pid}
    assert person['parameters'][pid]['source']['value']==3 and not namespace_local_parameter_collisions(person,occupied)


def test_direct_attribution_follows_original_unique_identity_across_clause_splits():
    from bonus_agent.adaptive_compiler import source_direct_attribution,proven_direct_roster
    cat=Catalog([]);cat.sheets['S1']=Sheet('S1','原始.xlsx','明细',[('合同号','员工编号','别的人员'),('X','001','999')])
    text='先在合同层计算奖金，再按员工编号汇总到人员层核算。每个合同只归属于一名员工，不设合同奖金池，不进行人员之间的权重分配。'
    units={'U':{'text':text,'file':'规则.docx','where':'8'}}
    rules={rid:{'unit':'U','quote':q,'phase':phase,'operation':op} for rid,q,phase,op in (
        ('U:1','再按员工编号汇总到人员层核算','roster','calculation'),('U:2','每个合同只归属于一名员工','roster','assignment'),
        ('U:3','不设合同奖金池','hold_policy','funding'),('U:4','不进行人员之间的权重分配','roster','assignment'))}
    data={'fields':{'contract':{'kind':'id','nullable':False},'recipient':{'kind':'id','nullable':False},'other':{'kind':'id','nullable':False}},
          'sources':[{'sheet':'S1','header_row':1,'columns':{'contract':'A','recipient':'B','other':'C'}}],
          'grain':{'kind':'unique','keys':['contract'],'duplicates':'error'}}
    saved={'parts':{'scope_mapping':{'datasets':{'ledger':data},'population':{'dataset':'ledger','keys':['contract']}}}}
    proof=source_direct_attribution(cat,saved,rules,units);assert proof and proof['identity_field']=='recipient' and proof['physical_columns'][0]['column']=='B'
    plan=proven_direct_roster(proof,{'funding':{'summary_digits':2}});r=next(iter(plan['roles'].values()))
    assert r['rate']==1 and r['recipients']['match']=={'contract':{'key':'contract'}} and r['recipients']['pairs']==[{'name':'recipient','id':'recipient'}]
    assert plan['person_program_required'] and not plan['parameters'] and plan['rounding']['when']=='none'
    changed=deepcopy(rules);changed['U:5']={'unit':'U','phase':'roster','operation':'assignment','quote':'特例改为另一位员工'}
    assert source_direct_attribution(cat,saved,changed,units) is None
    data['grain']['kind']='detail';assert source_direct_attribution(cat,saved,rules,units) is None


def test_invalid_parameter_block_can_recover_only_from_actual_literal_use():
    from bonus_agent.adaptive_compiler import literal_parameter_citations,_canonical_parameter_sources
    from bonus_agent.adaptive_sources import read_parameters
    cat=Catalog([]);cat.blocks['A']={'file':'rule.docx','where':'5','text':'应付=ROUND(基数,2)。'};cat.blocks['B']={'file':'rule.docx','where':'6','text':'只在两处舍入。'}
    rules={'A:1':{'unit':'A','quote':'应付=ROUND(基数,2)','formula':'ROUND(基数,2)'},'B:1':{'unit':'B','quote':'只在两处舍入'}}
    f={'parameters':{'digits':{'source':{'block':'existing_parameters','quote':'digits','value':2},'kind':'number','unit':'raw','rules':['B:1']}},
       'metrics':{'out':{'expr':{'op':'round','args':[{'ref':'base'},{'param':'digits'}]}}},'formula_bindings':{'A:1':{'target':'out','symbols':{'基数':{'ref':'base'}}}}}
    assert not _canonical_parameter_sources(f['parameters'],rules,catalog=cat)
    invalid=deepcopy(f);invalid['parameters']['digits']['source']['value']=3
    assert literal_parameter_citations(invalid,rules)=={}
    assert not _canonical_parameter_sources(invalid['parameters'],rules,catalog=cat,literal_citations=literal_parameter_citations(invalid,rules))
    with pytest.raises(ProgramError):read_parameters(cat,invalid['parameters'])
    proof=literal_parameter_citations(f,rules);assert proof=={'digits':['A:1']}
    assert _canonical_parameter_sources(f['parameters'],rules,catalog=cat,literal_citations=proof)
    assert f['parameters']['digits']['source']['block']=='A' and 'A:1' in f['parameters']['digits']['rules']
    assert read_parameters(cat,f['parameters'])[0]['digits']==2


@pytest.mark.parametrize('phase',['hold_policy','roster'])
def test_single_explicit_offset_funds_actual_difference_without_new_payment_formula(phase):
    from bonus_agent.adaptive_funding import materialize_literal_single_offset
    metrics={'due':{'label':'原始应得','expr':100,'rules':[],'owner':phase},'advance':{'label':'预发','expr':130,'rules':[],'owner':phase},'paid':{'label':'实发','expr':{'op':'max','args':[{'op':'sub','args':[{'ref':'due'},{'ref':'advance'}]},0]},'rules':['F'],'owner':phase}}
    f={'total':'due','payable':'paid','alloc':'paid','destinations':{},'labels':{'total':'应得','alloc':'实发'},'summary_digits':2,'rules':['F']}
    p={'metrics':metrics,'funding':f};rules={'F':{'quote':'实发=MAX(应得-预发,0)','formula':'MAX(应得-预发,0)'}}
    bind={'F':{'target':'person:paid' if phase=='roster' else 'paid','symbols':{'应得':{'ref':'due'},'预发':{'ref':'advance'}}}}
    old=deepcopy(p);proof=materialize_literal_single_offset(p,bind,rules,phase=phase);assert proof
    mid=proof['amount_metric'];assert p['funding']['destinations']=={mid:'预发实际抵扣'}
    assert p['metrics'][mid]['expr']=={'op':'sub','args':[{'ref':'due'},{'ref':'paid'}]}
    assert p['metrics']['paid']==old['metrics']['paid'] and not materialize_literal_single_offset(p,bind,rules,phase=phase)
    bad=deepcopy(old);rules['F']['formula']='MAX(应得+预发,0)';assert not materialize_literal_single_offset(bad,bind,rules,phase=phase)


def test_independent_person_review_must_trace_wrong_input_not_assume_every_factor_is_one():
    from decimal import Decimal as D
    from bonus_agent.adaptive_review import verified_counterexample,ReviewEvidenceError
    clauses={'A':{'quote':'按实际员工归属汇总','source':{'file':'r.md','where':'1'},'phase':'roster'},
             'F':{'quote':'应得=ROUND(归属*个人系数,2)','formula':'ROUND(归属*个人系数,2)','source':{'file':'r.md','where':'2'},'phase':'roster'},
             'C':{'quote':'个人系数从员工表读取','source':{'file':'r.md','where':'3'},'phase':'roster'}}
    s={'people':[{'id':'P2','destination':'person','attributed':D('180'),'entitled':D('126'),'amount':D('126'),'metrics':{'sum':D(180),'factor':D('0.7'),'due':D(126)}}],
       'person_plan':{'attributed_metric':'sum','program':{'funding':{'total':'due','payable':'due','alloc':'due'},'metrics':{'sum':{'rules':['A']},'factor':{'rules':['C']},'due':{'rules':['F']}}}},
       'person_basis':{'metric_fields':{'sum':'归属','factor':'系数','due':'应得'}},'rule_coverage':{k:{'clause':v} for k,v in clauses.items()}}
    st={'adaptive_roster_contract':{'formula_bindings':{'F':{'target':'person:due','symbols':{'归属':{'ref':'sum'},'个人系数':{'ref':'factor'}}}}}}
    data={'coverage':{k:{'clause':v} for k,v in clauses.items()},'personal_metric_directory':{'p1':'factor'}}
    review={'counterexample':{'rule_id':'A','quote':clauses['A']['quote'],'object':'P2','target':'entitled','actual':'126','expected':'180'}}
    with pytest.raises(ReviewEvidenceError,match='本人实际输入'):verified_counterexample(data,review,settlement=s,state=st,person=True)
    review['counterexample'].update(rule_id='C',quote=clauses['C']['quote'],target='p1',actual='0.7',expected='0.8')
    proof=verified_counterexample(data,review,settlement=s,state=st,person=True)
    assert proof['locator']['metric']=='factor'  # a concrete wrong input can still return to its actual producer


def test_duplicate_original_schema_and_actual_lookup_have_shared_executable_receipts():
    from bonus_agent.adaptive_compiler import preflight_rule_candidate,canonicalize_reviewed_rule_proposals
    from bonus_agent.adaptive_source_assertions import source_assertion_receipts,validate_reference_lookup_usage
    from bonus_agent.adaptive_sources import compile_inputs
    from bonus_core.engine.adaptive import CalculationProgram
    cat=Catalog([]);cat.sheets['S1']=Sheet('S1','data.xlsx','合同',[('合同号','类别编码','原金额'),('A','X',100)])
    cat.sheets['S2']=Sheet('S2','data.xlsx','费率',[('类别编码','费率'),('X','0.25')])
    raw={'M':{'text':'| 表名 | 字段 | 唯一键 |\n| --- | --- | --- |\n| 合同 | 合同号、类别编码、原金额 | 合同号 |\n| 费率 | 类别编码、费率 | 类别编码 |'},
         'N':{'text':'费率 | 类别编码、费率 | 类别编码','table_header':['表名','字段','唯一键'],'table':'T1','row':2},
         'L':{'text':'根据合同的类别编码查找费率。合同奖金=原金额*费率。'}}
    units={k:{'file':'rule.docx','where':k,**x} for k,x in raw.items()}
    selected={'units':{k:{'disposition':'context','reason':'模型背景','clauses':[]} for k in raw}}
    selected['units']['L']={'disposition':'operative','reason':'原文公式','clauses':[{'quote':'合同奖金=原金额*费率。','meaning':'原文','kind':'formula','level':'primary','operation':'calculation'}]}
    preflight_rule_candidate(units,selected);_,rules,_=canonicalize_reviewed_rule_proposals(cat,units,selected['units'])
    def d(s,fields,key):return {'label':s,'rules':[],'fields':{k:{'kind':v,'nullable':False} for k,v in fields.items()},'sources':[{'sheet':s,'header_row':1,'columns':dict(zip(fields,'ABC'))}],'grain':{'kind':'unique','keys':[key],'duplicates':'error'}}
    ds={'main':d('S1',{'id':'id','category':'id','cash':'money'},'id'),'rates':d('S2',{'code':'id','rate':'ratio'},'code')};pop={'dataset':'main','keys':['id'],'where':True,'rules':[]}
    inputs=compile_inputs(cat,ds,{}, {},period='2027-01');proof=source_assertion_receipts(cat,{},rules,ds,inputs,{}, {},population=pop)
    schema=[r for r in proof.values() if r['execution_evidence']['kind']=='physical_schema_manifest'];assert len(schema)==2 and schema[0]['components'] and schema[1]['components']
    lookup_id=next(k for k,r in proof.items() if r['execution_evidence']['kind']=='reference_lookup');formula_id=next(k for k,r in rules.items() if r.get('formula'))
    def metric(expr,rs=()):return {'label':'指标','expr':expr,'rules':list(rs),'type':'number'}
    def source(field):return {'query':{'dataset':'$project','aggregate':'unique','match':{},'value':{'field':field},'empty':'error','nulls':'error','duplicates':'error'}}
    q={'query':{'dataset':'rates','aggregate':'unique','match':{'code':{'ref':'kind'}},'value':{'field':'rate'},'empty':'error','nulls':'error','duplicates':'error'}}
    p={'population':pop,'metrics':{'kind':{**metric(source('category')),'type':'text'},'cash':metric(source('cash')),'rate':metric(q),'award':metric({'op':'mul','args':[{'ref':'cash'},{'ref':'rate'}]},[formula_id])},
       'funding':{'total':'award','payable':'award','alloc':'award','destinations':{},'labels':{'total':'总额','alloc':'可分配'},'summary_digits':2,'rules':[formula_id]}}
    binding={formula_id:{'target':'award','symbols':{'原金额':{'ref':'cash'},'费率':{'ref':'rate'}}}}
    prog=CalculationProgram(inputs,p,'2027-01');validate_reference_lookup_usage(prog,rules,binding,proof)
    assert proof[lookup_id]['execution_evidence']['formula_usage_pending'] is False and proof[lookup_id]['execution_evidence']['verified_formula_use'][0]['actual_metric']=='rate'
    bad=deepcopy(p);bad['metrics']['kind']['expr']=source('id');wrong=CalculationProgram(inputs,bad,'2027-01')
    with pytest.raises(ProgramError,match='物理键'):validate_reference_lookup_usage(wrong,rules,binding,deepcopy(proof))


def test_independent_source_audit_repairs_a_real_omission_without_dropping_other_actual_quotes():
    from bonus_agent.adaptive_rules import reconcile_independent_source_candidate,validate_independent_obligations
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    unit={'file':'rule.md','where':'1','text':'每笔合同汇总实际付款金额。负数参与求和。没有付款时净额为0。'};units={'U':unit}
    def clause(q):return {'quote':q,'kind':'policy','meaning':q,'level':'primary','operation':'calculation'}
    def proposal(q):return {'units':{'U':{'disposition':'operative','reason':'真实原文','clauses':[clause(q)]}}}
    audit=proposal(unit['text']);candidate=proposal('每笔合同汇总实际付款金额。')
    preflight_rule_candidate(units,audit)
    with pytest.raises(ProgramError):validate_independent_obligations(units,candidate,audit)
    result,changes=reconcile_independent_source_candidate(units,candidate,audit,preflight_rule_candidate)
    assert changes and result['units']['U']['clauses'][0]['quote']==unit['text']
    assert not reconcile_independent_source_candidate(units,result,audit,preflight_rule_candidate)
    # Unknown actual separate content must never be erased just to satisfy
    # a different reviewer's choice of segmentation.
    other=proposal('负数参与求和。没有付款时净额为0。')
    other_audit=proposal('每笔合同汇总实际付款金额。负数参与求和。')
    assert reconcile_independent_source_candidate(units,other,other_audit,preflight_rule_candidate) is None
