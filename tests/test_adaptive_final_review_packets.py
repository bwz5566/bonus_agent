from copy import deepcopy
from collections import Counter
import json
from types import SimpleNamespace
import pytest
from hypothesis import given,settings,strategies as st

from bonus_agent.adaptive_final_review_packets import final_review_facets,verify_final_partition,combined_final_review_evidence
from bonus_agent.adaptive_audit import VERSION,deep_receipt
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


@settings(max_examples=12,deadline=None)
@given(n=st.integers(1,18),target=st.integers(250,1400))
def test_supplemental_roster_projection_never_loses_full_role_and_missing_share_context(n,target):
    from bonus_agent.adaptive_compiler import recipient_pair_projection_review_bundle
    keys=[f'actual{i}' for i in range(n)];basis={'projects':{k:{} for k in keys}}
    rules={'assign':{'clause':{'quote':'按项目匹配完整角色名单','phase':'roster','source':{'file':'D1','where':'第2行'}}},
           'blank':{'clause':{'quote':'人员比例为空时按100%','phase':'roster','source':{'file':'D1','where':'第3行'}}}}
    roles={'a':{'label':'设计','recipients':{'kind':'columns','dataset':'new','pairs':[{'name':'name','share':'ratio'}],
                          'missing_share':'single','default_share':1,'missing':'pending','rules':['assign','blank']},
                'sources':[{'sheet':'S1','header_row':1,'names':[{'column':3}],'share':{'column':4}}]},
           'b':{'label':'支持','recipients':{'kind':'columns','dataset':'original','pairs':[{'name':'person','share':'share'}],
                          'missing_share':'single','default_share':1,'missing':'pending','rules':['assign','blank']},
                'sources':[{'sheet':'S1','header_row':1,'names':[{'column':5}],'share':{'column':6}}]}}
    contributions=[{'project':k,'role_id':rid,'destination':'person','share':'0.4' if k==keys[0] and rid=='a' else '1'} for k in keys for rid in roles]
    contributions.append({'project':keys[0],'role_id':'a','destination':'pending','share':'0.6'})
    settlement={'native_role_proof':{'recipient_sources':roles},'source_pair_projection_proof':{'new':{'actual_role_pairs':[{'role':'a','rules':['blank'],'explicit_nonempty_share_cells':1}],
                    'matched_exactly_once':n,'actual_source_rows':n,'actual_key_columns':{'id':'A'},'physical_file':'名单.xlsx','physical_sheet':'Sheet1'}},
                'rows':contributions, 'checks':{'projects':n,'role_rows':2*n+1}}
    bundle=recipient_pair_projection_review_bundle(basis,settlement,rules)
    complete=bundle['complete_context'];assert set(complete['actual_complete_roles'])=={'a','b'}
    assert all(v['actual_projects_with_role']==n for v in complete['actual_complete_roles'].values())
    actual_a=complete['actual_complete_roles']['a'];grain=actual_a['actual_contribution_grain_proof']
    assert actual_a['actual_unique_input_source_proof']['matched_source_row_once_for_projects']==n
    assert grain['actual_contribution_record_count']==n+1 and grain['projects_with_named_and_pending_contributions']==1 and grain['projects_with_multiple_named_recipients']==0
    assert grain['project_groups_with_displayed_shares_exactly_one']==n
    assert complete['actual_recipient_rule_sources']['blank']['clause']['quote']=='人员比例为空时按100%'
    data={'coverage':rules,'source_files':{'D1':'实际制度.md'},'actual_recipient_source_pair_projections':bundle,
          'native_role_source_proof':{'recipient_sources':roles},'business_scope':{'organization':'测试部门'}}
    facets=final_review_facets(data,target_tokens=target);assert verify_final_partition(data,facets)==fingerprint(data)
    views=[f for f in facets if any(p[0]=='actual_recipient_source_pair_projections' for p in f['owned_paths'])]
    def context_of(f):return f['input'].get('complete_recipient_projection_context',f['input'].get('actual_recipient_source_pair_projections',{}).get('complete_context'))
    assert views and all(f['input']['final_review_facet']['scope']=='recipient_attribution' and context_of(f)==complete for f in views)
    linked=[f for f in facets if any(p[0]=='native_role_source_proof' or p[0]=='coverage' and len(p)>1 and p[1] in rules for p in f['owned_paths'])]
    assert linked and all(context_of(f)==complete for f in linked)
    # A rule-owned facet needs the mandatory read-only relation even though
    # its primary ownership is a single original rule, not the roster bundle.
    broken=next(f for f in linked if 'complete_recipient_projection_context' in f['input'])
    broken['input']['complete_recipient_projection_context']['actual_complete_roles'].pop('b')
    broken['input_digest']=fingerprint(broken['input'])
    with pytest.raises(ProgramError,match='完整角色来源'):verify_final_partition(data,facets)


