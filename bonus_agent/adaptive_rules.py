"""Material coverage and literal-formula contracts for adaptive compilation.

Coverage is a closed ledger of real source units -> operative clauses ->
executed plan components. Non-operative source units are recorded and reviewed
too. For literal arithmetic expressions we additionally compile every original
symbol and compare the actual expression tree, not merely a matching quote.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal as D
import re
import unicodedata
from openpyxl.utils import get_column_letter, column_index_from_string

from bonus_agent.commission_sources import string
from bonus_core.dsl.models import to_decimal
from bonus_core.engine.adaptive import ProgramError,contract,names


PHASES=('scope_mapping','reference_mapping','project_policy','coefficient_policy','hold_policy','roster','export')
KINDS={'policy','formula','table','validation','output'}
SOURCE_KINDS={'data','rule','mixed','output','context'}
LEVELS={'source','primary','person','report'}
OPERATIONS={'population','binding','calculation','adjustment','funding','assignment','validation','parameter','report'}
# Only unambiguous schema labels can be skipped without model review. A
# native table need not have a header: a short first row, even one with no
# percent sign, can be the first real rate or a text-only business rule.
HEADER_LABELS={
    '表名','数据表','字段','字段名','列名','列','唯一键','主键','外键','编号','名称','序号','类别','类型',
    '条件','范围','区间','档位','上限','下限','比例','费率','系数','单位','金额','参数','数值','值','指标',
    '规则','公式','含义','定义','说明','备注','用途','适用范围','参数名称','指标名称','参数值','参数单位',
    'table','tablename','field','fieldname','column','columnname','key','primarykey','foreignkey',
    'uniquekey','id','name','type','category','condition','range','interval','band','salesband',
    'lowerbound','upperbound','rate','ratio','factor','value','amount','unit','parameter','metric',
    'rule','formula','description','definition','notes','remark','purpose',
}


def attach_authorized_rules(catalog,versions):
    """Expose actual, scoped financial decisions as first-class source units."""
    for version in versions:
        sid='Rrev_'+str(version['id'])
        statement=version.get('statement') or f'{version.get("label",version["field"])}：{version["value"]}'
        catalog.blocks[sid]={'file':'财务正式规则修订','where':str(version['id']),'text':statement,
                             'authority':dict(version),'phase':version.get('owner')}


def attach_image_authority(catalog,questions):
    for q in questions:
        if hasattr(q,'model_dump'):q=q.model_dump(mode='json')
        if q.get('related')!='scope_mapping' or q.get('withdrawn') or q.get('answer')!='确认列出的图像仅为装饰或说明，不含核算规则':continue
        sources=[f'{i["file"]}/{i["where"]}' for i in catalog.unreadable_blocks if f'{i["file"]}/{i["where"]}' in q.get('text','') or any(e.get('ok') and e.get('file')==f'{i["file"]}/{i["where"]}' for e in q.get('evidence',[]))]
        if sources:catalog.authorized_image_exclusions[q['id']]={'sources':sources,'answer':q['answer']}


def _remove_quote(raw,quote):
    """Remove an exact normalized span, retaining all other original clauses."""
    chars=[];positions=[]
    for i,c in enumerate(raw):
        for x in normalized(c):chars.append(x);positions.append(i)
    target=normalized(quote);joined=''.join(chars)
    if not target or target not in joined:return raw,False
    intervals=[];start=0
    while (at:=joined.find(target,start))>=0:
        intervals.append((positions[at],positions[at+len(target)-1]+1));start=at+len(target)
    for a,b in reversed(intervals):raw=raw[:a]+raw[b:]
    return raw,True


def normalized(text):
    return re.sub(r'\s+','',unicodedata.normalize('NFKC',str(text)).translate(str.maketrans({'×':'*','÷':'/','−':'-','–':'-','＝':'='})))


def structural_header(cells):
    labels=[normalized(string(c)).lower() for c in cells if string(c).strip()]
    return len(labels)>1 and all(label in HEADER_LABELS for label in labels)


def matrix_header(cells,following):
    """A native matrix can have a blank corner and category or interval axes.

    Recognize the physical header only from its actual shape and following
    numeric cells, never from a particular product, role, or business title.
    """
    if len(cells)<3 or string(cells[0]).strip():return False
    labels=[normalized(string(c)) for c in cells[1:] if string(c).strip()]
    if len(labels)<2 or len(set(labels))!=len(labels):return False
    categorical=not any(re.search(r'\d|%|=|[+/]',x) or _has_arithmetic(x) for x in labels)
    # An interval axis is equally a structural header. Plain scalar values
    # (e.g. 0.8, 1.0) are NOT an axis, even if the corner happens to be empty.
    intervals=all(re.search(r'\d',x) and re.search(r'[<>≤≥~～]|\d-\d|以上|以下|以内|以內|含|\d%?\+$',x) for x in labels)
    if not (categorical or intervals):return False
    for row in following[:4]:
        if len(row)>=len(cells) and string(row[0]).strip() and sum(bool(re.fullmatch(r'[+-]?[\d.,]+%?',normalized(string(c)))) for c in row[1:])>=2:
            return True
    return False


def explicit_binding_assertions(text):
    """Recognize unambiguous, global physical-layout and amount-unit requirements.

    These are compiler assertions, not inferred financial policies. A paragraph
    may contain both document descriptions and a binding directive. The latter
    must retain its original scope and be verified against the actual contract.
    Other prose is still interpreted and independently reviewed by the model.
    """
    n=normalized(text)
    if re.match(r'^(?:示例|例如|举例|废止规则|旧规则)',n):return []
    result=[];domain=None;all_tables=False
    # Preserve the actual input/output domain across adjacent phrases. Output
    # display in 万元 is not authorization to scale incoming monetary values.
    for segment in re.split(r'[。；;，,]',n):
        inputs=list(re.finditer(r'(?:原始|输入|业务)(?:材料|数据|表|金额|字段)|源(?:表|文件|数据)',segment))
        reports=list(re.finditer(r'输出|报表|结果表|展示|显示',segment))
        any_table=bool(re.search(r'(?:所有|全部|各)(?:输入|业务|工作|数据)*表',segment))
        new_domain=('report' if reports and (not inputs or reports[-1].start()>inputs[-1].start()) else
                    'input' if inputs else 'input' if any_table and domain!='report' else domain)
        if new_domain!=domain:all_tables=False
        domain=new_domain
        if domain!='input':continue
        all_tables=all_tables or any_table
        if all_tables:
            for kind,pattern in (
                ('header_row',r'第(\d+)行(?:为|是|作为)(?:列)?表头'),
                ('data_start',r'第(\d+)行(?:起|开始)(?:为|是)?(?:正式)?数据'),
            ):
                for m in re.finditer(pattern,segment):result.append({'kind':kind,'value':int(m[1]),'source':m[0]})
        units=r'(万元|亿元|元)'
        pattern=r'(?:(?:所有|全部|各)金额(?:列)?(?:的)?单位(?:均|统一|皆)?|金额(?:列)?(?:的)?单位(?:均|统一|皆))(?:为|是|[:：])(?:人民币)?'+units
        matches=list(re.finditer(pattern,segment))
        if all_tables and not matches:
            matches=list(re.finditer(r'金额(?:列)?(?:的)?单位(?:为|是|[:：])(?:人民币)?'+units,segment))
        for m in matches:result.append({'kind':'money_unit','value':{'元':'raw','万元':'wan','亿元':'yi'}[m[1]],'source':m[0]})
    return result


def sparse_source_columns(sheet, *, limit=8):
    """Bounded physical evidence for side-column notes in a business ledger."""
    counts=defaultdict(int);cells=defaultdict(list)
    for r,row in enumerate(sheet.rows,1):
        for c,value in enumerate(row,1):
            if value in (None,''):continue
            counts[c]+=1
            if counts[c]<=limit:
                cells[c].append({'cell':f'{get_column_letter(c)}{r}','text':string(sheet.literal(r,c,display=True))[:500]})
    # Entire nonempty row coverage, not a guessed continuation below a note.
    return {get_column_letter(c):{'nonempty_count':n,'cells':cells[c]} for c,n in counts.items()
            if n<=limit and n<len(sheet.rows) and any(len(x['text'])>=12 for x in cells[c])}


def source_index(catalog):
    """No keyword gate: index all sheets and actual document/table units."""
    sheets=[]
    for s in catalog.sheets.values():
        profile={**s.profile(1,compact=True),'sparse_columns':sparse_source_columns(s)}
        # Short tables can be classified from every actual physical row,
        # rather than extrapolating rules from the first few sample rows.
        if len(s.rows)<=24 and sum(len(string(v)) for row in s.rows for v in row)<=5000:
            profile['all_rows']=[{'row':i,'cells':{get_column_letter(j):string(s.literal(i,j,display=True))[:180]
                for j,v in enumerate(row,1) if v not in (None,'')}} for i,row in enumerate(s.rows,1)]
        sheets.append(profile)
    docs=defaultdict(lambda:{'text_units':[],'tables':[],'unreadable':[]})
    for k,v in catalog.blocks.items():
        if not k.startswith('R'):continue
        docs[v['file']]['text_units'].append({'id':k,'where':v['where'],'preview':v['text'][:180]})
    for k,t in catalog.tables.items():
        if not t.sheet_name:docs[t.file]['tables'].append({'id':k,'page':t.page,'title':t.title[:220],'headers':t.rows[:1],'rows':len(t.rows)})
    for item in catalog.unreadable_blocks:docs[item['file']]['unreadable'].append({k:v for k,v in item.items() if k!='digest'})
    for item in getattr(catalog,'decorative_blocks',[]):docs[item['file']].setdefault('decorative',[]).append({'where':item['where'],'reason':item['reason'],'repeat_count':item['repeat_count']})
    for path in catalog.paths:docs[path.name]
    # The source inventory decides which sheets carry data/rules. It needs
    # the directory of documents, not every paragraph; the next nodes will
    # inspect every actual source unit in small chunks.
    for doc in docs.values():
        entries=doc['text_units'];doc['text_unit_count']=len(entries);doc['text_units']=entries[:4]
    return {'sheets':sheets,'documents':dict(docs)}


def validate_source_inventory(catalog,proposal,*,sheet_ids=None,include_images=True):
    contract(proposal,required=('sheets','unreadable'),label='来源覆盖清单',owner='scope_mapping')
    sheets=proposal['sheets']
    expected_sheets=set(catalog.sheets) if sheet_ids is None else set(sheet_ids)
    if not expected_sheets.issubset(catalog.sheets):raise ProgramError('来源清单分片包含不存在的表',owner='scope_mapping')
    if not isinstance(sheets,dict) or set(sheets)!=expected_sheets:
        have=set(sheets) if isinstance(sheets,dict) else set()
        raise ProgramError(f'来源清单必须覆盖本组每张真实表；漏 {sorted(expected_sheets-have)}；多 {sorted(have-expected_sheets)}',owner='scope_mapping')
    for sid,s in sheets.items():
        contract(s,required=('kind','reason','rule_ranges'),optional=('rule_cells',),label=f'{sid} 材料作用',owner='scope_mapping')
        if s['kind'] not in SOURCE_KINDS or not isinstance(s['reason'],str) or not s['reason'].strip():raise ProgramError(f'{sid} 未明确数据/规则用途',owner='scope_mapping')
        ranges=s['rule_ranges']
        if not isinstance(ranges,list):raise ProgramError(f'{sid} 规则范围必须为物理行段',owner='scope_mapping')
        seen=set()
        for pair in ranges:
            if not isinstance(pair,list) or len(pair)!=2 or any(type(x) is not int for x in pair) or not 1<=pair[0]<=pair[1]<=len(catalog.sheets[sid].rows):raise ProgramError(f'{sid} 规则行范围无效 {pair!r}',owner='scope_mapping')
            for n in range(pair[0],pair[1]+1):
                if n in seen:raise ProgramError(f'{sid} 规则行范围重叠',owner='scope_mapping')
                seen.add(n)
        rule_cells=s.get('rule_cells',[]);sheet=catalog.sheets[sid]
        if not isinstance(rule_cells,list) or any(not isinstance(a,str) or not re.fullmatch(r'[A-Z]{1,3}[1-9]\d*',a) for a in rule_cells) or len(set(rule_cells))!=len(rule_cells):
            raise ProgramError(f'{sid} 规则单元格必须为不重复的实际坐标，如 L1',owner='scope_mapping')
        for a in rule_cells:
            m=re.fullmatch(r'([A-Z]+)(\d+)',a);r=int(m[2]);c=column_index_from_string(m[1])
            if r>len(sheet.rows) or c>len(sheet.rows[r-1]) or not string(sheet.rows[r-1][c-1]):
                raise ProgramError(f'{sid} {a} 实际为空或不存在；请从物理预览和 sparse_columns 的真实非空坐标选择规则',owner='scope_mapping',kind='coverage',location=f'{sheet.file}/{sheet.name}!{a}')
            if r in seen:raise ProgramError(f'{sid} 规则单元格 {a} 已包含于整行规则范围，不得重复',owner='scope_mapping')
        if s['kind']=='mixed' and not (ranges or rule_cells):raise ProgramError(f'{sid} 混合材料必须指出实际规则行或单元格',owner='scope_mapping')
        if s['kind'] not in ('mixed','rule','output') and (ranges or rule_cells):raise ProgramError(f'{sid} 数据表规则须按 mixed 分类',owner='scope_mapping')
        if s['kind']=='rule':
            # A full rule table is always covered in full. Whether a first
            # row is a structural header is decided at the clause level.
            # The reviewer cannot accidentally exclude a valid unseen rule.
            s['rule_ranges']=[];s['rule_cells']=[]
    # An image-only rule is not a readable source. Never infer a rate from a
    # page label. The financial answer can explicitly identify it as context or
    # supply a readable transcription; no automatic guessed disposition.
    if include_images and catalog.unreadable_blocks:
        expected={f'{v["file"]}/{v["where"]}' for v in catalog.unreadable_blocks}
        decisions=proposal['unreadable']
        if not isinstance(decisions,dict) or set(decisions)!=expected:raise ProgramError(f'仍有未覆盖的图像材料：{sorted(expected)}',owner='scope_mapping',kind='material')
        for key,value in decisions.items():
            authority=value.get('authority') if isinstance(value,dict) else None
            authorized=getattr(catalog,'authorized_image_exclusions',{}).get(authority,{})
            if not isinstance(value,dict) or value.get('kind')!='context' or not value.get('reason') or key not in authorized.get('sources',[]):
                raise ProgramError(f'{key} 缺少可读取规则，需提供原件文字/表格或真实确认其不参与核算',owner='scope_mapping',kind='material')
    elif proposal['unreadable'] not in ({},[]):raise ProgramError('图像清单包含不存在的材料',owner='scope_mapping')
    return proposal


def administrative_preamble(text):
    """Recognize a document's authority/scope preamble, not a business rule.

    Every constituent sentence must be demonstrably administrative. A
    preamble containing an actual rate, formula, rounding operation or
    other substantive obligation is deliberately not classified here.
    """
    clauses=[normalized(x) for x in re.split(r'[。；;\n]',str(text)) if normalized(x)]
    if not clauses or not re.match(r'^(?:本|该|此)(?:文件|说明|文档|附件|记录).{0,45}(?:记录|汇总|整理|说明).{0,65}(?:确认|答复|决议|口径|规则)',clauses[0]):return False
    allowed=[
        r'^(?:本|该|此)(?:文件|说明|文档|附件|记录).{0,45}(?:记录|汇总|整理|说明).{0,65}(?:确认|答复|决议|口径|规则)$',
        r'^适用(?:范围)?(?:于)?[:：]?(?:本批|本期|\d{4}[-年]\d{1,2}(?:月)?(?:[~～至到-]\d{4}[-年]\d{1,2}(?:月)?)?)$',
        r'^.{0,45}(?:待确认事项|待澄清事项|口径冲突|规则冲突).{0,45}(?:以下|下列|本说明|本文件).{0,30}(?:为准|执行)$',
        r'^(?:原|旧|此前|之前).{0,45}(?:说明|口径).{0,45}(?:确认|修订|扩展|替代).{0,35}(?:下列|以下|本批|本期|全期).{0,15}(?:口径|规则)$',
        r'^(?:其他|其余|剩余).{0,24}规则.{0,16}(?:按|沿用).{0,12}(?:原材料|原制度|原规则)(?:处理|执行|核算)?$',
    ]
    return all(not re.search(r'[%％=＝]|四舍五入.{0,8}\d+位|计算公式|数值为',x) and any(re.fullmatch(p,x) for p in allowed) for x in clauses)


def mark_contiguous_report_fields(units):
    """Keep physical report-list continuation lines in their real section.

    A bare list of column names is an output obligation when the adjoining
    original report heading explicitly introduces those columns. It is not
    a new arithmetic formula, and cannot be downgraded to context merely
    because the model sees one list line without its preceding heading.
    """
    from bonus_agent.adaptive_report_layout import split_fields
    from bonus_agent.adaptive_record_detail import _record_span
    def output_header(cells):
        labels=[normalized(c) for c in cells if str(c).strip()]
        return (len(labels)==2 and bool(re.fullmatch(r'(?:输出|报表)(?:层次|模块|章节|内容|类别|项目)',labels[0]))
                and bool(re.fullmatch(r'(?:必需|必要|必备|必须|输出|所需)(?:字段|列|列名)',labels[1])))
    for u in units.values():
        if u.get('authority') or u.get('superseded_entirely'):continue
        raw=u.get('active_text',u['text']);context={'file':u.get('file'),'where':u.get('where'),'text':raw}
        if u.get('table') and output_header(u.get('table_header',[])):
            if u.get('row')==1:u['structural_header']=True
            else:u['report_field_list']=context
            continue
        lines=[x for x in str(raw).splitlines() if x.strip()]
        if lines and lines[0].strip().startswith('|') and output_header([x.strip() for x in lines[0].strip().strip('|').split('|')]):
            u['report_field_list']=context;continue
        if not u.get('table') and _record_span(raw) and re.search(r'(?:逐条|逐笔|逐行)\s*(?:输出|列出|列示)|(?:输出|列出|列示)\s*每(?:条|笔|行)',raw):
            u['report_field_list']=context
    headings=re.compile(r'^\s*(?:\d+[.、]\s*)?(?:原始列|计算列|备注列|项目列|输出列|项目字段|订单字段|合同字段)(?:\s*[（(][^）)\n]*[）)])?\s*[：:]')
    active={};report_context=set()
    def fields(text):
        labels=split_fields(text)
        return len(labels)>=2 and all(len(x)<=62 and not re.search(r'需要|应当|按照|根据|如果|必须|每个项目|一行|不能|不可以|[。；;]',x) for x in labels)
    for uid,u in units.items():
        if u.get('authority') or u.get('table') or u.get('superseded_entirely'):continue
        where=str(u.get('where',''));line=re.fullmatch(r'第(\d+)行|(\d+)',where)
        if not line:continue
        n=int(line[1] or line[2]);file=u.get('file');raw=u.get('active_text',u['text']).strip()
        if re.search(r'结果.{0,25}输出|输出.{0,25}(?:模块|报表|表格|列)|核算底稿|Excel|报表',raw,re.I):report_context.add(file)
        if (head:=headings.match(raw)) and file in report_context:
            context={'file':file,'where':where,'text':raw}
            active[file]=(n,context)
            tail=raw[head.end():].strip()
            if fields(tail.rstrip('。')) or re.search(r'Excel.{0,25}公式|每列.{0,25}公式',raw,re.I):
                u['report_field_list']=context
            continue
        current=active.get(file)
        if current and n==current[0]+1 and not re.match(r'^\s*(?:\d+[.、]|[-*#])',raw) and fields(raw.rstrip('。')):
            u['report_field_list']=current[1];active[file]=(n,current[1]);continue
        active.pop(file,None)


def rule_units(catalog,inventory):
    """Enumerate actual rule units, including spreadsheet and parameter rows.

    Synthetic unit IDs denote physical source positions, not invented rules.
    A document's text clauses and its native parameter rows are kept separate.
    """
    validate_source_inventory(catalog,inventory)
    units={k:dict(v) for k,v in catalog.blocks.items() if k.startswith('R') and not v.get('source_segment')}
    covered={(v['file'],v['where'],normalized(v['text'])) for v in units.values()}
    for sid,s in inventory['sheets'].items():
        if s['kind'] not in ('rule','mixed','output'):continue
        sheet=catalog.sheets[sid]
        ranges=s['rule_ranges'] or ([[1,len(sheet.rows)]] if s['kind']!='mixed' and not s.get('rule_cells') else [])
        for start,end in ranges:
            for row in range(start,end+1):
                raw=' | '.join(string(sheet.literal(row,col,display=True)) for col in range(1,len(sheet.rows[row-1])+1) if sheet.rows[row-1][col-1] is not None).strip()
                where=f'{sheet.name}!{row}'
                signature=(sheet.file,where,normalized(raw))
                if raw and signature not in covered:
                    uid=f'{sid}R{row}';units[uid]={'file':sheet.file,'where':where,'text':raw};covered.add(signature)
        for a in s.get('rule_cells',[]):
            m=re.fullmatch(r'([A-Z]+)(\d+)',a);row=int(m[2]);col=column_index_from_string(m[1])
            raw=string(sheet.literal(row,col,display=True));where=f'{sheet.name}!{a}'
            signature=(sheet.file,where,normalized(raw))
            if signature not in covered:
                uid=f'{sid}C{a}';units[uid]={'file':sheet.file,'where':where,'text':raw};covered.add(signature)
    for tid,t in catalog.tables.items():
        if t.sheet_name:continue  # spreadsheet source rows already addressable
        for row,cells in enumerate(t.rows,1):
            raw=' | '.join(map(string,cells)).strip()
            if raw:
                unit={'file':t.file,'where':t.location(row,1),'text':raw,'table':tid,'row':row,'title':t.title,
                      'table_header':[string(c) for c in t.rows[0]]}
                # Header labels are preserved at the actual parameter cells,
                # but are not meant to become standalone business equations.
                if row==1 and len(t.rows)>1 and (structural_header(cells) or matrix_header(cells,t.rows[1:])):
                    unit['structural_header']=True
                units[f'{tid}R{row}']=unit
    # A real version deliberately replaces only the selected original clause.
    # Other clauses in the same cell/paragraph remain operative. The original
    # bytes and prior approval stay in historical evidence.
    revisions=[v['authority'] for v in units.values() if v.get('authority')]
    for revision in revisions:
        old=revision.get('original_quote');source_text=revision.get('original_unit_text')
        if not old or not source_text:continue  # a newly added rule, not a replacement
        for uid,unit in units.items():
            if unit.get('authority') or normalized(unit['text'])!=normalized(source_text):continue
            active,removed=_remove_quote(unit.get('active_text',unit['text']),old)
            if removed:
                unit['active_text']=active;unit.setdefault('superseded_by',[]).append(revision['id'])
                unit['superseded_entirely']=not re.sub(r'[\s|。；;,，:：()（）]+','',active)
    mark_contiguous_report_fields(units)
    units=segment_long_rule_units(units)
    from bonus_agent.adaptive_primary import annotate_direct_primary
    annotate_direct_primary(units)
    for uid,unit in units.items():
        if not unit.get('authority') and administrative_preamble(unit.get('active_text',unit['text'])):
            unit['administrative_preamble']=True
        catalog.blocks[uid]=unit
    return units


def segment_long_rule_units(units,*,target=4200):
    """Partition only at complete physical sentences; retain every character and provenance.

    Native cells, financial answers, replacements and inseparable formulas
    must remain whole. An irreducible large unit is rejected by the request
    admission gate, not silently truncated. Relative offsets are zero-based.
    """
    result={}
    for uid,u in units.items():
        raw=u['text']
        if len(raw)<=target or any(k in u for k in ('authority','table','active_text','report_field_list','structural_header')):
            result[uid]=u;continue
        ends=[];depth=0
        for i,char in enumerate(raw):
            if char in '([{（【｛':depth+=1
            elif char in ')]}）】｝':depth=max(0,depth-1)
            elif depth==0 and char in '。！？\n':ends.append(i+1)
        ends=sorted(set(ends+[len(raw)]))
        # Greedy contiguous sentence spans, not character/byte truncation.
        start=0;parts=[]
        while start<len(raw):
            candidates=[x for x in ends if start<x<=start+target]
            end=max(candidates) if candidates else next(x for x in ends if x>start)
            parts.append((start,end));start=end
        if len(parts)<=1:result[uid]=u;continue
        for n,(start,end) in enumerate(parts,1):
            result[f'{uid}P{n}']={**u,'text':raw[start:end],'source_segment':{'parent':uid,'start':start,'end':end,'ordinal':n,'count':len(parts),
                'preceding_context_only':raw[max(0,start-400):start],'following_context_only':raw[end:min(len(raw),end+400)]}}
    return result


def unit_chunks(units,*,max_chars=4800,max_units=8):
    """Small deterministic chunks; no accumulated conversation history."""
    chunk={};size=0
    for uid,unit in units.items():
        cost=len(unit['text'])+len(unit.get('title',''))+100
        if chunk and (len(chunk)>=max_units or size+cost>max_chars):
            yield chunk;chunk={};size=0
        chunk[uid]=unit;size+=cost
    if chunk:yield chunk


def _has_arithmetic(text):
    """A footnote marker or a bare signed literal is not a binary expression."""
    return bool(re.search(r'[\w%)](?:[*/+\-])(?:[+\-])?[\w(]',text) or re.search(r'(?i)(?:ROUND|MIN|MAX|ABS|IF)\(',text))


def _non_arithmetic_declaration(segment):
    # A report heading followed by a colon-delimited list names output
    # categories. A '+' within a category label is not a monetary formula.
    if '=' not in segment and '|' in segment and re.fullmatch(r'[^|:：]+\|[^|:：]+[:：][^=]+',segment) and '、' in segment:return True
    if '=' not in segment:return False
    lhs,rhs=segment.split('=',1);lhs=lhs.rsplit('|',1)[-1]
    # Equality of a category/code in a conditional is not assignment to a
    # monetary formula. Identifier-composition requirements are key bindings.
    if re.match(r'(?i)^(?:当|若|如果|假如|仅当|if|when)',lhs) and re.fullmatch(r'[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+',rhs):return True
    fields=rhs.rstrip(')）').split('+')
    if len(fields)>1 and all(re.fullmatch(r'[\w]+',x) for x in fields):
        if re.search(r'(?:编号|标识|主键|唯一键|组合键|ID)$',lhs,re.I):return True
        if re.search(r'每(?:个|笔|项)[^。；;]{1,30}一行',segment) and re.search(r'(?:项目|订单|合同|客户|对象)$',lhs):return True
    return False


def _ledger_identifier_tail(segment):
    """A compact product/composite ID among actual record values is not a formula.

    An explicit equality or a labeled short formula row still requires complete
    mathematical coverage. Do not infer arithmetic from punctuation in codes.
    """
    parts=segment.split('|')
    if len(parts)<4:return False
    tail=parts[-1]
    plausible=(any(re.fullmatch(r'[+-]?\d+(?:\.\d+)?',v) for v in parts[:-1])
            and bool(re.fullmatch(r'[A-Za-z0-9_().+*/\-]+',tail))
            and bool(re.search(r'[A-Za-z]',tail)) and bool(re.search(r'\d',tail))
            and not re.match(r'(?i)(?:ROUND|MIN|MAX|ABS|IF)\(',tail)
            and not any(re.search(r'(?i)公式|formula',v) for v in parts[:-1]))
    if not plausible:return False
    # Prove the compact key is a concatenation of actual preceding fields.
    # A multi-column table may also contain a genuine ASCII arithmetic
    # expression; do not suppress it simply because digits occur in symbols.
    return any(tail==''.join(parts[i:j]) for i in range(len(parts)-2) for j in range(i+2,len(parts)))


def explicit_formulas(text):
    """Recognize an explicit RHS, not a prose mention of percentage/units.

    Strict formula obligations are compiled below. Ambiguous prose remains an
    operative clause requiring an independent semantic review.
    """
    n=normalized(str(text).replace('\n','；'));result=[]
    ledger_tail=n.split('|')[-1] if _ledger_identifier_tail(n) else None
    # A native worksheet may separate the indicator label and formula by |.
    # Commas inside MIN/MAX/ROUND are argument separators. A comma AFTER
    # the balanced expression starts explanatory prose, not another operand.
    segments=[];start=0;depth=0
    for i,char in enumerate(n):
        if char in '([':depth+=1
        elif char in ')]':depth=max(0,depth-1)
        if depth==0 and char in '。；;，,':
            if char==',' and i and n[i-1].isdigit() and re.match(r'\d{3}(?!\d)',n[i+1:]):continue
            segments.append(n[start:i]);start=i+1
    segments.append(n[start:])
    for segment in segments:
        rhs=None
        if _non_arithmetic_declaration(segment):continue
        if '=' in segment:rhs=segment.split('=',1)[1]
        elif '|' in segment and not _ledger_identifier_tail(segment) and (ledger_tail is None or segment.split('|')[-1]!=ledger_tail):
            tail=segment.split('|')[-1]
            if _has_arithmetic(tail):rhs=tail
        arithmetic=rhs and _has_arithmetic(rhs)
        if arithmetic:
            # Numeric band labels are parameter tables, not formulas.
            if re.fullmatch(r'[\d%万亿元.,<>+=-]+',rhs):continue
            result.append(rhs.strip(',，:：'))
    return list(dict.fromkeys(result))


def explicit_formula(text):
    found=explicit_formulas(text)
    return found[0] if found else None


def _formula_lhs(quote,formula):
    if not formula:return ''
    text=normalized(quote);at=text.find(formula)
    if at<0:return ''
    # Native worksheets often separate the indicator label and expression
    # with a literal column separator rather than '='.
    prefix=text[:at].rstrip('=|')
    return re.split(r'[。；;，,|：:]',prefix)[-1]


def _native_parameter_row(source):
    """A literal native rule-table row, not an arbitrary financial-data row."""
    if not source.get('table') or source.get('structural_header') or source.get('row',0)<2:return False
    cells=source['text'].split('|')
    if len(cells)<2 or not normalized(cells[0]):return False
    numeric=r'[+-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:%|‰)?'
    if any(re.fullmatch(numeric,normalized(c)) for c in cells[1:]):return True
    # Native allocation matrices can use multiple conditional rate lines
    # in one cell (e.g. coefficient followed by its applicable branch).
    # Whitespace/line boundaries are physical, not new formula prose.
    conditional=0
    for c in cells[1:]:
        lines=[line.strip() for line in c.splitlines() if line.strip()]
        if len(lines)>1 and all(re.fullmatch(numeric+r'\s*[^\d%‰=+*/\n][^\n]*',line) for line in lines):
            conditional+=1
    return conditional>0


def _native_parameter_owner(source):
    """Read explicit table purpose from original headers/title, not meaning.

    Column context outranks surrounding slide prose. Mixed/unknown tables
    still require an actual model classification; no rates, roles, dates or
    dataset IDs are inferred from familiar business examples.
    """
    if not _native_parameter_row(source):return None
    def purposes(text):
        text=normalized(text).casefold();found=set()
        if re.search(r'(?:角色|人[员員]|[员員]工|个人|個人|收款人|岗位|崗位)[^|；;]{0,14}(?:系[数數]|係[数數]|提成率|[费費]率|分成比例|分配比例|份[额額])',text):
            return {'roster'}
        if re.search(r'(?:分成|分配)(?:比例|比率|份[额額])|角色(?:份[额額]|比例|分成|分配)|(?:人[员員]|[员員]工|个人|個人)(?:分成|分配)比例|role(?:share|allocation)|allocationshare',text):found.add('roster')
        if re.search(r'系[数數]|係[数數]|coefficient|factor',text):found.add('coefficient_policy')
        if re.search(r'阶梯|階梯|提成率|[费費]率|[奖獎][励勵]点数|commissionrate|tierrate|tieredrate',text):found.add('project_policy')
        return found
    header=source.get('table_header') or []
    found=set().union(*(purposes(x) for x in header))
    if not found:found=purposes(source.get('title',''))
    return next(iter(found)) if len(found)==1 else None


def _primary_money_flow(quote,lhs,*,level,kind):
    """Explicit monetary balance/hold/distribution is downstream of metrics.

    Only use an actual money target or action in the original clause. A
    physical lookup or a person's allocation is not a project funding rule.
    """
    if level in ('person','report') or kind=='output':return False
    text=normalized(quote)
    if re.search(r'角色|人[员員]|[员員]工|个人|個人|收款人|姓名|名单|名[冊册]|按人|每人|负责人|負責人|执行人|執行人',text):return False
    target=r'(?:提成|奖金|獎金|佣金|奖励|獎勵)(?:奖)?(?:总金额|總金額|总额|總額|合计|合計|池)|(?:正常|实际|本次|本期)?(?:可分配|應發|应发|待发|待發|正常分配)|暂扣|暫扣|冻结|凍結|扣留'
    if lhs and re.search(target,lhs):return True
    if lhs and not re.search(r'整笔(?:记|計)|整筆(?:記|計)|记为.{0,20}(?:暂扣|冻结)|記為.{0,20}(?:暫扣|凍結)|(?:正常分配|可分配)(?:金额|金額)?为',text):return False
    if explicit_binding_assertions(quote) or re.search(r'(?:关联|關聯|匹配)',text) and re.search(r'四键|字段|编码|編碼|主键|主鍵|编号|編號|列',text):
        return False
    # A label followed by a computation/decision in the adjacent rule cell
    # is equivalent to a prose formula, even without an explicit equal sign.
    first=text.split('|',1)[0]
    if '|' in text and re.search(target,first) and re.search(r'金额|金額|提成|奖金|獎金|分配|扣|冻结|凍結',text.split('|',1)[1]):return True
    return bool(re.search(target,text) and re.search(r'=|计算|計算|记为|記為|计入|計入|分开记|分開記|单列|單列|整笔|整筆|四舍五入|四捨五入|补发|補發|冻结(?:奖金|提成)|凍結(?:獎金|提成)|(?:可分配|正常分配|应发|應發)(?:金额|金額)?为',text))


def _reference_only_excluded(text):
    text=normalized(text)
    reference=re.search(r'(?:参考|參考|辅助|輔助|补充|補充)(?:数据|數據|表|资料|資料)',text)
    main_absent=re.search(r'(?:销售单|銷售單|销售明细|銷售明細|订单|訂單|主集合|主数据|主數據|主对象|主對象|主表)(?:里|裡|中|内|內)?(?:并|並)?(?:没有|沒有|不存在|未包含|无|無)',text)
    excluded=re.search(r'不(?:参与|參與|纳入|納入)(?:核算|计算|計算|统计|統計)|不(?:影响|影響|新增)(?:结果|結果|项目|項目|对象|對象)',text)
    return bool(reference and main_absent and excluded)


def standalone_reference_population_boundary(text):
    """A complete, literal reference-only exclusion is an executable duty.

    Do not rely on a model to distinguish this from background commentary.
    Restrict automatic recovery to a self-contained source sentence; a
    compound paragraph with other financial instructions must keep them too.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(text)).rstrip('。.')
    outcome=r'不(?:(?:参与|參與|纳入|納入)(?:核算|计算|計算|统计|統計)|(?:影响|影響|新增)(?:结果|結果|项目|項目|对象|對象))'
    pattern=(r'(?:若|如果|对于)?(?:参考|參考|辅助|輔助|补充|補充)(?:数据|數據|表|资料|資料)(?:里|裡|中|内|內)?(?:有|存在)'
             r'[^。；;]{0,45}(?:但|而)(?:在)?(?:销售单|銷售單|销售明细|銷售明細|订单|訂單|主集合|主数据|主數據|主对象|主對象|主表)'
             r'(?:里|裡|中|内|內)?(?:并|並)?(?:没有|沒有|不存在|未包含|无|無)[^。；;,]{0,35}[,、]?(?:一律|均|都|则)?'+outcome+r'(?:[,、]'+outcome+r')*')
    return bool(_reference_only_excluded(q) and re.fullmatch(pattern,q))


