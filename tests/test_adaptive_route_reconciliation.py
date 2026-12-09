"""A source-backed allocation destination must not become a second funding pool.

Exercise the real compiler and independent-review loop with local model fixtures.
The fixtures deliberately reproduce the actual rejected route labels, including
cosmetic wording changes that must not reset the conflict's retry allowance.
"""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE, SCHEME
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts, _write_sources


DESTINATION = '若该地区没有售后服务角色，会把售后服务角色的份额归入“服务部奖金池”。'


@pytest.mark.parametrize('role,pool', [
    ('售后主管', '服务部奖金池'), ('现场负责人', '事业部奖金包'),
    ('质量经理', '质量中心奖金池'), ('研发岗位', '待分配'),
])
def test_verified_role_destination_is_post_approval_not_a_primary_deduction(role, pool):
    from bonus_agent.adaptive_rules import verified_recipient_destination_routes
    quote = f'若该地区没有{role}，会把{role}的份额归入“{pool}”。'
    units = {'X': {'file': 'rules.md', 'where': '2', 'text': '原件标题\n' + quote},
             'Y': {'file': 'rules.md', 'where': '3',
                   'text': f'若该地区没有{role}，则整个项目提成金额归入“{pool}”。'}}
    proof = verified_recipient_destination_routes(units)
    assert set(proof) == {'X'}
    actual, = proof['X']
    assert actual['quote'] == quote
    assert (actual['phase'], actual['level'], actual['operation']) == ('roster', 'person', 'assignment')
    assert actual['amount_scope'] == 'existing_role_share'


@pytest.mark.parametrize('quote',[
    '- 角色没分完的金额最终算进事业部奖金包；结果里按角色单独列出“××未分配”金额，方便核对。',
    '各岗位未分配完的份额归入质量中心奖金池，结果中按岗位分别列示待分配金额。',
    '每个角色剩余未分配部分统一转入团队奖金池。',
])
def test_verified_role_remainder_transfers_only_existing_role_amount(quote):
    from bonus_agent.adaptive_rules import (verified_recipient_destination_routes,verified_primary_funding_action_routes,
        route_clause,explicit_role_remainder_destination,annotate_role_remainder_routes)
    from bonus_agent.recovery import fingerprint
    source={'file':'rules.md','where':'第2行','text':quote};units={'R':source}
    assert explicit_role_remainder_destination(quote)
    prior=fingerprint(source);annotate_role_remainder_routes(units)
    assert fingerprint(source)!=prior and source['verified_role_remainder_route']['quote']==quote
    assert verified_primary_funding_action_routes(units)=={}
    proofs=verified_recipient_destination_routes(units)['R']
    assert any(x['quote']==quote and x['amount_scope']=='existing_role_share' and x['stage']=='after_confirmed_primary_pool' for x in proofs)
    wrong={'quote':quote,'meaning':quote,'kind':'policy','level':'primary','operation':'funding','phase':'hold_policy'}
    assert route_clause(wrong,source,None)=='roster' and (wrong['level'],wrong['operation'])==('person','assignment')


@pytest.mark.parametrize('quote',[
    '角色未分完的金额从项目可分配金额中扣除，再转入事业部奖金包。',
    '项目未分配完的金额最终算进事业部奖金包。',
    '角色未分完的金额归入事业部奖金包；另外项目再扣除50元。',
    '当角色没有人时，全部项目奖金归入事业部奖金包。',
    '角色没分完的金额最终算进事业部奖金包；结果按角色列示未分配金额，并乘以50%重新计算。',
])
def test_role_remainder_recognizer_does_not_rewrite_new_deductions_or_whole_project_money(quote):
    from bonus_agent.adaptive_rules import explicit_role_remainder_destination
    assert not explicit_role_remainder_destination(quote)