def test_settlement_source_directory_includes_every_presented_upstream_and_roster_rule():
    from bonus_agent.adaptive_compiler import compact_settlement_review_sources
    def record(name,phase):return {'clause':{'quote':'实际原文','phase':phase,'source':{'file':name,'where':name+'/第3行'}},'components':[]}
    basis={'rule_coverage':{'b1':record('实际材料范围.md','reference_mapping'),'b2':record('实际制度.pptx','hold_policy'),
                            'b3':record('真实姓名说明.md','project_policy'),'b4':record('不属于本节点的计算.md','coefficient_policy')}}
    settlement={'rule_coverage':{'s1':record('实际制度.pptx','roster'),'s2':record('本期名单.xlsx','roster')}}
    packet=compact_settlement_review_sources(basis,settlement,{'b3':{'quote':'实际原文'}})
    assert set(packet['source_files'].values())=={'实际材料范围.md','实际制度.pptx','真实姓名说明.md','本期名单.xlsx'}
    for field,records in (('coverage',settlement['rule_coverage']),('rule_coverage',{k:v for k,v in basis['rule_coverage'].items() if k!='b4'})):
        for rid,row in packet[field].items():
            row=row.get('clause',row);actual=row['source'];original=records[rid]['clause']['source']
            assert packet['source_files'][actual['file']]==original['file'] and actual['where']=='第3行'
    assert packet['coverage']['s1']['clause']['source']['file']==packet['rule_coverage']['b2']['source']['file']
    for facet in final_review_facets(packet,target_tokens=500):
        for field in ('rule_coverage','coverage'):
            for row in facet['input'].get(field,{}).values():
                source=row.get('clause',row)['source'];assert (facet['input'].get('source_files',{})|facet['input'].get('facet_source_files',{}))[source['file']]==packet['source_files'][source['file']]


