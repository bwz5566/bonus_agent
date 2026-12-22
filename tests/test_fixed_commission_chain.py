from decimal import Decimal as D
from fractions import Fraction

import pytest

from bonus_agent.commission_calculation import _steps,_parse_shares,validated_maps
from bonus_agent.commission_chain import unresolved_questions,archived_candidate,_settlement_review_job,prior_approved_basis,basis_contract_digest
from bonus_agent.commission_sources import Sheet,ChainError
from bonus_core.engine.commission import tier_amount,tier_check,bracket,coefficient,project_money,close_money,settle_project


def test_progressive_exact_boundaries_and_negative_against_independent_identity():
    bands=[(D(0),D('.011'),True),(D('1500'),D('.013'),False),(D('4200'),D('.019'),False)]
    for value in map(D,['-30','0','1499.99','1500','1500.01','4199.99','4200','4200.01','8100']):
        assert Fraction(tier_amount(value,bands,'progressive','signed'))==tier_check(value,bands,'progressive','signed')
    assert tier_amount(D('-30'),bands,'progressive','signed')==D('-.33')


def test_coefficient_interval_explicit_inclusion_and_missing_not_zero():
    raw=[('<30% (含)',D('.7'),{}),('30-60% (含)',D('.9'),{}),('60%+',D('1.1'),{})]
    steps,_=_steps(raw,percent=True,includes=[True,False,False],where='synthetic')
    assert bracket(D('.3'),steps)[1]==D('.7')
    assert bracket(D('.30001'),steps)[1]==D('.9')
    assert coefficient(None,D(1),steps,D(1))==(None,D(1))
    assert coefficient(D(0),D(1),steps,D(1))==(D(0),D('.7'))
    with pytest.raises(ChainError,match='含上界'):_steps(raw,percent=True,includes=[True,True,False],where='synthetic')


def test_two_deduction_factors_and_signed_freeze_are_independent():
    args=(D('100'),D(1),D(1),D(1),D('.8'),D('.9'))
    a=project_money(*args,False,'additive',2)
    assert a['hold']==D('30') and a['alloc']==D('70')
    b=project_money(*args,True,'additive',2)
    assert b['hold']==D('30') and b['debt']==D('70') and b['alloc']==0
    c=project_money(D('-100'),*args[1:],False,'additive',2)
    assert c['hold']==D('-30') and c['alloc']==D('-70')
    for x in (a,b,c):close_money(x)


def test_roster_explicit_text_overrides_name_and_blank_share_uses_one_name():
    policy={'default_share':'1','share_unit':'ratio'};spec={'text_precedence':True}
    assert _parse_shares('甲80%，乙20%',['旧姓名'],policy,spec,'example')==[('甲',D('.8')),('乙',D('.2'))]
    assert _parse_shares(None,['现有姓名',''],policy,spec,'example')==[('现有姓名',D(1))]
    assert _parse_shares(None,['',''],policy,spec,'example')==[]
    with pytest.raises(ChainError,match='多名人员'):_parse_shares(None,['甲','乙'],policy,spec,'example')
    rows=settle_project(D('-100'),[('r','甲',D('.4'),'person','source'),('r','r未分配',D('.6'),'pending','source')],{'r':D(1)})
    assert [r['raw'] for r in rows]==[D('-40'),D('-60')]


def test_known_question_with_no_missing_evidence_does_not_stop_verified_candidate():
    a={'questions':[{'text':'重复确认','missing':'无（已确认）'},{'text':'确实缺少','missing':'尚缺两人分成比例'}]}
    assert [q['text'] for q in unresolved_questions(a)]==['确实缺少']
    events=[{'node':'a/解析','status':'PASS','result':{'x':1}}, {'node':'a/独立复核','status':'PASS','result':{'status':'PASS'}},
            {'node':'a/解析','status':'PASS','result':{'x':2}}]
    assert archived_candidate(events,'a')==({'x':2},None)


def test_independent_real_question_is_preserved_across_model_envelope_shapes():
    from bonus_agent.commission_chain import canonical_business_question,validate_review_protocol
    from bonus_core.engine.adaptive import ProgramError
    raw='R7:1规定按实际员工身份统计，名单中两条同名记录没有唯一编号；请确认两人是否为同一人员。'
    data={'rules':{'R7:1':{'unit':'R7','quote':'按实际员工身份统计'}}}
    # The strict adaptive question contract now also requires the actual
    # impact; a lone question string cannot establish a financial ambiguity.
    with pytest.raises(ProgramError,match='实际缺项或影响'):
        validate_review_protocol('adaptive/roster/example',{}, {'status':'questions','questions':[raw]},data,owner='roster')
    review={'status':'questions','questions':[{'text':raw,'impact':'影响两笔归属金额是否汇总为同一人员'}]}
    validate_review_protocol('adaptive/roster/example',{},review,data,owner='roster')
    question=review['questions'][0]
    assert question['text']==raw and question['missing'].startswith('请确认')
    assert '两条同名记录' in question['identified']
    assert question['source']==[{'id':'R7','quote':'按实际员工身份统计'}]
    q=canonical_business_question({'question':'空份额按哪一种规则？','identified':'同一名单空份额','missing':'实际分配口径',
        'impact':'影响两人共100元的实际资金去向','options':['不分配','均分'],'example':'两人共100元'})
    assert q['text']=='空份额按哪一种规则？' and q['example']=='两人共100元' and q['options']==['不分配','均分']
    with pytest.raises(ProgramError,match='业务疑义没有具体') as exc:
        validate_review_protocol('adaptive/roster/example',{}, {'status':'questions','questions':['无法判断']},data,owner='roster')
    assert exc.value.details['review_protocol']


