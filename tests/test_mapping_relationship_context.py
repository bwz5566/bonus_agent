"""Global reference review may not lose the quote that defines a differently titled key."""
from bonus_agent.adaptive_review_packets import mapping_review_facets
from bonus_agent.commission_sources import Catalog, Sheet


def test_every_global_relationship_facet_sees_its_real_cross_phase_quote_and_values():
    c=Catalog([])
    c.sheets={'S1':Sheet('S1','budget.xlsx','data',[('供应商登记名','值'),('ALPHA',5),('BETA',6)]),
              'S2':Sheet('S2','work.xlsx','data',[('相同业务短码','完整供应商名'),('Alpha','Alpha Group Incorporated'),('BETA','Beta Ltd')])}
    common={'grain':{'kind':'detail','keys':[],'duplicates':'error','rules':[]},'rules':[]}
    a={**common,'label':'预算表','fields':{'registered_label':{'kind':'text','nullable':False,'rules':['X:1']},
            'value':{'kind':'money','nullable':True}},'sources':[{'sheet':'S1','header_row':1,'columns':{'registered_label':'A','value':'B'}}],
       'relationships':[{'fields':['registered_label'],'target':'work','target_fields':['short_code'],'cardinality':'optional_many','rules':['X:1']}]}
    b={**common,'label':'工作单','fields':{'short_code':{'kind':'text','nullable':False}},
       'sources':[{'sheet':'S2','header_row':1,'columns':{'short_code':'A'}}]}
    candidate={'datasets':{'budget':a},'checks':[]}
    catalogue={'X:1':{'quote':'按相同业务短码与供应商登记名对应，计算预算达成比例。','phase':'coefficient_policy',
                       'source':{'file':'rules.md','where':'第8行'},'unit':'X'},
               'A:1':{'quote':'检查数据范围。','phase':'reference_mapping'},'B:1':{'quote':'检查物理列。','phase':'reference_mapping'}}
    d={'period':'202701','rules':{k:v for k,v in catalogue.items() if k!='X:1'},
       'required_basis_metrics':{'X:1':catalogue['X:1']},'already_bound':{'work':{**b,'physical_bindings':b['sources']}},
       'population':{'dataset':'work','keys':['short_code']}}
    facets=mapping_review_facets(d,candidate,rule_chunk=1,actual_rule_catalogue=catalogue,actual_catalog=c)
    assert len([f for f in facets if f['kind']=='global'])==3
    for f in facets:
        if f['kind']!='global':continue
        evidence=f['input']['actual_relationship_evidence']
        assert evidence['actual_relationship_rules']['X:1']['quote']==catalogue['X:1']['quote']
        rel,=evidence['relationships'];pair,=rel['actual_physical_key_examples']
        assert pair['local_headers'][0]['heading']=='供应商登记名'
        assert pair['target_headers'][0]['heading']=='相同业务短码'
        assert any(x['local']['raw']=='ALPHA' and x['target']['raw']=='Alpha' for x in pair['same_text_examples'])
