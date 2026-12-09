"""Physical-source recipient proofs, independent of any production awards."""
from copy import deepcopy
from decimal import Decimal as D

import pytest
from hypothesis import given, strategies as st

from bonus_agent.adaptive_primary import DIRECT, apply_primary_contract, direct_primary_recipient_contract
from bonus_agent.adaptive_role_matrix import recognize_native_recipients, recipient_worked_examples,proven_existing_native_roster


def test_missing_physical_share_projection_preserves_real_nonempty_zero_and_blank_and_approved_basis():
    from copy import deepcopy
    from decimal import Decimal
    from bonus_agent.adaptive_role_matrix import complete_physical_single_role_pairs
    from bonus_agent.adaptive_sources import read_datasets
    from bonus_agent.commission_sources import Catalog,Sheet
    c=Catalog([]);c.sheets={'S1':Sheet('S1','本期名单.xlsx','名单',[('月份','订单号','工程负责人','个人份额','审核员','个人份额'),
            ('202701','a','甲','35%','丁','100%'),('202701','b','乙','0%','丁','100%'),('202701','c','丙',None,'丁','100%')])}
    keys={'m':{'kind':'month','nullable':False},'order':{'kind':'id','nullable':False}}
    ds={'official':{'label':'已经审核的名单键与姓名视图','purpose':'lookup','fields':{**keys,'design':{'kind':'text','nullable':True},
        'reviewer':{'kind':'text','nullable':True},'review_share':{'kind':'ratio','nullable':True,'unit':'raw'}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'m':'A','order':'B','design':'C','reviewer':'E','review_share':'F'}}],
        'grain':{'kind':'unique','keys':['m','order'],'duplicates':'error'},'rules':['R1']}}
    matrix={'rows':{'design':{'source_label':'工程负责人'},'review':{'source_label':'审核员'}}}
    rules={'R1':{'phase':'roster','quote':'按项目匹配工程负责人和审核员名单，按《本期名单.xlsx》C列姓名与D列比例实际分配。'},
           'R2':{'phase':'roster','quote':'分配比例为空值时，指定100%。'},'R3':{'phase':'roster','quote':'角色为空时归为未分配。'}}
    basis={'key_fields':['m','order'],'projects':{k:{'key_values':{'m':'202701','order':k}} for k in ('a','b','c')}}
    before=deepcopy(ds);new,proof=complete_physical_single_role_pairs(c,matrix,rules,ds,basis,period='202701');assert ds==before and len(new)==1
    name,spec=next(iter(new.items()));p=proof[name];assert p['matched_exactly_once']==3 and len(p['actual_role_pairs'])==1
    pair=p['actual_role_pairs'][0];assert pair['name_column']=='C' and pair['share_column']=='D' and pair['explicit_nonempty_share_cells']==2
    assert spec['sources'][0]['columns']=={'m':'A','order':'B','design':'C','actual_share_D':'D'}
    values=read_datasets(c,new,period='202701',owner='roster')[0][name].rows
    assert [r.values['actual_share_D'] for r in values]==[Decimal('.35'),Decimal(0),None]
    actual=recognize_native_recipients(c,matrix,rules,{**ds,**new},basis,period='202701')
    assert actual['design']['recipients']['dataset']==name and actual['design']['recipients']['pairs']==[{'name':'design','share':'actual_share_D'}]
    assert actual['review']['recipients']['dataset']=='official'
    # An old invalid model patch must not crash optional cross-dataset
    # recognition when a newly proven projection is also present.
    from bonus_agent.adaptive_sources import validate_dataset_container_shapes
    from bonus_core.engine.adaptive import ProgramError
    malformed={**deepcopy(ds['official']),'grain':['not a grain object']}
    import pytest
    with pytest.raises(ProgramError,match='数据粒度'):validate_dataset_container_shapes({**new,'bad':malformed},owner='roster')
    assert recognize_native_recipients(c,matrix,rules,{**ds,**new,'bad':malformed},basis,period='202701')==actual
    assert complete_physical_single_role_pairs(c,matrix,rules,{**ds,**new},basis,period='202701')==({},{})
    # Never infer bare numeric unit/role identity, resolve duplicate rows,
    # or choose between competing roster views using a desired total.
    assert complete_physical_single_role_pairs(c,matrix,{k:v for k,v in rules.items() if k!='R1'},ds,basis,period='202701')==({},{})
    assert complete_physical_single_role_pairs(c,matrix,rules,{**ds,'another':deepcopy(ds['official'])},basis,period='202701')==({},{})
    original=c.sheets['S1'];rows=original.rows
    for variant in ([rows[0],('202701','a','甲',35,'丁','100%'),*rows[2:]], [*rows,rows[1]], rows[:-1]):
        c.sheets['S1']=Sheet('S1','本期名单.xlsx','名单',variant)
        assert complete_physical_single_role_pairs(c,matrix,rules,ds,basis,period='202701')==({},{})
    c.sheets['S1']=original
    # The current original may designate the roster by its unique literal
    # title rather than spelling out the file extension/column letters.
    c.sheets['S1']=Sheet('S1','本月-工程人员分配名单与比例.xlsx','名单',rows)
    title_rules={**rules,'R1':{**rules['R1'],'quote':'工程人员分配名单与比例：按项目匹配工程负责人和审核员名单，按实际比例分配。'}}
    named,proven=complete_physical_single_role_pairs(c,matrix,title_rules,ds,basis,period='202701')
    assert named and next(iter(proven.values()))['actual_role_pairs'][0]['actual_source_authority']['unique_literal_source_title']
    c.sheets['S2']=Sheet('S2','另一版本-工程人员分配名单与比例.xlsx','名单',rows)
    assert complete_physical_single_role_pairs(c,matrix,title_rules,ds,basis,period='202701')==({},{})
