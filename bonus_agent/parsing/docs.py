"""把规则文档（Word / PPT / PDF / Excel / 图片）解析为有序的内容块。

- 文字和表格由程序直接读取，不经过大模型；
- PPT 里的原生图表直接读出数据序列，比看图更准；
- 图片（截图、扫描件、导出的图表）留给多模态模型转写。
"""
from __future__ import annotations

import mimetypes
import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

LEGACY_SOURCE_READER = 'document_reader_v1'
CURRENT_SOURCE_READER = 'physical_source_integrity_v2'


@dataclass
class Block:
    doc: str
    page: int | None
    kind: str                 # text | table | chart | image | transcript
    text: str = ""
    image: bytes | None = None
    mime: str | None = None
    # Preserve physical cells as well as the human-readable Markdown. The
    # numerical rule compiler must not re-extract values from rendered text.
    cells: list[list] | None = None
    # OOXML has no reliable physical page numbers. For recovered nested
    # structures use the actual body/table/cell path instead of inventing one.
    where: str | None = None

    def label(self) -> str:
        loc = f"{self.doc}" + (f" / {self.where}" if self.where else f" 第{self.page}页" if self.page else "")
        return f"[{loc} · {self.kind}]"


@dataclass
class ParsedDoc:
    name: str
    blocks: list[Block] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)

    def full_text(self) -> str:
        return "\n".join(b.text for b in self.blocks if b.text)

    def require_complete_structures(self):
        if self.issues:
            first=self.issues[0]
            raise ValueError(f'《{self.name}》{first["where"]} 尚有实际内容未完整读取：{first["reason"]}。请补充可直接核对的原件。')