def test_settlement_keeps_exact_current_department_routes_and_real_same_page_upstream_note():
    from bonus_agent.adaptive_compiler import compact_settlement_review_sources
    from bonus_agent.adaptive_review import source_rule,verified_counterexample,ReviewEvidenceError
    def record(phase,file,page,quote):return {'clause':{'phase':phase,'source':{'file':file,'where':f'第{page}页'},'quote':quote},'components':[]}
    selector=[{'ref':'department'},{'ref':'class'}]
    note='本部门特殊类别按新标准执行'
    entry={'file':'policy.pptx','page':4,'table':'T2','actual_title':'部门C提成｜'+note,'header':['金额','新费率','旧费率']}
    routes=[{'metric':'fee','schedule':s,'tables':['T2'],'values':['C',cat],'selectors':selector} for s,cat in [('old','旧'),('new','新')]]
    index={'kind':'policy_source_index','entries':[entry],'actual_dispatch':routes,'usage_pending':False}
    def project(value,cat,sched):return {'metrics':{'fee':value},'key_values':{'id':str(value)},'traces':{'fee':[{'kind':'schedule_selection','selectors':selector,'values':['C',cat],'schedule':sched}]}}
    basis={'rule_coverage':{'I':{**record('reference_mapping','guide.md',1,'政策定位第4页'), 'execution_evidence':index},
                    'NOTE':record('project_policy','policy.pptx',4,note),
                    'OTHER_DEPT':record('project_policy','other.pptx',4,note),
                    'OTHER_PAGE':record('project_policy','policy.pptx',5,note)},
           'projects':{'a':project(10,'新','new')},'source_assertion_proofs':{'I':index}}
    settlement={'rule_coverage':{}}
    before=deepcopy(basis);packet=compact_settlement_review_sources(basis,settlement,{})
    proof=packet['rule_coverage']['I']['actual_source_evidence'];assert basis==before
    assert [r['current_execution']['observed_projects'] for r in proof['actual_dispatch']]==[0,1]
    assert [n['id'] for n in proof['entries'][0]['related_original_rules']]==['NOTE']
    assert 'NOTE' not in packet['rule_coverage']  # not a second full project prompt
    assert source_rule(packet,'NOTE',note)['phase']=='project_policy'
    for fake in ('I','OTHER_DEPT','OTHER_PAGE'):
        with pytest.raises(ReviewEvidenceError):source_rule(packet,fake,note)
    # New source pop actually uses the old column. Retain genuine evidence
    # so an upstream discrepancy can be routed instead of being dismissed.
    basis['projects']['b']=project(5,'旧','old')
    packet=compact_settlement_review_sources(basis,settlement,{})
    evidence=packet['rule_coverage']['I']['actual_source_evidence']
    assert evidence['actual_dispatch'][0]['current_execution']['observed_projects']==1
    rev={'counterexample':{'rule_id':'NOTE','quote':note,'object':'b','target':'fee','actual':5,'expected':10}}
    actual=verified_counterexample(packet,rev,basis=basis,settlement=settlement,person=False)
    assert actual['locator']['key']=='b' and actual['rule_phase']=='project_policy'
    # Evidence for missing trace is expressly unknown, not a dormant route.
    del basis['projects']['b']['traces']
    packet=compact_settlement_review_sources(basis,settlement,{})
    observation=packet['rule_coverage']['I']['actual_source_evidence']['actual_dispatch'][0]['current_execution']
    assert not observation['all_project_traces_available'] and observation['observed_projects'] is None
    fraudulent=deepcopy(packet)
    fraudulent['rule_coverage']['I']['actual_source_evidence']['entries'][0]['related_original_rules'][0]['source']['where']='第5页'
    with pytest.raises(ReviewEvidenceError):source_rule(fraudulent,'NOTE',note)


def test_split_final_source_directory_keeps_exact_local_file_aliases():
    directory={f'D{i}':f'{i}真实制度和材料来源'*18+'.md' for i in range(80)}
    data={'source_files':directory,'rule_coverage':{'R1':{'quote':'实际原文','phase':'reference_mapping','source':{'file':'D77','where':'第3行'}}}}
    facets=final_review_facets(data,target_tokens=600)
    selected=next(f for f in facets if f['input'].get('rule_coverage'))
    assert selected['input']['facet_source_files']=={'D77':directory['D77']}
    selected['input']['facet_source_files']['D77']='错误文件.md'
    selected['input_digest']=fingerprint(selected['input'])
    with pytest.raises(ProgramError,match='文件名映射'):
        verify_final_partition(data,facets)