def explicit_primary_marker_exclusion(quote,source_text=''):
    """Exact source column/value filters belong to the primary population."""
    q=normalized(quote);source=normalized(source_text or quote)
    if not re.search(r'销售明细|销售单|订单明细|交易明细|主数据|主表|原始业务明细',source):return False
    if re.search(r'例如|示例|是否|待确认|(?:人员|员工|个人|分配)(?:名单|名册)',q):return False
    return bool(re.search(r'「[^」]+」列(?:值)?(?:为|等于|标记为)「[^」]+」[^。；;]{0,80}?(?:不参与(?:核算|计算|统计)|不纳入(?:核算|计算|统计)|均排除|全部排除)',q))


def explicit_primary_month_partitions(quote):
    """Literal mutually exclusive monthly source-file partitions.

    Only a complete declaration and its physical preservation/deduplication
    notes are recognized. Other instructions must retain separate ownership.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.')
    parts=[p for p in re.split(r'[。；;]+',q) if p]
    if not parts:return None
    m=re.fullmatch(r'(?:[\d一二两三四五六七八九十]+份)?(?:销售|订单|交易|业务|出货|发货)(?:明细|数据)?(?:文件|来源文件|数据文件|来源|表)(?:分别)?覆盖(?:互斥|互不重叠|不重叠|不交叉)的?月份[:：](.+)',parts[0])
    if not m:return None
    partitions=[]
    for text in re.split(r'[,、]',m[1]):
        hit=re.fullmatch(r'(\d{1,2})(?:[-~至到](\d{1,2}))?月',text)
        if not hit:return None
        lo,hi=int(hit[1]),int(hit[2] or hit[1])
        if not 1<=lo<=hi<=12:return None
        partitions.append(list(range(lo,hi+1)))
    if len(partitions)<2 or sum(map(len,partitions))!=len(set(x for p in partitions for x in p)):return None
    tails=(r'(?:原始|原有)表头和全部物理行(?:均|都)?保留|保留(?:原始|原有)表头和全部物理行',
           r'(?:不要|不得|禁止)(?:叠加透视(?:表|数据)?(?:或|及|和))?重复导入(?:相同|重复)?(?:销售|订单|交易|业务|原始)数据')
    if not all(any(re.fullmatch(p,t) for p in tails) for t in parts[1:]):return None
    return partitions


def explicit_rounding_precisions(quote):
    """Precision tokens witnessed by an actual rounding instruction.

    A Chinese count such as 两位（元） is a numeric precision, not a rate.
    Restrict interpretation to a rounding/amount-retention phrase.
    """
    q=normalized(quote);cn={'零':0,'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8}
    result={int(m[1]) if m[1].isdigit() else cn[m[1]] for m in re.finditer(r'(?:四舍五入(?:保留)?|保留)(?:到|至)?(?:小数点后)?([0-8零一二两三四五六七八])位',q)}
    if re.search(r'保留(?:到|至)分|(?:汇总|累计)(?:值|金额)?(?:保留)?(?:到|至)分',q):result.add(2)
    return result


def explicit_person_rounding_clause(quote):
    """Rounding/reconciliation of actual recipients requires their amounts.

    A reconciliation against the theoretical allocation total does not turn
    a per-person rounding obligation into project-level arithmetic. Do not
    infer a person stage merely from a future role distribution mentioned
    after a project's own rounding rule.
    """
    q=normalized(quote)
    if not re.search(r'舍入|四舍五入|保留到分|保留至分|到分',q):return False
    if re.search(r'逐(?:人|员工|人员|个人)(?:分别)?(?:舍入|四舍五入|保留到分|保留至分)',q):return True
    if re.search(r'按(?:实际)?(?:人员|员工|个人|收款人|姓名)(?:唯一)?(?:身份|编号|ID)?[^。；;]{0,25}(?:汇总|累计|合计)',q):
        return not bool(re.search(r'(?:每个|逐个|逐笔|每笔)项目[^。；;]{0,35}(?:四舍五入|保留到分|舍入)',q))
    if re.fullmatch(r'(?:各)?待分配(?:项|金额|份额)按(?:各自|其|自身)?(?:累计|汇总)(?:值|金额)?(?:保留)?(?:到|至)分(?:[,，]舍入差额单列)?[。.]?',q):return True
    return bool(re.search(r'(?:人员|个人|员工)(?:与|及|和)(?:各)?待分配(?:项|金额)?[^。；;]{0,30}(?:汇总|累计|合计)',q))


def explicit_role_amount_clause(quote):
    """A project amount multiplied by role rate and personal share is attribution."""
    text=normalized(quote)
    if '。' in text.rstrip('。'):return False
    return bool(re.search(r'(?:角色|岗位|崗位)(?:金额|金額|奖金|獎金|提成|分配金额)',text)
        and re.search(r'(?:角色|岗位|崗位)(?:比例|费率|費率|份额|份額|分成比例)',text)
        and re.search(r'(?:个人|個人|人员|人員|员工|員工)(?:份额|份額|比例|分配比例)',text)
        and re.search(r'乘|\*',text)
        and re.search(r'(?:项目|項目|合同|订单|訂單|主对象).{0,12}(?:分配|可分配|应得|應得)(?:金额|金額|奖金|獎金)',text))


def explicit_pending_conservation_clause(quote):
    """Pending attribution is part of the confirmed project pool, not a deduction."""
    text=normalized(quote)
    if '。' in text.rstrip('。'):return False
    text=re.sub(r'^(?:[-*]|\d+[.、)])','',text)
    return bool(re.match(r'(?:项目|項目|主对象|合同|订单|訂單)(?:正常|可分配|分配)?(?:金额|金額|总额|總額).{0,15}(?:包含|包括|含有).{0,15}(?:未分配|待分配)(?:份额|份額|金额|金額|部分)',text)
        and re.search(r'(?:不能|不得|不可).{0,40}(?:待分配|未分配).{0,40}(?:人员池|人員池|实名人员|實名人員|已分配).{0,20}(?:当成|當成|作为|作為|等同|替代).{0,15}(?:项目|項目|订单|合同)(?:总金额|总额|總額|金额|金額)',text))


def explicit_pending_assignment_clause(quote):
    text=normalized(quote)
    if '。' in text.rstrip('。'):return False
    return bool(re.match(r'(?:未提供|缺少|未明确|没有).{0,35}(?:名单|名單|姓名|人名).{0,25}(?:份额|份額|金额|金額|比例).{0,25}(?:单列|單列|记为|記為|列为|挂账|保留).{0,30}(?:待分配|未分配)',text))


def explicit_unfilled_role_destination(quote):
    """The explicitly missing named role's share stays in recipient routing.

    Require the same actual role in both the absence condition and transferred
    portion, and an explicit pool/pending destination. A whole-project hold or
    deduction is not equivalent and must retain its own funding obligation.
    """
    text=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。;；.')
    role=r'[\u4e00-\u9fff]{1,24}?(?:负责人|負責人|执行人|執行人|经理|經理|主管|代表|专员|專員|岗位|崗位|角色)'
    destination=r'[“”"「」『』]?(?:[\u4e00-\u9fff]{0,30}(?:奖金|獎金)(?:包|池)|待分配|未分配)[“”"「」『』]?'
    return bool(re.fullmatch(r'(?:如|若|如果|当)(?:该|該|本)?(?:区|區|区域|區域|地区|地區|部门|部門|团队|團隊)?'
        r'(?:没有|沒有|无|無|缺少|未指定|未设置|未設置)(?P<role>'+role+r')[,;；]'
        r'(?:则|則)?(?:会|會)?(?:把|将|將)?(?P=role)(?:的)?(?:对应|對應)?(?:部分|份额|份額|分配金额|分配金額|提成|奖金|獎金)'
        r'(?:算入|归入|歸入|计入|計入|并入|併入|转入|轉入|记入|記入)'+destination,text))


def explicit_closed_debt_membership(quote,source_text=''):
    """A closed debt-list predicate controls withholding, not population."""
    q=normalized(quote);source=normalized(source_text)
    if not re.search(r'欠款|未回款|未付款',q+' '+source) or re.search(r'例外|豁免|除外|另行|部分.{0,12}不冻结',q):return False
    match=re.search(r'(?:清单|名单)内.{0,16}冻结.{0,16}未列.{0,12}不冻结',q)
    if not match:return False
    tail=q[match.end():].strip('。.;；,')
    return not tail or bool(re.fullmatch(r'(?:其余|其他)(?:暂扣|扣减|冻结)(?:仍|继续)?按(?:现行|原有|原)(?:的)?规则(?:执行|计算)?',tail))


def explicit_primary_reference_authority(quote):
    """An actual primary ledger is the object authority for coefficients."""
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。')
    m=re.fullmatch(r'(?:所有|全部|各|各项)?(?:考核|业绩|調整|调整|任务|計獎|计奖)?(?:系数|系數|係数|係數)(?:都|均)?以(?P<source>[^,;。:]{1,75})为准',q)
    if not m or not re.search(r'销售订单|销售单|銷售單|订单明细|订单表|业务订单|业务明细|主表|主数据|主业务',m['source']):return None
    return m['source']


def explicit_reference_coefficient_selection(quote):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。')
    return bool(re.fullmatch(r'(?:每个|逐个|逐)(?:项目|订单|合同|主对象|对象)(?:均|都)?(?:按|根据|依据)(?:实际|相应|当前|本次|本批)?规则(?:去)?(?:从|在)?参考(?:数据|表|资料)(?:里|中|内)?(?:取|获取|读取|匹配|查找)(?:相应|对应|实际|各项)?(?:的)?(?:考核|计奖|调整)?(?:系数|係数|系數)',q))


def normalize_compound_source_clauses(source,selected):
    """Decompose complete recognized source sentences before model routing.

    Only fully recognized compositions are changed, and every emitted quote
    is an actual contiguous substring. Scope and reference binding, a
    withholding predicate, allocation conservation and output layout are
    distinct actions even when a financial document puts them in one row.
    """
    if source.get('authority') or source.get('superseded_entirely') or source.get('structural_header') or source.get('administrative_preamble'):return
    raw=source.get('active_text',source['text']).strip()
    def clause(quote,level,operation,kind='policy'):
        return {'quote':quote,'meaning':quote,'kind':kind,'level':level,'operation':operation}
    if standalone_reference_population_boundary(raw):
        selected.update(disposition='operative',reason='原件明确排除仅存在于参考表的记录；这是主集合的实际执行约束，不是背景说明',
            clauses=[clause(raw,'source','population')])
        return
    if explicit_primary_month_partitions(raw):
        selected.update(disposition='operative',reason='原文明示主明细文件月段互斥，程序检查实际物理行的月份和重复来源',
            clauses=[clause(raw,'source','validation','validation')])
        return
    # Keep any complete sentence in a compound source from being silently
    # classified as context. Do not infer the other sentences' meanings.
    closure_sentences=[p.strip() for p in re.findall(r'[^。]+(?:。|$)',raw) if standalone_reference_population_boundary(p.strip())]
    if closure_sentences and not any(_reference_only_excluded(c.get('quote','')) for c in selected.get('clauses',[]) if isinstance(c,dict)):
        if selected.get('disposition')=='context':
            raise ProgramError('实际原文含明确参考范围排除义务，不能整段作为背景；须完整保留其余原文义务',owner='scope_mapping',kind='coverage',details={'required_actual_quotes':closure_sentences})
        if selected.get('disposition')=='operative':selected['clauses'].extend(clause(q,'source','population') for q in closure_sentences)
    authority=re.fullmatch(r'(?:[-*]\s*)?(?P<base>[^：:]+)[：:]\s*(?P<lookup>[^：:]+)',raw)
    if authority and explicit_primary_reference_authority(authority['base']) and explicit_reference_coefficient_selection(authority['lookup']):
        selected.update(disposition='operative',reason='原文分别明确真实主业务来源权威和逐对象参考系数取值',
            clauses=[clause(authority['base'],'source','binding'),clause(authority['lookup'],'primary','adjustment')])
        return
    # A complete list-review paragraph has explicit binding and membership,
    # optionally preceded by the snapshot applicability statement and
    # followed by a separate reaffirmation of existing deduction rules.
    m=re.fullmatch(r'(?:\d+[.、]\s*)?'
        r'(?P<period>(?:本批|本次|本期)[^。；;]{1,120}(?:累计回顾|回顾核算|累计核算)[。]\s*)?'
        r'(?P<binding>(?:以|按)[^。；;]{1,160}(?:匹配|关联)(?:欠款|未回款|未付款)(?:清单|名单))[；;]\s*'
        r'(?P<member>(?:清单|名单)内[^，,；;。]{0,18}冻结[，,]\s*未列[^。；;]{0,18}不冻结)[。.]?\s*'
        r'(?P<carry>(?:其余|其他)(?:暂扣|扣减|冻结)(?:仍|继续)?按(?:现行|原有|原)(?:的)?规则(?:执行|计算)?[。.]?)?',raw)
    if m:
        binding=raw[m.start('period') if m['period'] else m.start('binding'):m.end('binding')]
        parts=[clause(binding,'source','binding'),clause(m['member'],'primary','adjustment')]
        if m['carry']:parts.append(clause(m['carry'],'primary','funding'))
        selected.update(disposition='operative',reason='实际原文明确区分清单/键绑定、项目冻结条件与原有资金规则',clauses=parts)
        return
    sentences=[p.strip() for p in re.findall(r'[^。]+(?:。|$)',raw) if p.strip()]
    if len(sentences)<2:return
    parts=[]
    for q in sentences:
        n=normalized(q)
        if explicit_pending_conservation_clause(q):parts.append(clause(q,'person','validation','validation'))
        elif explicit_pending_assignment_clause(q):parts.append(clause(q,'person','assignment'))
        elif re.fullmatch(r'(?:保留|输出|展示|列示)[^。；;]{0,80}(?:核算|计算|分配)明细(?:及|和|与)[^。；;]{0,40}(?:人员|个人|员工)[^。；;]{0,35}(?:汇总|合计)[^。；;]{0,15}金额[。.]?',n):
            parts.append(clause(q,'report','report','output'))
        else:return
    if {p['level'] for p in parts}=={'person','report'}:
        selected.update(disposition='operative',reason='原文同时含输出要求、待分配人员归属和资金守恒；按真实独立句义拆分',clauses=parts)


def zero_business_clause(quote):
    """An explicit zero *primary population* policy, not a person's zero-pay rule."""
    s=normalized(quote)
    if re.search(r'员工|每人|每位|人员|个人|employee|per person',s,re.I):return False
    return bool(re.search(r'(?:没有|无|不存在|零)(?:任何)?(?:有效|符合.{0,18}条件的?|合格|纳入核算的?)?(?:业务|订单|项目|交易|销售记录|销售明细).{0,28}(?:不产生|不计提|不计发|无需核算|(?:奖金|提成|计提金额)(?:为|按|计为)[零0])',s)
        or re.search(r'\bno\s+(?:eligible|qualifying|valid)\s+(?:orders|projects|transactions|sales|records)\b.{0,60}\b(?:zero|0|no)\s+(?:commission|bonus)\b',s,re.I))


