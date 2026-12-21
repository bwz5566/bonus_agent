"""Actual physical counterexamples: a passing calculation cannot hide missing input."""
import io
import json
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

from docx import Document
from docx.oxml import OxmlElement
from hypothesis import given, settings, strategies as st
from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.util import Inches
import pytest

from bonus_agent.adaptive_audit import VERSION as DEEP
from bonus_agent.adaptive_compiler import canonicalize_reviewed_rule_proposals
from bonus_agent.adaptive_images import observe_image, attach_reviewed_images
from bonus_agent.adaptive_rules import attach_image_authority, rule_units
from bonus_agent.award_scope import VERSION, apply_scope, group_manifest, finalize_scope, restore_catalog
from bonus_agent.commission_sources import Catalog
from bonus_agent.llm import FakeLLM
from bonus_agent.parsing.docs import parse_docx, parse_pdf, LEGACY_SOURCE_READER
from bonus_agent.recovery import RunBudget, fingerprint
from bonus_agent.source_integrity import material_source_proof, verify_saved_material_proof, require_readable_structures
from bonus_core.engine.adaptive import ProgramError


def _control(element):
    parent=element.getparent();index=parent.index(element)
    sdt=OxmlElement('w:sdt');payload=OxmlElement('w:sdtContent')
    sdt.append(payload);parent.insert(index,sdt);payload.append(element)


@pytest.mark.parametrize("part", ["body", "merged", "header", "footer", "missing_image"])
def test_word_table_leaf_drawing_is_visible_exactly_once(tmp_path, part):
    from docx.oxml.ns import qn
    from docx.shared import Inches

    path = tmp_path / "inline.docx"
    doc = Document()
    if part in {"header", "footer"}:
        table = getattr(doc.sections[0], part).add_table(rows=1, cols=2, width=Inches(3))
    else:
        table = doc.add_table(rows=1, cols=2)
    cell = table.cell(0, 0)
    if part == "merged":
        cell = cell.merge(table.cell(0, 1))
    cell.text = "按图示档位计奖"
    blob = io.BytesIO()
    Image.new("RGB", (16, 8), "blue").save(blob, format="PNG")
    cell.paragraphs[0].add_run().add_picture(blob)
    image = next(cell._tc.iter(qn("a:blip")))
    assert len(image) == 0 and image.get(qn("r:embed"))
    if part == "missing_image":
        image.set(qn("r:embed"), "rIdAbsent")
    doc.save(path)

    parsed = parse_docx(path)
    if part == "missing_image":
        assert any("图像引用" in x["reason"] and "单元格1" in x["where"] for x in parsed.issues)
        with pytest.raises(ValueError, match="图像"):
            parsed.require_complete_structures()
        return
    parsed.require_complete_structures()
    pictures = [b for b in parsed.blocks if b.kind == "image"]
    assert len(pictures) == 1 and pictures[0].image == blob.getvalue()
    assert "/行1/单元格1/" in pictures[0].where
    if part in {"header", "footer"}:
        assert part in pictures[0].where
    assert len(Catalog([path]).physical_images) == 1
    old = parse_docx(path, reader_version=LEGACY_SOURCE_READER)
    assert not any(b.kind == "image" for b in old.blocks)


def test_visible_word_controls_and_actual_unknown_structure(tmp_path):
    path=tmp_path/'rules.docx';doc=Document()
    doc.add_paragraph('适用条件以本制度为准')
    p=doc.add_paragraph('未通过资格审核的员工，本次奖金为0元。');_control(p._p)
    p=doc.add_paragraph('发放金额');r=p.add_run('按资格审核结果计算');_control(r._r)
    doc.save(path)
    assert '未通过资格审核' not in parse_docx(path,reader_version=LEGACY_SOURCE_READER).full_text()
    parsed=parse_docx(path)
    assert '未通过资格审核的员工，本次奖金为0元。' in parsed.full_text()
    assert '发放金额按资格审核结果计算' in parsed.full_text()
    assert not parsed.issues
    cat=Catalog([path]);assert material_source_proof(cat)['images']==[]
    assert any('sdtContent' in u['where'] for u in cat.blocks.values())
    # This is a physical unexpanded structure, not a synthetic missing flag.
    doc.element.body.insert(1,OxmlElement('w:altChunk'));doc.save(path)
    cat=Catalog([path])
    with pytest.raises(ProgramError) as exc:require_readable_structures(cat)
    assert exc.value.details['failure_code']=='source_structure_unreadable'
    assert 'altChunk' in exc.value.location


