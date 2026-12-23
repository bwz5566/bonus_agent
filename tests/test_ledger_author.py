from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from bonus_agent import commission_grid_review as review
from bonus_agent.commission_sources import Sheet
from bonus_agent.ledger_author import audit_packet


def test_final_review_resizes_only_cut_off_evidence_and_binds_every_receipt():
    from bonus_agent.adaptive_final_review_packets import review_sections
    from bonus_agent.adaptive_audit import VERSION, deep_receipt
    from bonus_agent.llm import LLMError
    from bonus_agent.recovery import fingerprint
    state = {'events': []}
    calls = []
    def ask(task, data, prompt, owner):
        calls.append((task, data))
        if data['section'] == 'rates' and len(data['evidence']) > 1:
            exc = LLMError('finish_reason=length')
            exc.protocol_details = {'finish_reason': 'length'}
            raise exc
        response = {'status':'PASS','reason':'已对照本段原始来源和规则'}
        state['events'].append({'node':task+'/独立复核','status':'PASS','result':response,
            'request':{'thinking':True,'reasoning_effort':'high','model':'pro','response_id':str(len(calls)),
                       'semantic_review_policy':VERSION}})
        return response
    sections = {'scope': ('project_policy','检查期间',{'period':'202601'},{'s':1}),
                'rates': ('coefficient_policy','检查系数',{'units':'%'},{'a':1,'b':2})}
    def run():
        return review_sections(state, 'basis_review', sections, ask, lambda *a: None, 'pro')
    answer, evidence = run()
    assert deep_receipt(dict(status=answer['status'],semantic_review=evidence))
    assert [set(x['evidence']) for _,x in calls]==[{'s'},{'a','b'},{'a'},{'b'}]
    assert len(evidence['facets'])==3
    assert evidence['facet_digest']==fingerprint(evidence['facets'])
    from copy import deepcopy
    edited=deepcopy(evidence)
    edited['facets'].pop()
    assert not deep_receipt(dict(status='PASS',semantic_review=edited))
    assert run()[1]==evidence and len(calls)==4
    sections['rates'][3]['a']=9
    assert run()[1]!=evidence and len([t for t,x in calls if x['section']=='scope'])==1
    assert all(x['context']=={'units':'%'} for _,x in calls if x['section']=='rates')


def test_final_review_stops_on_objection_and_does_not_catch_timeout():
    from bonus_agent.adaptive_final_review_packets import review_sections
    from bonus_agent.llm import LLMError
    calls=[]
    def ask(task, data, prompt, owner):
        calls.append(task)
        return {'status':'REVISE','reason':'比率列引用错误','owner':owner}
    sections={key:('roster','复核',{}, {'a':1,'b':2}) for key in ('a','b')}
    def run(send):
        return review_sections({'events':[]}, 'settlement_review', sections, send, lambda *a:None, 'pro')
    response, proof=run(ask)
    assert response['status']=='REVISE' and proof is None and len(calls)==1
    def timeout(*a):
        calls.append('timeout')
        raise LLMError('ScopedRequestDeadline')
    with pytest.raises(LLMError):
        run(timeout)
    assert calls.count('timeout')==1
from bonus_agent.node_author import _thinking_reason
from bonus_core.engine.agent_formula import FormulaError, commission_money_program, contribution_program


def formulas():
    return dict(total='tier*region_factor*customer_factor*gross_factor',
                hold='total*(1-stock_factor)+total*(1-overdue_factor)',
                debt='total-hold if frozen else 0',payable='total-hold-debt')


@pytest.mark.parametrize("invalid", [
    "alloc", "alloc*role_rate", "alloc*role_rate*share + 1", "share.__class__",
    "sum([share])", "alloc ** 2", "1 / 0", "True", "(lambda: 0)()",
    "alloc*role_rate*share # comment", "a"*321, "[1]*2", "alloc*role_rate*share if frozen else 0",
])
def test_no_unrestricted_python_or_partial_math(invalid):
    with pytest.raises(FormulaError):
        contribution_program({"raw":invalid})


