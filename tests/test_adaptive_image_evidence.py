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