@settings(max_examples=15,deadline=None)
@given(n=st.integers(2,45),size=st.integers(20,350),target=st.integers(300,1600))
def test_final_partition_preserves_all_original_paths_and_requires_each_deep_receipt(n,size,target):
    data={'funding':{'total':'g','payable':'p','alloc':'p','destinations':{}},'totals':{'g':42},
          'rule_coverage':{f'R{i}':{'phase':'hold_policy' if i%2 else 'reference_mapping','quote':str(i)+'实际原文'*size} for i in range(n)},
          'actual_source_assertions':{f'R{i}':{'actual':list(range(i+1))} for i in range(n)},
          'project_examples':[{'key':str(i),'metric_values':{'m1':i}} for i in range(n)],'example_metric_ids':['m1'],
          'funding_expressions':{'m1':{'expr':{'ref':'p'},'rules':['R0']}},'additional_evidence':{'nested':{'terms':['a'*size]*n}}}
    facets=final_review_facets(data,target_tokens=target)
    assert verify_final_partition(data,facets)==fingerprint(data)
    children=[{'id':f['id'],'input_digest':f['input_digest'],'status':'PASS','semantic_review':{'semantic_review_policy':VERSION,'thinking':True,'decision':'PASS','response_digest':fingerprint(f['id']),'simulated':True}} for f in facets]
    proof=combined_final_review_evidence(data,facets,children,owner='basis_review')
    assert proof['simulated'] and proof['full_input_digest']==fingerprint(data) and deep_receipt({'status':'PASS','semantic_review':proof})
    with pytest.raises(ProgramError):combined_final_review_evidence(data,facets,children[:-1],owner='basis_review')
    damaged=deepcopy(children);damaged[0]['input_digest']='unrelated'
    with pytest.raises(ProgramError):combined_final_review_evidence(data,facets,damaged,owner='basis_review')
    broken=deepcopy(facets);broken[0]['input']['final_review_facet']['primary_digest']='forged'
    with pytest.raises(ProgramError):verify_final_partition(data,broken)


