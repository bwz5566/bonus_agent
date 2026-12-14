"""End-to-end interruption and source isolation tests for award scope review."""
from copy import deepcopy
import json
from types import SimpleNamespace

from docx import Document
import pytest

from bonus_agent import case, commission_revision
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from bonus_agent.recovery import fingerprint
from bonus_agent.scope_evidence import ScopeEvidence, previous_scope_input


def fixture():
    units = {
        'A': dict(file='数据.xlsx', where='甲!3', text='春季 | 1.5%'),
        'B': dict(file='数据.xlsx', where='甲!51', text='冬季 | 2%'),
        'C': dict(file='数据.xlsx', where='乙!3', text='春季 | 1.5%'),
        'D': dict(file='其他.xlsx', where='甲!3', text='春季 | 1.5%'),
        'E': dict(file='制度.docx', where='变更', text='抽检奖单独考核'),
    }
    groups = {uid:{'members':{uid:u['text']}, 'spreadsheet':u['file'].endswith('xlsx')}
              for uid,u in units.items()}
    answer = dict(id='q1', scope_fingerprint='v1', decision_type='binding', decision_key='d1',
                  options=['用于本奖','用于其他奖'], answer='用于本奖', evidence=[
                      dict(ok=True, kind='original_quote', file='数据.xlsx / 甲!3', quote='春季 | 1.5%')])
    return units, groups, answer


def test_sheet_decision_tracks_all_its_packets_and_actual_lookup_dependencies():
    units, groups, answer = fixture()
    index = ScopeEvidence(groups,units,[answer],'v1')
    for key in groups:
        packet={key:groups[key]}
        assert index.answer_ids(packet,[answer]) == ({'q1'} if key in 'AB' else set())
    assert index.answer_ids({'C':groups['C']},[answer],[{'id':'B'}]) == {'q1'}
    assert index.answer_ids({'A:part:5':{'physical_group':'A'}},[answer]) == {'q1'}
    assert index.answer_ids({'unmapped':{}},[answer]) is None
    assert index.answer_ids({'B':groups['B']},[{**answer,'withdrawn':'旧答复撤回'}]) == set()


@pytest.mark.parametrize('change', [
    {'answer':'这次所有场次都纳入另一个奖项'}, {'scope_fingerprint':'older'},
    {'decision_type':'policy'}, {'decision_type':'material'}, {'evidence':[]},
    {'evidence':[dict(ok=True,kind='original_quote',file='数据.xlsx / 甲!3',quote='不存在')]},
])
def test_ambiguous_or_global_answer_is_not_silently_localized(change):
    units,groups,answer = fixture()
    answer.update(change)
    index = ScopeEvidence(groups,units,[answer],'v1')
    assert index.answer_ids({'E':groups['E']},[answer]) == {'q1'}


def test_legacy_answer_prefix_requires_exact_previous_packet_and_every_relevant_answer():
    old=[('first','季度'),('second','文件用途')]
    active=old+[('third','仅表二')]
    payload={'identity':'now','answers':[old[0]],'data':{'groups':['A']}}
    receipt={'inputs':fingerprint({**payload,'identity':'old','answers':old})}
    assert previous_scope_input(payload,receipt,'old',active)['answers'] == old
    assert previous_scope_input(payload,receipt,'old',old[:1]+[('second','改过')]+active[2:]) == payload
    for new in ({**payload,'answers':[active[2]]},{**payload,'data':{'groups':['B']}}):
        assert previous_scope_input(new,receipt,'old',active) == new


def test_lookup_cannot_promote_unchecked_replaced_or_foreign_answer():
    units,groups,answer=fixture()
    for k in groups:
        units[k]['text']='抽检奖按完工日期匹配'
    groups['A']['choice']={'checked':False}
    units['B']['superseded_entirely']=True
    groups['C']['authority']=True
    index=ScopeEvidence(groups,units,[answer],'v1')
    assert [x['id'] for x in index.lookup({'E':groups['E']},[{'text':'完工日期如何取？'}],'抽检奖')] == ['D']
    assert not index.lookup({'E':groups['E']},[{'text':'过期作废？'}],'抽检奖')


