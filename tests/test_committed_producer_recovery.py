"""The last accepted producer must not disappear behind a later hot checkpoint."""
from copy import deepcopy
import pytest

from bonus_agent.commission_chain import (verified_committed_producer_drafts,revalidate_committed_producer,
                                          physical_binding_epoch,checkpoint_matches_source)
from bonus_agent.adaptive_audit import VERSION
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def prior():
    state={'identity':'prior-case-identity','files':{'new_department.xlsx':'bytes'},
           'source_order':['new_department.xlsx'],'period':'202701','business_scope':{'organization':'new'},
           'active_rules':[],'revision_id':'','questions':[],
           'specs':{'scope_mapping':{'binding':'real-A'},'reference_mapping':{'binding':'real-B'},
                    'basis_review':{'bad':'not-a-producer'}},'task_owners':{'scope_mapping':'scope_mapping',
                    'reference_mapping':'reference_mapping','basis_review':'basis_review'},'receipts':{}}
    for task,spec in state['specs'].items():
        state['receipts'][task]={'status':'PASS','reviewer':'checker','output':fingerprint(spec),
            'inputs':fingerprint({'identity':state['identity'],'node':task,'data':{'actual':'same'}}),
            'archive_epoch':'v1','semantic_review':{'semantic_review_policy':VERSION,'thinking':True,
                'decision':'PASS','response_digest':'real-fixture-response','reasoning_effort':'high'}}
    return state


def test_archive_compacts_only_complete_identical_snapshots_and_retains_review_pairs():
    from bonus_agent.commission_chain import _candidate_history,archived_candidates
    draft={'round':1,'node':'x/解析','status':'PASS','result':{'amount':1}}
    check={'round':2,'node':'x/独立复核','status':'PASS','result':{'status':'PASS'}}
    # Keep repeats within a real attempt, failed branches and partial rounds.
    pair=[draft,deepcopy(draft),check]
    failed=[draft,{**check,'status':'FAIL','result':{'reason':'wrong field'}}]
    later=[*pair,{'round':3,'node':'stop','status':'FAIL'}]
    snapshot={'candidate_archive':failed+pair+later,'events':later+[{'round':4,'node':'next'}]}
    digest=fingerprint(snapshot)
    compact=_candidate_history(snapshot)
    assert compact==failed+snapshot['events']
    assert archived_candidates(compact,'x')==archived_candidates(failed+snapshot['events'],'x')
    compact[0]['result']['amount']=10
    assert fingerprint(snapshot)==digest


@pytest.mark.parametrize('different',[True,1.0,'1',2])
def test_archive_preserves_different_payload_types_or_values_and_incomplete_histories(different):
    from bonus_agent.commission_chain import _candidate_history
    branch=[{'node':'x','round':1,'result':{'value':1}}, {'node':'y','round':2}]
    other=deepcopy(branch)
    other[0]['result']['value']=different
    for left,right in ((branch,other),(branch,[branch[0]]),([{'node':'opaque'}],branch),(branch,[])):
        got=_candidate_history({'candidate_archive':left,'events':right})
        assert fingerprint(got)==fingerprint(left+right)


def audited_inventory():
    state=prior()
    name='adaptive/source_inventory'
    state.update(revision_id='already-reviewed',revision_owners=['scope_mapping','reference_mapping'],
                 questions=[{'id':'i','decision_type':'material','decision_owner':'scope_mapping','answer':'装饰图'}])
    payload={'identity':state['identity'],'node':name,'data':{'sheet':'S1'},'answers':[('i','装饰图')]}
    spec={'sheets':{'S1':{'kind':'data','reason':'实际已审核的明细'}},'unreadable':{}}
    receipt=deepcopy(state['receipts']['scope_mapping'])
    receipt.update(inputs=fingerprint(payload),output=fingerprint(spec))
    state['specs'][name]=spec
    state['task_owners'][name]='scope_mapping'
    state['receipts'][name]=receipt
    state['task_inputs']={name:receipt['inputs']}
    from bonus_agent.commission_chain import source_binding_epoch
    proof={'round':7,'node':name,'status':'PASS','source_binding_epoch':source_binding_epoch(state),
           'task_input_fingerprint':receipt['inputs'],'result':{'receipt':deepcopy(receipt)}}
    state['events']=[proof,{**proof,'round':8,'result':{'reused':True}}]
    return state,name,payload