def attach_empty_population_policy(population,rules):
    actual=[rid for rid,r in rules.items() if r.get('phase')=='scope_mapping' and zero_business_clause(r['quote'])]
    if not actual:
        if 'empty_policy' in population:raise ProgramError('空主集合不能由模型自行授权为零；原件必须明确零业务口径，或者由财务确认真实数据已完整提供',owner='scope_mapping',kind='coverage',details={'failure_code':'empty_population'})
        return
    expected={'result':'zero','rules':actual}
    if 'empty_policy' in population and population['empty_policy']!=expected:raise ProgramError('零业务口径不等于当前原文的真实授权',owner='scope_mapping',kind='coverage')
    population['empty_policy']=expected
    population['rules']=list(dict.fromkeys(population['rules']+actual))


def route_clause(clause,source,formula):
    """Business grain determines the stage; internal node spelling does not.

    Old recorded candidates with a phase are accepted only if their scope is
    consistent. New candidates declare level and operation; the program owns
    the internal phase assignment. Explicit person aggregation cannot be
    compiled as an order-level adjustment before total confirmation.
    """
    phase=clause.get('phase');level=clause.get('level');operation=clause.get('operation')
    authority_owner=(source.get('authority') or {}).get('owner')
    if authority_owner in PHASES:
        # A real financial revision already has an explicit responsible node.
        # The model extracts the actual obligation, it must not be asked to
        # rediscover or contradict the authoritative internal routing.
        phase=authority_owner
        level='person' if phase=='roster' else 'report' if phase=='export' else 'source' if phase in PHASES[:2] else 'primary'
        if operation is not None and operation not in OPERATIONS:raise ProgramError(f'财务确认条款实际动作枚举无效：{operation!r}；责任节点已确定为 {phase}',owner='scope_mapping',kind='contract')
        if operation is None:operation={'scope_mapping':'population','reference_mapping':'binding','project_policy':'calculation','coefficient_policy':'adjustment','hold_policy':'funding','roster':'calculation','export':'report'}[phase]
    elif level is not None or operation is not None:
        if level not in LEVELS or operation not in OPERATIONS:raise ProgramError(f'条款层级/动作枚举无效：level={level!r}（只能 {sorted(LEVELS)}），operation={operation!r}（只能 {sorted(OPERATIONS)}）；parameter 是动作，不是层级或条款kind',owner='scope_mapping',kind='contract',details={'field_values':{'level':level,'operation':operation},'allowed':{'level':sorted(LEVELS),'operation':sorted(OPERATIONS)}})
        if level=='report' or operation=='report':phase='export'
        elif level=='person' or operation=='assignment':phase='roster'
        elif level=='source':phase='scope_mapping' if operation=='population' else 'reference_mapping'
        else:phase={'population':'scope_mapping','binding':'reference_mapping','validation':'project_policy','calculation':'project_policy','adjustment':'coefficient_policy','parameter':'project_policy','funding':'hold_policy'}.get(operation,'project_policy')
    else:
        # Harmless old spelling is not a financial policy change.
        if phase=='validation' and clause['kind']=='validation':phase='reference_mapping'
        if phase not in PHASES:raise ProgramError(f'条款缺少有效责任阶段 {phase!r}',owner='scope_mapping',kind='coverage')
        level='person' if phase=='roster' else 'report' if phase=='export' else 'source' if phase in PHASES[:2] else 'primary'
        operation={'scope_mapping':'population','reference_mapping':'binding','project_policy':'calculation','coefficient_policy':'adjustment','hold_policy':'funding','roster':'calculation','export':'report'}[phase]
    quote=clause['quote'];kind=clause['kind'];lhs=_formula_lhs(quote,formula)
    full_source=source.get('active_text',source['text'])
    # A short exact clause can inherit its explicit input/output domain from
    # the adjacent sentence in the same physical source unit. For example
    # "all tables ...; amount units are yuan" remains a physical input
    # assertion even when the model extracts just the unit phrase.
    actual_assertions=[a for a in explicit_binding_assertions(full_source) if a['source'] in normalized(quote)]
    if authority_owner not in PHASES and actual_assertions:
        if phase not in PHASES[:2] or level!='source' or operation not in ('population','binding','validation'):
            phase='reference_mapping';level='source';operation='binding'
    if authority_owner not in PHASES and kind!='output':
        if explicit_primary_reference_authority(quote):
            phase='reference_mapping';level='source';operation='binding'
        elif explicit_reference_coefficient_selection(quote):
            phase='coefficient_policy';level='primary';operation='adjustment'
        elif explicit_closed_debt_membership(quote,source.get('active_text',source['text'])):
            phase='coefficient_policy';level='primary';operation='adjustment'
        elif explicit_role_amount_clause(quote):
            phase='roster';level='person';operation='calculation'
        elif explicit_pending_conservation_clause(quote):
            phase='roster';level='person';operation='validation'
        elif explicit_pending_assignment_clause(quote):
            phase='roster';level='person';operation='assignment'
    if authority_owner not in PHASES and not formula and kind!='output' and _reference_only_excluded(quote):
        phase='scope_mapping';level='source';operation='population'
    if authority_owner not in PHASES and not formula and kind!='output' and explicit_primary_marker_exclusion(quote,full_source):
        phase='scope_mapping';level='source';operation='population'
    if authority_owner not in PHASES and not formula and kind!='output' and explicit_primary_month_partitions(quote):
        phase='scope_mapping';level='source';operation='validation'
    # "Population" is not synonymous with the sale/project master: a
    # source may explicitly limit the attribution roster's own rows. Such
    # a selection is a recipient-binding obligation, not a filter on sales.
    if authority_owner not in PHASES and phase=='scope_mapping' and operation=='population':
        if re.search(r'(?:分配|发放|归属|分成)(?:人员)?(?:名单|名册)|(?:人员|员工|个人)(?:名单|名册)',quote) and re.search(r'只取|仅取|只使用|仅使用|筛选|限定|按.+匹配|对应.+(?:行|记录)',quote):
            phase='roster';level='person';operation='binding'
    # An explicit native table's purpose is part of the source evidence, not
    # an arbitrary enum supplied independently for each numeric row. Keep
    # real rule parameters out of the physical-source mapping stage.
    native_owner=_native_parameter_owner(source) if authority_owner not in PHASES and not formula and kind!='output' and not actual_assertions else None
    if native_owner and phase!='export':
        phase=native_owner;level='person' if phase=='roster' else 'primary'
        operation='adjustment' if phase=='coefficient_policy' else 'parameter'
    # Binding an original parameter *to a computed metric* is not the same
    # obligation as binding physical ledger columns. Preserve explicit
    # computation/recipient semantics even if a model calls the action binding.
    if authority_owner not in PHASES and phase=='reference_mapping' and operation in ('binding','parameter','validation','calculation','adjustment','funding'):
        physical=bool(actual_assertions or re.search(r'表头|列名|字段名|关联键|唯一键|物理列|原始列|第\d+列',quote))
        composition=(re.search(r'人[员員]|[员員]工|角色|岗位|崗位|个人|個人',quote) and re.search(r'包括|构成|構成|占|分配|分成|份[额額]|比例',quote)
                     and len(re.findall(r'\d+(?:\.\d+)?\s*[%％]',quote))>=2)
        allocation=bool(composition or re.search(r'总包分成比例|角色(?:份额|比例|分配|分成)|人员分配比例|个人分配比例',quote))
        if allocation and not actual_assertions and (operation=='parameter' or not physical):
            phase='roster';level='person';operation='parameter'
        elif not physical:
            classification=(re.search(r'(?:新|老|旧|舊)(?:项目|項目|订单|訂單|合同|客户|客戶|产品|產品)',quote)
                            and re.search(r'\d+(?:\.\d+)?\s*(?:个?月|年)|一年半|半年',quote)
                            and re.search(r'首[发發]|首次|首批|量[产產]|投[产產]|交付|[发發][货貨]|签约|簽約|上线|上線|生效',quote)
                            and re.search(r'转为|轉為|变为|變為|划分|劃分|界限|判定|认定|認定|标准|標準|定义|定義|视为|視為|分类|分類|区分|區分',quote))
            if classification:
                phase='project_policy';level='primary';operation='calculation'
            elif re.search(r'系[数數]|係[数數]',quote) and re.search(r'(?:系[数數]|係[数數]).{0,30}(?:固定|指定|等于|等於|用|采用|採用|取|按|设为|設為)|(?:每个|逐个|逐)(?:项目|订单|合同).{0,80}(?:取|使用|计算).{0,25}系数|(?:参考|參考|依据|依據|根据|根據|使用|通过|通過).{0,60}(?:判定|确定|確定|计算|計算|取得|取|匹配)(?:各项|各項|对应|對應|实际|實際)?(?:系[数數]|係[数數])',quote):
                phase='coefficient_policy';level='primary';operation='adjustment'
            elif re.search(r'阶梯提成|奖励点数|提成率|费率|奖金率',quote) and re.search(r'按.{0,60}(?:计算|算)|以.{0,90}为(?:计算)?依据|计算基数',quote):
                phase='project_policy';level='primary';operation='calculation'
            elif source.get('table') and kind=='table' and re.search(r'阶梯',quote) and re.search(r'月|RMB|币|区间|档',quote):
                phase='project_policy';level='primary';operation='parameter'
    # Native parameter tables are evidence, not business ledgers. A numeric
    # interval/rate row cannot be satisfied by merely mapping a data source;
    # its actual project/person calculation grain must be selected explicitly.
    if _native_parameter_row(source) and level=='source' and not actual_assertions:
        first=normalized(source['text'].split('|',1)[0]);headers=' | '.join(map(str,source.get('table_header',[])))
        interval=bool(re.search(r'\d',first) and re.search(r'以上|以下|含|[<>≤≥\-]',first))
        interval_axis=bool(re.search(r'\d.*(?:%|以上|以下)',headers) and re.search(r'[<>≤≥\-]|以上|以下|含',headers))
        if interval or interval_axis or operation=='parameter':
            raise ProgramError('制度区间及费率参数不能仅归source数据绑定层。请按真实表题、表头及适用对象选择level=primary或person，再以operation=parameter/adjustment等绑定实际运算，不得遗漏该档位。',owner='scope_mapping',kind='coverage',details={'actual_rate_row':source['text'],'table_header':source.get('table_header',[]),'table_title':source.get('title',''),'allowed_level':['primary','person']})
    if authority_owner not in PHASES and not native_owner and not formula and explicit_person_rounding_clause(quote):
        phase='roster';level='person';operation='calculation'
    if authority_owner not in PHASES and not native_owner and not actual_assertions and phase!='export' and _primary_money_flow(quote,lhs,level=level,kind=kind):
        phase='hold_policy';level='primary';operation='funding'
    if not formula and zero_business_clause(quote) and not authority_owner:
        phase='scope_mapping';level='source';operation='population'
    from bonus_agent.adaptive_primary import direct_phase,DIRECT
    phase,level,operation=direct_phase(clause,source,phase,level,operation,formula)
    if authority_owner not in PHASES and level=='source' and phase in PHASES[:2] and operation not in ('population','binding','validation') and not actual_assertions:
        raise ProgramError('source层仅能声明主集合、物理绑定和真实数据校验；当前原文不是可证实的物理单位/布局定义，不应把计算、制度参数或资金归属留在参考源绑定。请按实际适用对象选择primary或person，不能仅通过引用条款假装完成运算。',
                           owner='scope_mapping',kind='coverage',details={'quote':quote,'received_level':level,'received_operation':operation,'allowed_source_operations':['population','binding','validation']})
    # Use only explicit layer language in original evidence. Do not select a
    # grain from a generic word like “员工” in a foreign-key description.
    person_scope=r'按(?:员工|人员|个人)(?:唯一)?(?:编号|ID|身份)?(?:进行)?(?:汇总|合计|发放|分配)|(?:该员工|每名员工|每位员工|每个员工|每人|人员层|个人层|员工层)[^。；;]{0,80}(?:汇总|合计|应得|实发|预发|计奖|奖金|提成)|(?:人员|个人|员工)(?:表)?(?:计奖系数|应得提成|应得金额|实发|主表全员)|(?:零奖金|无订单|无项目)人员'
    explicit_primary=bool(lhs and re.match(r'^(?:(?:每笔|单笔|每个)?(?:订单|项目|合同|产品|交易))',lhs) and not re.search(r'合计|汇总',lhs))
    personal=bool(re.search(person_scope,quote) or formula and re.search(person_scope,source.get('active_text',source['text'])))
    if personal and source.get('primary_grain')!=DIRECT and not explicit_primary and kind not in ('table','validation','output') and phase!='roster' and (formula or re.search(r'汇总|合计|分配|全部输出|发放|应得|计奖',quote)):
        raise ProgramError(f'原文义务明确在实际人员归属/汇总层，而非项目或数据绑定阶段：{quote[:230]}；请选择 level=person，再按实际动作编制',owner='scope_mapping',kind='coverage')
    if formula and phase in ('scope_mapping','reference_mapping'):
        raise ProgramError(f'明示公式 {formula!r} 必须进入实际项目或人员计算，不能仅绑定数据源',owner='scope_mapping',kind='coverage')
    # A numeric aggregate of primary objects is a computation, not a mere
    # declaration of the physical source relation. Keep source/relationship
    # policies separate from actual calculated metrics.
    if phase in PHASES[:2] and kind=='policy' and re.search(r'每笔|每个项目|每个订单|每项',quote) and re.search(r'金额之和|求和|计算.*(?:合计|净额)|分别汇总',quote) and not re.search(r'关联键|按.+关联|唯一键',quote):
        raise ProgramError(f'原文要求实际逐对象聚合：{quote[:230]}；请选择 level=primary, operation=calculation，而非仅登记绑定',owner='scope_mapping',kind='coverage')
    clause['phase']=phase;clause['level']=level;clause['operation']=operation
    return phase