from bonus_agent.adaptive_sources import compile_inputs,read_datasets
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_core.engine.adaptive import CalculationProgram, ProgramError


def dataset(sheet, key, fields, columns, kind='unique'):
    return {'label':sheet,'fields':fields,'sources':[{'sheet':sheet,'header_row':1,'columns':columns}],
            'grain':{'kind':kind,'keys':[key],'duplicates':'error','rules':[]},'rules':[]}


def field(kind, nullable=False):
    return {'kind':kind,'nullable':nullable}


def program(catalog, datasets, main, ident, amount):
    plan={'population':{'dataset':main,'keys':[ident],'where':True,'rules':[]},
          'metrics':{'base':{'label':'基础金额','rules':[],'expr':{'query':{'dataset':'$project','aggregate':'sum',
              'value':{'field':amount},'match':{},'empty':'error','nulls':'error'}}}},
          'funding':{'total':'base','payable':'base','alloc':'base','destinations':{},
                     'labels':{'total':'总额','alloc':'分配'},'summary_digits':2,'rules':[]}}
    p=CalculationProgram(compile_inputs(catalog,datasets,{}, {},period='202701'),plan,'2027-01')
    return p, p.basis(), plan


def wide_fixture():
    c=Catalog([])
    c.sheets['S1']=Sheet('S1','base.csv','base',[('任务编号','金额'),('A',100),('B',200),('C',300)])
    c.sheets['S2']=Sheet('S2','recipient_test.xlsx','staff',[
        ('任务编号','设计组1','设计组2','角色分配比例'),('A','甲',None,None),('B','不采用','也不采用','乙25%，丙75%'),('C',None,None,None)])
    ds={'base':dataset('S1','item',{'item':field('id'),'amount':field('money')},{'item':'A','amount':'B'}),
        'staff':dataset('S2','item',{'item':field('id'),'a':field('text',True),'b':field('text',True),'shares':field('text',True)},
                        {'item':'A','a':'B','b':'C','shares':'D'},'detail')}
    rules={'D':{'quote':'名单分配比例为空值时，指定该角色分配比例为100%'},
           'P':{'quote':'角色为空时，记录为角色未分配。'},'M':{'quote':'按项目匹配角色名单。'},
           'W':{'quote':'《recipient_test.xlsx》设计组：D列有文字时按D列姓名及比例，D列为空时按B/C中的现有姓名（单一姓名100%）；多个不同姓名且无比例时不能猜测。'}}
    matrix={'rows':{'design':{'source_label':'设计组'}}}
    return c,ds,rules,matrix


