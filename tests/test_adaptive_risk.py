"""Actual dependency risk ordering never treats suspicion as a proven error."""
from bonus_agent.adaptive_risk import record_basis_risk, repair_risk_candidates
from bonus_agent.recovery import fingerprint


def metric(label,expr,rule):return {'label':label,'expr':expr,'rules':[rule]}


def test_risk_candidates_are_from_actual_dependency_graph_and_observations():
    group={'metrics':{'net':metric('实收余额',{'op':'sub','args':[{'ref':'gross'},{'ref':'hold'}]},'R-net'),
                      'gross':metric('毛额',{'literal':500},'R-gross'),
                      'hold':metric('暂扣',{'literal':42},'R-hold'),
                      'unrelated':metric('另一个指标',{'literal':3},'R-other')}}
    state={'specs':{'adaptive/hold_policy/group/actual':group},'task_owners':{'adaptive/hold_policy/group/actual':'hold_policy'},
           'receipts':{'adaptive/hold_policy/group/actual':{'status':'PASS','output':fingerprint(group)}},'files':{'rules.md':'abc'}}
    basis={'indicator_confidence':{'net':{'min_score':70,'risk_projects':1},'gross':{'min_score':85,'risk_projects':1},
                                  'hold':{'min_score':70,'risk_projects':2},'unrelated':{'min_score':20,'risk_projects':10}}}
    record_basis_risk(state,basis,'basis-fingerprint')
    found=repair_risk_candidates(state,metric='net')
    assert [x['metric'] for x in found]==['net','hold','gross']
    assert found[0]['producers'][0]['task']=='adaptive/hold_policy/group/actual'
    assert found[1]['score']==70 and found[1]['reviewed']
    state['files']={'rules.md':'changed'}
    assert all(x['score'] is None for x in repair_risk_candidates(state,metric='net'))
    assert not repair_risk_candidates(state,metric='nonexistent')