@pytest.mark.parametrize('conflict',[True,False])
def test_official_entry_looks_up_evidence_once_then_reuses_independent_groups(tmp_path,conflict):
    policy=tmp_path/'制度.docx'
    data=tmp_path/'人员.csv'
    data.write_text('编号,原值\nA,300\n',encoding='utf8')
    doc=Document()
    doc.add_paragraph('巡检奖本期只核算外勤小组和质检小组两个奖金包。')
    for i in range(28):
        doc.add_paragraph(f'巡检奖附件第{i+1}份由本期负责人签字留档。')
    table=doc.add_table(rows=2,cols=2)
    table.cell(0,0).text='外勤小组奖金包'
    table.cell(0,1).text='质检小组奖金包'
    table.cell(1,0).text='1%'
    table.cell(1,1).text='2%'
    doc.save(policy)
    sc=SimpleNamespace(id='other_bonus',execution=ADAPTIVE_MODE,files=[],rule_store=None,award_target='巡检奖')
    out=tmp_path/'out'
    seen=[]
    reached=[]
    def model(messages,review):
        payload=json.loads(messages[-1]['content'])
        name=payload['current_node']
        d=payload['input']
        seen.append((name,review,deepcopy(payload)))
        if name=='adaptive/source_inventory':
            if review:return {'status':'PASS','reason':'实际资料清点'}
            return {'sheets':{x['id']:{'kind':'data','reason':'员工数据','rule_ranges':[]} for x in d['sheets']},'unreadable':{}}
        assert name.startswith('adaptive/award_scope/'),name
        if not review:
            return {'groups':{gid:{'relation':'target','award':'巡检奖','quote_unit':next(iter(g['members'])),
                'reason':'按巡检制度确认范围'} for gid,g in d['groups'].items()}}
        for g in d['groups'].values():
            if not g.get('table') or payload['financial_answers']:continue
            uid,quote=next(iter(g['members'].items()))
            if 'scope_source_check' in d and not conflict:
                assert any('两个奖金包' in x['quote'] for x in d['scope_source_check']['current_sources'])
                break
            return {'questions':[{'text':'质检小组奖金包是否计入巡检奖？','decision_type':'binding',
                'identified':'费率表同时列明外勤小组和质检小组奖金包','missing':'质检小组是否纳入这一奖项',
                'impact':'基数100元时，质检奖金包有2元差异','options':['两个奖金包均计入','只计外勤小组'],
                'source':[{'id':uid,'quote':quote}]}]}
        return {'status':'PASS','reason':'已对照本次奖项范围和实际文件'}
    def step(n,s):
        if s.tool=='adaptive/award_scope/verified':reached.append(True)
    def run(answers=None):
        llm=FakeLLM(lambda m:json.dumps(model(m,False),ensure_ascii=False),name='fixture-flash')
        llm.checker_llm=FakeLLM(lambda m:json.dumps(model(m,True),ensure_ascii=False),name='fixture-pro')
        return run_agent(llm,[policy,data],out,scenario=sc,period='2027-01',max_steps=80,answers=answers,
                         on_step=step,should_stop=lambda:bool(reached))
    result=run()
    checks=[p for name,rev,p in seen if rev and p['input'].get('scope_source_check')]
    assert len(checks)==1,(result.error,[name for name,_,_ in seen])
    if conflict:
        assert result.status=='NEEDS_CONFIRMATION' and len(result.pending)==1
        q=result.pending[0]
        assert not q['answer']
        seen.clear()
        result=run([{'id':q['id'],'answer':q['options'][0]}])
        assert not any(name in ('adaptive/source_inventory','adaptive/award_scope/1') for name,_,_ in seen)
        assert any(rev and p['financial_answers'] for _,rev,p in seen)
    assert reached,result.error
    state=commission_revision.state_of(case.load_case(out))
    assert sum(e['node'].endswith('/跨材料核对') for e in state['events']) == 1
    assert len(state['questions']) == int(conflict)
    assert all(r['receipt']['status']=='PASS' for r in state['award_scope_contract']['reviews'])


def test_prior_scope_with_local_binding_and_global_rate_needs_exact_active_evidence():
    active=[('quarter','3月'),('file','仅表二'),('rate','附表')]
    prior=[active[0],active[2]]
    payload={'identity':'current','answers':active[:1],'data':{'groups':['A']}}
    receipt={'inputs':fingerprint({**payload,'identity':'old','answers':prior})}
    def replay(values):
        return previous_scope_input(payload,receipt,'old',values,rate_ids={'rate'})
    assert replay(active)['answers']==prior
    assert replay(active[:-1]+[('rate','比例有修改')])==payload
    assert replay(active[:-1])==payload
    assert previous_scope_input(payload,receipt,'old',active)==payload