def _pdf(path,stream,image=None):
    # The same original PDF construction used by the audit. No renderer mock.
    objects=[b'<< /Type /Catalog /Pages 2 0 R >>',
             b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
             b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >>'+(b' /XObject << /Im0 6 0 R >>' if image is not None else b'')+b' >> >>',
             b'<< /Length '+str(len(stream)).encode()+b' >>\nstream\n'+stream+b'\nendstream',
             b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    if image is not None:
        data=zlib.compress(image.convert('RGB').tobytes())
        objects.append(f'<< /Type /XObject /Subtype /Image /Width {image.width} /Height {image.height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length {len(data)} >>\nstream\n'.encode()+data+b'\nendstream')
    raw=bytearray(b'%PDF-1.4\n');offsets=[]
    for n,obj in enumerate(objects,1):
        offsets.append(len(raw));raw.extend(f'{n} 0 obj\n'.encode()+obj+b'\nendobj\n')
    off=len(raw);raw.extend(f'xref\n0 {len(offsets)+1}\n0000000000 65535 f \n'.encode())
    for pos in offsets:raw.extend(f'{pos:010d} 00000 n \n'.encode())
    raw.extend(f'trailer\n<< /Size {len(offsets)+1} /Root 1 0 R >>\nstartxref\n{off}\n%%EOF\n'.encode());path.write_bytes(raw)


def _text(x,y,value):
    return f'BT /F1 12 Tf {x} {y} Td ({value}) Tj ET\n'


def test_small_pdf_rule_picture_is_not_ignored(tmp_path):
    path=tmp_path/'small.pdf';image=Image.new('RGB',(400,100),'white')
    ImageDraw.Draw(image).text((20,20),'BONUS RATE = 73%',fill='black')
    _pdf(path,(_text(50,730,'The approved reward policy includes the operative rate in the image below.')+'q 150 0 0 37.5 50 600 cm /Im0 Do Q\n').encode(),image)
    assert not any(b.kind=='image' for b in parse_pdf(path,reader_version=LEGACY_SOURCE_READER).blocks)
    cat=Catalog([path])
    assert len(cat.unreadable_blocks)==1 and '图像1' in cat.unreadable_blocks[0]['where']
    assert not cat.decorative_blocks
    with pytest.raises(ProgramError) as exc:material_source_proof(cat)
    assert exc.value.details['failure_code']=='material_source_incomplete'


def test_identical_pdf_tables_have_distinct_physical_group_identities(tmp_path):
    path=tmp_path/'tables.pdf';stream='1 w\n'
    for top,label in [(680,'Award Alpha'),(440,'Award Beta')]:
        stream+=_text(70,top+25,label)
        for i in range(4):
            y=top-22*i;stream+=f'70 {y} m 270 {y} l S\n'
        for x in (70,170,270):stream+=f'{x} {top} m {x} {top-66} l S\n'
        for i,row in enumerate([('Grade','Amount'),('A','50'),('B','30')]):
            stream+=_text(76,top-15-22*i,row[0])+_text(176,top-15-22*i,row[1])
    _pdf(path,stream.encode())
    cat=Catalog([path]);units=rule_units(cat,{'sheets':{},'unreadable':{}})
    groups=group_manifest(cat,units);tables=[g for g in groups.values() if g.get('table')]
    assert len(tables)==2 and tables[0]['where']!=tables[1]['where']
    assert not set(tables[0]['members']).intersection(tables[1]['members'])


def _repeated_ppt(root,count,rate):
    image=Image.new('RGB',(320,100),'white');ImageDraw.Draw(image).text((10,20),f'RATE = {rate}%',fill='black')
    image_path=root/'rule.png';image.save(image_path)
    path=root/'rules.pptx';prs=Presentation()
    for i in range(count):
        slide=prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1),Inches(1),Inches(8),Inches(1)).text=f'Policy {i+1}'
        slide.shapes.add_picture(str(image_path),Inches(1),Inches(2),width=Inches(1),height=Inches(.25))
    prs.save(path)
    return path