class DestinationConflict(Contracts):
    def __init__(self, *, persistent=False):
        super().__init__()
        self.bad_gross = False
        self.persistent = persistent
        self.attempts = 0
        self.reconciled = False
        self.task = None

    def handle_units(self, data):
        reply = super().handle_units(data)
        for uid, source in data['units'].items():
            if DESTINATION not in source['text']:
                continue
            selected = reply['units'][uid]
            selected.update(disposition='operative', reason='实际缺位角色资金去向')
            selected['clauses'].append({'quote': DESTINATION, 'meaning': '保留缺位角色的份额',
                'kind': 'policy', 'level': 'person', 'operation': 'assignment'})
            self.rules['destination'] = (f'{uid}:{len(selected["clauses"])}', uid, DESTINATION)
        return reply

    def reply(self, messages):
        data = json.loads(messages[-1]['content'])
        reply = super().reply(messages)
        if data['current_node'] == 'roster':
            rid = self.rid('destination')
            recipients = reply['roles']['service']['recipients']
            recipients['rules'].append(rid)
            recipients['pending_label'] = '服务部奖金池'
            reply['rules'].append(rid)
        return reply

    def reviewer(self, messages):
        p = json.loads(messages[-1]['content'])
        task = p['current_node']
        if task.startswith('adaptive/rules/') and 'candidate' in p:
            for uid, unit in p['candidate']['units'].items():
                for index, c in enumerate(unit['clauses']):
                    if c['quote'] != DESTINATION:
                        continue
                    self.task = task
                    self.attempts += 1
                    # The actual executable route is independently proved
                    # and transmitted as read-only fields, not duplicated in
                    # the editable candidate. Test the present protocol and
                    # the complete route, not an old replacement envelope.
                    base=['units',uid,'clauses',index]
                    projection=p['program_owned_candidate_fields']
                    fields={f['path'][-1]:f for f in projection['fields'] if f['path'][:-1]==base}
                    assert tuple(fields[k]['value'] for k in ('phase','level','operation'))==('roster','person','assignment')
                    assert all(fields[k]['source']['quote']==DESTINATION for k in ('phase','level','operation'))
                    assert fields['operation']['source']['amount_scope']=='existing_role_share'
                    assert uid in p['input']['program_verified_recipient_destinations']
                    patch={'op':'set','path':base+['operation'],'value':'funding'}
                    cause='把分配阶段理解为实名人员层'
                    change='错误地要求改写保护的资金动作标签'
                    advice={'cause':cause,'change':change,'checks':['修改后必须保留原角色的真实资金去向']}
                    reason='资金池不是具体员工，请改为primary/funding'
                    if protocol := p.get('review_protocol_error'):
                        evidence=protocol['actual_path_evidence']
                        assert evidence['blocked_patch_path']==patch['path']
                        assert evidence['actual_program_owned_field']==fields['operation']
                        assert evidence['full_candidate_digest']==projection['full_candidate_digest']
                        assert evidence['previous_patch_applied'] is False
                        assert '只读程序来源与可编辑候选分离' in messages[0]['content']
                        self.reconciled = True
                        if not self.persistent:
                            return json.dumps({'complete':True,'findings':[],
                                'assessment':'原角色的既有份额留在批准后分配账，资金池不是实名员工；不改变主对象可分配金额。'},ensure_ascii=False)
                        return json.dumps({'complete':True,'assessment':'坚持错误的资金路由判断',
                            'findings':[{'reason':reason,'patches':[patch],'repair_advice':advice}]},ensure_ascii=False)
                    return json.dumps({'status':'REVISE','reason':reason,'patches':[patch],'repair_advice':advice},ensure_ascii=False)
        return super().reviewer(messages)


def _run_conflict_case(tmp_path, *, persistent=False):
    paths = _write_sources(tmp_path / 'materials')
    policy = paths[-1]
    policy.write_text(policy.read_text(encoding='utf8') + '\n' + DESTINATION + '\n', encoding='utf8')
    c = DestinationConflict(persistent=persistent)
    primary = FakeLLM(c.primary, name='fixture-flash')
    primary.checker_llm = FakeLLM(c.reviewer, name='fixture-pro')
    out = tmp_path / 'case'
    scenario = SimpleNamespace(execution=ADAPTIVE_MODE, files=[], rule_store=None)
    def run():
        return run_agent(primary, paths, out, scenario=scenario, period='2027-01', max_steps=250)
    return c, out, run


