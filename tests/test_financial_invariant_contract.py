"""Audit regressions for the boundary between earned, payable and allocated money."""

from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction as F
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st, example

from bonus_core.engine.adaptive import CalculationProgram, Dataset, Inputs, ProgramError, Record
from bonus_agent.adaptive_sources import compile_inputs
from test_adaptive_program import fixture, op, ref, fld, query
from test_adaptive_commission_workflow import Contracts, _write_sources


@pytest.mark.parametrize('bad_expr', [ref('gross'), op('round', ref('gross'), 2), op('add', ref('net'), 1), 0])
def test_wrong_allocation_is_not_a_rounding_residual(bad_expr):
    c, ds, params, plan, _ = fixture()
    plan['metrics']['pay']['expr'] = bad_expr
    with pytest.raises(ProgramError, match='归属.*舍入|分配.*舍入'):
        CalculationProgram(compile_inputs(c, ds, params, {}, period='202701'), plan, '2027-01').basis()


def _p(raw, hold, digits):
    data = Dataset({'order': {}, 'gross': {}}, (Record({'order': 'A', 'gross': raw}, 'fictional!2'),))
    metrics = {
        'gross': {'label': '总奖', 'expr': query('$project', 'sum', fld('gross')), 'rules': []},
        'hold': {'label': '扣留', 'expr': {'num': str(hold)}, 'rules': []},
        'net': {'label': '余额', 'expr': op('sub', ref('gross'), ref('hold')), 'rules': []},
        'pay': {'label': '实付', 'expr': op('round', ref('net'), digits), 'rules': []},
    }
    plan = {'population': {'dataset': 'orders', 'keys': ['order'], 'where': True, 'rules': []}, 'metrics': metrics,
            'funding': {'total': 'gross', 'payable': 'net', 'alloc': 'pay', 'destinations': {'hold': '扣留'},
                        'labels': {'total': '奖金', 'alloc': '分配'}, 'summary_digits': digits, 'rules': []}}
    return Inputs({'orders': data}), plan


