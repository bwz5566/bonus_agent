from copy import deepcopy
from types import SimpleNamespace
from pathlib import Path

import pytest
from openpyxl import Workbook

from bonus_agent import case
from bonus_agent.adaptive_debt_list import registered_list_membership_contract, _registered_policy
from bonus_agent.adaptive_paired_category import actual_paired_source_contracts
from bonus_agent.adaptive_rules import literal_branch_pair
from bonus_agent.commission_sources import Catalog
from bonus_agent.registered_confirmations import verify_registrations
from bonus_core.data.period import Period


@pytest.fixture
def actual(tmp_path):
    path=tmp_path/'orders.xlsx';doc=tmp_path/'finance.md'
    policy='- 欠款按本批欠款清单标记冻结，包括标注“尚有部分未回款”的记录。财务原答复：“按欠款清单冻结，尚有部分未回款也冻结”。'
    doc.write_text(policy,encoding='utf8')
    wb=Workbook();main=wb.active;main.title='main';main.append(['月份','订单号','金额'])
    for row in [('202704','A',100),('202704','B',200),('202704','C',300),('202703','C',700)]:main.append(row)
    sheet=wb.create_sheet('list');sheet.append(['月份','订单号','未回款','项目存在未回款，整个项目冻结奖金发放'])
    for row in [('202704','B','尚有部分未回款'),('202704','C','未回款'),('202703','A','历史其他状态')]:sheet.append(row)
    wb.save(path)
    cat=Catalog([path,doc]);hashes=case.fingerprint([path,doc]);org={'organization':'甲部门','award':'销售奖'}
    registration={doc.name:{'period':'202704','material_hashes':{path.name:hashes[path.name]},'guide_name':None,
                           'document_sha256':hashes[doc.name],'business_scope':org}}
    cat.registered_confirmation_proofs=verify_registrations(registration,hashes,[path.name],'202704',org)
    ms=next(s for s in cat.sheets.values() if s.name=='main');ls=next(s for s in cat.sheets.values() if s.name=='list')
    prim={'fields':{'m':{'kind':'month'},'ord':{'kind':'id'}},'sources':[{'sheet':ms.id,'header_row':1,'columns':{'m':'A','ord':'B'}}]}
    ref={'fields':{'ref_m':{'kind':'month'},'ref_id':{'kind':'id'},'state':{'kind':'text'}},
         'sources':[{'sheet':ls.id,'header_row':1,'columns':{'ref_m':'A','ref_id':'B','state':'C'}}],
         'grain':{'kind':'unique','keys':['ref_m','ref_id']},'rules':[]}
    scope={'population':{'dataset':'orders','keys':['m','ord']},'datasets':{'orders':prim}}
    datasets={'orders':prim,'finance_list':ref}
    rules={'R':{'quote':policy,'source':{'file':doc.name,'where':'第1行'},'phase':'hold_policy'},
           'L':{'quote':sheet['D1'].value,'source':{'file':path.name,'where':'list!D1'},'phase':'hold_policy'}}
    groups={(ms.literal(r,1),ms.literal(r,2)):[SimpleNamespace(values={})] for r in (2,3,4)}
    rows=[SimpleNamespace(values={'ref_m':ls.literal(r,1),'ref_id':ls.literal(r,2),'state':ls.literal(r,3)}) for r in (2,3,4)]
    prog=SimpleNamespace(period=Period.parse('202704'),prepare_population=lambda:(groups,{}),
                         inputs=SimpleNamespace(datasets={'finance_list':SimpleNamespace(rows=rows)}))
    return SimpleNamespace(cat=cat,scope=scope,datasets=datasets,rules=rules,prog=prog,rows=rows,doc=doc)


def prove(f,target=('202704','A')):
    return registered_list_membership_contract(f.cat,f.scope,f.datasets,f.rules,f.prog,target_key=target)


def test_absent_list_row_is_not_unrecognized_payment_state(actual):
    proof=prove(actual)
    assert proof['actual_list_rows']==2 and proof['actual_objects']==3 and proof['matched_objects']==2
    assert proof['actual_target']=={'key':['202704','A'],'in_actual_population':True,'matching_list_rows':0,'matched_list_status':None}
    assert proof['actual_current_list_status_counts']=={'尚有部分未回款':1,'未回款':1}
    found=prove(actual,('202704','B'))
    assert found['actual_target']['matching_list_rows']==1 and found['actual_target']['matched_list_status']=='尚有部分未回款'
    # Member proof must authorize the exact, complete-key query used in
    # both original funding branches, not a conveniently named Boolean.
    pair=literal_branch_pair('项目存在未回款，冻结金额=总额；项目全部已回款，冻结金额=总额*(1-系数)')
    assert pair
    mid='member'
    m={mid:{'type':'bool','expr':{'op':'gt','args':[{'query':{'dataset':'finance_list','aggregate':'count',
       'match':proof['complete_physical_match'],'empty':'zero','nulls':'ignore'}},0]},'rules':['R']}}
    physical=actual_paired_source_contracts(actual.cat,actual.scope,actual.datasets,m,{'F':pair},actual.rules,actual.prog,registered_list_membership=True)
    assert physical['F']['membership']['authority_proved']
    assert not physical['F']['membership']['closed_list_explicit']
    assert physical['F']['membership']['registered_list_membership']['matched_objects']==2
    assert not actual_paired_source_contracts(actual.cat,actual.scope,actual.datasets,m,{'F':pair},actual.rules,actual.prog)
    m[mid]['expr']['args'][0]['query']['match'].pop('ref_m')
    assert not actual_paired_source_contracts(actual.cat,actual.scope,actual.datasets,m,{'F':pair},actual.rules,actual.prog,registered_list_membership=True)


@pytest.mark.parametrize('status',[None,'已回款','待核实','另一部分回款',''])
def test_actual_unknown_status_is_not_silently_marked_frozen(actual,status):
    actual.rows[0].values['state']=status
    assert prove(actual) is None


def test_unregistered_changed_source_and_conflicting_actual_rule_are_not_authority(actual):
    assert prove(actual)
    receipt=actual.cat.registered_confirmation_proofs
    actual.cat.registered_confirmation_proofs={}
    assert prove(actual) is None
    actual.cat.registered_confirmation_proofs=receipt
    actual.rules['exception']={'quote':'欠款尾款未到期不冻结','source':{'file':'another.md','where':'第1行'}}
    assert prove(actual) is None
    actual.rules.pop('exception')
    actual.doc.write_text('改变本批实际原文',encoding='utf8')
    assert prove(actual) is None


def test_no_new_financial_decision_or_duplicate_list_rows(actual):
    assert _registered_policy(actual.rules['R']['quote'])
    assert not _registered_policy('按本批欠款清单标记冻结。')
    assert not _registered_policy(actual.rules['R']['quote']+' 未到期欠款豁免冻结。')
    actual.rows.append(deepcopy(actual.rows[0]))
    assert prove(actual) is None