def primary_population_invariants(obligations):
    """Source-only population closure that the deterministic engine enforces.

    A stated exclusion of reference-only objects is satisfied by the engine
    deriving groups solely from the chosen real primary dataset. It is not a
    requirement to bind a reference/roster table as a second primary source.
    """
    covered=[]
    for rid,rule in obligations.items():
        if rule.get('phase')!='scope_mapping' or rule.get('operation')!='population':continue
        if _reference_only_excluded(rule['quote']) or zero_business_clause(rule['quote']):covered.append(rid)
    return covered


def validate_clause_chunk(chunk,proposal):
    contract(proposal,required=('units',),label='规则覆盖抽取',owner='scope_mapping')
    actual=proposal['units']
    if not isinstance(actual,dict) or set(actual)!=set(chunk):
        have=set(actual) if isinstance(actual,dict) else set();missing=sorted(set(chunk)-have)
        raise ProgramError(f'规则覆盖未逐原文处理：漏 {missing}；多 {sorted(have-set(chunk))}',owner='scope_mapping',kind='coverage',rules=missing,
                           details={'missing_units':missing,'extra_units':sorted(have-set(chunk))})
    obligations={};decisions={}
    for uid,source in chunk.items():
        try:
            unit_obligations,decision=_validate_unit(uid,source,actual[uid])
        except ProgramError as exc:
            if not exc.location:exc.location=f'{source["file"]} / {source["where"]}'
            if not exc.rules:exc.rules=[uid]
            exc.details={**exc.details,'source_unit':uid,'actual_source':source.get('active_text',source['text'])}
            raise
        obligations.update(unit_obligations);decisions[uid]=decision
    return obligations,decisions