def recover_inventory(old,name,payload,*,history=False,mutate=None,validator=lambda v:None):
    new=deepcopy(old)
    new.update(identity='upgraded',receipts={},specs={})
    new['questions'].append({'id':'rate','answer':'按实际出货月计算','decision_owner':'coefficient_policy',
                             'decision_type':'binding'})
    if mutate:mutate(new)
    draft=verified_committed_producer_drafts(old,'checker').get(name)
    if history and draft:draft['history_only']=True
    return revalidate_committed_producer(draft,task=name,owner='scope_mapping',reviewer='checker',state=new,
        inputs_payload={**payload,'identity':'upgraded'},profile_epoch='v1',validator=validator)


def test_approved_inventory_after_revision_is_revalidated_on_upgrade_without_reauthoring():
    old,name,payload=audited_inventory()
    digest=fingerprint(old)
    checked=[]
    v,exact=recover_inventory(old,name,payload,validator=checked.append)
    assert checked==[v] and v==old['specs'][name] and exact
    # Old versions counted answer text as an uploaded document. Even when
    # actual classifications remain valid, a different packet needs review.
    v,exact=recover_inventory(old,name,{**payload,'data':{'sheet':'S1','index_format':'new'}})
    assert v==old['specs'][name] and not exact
    def changed(v):v['sheets']['S1']['reason']='重新核对'
    v,exact=recover_inventory(old,name,payload,validator=changed)
    assert v and v!=old['specs'][name] and not exact and fingerprint(old)==digest
    def invalid(_):raise ProgramError('材料分类缺少新字段',owner='scope_mapping')
    with pytest.raises(ProgramError,match='新字段'):
        recover_inventory(old,name,payload,validator=invalid)


@pytest.mark.parametrize('mode',['missing_review_event','other_revision','prior_input','different_decision','withdrawn',
                                 'revoked','bad_event','old_only','active_feedback','different_revision_owners',
                                 'changed_material','question_added','replaced_receipt','decision_kind','fake'])
def test_inventory_recovery_does_not_revive_unauthorized_decisions(mode):
    old,name,payload=audited_inventory()
    if mode=='missing_review_event':old['events'].pop(0)
    if mode=='other_revision':old['events'][0]['source_binding_epoch']='before-revision'
    if mode=='prior_input':old['events'][0]['task_input_fingerprint']='not-current'
    if mode=='revoked':old['events'].append({**old['events'][-1],'status':'FAIL'})
    if mode=='bad_event':old['events'][0]['result']['receipt']['output']='unrelated'
    if mode=='replaced_receipt':old['task_inputs'][name]='changed'
    if mode=='fake':old['receipts'][name]['semantic_review']['simulated']=True
    def mutate(new):
        if mode=='different_decision':new['questions'][0]['answer']='含规则'
        if mode=='withdrawn':new['questions'][0]['withdrawn']='撤回'
        if mode=='decision_kind':new['questions'][0]['decision_type']='policy'
        if mode=='changed_material':new['files']['new_department.xlsx']='new file'
        if mode=='different_revision_owners':new['revision_owners'].append('roster')
        if mode=='active_feedback':new['feedback']={name:'新材料反例'}
        if mode=='question_added':new['questions'].append({'id':'p','decision_type':'binding','answer':'新增数据',
                                                          'decision_owner':'scope_mapping'})
    assert recover_inventory(old,name,payload,history=mode=='old_only',mutate=mutate)==(None,False)


def test_revalidated_previous_accepted_producer_is_available_even_when_new_checkpoint_has_none():
    old=prior();new={**old,'identity':'new-code-identity','specs':{},'receipts':{},
                   'questions':[{'id':'report-q','answer':'展示原始文本'}]}
    candidates=verified_committed_producer_drafts(old,'checker')
    assert set(candidates)=={'scope_mapping','reference_mapping'}
    assert physical_binding_epoch(old)==physical_binding_epoch(new)
    old_digest=fingerprint(old)
    visited=[]
    def valid(v):visited.append(deepcopy(v))
    v,exact=revalidate_committed_producer(candidates['scope_mapping'],task='scope_mapping',owner='scope_mapping',
        reviewer='checker',state=new,inputs_payload={'identity':new['identity'],'node':'scope_mapping','data':{'actual':'same'}},
        profile_epoch='v1',validator=valid)
    assert exact and v=={'binding':'real-A'} and visited==[v]
    # Changed actual task inputs or archive protocol never inherit the old independent PASS.
    v,exact=revalidate_committed_producer(candidates['scope_mapping'],task='scope_mapping',owner='scope_mapping',
        reviewer='checker',state=new,inputs_payload={'identity':new['identity'],'node':'scope_mapping','data':{'actual':'changed'}},
        profile_epoch='v1',validator=valid)
    assert v=={'binding':'real-A'} and not exact
    assert fingerprint(old)==old_digest