def test_negative_frozen_alternative_algebra_and_unseen_branch():
    expr = formulas()
    expr["hold"] = "total * (1-stock_factor + (1-overdue_factor))"
    run = commission_money_program(expr, 'additive')
    values = dict(tier=D('-100'),region_factor=D(1),customer_factor=D(1),gross_factor=D(1),
                  stock_factor=D('0.8'),overdue_factor=D('0.7'))
    assert run(**values,frozen=True)==dict(total=-100,hold=-50,debt=-50,payable=0)
    assert run(**values,frozen=False)['payable']==-50
    with pytest.raises(FormulaError,match='debt'):
        commission_money_program(dict(expr,debt='0'),'additive')
    with pytest.raises(FormulaError,match='hold'):
        commission_money_program(expr,'multiplicative')
    calc=contribution_program(dict(raw='role_rate * alloc * share'))
    assert calc(alloc=D('4.51'),role_rate=D('0.15'),share=D('0.2'))['raw']==D('0.1353')


def test_anchored_comment_cannot_move_between_sources_or_omit_current_period():
    sheet=Sheet('S2','rates.xlsx','Rates',[('期间','毛利率'),(202701,0.1),(202702,0.2)])
    cat=SimpleNamespace(sheet=lambda spec:sheet)
    index={'periods':['202702'],'source':{'gross':{'header_row':1,'columns':{'month':'A','margin':'B'}}}}
    packet={'u':dict(file='rates.xlsx',where='Rates!B2（批注）'),
            'v':dict(file='rates.xlsx',where='Rates!B3（批注）'),
            'x':dict(file='other.xlsx',where='Rates!B2（批注）'),
            'y':dict(file='rates.xlsx',where='Rates!B1（批注）')}
    evidence=review.comment_context(cat,index,packet)
    assert set(evidence)=={'u','v'} and evidence['u']['month_cell']=='A2'
    assert not evidence['u']['row_in_period'] and evidence['v']['row_in_period']


def checked_project():
    p=dict(key='k',month='202701',total=D(3),hold=D(0),debt=D(0),payable=D(3),alloc=D(3))
    sums={k:p[k] for k in ('total','hold','debt','alloc')}
    totals={'合计':D(3),'正常核算分配提成奖':D(3),'呆滞+逾期系数暂扣奖金':D(0),'客户欠款暂扣奖金':D(0)}
    basis=dict(projects={'k':p},checks=dict(projects=1,project_cross_checks=1,tier_boundary_checks=2),
               pool=D(3),sums=sums,totals=totals,monthly_totals={'202701':totals},
               objects={'k':dict(raw=D(3),amount=D(3))})
    person=dict(name='A',destination='person',raw=D(3),amount=D(3))
    settlement=dict(rows=[dict(person,project='k')],people=[person],checks=dict(role_rows=1,people=1),
                    allocated=D(3),pending=D(0),residual=D(0))
    data=dict(evidence={},rules={},role_rate_evidence={},rounding={},complete_project_samples=[p])
    return basis,settlement,data


def test_inconsistent_person_cannot_be_sent_for_approval():
    from bonus_agent.ledger_author import verify_ledger
    from bonus_agent.commission_sources import ChainError
    basis,settlement,_=checked_project()
    assert verify_ledger(basis,settlement)['people']==1
    settlement['people'][0]['amount']=D('2.99')
    with pytest.raises(ChainError,match='汇总舍入'):
        verify_ledger(basis,settlement)
    basis['checks']['project_cross_checks']=0
    with pytest.raises(ChainError,match='独立复算'):
        verify_ledger(basis)


