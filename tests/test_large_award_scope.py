"""Large physical rule groups must be reviewed without dropping their rows."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
from hypothesis import given,settings,strategies as st
from pptx import Presentation
from pptx.util import Inches

from bonus_agent.adaptive_audit import VERSION as DEEP
from bonus_agent.adaptive_rules import rule_units
from bonus_agent.award_scope import compile_scope,group_manifest,restore_catalog,apply_scope
from bonus_agent.commission_sources import Catalog
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def _large_policy(tmp_path,rows=140):
    prs=Presentation();sl=prs.slides.add_slide(prs.slide_layouts[6])
    sl.shapes.add_textbox(Inches(.2),Inches(.2),Inches(8),Inches(.5)).text='甲奖：等级及费率适用条件'
    matrix=sl.shapes.add_table(rows+1,3,Inches(.2),Inches(1),Inches(8),Inches(5)).table
    for j,value in enumerate(('等级','实际业务条件','金额（元）')):matrix.cell(0,j).text=value
    for n in range(1,rows+1):
        matrix.cell(n,0).text=f'等级{n}'
        matrix.cell(n,1).text=f'第{n}档甲奖资格条件：'+('本档仅对该档实际已审批的业务对象适用并按本制度规定核定。'*5)
        matrix.cell(n,2).text=str(n*3)
    path=tmp_path/'long_policy.pptx';prs.save(path)
    cat=Catalog([path]);inventory={'sheets':{},'unreadable':{}};units=rule_units(cat,inventory)
    return cat,inventory,units


def _compiler(cat,*,choose=None):
    state={'receipts':{}};calls=[]
    def ask(task,owner,data,prompt,validate):
        packet=data['groups'];encoded=json.dumps(packet,ensure_ascii=False,default=str)
        calls.append((task,len(encoded),data))
        assert len(encoded)<=12000,f'oversized scope packet {len(encoded)}'
        choices={}
        for gid,g in packet.items():
            quote=next(iter(g['members'].values()))[:120]
            relation,award=choose(task,gid,g,data) if choose else ('target','甲奖')
            choices[gid]={'relation':relation,'award':award,'quote':quote,'reason':'实际片段规则独立核对'}
        candidate={'groups':choices};validate(candidate)
        state['receipts'][task]={'status':'PASS','reviewer':'fixture-pro','output':fingerprint(candidate),
            'semantic_review':{'semantic_review_policy':DEEP,'thinking':True,'reasoning_effort':'high','decision':'PASS','response_digest':fingerprint(candidate)}}
        return candidate
    return SimpleNamespace(catalog=cat,period='202701',state=state,ask=ask,event=lambda *a:None),calls


@pytest.mark.parametrize('rows',[140,360])
def test_actual_large_native_scope_group_is_bounded_and_replayable(tmp_path,rows):
    cat,inventory,units=_large_policy(tmp_path,rows)
    original=group_manifest(cat,units)
    assert any(len(json.dumps(g,ensure_ascii=False))>12000 for g in original.values())
    compiler,calls=_compiler(cat)
    active,scope=compile_scope(compiler,units,'甲奖')
    assert len(active)==len(units)
    assert all(n<=12000 for _,n,_ in calls)
    proof=scope['large_group_proofs']
    assert proof
    assert len(next(iter(proof.values()))['slices'])>1
    if rows==360:assert len(next(iter(proof.values()))['merges'])>1
    restore_catalog(cat);fresh=rule_units(cat,inventory)
    assert set(apply_scope(cat,fresh,scope))==set(units)
    restore_catalog(cat)
    broken=deepcopy(scope);g=next(iter(broken['large_group_proofs'].values()));g['slices'].pop(next(iter(g['slices'])))
    with pytest.raises(ProgramError):apply_scope(cat,rule_units(cat,inventory),broken)
    broken=deepcopy(scope);g=next(iter(broken['large_group_proofs'].values()));g['merges'][-1]['children'].append(g['merges'][-1]['children'][0])
    with pytest.raises(ProgramError):apply_scope(cat,rule_units(cat,inventory),broken)
    broken=deepcopy(scope);g=next(iter(broken['large_group_proofs'].values()));p=next(iter(g['slices'].values()))
    next(iter(p['source_spans'].values()))['start']+=1
    with pytest.raises(ProgramError):apply_scope(cat,rule_units(cat,inventory),broken)


def test_later_real_obligation_reopens_the_actual_slice_and_merge_path(tmp_path):
    from bonus_agent.award_scope import validate_scope_obligations
    cat,_,units=_large_policy(tmp_path)
    compiler,_=_compiler(cat,choose=lambda task,gid,g,data:('context','制度说明') if data.get('scope_part') else ('target','甲奖'))
    _,scope=compile_scope(compiler,units,'甲奖')
    gid,proof=next(iter(scope['large_group_proofs'].items()));sid,part=list(proof['slices'].items())[-1]
    witness=next(iter(part['source_spans'].values()));uid=witness['unit']
    with pytest.raises(ProgramError) as exc:
        validate_scope_obligations(cat,{'actual:1':{'unit':uid,'quote':units[uid]['text'],'operation':'parameter','phase':'project_policy'}})
    tasks=set(exc.value.details['repair_tasks'])
    assert part['task'] in tasks and proof['merges'][-1]['task'] in tasks
    other=[p['task'] for k,p in proof['slices'].items() if k!=sid and not any(v['unit']==uid for v in p['source_spans'].values())]
    assert not tasks.intersection(other)


@given(st.integers(min_value=30,max_value=230),st.integers(min_value=20,max_value=100))
@settings(max_examples=12,deadline=None)
def test_slice_plan_preserves_every_actual_source_character_in_order(count,repeat):
    from bonus_agent.scope_shards import slice_plan,packet_chars
    members={f'R{i}':f'第{i}条条件：'+('完整实际条款。'*repeat)+'尾部条件；' for i in range(count)}
    group={'file':'fictional.txt','where':'actual group','title':'完整制度','members':members}
    packets=slice_plan('G',group);restored={uid:'' for uid in members};starts={uid:0 for uid in members}
    for sid,part in packets.items():
        assert packet_chars({sid:part})<=12000
        for fid,span in part['source_spans'].items():
            uid=span['unit'];a,b=span['start'],span['end']
            assert a==starts[uid] and part['members'][fid]==members[uid][a:b]
            restored[uid]+=part['members'][fid];starts[uid]=b
    assert restored==members


def test_irreducible_native_row_is_not_cut_through_an_actual_condition():
    from bonus_agent.scope_shards import slice_plan
    group={'file':'actual.pptx','where':'第4页/表2','table':'T2','members':{'T2R2':'实际等于条件；'*2000}}
    with pytest.raises(ProgramError) as exc:slice_plan('T2',group)
    assert exc.value.details['failure_code']=='award_scope_unit_too_large'
    assert exc.value.details['actual_unit']=='T2R2'


def test_mixed_slice_relations_cannot_exclude_or_include_whole_group(tmp_path):
    cat,_,units=_large_policy(tmp_path)
    def choose(task,gid,g,data):
        return ('other','乙奖') if data.get('scope_part')=='physical_slice' and gid.endswith(':part:2') else ('target','甲奖')
    compiler,calls=_compiler(cat,choose=choose)
    with pytest.raises(ProgramError) as exc:compile_scope(compiler,units,'甲奖')
    assert exc.value.details['failure_code']=='award_scope_mixed_group'
    assert {v['relation'] for v in exc.value.details['actual_scope_conflicts']}=={'target','other'}
    assert all(v['quote'] in units[v['unit']]['text'] for v in exc.value.details['actual_scope_conflicts'])
    assert not hasattr(cat,'_award_scope_allowed')