@settings(max_examples=70, deadline=None)
@given(raw=st.integers(-10000000, 10000000), hold=st.integers(-10000000, 10000000), digits=st.integers(0, 5))
@example(raw=-100500, hold=0, digits=2)
@example(raw=100500, hold=0, digits=2)
def test_allocation_is_exact_half_up_of_actual_payable(raw, hold, digits):
    inputs, plan = _p(D(raw)/100000, D(hold)/100000, digits)
    b = CalculationProgram(inputs, plan, '2027-01').basis()
    f = F(raw - hold, 100000)
    # Independent integer half-away-from-zero reference, not the engine's round().
    scaled = abs(f) * 10**digits
    wanted = F((1 if f >= 0 else -1) * ((2*scaled.numerator + scaled.denominator)//(2*scaled.denominator)), 10**digits)
    p = next(iter(b['projects'].values()))
    assert F(p['payable']) == f
    assert F(p['alloc']) == wanted
    assert F(p['round_delta']) == wanted - f
    assert abs(F(p['round_delta'])) <= F(1, 2*10**digits)
    # Even if no withholding actually occurred on this sample, an unrelated
    # source of money must not become a structurally valid rounding rule.
    plan['metrics']['pay']['expr'] = op('round', ref('gross'), digits)
    with pytest.raises(ProgramError, match='归属.*舍入|分配.*舍入'):
        CalculationProgram(inputs, plan, '2027-01').basis()


def test_no_extra_rounding_and_aliases_are_supported():
    inputs, plan = _p(D('1.234'), D('0.1'), 2)
    plan['metrics']['pay']['expr'] = ref('net')
    b = CalculationProgram(inputs, plan, '2027-01').basis()
    assert b['pool'] == D('1.134') and b['sums']['round_delta'] == 0
    plan['metrics']['pay']['expr'] = op('round', deepcopy(plan['metrics']['net']['expr']), {'num': '2'})
    b = CalculationProgram(inputs, plan, '2027-01').basis()
    assert b['pool'] == D('1.13')


@pytest.mark.parametrize('text', [
    '海外订单的运费不计入奖金基数。',
    '已取消的交易不得纳入提成核算。',
    '仅已验收的订单参与奖金计算。',
    'Exclude refunded orders from the commission calculation.',
])
def test_unambiguous_business_exclusion_is_never_background(text):
    from bonus_agent.adaptive_rules import validate_clause_chunk
    src = {'file': 'fictional.md', 'where': '第1行', 'text': text}
    missing = {'units': {'R1': {'disposition': 'context', 'reason': '背景描述', 'clauses': []}}}
    with pytest.raises(ProgramError, match='执行义务|核算义务|实际规则'):
        validate_clause_chunk({'R1': src}, missing)


def test_omitting_a_second_actual_policy_is_not_full_source_coverage():
    from bonus_agent.adaptive_rules import validate_clause_chunk
    a = '合格订单按净额计算提成'
    b = '海外订单的运费不计入奖金基数'
    src = {'file': 'fictional.md', 'where': '第5行', 'text': a+'；'+b+'。'}
    proposal = {'units': {'R1': {'disposition': 'operative', 'reason': '实际规则', 'clauses': [
        {'quote': a, 'meaning': '净额计算', 'kind': 'policy', 'level': 'primary', 'operation': 'calculation'}]}}}
    with pytest.raises(ProgramError, match='执行义务|核算义务|实际规则'):
        validate_clause_chunk({'R1': src}, proposal)
    proposal['units']['R1']['clauses'].append({'quote': b, 'meaning': '运费不参与基数', 'kind': 'policy', 'level': 'primary', 'operation': 'calculation'})
    rules, _ = validate_clause_chunk({'R1': src}, proposal)
    assert len(rules)==2


def test_source_first_review_recovers_a_natural_policy_omitted_by_compilation(tmp_path):
    import json
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM
    from bonus_agent import case as cs, commission_revision as rv
    class Omitted(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.repaired=False;self.blind=0;self.omitted=set()
        def reply(self,msg):
            result=super().reply(msg);payload=json.loads(msg[-1]['content'])
            if payload['current_node'].startswith('adaptive/rules/') and not self.repaired:
                for uid,u in payload['input']['units'].items():
                    if u['text'].startswith('净销售额等于'):
                        result['units'][uid]={'disposition':'context','reason':'错误地以为只是说明','clauses':[]}
                        self.omitted.add(uid)
            return result
        def reviewer(self,msg):
            payload=json.loads(msg[-1]['content']);node=payload['current_node']
            if node.startswith('adaptive/source_obligation_audit/'):
                assert 'candidate' not in payload;self.blind+=1
            if node.startswith('adaptive/rules/') and not self.repaired:
                independent=payload['input'].get('independently_identified_source_obligations',{}).get('units',{})
                for uid,actual in independent.items():
                    if uid==self.rules.get('sales',(None,None))[1] and payload['candidate']['units'][uid]['disposition']=='context':
                        assert 'missing_independent_obligations' in payload['specific_counterexample']
                        self.repaired=True
                        return json.dumps({'status':'REVISE','reason':'独立原文已识别应执行的净销售额取数义务','replacement':{'units':{uid:actual}}},ensure_ascii=False)
            return super().reviewer(msg)
    c=Omitted();flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case'
    ar=run_agent(flash,paths,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    state=rv.state_of(cs.load_case(out));assert c.omitted and c.blind>0
    # Independent source-first evidence can correct the invalid candidate
    # locally *before* the final Pro review. Do not require a redundant
    # model replacement response when the same actual obligation has
    # already been restored. Pro must still approve the complete contract.
    repairs=[ev for ev in state['events'] if ev['status']=='PASS' and ev['node'].endswith('/source_audit_repair')]
    if not c.repaired:
        for uid in c.omitted:
            actual=next(ev for ev in repairs if uid in ev['result']['actual_rejected']['details']['missing_independent_obligations']
                and any(x['unit']==uid and x['repaired_unit']==x['actual_independent_audit'] for x in ev['result']['affected_units']))
            task=actual['node'].removesuffix('/source_audit_repair')
            assert state['specs'][task]['units'][uid]['disposition']=='operative'
            assert state['receipts'][task]['status']=='PASS' and state['receipts'][task]['reviewer']=='fixture-pro'
    assert state['source_obligation_audits'] and any(r.get('source_obligation_audit') for r in state['receipts'].values())
    assert D(state['basis_view']['pool'])==D('108.80')


class NaturalRounding(Contracts):
    def __init__(self, problem):
        super().__init__()
        self.problem = problem
        self.bad_gross = False

    def handle_units(self, data):
        d = super().handle_units(data)
        for uid, source in data['units'].items():
            if source['text'].startswith('项目分配金额按'):
                self.rules['pay'] = (uid + ':1', uid, source['text'])
                d['units'][uid] = {'disposition': 'operative', 'reason': '项目舍入政策',
                    'clauses': [{'quote': source['text'], 'meaning': '正常余额按实际位数舍入', 'phase': 'hold_policy', 'kind': 'policy'}]}
        return d

    def reply(self, msg):
        import json
        result = super().reply(msg)
        node = json.loads(msg[-1]['content'])['current_node']
        if node == 'adaptive/hold_policy/group/amounts':
            result['formula_bindings'].pop(self.rid('pay'), None)
            if self.problem == 'gross':result['metrics']['pay']['expr'] = ref('gross')
            if self.problem == 'omitted':result['metrics']['pay']['expr'] = ref('net')
        return result


@pytest.mark.parametrize('problem', ['gross', 'omitted', None])
def test_formal_entry_natural_language_rounding_is_an_executable_obligation(tmp_path, problem):
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent import case as cs, commission_revision as rv

    files = _write_sources(tmp_path / 'materials')
    policy = next(f for f in files if f.suffix == '.md')
    policy.write_text(policy.read_text('utf8').replace('项目分配金额=ROUND(正常可分配,2)',
                         '项目分配金额按正常可分配金额四舍五入到2位小数。'), encoding='utf8')
    c = NaturalRounding(problem)
    flash = FakeLLM(c.primary, name='fixture-flash')
    flash.checker_llm = FakeLLM(c.reviewer, name='fixture-pro')
    scenario = SimpleNamespace(execution=ADAPTIVE_MODE, files=[], rule_store=None)
    out = tmp_path / 'case'
    result = run_agent(flash, files, out, scenario=scenario, period='2027-01', max_steps=250)
    if problem:
        assert result.status == 'FAILED', (result.status, result.error)
        assert not (out / '总额预核算.xlsx').exists()
        assert '舍入' in result.error
    else:
        assert result.status == 'AWAITING_TOTAL_CONFIRMATION', result.error
        assert D(rv.state_of(cs.load_case(out))['basis_view']['pool']) == D('108.80')