def test_local_repair_keeps_unapproved_draft_and_rechecks_after_change():
    calls=[]
    proposals=[{},dict(python={'raw':'alloc*role_rate*share'})]
    state=dict(identity='demo',business_scope={},receipts={},events=[])
    def ask(model,task,data,prompt,**kwargs):
        assert kwargs['think'] and model.name=='author'
        assert data['python_fields'].keys()=={'raw'}
        calls.append(kwargs['feedback'])
        return proposals.pop(0)
    events=[]
    compiler=review.GridCompiler(None,'202702',state,({}, {}, [], {}, {}),ask,
        SimpleNamespace(name='author'),SimpleNamespace(name='checker'),lambda *a:events.append(a),
        lambda *a:pytest.fail(),agent_led=True)
    packet=({'sources':{'b':{'text':'按名单比例分配'}},'roster':{},'tables':{},'allowed_variants':{}},'test')
    first=compiler.build('roster',packet,lambda v:v)
    assert events[-1][:2]==('roster',True) and events[-1][2]['status']=='VALIDATED'
    assert not state['receipts']
    assert first==compiler.build('roster',packet,lambda v:v)
    assert events[-1][:2]==('roster',True) and events[-1][2]['status']=='VALIDATED'
    assert len(calls)==2 and 'python' in calls[1]['problem']
    assert not state['receipts'] and state['grid_decisions']['roster']['status']=='VALIDATED'
    replies=[]
    def reject(*args,**kw):
        replies.append(kw)
        return dict(status='REVISE',owner='roster',reason='核对比例')
    compiler.ask=reject
    state.update(adaptive_basis_contract={'parts':{}},adaptive_roster_contract={'choices':first})
    basis,settled,data=checked_project()
    assert compiler.review('settlement_review',data,'audit',basis,settled)=='roster'
    assert replies[0]['review'] and replies[0]['think']
    assert not state['grid_decisions'] and state['grid_feedback']['roster']['previous']==first


def test_audit_sees_actual_bound_stage_only():
    packets={key:dict(sources={key:key}) for key in ('project_policy','coefficient_policy','hold_policy','roster')}
    data,_=audit_packet({},'',packets,people=False)
    assert set(data['original_blocks'])==set(packets)-{'roster'}
    assert _thinking_reason('adaptive','monthly_grid/hold_policy',dict(input=data),[])=='ledger_formula'
    assert _thinking_reason('off','monthly_grid/hold_policy',dict(input=data),[]) is None
    data,_=audit_packet({},'',packets,people=True)
    assert set(data['original_blocks'])=={'roster'}


def test_first_drafts_satisfy_real_graph_without_bypassing_financial_review():
    from bonus_agent.commission_chain import ADAPTIVE_MODE,workflow_manifest
    graph={node['id']:set(node['needs']) for node in workflow_manifest(ADAPTIVE_MODE)['nodes']}
    state=dict(identity='demo',business_scope={},receipts={},events=[])
    done={'inventory','scope_mapping','reference_mapping'}
    def event(task,ok,result):
        if task in graph:
            assert ok and graph[task]<=done
            done.add(task)
    def ask(model,task,data,prompt,**kw):
        return {'python':formulas() if 'hold' in task else {'raw':'alloc*role_rate*share'}}
    def engine():
        return review.GridCompiler(None,'202702',state,({}, {}, [], {}, {}),ask,
            SimpleNamespace(name='author'),SimpleNamespace(name='checker'),event,
            lambda *a:pytest.fail(),agent_led=True)
    for _ in range(2):
        compiler=engine()
        for owner in ('project_policy','coefficient_policy','hold_policy'):
            compiler.build(owner,({},owner),lambda v:v)
        assert graph['basis']<=done and 'basis_review' not in done
        assert not state['receipts'] and 'approval' not in state
        done.update({'basis','basis_review','confirm_basis'})
        compiler.build('roster',({},'roster'),lambda v:v)
        assert graph['settlement']<=done and 'settlement_review' not in done
        assert not state['receipts']
        done.intersection_update({'inventory','scope_mapping','reference_mapping'})


def roster_case(answer='沿用名单分列'):
    from bonus_agent.adaptive_questions import attach_question_authority
    cat=SimpleNamespace(blocks={'s':{'file':'a','where':'原文','text':'按角色计算'}})
    q=dict(id='decision-A',decision_key='A1',scope_fingerprint='local',
           related='roster',decision_owner='roster',decision_type='policy',
           text='是否转移份额？',options=['合并角色','沿用名单分列'],
           evidence=[{'ok':True,'quote':'按角色计算'}],answer=answer,
           answered_by='财务',answered_at='2027-01-10')
    state=dict(identity='source',question_scope='local',questions=[q],business_scope={},specs={},
               receipts={},events=[])
    attach_question_authority(cat,[q],'local')
    return cat,state