def md_table(rows: list[list]) -> str:
    rows = [["" if v is None else str(v).replace("\n", " ").strip() for v in r] for r in rows if any(v not in (None, "") for v in r)]
    if not rows:
        return ""
    w = max(len(r) for r in rows)
    rows = [r + [""] * (w - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + " --- |" * w]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def parse_docx(path: Path, *, reader_version=CURRENT_SOURCE_READER, paragraph_facts=None, source_bytes=None) -> ParsedDoc:
    import io
    import docx
    from docx.oxml.ns import qn

    d = docx.Document(str(path) if source_bytes is None else io.BytesIO(source_bytes))
    out = ParsedDoc(path.name)
    strict=reader_version==CURRENT_SOURCE_READER
    if reader_version not in (CURRENT_SOURCE_READER,LEGACY_SOURCE_READER):raise ValueError('不支持的原件读取版本')
    original_locations={};seen_paragraphs=set();seen_tables=set();seen_images=set();issue_keys=set()
    before_flatten={}

    def direct_facts(p):
        # Raw properties only. Absence of a checkbox or direct formatting
        # cannot decide whether a line is a business answer.
        def flag(el):
            if el is None:
                return None
            v=next((value for key,value in el.attrib.items() if key.endswith('}val')),None)
            if v in ('true','1','on'):
                return True
            if v in ('false','0','off'):
                return False
            return None
        controls=[]
        for sdt in p.iter(qn('w:sdt')):
            props=sdt.find(qn('w:sdtPr'))
            if props is None:
                continue
            check=props.find(qn('w14:checkbox'))
            if check is not None:
                controls.append(dict(kind="checkbox",checked=flag(check.find(qn("w14:checked")))))
            elif props.find(qn('w:text')) is not None:
                controls.append(dict(kind="text"))
            else:
                controls.append(dict(kind="other"))
        for check in p.iter(qn('w:checkBox')):
            controls.append(dict(kind="checkbox",checked=flag(check.find(qn('w:checked')))))
        runs=[r for r in p.iter(qn('w:r')) if any(t.text for t in r.iter(qn('w:t')))]
        bold=[r.find(qn('w:rPr')+'/'+qn('w:b')) for r in runs]
        return dict(controls=controls,text_runs=len(runs),
                    bold_runs=sum(b is not None and (not b.attrib or flag(b) is True) for b in bold))
    def physical_location(el):
        return original_locations.get(el) or el.getroottree().getpath(el)
    def issue(el,reason,where=None):
        where=where or physical_location(el);key=(where,reason)
        if key not in issue_keys:
            from lxml import etree
            out.issues.append({'where':where,'reason':reason,'digest':hashlib.sha256(etree.tostring(el)).hexdigest()});issue_keys.add(key)
    def flatten_visible_controls(root):
        # Content controls/custom XML are layout containers, not financial
        # exclusions. Flatten their *actual visible payload* in memory; no
        # source file is rewritten. Inner-first also covers row/cell controls.
        wrappers=[x for x in root.iter() if x.tag in (qn('w:sdt'),qn('w:customXml'))]
        for wrapper in reversed(wrappers):
            parent=wrapper.getparent();payload=wrapper.find(qn('w:sdtContent')) if wrapper.tag==qn('w:sdt') else wrapper
            if parent is None or payload is None:
                issue(wrapper,'Word内容控件缺少可核对的可见内容');continue
            children=[x for x in payload.iterchildren() if x.tag!=qn('w:customXmlPr')]
            at=parent.index(wrapper)
            for child in children:
                original_locations.setdefault(child,physical_location(child));parent.insert(at,child);at+=1
            parent.remove(wrapper)
    def has_picture(el):
        blips = el.iter(qn("a:blip"))
        if not strict:
            # Frozen v1 contracts used element truthiness (has children).
            return any(len(blip) > 0 for blip in blips)
        # A normal inline image can consist entirely of an r:embed attribute.
        return next(blips, None) is not None

    def pictures(el, parent, where=None):
        for i, blip in enumerate(el.iter(qn("a:blip")), 1):
            owner=getattr(parent,'part',d.part)
            part = owner.related_parts.get(blip.get(qn("r:embed")))
            if part is not None:
                seen_images.add(blip)
                out.blocks.append(Block(path.name, None, "image", image=part.blob,
                                        mime=part.content_type, where=f"{where}/图片{i}" if where else None))
            elif strict:issue(blip,'Word图像引用未提供可读取的实际图像',where)

    def checked_paragraph(el,parent):
        p=docx.text.paragraph.Paragraph(el,parent);seen_paragraphs.add(el)
        if strict:
            # Compare all real visible text nodes belonging to this physical
            # paragraph. Unknown inline containers must not disappear merely
            # because python-docx's Paragraph.text did not enumerate them.
            actual=''.join(t.text or '' for t in el.iter(qn('w:t')) if next((a for a in t.iterancestors() if a.tag==qn('w:p')),None) is el)
            if re.sub(r'\s+','',actual)!=re.sub(r'\s+','',p.text):issue(el,'Word段落含当前读取器未完整读取的可见文字结构')
        return p

    def paragraph(el, parent, where=None, *, emit_text=True):
        p = checked_paragraph(el,parent)
        txt = p.text.strip()
        if emit_text and txt:
            style = (p.style.name or "") if p.style is not None else ""
            prefix = "#" * int(style[-1]) + " " if style.startswith("Heading") and style[-1:].isdigit() else ""
            out.blocks.append(Block(path.name, None, "text", prefix + txt, where=where))
            if paragraph_facts is not None and el in before_flatten:
                paragraph_facts[len(out.blocks)]=before_flatten[el]
        pictures(el, parent, where)

    def walk_cell(tc, parent, where, *, emit_text):
        cell = docx.table._Cell(tc, parent)
        for i, child in enumerate(tc.iterchildren(), 1):
            if child.tag == qn("w:p"):
                paragraph(child, cell, f"{where}/段落{i}", emit_text=emit_text)
            elif child.tag == qn("w:tbl"):
                table(child, cell, f"{where}/表{i}", explicit_location=True)

    def table(el, parent, where, *, explicit_location=False):
        t = docx.table.Table(el, parent);seen_tables.add(el)
        nested = bool(el.xpath(".//w:tbl"))
        rows = list(el.findall(qn("w:tr")))
        physical = [list(row.findall(qn("w:tc"))) for row in rows]
        # A one-cell layout container is not a parameter matrix. Preserve its
        # prose and all child tables in document order. Real multi-cell data
        # tables keep their existing logical grid, including merged values.
        wrapper = nested and len(physical) == 1 and len(physical[0]) == 1
        if not wrapper:
            cells = [[c.text for c in r.cells] for r in t.rows]
            out.blocks.append(Block(path.name, None, "table", md_table(cells), cells=cells,
                                    where=where if explicit_location or nested else None))
            if strict:
                for row in physical:
                    for tc in row:
                        cell=docx.table._Cell(tc,t)
                        for p in tc.findall(qn('w:p')):checked_paragraph(p,cell)
        # Traverse actual XML cells once, never the repeated logical cells of
        # row.cells: a merged cell may otherwise duplicate an entire subtable.
        # Plain cell text already appears in a real data matrix; only layout
        # containers emit that text separately. Embedded images are retained.
        if nested or has_picture(el):
            for r, row in enumerate(physical, 1):
                for c, tc in enumerate(row, 1):
                    walk_cell(tc, t, f"{where}/行{r}/单元格{c}", emit_text=wrapper)

    def story(root,parent,prefix,*,main=False):
        if strict:
            for node in root.iter():
                if node.tag in (qn('w:ins'),qn('w:del'),qn('w:moveTo'),qn('w:moveFrom')):
                    issue(node,'Word存在尚未明确接受/拒绝的修订；不能自行决定有效制度版本')
                elif node.tag in (qn('w:altChunk'),qn('w:object'),qn('w:footnoteReference'),qn('w:endnoteReference')):
                    issue(node,'Word含需展开的嵌入材料、对象或脚注；请提供可核对的完整原件')
            if paragraph_facts is not None:
                paragraph_facts["checkbox_count"]=(paragraph_facts.get("checkbox_count",0)
                    +sum(1 for node in root.iter() if node.tag in (qn("w14:checkbox"),qn("w:checkBox"))))
                for p in root.iter(qn('w:p')):
                    if not any(a.tag==qn('w:sdt') for a in p.iterancestors()):
                        before_flatten[p]=direct_facts(p)
            flatten_visible_controls(root)
        for i,el in enumerate(root.iterchildren(),1):
            if el.tag==qn('w:p'):
                paragraph(el,parent,original_locations.get(el) or (None if main else f'{prefix}/段落{i}'))
            elif el.tag==qn('w:tbl'):
                loc=original_locations.get(el) or f'{prefix}/表{i}'
                table(el,parent,loc,explicit_location=bool(original_locations.get(el) or not main))
        if strict:
            for node in root.iter(qn('w:p')):
                if node not in seen_paragraphs and (any(t.text for t in node.iter(qn('w:t'))) or has_picture(node)):
                    issue(node,'Word原件中存在未进入实际段落/表格目录的可见内容')
            for node in root.iter(qn('w:tbl')):
                if node not in seen_tables:issue(node,'Word原件中存在尚未读取的实际表格')
            for node in root.iter(qn('a:blip')):
                if node not in seen_images:issue(node,'Word原件中存在尚未读取的图像')
    story(d.element.body,d,'正文',main=True)
    if strict:
        from types import SimpleNamespace
        # Headers/footers are actual document stories, not automatically
        # decoration. Process each physical part exactly once.
        for part in d.part.package.parts:
            name=str(part.partname)
            if re.fullmatch(r'/word/(?:header|footer)\d+\.xml',name) and hasattr(part,'element'):
                story(part.element,SimpleNamespace(part=part),name)
    return out


def parse_pptx(path: Path) -> ParsedDoc:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(path))
    out = ParsedDoc(path.name)

    def visit(shape, page):
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for s in shape.shapes:
                visit(s, page)
            return
        if getattr(shape, "has_chart", False) and shape.has_chart:
            ch = shape.chart
            cats = list(ch.plots[0].categories) if ch.plots else []
            rows = [["类别"] + [s.name for s in ch.series]]
            for i, c in enumerate(cats):
                rows.append([c] + [s.values[i] for s in ch.series])
            title = ch.chart_title.text_frame.text if ch.has_title else ""
            out.blocks.append(Block(path.name, page, "chart", (f"图表：{title}\n" if title else "") + md_table(rows), cells=rows))
        elif getattr(shape, "has_table", False) and shape.has_table:
            rows = [[c.text for c in r.cells] for r in shape.table.rows]
            out.blocks.append(Block(path.name, page, "table", md_table(rows), cells=rows))
        elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
            out.blocks.append(Block(path.name, page, "image", image=shape.image.blob, mime=shape.image.content_type))
        elif getattr(shape, "has_text_frame", False) and shape.has_text_frame:
            txt = shape.text_frame.text.strip()
            if txt:
                out.blocks.append(Block(path.name, page, "text", txt))

    for i, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            visit(shape, i)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                out.blocks.append(Block(path.name, i, "text", f"备注：{notes}"))
    return out