def merge_rule_review(draft,replacement,unit_ids):
    """Apply a reviewer correction at the real source-unit boundary.

    The caller still validates the complete merged contract and source
    coverage. A complete replacement can also remove an invalid extra unit.
    """
    if (not isinstance(draft,dict) or not isinstance(draft.get('units'),dict) or not isinstance(replacement,dict)
            or set(replacement)!={'units'} or not isinstance(replacement.get('units'),dict) or not replacement['units']):return deepcopy(replacement)
    expected=set(unit_ids);changed=set(replacement['units'])
    if not changed<=expected or changed==expected:return deepcopy(replacement)
    return {**deepcopy(draft),'units':{**deepcopy(draft['units']),**deepcopy(replacement['units'])}}


def source_lines(source):
    return {str(i):line for i,line in enumerate(source.get('active_text',source['text']).splitlines(),1) if line.strip()}


def _source_quote(uid,source,clause):
    raw=source.get('active_text',source['text']);quote=clause.get('quote')
    line=clause.get('source_line')
    if line is not None:
        ids=line if isinstance(line,list) else [line];lines=source_lines(source)
        if not ids or any(type(i) is not int or str(i) not in lines for i in ids) or any(b!=a+1 for a,b in zip(ids,ids[1:])):
            raise ProgramError(f'{uid} source_line 必须是当前原文有效行号或连续行号列表，实际 {line!r}',owner='scope_mapping',kind='coverage',details={'source_lines':lines})
        raw='\n'.join(lines[str(i)] for i in ids)
        if quote is None:quote=raw
    if not isinstance(quote,str) or not normalized(quote) or normalized(quote) not in normalized(raw):
        raise ProgramError(f'{uid} 引文并非当前原件实际连续文字：收到 {str(quote)[:300]!r}。不要转写繁简字或改标点；可直接提交 source_line 行号代替 quote，程序读取原文。',owner='scope_mapping',kind='coverage',details={'received_quote':quote,'source_lines':source_lines(source),'source_line':line})
    if quote in raw:clause['quote']=quote;return
    # Freeze the actual original substring, not a typographically normalized
    # model transcription. A line citation cannot override a conflicting quote.
    chars=[];positions=[]
    for i,c in enumerate(raw):
        for x in normalized(c):chars.append(x);positions.append(i)
    target=normalized(quote);at=''.join(chars).find(target)
    if at<0:raise ProgramError(f'{uid} 无法定位引文原字符区间',owner='scope_mapping',kind='coverage')
    clause['quote']=raw[positions[at]:positions[at+len(target)-1]+1]