def test_scoped_roster_decision_reopens_only_its_author_and_reviewer(monkeypatch):
    from bonus_agent import commission_grid as grid
    cat,state=roster_case()
    base,answers=grid.split_roster_answers(cat,state)
    assert set(base.blocks)=={'s'} and set(cat.blocks)=={'s','Rans_decision-A'}
    assert answers['decision-A']['statement']=='沿用名单分列'
    assert grid.split_roster_answers(cat)[1]==answers
    assert review.source_coverage(base)[0]=={'s':['roster']}
    seen=[]
    def ask(model,task,data,prompt,**kwargs):
        seen.append(task)
        if task=='monthly_grid/roster':
            return {'python':{'raw':'alloc*share*role_rate'},
                    'answer_effects':{k:'as_listed' for k in data.get('confirmed_roster_answers',{})}}
        assert task.startswith('settlement_review/facet/role_rules_') and data['context']['confirmed_answers']==answers
        return dict(status='REVISE',owner='roster',reason='测试实际复核仍可否决')
    def engine(c):
        return review.GridCompiler(c,'202701',state,({}, {}, [], {}, {}),ask,
            SimpleNamespace(name='author'),SimpleNamespace(name='checker'),lambda *a:None,
            lambda *a:pytest.fail(),agent_led=True)
    monkeypatch.setattr(review,'people_packet',lambda *a:(dict(roster={},tables={},allowed_variants={}), 'packet'))
    monkeypatch.setattr(grid,'roster_policy',lambda *a:{'roles':{},'evidence':{}})
    basis,settlement,data=checked_project()
    basis['projects']['k']['route']='R'
    monkeypatch.setattr(grid,'compute_people',lambda *a:settlement)
    state['adaptive_basis_contract']={'parts':{}}
    q=state['questions'].pop()
    old=engine(base)
    old.build_roster(basis,())
    state['questions'].append(q)
    new=engine(cat)
    assert new.prefix==old.prefix
    _,_,settled=new.build_roster(basis,())
    assert state['adaptive_roster_contract']['confirmed_roster_answers']==answers
    assert new.review('settlement_review',data,'audit',basis,settled)=='roster'
    assert seen[:2]==['monthly_grid/roster','monthly_grid/roster'] and len(seen)==3
    assert seen[-1].startswith('settlement_review/facet/role_rules_')
    assert 'settlement_review' not in state['receipts']


@pytest.mark.parametrize('change',[
    {'answer':'合并角色'},{'answer':'沿用名单分列；补充说明：但基数调整'},
    {'answer':'沿用名单分列；补充说明：份额转给甲'},
    {'answer':'沿用名单分列；补充说明：奖金封顶'},
    {'decision_owner':'hold_policy'},{'decision_type':'binding'},{'answered_by':''},
    {'scope_fingerprint':'another'},{'decision_key':''},{'evidence':[]},
])
def test_unclear_or_changed_answer_cannot_preserve_grid_scope(change):
    from bonus_agent import commission_grid as grid
    cat,state=roster_case(change.get('answer','沿用名单分列'))
    state['questions'][0].update(change)
    with pytest.raises(grid.Unsupported):
        grid.split_roster_answers(cat,state)


def test_replay_requires_fresh_roster_answers_and_actual_effects(monkeypatch):
    from bonus_agent import commission_grid as grid
    cat,state=roster_case()
    _,answers=grid.split_roster_answers(cat,state)
    for proposal in ({},{'answer_effects':{'wrong':'as_listed'}},
                     {'answer_effects':{'decision-A':'transfer'}}):
        with pytest.raises(grid.Unsupported):
            grid.require_roster_effects(proposal,answers)
    monkeypatch.setattr(review,'replay_basis',lambda *a:(None,{}))
    with pytest.raises(grid.Unsupported,match='人员答复已变更'):
        review.replay_settlement(cat,{},dict(choices={}), '202701')
    cat.blocks['Rans_decision-A']['text']='已更改'
    with pytest.raises(grid.Unsupported):
        grid.split_roster_answers(cat)
