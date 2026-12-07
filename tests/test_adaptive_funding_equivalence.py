from copy import deepcopy
from hypothesis import given,settings,strategies as st

from bonus_agent.adaptive_funding_equivalence import symbolic_identity,funding_equivalences,possible_funding_equivalences,normalize_equivalent_rounding_source


def ref(x):return {'ref':x}
def op(x,*args):return {'op':x,'args':list(args)}


def fixture(invert=False,guard=False):
    # Distinct opaque money sources, not a coincidental numeric fixture.
    m={name:{'type':kind,'expr':expr,'owner':'hold_policy'} for name,kind,expr in (
        ('gross','number',{'param':'raw_total'}),('risk','number',{'param':'raw_risk'}),
        ('blocked','bool',{'query':{'dataset':'actual_list','aggregate':'exists','match':{'id':{'key':'id'}}}}),
        ('clear','bool',op('not',ref('blocked'))),
        ('debt','number',op('if',ref('blocked'),op('sub',ref('gross'),ref('risk')),0)),
        ('payable','number',op('if',ref('blocked'),0,op('sub',ref('gross'),ref('risk')))),
        ('rounded','number',op('round',ref('payable'),2)),
        ('frozen','number',op('if',ref('clear') if invert else ref('blocked'),ref('risk') if invert else ref('gross'),
            op('if',ref('blocked') if invert else ref('clear'),ref('gross') if invert else ref('risk'),None) if guard else ref('gross') if invert else ref('risk'))),
        ('net','number',op('sub',ref('gross'),ref('frozen'))),
        ('unrelated','number',{'param':'other_total'}))}
    bindings={'F':{'target':'frozen'},'P':{'target':'net'}}
    rules={r:{'phase':'hold_policy','formula':'actual formula'} for r in bindings}
    funding={'total':'gross','payable':'payable','alloc':'rounded','destinations':{'risk':'risk hold','debt':'debt hold'}}
    return m,bindings,rules,funding


@settings(max_examples=4,deadline=None)
@given(invert=st.booleans(),guard=st.booleans())
def test_piecewise_funding_reconciliation_all_branches_and_complement(invert,guard):
    m,b,r,f=fixture(invert,guard)
    proof,checks=funding_equivalences(m,b,r,f,[])
    assert set(proof)=={'F','P'} and len(checks)==2
    assert proof['F']['funding_role']=='all_destinations' and set(proof['F']['actual_funding_metrics'])=={'risk','debt'}
    assert proof['P']['funding_role']=='payable'
    assert all(len(p['symbolic_identity']['all_branch_cases'])==2 for p in proof.values())
    assert all(c['expr']['op']=='eq' and c['owner']=='hold_policy' for c in checks)
    assert any(set(x['actual_equal_metrics'])=={'risk','debt'} for x in possible_funding_equivalences(m,b,r)['F'])
    bad=deepcopy(m);bad['debt']['expr']=op('if',ref('blocked'),ref('gross'),0)
    assert 'F' not in funding_equivalences(bad,b,r,f,[])[0]
    assert symbolic_identity(ref('payable'),ref('rounded'),m) is None
    assert symbolic_identity(ref('gross'),ref('unrelated'),m) is None
    alternate={**f,'payable':'net'};assert normalize_equivalent_rounding_source(m,alternate)['actual_rounding_source']=='payable'
    assert alternate['payable']=='payable' and normalize_equivalent_rounding_source(m,alternate) is None
    wrong={**f,'payable':'unrelated'};assert normalize_equivalent_rounding_source(m,wrong) is None and wrong['payable']=='unrelated'


def test_unknown_or_unrelated_condition_does_not_prove_equal_money():
    m,b,r,f=fixture()
    m['different_condition']={'type':'bool','expr':{'query':{'dataset':'different_list','aggregate':'exists','match':{'id':{'key':'id'}}}}}
    m['frozen']['expr']=op('if',ref('different_condition'),ref('gross'),ref('risk'))
    assert funding_equivalences(m,b,r,f,[])[0]=={}
    m,b,r,f=fixture();m['frozen']['expr']=op('if',ref('blocked'),ref('gross'),None)
    assert funding_equivalences(m,b,r,f,[])[0]=={}