@pytest.mark.parametrize('reject_last',[False,True,'retry_once'])
def test_formal_adaptive_final_audit_does_not_approve_an_incomplete_partition(tmp_path,monkeypatch,reject_last):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    original=AdaptiveCompiler.basis_review;observed=[];rejected=set()
    def large(self,basis):
        data,prompt=original(self,basis);data['fixture_additional_evidence']=[{'index':i,'actual':'独立核验用例'*130} for i in range(32)]
        return data,prompt
    monkeypatch.setattr(AdaptiveCompiler,'basis_review',large)
    fixture=Contracts()
    def reviewer(messages):
        p=json.loads(messages[-1]['content']);node=p['current_node']
        if node.startswith('basis_review/facet/'):
            item=p['input']['final_review_facet'];observed.append(item['id'])
            if item['scope']=='other_actual_evidence' and (reject_last is True or reject_last=='retry_once' and not rejected):
                rejected.add(item['id']);return json.dumps({'status':'PASS','reason':''})
            return json.dumps({'status':'PASS','reason':'实际测试片段及原文证据已核对'},ensure_ascii=False)
        return fixture.reviewer(messages)
    llm=FakeLLM(fixture.primary,name='fixture-flash');llm.checker_llm=FakeLLM(reviewer,name='fixture-pro')
    out=tmp_path/'case';result=run_agent(llm,_write_sources(tmp_path/'materials'),out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    state=rv.state_of(cs.load_case(out))
    assert len(set(observed))>1
    if reject_last is True:
        assert result.status!='AWAITING_TOTAL_CONFIRMATION' and state.get('receipts',{}).get('basis_review',{}).get('status')!='PASS'
    else:
        assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
        receipt=state['receipts']['basis_review'];proof=receipt['semantic_review']
        assert deep_receipt(receipt) and proof['simulated'] and proof['mode']=='bounded_final_review_exact_partition'
        assert len(proof['facets'])==len(set(observed))
        if reject_last=='retry_once':
            assert rejected and all(n==1+(key in rejected) for key,n in Counter(observed).items())
@given(st.integers(min_value=4,max_value=70))
@settings(deadline=None,max_examples=25)
def test_financial_feedback_facets_keep_each_real_request_with_required_sources(n):
    from bonus_agent.adaptive_final_review_packets import owned_review_rows
    data={'totals':{'amount':100},'financial_revision':{
        'requests':[{'id':'first','description':'核查修改的订单金额'}, {'id':'second','description':'核查人员身份'}],
        'required_evidence_ids':{'first':[['S0'],[f'S{n-1}']],'second':[['S1']]},
        'source_evidence':{f'S{i}':{'file':f'资料{i}.xlsx','text':'真实原件核验'*180} for i in range(n)},
        'actual_project_indicators':[{'key':str(i),'amount':i} for i in range(n)]},
        'repair_tickets':[{'id':'r1','actual_current':10},{'id':'r2','actual_current':20}]}
    facets=final_review_facets(data,target_tokens=1200);verify_final_partition(data,facets)
    actual_ids=[];ticket_ids=[]
    for f in facets:
        p=f['input'];meta=p['final_review_facet'];ids=meta['feedback_request_ids'];tickets=meta['repair_ticket_ids']
        actual_ids+=ids;ticket_ids+=tickets
        if ids:
            assert len(ids)==1 and [r['id'] for r in p['financial_revision']['requests']]==ids
            required=p['financial_revision']['required_evidence_ids'][ids[0]]
            evidence=p['financial_feedback_context']['source_evidence']
            assert all(any(s in evidence for s in g) for g in required)
            assert all(v==data['financial_revision']['source_evidence'][k] for k,v in evidence.items())
            assert owned_review_rows(f,{'feedback_findings':[{'id':ids[0]}]},'feedback_findings')==[{'id':ids[0]}]
            with pytest.raises(ProgramError):owned_review_rows(f,{'feedback_findings':[{'id':'invented'}]},'feedback_findings')
        else:
            assert owned_review_rows(f,{'feedback_findings':[{'id':'invented'}]},'feedback_findings')==[]
    assert sorted(actual_ids)==['first','second'] and sorted(ticket_ids)==['r1','r2']


def test_formal_feedback_only_retries_own_invalid_response_and_ignores_unowned_findings(tmp_path,monkeypatch):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    req={'id':'actual_request','kind':'discrepancy','description':'核查真实业务金额','project_keys':[]}
    def scoped(out,revision,node,state,data,**kw):return {'revision':'test','requests':[req]} if node=='basis_review' else {}
    def context(cat,local,node,basis,settlement,overrides):
        sources={f'X{i}':{'file':'fixture.md','where':str(i),'text':('实际原件'+str(i))*350} for i in range(35)}
        cat.blocks.update(sources)
        return {**local,'source_evidence':sources,'required_evidence_ids':{'actual_request':[['X0'],['X34']]}}
    monkeypatch.setattr(rv,'feedback_context',scoped);monkeypatch.setattr(rv,'review_context',context)
    fixture=Contracts();counts=Counter();owner_calls=0
    def reviewer(messages):
        nonlocal owner_calls
        p=json.loads(messages[-1]['content']);node=p['current_node']
        if node.startswith('basis_review/facet/'):
            meta=p['input']['final_review_facet'];counts[meta['id']]+=1
            raw={'status':'PASS','reason':'实际测试原文及金融结果已核对'}
            if meta['feedback_request_ids']:
                owner_calls+=1
                raw['feedback_findings']=[{'id':'invented' if owner_calls==1 else 'actual_request','identified':'核查实际订单业务金额','checked':'读取测试原件两组证据','disposition':'verified','conclusion':'依据当前实际订单规则核算正确','evidence':['X0','X34']}]
            else:
                assert '本片没有真实反馈请求' in messages[0]['content']
                raw['feedback_findings']=[{'id':'not_owned'}]
            return json.dumps(raw,ensure_ascii=False)
        return fixture.reviewer(messages)
    llm=FakeLLM(fixture.primary,name='fixture-flash');llm.checker_llm=FakeLLM(reviewer,name='fixture-pro')
    out=tmp_path/'case';result=run_agent(llm,_write_sources(tmp_path/'materials'),out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=rv.state_of(cs.load_case(out));assert [r['id'] for r in state['revision_findings']['basis_review']]==['actual_request']
    assert owner_calls==2 and list(counts.values()).count(2)==1 and max(counts.values())==2
