"""Full current primary-key evidence is not a guess from header names."""
from copy import deepcopy

from hypothesis import given, strategies as st

from bonus_agent.adaptive_review_packets import actual_primary_relation_coverage, mapping_review_facets
from bonus_agent.adaptive_sources import read_datasets
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.recovery import fingerprint


def fixture(n=6,matched=5,extra=2):
    cat=Catalog([])
    cat.sheets['S1']=Sheet('S1','业务.xlsx','主表',[('期间','主业务编码')]+[('202701',f'KEY{i}') for i in range(n)])
    cat.sheets['S2']=Sheet('S2','辅助.xlsx','对照表',[('期间','对照简写')]+[('202701',f'KEY{i}') for i in range(matched)]
                          +[('202701',f'EXTRA{i}') for i in range(extra)]+[('202612','KEY0')])
    def dataset(sheet,fields):
        return {'label':'真实源','purpose':'business','fields':{name:{'kind':kind,'nullable':False,'rules':['R1']} for name,kind in fields},
            'sources':[{'sheet':sheet,'header_row':1,'start_row':2,'columns':{fields[0][0]:'A',fields[1][0]:'B'}}],
            'grain':{'kind':'detail','keys':[],'duplicates':'identical'},'rules':['R1']}
    primary={'main':dataset('S1',[('month','month'),('canonical_key','text')])}
    local={'compare':dataset('S2',[('period','month'),('source_alias','text')])}
    local['compare']['relationships']=[{'fields':['period','source_alias'],'target':'main','target_fields':['month','canonical_key'],
                                        'cardinality':'optional_many','rules':['R1']}]
    primary_data,_=read_datasets(cat,primary,period='202701',owner='roster')
    actual,_=read_datasets(cat,local,period='202701',owner='roster')
    population={'dataset':'main','keys':['month','canonical_key'],'where':True,'rules':['R1']}
    basis={'key_fields':population['keys'],'projects':{str(i):{'key_values':dict(r.values),'sources':[r.source]} for i,r in enumerate(primary_data['main'].rows)}}
    return cat,actual,local,primary,population,basis


@given(n=st.integers(1,20),extra=st.integers(0,8),data=st.data())
def test_current_primary_domain_is_not_extended_by_auxiliary_rows(n,extra,data):
    matched=data.draw(st.integers(0,n));cat,actual,local,primary,pop,basis=fixture(n,matched,extra)
    old=fingerprint({'basis':basis,'candidate':local});proof=actual_primary_relation_coverage(cat,actual,local,primary,pop,basis,'202701')['compare:0']
    assert proof['current_primary_objects']==n and proof['primary_objects_matched']==matched
    assert proof['primary_objects_unmatched']==n-matched and proof['reference_keys_not_in_primary_domain']==extra
    assert proof['distinct_reference_keys']==matched+extra and proof['reference_rows_outside_period']==1
    assert proof['actual_reference_columns'][0]['columns']['source_alias']['heading']=='对照简写'
    assert proof['actual_primary_columns'][0]['columns']['canonical_key']['heading']=='主业务编码'
    assert fingerprint({'basis':basis,'candidate':local})==old


def test_only_complete_actual_key_relationship_has_coverage_proof():
    cat,actual,local,primary,pop,basis=fixture()
    rel=local['compare']['relationships'][0];rel['fields']=['source_alias'];rel['target_fields']=['canonical_key']
    assert actual_primary_relation_coverage(cat,actual,local,primary,pop,basis,'202701')=={}


def test_exact_current_field_facet_receives_proof_and_stale_proof_is_not_reused():
    cat,actual,local,primary,pop,basis=fixture()
    proofs=actual_primary_relation_coverage(cat,actual,local,primary,pop,basis,'202701')
    candidate={'datasets':local};rules={'R1':{'quote':'按实际主业务完整键对照','phase':'roster'}}
    data={'period':'202701','rules':rules,'population':pop,'already_bound':primary,
          'physical_sheets':[{'id':'S2','file':'辅助.xlsx'}],
          'program_verified_candidate_evidence':{'candidate_digest':fingerprint(candidate),'actual_primary_key_relationships':proofs}}
    packets=mapping_review_facets(data,candidate,actual_rule_catalogue=rules,actual_catalog=cat)
    field=next(x for x in packets if x['kind']=='fields')
    assert field['input']['actual_primary_key_relationships']==proofs
    changed=deepcopy(candidate);changed['datasets']['compare']['label']='修订后实际标签'
    packets=mapping_review_facets(data,changed,actual_rule_catalogue=rules,actual_catalog=cat)
    assert all(not x['input'].get('actual_primary_key_relationships') and not x['input'].get('program_verified_candidate_evidence') for x in packets)