def test_detail_wide_grain_is_proven_from_actual_rows_and_role_specific_priority():
    c,ds,rules,matrix=wide_fixture();p,b,_=program(c,ds,'base','item','amount')
    recognized=recognize_native_recipients(c,matrix,rules,ds,b,period='202701',actual_data=p.inputs.datasets)
    assert recognized==recognize_native_recipients(c,matrix,rules,ds,b,period='202701')
    role=recognized['design'];proof=role['actual_wide_key_uniqueness'];spec=role['recipients']
    assert ds['staff']['grain']['kind']=='detail' and proof['matched_physical_rows']==proof['matched_projects']==3
    assert role['sources'][0]['actual_text_priority_rules']=={'W':rules['W']['quote']}
    assert spec['pairs']==[{'name':'a'},{'name':'b'}] and spec['text_share']=='shares'
    result=p.settlement({'roles':{'design':{'label':'设计组','rate':1,'rules':[],'recipients':spec}},
        'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]},b)
    assert {r['name']:r['amount'] for r in result['people']}=={'甲':D(100),'乙':D(50),'丙':D(150),'设计组未分配':D(300)}


@pytest.mark.parametrize('change',['missing','different_column','negated','different_file'])
def test_multi_name_precedence_needs_actual_matching_positive_rule(change):
    c,ds,rules,matrix=wide_fixture();_,b,_=program(c,ds,'base','item','amount')
    if change=='missing':rules.pop('W')
    if change=='different_column':rules['W']['quote']=rules['W']['quote'].replace('B/C','B/E')
    if change=='negated':rules['W']['quote']=rules['W']['quote'].replace('时按D','时不按D')
    if change=='different_file':rules['W']['quote']=rules['W']['quote'].replace('recipient_test.xlsx','other.xlsx')
    for kind in ('detail','unique'):
        ds['staff']['grain']['kind']=kind
        assert recognize_native_recipients(c,matrix,rules,ds,b,period='202701') is None


def test_detail_wide_does_not_hide_duplicate_or_scalar_or_guess_two_fallback_names():
    c,ds,rules,matrix=wide_fixture();_,b,_=program(c,ds,'base','item','amount')
    c.sheets['S2'].rows.append(('A','另外一个人',None,None))
    assert recognize_native_recipients(c,matrix,rules,ds,b,period='202701') is None
    c.sheets['S2'].rows.pop()
    ds['staff']['grain']['duplicates']='identical'
    assert recognize_native_recipients(c,matrix,rules,ds,b,period='202701') is None
    ds['staff']['grain']['duplicates']='error'
    c.sheets['S2'].rows[2]=('B','甲','乙',.5)
    assert recognize_native_recipients(c,matrix,rules,ds,b,period='202701') is None
    c.sheets['S2'].rows[2]=('B','甲','乙',None)
    p,b,_=program(c,ds,'base','item','amount')
    spec=recognize_native_recipients(c,matrix,rules,ds,b,period='202701')['design']['recipients']
    with pytest.raises(ProgramError,match='不能猜测'):
        p.settlement({'roles':{'design':{'label':'设计组','rate':1,'rules':[],'recipients':spec}},
            'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]},b)


@pytest.mark.parametrize('change',['none','duplicate','missing','other_grain','different_names'])
def test_current_wide_roster_grain_only_promotes_actual_complete_unique_matching(change):
    from bonus_agent.adaptive_role_matrix import prove_current_native_roster_grains
    c,ds,rules,matrix=wide_fixture()
    _,basis,_=program(c,{'base':ds['base']},'base','item','amount')
    candidate=deepcopy(ds['staff']);candidate['grain'].update(keys=[],duplicates='identical')
    if change=='duplicate':c.sheets['S2'].rows.append(('A','甲',None,None))
    if change=='missing':c.sheets['S2'].rows.pop()
    if change=='other_grain':candidate['grain']['duplicates']='sum'
    if change=='different_names':rules.pop('W') # actual conflicting named text has no authority
    new={'staff':candidate};before=deepcopy(new)
    actual=prove_current_native_roster_grains(c,matrix,rules,{'base':ds['base']},new,basis,period='202701')
    if change=='none':
        assert actual['staff']['matched_exactly_once']==3 and actual['staff']['actual_project_count']==3
        assert actual['staff']['proof_applies_only_to_current_actual_rows'] and actual['staff']['independent_review_still_required']
        assert candidate['grain']=={'kind':'unique','keys':['item'],'duplicates':'error','rules':[]}
        assert {k:v for k,v in candidate.items() if k!='grain'}=={k:v for k,v in before['staff'].items() if k!='grain'}
    else:
        assert not actual and new==before


def test_current_named_share_equivalence_reuses_actual_wide_source_without_inventing_priority():
    c,ds,rules,matrix=wide_fixture();rules.pop('W');ds['staff']['grain']['kind']='unique'
    c.sheets['S2'].rows[2]=('B','乙','丙','乙25%，丙75%')
    p,b,_=program(c,ds,'base','item','amount')
    inventory={'sheets':{sid:{'kind':'data'} for sid in c.sheets}}
    reuse=proven_existing_native_roster(c,matrix,rules,ds,b,inventory,period='202701',actual_data=p.inputs.datasets)
    assert reuse['actual_existing_datasets']['staff']['matched_exactly_once']==3 and reuse['source_mapping_only']
    assert reuse==proven_existing_native_roster(c,matrix,rules,ds,b,inventory,period='202701')
    assert recognize_native_recipients(c,matrix,rules,ds,b,period='202701') is None  # frozen older proof policy
    recognized=recognize_native_recipients(c,matrix,rules,ds,b,period='202701',actual_data=p.inputs.datasets,allow_current_text_equivalence=True)
    assert recognized==recognize_native_recipients(c,matrix,rules,ds,b,period='202701',allow_current_text_equivalence=True)
    source=recognized['design']['sources'][0];proof=source['actual_text_equivalence']
    assert proof['actual_projects']==3 and proof['named_text_rows']==1 and proof['blank_single_name_rows']==1 and proof['blank_empty_name_rows']==1
    assert proof['actual_conflict_count']==0 and proof['does_not_authorize_future_conflicts'] and 'actual_text_priority_rules' not in source
    spec=recognized['design']['recipients'];settled=p.settlement({'roles':{'design':{'label':'设计组','rate':1,'rules':[],'recipients':spec}},
        'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]},b)
    assert {r['name']:r['amount'] for r in settled['people']}=={'甲':D(100),'乙':D(50),'丙':D(150),'设计组未分配':D(300)}
    extra=deepcopy(inventory);extra['sheets']['S3']={'kind':'data'}
    assert proven_existing_native_roster(c,matrix,rules,ds,b,extra,period='202701') is None
    contrary={**rules,'other':{'quote':'设计组D列的文字比例不使用，以B/C姓名列为准。'}}
    assert recognize_native_recipients(c,matrix,contrary,ds,b,period='202701',allow_current_text_equivalence=True) is None


@pytest.mark.parametrize('change,reason',[
    ('different_names','named_text_and_name_columns_disagree'),('no_shares','multiple_names_without_shares'),('duplicate','duplicate_recipient_identity')])
def test_current_named_share_conflict_is_evidence_not_automatic_priority(change,reason):
    c,ds,rules,matrix=wide_fixture();rules.pop('W');ds['staff']['grain']['kind']='unique'
    if change=='no_shares':c.sheets['S2'].rows[2]=('B','乙','丙',None)
    if change=='duplicate':c.sheets['S2'].rows[2]=('B','乙','丙','乙25%，乙75%')
    p,b,_=program(c,ds,'base','item','amount');conflicts=[]
    assert recognize_native_recipients(c,matrix,rules,ds,b,period='202701',actual_data=p.inputs.datasets,allow_current_text_equivalence=True,text_conflicts=conflicts) is None
    assert conflicts[0]['actual_evidence']['actual_conflict_reasons']=={reason:1}
    assert conflicts[0]['actual_evidence']['actual_conflict_examples'][0]['key']==['B']
    assert conflicts[0]['name_columns']==['B','C'] and conflicts[0]['share_column']=='D'


def test_invalid_structural_constant_reports_the_actual_source_field_and_header():
    c=Catalog([]);c.sheets['S1']=Sheet('S1','staff.xlsx','current',[('任务编号','设计组'),('A','甲')])
    ds={'roster':dataset('S1','item',{'item':field('id'),'person':field('text'),'role':field('text')},{'item':'A','person':'B'})}
    ds['roster']['sources'][0]['constants']={'role':'设计组'}
    with pytest.raises(ProgramError) as err:read_datasets(c,ds,period='202701',owner='roster')
    e=err.value;assert e.dataset=='roster' and e.owner=='roster' and e.details['failure_code']=='source_constant_binding'
    assert e.details['field']=='role' and e.details['actual_constant']=='设计组' and e.details['actual_physical_headers']['B']=='设计组'


@pytest.mark.parametrize('mapping_kind',['existing_physical','reviewed_context','reviewed_empty_context'])
def test_completed_native_roster_retention_requires_exact_mapping_and_receipts(mapping_kind):
    """A later reporting failure must not discard a complete recipient contract."""
    from bonus_agent.commission_chain import ADAPTIVE_MODE, basis_contract_digest, retained_complete_roster
    from bonus_agent.commission_revision import receipt_token
    from bonus_agent.recovery import fingerprint
    c,ds,rules,matrix=wide_fixture();rules.pop('W');ds['staff']['grain']['kind']='unique'
    c.sheets['S2'].rows[2]=('B','乙','丙','乙25%，丙75%')
    p,b,_=program(c,ds,'base','item','amount')
    native={'scope':{'roles':{'design':{'label':'设计组'}}},'binding':{'selectors':[]},'unit_contract_version':'role_units_v1',
            'recipient_sources':recognize_native_recipients(c,matrix,rules,ds,b,period='202701',allow_current_text_equivalence=True)}
    actual=p.settlement({'roles':{'design':{'label':'设计组','rate':1,'rules':[],'recipients':native['recipient_sources']['design']['recipients']}},
        'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[]},b)
    contract={'datasets':{},'native_matrix':native,'rounding':{'when':'after_sum','digits':2,'rules':[]},'rules':[],'formula_bindings':{}}
    mapping={'datasets':{}}
    if mapping_kind=='existing_physical':
        native['existing_mapping_proof']=proven_existing_native_roster(c,matrix,rules,ds,b,{'sheets':{sid:{'kind':'data'} for sid in c.sheets}},period='202701')
        assert native['existing_mapping_proof']
    elif mapping_kind=='reviewed_context':
        contract['context_sources']={'S3':{'covered_by':['staff'],'rule_ids':['M'],'reason':'独立模型已审核的辅助来源'}}
        mapping['context_sources']=deepcopy(contract['context_sources'])
    else:mapping['context_sources']={}
    specs={'adaptive/roster/mapping':mapping,'adaptive/roster/native_scope':native['scope'],
           'adaptive/roster/native_matrix_binding':native['binding'],'adaptive/roster/native_recipient_sources':native['recipient_sources'],
           'roster':{k:contract[k] for k in ('rounding','rules','formula_bindings')}}
    reviewer='independent-test-reviewer'
    receipts={k:{'status':'PASS','output':fingerprint(v),'reviewer':reviewer if k in ('adaptive/roster/mapping','adaptive/roster/native_scope') else '程序'} for k,v in specs.items()}
    if mapping_kind=='existing_physical':
        receipts['adaptive/roster/mapping'].update(reviewer='程序',inputs=fingerprint(native['existing_mapping_proof']),confidence='deterministic_existing_roster_mapping')
    s={'mode':ADAPTIVE_MODE,'identity':'new-fixture','files':{},'period':'202701','basis_digest':fingerprint(b),'confirmation_version':2,
       'adaptive_roster_contract':contract,'node_receipts':{'roster':{'status':'PASS'},'settlement':{'status':'PASS','result_digest':fingerprint(actual)}},
       'events':[{'node':'settlement','status':'PASS','result':actual}],'specs':specs,'receipts':receipts}
    s['approval']={'identity':s['identity'],'digest':s['basis_digest'],'contract':basis_contract_digest(s),'token':receipt_token(s)}
    retained=retained_complete_roster(s,reviewer)
    assert retained and retained['contract']==contract and retained['specs']['adaptive/roster/mapping']==mapping
    different=deepcopy(s);different['specs']['adaptive/roster/mapping']['datasets']['unverified']={}
    different['receipts']['adaptive/roster/mapping']['output']=fingerprint(different['specs']['adaptive/roster/mapping'])
    assert retained_complete_roster(different,reviewer) is None
    different=deepcopy(s);different['receipts']['adaptive/roster/native_scope']['reviewer']='程序'
    assert retained_complete_roster(different,reviewer) is None
    different=deepcopy(s);different['approval']['token']='different'
    assert retained_complete_roster(different,reviewer) is None
    different=deepcopy(s);different['receipts']['adaptive/roster/mapping']['reviewer']='unknown'
    assert retained_complete_roster(different,reviewer) is None
    if mapping_kind=='existing_physical':
        different=deepcopy(s);different['adaptive_roster_contract']['native_matrix']['existing_mapping_proof']['actual_existing_datasets']['staff']['actual_projects']=999
        assert retained_complete_roster(different,reviewer) is None
    else:
        different=deepcopy(s);different['specs']['adaptive/roster/mapping']['context_sources']={'S99':{}}
        different['receipts']['adaptive/roster/mapping']['output']=fingerprint(different['specs']['adaptive/roster/mapping'])
        assert retained_complete_roster(different,reviewer) is None


def direct_fixture():
    c=Catalog([]);c.sheets['S1']=Sheet('S1','awards.csv','people',[
        ('Staff Name','ID','本期应付'),('Same name','X1',10.34),('Same name','X2',16.78),('Zero','X3',0)])
    ds={'current':dataset('S1','identity',{'display':field('text'),'identity':field('id'),'paid':field('money')},
                         {'display':'A','identity':'B','paid':'C'})}
    p,b,plan=program(c,ds,'current','identity','paid')
    clauses={'ind':'逐名职员分别核算。','pool':'没有共享奖金池。','handoff':'应付款项直接记入本人账户。',
             'all':'本期所有人员均保留，含零额。','net':'实际支付=ROUND(未支付余额,2)'}
    units={k:{'file':'new.md','where':k,'text':v} for k,v in clauses.items()}
    decision={'mode':DIRECT,'reason':'按实际人员逐名计算，不分池。','evidence':{
        k:[{'unit':uid,'quote':clauses[uid]}] for k,uid in zip(('independent','no_pool','handoff','include_all','final_payable'),clauses)}}
    b['primary_grain_proof']=apply_primary_contract(units,decision)
    ob={'H':{'unit':'handoff','quote':clauses['handoff'],'phase':'roster','operation':'assignment','formula':None}}
    return c,ds,p,b,{'parts':{'scope_mapping':{'population':plan['population']}}},ob


def test_direct_primary_identity_uses_physical_name_and_id_without_extra_share():
    c,ds,p,b,saved,ob=direct_fixture();compiled=direct_primary_recipient_contract(c,saved,b,ob,ds)
    spec=compiled['roster']['roles']['source_primary_recipient']['recipients']
    assert spec['pairs']==[{'name':'display','id':'identity'}] and spec['default_share']==1
    assert compiled['proof']['actual_sources'][0]['name']['header']=='Staff Name'
    assert compiled['roster']['person_program_required'] is False
    s=p.settlement({k:compiled['roster'][k] for k in ('roles','rounding','rules')},b)
    assert [(x['id'],x['amount']) for x in s['people']]==[('X1',D('10.34')),('X2',D('16.78')),('X3',D(0))]
    assert s['pending']==s['residual']==0 and s['allocated']==D('27.12')


@pytest.mark.parametrize('change',['additional_rule','wrong_quote','ambiguous_name','wrong_grain','missing_proof','same_physical_column'])
def test_direct_primary_identity_falls_back_for_unproved_assignment(change):
    c,ds,_,b,saved,ob=direct_fixture()
    if change=='additional_rule':ob['other']={'unit':'other','quote':'按考评再调整人员金额','phase':'roster','operation':'calculation'}
    if change=='wrong_quote':ob['H']['quote']='金额归给上级'
    if change=='ambiguous_name':
        c.sheets['S1'].rows[0]+= ('Employee Name',)
        ds['current']['fields']['alias']=field('text');ds['current']['sources'][0]['columns']['alias']='D'
    if change=='wrong_grain':ds['current']['grain']['kind']='detail'
    if change=='missing_proof':b['primary_grain_proof'].pop('no_pool')
    if change=='same_physical_column':ds['current']['sources'][0]['columns']['display']='B'
    assert direct_primary_recipient_contract(c,saved,b,ob,ds) is None


def illustrative(base, rate, share, stated):
    formula=f'{base}*{rate}%*{share}%={stated}元'
    return {'R':{'phase':'roster','formula':formula,'quote':'实际金额按角色比例与个人份额相乘。通用示例：'+formula+'。该例仅作公式示意，不是本期金额。'}}


@given(st.integers(-100_000,100_000),st.integers(0,100),st.integers(0,100))
def test_nonoperative_worked_example_recomputes_any_signed_actual_values(cents,rate,share):
    base=D(cents)/100;exact=base*D(rate)/100*D(share)/100
    result=recipient_worked_examples(illustrative(format(base,'f'),rate,share,format(exact,'f')))['R']
    assert D(result['example']['calculated'])==exact
    assert [x['ref'] for x in result['engine_expression']['args']]==['@alloc','@role_rate','@share']


def test_wrong_example_must_not_change_production_formula_and_real_formula_is_not_ignored():
    wrong=illustrative(80,50,25,11)
    with pytest.raises(ProgramError,match='示例金额'):
        recipient_worked_examples(wrong)
    actual=illustrative(80,50,25,10);actual['R']['quote']=actual['R']['quote'].replace('。该例仅作公式示意，不是本期金额。','。')
    assert not recipient_worked_examples(actual)
    actual=illustrative(80,50,25,10);actual['R']['quote']=actual['R']['quote'].replace('实际金额按角色比例与个人份额相乘。','')
    assert not recipient_worked_examples(actual)