def explicit_operational_spans(source):
    """Unambiguous original-language directives which cannot be background.

    This is a conservative minimum coverage check, not a financial rule
    classifier or a replacement for independent semantic extraction. Keep
    the condition, subject and operation in the originating sentence.
    Terms denote general business obligations, not company-specific fields
    or numbers. Descriptive headings, actual examples and replaced text are
    not converted into calculations by this check.
    """
    if any(source.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely','report_field_list')):return []
    raw=str(source.get('active_text',source.get('text','')))
    zh_domain=r'核算|计算|提成|佣金|奖金|奖励|基数|金额|销售额|收入|成本|订单|项目|交易|分配|发放|份额|人员|员工|汇总|统计'
    zh_action=(r'(?:不(?:得|应|可|予)?|禁止)(?:再|直接|重复|额外)?(?:计入|納入|纳入|參與|参与|计算|汇总|扣减|扣除|冻结|发放|分配|合并)'
               r'|(?:仅限|仅|僅|只能|只|唯有)(?!补充|说明|适用|登记|展示|描述)[^,，。；;]{1,70}(?:參與|参与|计入|纳入|列入|(?<!适)用于核算|(?<!适)用于计算|发放)'
               r'|(?:须|須|必须|必須|应当|應當|需|不得)[^,，。；;]{0,24}(?:排除|剔除|计入|纳入|关联|匹配|扣除|扣减|舍入|四舍五入|汇总|保留|冻结|发放|单列)')
    en_domain=r'\b(?:commission|bonus|payout|award|amount|revenue|order|transaction|project|employee|recipient|allocation|basis|calculation|payment)\b'
    en_action=r'\b(?:exclude|omit|must not include|do not include|shall not include|must be excluded|only\b.{1,90}\b(?:eligible|included|participate|counted))\b'
    out=[]
    for part in re.split(r'[。；;\n]+|(?<=[.!?])\s+',raw):
        part=part.strip().strip('-*# ')
        if not part:continue
        if re.match(r'^(?:例如|示例|举例|假设|譬如|比如|仅供参考|旧规则示例|for example\b|example\b|illustration\b)',part,re.I):continue
        q=normalized(part)
        if zero_business_clause(part) or (re.search(zh_domain,q) and re.search(zh_action,q)) or (re.search(en_domain,part,re.I) and re.search(en_action,part,re.I)):
            out.append(part)
    return list(dict.fromkeys(out))


def source_spans_missing(source,clauses,required):
    """Check union of exact original quotations, not model-written meanings.

    Allow independent reviewers to split a compound sentence differently.
    Actual subjects, conditions and operators must all remain covered. Only
    punctuation and whitespace outside quotes are immaterial.
    """
    raw=normalized(source.get('active_text',source['text']))
    coverage=[False]*len(raw)
    for c in clauses:
        q=normalized(c.get('quote',''))
        if not q:continue
        start=0
        while (i:=raw.find(q,start))>=0:
            coverage[i:i+len(q)]=[True]*len(q);start=i+len(q)
    missing=[]
    for span in required:
        q=normalized(span)
        if not q:continue
        at=raw.find(q)
        if at<0 or not all(coverage[at+j] or not ch.isalnum() for j,ch in enumerate(q)):missing.append(span)
    return missing


def independent_source_units(units):
    """Scope a source-first audit to prose with financial or binding meaning."""
    domain=r'提成|佣金|奖金|奖励|核算|计算|分配|份额|比例|费率|系数|销售额|基数|金额|订单|项目|交易|姓名|员工|人员|匹配|关联|期间|月份|扣款|扣减|冻结|暂扣|舍入|排除|剔除|commission|bonus|award|allocation|payout|eligible|revenue|amount|employee|rounding|deduction|order|transaction|join|period'
    return {uid:u for uid,u in units.items() if not any(u.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely','report_field_list'))
            and not u.get('table') and re.search(domain,str(u.get('active_text',u['text'])),re.I)}


def validate_independent_obligations(units,proposal,independent):
    """Every independently identified actual operative quote stays covered."""
    actual=proposal.get('units',{});missing={}
    for uid,proof in independent.get('units',{}).items():
        if uid not in units or proof.get('disposition')=='context':continue
        required=[c['quote'] for c in proof.get('clauses',[]) if c.get('quote')]
        gaps=source_spans_missing(units[uid],actual.get(uid,{}).get('clauses',[]),required)
        if gaps:missing[uid]=gaps
    if missing:
        uid=next(iter(missing));u=units[uid]
        raise ProgramError('独立按原文识别出的实际核算义务没有进入当前规则合同；不能以背景分类或仅引用相邻句子跳过',
            owner='scope_mapping',kind='coverage',location=f'{u["file"]} / {u["where"]}',rules=list(missing),
            details={'failure_code':'semantic_rule_omission','missing_independent_obligations':missing,'actual_source':u.get('active_text',u['text'])})


def _validate_unit(uid,source,selected):
    contract(selected,required=('disposition','reason','clauses'),label=f'{uid} 规则覆盖',owner='scope_mapping')
    disposition=selected['disposition'];clauses=selected['clauses']
    if disposition not in ('operative','context','output') or not isinstance(selected['reason'],str) or not selected['reason'].strip() or not isinstance(clauses,list):
        raise ProgramError(f'{uid} 缺来源性质说明',owner='scope_mapping',kind='coverage')
    if handoff:=source.get('direct_handoff_quote'):
        # This exact original sentence proves that a primary person receives
        # their own amount. Keep the separate actual identity handoff even if
        # a candidate classifies the surrounding paragraph as output.
        if not any(normalized(c.get('quote',''))==normalized(handoff) and c.get('operation')=='assignment' for c in clauses if isinstance(c,dict)):
            clauses.append({'quote':handoff,'meaning':'实际个人最终应得直接归属本人，不另行跨员工分配','level':'person','operation':'assignment','kind':'policy'})
        if disposition!='operative':selected['disposition']=disposition='operative'
    if source.get('structural_header') and not source.get('authority'):
        selected['disposition']='context';selected['reason']='原生表结构标题；保留实际列名和单元格，不作为单独运算义务';selected['clauses']=[]
        disposition='context';clauses=[]
    if source.get('administrative_preamble') and not source.get('authority'):
        selected['disposition']='context';selected['reason']='材料确认范围及版本优先级说明；真实核算条款仍逐项保留，不重复变成数据绑定或金额公式';selected['clauses']=[]
        disposition='context';clauses=[]
    if source.get('report_field_list') and not source.get('authority') and not source.get('superseded_entirely'):
        actual=source.get('active_text',source['text'])
        selected.update(disposition='output',reason='实际原件的连续报表字段/公式说明，所属输出段落：'+source['report_field_list']['where'],
            clauses=[{'quote':actual,'meaning':actual,'kind':'output','level':'report','operation':'report'}])
    normalize_compound_source_clauses(source,selected)
    disposition=selected['disposition'];clauses=selected['clauses']
    if disposition=='context' and clauses or disposition!='context' and not clauses:
        raise ProgramError(f'{uid} 规则性质与条款清单矛盾',owner='scope_mapping',kind='coverage')
    if source.get('authority') and disposition!='operative':
        raise ProgramError(f'{uid} 真实财务授权规则不能作为上下文忽略',owner='scope_mapping',kind='coverage')
    if source.get('superseded_entirely') and disposition!='context':
        raise ProgramError(f'{uid} 已被真实财务版本 {source["superseded_by"]} 替代，不得继续把旧口径编入计算',owner='scope_mapping',kind='coverage')
    if (disposition=='context' and not source.get('superseded_entirely') and
        _native_parameter_owner(source) and not re.search(r'示例|举例|作废|废止|旧版',source.get('title',''))):
        raise ProgramError(f'{uid} 为原生制度表中的实际费率/比例/系数行，不能作为背景忽略；请按原文登记有效参数规则',owner='scope_mapping',kind='coverage')
    decision={'disposition':disposition,'reason':selected['reason'],'source':source}
    obligations={};found_formulas=[]
    assertions=[] if source.get('superseded_entirely') else explicit_binding_assertions(source.get('active_text',source['text']))
    covered_assertions=set()
    for i,c in enumerate(clauses,1):
        # The prompt's source_lines evidence map is sometimes echoed as the
        # plural name for an actual row citation. Accept only the equivalent
        # integer/continuous-integer-list representation; the exact original
        # source and quote are still verified below without fuzzy matching.
        if isinstance(c,dict) and 'source_lines' in c:
            supplied=c.pop('source_lines')
            canonical=c.get('source_line')
            if canonical is not None and (canonical if isinstance(canonical,list) else [canonical])!=(supplied if isinstance(supplied,list) else [supplied]):
                raise ProgramError(f'{uid} source_line/source_lines同时给出不同实际行号',owner='scope_mapping',kind='coverage')
            if canonical is None:c['source_line']=supplied
        contract(c,required=('meaning','kind'),optional=('quote','source_line','phase','formula','level','operation'),label=f'{uid} 条款',owner='scope_mapping')
        if c['kind'] not in KINDS:raise ProgramError(f'{uid} 条款kind={c["kind"]!r} 无效，只能 {sorted(KINDS)}；制度参数的kind为table或实际policy，parameter只属于operation',owner='scope_mapping',kind='contract',details={'received_kind':c['kind'],'allowed_kind':sorted(KINDS)})
        if not c['meaning']:raise ProgramError(f'{uid} 条款缺少实际业务含义',owner='scope_mapping',kind='coverage')
        _source_quote(uid,source,c)
        formulas=explicit_formulas(c['quote']);formula=formulas[0] if len(formulas)==1 else None
        if len(formulas)>1:raise ProgramError(f'{uid} 一个条款含多个不同算式，请按各公式分别登记完整原文及目标',owner='scope_mapping',kind='coverage')
        if not formula and c.get('formula'):
            proposed=normalized(c['formula'])
            quote_normal=normalized(c['quote'])
            declaration=any(proposed in s and _non_arithmetic_declaration(s) for s in [quote_normal,*re.split(r'[。；;，,]',quote_normal)])
            actual_normal=normalized(source.get('active_text',source['text']))
            id_tail=any(_ledger_identifier_tail(s) and proposed in s.split('|')[-1]
                        for s in [actual_normal,*re.split(r'[。；;，,]',actual_normal)])
            if proposed in quote_normal and _has_arithmetic(proposed) and not declaration and not id_tail:
                extracted=explicit_formulas(proposed);formula=extracted[0] if extracted else proposed.lstrip('=')
        if formula:
            # Literal original expression is parsed by the program, never invented by the model.
            c['kind']='formula';c['formula']=formula;found_formulas.append(formula)
        else:
            c.pop('formula',None)
            if c['kind']=='formula':c['kind']='policy'
        phase=route_clause(c,source,formula)
        if source.get('authority',{}).get('owner') in PHASES and phase!=source['authority']['owner']:
            raise ProgramError(f'{uid} 真实财务修订的责任节点不能被模型变更',owner='scope_mapping',kind='coverage')
        if disposition=='output' and phase!='export':raise ProgramError(f'{uid} 输出材料不应当成为计算参数',owner='scope_mapping',kind='coverage')
        rid=f'{uid}:{i}'
        obligations[rid]={**c,'id':rid,'unit':uid,'source':{'file':source['file'],'where':source['where']},'formula':formula}
        bound=[(j,a) for j,a in enumerate(assertions) if a['source'] in normalized(c['quote'])]
        if bound:
            if phase not in PHASES[:2]:raise ProgramError(f'{uid} 原文物理绑定不能放到计算或报告层，请登记实际表头、数据范围及单位',owner='scope_mapping',kind='coverage')
            covered_assertions.update(j for j,a in bound)
            obligations[rid]['binding_assertions']=[a for _,a in bound]
    missed=[a['source'] for j,a in enumerate(assertions) if j not in covered_assertions]
    if missed:raise ProgramError(f'{uid} 明确物理绑定尚未作为实际规则覆盖：{missed}；不能仅标为材料背景或遗漏部分要求',owner='scope_mapping',kind='coverage')
    # An original equation cannot be avoided by quoting a neighboring sentence.
    actual_formulas=explicit_formulas(source.get('active_text',source['text']))
    if disposition=='context' and actual_formulas and not source.get('superseded_entirely') and not re.search(r'示例|例如|举例|仅供|废止|原口径|旧规则',source.get('active_text',source['text'])):
        raise ProgramError(f'{uid} 原件有明确算式 {actual_formulas}，不能仅标记为上下文',owner='scope_mapping',kind='coverage')
    if disposition in ('operative','output'):
        missing=set(actual_formulas)-set(found_formulas)
        if missing:raise ProgramError(f'{uid} 未覆盖原件完整算式 {sorted(missing)!r}',owner='scope_mapping',kind='coverage')
    if missing:=source_spans_missing(source,clauses,explicit_operational_spans(source)):
        raise ProgramError(f'{uid} 原文中明确的实际核算义务尚未完整覆盖：{missing}；不能作为背景省略，也不能仅引用相邻语句',
            owner='scope_mapping',kind='coverage',rules=[uid],details={'failure_code':'semantic_rule_omission','missing_source_spans':missing})
    return obligations,decision


def _signature(expr):
    if isinstance(expr,(int,float,D)) and not isinstance(expr,bool):return ('num',str(to_decimal(expr).normalize()))
    if isinstance(expr,dict) and set(expr)=={'num'}:return ('num',str(to_decimal(expr['num']).normalize()))
    if isinstance(expr,dict) and 'op' in expr:
        op=expr['op'];args=[_signature(x) for x in expr['args']]
        if op in ('add','mul'):
            flat=[]
            for a in args:
                if isinstance(a,tuple) and a and a[0]==op:flat.extend(a[1:])
                else:flat.append(a)
            args=sorted(flat,key=repr)
        return (op,*args)
    if isinstance(expr,dict) and len(expr)==1:
        k,v=next(iter(expr.items()))
        if k in ('ref','param','key'):return (k,v)
    if isinstance(expr,(str,bool)) or expr is None:return ('literal',expr)
    raise ProgramError(f'明示公式须对应计算表达式，不可用原文引用替代运算：{expr!r}',kind='coverage')


def _same_literal_tree(actual,expected,parameters):
    """An explicitly sourced parameter can represent an original literal.

    Never replace named symbols by their coincidentally equal numeric values.
    Only a numeric leaf actually present in the original expression may be
    satisfied by an independently read parameter of exactly that value.
    """
    if _signature(actual)==_signature(expected):return True
    sig=_signature(expected)
    if sig[0]=='num' and isinstance(actual,dict) and set(actual)=={'param'}:
        value=parameters.get(actual['param'])
        if isinstance(value,(int,float,D)) and not isinstance(value,bool):return to_decimal(value)==to_decimal(sig[1])
        return False
    if not (isinstance(actual,dict) and isinstance(expected,dict) and 'op' in actual and actual.get('op')==expected.get('op')):return False
    op=actual['op']
    def flatten(expr):
        out=[]
        for a in expr['args']:
            if op in ('add','mul') and isinstance(a,dict) and a.get('op')==op:out.extend(flatten(a))
            else:out.append(a)
        return out
    aa,bb=flatten(actual),flatten(expected)
    if len(aa)!=len(bb):return False
    if op not in ('add','mul'):return all(_same_literal_tree(x,y,parameters) for x,y in zip(aa,bb))
    # Commutative source expressions retain their multiset of actual operands.
    remaining=list(aa)
    for item in bb:
        index=next((i for i,x in enumerate(remaining) if _same_literal_tree(x,item,parameters)),None)
        if index is None:return False
        remaining.pop(index)
    return True


def parse_literal_formula(formula,symbols,*,require_all=True,used_symbols=None):
    """Compile every source symbol in a literal arithmetic/ROUND expression.

    Symbols must bind to real named metrics/parameters, not invented constants
    or arbitrary replacement expressions. This deliberately rejects a fifth
    factor unless the new indicator is actually in the program.
    """
    if not isinstance(symbols,dict):raise ProgramError('公式符号绑定需要对象',kind='coverage')
    mapped={normalized(k):v for k,v in symbols.items()}
    if len(mapped)!=len(symbols) or any(not k for k in mapped):raise ProgramError('公式符号重复/为空',kind='coverage')
    signature_map={}
    for k,v in mapped.items():
        if not isinstance(v,dict) or len(v)!=1 or next(iter(v)) not in ('ref','param','key') or not isinstance(next(iter(v.values())),str):
            raise ProgramError(f'公式原文符号 {k!r} 必须指向真实具名指标/参数',kind='coverage')
        signature_map[k]=_signature(v)
    if len(set(signature_map.values()))!=len(signature_map):raise ProgramError('原文不同公式符号被合并成同一指标，需分别绑定',kind='coverage')
    text=normalized(formula)
    # An original trailing cross-reference is not an arithmetic operand.
    # Strip only a clearly labelled document/line citation appended after
    # an expression without an intervening operator (retain full quote).
    text=re.sub(r'(?<![+*/\-,(])\([^()]{0,30}(?:规则|说明|制度|表格|原文)[^()]{0,20}第\d+(?:行|页|条|列)\)$','',text)
    tokens=[];i=0;used=set()
    keys=sorted(mapped,key=len,reverse=True)
    while i<len(text):
        symbol=next((k for k in keys if text.startswith(k,i)),None)
        if symbol is not None:tokens.append(('value',mapped[symbol]));used.add(symbol);i+=len(symbol);continue
        fn=re.match(r'(ROUND|MIN|MAX|ABS|IF)\(',text[i:],re.I)
        if fn:tokens.append(('fn',fn[1].lower()));i+=len(fn[1]);continue
        num=re.match(r'(?:\d+(?:\.\d+)?|\.\d+)(?:%|万元|亿元|万|亿|元)?',text[i:])
        if num:tokens.append(('value',{'num':str(to_decimal(num[0].removesuffix('元')))}));i+=len(num[0]);continue
        op=next((x for x in ('>=','<=','==','!=','<>','+','-','*','/','>','<','=','(',')',',') if text.startswith(x,i)),None)
        if op is None:raise ProgramError(f'原文公式仍有未绑定符号：{text[i:i+60]!r}',kind='coverage')
        tokens.append((op,op));i+=len(op)
    if require_all and set(mapped)-used:raise ProgramError(f'公式绑定了原件中不存在的符号 {sorted(set(mapped)-used)}',kind='coverage')
    if used_symbols is not None:used_symbols.update(used)
    cursor=0;precedence={'=':1,'==':1,'!=':1,'<>':1,'>':1,'>=':1,'<':1,'<=':1,'+':2,'-':2,'*':3,'/':3}
    op_names={'+':'add','-':'sub','*':'mul','/':'div','=':'eq','==':'eq','!=':'ne','<>':'ne','>':'gt','>=':'ge','<':'lt','<=':'le'}
    def take(kind=None):
        nonlocal cursor
        if cursor>=len(tokens):raise ProgramError('原文公式缺少操作数/括号',kind='coverage')
        tok=tokens[cursor];cursor+=1
        if kind is not None and tok[0]!=kind:raise ProgramError(f'公式期待 {kind}，实际 {tok[0]}',kind='coverage')
        return tok
    def parse(minimum=1):
        kind,value=take()
        if kind=='value':left=value
        elif kind=='-':left={'op':'neg','args':[parse(4)]}
        elif kind=='+':left=parse(4)
        elif kind=='(':left=parse();take(')')
        elif kind=='fn':
            take('(');args=[parse()]
            while cursor<len(tokens) and tokens[cursor][0]==',':take(',');args.append(parse())
            take(')');left={'op':value,'args':args}
        else:raise ProgramError(f'原文公式不支持符号 {kind}',kind='coverage')
        while cursor<len(tokens) and precedence.get(tokens[cursor][0],0)>=minimum:
            op,_=take();right=parse(precedence[op]+1);left={'op':op_names[op],'args':[left,right]}
        return left
    expr=parse()
    if cursor!=len(tokens):raise ProgramError('原文算式没有完整解析',kind='coverage')
    return expr


def conditional_literal_definition(clause):
    """Recognize a complete, explicitly written two-branch formula.

    This grammar is deliberately limited to a single scalar category
    comparison, an actual equality-defined arithmetic branch and an explicit
    otherwise branch. A quoted category or a literal uppercase code is not
    another data field. Additional conditions, exceptions and prose do not
    match; they stay on the ordinary reviewed compilation path.
    """
    if not isinstance(clause.get('formula'),str):return None
    literal=normalized(clause['formula']).rstrip('。')
    quote=normalized(clause['quote']).rstrip('。')
    if '|' in quote:
        cells=quote.split('|')
        if len(cells)!=2 or not cells[0] or re.search(r'示例|举例|旧规则|废止|作废|草案',cells[0]):return None
        quote=cells[1]
    name=r'[A-Za-z_\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]*?'
    code=r'(?:[A-Z][A-Z0-9_\-]{0,31}|"[^",;。]+"|“[^”,;。]+”|「[^」,;。]+」)'
    pattern=(r'(?:(?:如果|若|当))?(?P<selector>'+name+r')'
             r'(?P<operator>不等于|不属于|不为|等于|属于|为|!=|=)'
             r'(?P<category>'+code+r')(?:时)?[,;](?:则)?'
             r'(?P<target>'+name+r')='+re.escape(literal)+r'[,;]否则'
             r'(?:直接)?(?:使用|采用|取值为|取|等于|为)?(?P<alternative>[^,;。|]+)')
    match=re.fullmatch(pattern,quote)
    if not match:return None
    found=match.groupdict()
    alternative=found['alternative']
    if re.search(r'如果|否则|同时|并且|例外|另行|查不到|缺失|为空|舍入|不低于|不高于',alternative):return None
    # Do not remove a meaningful alternative suffix or rewrite the source.
    found.update(formula=literal,category=found['category'].strip('"“”「」'),
                 op='ne' if found['operator'] in ('不等于','不属于','不为','!=') else 'eq')
    return found


def compile_conditional_literal(definition,symbols):
    """Compile both exact original branches, including their selector."""
    if not isinstance(symbols,dict):raise ProgramError('条件公式需要完整真实符号绑定',kind='coverage')
    mapped={normalized(k):v for k,v in symbols.items()}
    selector=definition['selector']
    if len(mapped)!=len(symbols) or selector not in mapped:
        raise ProgramError(f'条件公式未绑定原文条件字段 {selector!r}',kind='coverage')
    used={selector}
    yes=parse_literal_formula(definition['formula'],mapped,require_all=False,used_symbols=used)
    no=parse_literal_formula(definition['alternative'],mapped,require_all=False,used_symbols=used)
    if set(mapped)!=used:raise ProgramError(f'条件公式绑定了原文中不存在的符号 {sorted(set(mapped)-used)}',kind='coverage')
    return {'op':'if','args':[{'op':definition['op'],'args':[mapped[selector],definition['category']]},yes,no]}


def conditional_binding_symbols(definition,binding,actual):
    """Read a full binding, or verify an older explicit true-branch binding.

    Historical frozen contracts stored the arithmetic subtree path instead
    of the complete conditional. Recover the selector only when the actual
    expression already has the exact source predicate and an actual named
    operand; the complete conditional is checked by the caller afterwards.
    """
    symbols=dict(binding['symbols'])
    if definition['selector'] in {normalized(k) for k in symbols}:return symbols
    if binding.get('path')!=['args',1]:
        raise ProgramError(f"条件公式仍缺原文条件字段 {definition['selector']!r}",kind='coverage')
    args=actual.get('args') if isinstance(actual,dict) and actual.get('op')=='if' else None
    predicate=args[0] if isinstance(args,list) and len(args)==3 else None
    pred=predicate.get('args') if isinstance(predicate,dict) and predicate.get('op')==definition['op'] else None
    if not isinstance(pred,list) or len(pred)!=2 or pred[1]!=definition['category']:
        raise ProgramError('历史公式的条件不等于原文条件',kind='coverage')
    operand=pred[0]
    if not isinstance(operand,dict) or len(operand)!=1 or next(iter(operand)) not in ('ref','key') or not isinstance(next(iter(operand.values())),str):
        raise ProgramError('历史条件公式未读取实际具名字段',kind='coverage')
    symbols[definition['selector']]=operand
    return symbols


def _walk(value,path=()):
    if isinstance(value,dict):
        yield path,value
        for k,v in value.items():
            if k!='rules':yield from _walk(v,path+(k,))
    elif isinstance(value,list):
        for i,v in enumerate(value):yield from _walk(v,path+(i,))


def validate_numeric_literals(expr,rule_ids,obligations,*,owner):
    """Non-structural numeric literals must be present in actual rule quotes.

    Business rate matrices should use parameter coordinates; literals in an
    explicit arithmetic expression (ROUND digits, constants, thresholds) must
    match a real token in its associated original rule, not a guessed value.
    """
    allowed={D(-1),D(0),D(1)};rounding=set()
    for rid in rule_ids:
        if rid not in obligations:continue
        text=normalized(obligations[rid]['quote'])
        rounding.update(D(v) for v in explicit_rounding_precisions(text))
        for token in re.findall(r'(?<![\d.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:%|万|亿)?(?![\d.])',text):
            try:
                v=to_decimal(token);allowed.add(v);allowed.add(abs(v))
            except ValueError:pass
    def walk(v,precision=False):
        raw=None
        if isinstance(v,(int,float,D)) and not isinstance(v,bool):raw=v
        elif isinstance(v,dict) and set(v)=={'num'}:raw=v['num']
        if raw is not None:
            if to_decimal(raw) not in allowed and not (precision and to_decimal(raw) in rounding):raise ProgramError(f'计算表达式含原文或参数表不能支持的裸数 {raw!r}；请引用真实参数坐标或对应制度数字',owner=owner,kind='coverage',rules=rule_ids)
        elif isinstance(v,dict):
            if v.get('op')=='round' and isinstance(v.get('args'),list) and len(v['args'])==2:
                walk(v['args'][0]);walk(v['args'][1],precision=True);return
            if set(v)=={'tier'} and isinstance(v['tier'],dict) and 'cases' in v['tier']:
                # Category case values are identities of observed source
                # records, not calculation constants or policy rates.
                for k,x in v['tier'].items():
                    if k not in ('cases','output','schedule'):walk(x)
                return
            for k,x in v.items():
                if k not in ('ref','key','field','param','period','schedule','dataset','aggregate','output','empty','nulls','duplicates'):walk(x)
        elif isinstance(v,list):
            for x in v:walk(x)
    walk(expr)


def verify_parameter_usage(parameters,schedules,expressions,obligations,*,owner):
    """A parameter receipt is not coverage if the parameter is never used."""
    used_params=set();used_schedules=set()
    for _,expr in _walk(expressions):
        if set(expr)=={'param'}:used_params.add(expr['param'])
        if set(expr)=={'tier'} and isinstance(expr['tier'],dict):
            tier=expr['tier']
            if 'schedule' in tier:used_schedules.add(tier['schedule'])
            else:used_schedules.update(c['schedule'] for c in tier.get('cases',[]) if isinstance(c,dict) and 'schedule' in c)
    for kind,specs,used in [('参数',parameters,used_params),('阶梯',schedules,used_schedules)]:
        for name,spec in specs.items():
            rs=spec.get('rules',[])
            if not rs or any(r not in obligations for r in rs):raise ProgramError(f'{kind} {name} 缺少实际有效规则来源',owner=owner,kind='coverage',metric=name)
            if name not in used:raise ProgramError(f'{kind} {name} 虽已读取但没有进入实际计算表达式，不能仅靠来源引用通过',owner=obligations[rs[0]]['phase'],kind='coverage',metric=name,rules=rs)


def coverage(obligations,components,*,phases,formula_bindings=None,metrics=None,parameters=None,
             keys=(),roles=None,validate_literals=True,required_ids=None,financial_metrics=None,person_metrics=None,person_keys=()):
    """Every operative clause must attach to a real component in its phase.

    ``components`` contains only compiled datasets, source parameters, metrics,
    checks, funding, roster or output contracts, never the model's explanatory
    summary. Literal expressions get a separate structural consistency check.
    """
    phases=set(phases);wanted={rid for rid,c in obligations.items() if c['phase'] in phases}
    if required_ids is not None:wanted&=set(required_ids)
    links=defaultdict(list)
    for phase,component in components.items():
        for path,item in _walk(component):
            if 'rules' not in item:continue
            rs=names(item['rules'],f'{phase}/{path} 规则引用',phase,nonempty=False)
            for rid in rs:
                if rid not in obligations:raise ProgramError(f'{phase}/{path} 引用不存在的实际条款 {rid!r}',owner=phase,kind='coverage')
                # A physical dataset, field constraint or relationship is a
                # single executable binding shared by the two source stages.
                # Its real source-rule receipt remains valid whichever of
                # those stages created it; do not require a duplicate import
                # or a redundant synthetic check. Calculations/roster/report
                # still have separate responsibility and are not transferable.
                responsible=obligations[rid]['phase']
                source_binding=phase in PHASES[:2] and responsible in PHASES[:2] and path and path[0]=='datasets'
                if responsible==phase or source_binding:links[rid].append({'phase':phase,'path':list(path)})
    missing=wanted-set(links)
    if missing:
        rid=sorted(missing)[0];clause=obligations[rid]
        raise ProgramError(f'有效规则尚未进入任何执行组件：{rid} {clause["quote"]!r}；共 {len(missing)} 条',owner=clause['phase'],kind='coverage',rules=[rid],details={'missing':sorted(missing)})
    formula_bindings=formula_bindings or {};metrics=metrics or {};parameters=parameters or {};roles=roles or {};person_metrics=person_metrics or {}
    if validate_literals:
        for rid in sorted(wanted):
            clause=obligations[rid];literal=clause.get('formula')
            if not literal:continue
            b=formula_bindings.get(rid)
            if b is None:raise ProgramError(f'{rid} 明示原文公式 {literal!r} 尚未绑定到实际表达式',owner=clause['phase'],kind='coverage',rules=[rid])
            try:
                contract(b,required=('target','symbols'),optional=('path',),label=f'{rid} 公式绑定',owner=clause['phase'])
                target=b['target']
                if target in metrics:
                    if rid not in metrics[target]['rules'] and clause['phase']!='export':raise ProgramError('公式目标没有对应原文条款')
                    if financial_metrics is not None and clause['phase']=='hold_policy' and target not in financial_metrics:
                        raise ProgramError('总额/暂扣公式没有连接到实际资金去向，不能仅计算一个未使用的公式')
                    actual=metrics[target]['expr']
                    symbol_metrics=metrics;symbol_keys=keys
                elif isinstance(target,str) and target.startswith('person:') and target[7:] in person_metrics:
                    m=person_metrics[target[7:]]
                    if rid not in m['rules'] and clause['phase']!='export':raise ProgramError('人员层公式没有进入实际人员指标')
                    actual=m['expr'];symbol_metrics=person_metrics;symbol_keys=person_keys
                elif isinstance(target,str) and target.startswith('role:') and target[5:] in roles:
                    role=roles[target[5:]]
                    if rid not in role['rules']:raise ProgramError('角色公式没有对应原文条款')
                    actual=role['rate'];symbol_metrics=metrics;symbol_keys=keys
                elif target=='settlement_contribution' and clause['phase']=='roster':
                    # This is the actual fixed operator of the allocation
                    # engine, not a promise to execute a new formula.
                    actual={'op':'mul','args':[{'ref':'@alloc'},{'ref':'@role_rate'},{'ref':'@share'}]};symbol_metrics=metrics;symbol_keys=keys
                else:raise ProgramError(f'原文公式目标 {target!r} 不存在')
                path=b.get('path',[])
                if not isinstance(path,list) or any(not isinstance(part,(str,int)) or isinstance(part,bool) for part in path):
                    raise ProgramError('公式子树路径必须由实际字段名和数组索引组成，不能包含表达式')
                conditional=conditional_literal_definition(clause)
                if conditional:
                    if path not in ([],['args',1]):raise ProgramError('条件公式必须对应整个原文条件及两个分支')
                    symbols=conditional_binding_symbols(conditional,b,actual)
                else:
                    for part in path:actual=actual[part]
                    symbols=b['symbols']
                for sym,expr in symbols.items():
                    if not isinstance(expr,dict) or len(expr)!=1:raise ProgramError(f'{sym} 未绑定单一指标')
                    k,v=next(iter(expr.items()))
                    permitted={'ref':set(symbol_metrics)|({'@alloc','@role_rate','@share'} if target=='settlement_contribution' else set()),'param':set(parameters),'key':set(symbol_keys)}
                    if k not in permitted or not isinstance(v,str) or v not in permitted[k]:raise ProgramError(f'{sym} 引用了不存在的 {k} {v}')
                for sym,definition in clause.get('defined_formula_symbols',{}).items():
                    binding=formula_bindings.get(definition);bound={normalized(k):v for k,v in b['symbols'].items()}.get(sym)
                    if binding is None or bound!={'ref':binding.get('target')}:
                        raise ProgramError(f'原文已将「{sym}」定义为一个完整金额指标，必须引用 {definition} 的定义目标，不可拆成其他加减项')
                expected=compile_conditional_literal(conditional,symbols) if conditional else parse_literal_formula(literal,symbols)
                if not _same_literal_tree(actual,expected,parameters):raise ProgramError(f'原文完整算式与实际计算树不同：原文 {literal!r} -> {expected!r}，执行 {actual!r}')
            except (ProgramError,KeyError,TypeError,IndexError,ValueError) as exc:
                raise ProgramError(f'{rid} 公式覆盖失败：{exc}',owner=clause['phase'],kind='coverage',rules=[rid]) from exc
    return {rid:{'clause':obligations[rid],'components':links[rid]} for rid in sorted(wanted)}
