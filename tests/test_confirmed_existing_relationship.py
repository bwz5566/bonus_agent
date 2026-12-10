"""An answer validating an already-executed physical relationship is not a new mapping."""
from copy import deepcopy
import pytest
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.adaptive_reference_evidence import attach_confirmed_existing_relationships


def fixture():
    c=Catalog([])
    c.sheets={'S1':Sheet('S1','budget.xlsx','Sheet1',[('供应商登记名','金额'),('ALPHA',10)]),
              'S2':Sheet('S2','work.xlsx','Sheet1',[('业务号','完整供应商名','业务短码'),('1','Alpha Ltd','ALPHA')])}
    context='业务短码取工作单C列（《work.xlsx》Sheet1）'
    answer='按《规则.md》“业务短码与供应商登记名”，预算A列按原值对应工作单C列，不改用B列。'
    c.blocks={'K':{'file':'rules.md','where':'第1行','text':context},
        'Rans_q':{'file':'本批实际财务答复','where':'q','text':answer,'authority':{'kind':'question_answer','owner':'reference_mapping','id':'q','value':answer,
          'evidence':[{'ok':True,'kind':'physical_cell','file':'budget.xlsx/Sheet1!A1','quote':'供应商登记名'},
                      {'ok':True,'kind':'original_quote','file':'rules.md / 第1行','quote':context}]}}}
    scope={'datasets':{'work':{'sources':[{'sheet':'S2','header_row':1,'columns':{'short':'C','full':'B'}}]}}}
    ref={'datasets':{'budget':{'sources':[{'sheet':'S1','header_row':1,'columns':{'code':'A','value':'B'}}],
         'relationships':[{'fields':['code'],'target':'work','target_fields':['short'],'rules':['R51:1']}]}}}
    rules={'R51:1':{'phase':'coefficient_policy','source':{'file':'rules.md','where':'第2行'},
            'unit':'R51','quote':'按照业务短码与供应商登记名对应，计算实际预算达成比例。'},
           'Rans_q:1':{'phase':'reference_mapping','unit':'Rans_q','source':{'file':'本批实际财务答复','where':'q'},'quote':answer}}
    return c,scope,ref,rules


def test_real_confirmation_attaches_only_new_rule_and_is_idempotent():
    c,s,v,r=fixture();old=deepcopy(v)
    p=attach_confirmed_existing_relationships(c,s,v,r)
    assert list(p)==['Rans_q:1'] and p['Rans_q:1']['original_relationship_rule']=='R51:1'
    rel=v['datasets']['budget']['relationships'][0]
    assert rel['rules']==['R51:1','Rans_q:1']
    assert not attach_confirmed_existing_relationships(c,s,v,r)
    rel['rules'].pop()
    assert v==old


@pytest.mark.parametrize('bad',['wrong_relation','wrong_actual_header','wrong_source','no_original_rule','negative','ambiguous','wrong_owner','unverified'])
def test_confirmation_does_not_authorize_wrong_or_ambiguous_key(bad):
    c,s,v,r=fixture();auth=c.blocks['Rans_q']['authority']
    if bad=='wrong_relation':v['datasets']['budget']['relationships'][0]['target_fields']=['full']
    elif bad=='wrong_actual_header':auth['evidence'][0]['quote']='不是实际表头'
    elif bad=='wrong_source':auth['evidence'][1]['quote']='业务短码取工作单C列（《other.xlsx》Sheet1）'
    elif bad=='no_original_rule':r['R51:1']['quote']='另一条不同的规则'
    elif bad=='negative':
        answer='按《规则.md》“业务短码与供应商登记名”，不按预算A列对应工作单C列。'
        auth['value']=answer;r['Rans_q:1']['quote']=answer;c.blocks['Rans_q']['text']=answer
    elif bad=='ambiguous':v['datasets']['budget']['relationships'].append(deepcopy(v['datasets']['budget']['relationships'][0]))
    elif bad=='wrong_owner':auth['owner']='hold_policy'
    elif bad=='unverified':auth['evidence'][0]['ok']=False
    old=deepcopy(v)
    assert not attach_confirmed_existing_relationships(c,s,v,r) and old==v