@given(st.integers(min_value=2,max_value=5),st.integers(min_value=1,max_value=99))
@settings(max_examples=10,deadline=None)
def test_each_physical_image_placement_requires_its_own_evidence(count,rate):
    with TemporaryDirectory() as directory:
        path=_repeated_ppt(Path(directory),count,rate);cat=Catalog([path])
        assert len(Catalog([path],reader_version=LEGACY_SOURCE_READER).decorative_blocks)==count
        assert len(cat.unreadable_blocks)==count and not cat.decorative_blocks
        assert len({i['digest'] for i in cat.physical_images})==1
        def answer(items,scope='current'):
            return {'id':'q-fixture','related':'scope_mapping','scope_fingerprint':scope,
                    'answer':'确认列出的图像仅为装饰或说明，不含核算规则',
                    'evidence':[{'file':f"{i['file']}/{i['where']}",'ok':True,'kind':'program_observation'} for i in items]}
        # Confirming a placement does not allow another placement to vanish.
        attach_image_authority(cat,[answer(cat.unreadable_blocks[:1])],'current')
        with pytest.raises(ProgramError):material_source_proof(cat)
        cat=Catalog([path])
        attach_image_authority(cat,[answer(cat.unreadable_blocks,'stale-scope')],'current')
        with pytest.raises(ProgramError):material_source_proof(cat)
        # A human disposition is tested only as a source-bound authorization
        # mechanism here. No test claims the fictional screenshot is decoration.
        attach_image_authority(cat,[answer(cat.unreadable_blocks)],'current')
        proof=material_source_proof(cat)
        assert len(proof['images'])==count and all(i['kind']=='finance_excluded' for i in proof['images'])
        saved={'source_reader_version':cat.reader_version,'material_source_proof':proof}
        verify_saved_material_proof(cat,saved)
        other=Catalog([_repeated_ppt(Path(directory),count,rate+1)])
        with pytest.raises(ProgramError):verify_saved_material_proof(other,saved)


def test_exact_image_transcription_reuse_preserves_all_source_locations(tmp_path):
    path=_repeated_ppt(tmp_path,3,73);cat=Catalog([path]);state={}
    reply=json.dumps({'text':'RATE = 73%','complete':True,'uncertain':[]})
    a=FakeLLM([reply],name='actual-fixture-vision-a');b=FakeLLM([reply],name='actual-fixture-vision-b')
    a.vision_declared=b.vision_declared=True
    for item in cat.unreadable_blocks:
        observe_image(cat,item,state,a,b,RunBudget(0,100000),lambda *args,**kwargs:None)
    assert len(a.calls)==len(b.calls)==1
    assert len(attach_reviewed_images(cat,state))==3
    proof=material_source_proof(cat);assert len(proof['images'])==3
    assert len({(i['file'],i['where']) for i in proof['images']})==3
    assert len({i['proof']['observation_digest'] for i in proof['images']})==1


def test_equal_ppt_embedded_picture_with_distinct_visible_crops_is_not_same_evidence(tmp_path):
    path=_repeated_ppt(tmp_path,2,73);prs=Presentation(path)
    prs.slides[0].shapes[1].crop_left=.25
    prs.slides[1].shapes[1].crop_right=.25
    prs.save(path)
    cat=Catalog([path])
    assert len(cat.physical_images)==2 and len({i['digest'] for i in cat.physical_images})==2
    assert not cat.unreadable_structures


def test_excel_actual_comments_are_not_lost_and_unknown_drawing_is_explicit(tmp_path):
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.chart import BarChart,Reference
    path=tmp_path/'with_notes.xlsx';wb=Workbook();ws=wb.active;ws.title='实际数据'
    ws.append(['金额']);ws.append([100]);ws['A2'].comment=Comment('未审核人员本次不发','财务')
    wb.save(path)
    cat=Catalog([path]);assert any(v['text']=='未审核人员本次不发' and 'A2' in v['where'] for v in cat.blocks.values())
    assert not Catalog([path],reader_version=LEGACY_SOURCE_READER).blocks
    assert not cat.unreadable_structures
    chart=BarChart();chart.add_data(Reference(ws,min_col=1,min_row=1,max_row=2),titles_from_data=True);ws.add_chart(chart,'C1');wb.save(path)
    with pytest.raises(ProgramError) as exc:require_readable_structures(Catalog([path]))
    assert exc.value.details['failure_code']=='source_structure_unreadable'


