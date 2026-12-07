"""Actual user choices must change the executable material inventory."""
import json
from types import SimpleNamespace

import pytest
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from bonus_agent import case as cs,commission_revision as rv
from bonus_agent.adaptive_rules import attach_image_authority,source_index,validate_source_inventory
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.commission_sources import Catalog
from bonus_agent.llm import FakeLLM
from bonus_agent.source_integrity import material_source_proof
from bonus_core.engine.adaptive import ProgramError
from test_adaptive_commission_workflow import Contracts,_write_sources


ANSWER='确认列出的图像仅为装饰或说明，不含核算规则'


@pytest.mark.parametrize('switch_model',[False,True])
def test_two_independent_picture_questions_are_saved_and_real_workflow_continues(tmp_path,switch_model):
    paths=_write_sources(tmp_path/'materials')
    a=tmp_path/'blue.png';b=tmp_path/'green.png'
    Image.new('RGB',(80,40),'blue').save(a);Image.new('RGB',(70,35),'green').save(b)
    ppt=tmp_path/'decorations.pptx';prs=Presentation()
    for n in range(3):
        slide=prs.slides.add_slide(prs.slide_layouts[6]);slide.shapes.add_textbox(Inches(1),Inches(1),Inches(8),Inches(.5)).text='材料封面示意'
        slide.shapes.add_picture(str(a),Inches(1),Inches(2),width=Inches(.5))
        slide.shapes.add_picture(str(b),Inches(2),Inches(2),width=Inches(.5))
    prs.save(ppt);paths.append(ppt)
    fixture=Contracts();fixture.bad_gross=False
    llm=FakeLLM(fixture.primary,name='fixture-flash');llm.checker_llm=FakeLLM(fixture.reviewer,name='fixture-pro')
    sc=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None);out=tmp_path/'case'
    def run(answers=None):return run_agent(llm,paths,out,scenario=sc,period='2027-01',answers=answers,max_steps=200)
    first=run()
    assert first.status=='NEEDS_CONFIRMATION',first.error
    assert not llm.calls and not llm.checker_llm.calls
    q=rv.state_of(cs.load_case(out))['questions']
    assert len(q)==2 and all(len(v['evidence'])==3 for v in q)
    assert all(e.get('image_digest') for v in q for e in v['evidence'])
    answers=[{'id':v['id'],'answer':ANSWER,'answered_by':'虚构材料确认人'} for v in q]
    if switch_model:
        # Changing the executing/checking model must not invalidate actual
        # source-bound finance decisions. All model contracts are recompiled.
        llm=FakeLLM(fixture.primary,name='other-flash');llm.checker_llm=FakeLLM(fixture.reviewer,name='other-pro')
    second=run(answers);assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    s=rv.state_of(cs.load_case(out))
    assert len(s['questions'])==2 and all(v['answer']==ANSWER for v in s['questions'])
    proof=s['adaptive_basis_contract']['material_source_proof']
    assert len(proof['images'])==6 and all(v['kind']=='finance_excluded' for v in proof['images'])
    assert s['adaptive_basis_contract']['inventory']['unreadable']=={}
    inventory=next(json.loads(m[-1]['content']) for m in llm.calls if json.loads(m[-1]['content'])['current_node']=='adaptive/source_inventory')
    document=inventory['input']['documents'][ppt.name]
    assert document['unreadable']==[] and sum(x['count'] for x in document['verified_image_exclusions'])==6
    assert not inventory['financial_answers']  # resolved source disposition is program-owned
    cs.confirm_totals(out,SCHEME,rv.receipt_token(s),'虚构测试财务')
    third=run();assert third.status=='OK',third.error
    assert (out/'result.xlsx').is_file()
    assert len(rv.state_of(cs.load_case(out))['questions'])==2


def test_authority_can_be_withdrawn_and_old_exact_inventory_remains_replayable(tmp_path):
    path=tmp_path/'image.png';Image.new('RGB',(20,20),'white').save(path)
    cat=Catalog([path]);item=cat.unreadable_blocks[0];loc=f'{item["file"]}/{item["where"]}'
    q={'id':'q-fixture','related':'scope_mapping','scope_fingerprint':'s1','answer':ANSWER,
       'evidence':[{'file':loc,'ok':True,'kind':'program_observation','image_digest':item['digest']}]}
    attach_image_authority(cat,[q],'s1')
    assert not cat.unreadable_blocks and len(cat.finance_excluded_blocks)==1
    assert validate_source_inventory(cat,{'sheets':{},'unreadable':{}})
    legacy={'sheets':{},'unreadable':{loc:{'kind':'context','reason':'actual confirmed old ledger','authority':'q-fixture'}}}
    assert validate_source_inventory(cat,legacy)==legacy
    with pytest.raises(ProgramError):validate_source_inventory(cat,{'sheets':{},'unreadable':{loc:{'kind':'context','reason':'forged','authority':'not-authorized'}}})
    attach_image_authority(cat,[{**q,'withdrawn':'撤回证据'}],'s1')
    assert len(cat.unreadable_blocks)==1 and not cat.finance_excluded_blocks
    with pytest.raises(ProgramError):material_source_proof(cat)
    attach_image_authority(cat,[q],'s2')
    assert len(cat.unreadable_blocks)==1


def test_restored_sparse_round_number_does_not_overwrite_previous_evidence():
    assert cs.new_round({'rounds':[{'n':2},{'n':7}]},{})['n']==8
