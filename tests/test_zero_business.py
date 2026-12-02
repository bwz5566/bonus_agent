"""Real zero business requires complete physical population and actual authority."""
from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.adaptive_rules import attach_empty_population_policy
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.llm import FakeLLM
from bonus_core.engine.adaptive import CalculationProgram,ProgramError
from test_adaptive_program import fixture
from test_adaptive_commission_workflow import Contracts,_write_sources


def test_header_only_sources_are_not_automatically_zero():
    c,ds,params,plan,roster=fixture()
    c.sheets['S1'].rows=c.sheets['S1'].rows[:1];c.sheets['S2'].rows=c.sheets['S2'].rows[:2]
    inputs=compile_inputs(c,ds,params,{},period='202701')
    with pytest.raises(ProgramError,match='没有有效对象'):CalculationProgram(inputs,deepcopy(plan),'202701').basis()
    pop=plan['population'];pop['empty_policy']={'result':'zero','rules':['invented']}
    with pytest.raises(ProgramError,match='不能由模型自行授权'):attach_empty_population_policy(pop,{})
    pop.pop('empty_policy')
    attach_empty_population_policy(pop,{'R1':{'phase':'scope_mapping','quote':'没有符合条件的订单时，不产生提成。'}})
    program=CalculationProgram(inputs,plan,'202701');basis=program.basis();settlement=program.settlement(roster,basis)
    assert basis['pool']==D(0) and not basis['projects'] and basis['checks']['empty_population']['rules']==['R1']
    assert settlement['allocated']==settlement['pending']==settlement['residual']==D(0)


class ZeroContracts(Contracts):
    def __init__(self):super().__init__();self.bad_gross=False
    def handle_units(self,data):
        result=super().handle_units(data)
        for uid,u in data['units'].items():
            if u['text'].startswith('没有符合条件的订单'):
                result['units'][uid]={'disposition':'operative','reason':'actual no-business rule','clauses':[{'quote':u['text'],'meaning':'合法空业务','phase':'scope_mapping','kind':'policy'}]}
        return result


def test_formal_runner_exports_confirmed_zero_business(tmp_path):
    files=_write_sources(tmp_path/'materials');policy=next(x for x in files if x.suffix=='.md')
    policy.write_text(policy.read_text('utf8')+'\n没有符合条件的订单时，不产生提成。',encoding='utf8')
    out=tmp_path/'out';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    c=ZeroContracts()
    def run():
        llm=FakeLLM(c.primary,name='fixture-flash');llm.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
        return run_agent(llm,files,out,scenario=scenario,period='2027-02',max_steps=300)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    state=rv.state_of(cs.load_case(out));assert D(state['basis_view']['pool'])==0
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构测试财务')
    final=run();assert final.status=='OK',final.error
    assert (out/'result.xlsx').is_file()