def _scope(cat,units,target,choose):
    groups=group_manifest(cat,units);choices={}
    for gid,g in groups.items():
        relation,award=choose(g)
        choices[gid]={'relation':relation,'award':award,'quote':next(iter(g['members'].values())),'reason':'fixture exact applicability'}
    receipt={'status':'PASS','reviewer':'fixture-pro','output':fingerprint({'groups':choices}),
             'semantic_review':{'semantic_review_policy':DEEP,'thinking':True,'reasoning_effort':'high','decision':'PASS','response_digest':'fixture'}}
    return {'version':VERSION,'target':target,'source_digest':fingerprint(groups),'groups':choices,
            'reviews':[{'groups':list(groups),'source_digest':fingerprint(groups),'receipt':receipt}],
            'locations':{k:{'file':g['file'],'where':g['where'],'units':list(g['members'])} for k,g in groups.items()}}


@pytest.mark.parametrize('target,other',[('甲奖','乙奖'),('乙奖','甲奖')])
def test_same_slide_title_sources_and_shared_context_are_isolated(tmp_path,target,other):
    path=tmp_path/'mixed.pptx';prs=Presentation();slide=prs.slides.add_slide(prs.slide_layouts[6])
    for y,award,amount in [(1,'甲奖','40'),(4,'乙奖','999')]:
        slide.shapes.add_textbox(Inches(.2),Inches(y-.5),Inches(8),Inches(.5)).text=award+'：等级奖金'
        t=slide.shapes.add_table(2,2,Inches(.2),Inches(y),Inches(4),Inches(1)).table
        t.cell(0,0).text='等级';t.cell(0,1).text=award+'金额';t.cell(1,0).text='A';t.cell(1,1).text=amount
    slide.shapes.add_textbox(Inches(.2),Inches(6),Inches(8),Inches(.5)).text='两个奖都必须通过资格审核'
    prs.save(path);cat=Catalog([path]);inventory={'sheets':{},'unreadable':{}}
    units=rule_units(cat,inventory)
    def choose(g):
        raw=' '.join(g['members'].values())
        return ('other',other) if other in raw else ('target',target) if target in raw else ('shared','实际共同资格')
    scope=_scope(cat,units,target,choose);active=apply_scope(cat,units,scope)
    assert len(cat.tables)==1
    table=next(iter(cat.tables.values()))
    assert target in table.title and other not in table.title and '必须通过资格审核' in table.title
    assert all(other not in u.get('title','') and other not in u['text'] for u in active.values())
    restore_catalog(cat)
    assert len(cat.tables)==2 and all(other in t.title for t in cat.tables.values())


def test_context_cannot_become_executable_even_after_independent_scope_pass(tmp_path):
    path=tmp_path/'rules.txt';path.write_text('甲奖=基数×10%\n乙奖=基数×20%\n一般说明\n',encoding='utf8')
    cat=Catalog([path]);units=rule_units(cat,{'sheets':{},'unreadable':{}})
    scope=_scope(cat,units,'甲奖',lambda g:('target','甲奖') if '甲奖' in next(iter(g['members'].values())) else ('context','背景'))
    active=apply_scope(cat,units,scope)
    proposals={}
    for uid,u in active.items():
        text=u['text']
        proposals[uid]={'disposition':'operative','reason':'actual formula','clauses':[{'quote':text,'meaning':text,
            'level':'primary','operation':'calculation','kind':'formula'}]} if '=' in text else {'disposition':'context','reason':'说明','clauses':[]}
    with pytest.raises(ProgramError) as exc:canonicalize_reviewed_rule_proposals(cat,active,proposals)
    assert exc.value.details['failure_code']=='award_scope_context_conflict'
    assert exc.value.details['repair_tasks']==['adaptive/award_scope/1']
    assert '乙奖=基数×20%' in str(exc.value)