def parse_xlsx(path: Path, max_rows: int = 200) -> ParsedDoc:
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    out = ParsedDoc(path.name)
    for i, ws in enumerate(wb.worksheets, start=1):
        rows = [list(r) for r in ws.iter_rows(values_only=True)][:max_rows]
        t = md_table(rows)
        if t:
            out.blocks.append(Block(path.name, i, "table", f"工作表：{ws.title}\n{t}", cells=rows))
    return out


SCAN_CHARS = 30          # PDF 一页读出的文字少于这么多，当作扫描件，整页转成图片交给多模态模型转写
FIGURE_SHARE = 0.15      # 页面里图片占页面面积超过这个比例（截图、图表），整页另附一张图片


def parse_pdf(path: Path, dpi: int = 150, *, reader_version=CURRENT_SOURCE_READER) -> ParsedDoc:
    """文字型 PDF 由程序直接读出文字和表格；扫描件、含截图或图表的页面整页转成图片，交给多模态模型转写。"""
    import pdfplumber

    out = ParsedDoc(path.name)
    strict=reader_version==CURRENT_SOURCE_READER
    if reader_version not in (CURRENT_SOURCE_READER,LEGACY_SOURCE_READER):raise ValueError('不支持的原件读取版本')
    render = []
    with pdfplumber.open(str(path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            tables = page.find_tables()
            boxes = [t.bbox for t in tables]

            def outside(obj, boxes=boxes):
                x = (obj.get("x0", 0) + obj.get("x1", 0)) / 2
                y = (obj.get("top", 0) + obj.get("bottom", 0)) / 2
                return not any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes)
            text = (page.filter(outside).extract_text() or "").strip() if boxes else (page.extract_text() or "").strip()
            if text:
                out.blocks.append(Block(path.name, i, "text", text))
            for j,t in enumerate(tables,1):
                cells = t.extract()
                md = md_table(cells)
                if md:
                    out.blocks.append(Block(path.name, i, "table", md, cells=cells,where=f'第{i}页/表{j}' if strict else None))
                elif strict:out.issues.append({'where':f'第{i}页/表{j}','reason':'PDF检测到实际表格但未取得可核对的表格内容','digest':hashlib.sha256(repr(t.bbox).encode()).hexdigest()})
            area = float(page.width * page.height) or 1.0
            pics = sum(abs((im["x1"] - im["x0"]) * (im["bottom"] - im["top"])) for im in page.images)
            scant=len(text)+sum(len(b.text) for b in out.blocks if b.page==i and b.kind=='table')<SCAN_CHARS
            if strict:
                # An actual image is evidence regardless of area or repeated
                # appearance. Render each physical occurrence (or an entire
                # scan page) instead of discarding a small rule screenshot.
                if scant or page.images and (page.rotation or tuple(page.cropbox)!=tuple(page.mediabox)):
                    # Rendering the actual full page is safer than dropping
                    # pixels with an uncertain crop/rotation transform.
                    render.append((i,None,page.width,page.height))
                elif page.images:
                    ox,oy=page.bbox[:2]
                    render.append((i,[(float(v['x0'])-ox,float(v['top'])-oy,float(v['x1'])-ox,float(v['bottom'])-oy) for v in page.images],page.width,page.height))
            elif scant or pics/area>FIGURE_SHARE:render.append((i,None,page.width,page.height))
    if render:
        import io

        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(path))
        try:
            for i,boxes,width,height in render:
                img = doc[i - 1].render(scale=dpi / 72).to_pil()
                def emit(picture,where):
                    buf=io.BytesIO();picture.save(buf,format='PNG');out.blocks.append(Block(path.name,i,'image',image=buf.getvalue(),mime='image/png',where=where))
                if boxes is None:emit(img,f'第{i}页/整页图像' if strict else None)
                else:
                    for n,(x0,y0,x1,y1) in enumerate(boxes,1):
                        where=f'第{i}页/图像{n}（{x0:g},{y0:g},{x1:g},{y1:g}）'
                        bounds=(max(0,math.floor(x0/width*img.width)),max(0,math.floor(y0/height*img.height)),min(img.width,math.ceil(x1/width*img.width)),min(img.height,math.ceil(y1/height*img.height)))
                        if bounds[2]<=bounds[0] or bounds[3]<=bounds[1]:out.issues.append({'where':where,'reason':'PDF实体图片位置无法形成可核验的可见图像','digest':hashlib.sha256(repr(bounds).encode()).hexdigest()})
                        else:emit(img.crop(bounds),where)
        finally:
            doc.close()
    out.blocks.sort(key=lambda b: (b.page or 0, b.kind == "image"))
    return out


