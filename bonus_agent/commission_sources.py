"""Physical source catalogue for the fixed commission compiler.

Models select coordinates, not copied numeric values or executable code. All
rows and parameter cells are re-read locally. Node prompts see only selected
source blocks; neither prior case drafts nor acceptance amounts are inputs.
"""
from __future__ import annotations

import re
import csv
import io
import json
import hashlib
from dataclasses import dataclass
from pathlib import Path
from collections import Counter
from collections.abc import Mapping
from decimal import Decimal
from functools import cached_property
from contextlib import contextmanager
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

from bonus_agent.parsing.docs import decode_source_text, CURRENT_SOURCE_READER, LEGACY_SOURCE_READER
from openpyxl.utils import get_column_letter, column_index_from_string
from bonus_core.data.table import convert, to_date
from bonus_core.dsl.models import FieldDef
from bonus_agent.source_workbook import (FormulaCell, ExcelErrorCell, unresolved,
                                      read_physical_workbook, rate_literal)


class ChainError(ValueError):
    """A specific, actionable failure of one fixed node."""

    def __init__(self, message, *, finance=False, examples=None, owner=None):
        super().__init__(message)
        self.finance = finance
        self.examples = examples or []
        self.owner=owner


def string(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def number(value, where, *, blank=False):
    if value is None or string(value) == '':
        if blank:
            return None
        raise ChainError(f'{where}：金额/比例为空，需要原材料或空值规则', finance=True)
    try:
        return convert(value, FieldDef(type='number'))
    except ValueError as exc:
        raise ChainError(f'{where}：不是合法数值 {value!r}：{exc}', finance=True) from exc


def month(value, where):
    try:
        return to_date(value).strftime('%Y%m')
    except (ValueError, TypeError) as exc:
        raise ChainError(f'{where}：不能识别月份 {value!r}') from exc


@dataclass
class Sheet:
    id: str
    file: str
    name: str
    rows: list[tuple]
    formats: dict[tuple[int,int],str] | None = None
    merges: tuple = ()
    resolver: object = None

    def _physical(self, row, col):
        if type(row) is not int or type(col) is not int or row<1 or col<1 or row>len(self.rows) or col>len(self.rows[row-1]):
            raise ChainError(f'{self.file}/{self.name}：不存在的单元格 R{row}C{col}')
        return self.rows[row-1][col-1]

    def _display(self, value, row, col, display, *, preview=False):
        if display and self.formats and isinstance(value,(int,float,Decimal)) and not isinstance(value,bool):
            fmt=self.formats.get((row,col),'')
            if fmt:
                try:
                    rate = rate_literal(value, fmt)
                except (ValueError, ArithmeticError) as exc:
                    if preview:
                        return '【数字格式待核验】'
                    from bonus_core.engine.adaptive import ProgramError
                    loc = f'{self.file}/{self.name}!{get_column_letter(col)}{row}'
                    raise ProgramError(
                        f'{loc} 存的是 {value}，数字格式是「{fmt[:120]}」。{exc}，无法确定用哪个比例。'
                        '请在原表核对这格，若应为 5%，可直接输入 5% 并使用普通百分比格式。',
                        owner='scope_mapping', kind='material', location=loc,
                        details={'failure_code':'source_number_format','actual_format':fmt,
                                 'actual_raw':str(value),'demanded_cell':loc}) from exc
                if rate is not None:
                    return rate
            if fmt and re.fullmatch(r'0{2,}',fmt) and Decimal(str(value))==int(value):
                return str(int(value)).zfill(len(fmt))
        return value

    def merge_anchor(self,row,col,*,group_only=False):
        """Find an actual merged cell's anchor, never forward-fill blanks.

        Body group inheritance is limited to one-column vertical merges;
        a horizontally merged amount is not repeated across observations.
        """
        for c1,r1,c2,r2 in self.merges:
            if c1<=col<=c2 and r1<=row<=r2 and (not group_only or c1==c2):
                return r1,c1
        return row,col

    def preview_cell(self, row, col, *, display=True, merge=None):
        """Discovery is structural: show formulas/errors, never their caches."""
        if merge:row,col=self.merge_anchor(row,col,group_only=merge=='group')
        value=self._physical(row,col)
        return str(value) if unresolved(value) else self._display(value,row,col,display,preview=True)

    def literal(self, row, col, *, display=False, merge=None):
        """Read a real coordinate. Preserve styled IDs and percentage units.

        Raw numeric data stay numeric. Only an explicitly requested display
        cell (parameter evidence or an ID field) uses the source number format.
        """
        if merge:row,col=self.merge_anchor(row,col,group_only=merge=='group')
        value=self._physical(row,col)
        if isinstance(value,FormulaCell):
            value=self.resolver.resolve(value)
        elif isinstance(value,ExcelErrorCell):
            from bonus_core.engine.adaptive import ProgramError
            loc=f'{self.file}/{self.name}!{value.coordinate}'
            raise ProgramError(f'{loc} 是当前取数依赖，实际 Excel 单元格为错误值 {value.error}，不是空值或零。',
                               owner='scope_mapping',kind='material',location=loc,
                               details={'failure_code':'source_excel_error','actual_error':value.error,'demanded_cell':loc})
        return self._display(value,row,col,display)

    def header_indices(self,spec):
        h=spec.get('header_row',1);rows=spec.get('header_rows',[h])
        if (not isinstance(rows,list) or not rows or any(type(r) is not int or not 1<=r<=len(self.rows) for r in rows)
                or rows!=sorted(set(rows)) or rows[-1]!=h):
            raise ChainError(f'{self.id}：多层表头须给出实际从上到下的 header_rows，header_row 为最后一层，当前 {rows!r}/{h!r}')
        return rows

    def header_label(self,spec,col,*,verify=False):
        rows=self.header_indices(spec);reader=self.literal if verify else self.preview_cell
        parts=[]
        for r in rows:
            if col>len(self.rows[r-1]):continue
            v=reader(r,col,display=True,merge='header')
            if v not in (None,'') and string(v) not in [string(x) for x in parts]:parts.append(v)
        if len(parts)==1:return parts[0]
        return '_'.join(string(v) for v in parts) if parts else None

    def header_values(self,spec):
        width=max(len(self.rows[r-1]) for r in self.header_indices(spec))
        return [self.header_label(spec,c) for c in range(1,width+1)]

    @cached_property
    def _ranked_headers(self):
        """Content-based headers at actual rows, independent of file names.

        A title/blank prefix must not hide the actual headers. Prefer text
        labels followed by populated data, but keep alternative candidates
        rather than silently deciding an ambiguous multi-header workbook.
        """
        scores=[]
        def label(x):
            return isinstance(x,str) and bool(x.strip()) and len(x.strip())<=120 and not re.fullmatch(r'[+-]?[\d.,]+\s*%?',x.strip())
        for i,row in enumerate(self.rows[:-1]):
            filled=[j for j,x in enumerate(row) if x not in (None,'')]
            if len(filled)<2:continue
            labels=[string(row[j]) for j in filled if label(row[j])]
            if len(labels)<max(2,(len(filled)+1)//2):continue
            next_rows=self.rows[i+1:i+4]
            following=max((sum(j<len(n) and n[j] not in (None,'') for j in filled) for n in next_rows),default=0)
            if following<2:continue
            numeric=max((sum(j<len(n) and n[j] not in (None,'') and not label(n[j]) for j in filled) for n in next_rows),default=0)
            score=(len(labels)/len(filled)*4 + len(set(labels))/len(labels)*2 + following/len(filled)*2 + numeric/len(filled)*3)
            scores.append((score,i+1))
        # The earliest plausible header is also exposed; later repeated
        # sections or all-text records cannot permanently hide it.
        first=scores[0][1] if scores else next((i+1 for i,r in enumerate(self.rows[:-1]) if any(x not in (None,'') for x in r)),1)
        ranked=[i for _,i in sorted(scores,key=lambda t:(-t[0],t[1]))[:8]]
        return tuple(dict.fromkeys([first]+ranked))

    def header_candidates(self, limit=4):
        return list(self._ranked_headers[:limit])

    def profile(self, sample=2, *, compact=False):
        def preview(i):
            return {'row':i,'cells':{get_column_letter(j):string(self.preview_cell(i,j))[:240]
                    for j,x in enumerate(self.rows[i-1],1) if x is not None}}
        candidates=self.header_candidates(2 if compact else 4)
        # Index all physical headers, plus limited sample rows below them.
        visible=list(dict.fromkeys([i for h in candidates for i in range(h,min(len(self.rows),h+(1 if compact else sample))+1)]))
        if not visible:visible=list(range(1,min(len(self.rows),sample+1)+1))
        result=dict(id=self.id, file=self.file, sheet=self.name, rows=len(self.rows),
                    header_candidates=[preview(i) for i in candidates if 1<=i<=len(self.rows)],
                    preview=[preview(i) for i in visible])
        if self.merges:
            result['merged_ranges']=[f'{get_column_letter(c1)}{r1}:{get_column_letter(c2)}{r2}' for c1,r1,c2,r2 in self.merges[:24]]
            result['merged_range_count']=len(self.merges)
            spans={(r1,r2) for _,r1,_,r2 in self.merges if r1 in candidates and r1<r2<=min(len(self.rows),r1+4)}
            spans.update((r,r+1) for r in candidates if r<len(self.rows) and any(a<=r<=b for _,a,_,b in self.merges))
            result['header_layout_candidates']=[{'header_rows':list(range(a,b+1)),'header_row':b,
                'labels':{get_column_letter(c):string(v)[:240] for c,v in enumerate(self.header_values({'header_row':b,'header_rows':list(range(a,b+1))}),1) if v not in (None,'')}}
                for a,b in sorted(spans)[:6]]
        return result

    @cached_property
    def unresolved_columns(self):
        """Physical, non-evaluated formula/error inventory for field planning."""
        found={}
        for r,row in enumerate(self.rows,1):
            for c,value in enumerate(row,1):
                if not unresolved(value):continue
                col=get_column_letter(c);item=found.setdefault(col,{'column':col,'formula_cells':0,'excel_error_cells':0,'first_coordinate':f'{col}{r}'})
                item['formula_cells' if isinstance(value,FormulaCell) else 'excel_error_cells']+=1
        return list(found.values())

    def validate(self, spec, fields, *, allow_empty=False):
        if not isinstance(spec, dict) or spec.get('sheet') != self.id:
            raise ChainError(f'{self.id}：映射必须指向实际工作表 ID')
        header = spec.get('header_row', 1)
        if type(header) is not int or not 1 <= header <= len(self.rows) or (header==len(self.rows) and not allow_empty):
            raise ChainError(f'{self.id}：无效表头行 {header}')
        self.header_indices(spec)
        cols = spec.get('columns') or {}
        for field in fields:
            if field not in cols or cols[field] in ('', None):
                raise ChainError(f'{self.file}/{self.name}：缺少字段 {field}')
        for field, col in cols.items():
            if col in ('', None):
                continue
            if not isinstance(col, str) or not re.fullmatch(r'[A-Z]{1,3}', col):
                raise ChainError(f'{self.id}.{field}：列应使用物理列字母，不是虚构字段 {col!r}')
            i = column_index_from_string(col)
            if self.header_label(spec,i,verify=True) in (None, ''):
                raise ChainError(f'{self.id}.{field}：{col}{header} 不存在或无表头')
        required_cols = [cols[f] for f in fields]
        if len(set(required_cols)) != len(required_cols):
            raise ChainError(f'{self.id}：不同必需字段绑定到同一列 {required_cols}')
        return spec

    def records(self, spec, fields):
        self.validate(spec, fields)
        h = spec.get('header_row', 1)
        indices = {k: column_index_from_string(v) for k, v in spec['columns'].items() if v}
        for n, row in enumerate(self.rows[h:], h+1):
            if all(x in ('', None) for x in row):
                continue
            yield _PhysicalRecord(self,n,indices), f'{self.file}/{self.name}!{n}', row


class _PhysicalRecord(Mapping):
    """Legacy callers already decide which month/key/field is relevant.

    Avoid making a formerly irrelevant formula an implicit dependency when
    constructing that mapping. A value is verified at the actual access.
    """
    def __init__(self,sheet,row,indices):
        self.sheet,self.row,self.indices=sheet,row,indices

    def __getitem__(self,key):
        col=self.indices[key]
        return self.sheet.literal(self.row,col) if col<=len(self.sheet.rows[self.row-1]) else None

    def __iter__(self):return iter(self.indices)

    def __len__(self):return len(self.indices)


@dataclass
class ParameterTable:
    id: str
    file: str
    page: int
    table: int
    title: str
    rows: list[list[str]]
    sheet_name: str = ''
    row_offset: int = 0
    col_offset: int = 0
    physical_sheet: Sheet | None = None
    source_location: str = ''
    # Raw source identities, not inferred award labels. Scope selection can
    # retain the actual table without inheriting another award's page prose.
    title_sources: tuple[tuple[str, str], ...] = ()

    def cell(self, row, col):
        if type(row) is not int or type(col) is not int or not (1 <= row <= len(self.rows)) or not (1 <= col <= len(self.rows[row-1])):
            raise ChainError(f'{self.id}：不存在的参数格 R{row}C{col}')
        if self.physical_sheet is not None:
            return string(self.physical_sheet.literal(row+self.row_offset,col+self.col_offset,display=True))
        return self.rows[row-1][col-1]

    def location(self, row, col):
        if self.sheet_name:
            return f'{self.file}/{self.sheet_name}!{get_column_letter(col+self.col_offset)}{row+self.row_offset}'
        if self.source_location:
            return f'{self.file}/{self.source_location}/R{row}.C{col}'
        return f'{self.file}/P{self.page}.T{self.table}.R{row}.C{col}'

    def profile(self):
        return dict(id=self.id, file=self.file, page=self.page, title=self.title,
                    sheet=self.sheet_name or None, origin=self.location(1,1),
                    rows=[{'row':i, 'cells':row} for i,row in enumerate(self.rows,1)])


@contextmanager
def source_read_guard(path):
    """Keep actual file/parser failures separate from formula binding errors."""
    from bonus_core.engine.adaptive import ProgramError
    try:yield
    except ProgramError:raise
    except Exception as exc:
        known=isinstance(exc,(OSError,UnicodeError,BadZipFile,ParseError,csv.Error,ValueError)) or type(exc).__name__ in ('PackageNotFoundError','XMLSyntaxError','PDFSyntaxError','PDFPasswordIncorrect','PdfiumError','InvalidFileException')
        code='source_file_read' if known else 'source_parser_internal'
        message=(f'《{path.name}》原件读取未完成（{type(exc).__name__}）：{exc}。'
            + ('请先核对实际文件能否正常打开、编码或格式是否完整；不使用乱码或假数据。' if known else '读取实现出现异常；不据此判定业务规则或材料一定有误。'))
        raise ProgramError(message,owner='scope_mapping',kind='material' if known else 'contract',location=path.name,
            details={'failure_code':code,'file':path.name,'error_type':type(exc).__name__}) from exc


class Catalog:
    @classmethod
    def for_saved_contract(cls, paths, state):
        """Only exact historical replay may use the original reader."""
        contract=state.get('adaptive_basis_contract') or state
        return cls(paths,reader_version=contract.get('source_reader_version',LEGACY_SOURCE_READER))

    def __init__(self, paths, *, reader_version=CURRENT_SOURCE_READER):
        if reader_version not in (CURRENT_SOURCE_READER,LEGACY_SOURCE_READER):
            raise ChainError('不支持的原件读取版本；请重新核验实际材料。',owner='scope_mapping')
        self.reader_version=reader_version
        strict=reader_version==CURRENT_SOURCE_READER
        self.sheets, self.tables, self.blocks = {}, {}, {}
        self.unreadable_blocks=[]
        self.decorative_blocks=[]
        self.finance_excluded_blocks=[]
        self.unreadable_structures=[]
        self.authorized_image_exclusions={}
        self.formula_evidence=[]
        self.image_sources={}
        deferred_tables=[]
        deferred_blocks=[]
        self.paths = [Path(p) for p in paths]
        for path in self.paths:
            with source_read_guard(path):
                suffix = path.suffix.lower()
                if suffix in ('.xlsx', '.xlsm'):
                    annotations=[];issues=[]
                    for name,rows,formats,merges,resolver in read_physical_workbook(path,self.formula_evidence,
                            **({'annotations':annotations,'issues':issues} if strict else {})):
                        sid = f'S{len(self.sheets)+1}'
                        self.sheets[sid] = Sheet(sid,path.name,name,rows,formats,merges,resolver)
                        # A literal rule instruction is evidence. An unresolved
                        # formula marker is neither a quote nor a source value.
                        # Rule/mixed rows are resolved only after actual inventory
                        # selects them as operative rule inputs.
                        if len(rows)<=100 and max(map(len,rows),default=0)<=5:
                            rich=[r for r in rows if len(r)>1 and isinstance(r[1],str) and len(r[1])>=12]
                            if len(rich)>=3:
                                for i,row in enumerate(rows,1):
                                    if any(unresolved(x) for x in row):continue
                                    self._block(path.name,f'{name}!{i}',' | '.join(string(x) for x in row if x is not None))
                    for where,raw in annotations:deferred_blocks.append((path.name,where,raw))
                    self.unreadable_structures.extend({'file':path.name,**issue} for issue in issues)
                elif suffix in ('.csv','.tsv'):
                    decoded=decode_source_text(path.read_bytes())
                    try:dialect=csv.Sniffer().sniff(decoded[:8192],delimiters=',;\t')
                    except csv.Error:dialect=csv.excel
                    if suffix=='.tsv':dialect=csv.excel_tab
                    rows=[tuple(r) for r in csv.reader(io.StringIO(decoded,newline=''),dialect)]
                    if rows:
                        sid=f'S{len(self.sheets)+1}'
                        self.sheets[sid]=Sheet(sid,path.name,path.stem,rows)
                elif suffix=='.json':
                    raw=decode_source_text(path.read_bytes())
                    try:value=json.loads(raw)
                    except json.JSONDecodeError as exc:raise ChainError(f'{path.name} JSON 数据不合法：{exc}') from exc
                    # Structured record arrays are a business data source, not a
                    # prompt blob. Other JSON documents remain literal text.
                    arrays={'records':value} if isinstance(value,list) else {k:v for k,v in value.items() if isinstance(v,list)} if isinstance(value,dict) else {}
                    tables={k:v for k,v in arrays.items() if v and all(isinstance(x,dict) and all(not isinstance(z,(list,dict)) for z in x.values()) for x in v)}
                    if tables and (isinstance(value,list) or set(tables)==set(value)):
                        for name,records in tables.items():
                            headers=list(dict.fromkeys(k for row in records for k in row))
                            rows=[tuple(headers),*[tuple(row.get(k) for k in headers) for row in records]]
                            sid=f'S{len(self.sheets)+1}';self.sheets[sid]=Sheet(sid,path.name,str(name),rows)
                    else:
                        self._block(path.name,'JSON原文',raw)
                elif suffix == '.pptx':
                    from pptx import Presentation
                    from pptx.enum.shapes import MSO_SHAPE_TYPE
                    prs=Presentation(path)
                    pictures=[]
                    def visit_nested(shape,page,title,native,title_sources):
                        if shape.shape_type==MSO_SHAPE_TYPE.GROUP:
                            for child in shape.shapes:visit_nested(child,page,title,native,title_sources)
                        elif shape.has_table:
                            deferred_tables.append((path.name,page,shape.shape_id,title,[[c.text for c in r.cells] for r in shape.table.rows],'',title_sources))
                        elif getattr(shape,'has_chart',False):
                            chart=shape.chart
                            cats=list(chart.plots[0].categories) if chart.plots else []
                            rows=[['类别']+[s.name for s in chart.series]]+[[str(c)]+[string(s.values[i]) for s in chart.series] for i,c in enumerate(cats)]
                            deferred_tables.append((path.name,page,shape.shape_id,title,rows,'',title_sources))
                        elif shape.shape_type==MSO_SHAPE_TYPE.PICTURE:
                            where=f'第{page}页/{shape.name}/{shape.shape_id}'
                            blob=shape.image.blob;mime=shape.image.content_type
                            if strict and any((shape.crop_left,shape.crop_right,shape.crop_top,shape.crop_bottom)):
                                # Equal embedded blobs are not necessarily
                                # equal visible pictures when cropped.
                                try:
                                    from PIL import Image
                                    import math
                                    im=Image.open(io.BytesIO(blob))
                                    bounds=(math.floor(shape.crop_left*im.width),math.floor(shape.crop_top*im.height),
                                            math.ceil((1-shape.crop_right)*im.width),math.ceil((1-shape.crop_bottom)*im.height))
                                    if not (0<=bounds[0]<bounds[2]<=im.width and 0<=bounds[1]<bounds[3]<=im.height):
                                        raise ValueError('图像裁剪超出可核验原图边界')
                                    buffer=io.BytesIO();im.crop(bounds).save(buffer,format='PNG');blob=buffer.getvalue();mime='image/png'
                                except Exception as exc:
                                    self.unreadable_structures.append({'file':path.name,'where':where,
                                        'reason':f'PPT图片实际裁剪无法完整读取：{type(exc).__name__}；请提供实际可见图像',
                                        'digest':hashlib.sha256(shape._element.xml.encode()).hexdigest()})
                            self.image_sources[(path.name,where)]=(blob,mime)
                            pictures.append({'file':path.name,'where':where,'page':page,
                                'digest':hashlib.sha256(blob).hexdigest(),'area':float(shape.width*shape.height/(prs.slide_width*prs.slide_height)),'native_content':native})
                        elif shape.has_text_frame and shape.text.strip():deferred_blocks.append((path.name,f'第{page}页/{shape.name}',shape.text.strip()))
                        elif strict and shape.shape_type in (MSO_SHAPE_TYPE.LINKED_PICTURE,MSO_SHAPE_TYPE.EMBEDDED_OLE_OBJECT,MSO_SHAPE_TYPE.LINKED_OLE_OBJECT,MSO_SHAPE_TYPE.MEDIA,MSO_SHAPE_TYPE.DIAGRAM,MSO_SHAPE_TYPE.IGX_GRAPHIC):
                            self.unreadable_structures.append({'file':path.name,'where':f'第{page}页/{shape.name}/{shape.shape_id}',
                                'reason':'PPT含尚未展开的链接图像、嵌入对象、媒体或图示，需要可读取的实际材料',
                                'digest':hashlib.sha256(shape._element.xml.encode()).hexdigest()})
                    for page,sl in enumerate(prs.slides,1):
                        prose = [s.text.strip() for s in sl.shapes if s.has_text_frame and s.text.strip()]
                        title = ' | '.join(prose)
                        title_sources=tuple((self._block(path.name,f'第{page}页',s),s) for s in prose)
                        for index, s in enumerate((s for s in sl.shapes if s.has_table),1):
                            tid = f'T{len(self.tables)+1}'
                            self.tables[tid] = ParameterTable(tid,path.name,page,index,title,[[c.text for c in r.cells] for r in s.table.rows],title_sources=title_sources)
                        native=bool(prose or any(s.has_table for s in sl.shapes))
                        for shape in sl.shapes:
                            if shape.shape_type in (MSO_SHAPE_TYPE.PICTURE,MSO_SHAPE_TYPE.GROUP) or getattr(shape,'has_chart',False):
                                visit_nested(shape,page,title,native,title_sources)
                            elif strict and not shape.has_table and not shape.has_text_frame:
                                visit_nested(shape,page,title,native,title_sources)
                        if strict:
                            def other_image_refs(shapes):
                                for shape in shapes:
                                    if shape.shape_type==MSO_SHAPE_TYPE.GROUP:other_image_refs(shape.shapes)
                                    elif shape.shape_type!=MSO_SHAPE_TYPE.PICTURE and any(x.tag.rsplit('}',1)[-1]=='blip' for x in shape._element.iter()):
                                        self.unreadable_structures.append({'file':path.name,'where':f'第{page}页/{shape.name}/{shape.shape_id}',
                                            'reason':'PPT含非标准图片填充或嵌入图像，当前无法证明完整可见内容；请提供可直接核对的图像或原生文字',
                                            'digest':hashlib.sha256(shape._element.xml.encode()).hexdigest()})
                            other_image_refs(sl.shapes)
                        # Speaker notes can carry an operative rule. Append after
                        # original block IDs for compatibility with saved v1 contracts.
                        if sl.has_notes_slide:
                            notes=sl.notes_slide.notes_text_frame.text.strip()
                            if notes:deferred_blocks.append((path.name,f'第{page}页备注',notes))
                    counts=Counter(v['digest'] for v in pictures)
                    for item in pictures:
                        item['repeat_count']=counts[item['digest']]
                        if not strict and item['area']<=.02 and item['repeat_count']>=2 and item['native_content']:
                            # Small identical branding element repeated beside
                            # native material; keep the structural evidence.
                            self.decorative_blocks.append({**item,'reason':'多页同一图像指纹、占版面不超过2%、所在页有独立原生文字/表格'})
                        else:self.unreadable_blocks.append({**item,'reason':'图像可能含未转写业务规则；需可核对原文或真实排除确认'})
                elif suffix in ('.md','.txt'):
                    # Keep headings on their own, preserving line locations.
                    for n, line in enumerate(decode_source_text(path.read_bytes()).splitlines(),1):
                        self._block(path.name,f'第{n}行',line)
                else:
                    from bonus_agent.parsing.docs import parse_any
                    doc = parse_any(path,reader_version=self.reader_version)
                    self.unreadable_structures.extend({'file':path.name,**issue} for issue in doc.issues)
                    title='';title_sources=()
                    for idx, block in enumerate(doc.blocks,1):
                        place=block.where or str(block.page if block.page is not None else idx)
                        raw_id=self._block(path.name,place,str(block.text or ''))
                        if block.kind=='text':
                            title=block.text[:240]
                            title_sources=((raw_id,title),) if raw_id else ()
                        if block.kind in ('table','chart') and block.cells:
                            deferred_tables.append((path.name,block.page or idx,idx,title,[[string(x) for x in r] for r in block.cells],block.where or '',title_sources))
                        if block.kind=='image':
                            # Keep the actual bytes out of the text/model inventory.
                            if block.image:
                                key=(path.name,place)
                                if strict and key in self.image_sources:
                                    self.unreadable_structures.append({'file':path.name,'where':place,'reason':'同一原件位置出现多处图像，尚未取得独立物理坐标','digest':hashlib.sha256(block.image).hexdigest()})
                                self.image_sources[key]=(block.image,block.mime)
                            self.unreadable_blocks.append({'file':path.name,'where':place,'digest':hashlib.sha256(block.image).hexdigest() if block.image else '',
                                'reason':'图像型材料未提供可核对的文字或物理表格'})
        # Every spreadsheet is addressable as a data source; smaller matrices
        # also get rule-table IDs. Large rule matrices remain addressable via
        # physical sheet cells in the adaptive compiler. Append T IDs after the
        # original PPT tables so old frozen contracts keep their coordinates.
        for sheet in self.sheets.values():
            if len(sheet.rows)>200 or max(map(len,sheet.rows),default=0)>32:continue
            if not sheet.rows:continue
            for h in sheet.header_candidates(1):
                if len(sheet.rows)-h<1:continue
                rows=[[string(sheet.preview_cell(i,j)) for j in range(1,len(sheet.rows[i-1])+1)]
                      for i in range(h,len(sheet.rows)+1)]
                tid=f'T{len(self.tables)+1}'
                self.tables[tid]=ParameterTable(tid,sheet.file,0,1,f'{sheet.file} / {sheet.name}',rows,sheet.name,h-1,physical_sheet=sheet)
        for file,page,index,title,rows,location,title_sources in deferred_tables:
            tid=f'T{len(self.tables)+1}';self.tables[tid]=ParameterTable(tid,file,page,index,title,rows,source_location=location,title_sources=title_sources)
        for file,place,text in deferred_blocks:self._block(file,place,text)
        from bonus_agent.recovery import fingerprint
        # Take the physical inventory before derived rule units, scope or
        # financial answers can mutate the activity catalogue.
        self.physical_images=tuple({k:v for k,v in i.items() if k in ('file','where','digest')}
                                   for i in [*self.unreadable_blocks,*self.decorative_blocks])
        self.physical_source_digest=fingerprint({
            'reader':self.reader_version,'blocks':self.blocks,
            'tables':{tid:{'file':t.file,'location':t.location(1,1),'rows':t.rows,'title_sources':t.title_sources} for tid,t in self.tables.items()},
            'images':self.physical_images,'unreadable_structures':self.unreadable_structures})

    def _block(self, file, place, text):
        text = str(text).strip()
        if text:
            uid=f'R{len(self.blocks)+1}'
            self.blocks[uid] = dict(file=file, where=place, text=text)
            return uid

    def table(self, id):
        if id not in self.tables:
            raise ChainError(f'原始制度中不存在表格 {id!r}，请使用当前节点给出的 ID')
        return self.tables[id]

    def sheet(self, spec):
        sid = spec.get('sheet') if isinstance(spec,dict) else None
        if not isinstance(sid,str) or sid not in self.sheets:
            named=[f'{s.id} = 《{s.file}》/{s.name}' for s in self.sheets.values() if isinstance(sid,str) and s.name.casefold()==sid.casefold()]
            available=named or [f'{s.id} = 《{s.file}》/{s.name}' for s in self.sheets.values()]
            raise ChainError(f'合同 sheet={sid!r} 不是本次原件的唯一工作表ID；该物理表名可能实际存在。请使用真实S编号而非修改表名大小写。实际来源：'+ '；'.join(available))
        return self.sheets[sid]

    def profiles(self, keywords=(), sample=2):
        def preferred(s):
            headers=' '.join(str(s.rows[i-1]) for i in s.header_candidates() if 1<=i<=len(s.rows))
            return not keywords or any(k.casefold() in (s.file+' '+s.name+' '+headers).casefold() for k in keywords)
        matches={s.id:preferred(s) for s in self.sheets.values()}
        ranked=sorted(self.sheets.values(),key=lambda s:not matches[s.id])
        # Keywords rank, never hide. Unfamiliar names still expose their true
        # header coordinates and a sample, so a new source can be bound.
        return dict(index=[dict(id=s.id,file=s.file,sheet=s.name,rows=len(s.rows)) for s in self.sheets.values()],
                    previews=[dict(s.profile(sample,compact=not matches[s.id]),preferred=matches[s.id]) for s in ranked])

    def sources(self, keywords=(), *, table_keywords=()):
        # Original documents only. Authorized amendments and exact feedback
        # excerpts are attached explicitly to their responsible node.
        blocks={k:v for k,v in self.blocks.items() if k.startswith('R') and (not keywords or any(w.casefold() in v['text'].casefold() for w in keywords))}
        tables=[v.profile() for v in self.tables.values() if table_keywords and any(w.casefold() in (v.title+' '+str(v.rows[0])).casefold() for w in table_keywords)]
        return dict(text=blocks,tables=tables)

    def evidence(self, contract, required, allowed):
        ev=contract.get('evidence') or {}
        for key in required:
            source=ev.get(key)
            if not isinstance(source,dict) or source.get('id') not in allowed:
                raise ChainError(f'{key} 缺少本节点提供的实际原文 ID')
            raw=self.blocks[source['id']]['text']
            quote=source.get('quote')
            norm=lambda x:re.sub(r'\s+','',str(x))
            if not quote or norm(quote) not in norm(raw):
                raise ChainError(f'{key} 的引用不在 {source["id"]} 原文：{raw[:300]}')
        return {k:dict(**self.blocks[v['id']],quote=v['quote']) for k,v in ev.items() if isinstance(v,dict) and v.get('id') in self.blocks and 'quote' in v}


def project_key(row, where):
    key=(month(row.get('month'),where), string(row.get('code')),string(row.get('customer')),string(row.get('product')))
    if any(not p for p in key) or any('|' in p for p in key):
        raise ChainError(f'{where}：项目四键不完整或包含分隔符 {key}')
    return '|'.join(key)


def pivot_label(value):
    return string(value) in ('总计','合计','Grand Total','(空白)','（空白）')


def population(catalog, mapping, period, policy):
    """Only sales create projects. Reference tables never create entities."""
    sheet=catalog.sheet(mapping['sales']); rows=[]; excluded=Counter()
    for row, where, raw in sheet.records(mapping['sales'], ('month','code','customer','product','region','amount','currency','fx','series')):
        if pivot_label(row.get('month')):
            excluded['透视汇总/占位']+=1;continue
        if month(row['month'],where)!=period:
            excluded['非本期']+=1;continue
        if string(row.get('exclude')) in policy['filter']['exclude_values']:
            excluded['书面排除标记']+=1;continue
        if where in getattr(catalog,'excluded_sales',()):
            excluded['已确认的明细排除']+=1;continue
        amt=number(row['amount'],where)
        if policy['filter']['exclude_zero'] and amt==0:
            excluded['零销售']+=1;continue
        key=project_key(row,where)
        if not string(row.get('region')):
            raise ChainError(f'{where}：项目区域为空',finance=True)
        rows.append(dict(key=key,amount=amt,region=string(row['region']),customer=string(row['customer']),
                         code=string(row['code']),product=string(row['product']),currency=string(row['currency']),
                         fx=number(row['fx'],where,blank=True),series=string(row['series']),where=where))
    if not rows:
        raise ChainError('当期有效销售集合为空，核对期间及销售表/排除列')
    return rows,dict(excluded)
