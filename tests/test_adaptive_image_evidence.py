"""Vision readings are bound to physical bytes and are not self-authorized."""
import json
from pathlib import Path
from PIL import Image
from bonus_agent.adaptive_images import observe_image,attach_reviewed_images,confirmation_question,CONFIRM
from bonus_agent.commission_sources import Catalog
from bonus_agent.llm import FakeLLM
from bonus_agent.recovery import RunBudget


def test_single_reading_needs_financial_verification_of_this_actual_image(tmp_path):
    path=tmp_path/'source.png';Image.new('RGB',(40,40),'white').save(path)
    cat=Catalog([path]);item=cat.unreadable_blocks[0];state={'question_scope':'current'}
    reader=FakeLLM([json.dumps({'text':'fictional exact rule','complete':True,'uncertain':[]})],name='vision-primary');reader.vision_declared=True
    proof=observe_image(cat,item,state,reader,None,RunBudget(0,100000),lambda *a,**kw:None)
    assert proof and not proof['independent_agreement'] and not attach_reviewed_images(cat,state)
    question=confirmation_question(item,proof)
    state['questions']=[{'id':'q-fictional','text':question['text'],'answer':CONFIRM,'scope_fingerprint':'current','evidence':[{'file':f"{item['file']}/{item['where']}",'ok':True}]}]
    assert attach_reviewed_images(cat,state) and not cat.unreadable_blocks
    # Replaced image does not inherit prior confirmation.
    Image.new('RGB',(40,40),'black').save(path);other=Catalog([path])
    assert not attach_reviewed_images(other,state) and other.unreadable_blocks


def test_distinct_configured_vision_agreement_replays_without_model(tmp_path):
    path=tmp_path/'source.png';Image.new('RGB',(40,40),'white').save(path)
    cat=Catalog([path]);state={};reply=json.dumps({'text':'fictional policy line','complete':True,'uncertain':[]})
    a=FakeLLM([reply],name='one');b=FakeLLM([reply],name='two');a.vision_declared=b.vision_declared=True
    proof=observe_image(cat,cat.unreadable_blocks[0],state,a,b,RunBudget(0,100000),lambda *a,**kw:None)
    assert proof['independent_agreement']
    assert attach_reviewed_images(Catalog([path]),state)


def test_two_actual_no_content_readings_exclude_not_create_a_rule(tmp_path):
    from PIL import Image
    path=tmp_path/'decoration.png';Image.new('RGB',(40,40),'blue').save(path)
    cat=Catalog([path]);state={}
    reply=json.dumps({'text':'','visual_kind':'empty_decoration','observed':'only a solid blue rectangle; no text or table','complete':True,'uncertain':[]})
    a=FakeLLM([reply],name='one');b=FakeLLM([reply],name='two');a.vision_declared=b.vision_declared=True
    proof=observe_image(cat,cat.unreadable_blocks[0],state,a,b,RunBudget(0,100000),lambda *a,**kw:None)
    assert proof['independent_agreement']
    assert attach_reviewed_images(cat,state) and not cat.unreadable_blocks
    assert not cat.blocks and cat.decorative_blocks[0]['visual_proof']==proof['proof_digest']
    other=Catalog([path]);c=FakeLLM([reply],name='one');c.vision_declared=True
    only=observe_image(other,other.unreadable_blocks[0],{},c,None,RunBudget(0,100000),lambda *a,**kw:None)
    assert only and not only['independent_agreement']


def test_no_vision_route_asks_about_exact_source_before_spending_provider_budget(tmp_path):
    from PIL import Image
    from types import SimpleNamespace
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    path=tmp_path/'source.png';Image.new('RGB',(40,40),'white').save(path)
    llm=FakeLLM([]);llm.checker_llm=FakeLLM([])
    sc=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None)
    result=run_agent(llm,[path],tmp_path/'out',scenario=sc,period='2027-01')
    assert result.status=='NEEDS_CONFIRMATION',result.error
    assert not llm.calls and not llm.checker_llm.calls
    assert 'source.png' in result.pending[0].text if hasattr(result.pending[0],'text') else 'source.png' in result.pending[0]['text']
