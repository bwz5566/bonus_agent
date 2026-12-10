"""Identical real review fragments must keep their fingerprint across processes."""
import json
import os
import subprocess
import sys
from copy import deepcopy

from hypothesis import given, strategies as st

from bonus_agent.adaptive_review_packets import mapping_review_facets
from bonus_agent.recovery import fingerprint


def packet(rule_count=9, field_count=9):
    rules={f'R{i}:1':{'quote':f'实际规则{i}','phase':'scope_mapping'} for i in range(rule_count)}
    ids=list(rules)
    def dataset(sheet, prefix):
        fs={prefix+str(i):{'kind':'text','nullable':True,'rules':[ids[i%len(ids)]]} for i in range(field_count)}
        return {'label':prefix,'purpose':'detail','fields':fs,'grain':{'kind':'detail','keys':[],'duplicates':'keep'},
                'sources':[{'sheet':sheet,'header_row':1,'start_row':2,'columns':{field:'A' for field in fs}}],
                'relationships':[],'rules':ids}
    candidate={'datasets':{'detail_z':dataset('S1','v'),'detail_a':dataset('S2','f')},
               'population':{'dataset':'detail_z','keys':['v0','v1'],'where':True,'rules':ids}}
    data={'period':'2027-01','rules':rules,'physical_sheets':[{'id':'S1','header_candidates':[{'row':1,'cells':{'A':'原始列A'}}]},
          {'id':'S2','header_candidates':[{'row':1,'cells':{'A':'原始列B'}}]}]}
    return data,candidate,rules


def reverse_maps(value):
    if isinstance(value,dict):return {k:reverse_maps(v) for k,v in reversed(list(value.items()))}
    if isinstance(value,list):return [reverse_maps(v) for v in value]
    return value


@given(st.integers(min_value=2,max_value=30),st.integers(min_value=2,max_value=30))
def test_review_packet_identity_has_no_dictionary_order_dependency(rule_count,field_count):
    data,candidate,rules=packet(rule_count,field_count); original=deepcopy(candidate)
    first=mapping_review_facets(data,candidate,field_chunk=4,rule_chunk=5,actual_rule_catalogue=rules)
    second=mapping_review_facets(reverse_maps(data),reverse_maps(candidate),field_chunk=4,rule_chunk=5,
                                 actual_rule_catalogue=reverse_maps(rules))
    assert first and second and fingerprint(first)==fingerprint(second)
    assert set().union(*(set(f['rule_ids']) for f in first))==set(rules)
    assert all(f['rule_ids']==sorted(set(f['rule_ids'])) for f in first)
    assert candidate==original  # never reorder a real source/key/formula list


def test_hashseed_change_does_not_repurchase_identical_audit_fragments():
    data,candidate,rules=packet(); payload=json.dumps((data,candidate,rules),ensure_ascii=True)
    script=('import json,sys; from bonus_agent.adaptive_review_packets import mapping_review_facets; '
            'from bonus_agent.recovery import fingerprint; d,c,r=json.loads(sys.stdin.read()); '
            'f=mapping_review_facets(d,c,field_chunk=4,rule_chunk=5,actual_rule_catalogue=r); '
            'print(json.dumps({x["id"]:fingerprint(x) for x in f},sort_keys=True))')
    actual=[]
    for seed in ('1','2','41'):
        env={**os.environ,'PYTHONHASHSEED':seed}
        out=subprocess.check_output([sys.executable,'-B','-c',script],input=payload,text=True,env=env)
        actual.append(json.loads(out))
    assert actual[0]==actual[1]==actual[2]


def test_actual_source_or_rule_change_still_invalidates_review():
    d,c,r=packet()
    first=mapping_review_facets(d,c,actual_rule_catalogue=r)
    changed=deepcopy(c);changed['datasets']['detail_z']['sources'][0]['columns']['v0']='B'
    other=mapping_review_facets(d,changed,actual_rule_catalogue=r)
    assert fingerprint(other)!=fingerprint(first)
    changed_rule=deepcopy(d);changed_rule['rules']['R0:1']['quote']='另一真实义务'
    assert fingerprint(mapping_review_facets(changed_rule,c,actual_rule_catalogue=changed_rule['rules']))!=fingerprint(first)