def test_real_rule_review_reconciles_normalized_route_and_preserves_confirmed_funds(tmp_path):
    c, out, run = _run_conflict_case(tmp_path)
    result = run()
    assert result.status == 'AWAITING_TOTAL_CONFIRMATION', result.error
    assert c.reconciled and c.attempts == 2
    state = rv.state_of(cs.load_case(out))
    assert state['receipts'][c.task]['status'] == 'PASS'
    assert not any(e['node'] == 'adaptive/rules/source_batch_split' for e in state['events'])
    # The illegal patch was never applied and no synthetic repair approval
    # was produced. Only the real next independent verdict is accepted.
    rejected=[e for e in state['events'] if e['node']==c.task+'/协议恢复']
    assert len(rejected)==1 and rejected[0]['status']=='FAIL'
    assert state['receipts'][c.task]['semantic_review']['decision']=='PASS'
    cs.confirm_totals(out, SCHEME, rv.receipt_token(state), '测试财务')
    final = run()
    assert final.status == 'OK', final.error
    state = rv.state_of(cs.load_case(out))
    assert state['approval']['digest'] == state['basis_digest']
    from openpyxl import load_workbook
    book = load_workbook(out / 'result.xlsx', read_only=True, data_only=True)
    try:
        # A missing service role remains part of the 108.80 confirmed pool;
        # 12.80 is directed to the pool, not counted as an additional deduction.
        values = list(book['核算汇总'].values)
        assert any('服务部奖金池' in row and any(str(x) in ('12.8', '12.80') for x in row) for row in values)
    finally:
        book.close()


def test_persistent_verified_route_conflict_is_not_split_and_retry_is_bounded(tmp_path):
    c, out, run = _run_conflict_case(tmp_path, persistent=True)
    result = run()
    assert result.status == 'FAILED'
    assert c.reconciled and 2<=c.attempts<=3
    assert result.failure_context['failure_code'] == 'review_protocol'
    state = rv.state_of(cs.load_case(out))
    assert c.task not in state['receipts']
    assert not any(e['node'] == 'adaptive/rules/source_batch_split' or e['node'].startswith('adaptive/repair_root/') for e in state['events'])
    attempts=c.attempts
    compiles=sum(e['node']==c.task+'/解析' for e in state['events'])
    # Protocol failure receives one fresh independent review on the same
    # source-valid candidate, not a new compile. If the actual counterexample
    # repeats, the same source repair ticket blocks further paid requests.
    assert run().status == 'FAILED'
    assert c.attempts == attempts*2
    state = rv.state_of(cs.load_case(out))
    assert sum(e['node']==c.task+'/解析' for e in state['events'])==compiles
    assert any(t['task']==c.task and t['status']=='BLOCKED' for t in state['repair_tickets'].values())
    assert c.task not in state['receipts']
    attempts=c.attempts
    assert run().status=='FAILED' and c.attempts==attempts


def test_interrupted_rule_revision_requires_real_independent_pass_on_resume(tmp_path):
    from bonus_agent.llm import LLMError
    class Interrupted(Contracts):
        def __init__(self):
            super().__init__();self.bad_gross=False;self.task=None;self.attempts=0
        def reviewer(self, messages):
            p=json.loads(messages[-1]['content']);task=p['current_node']
            if task.startswith('adaptive/rules/') and 'candidate' in p and (self.task is None or self.task==task):
                self.task=task;self.attempts+=1
                if self.attempts==1:
                    units=p['candidate']['units'];uid=next(k for k,u in units.items() if u['clauses']);selected=deepcopy(units[uid])
                    selected['reason']='修正实际规则的解释';return json.dumps({'status':'REVISE','reason':'核对原文后修正覆盖说明','replacement':{'units':{uid:selected}}},ensure_ascii=False)
                if self.attempts==2:raise LLMError('模拟独立复核中断')
                assert self.attempts==3
            return super().reviewer(messages)
    c=Interrupted();paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert run().status=='FAILED' and c.attempts==2
    s=rv.state_of(cs.load_case(out));assert c.task not in s['receipts']
    result=run();assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    assert c.attempts==3
    s=rv.state_of(cs.load_case(out));assert s['receipts'][c.task]['status']=='PASS'


def test_legacy_synthetic_revise_receipt_is_not_a_source_authority():
    from bonus_agent.adaptive_audit import retainable_source_review
    legacy={'status':'PASS','reviewer':'pro','confidence':'same_source_real_independent_response_revalidated','historical_response':'actual-revise'}
    assert not retainable_source_review(legacy)
    assert not retainable_source_review({'status':'PASS','historical_task':'adaptive/recovered_rule/U1'})
    assert retainable_source_review({'status':'PASS','reviewer':'pro','confidence':'source_verified+independent_model+local_validation'})
