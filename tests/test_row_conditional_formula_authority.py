from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction

import pytest
from hypothesis import given, settings, strategies as st

from bonus_agent.adaptive_rules import coverage
from bonus_agent.adaptive_compiler import _compile_prefix, _empty_fragment
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_core.engine.adaptive import ProgramError


def contract():
    op=lambda name,*args:{'op':name,'args':list(args)}
    fld=lambda name:{'field':name}
    condition=op('eq',fld('currency'),'EUR')
    value=op('if',condition,op('mul',op('div',fld('amount'),fld('rate')),
                    op('sub',fld('rate'),{'num':'0.12'})),fld('amount'))
    quote='交易币属于EUR，计奖基数=净额/牌价*(牌价-0.12)，否则直接使用净额'
    rule={'id':'R','unit':'U','phase':'project_policy','kind':'formula','operation':'calculation',
          'quote':quote,'formula':'净额/牌价*(牌价-0.12)'}
    metric={'label':'明细折算后合计','type':'number','rules':['R'],
        'expr':{'query':{'dataset':'detail','aggregate':'sum','match':{'id':{'key':'id'}},
                         'value':value,'empty':'zero','nulls':'ignore'}}}
    binding={'target':'base','path':['query','value'],'symbols':{
        '交易币':{'path':['args',0,'args',0]},'净额':{'path':['args',1,'args',0,'args',0]},
        '牌价':{'path':['args',1,'args',0,'args',1]}}}
    return rule,metric,binding


def check(rule,metric,binding):
    return coverage({'R':rule},{'project_policy':{'metrics':{'base':metric}}},phases=['project_policy'],
        formula_bindings={'R':binding},metrics={'base':metric},keys=['id'])


def test_complete_row_conditional_value_is_valid_not_a_missing_else_branch():
    rule,metric,binding=contract()
    assert check(rule,metric,binding)
    absolute=deepcopy(binding)
    for v in absolute['symbols'].values():v['path']=['query','value',*v['path']]
    assert check(rule,metric,absolute)


@pytest.mark.parametrize('error',['inside_one_branch','wrong_root','wrong_category','wrong_else',
    'missing_selector','unrelated_symbol','same_symbol','arbitrary_constant','nonconsuming_count','wrapped_if'])
def test_row_condition_cannot_hide_missing_branches_or_reference_unexecuted_subtrees(error):
    rule,metric,binding=contract()
    query=metric['expr']['query'];value=query['value']
    if error=='inside_one_branch':binding['path']+=['args',1]
    if error=='wrong_root':binding['path']=[]
    if error=='wrong_category':value['args'][0]['args'][1]='USD'
    if error=='wrong_else':value['args'][2]=0
    if error=='missing_selector':binding['symbols'].pop('交易币')
    if error=='unrelated_symbol':binding['symbols']['净额']={'path':['args',0,'args',0]}
    if error=='same_symbol':binding['symbols']['牌价']=deepcopy(binding['symbols']['净额'])
    if error=='arbitrary_constant':binding['symbols']['牌价']={'path':['args',1,'args',1,'args',1]}
    if error=='nonconsuming_count':query['aggregate']='count'
    if error=='wrapped_if':
        query['value']={'op':'mul','args':[value,2]};binding['path']+=['args',0]
    with pytest.raises(ProgramError):check(rule,metric,binding)


@given(rows=st.lists(st.tuples(st.sampled_from(['EUR','CAD']),st.integers(-10000,10000),
                st.integers(1,100)),min_size=2,max_size=10))
@settings(max_examples=20,deadline=None)
def test_row_conditional_formula_uses_each_rows_rate_and_retains_signed_amounts(rows):
    rule,metric,binding=contract();assert check(rule,metric,binding)
    # Force mixed currency even when the generator happens to choose one.
    rows=[('EUR',150,4),('CAD',-80,None),*rows]
    cat=Catalog([]);cat.sheets['S1']=Sheet('S1','orders.xlsx','detail',
        [('订单','交易币','净额','牌价'),*[('A',typ,amount,rate) for typ,amount,rate in rows]])
    ds={'label':'实际订单行','fields':{'id':{'kind':'id','nullable':False},'currency':{'kind':'text','nullable':False},
        'amount':{'kind':'money','nullable':False},'rate':{'kind':'number','nullable':True}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','currency':'B','amount':'C','rate':'D'}}],
        'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    frag=_empty_fragment();frag['metrics']['base']=metric
    program=_compile_prefix(cat,{'detail':ds},{'dataset':'detail','keys':['id'],'where':True,'rules':[]},frag,'2027-01')
    current=next(iter(program.basis()['projects'].values()))['metrics']['base']
    exact=sum(Fraction(amount)*(Fraction(rate)-Fraction(12,100))/Fraction(rate) if typ=='EUR' else Fraction(amount)
                for typ,amount,rate in rows)
    assert abs(Fraction(current)-exact)<=Fraction(1,10**20)*max(1,abs(exact))