def test_optional_coordinate_shape_normalizes_before_real_column_validation():
    class C:
        table=Sheet('S','s.xlsx','sheet',[('编号','判断'),('x','剔除')])
        def sheet(self,spec):return self.table
    candidate={'sales':{'sheet':'S','columns':{'id':'A'},'exclude':'B'}}
    assert validated_maps(C(),candidate,{'sales':('id',)})['sales']['columns']=={'id':'A','exclude':'B'}
    candidate={'sales':{'sheet':'S','columns':{'id':'A','exclude':'A'},'exclude':'B'}}
    with pytest.raises(ChainError,match='矛盾'):validated_maps(C(),candidate,{'sales':('id',)})


def test_review_keeps_all_split_recipients_in_each_sampled_project():
    class C:blocks={}
    policies={'role_unit':'percent','share_unit':'ratio','person_rounding':'after_sum','person_round_digits':2,'default_share':'1','roles':{},'evidence':{}}
    basis={'projects':{k:{'route':'route-x','old':False,'alloc':D('-50'),'frozen':False} for k in ('p1','p2')}}
    rows=[]
    for key in basis['projects']:
        rows.extend([dict(project=key,role='客户经理',name='甲',share=D('.8'),role_rate=D(1),destination='person',raw=D('-40'),source='sheet!1'),
                     dict(project=key,role='客户经理',name='乙',share=D('.2'),role_rate=D(1),destination='person',raw=D('-10'),source='sheet!1')])
    data,_=_settlement_review_job(C(),policies,basis,dict(rows=rows,checks={},allocated=D('-100'),pending=D(0),residual=D(0),parameter_evidence=[]))
    assert data['complete_project_samples']
    for sample in data['complete_project_samples']:
        assert sample['complete_for_this_project'] and len(sample['role_rows'])==2
        assert sample['role_raw_sum']==sample['project_amount']==D('-50')


def test_same_case_approval_requires_original_human_record_and_review():
    approval={'status':'PASS','digest':'amount-digest','by':'finance','at':'time','identity':'old'}
    state={'files':{'file':'sha'},'period':'202610','specs':{},'basis_digest':'amount-digest','identity':'old','approval':approval,
           'receipts':{'basis_review':{'status':'PASS','inputs':'input-digest'}}}
    assert prior_approved_basis(state,{'total_confirmations':[]}) is None
    assert prior_approved_basis(state,{'total_confirmations':[dict(approval,by='other')]}) is None
    proof=prior_approved_basis(state,{'total_confirmations':[approval]})
    assert proof['contract']==basis_contract_digest(state) and proof['approval']==approval
    assert prior_approved_basis(dict(state,basis_digest='changed'),{'total_confirmations':[approval]}) is None


def test_approved_evidence_survives_program_changes_but_not_business_changes():
    from bonus_agent.commission_revision import receipt_token
    from bonus_agent.recovery import fingerprint
    state = dict(files={"file": "sha"}, period="202610", specs={}, basis_digest="same total",
                 identity="original", confirmation_version=2, basis_revision="v1",
                 receipts={"basis_review": {"status":"PASS","inputs":"input-digest"}})
    signed = dict(status="PASS", digest=state["basis_digest"], by="finance", at="time", identity="original",
                  scheme="试制奖", round=3, basis_revision="v1", contract=basis_contract_digest(state),
                  token=receipt_token(state))
    state["approval"] = signed
    assert prior_approved_basis(state, {"total_confirmations":[signed]})
    assert not prior_approved_basis(state, {"total_confirmations":[dict(signed, identity="other")]})
    # The last technical revalidation can itself be based on a prior one.
    state["approval"] = dict(signed, identity="latest", revalidated_from="intermediate", revalidated_at="later")
    state["identity"] = "latest"
    assert prior_approved_basis(state, {"total_confirmations":[signed]})
    for change in ({"scheme":"另一个奖"}, {"round":2}, {"contract":"different"},
                   {"basis_revision":"v2"}, {"segment_approvals":{"month":"wrong"}},
                   {"parent_authority":{"human":"other"}}, {"status":"REVOKED"}):
        assert not prior_approved_basis(state, {"total_confirmations":[dict(signed, **change)]}), change
    assert not prior_approved_basis(state, {"total_confirmations":[signed,dict(signed, by="other")]})
    state["approval"]["original_record_digest"] = fingerprint(signed)
    assert prior_approved_basis(state, {"total_confirmations":[signed]})
    assert not prior_approved_basis(state, {"total_confirmations":[dict(signed, identity="changed")]})