@pytest.mark.parametrize('mode',['different_material','different_revision','affected_owner','different_reviewer','tampered','validator_fails','changed_candidate','different_epoch','different_owner'])
def test_old_review_cannot_authorize_new_or_invalid_producer(mode):
    old=prior();new=deepcopy(old);new['identity']='new';record=verified_committed_producer_drafts(old,'checker')['scope_mapping']
    reviewer='checker';epoch='v1';owner='scope_mapping';validator=lambda v:None
    if mode=='different_material':new['files']['new_department.xlsx']='changed'
    elif mode=='different_revision':new['revision_id']='new-revision'
    elif mode=='affected_owner':new['revision_owners']=['scope_mapping']
    elif mode=='different_reviewer':reviewer='other'
    elif mode=='tampered':record['spec']['binding']='invented'
    elif mode=='validator_fails':
        def validator(v):raise ProgramError('实际新字段不满足当前校验',owner='scope_mapping')
    elif mode=='changed_candidate':
        def validator(v):v['binding']='actual-normalized'
    elif mode=='different_epoch':epoch='v2'
    elif mode=='different_owner':owner='reference_mapping'
    args=dict(task='scope_mapping',owner=owner,reviewer=reviewer,state=new,
        inputs_payload={'identity':'new','node':'scope_mapping','data':{'actual':'same'}},profile_epoch=epoch,validator=validator)
    if mode=='validator_fails':
        with pytest.raises(ProgramError):revalidate_committed_producer(record,**args)
    else:
        v,exact=revalidate_committed_producer(record,**args)
        assert not exact
        if mode not in ('changed_candidate','different_epoch'):assert v is None
        else:assert v is not None


def test_rejected_simulated_or_unreviewed_committed_contract_is_not_a_candidate():
    old=prior();old['feedback']={'scope_mapping':'actual rejected contract'}
    old['receipts']['reference_mapping']['semantic_review']['simulated']=True
    assert not verified_committed_producer_drafts(old,'checker')
    old=prior();old['receipts']['scope_mapping']['output']='nonmatching'
    old['receipts']['reference_mapping']['status']='REVISE'
    assert not verified_committed_producer_drafts(old,'checker')


def test_older_actual_round_bank_recovers_only_same_case_validated_candidate(tmp_path):
    import json
    from bonus_agent.commission_chain import previous_case_producer_drafts
    from bonus_agent.scenarios.identity import scheme_name
    s=prior();s.update(mode='sales_commission_v2',model_route_fingerprint='model-route',award_target='B')
    recent=deepcopy(s);recent['identity']='later';recent['specs'].pop('reference_mapping');recent['receipts'].pop('reference_mapping')
    rnd1={'n':1,'status':'NEEDS_CONFIRMATION','source_inputs':[{'name':'new_department.xlsx','hash':'bytes'}]}
    rnd2={**rnd1,'n':2}
    def envelope(state,rounds,created='same-case'):
        return {'created':created,'rounds':rounds,'workspace':{'workflow':{'fixed_commission':state}}}
    current=envelope(recent,[rnd1,rnd2]);d=tmp_path/'history'/'第1轮';d.mkdir(parents=True)
    archive=d/'case.json';archive.write_text(json.dumps(envelope(s,[rnd1])),encoding='utf8')
    scope={'mode':s['mode'],'files':s['files'],'source_order':s['source_order'],'period':s['period'],'parent_period':None,'scheme':scheme_name(s),
           'route':s['model_route_fingerprint'],'revision_id':'','active_rules':[],'business_scope':s['business_scope'],'award_target':'B'}
    bank=previous_case_producer_drafts(tmp_path,current,'checker',scope=scope)
    assert set(bank)=={'scope_mapping','reference_mapping'}
    record=bank['reference_mapping'];assert record['history_only'] and record['history_round']==1
    v,exact=revalidate_committed_producer(record,task='reference_mapping',owner='reference_mapping',reviewer='checker',state=recent,
        inputs_payload={'identity':'later','node':'reference_mapping','data':{'actual':'same'}},profile_epoch='v1',validator=lambda v:None)
    assert v=={'binding':'real-B'} and not exact
    archive.write_text(json.dumps(envelope(s,[rnd1],created='different-case')),encoding='utf8')
    assert 'reference_mapping' not in previous_case_producer_drafts(tmp_path,current,'checker',scope=scope)