def parse_image(path: Path) -> ParsedDoc:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    return ParsedDoc(path.name, [Block(path.name, None, "image", image=path.read_bytes(), mime=mime)])


def decode_source_text(raw: bytes) -> str:
    """Read a supported actual encoding; never replace undecoded rule bytes."""
    if raw.startswith((b'\xff\xfe\x00\x00',b'\x00\x00\xfe\xff')):
        encodings=('utf-32',)
    elif raw.startswith((b'\xff\xfe',b'\xfe\xff')):
        encodings=('utf-16',)
    else:encodings=('utf-8-sig','gb18030')
    for enc in encodings:
        try:text=raw.decode(enc)
        except UnicodeDecodeError:continue
        if '\x00' not in text:return text
    raise ValueError('文本编码无法完整识别（支持 UTF-8、带 BOM 的 UTF-16/32、GB18030）；请另存为 UTF-8，不能用乱码代替原规则')


def parse_text(path: Path) -> ParsedDoc:
    """纯文本类文件（txt / md / json / csv），如财务确认答复、参数说明。"""
    text=decode_source_text(path.read_bytes())
    return ParsedDoc(path.name, [Block(path.name, None, "text", text)])


PARSERS = {".docx": parse_docx, ".pptx": parse_pptx, ".pdf": parse_pdf, ".xlsx": parse_xlsx, ".xlsm": parse_xlsx,
           ".png": parse_image, ".jpg": parse_image, ".jpeg": parse_image,
           ".txt": parse_text, ".md": parse_text, ".json": parse_text, ".csv": parse_text, ".tsv": parse_text}


def parse_any(path: str | Path, *, reader_version=CURRENT_SOURCE_READER) -> ParsedDoc:
    path = Path(path)
    fn = PARSERS.get(path.suffix.lower())
    if fn is None:
        raise ValueError(f"暂不支持的文件类型：{path.suffix}（支持 {', '.join(PARSERS)}；.doc/.ppt 请先另存为新格式）")
    return fn(path,reader_version=reader_version) if fn in (parse_docx,parse_pdf) else fn(path)