def test_adaptive_feedback_is_never_inherited_by_unrelated_child_or_valid_review():
    import json
    from bonus_agent.commission_chain import scoped_node_feedback
    old=json.dumps({'owner':'scope_mapping','rules':['U4'],'metric':'unrelated','identified':'旧反例'})
    state={'feedback':{'scope_mapping':old}}
    ownership='adaptive/rule_ownership/example'
    assert scoped_node_feedback(state,ownership,'scope_mapping',{'missing_rules':{'U8:1':{}}},adaptive=True)==''
    assert scoped_node_feedback(state,'adaptive/rules/other','scope_mapping',{'units':{'U8':{}}},adaptive=True)==''
    assert scoped_node_feedback(state,'adaptive/rules/matching','scope_mapping',{'units':{'U4':{}}},adaptive=True)==old
    assert scoped_node_feedback(state,'scope_mapping','scope_mapping',{},adaptive=True)==old
    assert scoped_node_feedback(state,'legacy_child','scope_mapping',{},adaptive=False)==old
    state['feedback'][ownership]='当前具体失败'
    assert scoped_node_feedback(state,ownership,'scope_mapping',{},adaptive=True)=='当前具体失败'


def test_business_question_preserves_visible_choice_label_not_internal_value():
    from bonus_agent.commission_chain import canonical_business_question,validate_review_protocol
    q={'text':'是否按实际A口径或B口径？','identified':'当前实际制度有两个相邻口径','missing':'需确认实际采用的口径',
       'impact':'会改变某项目提成系数','decision_type':'policy',
       'options':[{'label':'按已确认的A口径','value':'internal_a'},{'label':'按已确认的B口径','value':'internal_b'}]}
    result=canonical_business_question(q)
    assert result['options']==['按已确认的A口径','按已确认的B口径'] and 'internal_a' not in result['options']
    response={'questions':[q]};validate_review_protocol('adaptive/rules/actual',{},response,{},owner='scope_mapping')
    assert response['questions'][0]['options']==result['options']
    for invalid in ({'value':'not_a_choice'},{'label':'','value':'a'},{'label':'选择甲','value':{'unexpected':True}}):
        with pytest.raises(ValueError):canonical_business_question({**q,'options':[invalid]})


def test_transport_interruption_recovers_only_same_actual_pending_review_even_with_older_feedback():
    from copy import deepcopy
    from bonus_agent.commission_chain import provider_interrupted_review_resume_allowed,validated_pending_mapping_candidate
    from bonus_agent.recovery import fingerprint
    from bonus_core.engine.adaptive import ProgramError
    node='reference_mapping';identity='actual_case_version';inputs='exact_current_inputs'
    candidate={'datasets':{'actual':{'column':'B','grain':'detail'}},'checks':[]}
    digest=fingerprint(candidate)
    pending={'inputs':inputs,'identity':identity,'reviewer':'actual_pro','candidate':candidate,'digest':digest}
    witness={'node':node+'/分片待审核合同','status':'PASS','result':{'inputs':inputs,'candidate_digest':digest}}
    stop={'node':'stop','status':'FAIL','result':{'category':'provider','failure_code':'provider_outcome_unknown','item':node+'/review_facets/global_0'}}
    previous={'status':'FAILED','identity':identity,'task_inputs':{node:inputs},'events':[witness,stop],
              'feedback':{node:'更早候选有缺项，但随后完整候选已经实际本地验证'},'adaptive_mapping_pending':{node:pending}}
    assert provider_interrupted_review_resume_allowed(previous,node,inputs,identity)
    assert not provider_interrupted_review_resume_allowed(previous,node,'new_inputs',identity)
    assert not provider_interrupted_review_resume_allowed(previous,node,inputs,'new_identity')
    assert not provider_interrupted_review_resume_allowed(previous,'scope_mapping',inputs,identity)
    for wrong in ({'category':'program','failure_code':'coverage','item':node},{'category':'provider','failure_code':'provider_outcome_unknown','item':'roster'}):
        assert not provider_interrupted_review_resume_allowed({**previous,'events':[witness,{**stop,'result':wrong}]},node,inputs,identity)
    assert not provider_interrupted_review_resume_allowed({**previous,'status':'NEEDS_CONFIRMATION'},node,inputs,identity)
    calls=[]
    def validate(v):calls.append(deepcopy(v))
    def recover(p=pending,events=previous['events'],validator=validate):
        return validated_pending_mapping_candidate(p,events,name=node,inputs=inputs,identity=identity,reviewer='actual_pro',validator=validator)
    assert recover()==candidate and calls==[candidate]
    assert recover({**pending,'digest':'forged'}) is None
    assert recover(events=[stop]) is None
    assert recover({**pending,'reviewer':'other_model'}) is None
    assert recover({**pending,'candidate':{'datasets':{},'checks':[]}}) is None
    assert recover(validator=lambda v:v['datasets']['actual'].update(column='C')) is None
    def invalid(_):raise ProgramError('实际新证明与旧待审合同不一致',owner=node,kind='binding')
    assert recover(validator=invalid) is None
    assert fingerprint(candidate)==digest
