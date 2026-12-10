"""Actual raw report fields need their own same-row source proof, not a money alias."""
from copy import deepcopy
from decimal import Decimal as D

import pytest
from hypothesis import given, settings, strategies as st
from openpyxl import load_workbook

from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.adaptive_report_contract import derive_report_requirements, enforce_report_requirements
from bonus_agent.adaptive_report_layout import report_plan, normalize_aliases, build_report_layout
from bonus_agent.adaptive_export import validate_layout, write_adaptive_workbook
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import CalculationProgram, ProgramError


def make(rows, *, duplicate_header=False, other_source=False):
    headers=('期间','业务号','计奖基数','物流属性','结算币别','实际换算比')
    if duplicate_header:headers=(*headers,'物流属性')
    c=Catalog([])
    c.sheets={'S1':Sheet('S1','orders.xlsx','records',[headers,*[(*r,'另一个') if duplicate_header else r for r in rows]])}
    if other_source:c.sheets['S2']=Sheet('S2','other.xlsx','records',[headers,*rows])
    def source(sheet,columns):
        return {'sheet':sheet,'header_row':1,'columns':columns}
    def ds(label,types,columns,sheet='S1'):
        return {'label':label,'fields':{k:{'kind':v,'nullable':False} for k,v in types.items()},
                'sources':[source(sheet,columns)],'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    common={'period':'month','obj':'id','value':'money'}
    cols={'period':'A','obj':'B','value':'C'}
    datasets={'main':ds('主集合',common,cols),
              'rows':ds('物理明细',{**common,'tag':'text','ccy':'text','factor':'number'},
                        {**cols,'tag':'D','ccy':'E','factor':'F'},'S2' if other_source else 'S1')}
    pop={'dataset':'main','keys':['period','obj'],'where':{'op':'and','args':[
        {'op':'in_period','args':[{'field':'period'}]},{'op':'ne','args':[{'field':'value'},0]}]},'rules':[]}
    metrics={'amount':{'label':'奖金总额','expr':{'query':{'dataset':'$project','aggregate':'sum','match':{},
         'value':{'field':'value'},'empty':'error','nulls':'error'}},'type':'number','rules':[]}}
    funding={'total':'amount','payable':'amount','alloc':'amount','destinations':{},
             'labels':{'total':'奖金总额','alloc':'可分金额'},'summary_digits':2,'rules':[]}
    prog=CalculationProgram(compile_inputs(c,datasets,{}, {},period='2027-03'),
        {'population':pop,'metrics':metrics,'funding':funding},'2027-03')
    b=prog.basis();scope={'population':pop,'datasets':datasets}
    rules={'R1:1':{'phase':'export','quote':'原始列：业务号、物流属性、结算币、实际换算比、奖金总额。',
                   'source':{'file':'report.md','where':'第1行'}}}
    return c,prog,b,metrics,scope,rules


def requirements(c,p,b,metrics,scope,rules):
    data={};req=derive_report_requirements(rules,b,None,metrics,scope,'2027-03',program=p,catalog=c,projection_values=data)
    return req,data


@given(st.text(alphabet='ABCXYZ0123456789',min_size=1,max_size=6),
       st.integers(-100,100).filter(lambda x:x!=0),
       st.integers(1,999))
@settings(max_examples=30,deadline=None)
def test_projection_follows_every_actual_eligible_row_not_aggregate_or_excluded_value(tag,amount,rate):
    rows=[('202703','A',amount,tag,'CUR',rate),('202703','A',2,tag,'CUR',rate),
          ('202703','A',0,'different','OTHER',rate+1),('202702','A',99,'outside','OTHER',rate+2),
          ('202703','B',5,tag+'other','ALT',rate+2)]
    c,p,b,m,scope,r=make(rows);before=fingerprint(b);req,values=requirements(c,p,b,m,scope,r)
    assert {x['label'] for x in req['source_projections']}=={'物流属性','结算币','实际换算比'}
    for item in req['source_projections']:
        v=values[item['source']['projection']]
        a=next(k for k,x in b['projects'].items() if x['key_values']['obj']=='A')
        expected={'物流属性':tag,'结算币':'CUR','实际换算比':D(rate)}[item['label']]
        assert v[a]['value']==expected and len(v[a]['cells'])==2
        assert all(row['cell'].endswith(('2','3')) for row in v[a]['cells'])
        assert item['project_count']==2 and item['physical_rows']==3
    assert fingerprint(b)==before


def test_ambiguous_multivalue_or_different_physical_table_never_proves_single_value():
    rows=[('202703','A',2,'north','CUR',2),('202703','A',3,'south','CUR',2)]
    c,p,b,m,scope,r=make(rows);req,values=requirements(c,p,b,m,scope,r)
    assert {x['label'] for x in req['source_projections']}=={'结算币','实际换算比'}
    c,p,b,m,scope,r=make(rows,duplicate_header=True);req,_=requirements(c,p,b,m,scope,r)
    assert '物流属性' not in {x['label'] for x in req['source_projections']}
    c,p,b,m,scope,r=make(rows,other_source=True);req,data=requirements(c,p,b,m,scope,r)
    assert not data and 'source_projections' not in req


def test_source_projection_not_monetary_or_model_owned_and_export_recovers_original_cells(tmp_path):
    rows=[('202703','A',2,'north','CUR',2),('202703','A',3,'north','CUR',2),
          ('202703','A',0,'different','ALT',99)]
    c,p,b,m,scope,r=make(rows);before=fingerprint(b);req,values=requirements(c,p,b,m,scope,r)
    assert not derive_report_requirements(r,b,None,m,scope,'2027-03').get('source_projections')
    # The actual observed bad alias proposed a financial scalar for a raw
    # text/numeric field. It is now removed from the editable aliases.
    plan=report_plan(r,verified_displays=req['source_projections'])
    bad={'aliases':{'业务号':{'key':'obj'},'物流属性':{'ref':'amount'},'结算币':{'ref':'amount'},
                    '实际换算比':{'ref':'amount'},'奖金总额':{'ref':'amount'}}}
    aliases=normalize_aliases(bad,plan,b,requirements=req)
    assert set(aliases)=={'业务号','奖金总额'}
    layout=build_report_layout(plan,r,aliases,b,None)
    enforce_report_requirements(layout,b,None,req,m,repair=True)
    with pytest.raises(ProgramError):validate_layout(deepcopy(layout),b) # no current source proof
    validate_layout(layout,b,source_projections=req['source_projections'])
    broken=deepcopy(layout);next(x for x in broken['columns'] if x['label']=='物流属性')['source']={'ref':'amount'}
    with pytest.raises(ProgramError):enforce_report_requirements(broken,b,None,req,m,repair=False)
    state={'adaptive_basis_contract':{'parts':{'scope_mapping':scope,'project_policy':{'metrics':m}},
             'clause_proposals':{'R1':{'clauses':[r['R1:1']]}}},'adaptive_rule_obligation_index':r,
           'period':'2027-03','profile':'fixture','basis_digest':before,'identity':'fixture',
           'receipts':{},'specs':{},'basis_revision':'','revision_id':''}
    assert fingerprint(b)==before
    result=tmp_path/'proof.xlsx'
    proof=write_adaptive_workbook(result,b,None,state,layout=layout,program=p,catalog=c)
    assert proof['raw_source_projection_readback']=='PASS' and proof['raw_source_projection_cells']==3
    wb=load_workbook(result,data_only=True,read_only=True)
    try:
        headers,row,*_=list(wb['提成奖核算底稿'].values)
        assert row[headers.index('物流属性')]=='north'
        assert row[headers.index('结算币')]=='CUR'
        assert row[headers.index('实际换算比')]==2
        assert len(list(wb['原始字段追溯'].values))==7
    finally:wb.close()
    assert fingerprint(b)==before
    # A saved proof is not itself a data source: current execution and
    # physical inputs must be supplied to reproduce it.
    with pytest.raises(ProgramError):
        write_adaptive_workbook(tmp_path/'forbidden.xlsx',b,None,state,layout=layout)
