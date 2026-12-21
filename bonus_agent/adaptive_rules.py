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
from pathlib import Path
import re
import unicodedata
from openpyxl.utils import get_column_letter, column_index_from_string

from bonus_agent.commission_sources import string
from bonus_agent.source_lists import (acquisition_list, document_literal, input_clause,
                                      literal_fragment, named_category_axis, named_category_labels)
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


def attach_image_authority(catalog,questions,scope=None):
    from bonus_agent.parsing.docs import CURRENT_SOURCE_READER
    strict=catalog.reader_version==CURRENT_SOURCE_READER
    if strict:
        import hashlib
        # Recompute from current actual authority on every attachment. A
        # withdrawn answer must reopen the same physical image; a confirmed
        # one must leave the pending queue before the model inventory runs.
        all_items=[*catalog.unreadable_blocks,*[
            {**{k:v for k,v in item.items() if k not in ('authority','original_reason')},
             'reason':item.get('original_reason','实际图像尚需本批证据核验')}
            for item in getattr(catalog,'finance_excluded_blocks',[])]]
        catalog.unreadable_blocks=list({(v['file'],v['where'],v.get('digest')):v for v in all_items}.values())
        catalog.finance_excluded_blocks=[];catalog.authorized_image_exclusions={}
    for q in questions:
        if hasattr(q,'model_dump'):q=q.model_dump(mode='json')
        if q.get('related')!='scope_mapping' or q.get('withdrawn') or q.get('answer')!='确认列出的图像仅为装饰或说明，不含核算规则':continue
        if strict:
            # A real answer is scoped to the complete current file hashes
            # (not a filename or a similar-looking old screenshot).
            if not scope or q.get('scope_fingerprint')!=scope:continue
            verified={e.get('file'):e.get('image_digest') for e in q.get('evidence',[]) if e.get('ok') and e.get('kind')=='program_observation'}
            sources={f'{i["file"]}/{i["where"]}':i.get('digest') for i in catalog.unreadable_blocks
                     if (loc:=f'{i["file"]}/{i["where"]}') in verified
                     and verified[loc] in (None,i.get('digest'))
                     and (actual:=catalog.image_sources.get((i['file'],i['where'])))
                     and hashlib.sha256(actual[0]).hexdigest()==i.get('digest')}
            if sources:catalog.authorized_image_exclusions[q['id']]={'sources':list(sources),'answer':q['answer'],
                'source_digests':sources,'scope_fingerprint':scope}
        else:
            sources=[f'{i["file"]}/{i["where"]}' for i in catalog.unreadable_blocks if f'{i["file"]}/{i["where"]}' in q.get('text','') or any(e.get('ok') and e.get('file')==f'{i["file"]}/{i["where"]}' for e in q.get('evidence',[]))]
            if sources:catalog.authorized_image_exclusions[q['id']]={'sources':sources,'answer':q['answer']}
    if strict:
        resolved={loc:qid for qid,q in reversed(list(catalog.authorized_image_exclusions.items()))
                  for loc in q['source_digests']}
        remaining=[]
        for item in catalog.unreadable_blocks:
            loc=f'{item["file"]}/{item["where"]}'
            if qid:=resolved.get(loc):
                catalog.finance_excluded_blocks.append({**item,'authority':qid,'original_reason':item.get('reason'),
                    'reason':'已由本批真实财务答复确认不含核算规则'})
            else:remaining.append(item)
        catalog.unreadable_blocks=remaining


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
    if len(cells)<3:return False
    if string(cells[0]).strip():
        return named_category_axis([normalized(string(c)) for c in cells],following)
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
        pattern=r'(?:(?:所有|全部|各)金额(?:列)?(?:的)?单位(?:均|统一|皆)?|金额(?:列)?(?:的)?单位(?:均|统一|皆)?)(?:为|是|[:：])(?:人民币)?'+units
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
                cells[c].append({'cell':f'{get_column_letter(c)}{r}','text':string(sheet.preview_cell(r,c))[:500]})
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
            profile['all_rows']=[{'row':i,'cells':{get_column_letter(j):string(s.preview_cell(i,j))[:180]
                for j,v in enumerate(row,1) if v not in (None,'')}} for i,row in enumerate(s.rows,1)]
        sheets.append(profile)
    docs=defaultdict(lambda:{'text_units':[],'tables':[],'unreadable':[]})
    for k,v in catalog.blocks.items():
        if not k.startswith('R'):continue
        # User decisions remain executable in rule_units. They are not
        # uploaded documents. Counting their text here would invalidate
        # inventory even when its scoped financial_answers did not change.
        if (v.get('authority') or {}).get('kind')=='question_answer':
            continue
        docs[v['file']]['text_units'].append({'id':k,'where':v['where'],'preview':v['text'][:180]})
    for k,t in catalog.tables.items():
        if not t.sheet_name:docs[t.file]['tables'].append({'id':k,'page':t.page,'title':t.title[:220],'headers':t.rows[:1],'rows':len(t.rows)})
    for item in catalog.unreadable_blocks:docs[item['file']]['unreadable'].append({k:v for k,v in item.items() if k!='digest'})
    for item in getattr(catalog,'decorative_blocks',[]):docs[item['file']].setdefault('decorative',[]).append({'where':item['where'],'reason':item['reason'],'repeat_count':item['repeat_count'],
        **({'visual_proof':item['visual_proof']} if item.get('visual_proof') else {})})
    excluded=defaultdict(list)
    for item in getattr(catalog,'finance_excluded_blocks',[]):
        excluded[(item['file'],item['authority'],item['digest'])].append(item['where'])
    for (file,authority,digest),locations in excluded.items():
        docs[file].setdefault('verified_image_exclusions',[]).append({'authority':authority,'image_digest':digest,
            'locations':locations,'count':len(locations),'status':'resolved_finance_excluded',
            'reason':'程序已核对实际原件、全部位置及本批答复；不是待处理图像，无需模型重复登记'})
    for path in catalog.paths:docs[path.name]
    # The source inventory decides which sheets carry data/rules. It needs
    # the directory of documents, not every paragraph; the next nodes will
    # inspect every actual source unit in small chunks.
    for doc in docs.values():
        entries=doc['text_units'];doc['text_unit_count']=len(entries);doc['text_units']=entries[:4]
    return {'sheets':sheets,'documents':dict(docs)}


def validate_source_inventory(catalog,proposal,*,sheet_ids=None,include_images=True):
    from bonus_agent.source_integrity import require_readable_structures
    require_readable_structures(catalog)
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
    from bonus_agent.parsing.docs import CURRENT_SOURCE_READER
    if include_images and getattr(catalog,'reader_version',None)==CURRENT_SOURCE_READER:
        from bonus_agent.source_integrity import material_source_proof
        proof=material_source_proof(catalog)
        decisions=proposal['unreadable']
        # The actual program proof, not another model interpretation of a
        # user answer, is the single authority. Empty means no unresolved
        # images. Older frozen contracts may contain an explicit ledger of
        # those same authorized exclusions; validate it without modifying it.
        if decisions not in ({},[]):
            resolved={f'{i["file"]}/{i["where"]}':i['authority'] for i in proof['images'] if i['kind']=='finance_excluded'}
            if not isinstance(decisions,dict) or set(decisions)!=set(resolved) or any(
                    not isinstance(v,dict) or v.get('kind')!='context' or not v.get('reason') or v.get('authority')!=resolved[k]
                    for k,v in decisions.items()):
                raise ProgramError('图像已由程序完成实际证据核验；unreadable只表示尚未解决的内容。请使用空清单，不要再次要求用户确认已处理的图像。',
                    owner='scope_mapping',kind='contract',details={'failure_code':'resolved_image_inventory','actual_resolved_count':len(proof['images'])})
    elif include_images and catalog.unreadable_blocks:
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
    raw=normalized(text).rstrip('。.;；')
    raw=re.sub(r'^(?:[-*]|\d+[.、)])','',raw)
    # A procedural instruction to read the attached rules creates no new
    # source field or financial formula. Full-match only; never hide the
    # adjacent substantive rules or any explicit calculation/selection.
    if re.fullmatch(r'(?:获取|收集|读取|查阅|阅读)(?:激励|奖励|奖金|提成|计奖|计佣)?(?:核算|计算)?(?:规则|制度|政策)(?:文件|材料|文档),?(?:清楚|了解|熟悉|明确|理解)(?:激励|奖励|奖金|提成|计奖|计佣)?(?:核算|计算)?(?:规则|口径|制度)',raw):return True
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


def _non_directive_label(text):
    q=normalized(text)
    return bool(re.fullmatch(r'[A-Za-z\u3400-\u9fff、，,与及和·_\-]{1,85}',q)
                and not re.search(r'一律|必须|须|不得|不计|不发|不予|禁止|只能|仅|只取|全部|所有|全员|停止|取消|按照|按|依据|根据|百分之|等于|大于|小于|至少|至多|超过|到期|为准|归零|计为|记为|每(?:名|人|个|笔|单)',q))


def document_title(unit):
    """Only an unambiguous, actual opening document title is structural.

    A first paragraph can instead be a substantive rule. Never discard
    directives, numeric rates, comparisons or formulas on the basis of its
    position, a style name, or the mere presence of the word '制度'.
    """
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return False
    if not re.search(r'\.(?:docx?|md|txt)$',str(unit.get('file','')),re.I):return False
    if str(unit.get('where','')) not in ('1','第1行'):return False
    raw=str(unit.get('text','')).strip()
    if '\n' in raw:return False
    q=normalized(raw)
    title=re.sub(r'^\d{4}年(?:\d{1,2}月)?','',q)
    return bool(re.fullmatch(r'[\u3400-\u9fff]{2,45}(?:制度|规定|辦法|办法|规则|規則|细则|標準|标准|指引|说明)',title)
                and re.search(r'奖金|獎金|奖励|獎勵|薪酬|绩效|提成|佣金|补贴|考核|计奖',q)
                and not re.search(r'上限|下限',q) and _non_directive_label(title))


def document_section_heading(unit):
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return False
    raw=str(unit.get('text','')).strip()
    # A physically marked, numbered topic heading is not itself a formula.
    # No numeric policy, imperative or comparison is accepted as a heading.
    m=re.fullmatch(r'#{1,6}\s+(?:[一二三四五六七八九十]+|\d+)[、.．\s]+([^\n]+)',raw)
    return bool(m and _non_directive_label(m[1]))


def native_comparison_table_caption(unit,catalog):
    """A proven actual slide caption is not another calculation formula."""
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return None
    raw=normalized(unit.get('text',''));page=re.fullmatch(r'第(\d+)页',str(unit.get('where','')))
    if not page or not re.search(r'(?i)vs|对比|比较',raw):return None
    # Bare comparisons can define the actual numerator/denominator of an
    # adjustment (e.g. inventory amount vs. average shipments). Keep those
    # operative. Only an explicitly thematic summary caption is structural.
    if not re.search(r'(?:提成|奖金|奖励|计奖|薪酬)(?:总包|总额|金额)?(?:变化|调整|变化情况|对比情况)$',raw):return None
    if re.search(r'必须|须|应当|不得|一律|不发|不计|按照|依据|按.{0,20}计算|若|如果|例如|固定为|等于|[=<>%％]|\d',raw):return None
    for tid,t in catalog.tables.items():
        if t.file!=unit.get('file') or t.page!=int(page[1]) or t.sheet_name or len(t.rows)<2:continue
        if raw not in {normalized(part) for part in re.split(r'\s+\|\s+',t.title)}:continue
        if not any(re.search(r'[<>≤≥%％]|[\d].{0,4}[-–~至到].{0,4}[\d]',str(cell)) for cell in t.rows[0][1:]):continue
        if not any(sum(bool(re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)%?',normalized(v))) for v in row[1:])>=2 for row in t.rows[1:]):continue
        return {'table':tid,'source':t.location(1,1),'title':unit['text'],'reason':'同一实际制度表的比较标题；阈值及实际系数由原生表行与真实计算规则负责'}
    return None


def pure_worked_example(unit):
    """A worked arithmetic illustration is not a new global equation.

    Keep its original text/position as evidence; only classify the whole
    unit this way when all continuation sentences explicitly refer to the
    same example, not to actual eligibility, rates or other general rules.
    """
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return False
    clauses=[x.strip() for x in re.split(r'[。；;\n]+',unit['text']) if x.strip()]
    return bool(clauses and re.match(r'^(?:例如|举例|示例|譬如|比如|计算示例)',clauses[0]) and re.search(r'\d',clauses[0])
                and not re.search(r'(?:必须|不得|一律|所有|全部|均须|适用于|实际应)',unit['text'])
                and all(re.match(r'^(?:此例|本例|该示例|以上示例|此示例)(?:仅|只)?(?:说明|演示|用于|展示|不代表)',x) for x in clauses[1:]))


def explicit_eligible_missing_check(quote):
    q=normalized(quote)
    return bool(re.search(r'(?:有|具备|符合|满足)(?:本月|本期|本批)?(?:计奖|计佣|奖励|核算|发放)?(?:资格|条件)(?:的)?(?:员工|人员|个人|对象)[^。；;]{0,65}(?:若|如|当)(?:缺|缺少|没有|无|未有)',q)
                and re.search(r'报(?:缺失|异常|错误)|不得(?:自动|直接)?(?:填|补)|不能(?:自动|直接)?(?:填|补)',q))


def explicit_parameter_authority(quote):
    q=normalized(quote)
    return bool(re.search(r'(?:参数|系数|标准|费率|比例|上限)[^。；;]{0,120}(?:不能|不得|不应|不可)[^。；;]{0,75}(?:推测|推断|猜测|估算|反推)',q))


def _material_count(value):
    return int(value) if str(value).isdigit() else {'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}.get(value)


def _verified_material_file(declared,description,catalog):
    """Resolve an exact name, or a uniquely evidenced spreadsheet rename.

    A suffix on a workbook is not sufficient evidence in itself. The stated
    sheet count and all stated sheet subjects must bijectively match the
    actual physical sheets. Multiple candidate versions remain ambiguous.
    """
    paths=list(catalog.paths);exact=[p for p in paths if p.name.casefold()==declared.casefold()]
    if len(exact)==1:return {'declared':declared,'file':exact[0].name}
    if exact:return None
    wanted=Path(declared);ext=wanted.suffix.casefold();stem=wanted.stem.casefold()
    if ext not in ('.xlsx','.xlsm','.xls'):return None
    aliases=[p for p in paths if p.suffix.casefold()==ext and re.match(re.escape(stem)+r'[_\-（( ][^\r\n]+$',p.stem.casefold())]
    if len(aliases)!=1:return None
    match=re.fullmatch(r'(?P<topics>.+?)(?P<count>[一二两三四五六七八九十]|\d+)张(?:原始)?(?:业务|数据)?(?:工作)?表',normalized(description))
    if not match:return None
    topics=[x for x in re.split(r'[、,，及与和]',match['topics']) if x];count=_material_count(match['count'])
    actual=[s.name for s in catalog.sheets.values() if s.file==aliases[0].name]
    if not count or len(topics)!=count or len(set(topics))!=count or len(actual)!=count:return None
    matches={t:[name for name in actual if re.fullmatch(re.escape(t)+r'(?:档案|确认|明细|记录|数据|台账|名单|信息|清单|表|工作表)?',normalized(name))] for t in topics}
    if any(len(v)!=1 for v in matches.values()) or len({v[0] for v in matches.values()})!=count:return None
    return {'declared':declared,'file':aliases[0].name,'actual_sheet_count':count,'actual_sheet_subjects':{k:v[0] for k,v in matches.items()}}


def verified_material_index(unit,catalog,*,with_evidence=False):
    """A document inventory is verified against real uploaded filenames.

    This only recognizes explicit required-input/content tables consisting of
    descriptive labels. Missing files or operative words/numbers leave the
    source for normal rule extraction and material-question processing.
    """
    if any(unit.get(k) for k in ('authority','active_text','superseded_entirely')):return None
    def header(cells):
        h=[normalized(x) for x in cells]
        return (len(h)==2 and h[0] in ('必备输入','必需输入','必备材料','必需材料','所需文件','必备文件')
                and h[1] in ('所载必要内容','所载内容','必要内容','材料内容','文件内容'))
    def cells(line):return [x.strip() for x in line.strip().strip('|').split('|')]
    raw=unit['text']
    if unit.get('table'):
        if not header(unit.get('table_header',[])):return None
        if unit.get('row')==1:return []
        rows=[cells(raw)]
    else:
        lines=[x.strip() for x in raw.splitlines() if x.strip()]
        if len(lines)<3 or not all(x.startswith('|') and x.endswith('|') for x in lines) or not header(cells(lines[0])):return None
        if not all(re.fullmatch(r':?-{3,}:?',x) for x in cells(lines[1])):return None
        rows=[cells(x) for x in lines[2:]]
    result=[]
    for row in rows:
        if len(row)!=2 or not _non_directive_label(row[1]):return None
        evidence=_verified_material_file(row[0],row[1],catalog)
        if not evidence:return None
        result.append(evidence)
    if len({r['file'] for r in result})!=len(result):return None
    return result if with_evidence else [r['file'] for r in result]


def verified_material_version_declaration(unit,catalog,complete_sources):
    """Discharge source-pack metadata by actual file evidence, not a dummy query.

    No statement about data values or formula completeness is inferred from a
    manifest. Only a fully recognized, non-arithmetic version/scope document
    declaration whose named reference files are absent is handled here.
    """
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return None
    actual={p.name.casefold() for p in catalog.paths}
    if not complete_sources or actual!={name.casefold() for name in complete_sources}:return None
    statements=[normalized(t) for t in re.split(r'[。；;\n]+',unit['text']) if normalized(t)];count=None;excluded=[]
    for text in statements:
        m=re.fullmatch(r'([一二两三四五六七八九十]|\d+)份(?:输入|材料|文件)共同构成(?:完整且)?唯一的?生效版本(?:,均适用本周期)?',text)
        if m and count is None:count=_material_count(m[1]);continue
        if re.fullmatch(r'(?:没有|无)后续补充或待定参数',text):continue
        m=re.fullmatch(r'([^,;。]+\.(?:xlsx|xlsm|xls|csv|pdf|docx|pptx))仅供(?:验收人员|财务人员|核验人员|验收|核验)(?:核对|比对|验证),?(?:不能|不得|禁止)(?:作为(?:待验收智能体|智能体|模型|程序)?的?输入|上传为输入)',text,re.I)
        if m and m[1].casefold() not in actual:excluded.append(m[1]);continue
        return None
    if count!=len(actual):return None
    return {'actual_files':sorted(complete_sources),'declared_count':count,'confirmed_absent_reference_files':excluded}


def administrative_context_reason(source):
    if source.get('illustrative_example'):return '原文为明确计算示例，保留真实示例及位置，不将示例金额变成全局公式'
    if aliases:=source.get('verified_material_aliases'):
        return '已核对真实文件目录；'+ '；'.join(f"《{a['declared']}》对应实际《{a['file']}》，原文列出的全部 {a['actual_sheet_count']} 张表均逐一匹配" for a in aliases)+'。实际规则及业务数据仍分别逐项校验。'
    if source.get('verified_material_index'):return '原文所列实际输入文件均已核对存在；正文、规则表及业务材料分别逐项校验'
    if proof:=source.get('verified_material_version'):
        return f"已核对原文声明的 {proof['declared_count']} 份实际生效材料"+('，仅供验收的'+ '、'.join(proof['confirmed_absent_reference_files'])+'不在输入内' if proof['confirmed_absent_reference_files'] else '')+'；实际参数、规则和数据仍须分别核验，不凭完整性声明推断金额。'
    return '材料确认范围及版本优先级说明；真实核算条款仍逐项保留，不重复变成数据绑定或金额公式'


def verified_document_citations(unit,catalog):
    """Preserve pure actual cross-references without inventing parameters.

    Resolve a bare file-format pointer only when exactly one corresponding
    uploaded document exists. A formula, operative source-selection rule or
    unresolved/ambiguous pointer stays in normal semantic extraction.
    """
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return []
    formats={'pdf':{'.pdf'},'ppt':{'.ppt','.pptx'},'pptx':{'.pptx'},'word':{'.doc','.docx'},'docx':{'.docx'}}
    result=[]
    for sentence in re.findall(r'[^。；;\n]+(?:[。；;]|$|(?=\n))',unit['text']):
        sentence=sentence.strip();q=normalized(sentence).rstrip('。.;；')
        m=re.fullmatch(r'([\u3400-\u9fff]{1,26})(?:详见|参见|见)(PDF|PPTX?|WORD|DOCX)',q,re.I)
        if not m or not _non_directive_label(m[1]) or not re.search(r'(?:参数|标准|规则|条件|系数|边界|公式|口径|筛选)$',m[1]):continue
        candidates=[p.name for p in catalog.paths if p.suffix.casefold() in formats[m[2].casefold()]]
        if len(candidates)==1:result.append({'quote':sentence,'file':candidates[0]})
    return result


def base_amount_declaration(quote):
    """A plain denomination/tax label, not an input scaling instruction.

    Scaled units, currency conversion, tax calculation, and conditional
    amounts are deliberately not matched by this declaration classifier.
    Explicit physical-input assertions take precedence at the call site.
    """
    q=normalized(quote).rstrip('。.;；')
    return bool(re.fullmatch(r'金额(?:的)?单位(?:均|统一|皆)?(?:为|是|:)(?:人民币元|美元|港元|欧元|日元|英镑|CNY|USD|HKD|EUR|JPY|GBP|RMB元|元)(?:[,、]?(?:税前|税后)(?:金额)?)?',q,re.I))


def document_report_declaration(unit):
    """Return the exact denomination span of a metadata-only source unit."""
    if any(unit.get(k) for k in ('authority','table','active_text','superseded_entirely')):return None
    raw=str(unit.get('text','')).strip()
    parts=[p.strip() for p in raw.split('|') if p.strip()]
    declared=[p for p in parts if base_amount_declaration(p)]
    if len(declared)!=1:return None
    for p in parts:
        if p==declared[0]:continue
        q=normalized(p)
        if not (re.fullmatch(r'[A-Z]{1,16}(?:[-_]\d{2,12})+(?:[-_][A-Z\d]{1,12})*',q)
                or re.fullmatch(r'\d{4}年\d{1,2}月',q)
                or re.fullmatch(r'(?:验收|测试|演示|教学)?(?:专用|用)?(?:虚构|模拟|示例)(?:制度|材料|数据|样例|文件)',q)):
            return None
    return declared[0]


def explicit_named_report_output(quote,source):
    """A complete physical output-name | already named value(s) declaration.

    This only establishes the consumer. A field caption is neither a new
    amount nor proof that that amount exists. Instructions, expressions,
    conditions and mixed original units still need substantive review.
    """
    if source.get('authority') or source.get('superseded_entirely'):return None
    q=normalized(quote).rstrip('。.;；')
    raw=normalized(source.get('active_text',source.get('text',''))).rstrip('。.;；')
    if not q or q!=raw:return None
    m=re.fullmatch(r'(?:输出|輸出)(?:Excel|报表|報表|表格|工作簿|电子表格)[-:—](?P<label>[^|]+)\|(?P<values>[^|]+)',q,re.I)
    if not m:return None
    values=re.split(r'[,、]',m['values']);label=m['label']
    nouns=r'(?:金额|金額|总额|總額|提成|奖金|獎金|佣金|返利|收入|费用|費用|编号|編號|日期|名称|名稱|姓名|类别|類別|编码|編碼|标记|標記|状态|狀態|比例|费率|費率|系数|係數|数量|數量|份额|份額|尾差|差额|差額|合计|合計)'
    def name(x):
        return bool(re.fullmatch(r'[\w\u3400-\u9fff]{1,48}'+nouns,x) and not re.search(
            r'^(?:按|根据|依据|仅|只|若|如果|当|先|再|另|须|必须|应当|需要|将|把)|计算|扣除|扣减|加发|减去|加上|乘以|除以|取整|舍入|归零|为零|不发放|不计入',x))
    if not name(label) or not all(name(v) for v in values):return None
    return {'route_kind':'explicit_named_report_output','quote':quote,'file':source.get('file'),'where':source.get('where'),
        'phase':'export','level':'report','operation':'report','kind':'output','output_label':label,'existing_value_labels':values,
        'explanation':'原件完整输出字段行只指定报表名称和已计算的指标名称，不新增金额、资金条件或金额计算。仍须正式核验报表实际来源和展示。'}


def explicit_period_population(quote):
    """Route an actual stated date range to population, never a rate."""
    q=normalized(quote).rstrip('。.;；')
    date=r'(?:(?:\d{4}年)?\d{1,2}月\d{1,2}日|\d{4}-\d{1,2}-\d{1,2})'
    return bool(re.fullmatch(r'(?:本)?(?:核算|统计|计奖|计佣|奖励|计提)(?:周期|期间|范围)(?:为|是|:)'+date+r'(?:至|到|~|—|-)'+date+r'(?:[,、]?(?:包含|含|包括)(?:首尾|起止|两端)(?:两天|日期|日)?)?',q))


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


def verified_report_field_requirements(units,*,all_units=None):
    """Actual, unambiguous column declarations and formula-format commands.

    The parser already links contiguous physical report fields to their
    original header. A header can itself contain a real output obligation
    (e.g. use formulas rather than values); it is not a pure section title.
    Only protect complete, display-only source text. A mixed instruction,
    executable calculation, or unsupported layout remains reviewable.
    """
    from bonus_agent.adaptive_report_layout import split_fields
    from bonus_agent.recovery import fingerprint
    result={};all_units=units if all_units is None else all_units
    head=re.compile(r'^\s*(?:\d+[.、]\s*)?(?:原始列|计算列|计算字段|备注列|项目列|输出列|项目字段|订单字段|合同字段)(?:\s*[（(](?P<format>[^）)\n]*)[）)])?\s*[：:](?P<fields>.*)$')
    def display_fields(text):
        labels=split_fields(text.rstrip('。'))
        if len(labels)<2 or any(len(x)>62 or re.search(r'需要|应当|按照|根据|如果|必须|每个项目|一行|不能|不可以|否则|扣除|扣减|减去|加上|乘以|除以|四舍五入|舍入|归零|仅计|[。；;]',x) for x in labels):return None
        # A field caption may mention an existing amount or a displayed
        # calculation. Literal arithmetic/assignments need their separate
        # report-formula proof rather than blanket immutable classification.
        if explicit_formulas(text) or re.search(r'[=<>*/÷×]|\d\s*[%％]',text):return None
        return labels
    def formula_format(text):
        parts=[p.strip() for p in re.split(r'[,，；;]',text) if p.strip()]
        formula=False
        for p in parts:
            q=normalized(p)
            if re.fullmatch(r'(?:(?:每|各|所有|全部)(?:个|项)?(?:计算)?(?:列|字段|单元格))?(?:都|均|一律)?(?:必须|须|应当|应|需要|需|要)?(?:写成|写为|填写|填入|使用|采用|用|保留|生成|输出|显示为|列示为)(?:Excel|电子表格)?(?:计算)?公式',q,re.I):
                formula=True;continue
            if re.fullmatch(r'(?:公式)?(?:必须|须|应当|应|需要|需)?(?:引用|关联|参照|链接)(?:本行|当前行|同一行|对应行|实际|原始)?[\w、和及与（）()「」“”·]{1,120}',q) and not re.search(r'扣除|扣减|增加|减少|冻结|归零|乘以|除以|按比例|四舍五入|舍入|加上|减去',q):continue
            if re.fullmatch(r'(?:能|能够|可|便于|方便)?(?:看出|查看|追溯|核对|复核|保留|展示)(?:实际)?(?:计算|核算)(?:过程|公式|路径|依据|明细)',q):continue
            if re.fullmatch(r'(?:不要|不得|不能|不应|禁止|避免|不可)(?:只|仅)(?:写|填写|填入|填|显示|输出|给出|保留)(?:最终|静态|固定)?(?:结果值|结果|数值|值)',q):continue
            return None
        return parts if formula else None
    for uid,u in units.items():
        if any(u.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble')):continue
        context=u.get('report_field_list');raw=u.get('active_text',u['text'])
        if not isinstance(context,dict) or context.get('file')!=u.get('file') or not isinstance(context.get('text'),str):continue
        parents=[k for k,v in all_units.items() if v.get('file')==context['file'] and v.get('where')==context.get('where')
                 and normalized(v.get('active_text',v['text']))==normalized(context['text']) and not v.get('superseded_entirely')]
        if len(parents)!=1:continue
        # These are actual physical source contracts, not a model claim
        # that a calculation is a heading or some unrelated output field.
        same=parents[0]==uid and context.get('where')==u.get('where') and normalized(context['text'])==normalized(raw)
        fields=None;formats=None
        if same:
            if not (m:=head.fullmatch(raw.strip())):continue
            if m['format']:
                if not (formats:=formula_format(m['format'])):continue
            if m['fields'].strip() and not (fields:=display_fields(m['fields'])):continue
            if not formats and not fields:continue
        else:
            if not head.fullmatch(context['text'].strip()) or not (fields:=display_fields(raw)):continue
        linked=[]
        if same:
            linked=[k for k,v in all_units.items() if k!=uid and v.get('report_field_list')==context]
        result[uid]={'kind':'actual_report_field_requirement','source_unit':uid,'file':u['file'],'where':u['where'],
            'actual_quote':raw,'actual_source_digest':fingerprint(raw),'actual_report_heading':deepcopy(context),'actual_report_heading_unit':parents[0],
            'requirement_type':'formula_column_format' if formats else 'report_field_names','actual_format_directives':formats or [],
            'actual_field_names':fields or [],'linked_physical_field_units':linked,'phase':'export','level':'report','operation':'report',
            'does_not_add_money_or_new_formula':True,
            'explanation':('原文虽是计算列父标题，但明确要求实际列使用可追溯公式而不是只写结果值，必须登记为独立输出义务。其子行分别登记各自真实字段。' if formats else '实际输出字段的物理列声明，不是纯标题，也不是新增奖金金额。')+
                '程序保留完整原文；后续报表仍须核对每列真实数据、实际公式及Excel回读。'}
    return result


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
        if document_title(unit) or document_section_heading(unit):
            unit.update(document_title=True,structural_header=True)
        if caption:=native_comparison_table_caption(unit,catalog):
            unit.update(structural_header=True,native_table_caption=caption)
        if (materials:=verified_material_index(unit,catalog,with_evidence=True)) is not None:
            if materials:
                unit.update(verified_material_index=[m['file'] for m in materials],administrative_preamble=True)
                aliases=[m for m in materials if m['declared'].casefold()!=m['file'].casefold()]
                if aliases:unit['verified_material_aliases']=aliases
            elif unit.get('table') and unit.get('row')==1:unit['structural_header']=True
        if pure_worked_example(unit):
            unit.update(illustrative_example=True,administrative_preamble=True)
        if declaration:=document_report_declaration(unit):
            unit['report_declaration']=declaration
        if citations:=verified_document_citations(unit,catalog):
            unit['document_citations']=citations
        catalog.blocks[uid]=unit
    # Version/exclusion statements refer to the actual source pack, not a
    # financial calculation or fictional spreadsheet. Obtain completeness
    # from one real manifest (including its physical native table rows), not
    # by mixing different documents' unrelated partial lists.
    actual={p.name for p in catalog.paths};complete=set();native=defaultdict(set)
    for unit in units.values():
        names_=set(unit.get('verified_material_index',[]))
        if names_==actual and actual:complete.add(unit['file'])
        if names_ and unit.get('table'):native[(unit['file'],unit['table'])].update(names_)
    complete.update(file for (file,_),names_ in native.items() if names_==actual and actual)
    for uid,unit in units.items():
        if unit['file'] in complete and (proof:=verified_material_version_declaration(unit,catalog,actual)):
            unit.update(verified_material_version=proof,administrative_preamble=True)
            catalog.blocks[uid]=unit
    # Scoped other-award runs retain the complete original source proof, but
    # subsequent roster/replay readers must never regenerate excluded rules.
    from bonus_agent.award_scope import restrict_units
    return restrict_units(catalog,units)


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
    """Bounded deterministic chunks, keeping each physical table together.

    A small complete native table is a natural review unit. A genuinely
    large table or a table partly reviewed in an earlier round may still
    require several source chunks; their actual row ownership is proved
    separately rather than inferring missing rows from any one chunk.
    """
    chunk={};size=0;family=None
    for uid,unit in units.items():
        cost=len(unit['text'])+len(unit.get('title',''))+100
        table_family=(unit.get('file'),unit['table']) if unit.get('table') else None
        if chunk and (len(chunk)>=max_units or size+cost>max_chars or family!=table_family and (family is not None or table_family is not None)):
            yield chunk;chunk={};size=0
        chunk[uid]=unit;size+=cost;family=table_family
    if chunk:yield chunk


def _has_arithmetic(text):
    """A footnote marker or a bare signed literal is not a binary expression."""
    if document_literal(text):return False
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
    if acquisition_list(str(text)):return []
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
        # An enclosing prose parenthesis can keep a worked numerical
        # example attached to the end of a complete symbolic expression.
        if rhs and (example:=re.search(r',(?:比如|例如|举例)[:：]?',rhs)):
            expression=rhs[:example.start()]
            illustration=rhs[example.end():]
            if (expression.count('(')==expression.count(')') and _has_arithmetic(expression)
                    and re.search(r'=\d+(?:\.\d+)?[*/+-]\d+(?:\.\d+)?=\d+(?:\.\d+)?',illustration)
                    and not re.search(r'[^\d.][*/+-]|[*/+-][^\d.]',illustration)
                    and not re.search(r'=[^\d.]',illustration)):
                rhs=expression
        arithmetic=rhs and _has_arithmetic(rhs)
        if arithmetic:
            # Numeric band labels are parameter tables, not formulas.
            if re.fullmatch(r'[\d%万亿元.,<>+=-]+',rhs):continue
            result.append(rhs.strip(',，:：'))
    return list(dict.fromkeys(result))


def explicit_formula(text):
    found=explicit_formulas(text)
    return found[0] if found else None


def literal_branch_pair(quote,*,require_complementary=True):
    """Two complete original assignments to the same output.

    A whole conditional is a single formula contract. Distinct source names
    used in different mutually exclusive branches may refer to the same
    actual amount; distinct operands inside either branch still cannot be
    aliased. This recognizer never invents an else branch or its predicate.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
    cells=q.split('|')
    if len(cells)>2 or len(cells)==2 and re.search(r'示例|举例|废止|旧规则',cells[0]):return None
    pieces=cells[-1].split(';')
    if len(pieces)!=2:return None
    found=[]
    for part in pieces:
        m=re.fullmatch(r'(?P<condition>[^,;=]{2,100})[,，](?P<target>[A-Za-z_\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]{0,60})=(?P<rhs>[^;。|]+)',part)
        if not m:return None
        rhs=m['rhs'];actual=explicit_formulas(part)
        if actual:
            if len(actual)!=1 or normalized(actual[0])!=rhs:return None
        elif not re.fullmatch(r'(?:[A-Za-z_\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]{0,60}|[+-]?\d+(?:\.\d+)?)',rhs):return None
        found.append(m.groupdict())
    a,b=found
    if a['target']!=b['target']:return None
    x,y=a['condition'],b['condition'];token=None
    # Complementary quantified conditions: same subject and event with at
    # least one incomplete record vs every record completed. This includes
    # acceptance, dispatch and other award domains, not just payments.
    for negative,positive in ((x,y),(y,x)):
        if m:=re.fullmatch(r'(?P<subject>[^,;=]*?)存在未(?P<action>[^,;=]+)',negative):
            if positive==m['subject']+'全部已'+m['action']:token=m['action'];break
        if m:=re.fullmatch(r'(?P<subject>[^,;=]*?)不符合(?P<action>[^,;=]+)',negative):
            if positive==m['subject']+'符合'+m['action']:token=m['action'];break
    if y=='否则':token=x
    if require_complementary and not token:return None
    return {'target':a['target'],'conditions':[x,y],'expressions':[a['rhs'],b['rhs']],'condition_token':token}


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
    numeric=r'[+-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:%|‰|人民币元|万元|亿元|元|美元|港元|欧元|日元|英镑)?'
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
    if not found and source.get('primary_grain')=='direct_recipient_primary' and re.search(r'每(?:单|笔|条|件)[^|]{0,25}(?:金额|扣款|扣减)|单价|保障标准|(?:个人|员工)[^|]{0,12}(?:上限|封顶)',normalized('|'.join(header))):
        found={'project_policy'}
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
    if re.search(r'(?:保留|四舍五入)(?:到|至)分|(?:汇总|累计)(?:值|金额)?(?:保留)?(?:到|至)分',q):result.add(2)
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


def explicit_person_award_action(quote):
    """Prove a conditional award to a person or a deduction of their award.

    Distinguish the actual recipient/account from a whole-project reserve.
    Do not infer that the condition occurred, invent a rate, or suppress an
    additional primary-funding clause. A combined responsibility exemption
    and subsequent personal award can remain one original source clause.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.;；')
    parts=[x for x in re.split(r'[;；]',q) if x]
    if not parts:return None
    condition=r'(?:若|如果|当|如)[^,;。()]{1,100},'
    exemption=condition+r'(?:非[^,;。]{1,25}责任|责任不归[^,;。]{1,25}),不(?:做|适用|实施|予以)?(?:以上|上述)?处罚'
    if len(parts)>1 and not all(re.fullmatch(exemption,x) for x in parts[:-1]):return None
    body=parts[-1]
    role_suffix=r'(?:员工|員工|人员|人員|专员|專員|主管|经理|經理|技师|技師|工程师|工程師|顾问|顧問|审核员|審核員|代表|经办人|负责人|負責人|责任人)'
    person=r'(?:新(?:人|员工|業務員|业务员|同事)|(?:该|该名|相关|实际|责任)?(?:业务员|業務員|销售员|銷售員|'+role_suffix+r'|[\u3400-\u9fff]{1,20}'+role_suffix+r'))'
    money=r'(?:奖金|獎金|奖励金额|獎勵金額|提成|佣金|奖金金额|提成金额|佣金金额|回款金额|追回金额|收入|实际应得金额)'
    basis=r'(?:(?:按照|按|依据|根据)[^,;。()]{0,55}'+money+r',)?'
    fraction=r'(?:(?:以|按)(?:(?:一定|实际|约定|核定|批准|指定|确认|规定|相应)(?:的)?比例|\d+(?:\.\d+)?(?:%|‰|元)))?'
    decision=r'[^,;。()]{1,35}(?:决策|決策|决定|決定|确认|確認|审批|審批|核定|确定)'
    suffix=r'(?:,(?:具体)?(?:奖励|奖酬|计奖)?(?:比例|金额|数额)由'+decision+r')?'
    award=condition+basis+fraction+r'(?:奖励给|獎勵給|奖励予|奖励给与|给予奖励给|奖给)'+person+r'(?:本人)?'+suffix
    individual=r'(?:'+person+r'(?:的)?|[\u3400-\u9fff]{2,24}的)(?:个人|個人|本人)(?:的)?(?:奖金|獎金|提成|佣金)'
    penalty=condition+r'(?:扣减|扣減|扣除|扣发|扣發)'+individual+r'(?:\d+(?:\.\d+)?(?:%|‰|元))?(?:\((?:一事一议,)?'+decision+r'\))?'
    if re.fullmatch(award,body):op='assignment'
    elif len(parts)==1 and re.fullmatch(penalty,body):op='adjustment'
    else:return None
    return {'kind':'explicit_person_award_action','actual_quote':quote,'phase':'roster','level':'person','operation':op,
        'actual_action':body,'preserved_exemptions':parts[:-1],
        'explanation':'原文明确奖励给自然人或扣减个人奖金；不是从主对象提成总额再扣一次。实际触发记录、人员身份、比例/金额和决策凭证仍须核验，未提供时不得自行假定。'}


def annotate_explicit_recipient_report_routes(units):
    """Only source units with new actual evidence need another review.

    This metadata is reconstructed from original text. It invalidates the
    corresponding old source-review candidate without erasing other
    independent receipts or the previously frozen calculation.
    """
    from bonus_agent.recovery import fingerprint
    for source in units.values():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble')):continue
        raw=source.get('active_text',source['text']).strip()
        if report:=explicit_named_report_output(raw,source):
            source['verified_named_output_route']={'version':'actual_named_output_v1','source_digest':fingerprint(raw),'proof':report}
        personal=[]
        for line in raw.splitlines():
            for quote in [line.strip(),*(x.strip() for x in re.split(r'(?<=[。；;])',line))]:
                if not quote or any(p['actual_quote']==quote for p in personal):continue
                if action:=explicit_person_award_action(quote):
                    personal.append({k:v for k,v in action.items() if k not in ('phase','level')})
        if personal:source['verified_person_award_actions']={'version':'actual_person_award_v1','source_digest':fingerprint(raw),'actual_actions':personal,
            'grain_boundary':'若真实主核算对象是项目/订单，个人奖惩属于人员账；若直接以人员为主对象，按已确认的实际个人资金计算链路处理。只证明原文主体，不证明当前已经触发。'}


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


def explicit_deferred_recipient_clause(quote):
    """Actual allocation deferred until a recipient roster is supplied."""
    q=normalized(quote).rstrip('。.;；')
    if '。' in q or re.search(r'回款后|到账后|还款后|付款后|不参与|排除|剔除|冻结全部项目',q):return False
    return bool(re.search(r'(?:提供|补齐|补充|确认|取得|收到|登记)(?:实际|完整|具体|实名|人员|分配|角色)*(?:名单|名單)(?:后|後|之后|之後)(?:再|方可|才|才能)?(?:进行)?(?:分配|归属|歸屬)',q)
                or re.search(r'(?:待|等到)(?:实际|完整|具体|实名|人员|分配|角色)*(?:名单|名單)(?:提供|补齐|确认|到齐)(?:后|後)(?:再|方可|才)?(?:分配|归属|歸屬)',q))


def explicit_role_remainder_destination(quote):
    """An explicitly unpaid/unassigned portion of an existing role share.

    A role's remaining share transferred to an organization pool is still
    attribution, not a new deduction of the entire approved object. Accept
    only the complete direct disposition and an optional literal reporting
    instruction for the same unassigned amount; no new amount or formula.
    """
    text=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。;；.')
    role=r'(?:角色|岗位|崗位)'
    remainder=r'(?:没分完|沒分完|未分完|未完全分配|未分配完(?:毕|畢)?|尚未分配完|剩余未分配|剩餘未分配)'
    amount=r'(?:金额|金額|份额|份額|部分)'
    target=r'[“”"「」『』]?(?:[\w\-]{0,30}(?:奖金|獎金)(?:包|池)|待分配|未分配)[“”"「」『』]?'
    pending=r'(?:[“"「『][\w*]{0,20}(?:未分配|待分配)[”"」』]|(?:各|该|該)?(?:角色|岗位|崗位)?(?:未分配|待分配))'
    report=r'(?:[;,](?:结果|結果|报表|報表|底稿)(?:里|裏|中)?(?:应|應|须|須|需|要)?按'+role+r'(?:分别|分別|单独|單獨)?(?:列出|列示|展示|汇总|匯總|记为|記為)'+pending+amount+r'(?:,(?:方便|便于|便於|用于|用於)(?:核对|核對|对账|對賬))?)?'
    return bool(re.fullmatch(r'(?:各|每个|每個|该|該|本)?'+role+remainder+r'(?:的)?'+amount+
        r'(?:最终|最終|最后|最後|统一|統一)?(?:算进|算進|算入|归入|歸入|归集到|歸集到|计入|計入|并入|併入|转入|轉入|记入|記入)'+target+report,text))


def annotate_role_remainder_routes(units):
    """Invalidate only an affected old source-unit review with new evidence."""
    from bonus_agent.recovery import fingerprint
    for source in units.values():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration')):continue
        raw=source.get('active_text',source['text']).strip()
        quotes=[raw] if explicit_role_remainder_destination(raw) else [line.strip() for line in raw.splitlines() if explicit_role_remainder_destination(line)]
        if quotes:source['verified_role_remainder_route']={'version':'existing_role_remainder_v1','quote':quotes[0],
            'quotes':quotes,'source_digest':fingerprint(raw),'phase':'roster','level':'person','operation':'assignment'}


def explicit_unfilled_role_destination(quote):
    """The explicitly missing named role's share stays in recipient routing.

    Require the same actual role in both the absence condition and transferred
    portion, and an explicit pool/pending destination. A whole-project hold or
    deduction is not equivalent and must retain its own funding obligation.
    """
    if explicit_role_remainder_destination(quote):return True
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


def explicit_role_dictionary_line(quote,source):
    """An actual role/duties declaration belongs to recipient attribution.

    Require a real multi-line role structure heading and a complete labeled
    description; don't infer a role from an incidental person field or name.
    Preserve all the description and don't derive a rate or eligibility.
    """
    lines=[normalized(x) for x in str(source).splitlines() if normalized(x)]
    if len(lines)<2 or not re.fullmatch(r'[\u3400-\u9fffA-Za-z]{0,24}(?:团队结构|團隊結構|角色职责|角色職責|岗位职责|崗位職責|角色定义|角色定義)',lines[0]):return False
    target=normalized(quote).rstrip('。.;；')
    def role(line):
        m=re.fullmatch(r'([^():,;。]{1,32})\(([^()]{2,220})\)',line)
        return bool(m and re.search(r'负责人|負責人|执行人|執行人|经理|經理|主管|代表|专员|專員|人员|人員|员工|員工|工程师|工程師|顾问|顧問|岗位|崗位',m[1])
                    and not re.search(r'\d|[%=]|奖金|獎金|提成|计奖|計獎|分配|分成|比例|扣减|扣減|发放|發放|资格|資格|必须|必須|不得|仅限|僅限|不得',m[2]))
    return target in lines[1:] and all(role(line) for line in lines[1:])


def explicit_roster_collection(quote):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.;；')
    return bool(re.search(r'(?:收取|收集|获取|取得|提供)[^。；;]{0,70}(?:项目|订单|合同|业务|任务)[^。；;]{0,32}(?:提成|奖金|奖励|发放|归属|分配)[^。；;]{0,20}(?:名单|名册)$',q)
                and not re.search(r'[%=]|除以|乘以|扣除|系数',q))


def explicit_reward_aggregate_basis(quote):
    """A rate/award based on an object-period amount needs a computed base."""
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.;；')
    return bool(re.fullmatch(r'(?:所有|全部|各项|各类)?(?:奖励|计奖|提成|计佣|奖金)(?:点数|点|金额|费率|系数)?(?:确认|计算|核算|确定)?[,]?(?:均|都)?以[^,;。]{2,100}(?:月|本期|当期|周期|季度)(?:的)?(?:销售额|销售金额|收入|净收入|回款金额|交易金额|业务金额|订单金额|业务数量)(?:为依据|为基础|为计算基数|作为计算基数|作为依据)',q))


# A rule's effect on the real business object is different from its source
# document or the model's arbitrary phase name. This closed capability map
# is also shown to independent responsibility reviewers; it is never a
# choice of a rate, boundary value, field or financial answer.
RULE_EFFECT_BOUNDARIES={
    'population':{'phase':'scope_mapping','level':'source','operation':'population','allowed_operations':['population'],'effect':'真实业务记录是否进入核算、主对象唯一键及物理主来源；不是给对象增加分类标签'},
    'reference_binding':{'phase':'reference_mapping','level':'source','operation':'binding','allowed_operations':['binding','validation'],'effect':'参考来源、物理关联、粒度/形状/期间/单位及数据完整性；不生成业务主对象'},
    'derived_classification':{'phase':'project_policy','level':'primary','operation':'calculation','allowed_operations':['calculation','validation'],'effect':'根据实际字段、日期、阈值等计算对象类别或计奖条件；不自动删除原业务记录'},
    'metric':{'phase':'project_policy','level':'primary','operation':'calculation','allowed_operations':['calculation','validation','parameter'],'effect':'实际基数、归组统计、公式及制度参数的计算合同'},
    'adjustment':{'phase':'coefficient_policy','level':'primary','operation':'adjustment','allowed_operations':['adjustment'],'effect':'按实际基数、参数及适用范围计算调节指标'},
    'funding':{'phase':'hold_policy','level':'primary','operation':'funding','allowed_operations':['funding'],'effect':'主对象金额闭合、暂扣或本期可分配；不把人员角色份额当主对象暂扣'},
    'recipient':{'phase':'roster','level':'person','operation':'assignment','allowed_operations':['assignment','binding','calculation','validation','parameter','adjustment','funding'],'effect':'已确认金额的归属账：包括角色份额、实名人员、组织奖金包和待分配去向；不因接收方不是自然人而变成主对象暂扣'},
    'report':{'phase':'export','level':'report','operation':'report','allowed_operations':['report'],'effect':'展示且可追溯本次真实已核算结果，不创造新金额'}
}


def canonical_rule_route(level,operation,*,effect=None,rule_id=None):
    """Translate the public semantic effect registry into its executable route.

    A reviewer may use an effect name explicitly, or put that exact advertised
    effect in the level slot. It is a known protocol representation, not an
    inferred business decision. Incompatible level/action declarations and
    unknown labels are rejected with the actual received and allowed values.
    """
    def fail(message):
        raise ProgramError(message,owner='scope_mapping',kind='contract',rules=[rule_id] if rule_id else (),
            details={'failure_code':'rule_assignment_protocol','rule_id':rule_id,
                'received':{'level':level,'operation':operation,'effect':effect},
                'allowed_levels':sorted(LEVELS),'allowed_operations':sorted(OPERATIONS),
                'allowed_effect_routes':{k:{'level':v['level'],'operation':v['operation'],'allowed_operations':v['allowed_operations']} for k,v in RULE_EFFECT_BOUNDARIES.items()}})
    if isinstance(level,str) and level not in LEVELS and level in RULE_EFFECT_BOUNDARIES:
        if effect is not None and effect!=level:fail('同一规则返回了互相矛盾的责任效果名称')
        effect=level;level=None
    if effect is not None:
        if not isinstance(effect,str) or effect not in RULE_EFFECT_BOUNDARIES:fail('责任效果名称未在统一规则协议中声明')
        route=RULE_EFFECT_BOUNDARIES[effect]
        if level is not None and level!=route['level']:fail('责任效果与返回的计算层级不一致')
        if operation is not None and operation not in route['allowed_operations']:fail('责任效果与返回的执行动作不一致')
        level,operation=route['level'],operation or route['operation']
    if not isinstance(level,str) or level not in LEVELS or not isinstance(operation,str) or operation not in OPERATIONS:
        fail('条款层级或动作不是实际执行协议中的枚举')
    return level,operation


def explicit_primary_sum_sequence(quote):
    """A raw primary sum before already-defined later calculation stages.

    A narrow grammar recognizes only an explicit same-object summation and
    a generic subsequent stage description, not a second numeric formula,
    conditional branch, exclusion or actual independent policy assignment.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.;；')
    names=r'(?:阶梯提成|阶梯奖励|提成|奖金|计奖金额|费率|提成率|系数|各项系数|调节系数|暂扣|扣减|最终金额)'
    match=re.fullmatch(r'(?P<first>先(?:合计|汇总|求和|相加)(?:每个|每一|逐个|逐|按)?(?P<entity>项目|合同|订单|对象|主对象|交易)(?:的)?[^,;。()]{1,30}(?:\([^()]{1,30}\))?)[,;]再按(?P=entity)(?:算|计算|核算)'+names+r'(?:(?:和|及|、|与)'+names+r')*',q)
    if not match or re.search(r'[%％=<>]|(?:若|如果|除外|不计入|排除|剔除|归零|四舍五入)',match['first']):return None
    return match['first']


def explicit_rule_effect(quote,source=None):
    """Witness an unambiguous source effect, without evaluating business data.

    Conservative: an actual simultaneous population exclusion or arithmetic
    obligation is not collapsed into a category. Unknown prose stays in the
    independent semantic routing path. No fixture IDs, periods or rates.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.;；')
    route=None;kind=None
    if explicit_unfilled_role_destination(quote) or explicit_pending_assignment_clause(quote) or explicit_deferred_recipient_clause(quote):
        kind='recipient';route=('roster','person','assignment')
    elif explicit_primary_sum_sequence(quote):
        kind='metric';route=('project_policy','primary','calculation')
    elif (re.search(r'(?:参考|补充|预算|目标|考核|库存|应收|欠款|回款|历史|参数)(?:数据)?(?:表|台账|清单|文件)',q)
          and re.search(r'(?:月份|期间|日期|年|月)(?:列|字段)|按(?:月|期间)',q)
          and re.search(r'转为(?:纵向|长表)|转(?:置|纵向)|宽(?:表)?转长|取消透视|展开(?:月份|期间|日期)列|纵向(?:展开|转换)',q)
          and not re.search(r'销售(?:明细|主表)[^。；;]{0,30}(?:不参与|排除|作为主集合)',q)):
        kind='reference_binding';route=('reference_mapping','source','binding')
    else:
        entity=r'(?:新|老|旧|成熟|试用|正式)(?:项目|客户|产品|订单|合同|业务|员工|人员)'
        category=bool(re.search(entity,q) or re.search(r'由(?:试用|见习)(?:转|变)为(?:正式|在岗)',q))
        transition=bool(re.search(r'(?:转为|轉為|转成|轉成|变为|變為|划为|劃為|归类|歸類|界限|划分|劃分|认定|認定|标准|標準)',q))
        # A real age/tenure/category threshold uses a supplied date and
        # duration. It is not the accounting period's primary filter.
        anchor=bool(re.search(r'首(?:次|发|發|单|單)|首发|首發|量产|量產|投产|投產|开始|開始|生效|入职|入職|合作|签约|簽約|上线|上線|存续|存續',q))
        duration=bool(re.search(r'(?:\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)(?:个|個)?(?:月|年|日|天|周|週)',q))
        exclusion=bool(re.search(r'不参与|不參與|不计入|不計入|不计算|不計算|排除|剔除|不纳入|不納入|仅纳入|僅納入|只保留|删除|刪除',q))
        if category and transition and anchor and duration and not exclusion:
            kind='derived_classification';route=('project_policy','primary','validation')
    if route is None:return None
    phase,level,operation=route
    return {'effect':kind,'phase':phase,'level':level,'operation':operation,'quote':quote,'capability':RULE_EFFECT_BOUNDARIES[kind]['effect']}


def explicit_recipient_composition(quote):
    """Exact named personnel group's complete original percentage vector.

    This proves recipient-grain ownership, not the current distribution or
    that the people are present. It cannot turn an unrelated project's
    rate, a partial vector, or an additional money rule into a role share.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。.;；')
    if re.search(r'示例|例如|举例|例外|除外|扣减|冻结|另行|归零|项目总额|订单总额|提成率|奖金率|费率|[=<>;；。]',q):return None
    head=re.fullmatch(r'(?P<name>[^(),，、;；:%]{1,60}?(?:人员|人員|成员|成員|角色|岗位|崗位))(?:包括|包含|构成为|構成為|构成比例为|構成比例為)[:：]?(?P<body>.+)',q)
    if not head:return None
    parts=[]
    for item in re.split(r'[,，、]',head['body']):
        match=re.fullmatch(r'([^(),，、;%]{1,40})\((\d+(?:\.\d+)?)%\)',item)
        if not match:return None
        parts.append({'component':match[1],'percent_literal':match[2],'ratio':str(D(match[2])/100)})
    if len(parts)<2 or len({p['component'] for p in parts})!=len(parts) or sum((D(p['percent_literal']) for p in parts),D(0))!=100:return None
    return {'actual_group':head['name'],'components':parts,'sum_percent':'100','effect':'recipient_composition'}


def normalize_compound_source_clauses(source,selected):
    """Decompose complete recognized source sentences before model routing.

    Only fully recognized compositions are changed, and every emitted quote
    is an actual contiguous substring. Scope and reference binding, a
    withholding predicate, allocation conservation and output layout are
    distinct actions even when a financial document puts them in one row.
    """
    if source.get('authority') or source.get('superseded_entirely') or source.get('structural_header') or source.get('administrative_preamble') or source.get('report_declaration'):return
    raw=source.get('active_text',source['text']).strip()
    def clause(quote,level,operation,kind='policy'):
        return {'quote':quote,'meaning':quote,'kind':kind,'level':level,'operation':operation}
    if proof:=explicit_named_report_output(raw,source):
        prior=selected.get('clauses',[])
        one=prior[0] if isinstance(prior,list) and len(prior)==1 and isinstance(prior[0],dict) else None
        if one and normalized(one.get('quote','')).rstrip('。.;；')==normalized(raw).rstrip('。.;；') and not one.get('formula'):
            # Preserve an existing complete actual quotation and its meaning,
            # but give it its proved consumer rather than the model's phase.
            one.pop('effect',None);one.update(phase='export',level='report',operation='report',kind='output')
            if selected.get('disposition')=='context':selected['disposition']='output'
        else:
            selected.update(disposition='output',reason=proof['explanation'],clauses=[clause(raw,'report','report','output')])
        return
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
    effect=clause.pop('effect',None)
    if effect is not None or isinstance(level,str) and level not in LEVELS and level in RULE_EFFECT_BOUNDARIES:
        level,operation=canonical_rule_route(level,operation,effect=effect)
    from bonus_agent.adaptive_role_units import proven_category_answer
    from bonus_agent.adaptive_questions import execution_authority_owner,proven_reference_coefficient_answer
    category_answer=proven_category_answer(source)
    coefficient_answer=proven_reference_coefficient_answer(source)
    authority_owner=execution_authority_owner(source)
    if authority_owner in PHASES:
        # A real financial revision already has an explicit responsible node.
        # The model extracts the actual obligation, it must not be asked to
        # rediscover or contradict the authoritative internal routing.
        phase=authority_owner
        level='person' if phase=='roster' else 'report' if phase=='export' else 'source' if phase in PHASES[:2] else 'primary'
        if operation is not None and operation not in OPERATIONS:raise ProgramError(f'财务确认条款实际动作枚举无效：{operation!r}；责任节点已确定为 {phase}',owner='scope_mapping',kind='contract')
        if category_answer:operation='parameter'
        elif coefficient_answer:operation='adjustment'
        elif operation is None:operation={'scope_mapping':'population','reference_mapping':'binding','project_policy':'calculation','coefficient_policy':'adjustment','hold_policy':'funding','roster':'calculation','export':'report'}[phase]
    elif level is not None or operation is not None:
        level,operation=canonical_rule_route(level,operation)
        if level=='report' or operation=='report':phase='export'
        elif level=='person' or operation=='assignment':phase='roster'
        elif level=='source':phase='scope_mapping' if operation=='population' else 'reference_mapping'
        else:phase={'population':'scope_mapping','binding':'reference_mapping','validation':'project_policy','calculation':'project_policy','adjustment':'coefficient_policy','parameter':'project_policy','funding':'hold_policy'}.get(operation,'project_policy')
    else:
        # Harmless old spelling is not a financial policy change.
        if phase=='validation' and clause['kind']=='validation':phase='reference_mapping'
        if phase not in PHASES and source.get('authority',{}).get('kind')=='question_answer':
            phase=source['authority']['owner']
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
    if authority_owner not in PHASES and not formula and not actual_assertions:
        if explicit_named_report_output(quote,source) or base_amount_declaration(quote):
            phase='export';level='report';operation='report';kind=clause['kind']='output'
        elif any(normalized(x['quote']).rstrip('。.;；')==normalized(quote).rstrip('。.;；') for x in source.get('document_citations',[])):
            # The actual referenced document is loaded. Its effective rates
            # and formulas have their own source units and checks. This span
            # remains an auditable provenance record, not a second operation.
            phase='export';level='report';operation='report';kind=clause['kind']='output'
        elif explicit_period_population(quote):
            phase='scope_mapping';level='source';operation='population'
    if authority_owner not in PHASES and kind!='output':
        if not formula and (explicit_role_dictionary_line(quote,full_source) or explicit_roster_collection(quote)):
            phase='roster';level='person';operation='assignment'
        elif not formula and explicit_recipient_composition(quote):
            # Historical correct person-level actions are compatible. A
            # model cannot move this existing recipient vector into the
            # pre-approval project parameter phase solely by using the word
            # "parameter". No actual percentage is changed here.
            if phase!='roster' or level!='person':phase='roster';level='person';operation='parameter'
        elif not formula and explicit_reward_aggregate_basis(quote):
            phase='project_policy';level='primary';operation='calculation'
        elif explicit_primary_reference_authority(quote):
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
    if authority_owner not in PHASES and not formula and kind!='output' and not native_owner:
        if effect:=explicit_rule_effect(quote,source):
            phase,level,operation=effect['phase'],effect['level'],effect['operation']
    from bonus_agent.adaptive_primary import direct_phase,DIRECT
    if (authority_owner not in PHASES and not actual_assertions and not native_owner and not formula and kind!='output'
            and source.get('primary_grain')!=DIRECT and (action:=explicit_person_award_action(quote))):
        phase,level,operation=action['phase'],action['level'],action['operation']
    if authority_owner not in PHASES and source.get('primary_grain')==DIRECT and not actual_assertions and kind!='output' and not formula:
        # A required-record check conditioned on a calculated eligibility
        # flag cannot execute before the eligibility/filter metrics exist.
        # The actual policy (not a model enum) establishes this dependency.
        if explicit_eligible_missing_check(quote):
            phase='project_policy';level='primary';operation='validation'
        elif explicit_parameter_authority(quote):
            phase='project_policy';level='primary';operation='parameter'
        elif level=='source' and operation in ('parameter','calculation','adjustment','funding'):
            actual_context=quote+' | '+' | '.join(map(str,source.get('table_header',[])))
            if full_source.lstrip().startswith('|'):actual_context+=' | '+full_source.splitlines()[0]
            physical=re.search(r'原始(?:列|数据|表)|输入(?:列|数据|表)|表头|列名|字段名|关联键|唯一键|物理列|金额单位',quote)
            if not physical and (_native_parameter_row(source) or re.search(r'参数|系数|费率|标准|比例|阶梯|计件|积分|金额|扣款|扣减|上限|保障|计算|求和|汇总|封顶',actual_context)):
                # All actual calculations in this witnessed grain apply to
                # the primary recipient. Only correct the route; the rule,
                # original numbers and actual execution checks remain intact.
                level='primary';phase={'parameter':'project_policy','calculation':'project_policy','adjustment':'coefficient_policy','funding':'hold_policy'}[operation]
    if formula and source.get('review_scope',{}).get('recipient_equation') and not native_owner:
        from bonus_agent.rule_scope import recipient_equation
        if recipient_equation(source):
            phase,level,operation='roster','person','calculation'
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
        raise ProgramError(f'明示公式 {formula!r} 必须进入实际项目或人员计算，不能仅绑定数据源',owner='scope_mapping',kind='coverage',
                           details={'unresolved_source_formulas':[formula]})
    # A numeric aggregate of primary objects is a computation, not a mere
    # declaration of the physical source relation. Keep source/relationship
    # policies separate from actual calculated metrics.
    if phase in PHASES[:2] and kind=='policy' and re.search(r'每笔|每个项目|每个订单|每项',quote) and re.search(r'金额之和|求和|计算.*(?:合计|净额)|分别汇总',quote) and not re.search(r'关联键|按.+关联|唯一键',quote):
        raise ProgramError(f'原文要求实际逐对象聚合：{quote[:230]}；请选择 level=primary, operation=calculation，而非仅登记绑定',owner='scope_mapping',kind='coverage')
    clause['phase']=phase;clause['level']=level;clause['operation']=operation
    return phase


def verified_recipient_destination_routes(units):
    """Expose the actual executable post-approval route before model review.

    Reuse the same exact role-portion recognizer and actual routing function
    that normalize a compiled clause.  A whole-object hold, missing source,
    ambiguous amount scope, or financial authority override is not a proof
    of this route.  Do not change the historical stored financial contract.
    """
    result={}
    for uid,source in units.items():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration')):
            continue
        raw=source.get('active_text',source['text'])
        spans=[]
        for line in raw.splitlines():
            # Keep actual wording and punctuation.  The recognizer requires
            # the same missing role and the same role's transferred portion.
            for quote in [line.strip(),*(x.strip() for x in re.split(r'(?<=[。；;])',line))]:
                if quote and quote not in spans:spans.append(quote)
        for quote in spans:
            if not explicit_unfilled_role_destination(quote):continue
            clause={'quote':quote,'meaning':quote,'kind':'policy','level':'person','operation':'assignment'}
            if route_clause(clause,source,None)!='roster' or (clause['level'],clause['operation'])!=('person','assignment'):continue
            result.setdefault(uid,[]).append({'quote':quote,'file':source.get('file'),'where':source.get('where'),
                'phase':'roster','level':'person','operation':'assignment','amount_scope':'existing_role_share',
                'stage':'after_confirmed_primary_pool','destination_kind':'organizational_pool_or_pending',
                'explanation':('原文明确角色没分完/剩余未分配部分仅转移其已有余额，仍保留各角色未分配追踪。' if explicit_role_remainder_destination(quote) else '原文明确缺位角色仅转移该角色已有份额。')+
                    'person/assignment是归属账的内部名称，包含组织奖金包及非实名待分配；不增减主对象已确认金额。'})
    return result


def verified_derived_classification_routes(units):
    """Prove the canonical producer of a pure actual category transition.

    The legacy operation label is part of the executable route rather than
    a second business decision. Only an original single classification
    span with no arithmetic, money action, exception or population filter
    qualifies. The actual condition, threshold and category outputs remain
    reviewable; later calculation must actually use the resulting class.
    """
    result={}
    expected=('project_policy','primary','validation')
    def standard_reference(q):
        # A named category standard reference can include a description of
        # how to classify the object. The actual selected rate standard is
        # a genuine further obligation, not a second numerical parameter;
        # neither its applicability nor a conflicting table column is
        # decided by this internal route witness.
        category=r'(?:新|老|旧|舊|成熟|试用|試用|正式)(?:项目|項目|客户|客戶|产品|產品|订单|訂單|合同|业务|業務|员工|員工|人员|人員)'
        m=re.fullmatch(r'(?:(?:备注|備註|说明|說明)[:：])?(?:按照|按|依据|依據|采用|採用|使用)'+category+r'(?:的)?(?:奖励|獎勵|提成|计奖|計獎|奖金|獎金|费率|費率)?(?:标准|標準)(?:执行|執行|计算|計算|核算|计提|計提)\(([^()]+)\)',q)
        return bool(m and (e:=explicit_rule_effect(m[1])) and e['effect']=='derived_classification' and not re.search(r'扣|冻结|凍結|额外|額外|分配|比例|费率|費率|奖金|獎金|提成|金额|金額|[%=]',m[1]))
    for uid,source in units.items():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration','table')):continue
        raw=source.get('active_text',source['text']);spans=[]
        if re.match(r'^(?:[-*]\s*|\d+[.、]\s*)?(?:例如|示例|举例|计算示例|旧规则|废止|作废|草案)',raw.strip()):continue
        for line in [raw.strip(),*raw.splitlines()]:
            for quote in [line.strip(),*(x.strip() for x in re.split(r'(?<=[。；;])',line))]:
                if quote and quote not in spans:spans.append(quote)
        for quote in spans:
            q=normalized(quote).rstrip('。.;；')
            if re.search(r'[;；。=%％×*/<>]|金额|金額|比例|系数|係數|扣减|扣減|冻结|凍結|分配|封顶|封頂|例外|除外|另行|豁免|不参与|不參與|剔除|排除|示例|例如|举例|旧规则|廢止',q):continue
            named_standard=standard_reference(q)
            if re.search(r'奖金|獎金|提成|奖励|獎勵|费率|費率',q) and not named_standard:continue
            effect=explicit_rule_effect(quote,source)
            if not effect or effect['effect']!='derived_classification' or explicit_formulas(quote):continue
            try:
                for operation in ('calculation','validation','adjustment'):
                    probe={'quote':quote,'meaning':quote,'kind':'policy','level':'primary','operation':operation}
                    if (route_clause(probe,source,None),probe['level'],probe['operation'])!=expected:break
                else:
                    result.setdefault(uid,[]).append({'route_kind':'derived_classification_producer','quote':quote,'file':source.get('file'),'where':source.get('where'),
                        'phase':expected[0],'level':expected[1],'operation':expected[2],'actual_effect':effect['effect'],
                        'value_type':'category_and_standard_applicability' if named_standard else 'category','does_not_change_money_directly':True,
                        'explanation':'这是真实原文前置类别及其制度标准适用义务，后续费率/公式必须消费真实分类。project_policy/primary/validation是当前程序兼容的内部责任标签，不表示只做数据质量校验或不生成分类；adjustment在通用路由指向系数阶段，不能用另一标签覆盖已证明的类别生产职责。原文期限、边界、例外、适用对象和选用标准仍须独立核对；若实际费率栏与页备注冲突且本期真的命中，必须核对原件或提问，不能据此认定已计算金额或授权另一标准。'})
            except ProgramError:continue
    return result


def verified_recipient_composition_routes(units,candidate=None):
    result={}
    for uid,source in units.items():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration','table')):continue
        raw=source.get('active_text',source['text']);spans=list(dict.fromkeys([raw.strip(),*(x.strip() for x in raw.splitlines())]))
        for quote in spans:
            if not (composition:=explicit_recipient_composition(quote)):continue
            actual={'quote':quote,'meaning':quote,'kind':'table','level':'primary','operation':'parameter'}
            if candidate is not None:
                matches=[c for c in candidate.get('units',{}).get(uid,{}).get('clauses',[]) if normalized(c.get('quote','')).rstrip('。.;；')==normalized(quote).rstrip('。.;；')]
                if len(matches)!=1 or matches[0].get('formula') or matches[0].get('kind')=='output':continue
                actual=deepcopy(matches[0])
            if route_clause(actual,source,None)!='roster' or actual['level']!='person':continue
            result.setdefault(uid,[]).append({'route_kind':'recipient_composition','quote':quote,'file':source.get('file'),'where':source.get('where'),
                'phase':'roster','level':'person','operation':actual['operation'],'actual_composition':composition,
                'explanation':'原文是具名人员组的完整构成比例，真实购买/订单/项目提成总额必须先确认；构成是确认后的角色或人员归属层参数。正确的person内部parameter/assignment/adjustment等标签可兼容，不能把它改为主对象计奖参数。只证明原文比例和归属阶段，不能把这组数值当作本期实际名单或新增项目费率。'})
    return result


def derived_classification_review_fields(units,candidate):
    """Per-clause read-only routing leaves, recomputed for the actual draft."""
    routes=verified_derived_classification_routes(units);result=[]
    for uid,proofs in routes.items():
        clauses=candidate.get('units',{}).get(uid,{}).get('clauses',[])
        for i,clause in enumerate(clauses):
            quote=clause.get('quote','')
            if not isinstance(quote,str) or clause.get('formula') or clause.get('kind')=='output':continue
            matches=[p for p in proofs if normalized(p['quote']).rstrip('。.;；')==normalized(quote).rstrip('。.;；')]
            if len(matches)!=1:continue
            proof=matches[0];fields=('phase','level','operation')
            if any(clause.get(field)!=proof[field] for field in fields):continue
            for field in fields:
                result.append({'path':['units',uid,'clauses',i,field],'value':proof[field],
                    'source':{'kind':'actual_derived_classification_route','source_unit':uid,'actual_clause_index':i,**proof}})
    return result


def verified_closed_debt_membership_routes(units):
    """Prove the internal predicate/funding boundary from complete raw text.

    The closed-list rule is a withholding business obligation. Its upstream
    execution is a real boolean membership indicator; no ratio or money is
    changed in that predicate stage. The downstream hold policy must actually
    consume it. This evidence cannot prove a currently unbound reference or
    authorize an exception, and leaves the stored financial contract unchanged.
    """
    result={}
    for uid,source in units.items():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration')):continue
        raw=source.get('active_text',source['text']).strip();norm=normalized(raw)
        if not explicit_closed_debt_membership(raw,raw) or re.search(r'例外|豁免|除外|另行|部分.{0,12}不冻结',norm):continue
        selected={'disposition':'operative','reason':'核对原件真实条件','clauses':[]}
        normalize_compound_source_clauses(source,selected)
        quotes=[c['quote'] for c in selected['clauses'] if explicit_closed_debt_membership(c['quote'],raw)] or [raw]
        for quote in quotes:
            clause={'quote':quote,'meaning':quote,'kind':'policy','level':'primary','operation':'adjustment'}
            if route_clause(clause,source,None)!='coefficient_policy' or (clause['level'],clause['operation'])!=('primary','adjustment'):continue
            result.setdefault(uid,[]).append({'quote':quote,'file':source.get('file'),'where':source.get('where'),
                'route_kind':'closed_debt_membership_predicate','phase':'coefficient_policy','level':'primary','operation':'adjustment',
                'value_type':'bool','does_not_change_money':True,'downstream_phase':'hold_policy',
                'predicate':'按真实完整主对象键核对实际欠款清单成员，清单内为true、未列为false',
                'explanation':'这是原文资金冻结规则的前置状态指标。coefficient_policy/adjustment是程序内部先计算调整条件（含bool）的节点，不表示将冻结金额当成乘法系数、主对象剔除或金额扣减。hold_policy才依据实际冻结状态执行资金暂扣和分配闭合。当前只证明原文条件及责任路由；后续仍须验证真实清单键源、例外、全对象布尔值及实际资金消费。'})
    return result


def verified_primary_funding_action_routes(units,candidate=None):
    """Current explicit financial action, not merely an upstream condition.

    Use the same actual money-flow recognizer and route validator as the
    compiler. Only complete original single-action policy clauses qualify;
    mixed/unknown clauses and other recipient/population effects are not
    inferred. The proof describes the downstream obligation, not execution.
    """
    from bonus_agent.adaptive_authority import self_document_nonreplacement_guard
    result={}
    for uid,source in units.items():
        if any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration')):continue
        raw=source.get('active_text',source['text']).strip()
        if re.match(r'^(?:[-*]\s*|\d+[.、]\s*)?(?:例如|示例|举例|计算示例|旧规则|废止|作废|草案)',raw) or re.fullmatch(r'(?:计算|核算|分配|计奖)?(?:示例|举例|旧规则|废止规则|作废规则|草案)',normalized(source.get('title',''))):continue
        clauses=candidate.get('units',{}).get(uid,{}).get('clauses',[]) if candidate is not None else [{'quote':raw,'kind':'policy','level':'primary'}]
        for item in clauses:
            quote=item.get('quote','');kind=item.get('kind','policy')
            if not isinstance(quote,str) or not normalized(quote) or normalized(quote) not in normalized(raw):continue
            if self_document_nonreplacement_guard(quote):continue  # actual document boundary, not a funding predicate
            if item.get('level') in ('person','report') or kind=='output' or explicit_formulas(quote) or literal_branch_pair(quote,require_complementary=False):continue
            if explicit_closed_debt_membership(quote,raw) or len([x for x in re.split(r'[。；;]',quote.strip()) if x.strip()])!=1:continue
            if not _primary_money_flow(quote,'',level='primary',kind=kind):continue
            routes=[]
            try:
                for operation in ('adjustment','funding'):
                    clause={'quote':quote,'meaning':quote,'kind':kind,'level':'primary','operation':operation}
                    phase=route_clause(clause,source,None);routes.append((phase,clause['level'],clause['operation']))
            except ProgramError:continue
            if routes!=[('hold_policy','primary','funding')]*2:continue
            if candidate is not None and (item.get('phase'),item.get('level'),item.get('operation'))!=routes[0]:continue
            result.setdefault(uid,[]).append({'quote':quote,'file':source.get('file'),'where':source.get('where'),
                'route_kind':'primary_funding_action','phase':'hold_policy','level':'primary','operation':'funding',
                'effect_scope':'actual_primary_funding_before_approval','actual_execution_verified':False,
                'explanation':'原文明确规定主对象资金的实际处理动作或去向，不只是生成上游状态。funding登记该条真实资金执行义务，不代表此原文抽取节点已经计算金额。条件可由上游布尔指标提供，但后续hold_policy必须执行原文资金动作、核验金额及闭合；不能因为包含条件就把整条资金处理规则改成仅布尔标记。'})
    return result


def actual_normalized_rule_route(source,clause):
    """Witness the actual route normalizer, not another semantic guess.

    In addition to explicit source-effect grammars, route_clause has many
    source-specific compatibility/ownership corrections. A reviewer must
    not repeatedly propose a merely equivalent enum value that this real
    validator will normalize back. Re-run the exact currently reviewed
    source clause with the legitimate alternate input labels and record the
    actual effective equivalences. This does NOT prove the business rule is
    correct: the original quote, scope, condition, kind, formula and meaning
    remain available for an independent substantive review.
    """
    quote=clause.get('quote');raw=source.get('active_text',source.get('text',''));fields=('phase','level','operation')
    if not isinstance(quote,str) or not normalized(quote) or normalized(quote) not in normalized(raw) or clause.get('kind') not in KINDS or clause.get('kind')=='output':return None
    actual=tuple(clause.get(k) for k in fields)
    if actual[0] not in PHASES or actual[1] not in LEVELS or actual[2] not in OPERATIONS:return None
    def replay(level,operation):
        probe={'quote':quote,'meaning':clause.get('meaning') or quote,'kind':clause['kind'],'level':level,'operation':operation}
        if clause.get('formula'):probe['formula']=clause['formula']
        try:route_clause(probe,source,clause.get('formula'))
        except ProgramError:return None
        if probe.get('kind')!=clause['kind']:return None
        return tuple(probe.get(k) for k in fields)
    if replay(actual[1],actual[2])!=actual:return None
    trials=[]
    choices={'source':('population','binding','validation'),'primary':('calculation','parameter','adjustment','funding','validation'),
             'person':('assignment','binding','parameter','calculation','adjustment','funding','validation'),'report':('report',)}
    for level,operations in choices.items():
        for operation in operations:
            if (level,operation)==actual[1:]:continue
            if replay(level,operation)==actual:trials.append({'level':level,'operation':operation})
    if not trials:return None
    note='程序已用当前原件同一真实条款及同一kind/formula实际重放责任规范化；所列替代内部枚举全部得到同一本期生效路由，改这些词不改变执行合同。只读的是实际程序路由，不是财务正确性的判断。独立审核原文的真实主对象、辅助数据、适用范围、条件、例外、金额及应执行责任；若确有实质责任错误，要指出具体原文和实际不同义务或实际可修订内容，不能把一个已证明会规范回原值的枚举补丁当修复。'
    if actual[0]=='roster' and {'level':'source','operation':'population'} in trials and re.search(r'名单|名册|名單|名冊',quote):note+='筛选条件只作用原文真实名单，不等于筛选销售主集合；后续名单范围及项目关联仍须核验。'
    return {'route_kind':'actual_normalized_route_equivalence','quote':quote,'file':source.get('file'),'where':source.get('where'),
        **dict(zip(fields,actual)),'actual_source_kind':clause['kind'],'equivalent_actual_input_routes':trials,
        'explanation':note}


def verified_rule_route_review_fields(units,candidate,*,source_effects=None,report_requirements=None):
    """Protect every current, independently reproducible route label.

    These are internal execution responsibilities, not approved financial
    values. A reviewer still sees the original clause and any real editable
    substantive interpretation. A canonical source excerpt ('meaning')
    independently regenerated from that exact clause is not a second
    executable source or an editable paraphrase. The later engine has to
    execute and independently review the obligation. Ambiguous proof stays
    editable.
    """
    from bonus_agent.recovery import fingerprint
    routes={}
    canonical_effects={}
    for uid,effects in (source_effects or {}).items():
        if uid not in units:continue
        u=units[uid]
        for effect in effects:
            if effect.get('effect')=='role_table_unit_descriptor':continue  # two explicitly compatible review labels
            if any(k not in effect for k in ('quote','phase','level','operation')):continue
            canonical_effects.setdefault(uid,[]).append({'route_kind':'canonical_source_effect','quote':effect['quote'],'file':u.get('file'),'where':u.get('where'),
                'phase':effect['phase'],'level':effect['level'],'operation':effect['operation'],'actual_source_effect':deepcopy(effect)})
    packets=(verified_derived_classification_routes(units),verified_recipient_destination_routes(units),
             verified_recipient_composition_routes(units,candidate),verified_closed_debt_membership_routes(units),
             verified_primary_funding_action_routes(units,candidate),canonical_effects)
    for packet in packets:
        for uid,items in packet.items():
            for item in items:
                if item not in routes.setdefault(uid,[]):routes[uid].append(item)
    result=[];fields=('phase','level','operation')
    report_requirements=verified_report_field_requirements(units) if report_requirements is None else report_requirements
    for uid,source in units.items():
        proofs=routes.get(uid,[])
        selected=candidate.get('units',{}).get(uid,{})
        clauses=selected.get('clauses',[])
        from bonus_agent.adaptive_questions import proven_readonly_report_answer
        if report_answer:=proven_readonly_report_answer(source):
            raw=source['text'];actual={'quote':raw,'meaning':raw,'kind':'output','level':'report','operation':'report','phase':'export'}
            if selected.get('disposition')=='operative' and clauses==[actual] and selected.get('reason','').startswith('本批真实答复明确仅限原始报表展示；'):
                for k in ('disposition','reason','clauses'):
                    result.append({'path':['units',uid,k],'value':deepcopy(selected[k]),'source':deepcopy(report_answer)})
                continue
        if (report:=report_requirements.get(uid)) and not source.get('authority') and not source.get('superseded_entirely'):
            raw=source.get('active_text',source['text'])
            actual={'quote':raw,'meaning':raw,'kind':'output','level':'report','operation':'report','phase':'export'}
            # Only lock the whole obligation where the current normalizer
            # demonstrably generated this exact source-only output contract.
            # A real model-selected formula or mixed rule remains editable.
            if (report.get('source_unit')==uid and report.get('file')==source.get('file') and report.get('where')==source.get('where')
                    and report.get('actual_source_digest')==fingerprint(raw) and report.get('actual_quote')==raw
                    and selected.get('disposition')=='output' and clauses==[actual]
                    and selected.get('reason','').startswith('实际原件的连续报表字段/公式说明，所属输出段落：')):
                for k in ('disposition','reason','clauses'):
                    result.append({'path':['units',uid,k],'value':deepcopy(selected[k]),'source':deepcopy(report)})
                continue
        for i,clause in enumerate(clauses):
            quote=clause.get('quote','')
            if not isinstance(quote,str):continue
            if clause.get('kind')=='output':
                # Only a complete named-output declaration proves these
                # labels; general reporting prose is still editable.
                named=explicit_named_report_output(quote,source)
                if not named or clause.get('formula'):continue
                exact=[named]
            else:exact=[p for p in proofs if normalized(p['quote']).rstrip('。.;；')==normalized(quote).rstrip('。.;；')]
            if clause.get('formula'):exact=[p for p in exact if p.get('route_kind')=='canonical_source_effect' and normalized(p.get('actual_source_effect',{}).get('formula') or '')==normalized(clause['formula'])]
            if not exact:
                # All the program's actual normalization rules share this
                # fallback. No hard-coded list of current failed rule IDs or
                # individual source sentences is needed for label disputes.
                if equivalence:=actual_normalized_rule_route(source,clause):exact=[equivalence]
            if not exact or len({tuple(p[k] for k in fields) for p in exact})!=1:continue
            if any(clause.get(k)!=exact[0][k] for k in fields):continue
            proof=exact[0]
            for k in fields:
                result.append({'path':['units',uid,'clauses',i,k],'value':proof[k],
                    'source':{'kind':'actual_proved_rule_route','source_unit':uid,'actual_clause_index':i,**proof}})
            # Unlike ordinary model-declared kind labels, a complete actual
            # canonical source effect owns its own kind as well. Preserve
            # it only when both that physical effect and the actual draft
            # agree exactly; the formula/quote/actual business meaning are
            # still independently reviewable.
            typed=[p for p in exact if (p.get('route_kind')=='canonical_source_effect' and p.get('actual_source_effect',{}).get('kind')==clause.get('kind'))
                   or (p.get('route_kind')=='explicit_named_report_output' and clause.get('kind')=='output')]
            if len(typed)==1:
                result.append({'path':['units',uid,'clauses',i,'kind'],'value':clause['kind'],
                    'source':{'kind':'actual_proved_rule_route','source_unit':uid,'actual_clause_index':i,**typed[0]}})
                # Canonical source effects always reconstruct meaning from
                # the exact original quote. A patch that only paraphrases
                # this program-owned display text is normalized away and
                # cannot change a formula, binding, table or rate. Keep it
                # in the complete contract as a witnessed literal excerpt,
                # not as a false editable target for independent review.
                actual=typed[0]
                if actual.get('route_kind')=='canonical_source_effect' and isinstance(clause.get('meaning'),str) and normalized(clause['meaning']).rstrip('。.;；')==normalized(quote).rstrip('。.;；'):
                    native=source.get('native_interval_row_contract')
                    physical=({'actual_table':native['table'],'physical_row':native['physical_row'],
                               'actual_layouts':deepcopy(native['layouts']),'actual_header':deepcopy(source.get('table_header')),
                               'actual_table_title':source.get('title','')}
                              if isinstance(native,dict) and native.get('source_digest')==fingerprint(source['text']) else {})
                    result.append({'path':['units',uid,'clauses',i,'meaning'],'value':clause['meaning'],
                        'source':{'kind':'actual_proved_rule_route','source_unit':uid,'actual_clause_index':i,**actual,
                                  'meaning_is_canonical_literal_excerpt':True,'actual_physical_source':physical,
                                  'meaning_does_not_replace_actual_binding':True}})
    return result


def verified_recipient_route_overwrites(units,routes,before,requested,effective):
    """Find actual reviewer changes that the executable route cancelled.

    Compare exact source identities, not full JSON fingerprints or changing
    explanatory prose.  Return the real requested and effective values to
    an independent reviewer; a cancelled patch is never a PASS receipt.
    """
    def clause_at(candidate,uid,quote):
        if not isinstance(candidate,dict):return None
        selected=candidate.get('units',{}).get(uid,{})
        matches=[]
        for clause in selected.get('clauses',[]):
            actual=clause.get('quote')
            if not actual and (line:=clause.get('source_line')) is not None:
                lines=source_lines(units[uid]);ids=line if isinstance(line,list) else [line]
                if all(str(i) in lines for i in ids):actual='\n'.join(lines[str(i)] for i in ids)
            if actual and normalized(actual).rstrip('。.;；')==normalized(quote).rstrip('。.;；'):matches.append(clause)
        return matches[0] if len(matches)==1 else None
    result=[];fields=('phase','level','operation')
    for uid,proofs in routes.items():
        for proof in proofs:
            old=clause_at(before,uid,proof['quote']);patch=clause_at(requested,uid,proof['quote']);new=clause_at(effective,uid,proof['quote'])
            if old is None or patch is None or new is None:continue
            actual={k:proof[k] for k in fields}
            if any(old.get(k)!=v or new.get(k)!=v for k,v in actual.items()):continue
            asked={k:patch[k] for k in fields if k in patch}
            if not any(asked.get(k,v)!=v for k,v in actual.items()):continue
            result.append({'unit':uid,'quote':proof['quote'],'file':proof['file'],'where':proof['where'],
                'requested':asked,'effective':actual,'proof':proof})
    return result


def verified_recipient_route_conflict_error(task,conflicts,plan):
    first=conflicts[0]
    kinds={x.get('proof',{}).get('route_kind') for x in conflicts}
    if 'derived_classification_producer' in kinds:message='独立审核仍要求改变实际原文纯分类生产职责的内部标签；程序已保留真实类别计算，须核实实际原文与适用范围，而非重复覆盖标签。'
    elif kinds.intersection({'closed_debt_membership_predicate','primary_funding_action'}):message='独立审核仍混淆前置状态指标与实际资金动作的已证明责任路由；两者不能互相替代，不能继续重复同一内部标签修订。'
    else:message='独立审核仍要求改变已证明的角色份额归属路由；该修改会被实际程序规则覆盖，不能继续重复修订。'
    return ProgramError(message,owner='scope_mapping',kind='contract',
        location=f'{first.get("file")} / {first.get("where")}',rules=list(dict.fromkeys(x['unit'] for x in conflicts)),
        details={'failure_code':'verified_rule_route_conflict','task':task,'verified_route_reconciliation':conflicts,
            'local_attempts_exhausted':True,'blocked_without_request':True,'repair_plan':plan})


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
    if any(source.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely','report_field_list','report_declaration')):return []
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
    domain=r'提成|佣金|奖金|奖励|核算|计算|分配|份额|比例|费率|系数|销售额|基数|金额|订单|项目|交易|姓名|员工|人员|匹配|关联|期间|周期|月份|计奖|计佣|扣款|扣减|冻结|暂扣|舍入|排除|剔除|commission|bonus|award|allocation|payout|eligible|revenue|amount|employee|rounding|deduction|order|transaction|join|period'
    return {uid:u for uid,u in units.items() if not any(u.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely','report_field_list','report_declaration'))
            and not u.get('table') and re.search(domain,str(u.get('active_text',u['text'])),re.I)}


def independently_split_policy_spans(source,selected,independent):
    """Identify a compiled clause that conflates already audited duties.

    Text coverage alone cannot prove responsibility coverage: a quotation of
    a complete paragraph can hide two separately executable obligations under
    one label. Only use the *actual independent source reading* to recover its
    granularity. The spans must be unique, disjoint, explicitly separated in
    the original, collectively cover the compiled clause, and not overlap
    other compiled clauses. Uncertain segmentation or literal arithmetic
    continues through normal independent review instead of being guessed.
    """
    if any(source.get(k) for k in ('authority','table','superseded_entirely')):return []
    if not isinstance(selected,dict) or not isinstance(independent,dict):return []
    compiled=selected.get('clauses');audited=independent.get('clauses')
    if not isinstance(compiled,list) or not isinstance(audited,list) or len(audited)<2:return []
    raw=normalized(source.get('active_text',source['text']))
    def span(clause):
        if not isinstance(clause,dict) or not isinstance(clause.get('quote'),str):return None
        q=normalized(clause['quote']);start=raw.find(q) if q else -1
        return (start,start+len(q)) if start>=0 and raw.find(q,start+1)<0 else None
    def intersects(a,b):return a[0]<b[1] and b[0]<a[1]
    def arithmetic(c):return c.get('formula') or c.get('kind')=='formula' or explicit_formulas(c['quote']) or literal_branch_pair(c['quote'])
    actual_audit=[]
    for i,c in enumerate(audited):
        if (loc:=span(c)) is None:return []
        if any(intersects(loc,other) for _,other in actual_audit):return []
        actual_audit.append((i,loc))
    actual_compiled=[span(c) for c in compiled];groups=[]
    for i,(c,loc) in enumerate(zip(compiled,actual_compiled)):
        if loc is None or arithmetic(c):continue
        parts=sorted(((j,p) for j,p in actual_audit if loc[0]<=p[0] and p[1]<=loc[1]),key=lambda v:v[1])
        if len(parts)<2 or any(arithmetic(audited[j]) for j,_ in parts):continue
        # An independently represented actual obligation elsewhere in the
        # compiled unit must not become a duplicate merely to split this one.
        if any(other is None or any(intersects(other,p) for _,p in parts) for k,other in enumerate(actual_compiled) if k!=i):continue
        # Every meaningful character of the replaced quote must remain under
        # the independent spans. In particular, no additional condition,
        # quantity, exception, or genuine compiler-selected source can drop.
        if source_spans_missing(source,[audited[j] for j,_ in parts],[c['quote']]):continue
        leading=raw[loc[0]:parts[0][1][0]];trailing=raw[parts[-1][1][1]:loc[1]]
        between=[raw[a[1]:b[0]] for (_,a),(_,b) in zip(parts,parts[1:])]
        # source_spans_missing deliberately ignores punctuation for citation
        # coverage. A rewrite must be stronger: signs, percentage units,
        # inequalities, operators, and other semantic punctuation cannot
        # disappear. Only explicit prose separators and a real list bullet
        # are dispensable. The full original remains in the source record.
        if leading in ('-','*') and re.match(r'^\s*[-*]\s+',c['quote']):leading=''
        if any(not re.fullmatch(r'[。;；.!?！？]*',gap) for gap in [leading,*between,trailing]):continue
        # The source's own sentence/semicolon boundary must support the
        # separation. Do not sever a single condition/action at a comma, a
        # range delimiter, or an arbitrary internal phrase boundary.
        # The separator may itself be part of either verbatim citation.
        if any(not re.search(r'[。;；.!?！？]',raw[a[1]-1:b[0]+1]) for (_,a),(_,b) in zip(parts,parts[1:])):continue
        # A dependent alternative is not a second unconditional action.
        # Leave such condition/else groups for the ordinary semantic review.
        if any(re.match(r'^(?:否则|反之|不然|否则的话|or\s+else\b|otherwise\b|else\b)',audited[j]['quote'].strip(),re.I) for j,_ in parts[1:]):continue
        groups.append({'compiled_clause_index':i,'actual_compiled_quote':c['quote'],
                       'independent_clause_indices':[j for j,_ in parts],
                       'actual_independent_clauses':[deepcopy(audited[j]) for j,_ in parts]})
    return groups


def validate_independent_obligations(units,proposal,independent):
    """Retain both verbatim coverage and independently established duties."""
    actual=proposal.get('units',{});missing={};merged={}
    for uid,proof in independent.get('units',{}).items():
        if uid not in units or proof.get('disposition')=='context':continue
        required=[c['quote'] for c in proof.get('clauses',[]) if c.get('quote')]
        gaps=source_spans_missing(units[uid],actual.get(uid,{}).get('clauses',[]),required)
        if gaps:missing[uid]=gaps
        elif groups:=independently_split_policy_spans(units[uid],actual.get(uid),proof):merged[uid]=groups
    if missing:
        uid=next(iter(missing));u=units[uid]
        raise ProgramError('独立按原文识别出的实际核算义务没有进入当前规则合同；不能以背景分类或仅引用相邻句子跳过',
            owner='scope_mapping',kind='coverage',location=f'{u["file"]} / {u["where"]}',rules=list(missing),
            details={'failure_code':'semantic_rule_omission','missing_independent_obligations':missing,'actual_source':u.get('active_text',u['text'])})
    if merged:
        uid=next(iter(merged));u=units[uid]
        raise ProgramError('实际原文已被独立审核为多项不同义务，但当前候选把它们合并在同一个责任条款。原文文字都在，不代表每项义务都已登记；须保留实际独立条款，再按各自责任节点核验。',
            owner='scope_mapping',kind='coverage',location=f'{u["file"]} / {u["where"]}',rules=list(merged),
            details={'failure_code':'independent_obligation_grain','merged_independent_obligations':merged,'actual_source':u.get('active_text',u['text'])})


def reconcile_independent_source_candidate(units,proposal,independent,preflight):
    """Repair only invalid/missing source units from real independent audit.

    The independent audit has already passed the same actual-source schema.
    Reuse it instead of repeatedly asking the compiler to rediscover those
    quotes. No additional real quote selected by the compiling model may be
    lost. Conflicting/overlapping extra obligations still require normal
    review; this recovery is deliberately conservative.
    """
    if not isinstance(proposal,dict) or not isinstance(proposal.get('units'),dict) or set(proposal['units'])-set(units):return None
    repaired=deepcopy(proposal);changes=[]
    from bonus_agent.recovery import fingerprint
    for uid,authoritative in independent.get('units',{}).items():
        if uid not in units:continue
        one={uid:units[uid]};prior=repaired['units'].get(uid)
        try:
            if not isinstance(prior,dict):raise ValueError('missing actual unit')
            trial={'units':{uid:deepcopy(prior)}};preflight(one,trial)
            validate_independent_obligations(one,trial,{'units':{uid:authoritative}})
            continue
        except (ProgramError,ValueError,TypeError,KeyError,IndexError) as error:
            # A fully cited paragraph may still merge several independently
            # audited obligations. Repair only the conflated clause in this
            # exact locally validated unit, keeping every unrelated clause
            # and the original compiler's remaining decisions intact.
            if isinstance(error,ProgramError) and error.details.get('failure_code')=='independent_obligation_grain':
                audit_trial={'units':{uid:deepcopy(authoritative)}}
                try:
                    preflight(one,audit_trial)
                    selected=deepcopy(trial['units'][uid]);authoritative_unit=audit_trial['units'][uid]
                    groups=independently_split_policy_spans(units[uid],selected,authoritative_unit)
                    if not groups:return None
                    for group in reversed(groups):
                        i=group['compiled_clause_index'];selected['clauses'][i:i+1]=group['actual_independent_clauses']
                    candidate={'units':{uid:selected}}
                    preflight(one,candidate)
                    validate_independent_obligations(one,candidate,audit_trial)
                except (ProgramError,ValueError,TypeError,KeyError,IndexError):return None
                selected=candidate['units'][uid];repaired['units'][uid]=selected
                changes.append({'unit':uid,'rejected_candidate':fingerprint(prior),'actual_independent_audit':fingerprint(authoritative),
                    'repaired_unit':fingerprint(selected),'repair_kind':'independent_obligation_grain','actual_compound_repair':groups})
                continue
        audit={'units':{uid:deepcopy(authoritative)}}
        try:preflight(one,audit)
        except (ProgramError,ValueError,TypeError,KeyError,IndexError):return None
        selected=audit['units'][uid];old_quotes=[];old_clauses=[]
        for c in (prior or {}).get('clauses',[]) if isinstance(prior,dict) else []:
            if not isinstance(c,dict):continue
            c=deepcopy(c)
            try:_source_quote(uid,units[uid],c)
            except ProgramError:continue  # a fabricated quotation is never a real obligation
            old_quotes.append(c['quote']);old_clauses.append(c)
        missing=source_spans_missing(units[uid],selected.get('clauses',[]),old_quotes)
        if missing:
            # Keep any entirely separate actual clause that the source-first
            # auditor didn't extract; never merge overlapping interpretations.
            raw=normalized(units[uid].get('active_text',units[uid]['text']))
            def positions(quote):
                q=normalized(quote);at=raw.find(q);return (at,at+len(q)) if at>=0 else None
            spans=[positions(c['quote']) for c in selected.get('clauses',[]) if c.get('quote')]
            extras=[]
            for c in old_clauses:
                if not source_spans_missing(units[uid],selected.get('clauses',[]),[c['quote']]):continue
                loc=positions(c['quote'])
                if loc and not any(s and loc[0]<s[1] and s[0]<loc[1] for s in spans):extras.append(c);spans.append(loc)
            if extras:
                selected['clauses'].extend(extras);selected['disposition']='operative'
            if source_spans_missing(units[uid],selected.get('clauses',[]),old_quotes):return None
        repaired['units'][uid]=selected
        changes.append({'unit':uid,'rejected_candidate':fingerprint(prior),'actual_independent_audit':fingerprint(authoritative),'repaired_unit':fingerprint(selected)})
    if not changes:return None
    try:
        preflight(units,repaired);validate_independent_obligations(units,repaired,independent)
    except (ProgramError,ValueError,TypeError,KeyError,IndexError):return None
    return repaired,changes


def _validate_unit(uid,source,selected):
    contract(selected,required=('disposition','reason','clauses'),label=f'{uid} 规则覆盖',owner='scope_mapping')
    disposition=selected['disposition'];clauses=selected['clauses']
    if disposition not in ('operative','context','output') or not isinstance(selected['reason'],str) or not selected['reason'].strip() or not isinstance(clauses,list):
        raise ProgramError(f'{uid} 缺来源性质说明',owner='scope_mapping',kind='coverage')
    if (not any(source.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_field_list','report_declaration','illustrative_example'))
            and (listing:=acquisition_list(source.get('active_text',source['text'])))):
        # Check every offered quotation before canonicalizing a source list.
        # A cropped quote must not let a proposed arithmetic substring escape
        # the physical row's type, or silently drop other listed sources.
        for c in clauses:
            if not isinstance(c,dict):
                raise ProgramError(f'{uid} 取数条款格式错误',owner='scope_mapping',kind='contract')
            _source_quote(uid,source,c)
        c=input_clause(source,listing)
        selected.update(disposition='operative',reason=c['meaning'],clauses=[c])
        disposition='operative';clauses=selected['clauses']
    if handoff:=source.get('direct_handoff_quote'):
        # This exact original sentence proves that a primary person receives
        # their own amount. Keep the separate actual identity handoff even if
        # a candidate classifies the surrounding paragraph as output.
        if not any(normalized(c.get('quote',''))==normalized(handoff) and c.get('operation')=='assignment' for c in clauses if isinstance(c,dict)):
            clauses.append({'quote':handoff,'meaning':'实际个人最终应得直接归属本人，不另行跨员工分配','level':'person','operation':'assignment','kind':'policy'})
        if disposition!='operative':selected['disposition']=disposition='operative'
    if source.get('structural_header') and not source.get('authority'):
        selected['disposition']='context';selected['reason']='原件文档标题；保留实际来源，不作为单独运算义务' if source.get('document_title') else '原生表结构标题；保留实际列名和单元格，不作为单独运算义务';selected['clauses']=[]
        disposition='context';clauses=[]
    if source.get('administrative_preamble') and not source.get('authority'):
        selected['disposition']='context';selected['reason']=administrative_context_reason(source);selected['clauses']=[]
        disposition='context';clauses=[]
    if source.get('report_field_list') and not source.get('authority') and not source.get('superseded_entirely'):
        actual=source.get('active_text',source['text'])
        selected.update(disposition='output',reason='实际原件的连续报表字段/公式说明，所属输出段落：'+source['report_field_list']['where'],
            clauses=[{'quote':actual,'meaning':actual,'kind':'output','level':'report','operation':'report'}])
    if source.get('report_declaration') and not source.get('authority') and not source.get('superseded_entirely'):
        actual=source['report_declaration']
        selected.update(disposition='output',reason='原文明确声明金额基本币种和税务展示口径；保留原文，不推断原始数据缩放、汇率或额外税费计算',
            clauses=[{'quote':actual,'meaning':actual,'kind':'output','level':'report','operation':'report'}])
    from bonus_agent.adaptive_questions import proven_readonly_report_answer
    if proof:=proven_readonly_report_answer(source):
        actual=source['text']
        selected.update(disposition='operative',reason='本批真实答复明确仅限原始报表展示；原件字段和只读范围已定位，下游独立核对实际来源单元格。',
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
        contract(c,required=('meaning','kind'),optional=('quote','source_line','phase','formula','level','operation','effect'),label=f'{uid} 条款',owner='scope_mapping')
        if c['kind'] not in KINDS:raise ProgramError(f'{uid} 条款kind={c["kind"]!r} 无效，只能 {sorted(KINDS)}；制度参数的kind为table或实际policy，parameter只属于operation',owner='scope_mapping',kind='contract',details={'received_kind':c['kind'],'allowed_kind':sorted(KINDS)})
        if not c['meaning']:raise ProgramError(f'{uid} 条款缺少实际业务含义',owner='scope_mapping',kind='coverage')
        _source_quote(uid,source,c)
        formulas=explicit_formulas(c['quote']);pair=literal_branch_pair(c['quote']);formula=formulas[0] if len(formulas)==1 else None
        if len(formulas)>1 and not pair:raise ProgramError(f'{uid} 一个条款含多个不同算式，请按各公式分别登记完整原文及目标',owner='scope_mapping',kind='coverage')
        if pair and not formula:formula=formulas[0] if formulas else pair['expressions'][0]
        if not formula and c.get('formula'):
            proposed=normalized(c['formula'])
            quote_normal=normalized(c['quote'])
            declaration=any(proposed in s and _non_arithmetic_declaration(s) for s in [quote_normal,*re.split(r'[。；;，,]',quote_normal)])
            actual_normal=normalized(source.get('active_text',source['text']))
            id_tail=any(_ledger_identifier_tail(s) and proposed in s.split('|')[-1]
                        for s in [actual_normal,*re.split(r'[。；;，,]',actual_normal)])
            if (proposed in quote_normal and _has_arithmetic(proposed) and not declaration and not id_tail
                    and not literal_fragment(proposed,actual_normal)):
                extracted=explicit_formulas(proposed);formula=extracted[0] if extracted else proposed.lstrip('=')
        if formula:
            # Literal original expression is parsed by the program, never invented by the model.
            c['kind']='formula';c['formula']=formula;found_formulas.extend(formulas if pair and formulas else [formula])
        else:
            c.pop('formula',None)
            if c['kind']=='formula':c['kind']='policy'
        phase=route_clause(c,source,formula)
        from bonus_agent.adaptive_questions import execution_authority_owner,proven_reference_coefficient_answer
        authority_owner=execution_authority_owner(source)
        if authority_owner in PHASES and phase!=authority_owner:
            raise ProgramError(f'{uid} 真实财务修订的责任节点不能被模型变更',owner='scope_mapping',kind='coverage')
        if disposition=='output' and phase!='export':raise ProgramError(f'{uid} 输出材料不应当成为计算参数',owner='scope_mapping',kind='coverage')
        rid=f'{uid}:{i}'
        obligations[rid]={**c,'id':rid,'unit':uid,'source':{'file':source['file'],'where':source['where']},'formula':formula}
        if answer_consumer:=proven_reference_coefficient_answer(source):
            obligations[rid]['actual_answer_consumer']=answer_consumer
        if not formula and source.get('primary_grain')=='direct_recipient_primary' and explicit_parameter_authority(c['quote']):
            obligations[rid]['parameter_provenance']=True
        bound=[(j,a) for j,a in enumerate(assertions) if a['source'] in normalized(c['quote'])]
        if bound:
            if phase not in PHASES[:2]:raise ProgramError(f'{uid} 原文物理绑定不能放到计算或报告层，请登记实际表头、数据范围及单位',owner='scope_mapping',kind='coverage')
            covered_assertions.update(j for j,a in bound)
            obligations[rid]['binding_assertions']=[a for _,a in bound]
    missed=[a['source'] for j,a in enumerate(assertions) if j not in covered_assertions]
    if missed:raise ProgramError(f'{uid} 明确物理绑定尚未作为实际规则覆盖：{missed}；不能仅标为材料背景或遗漏部分要求',owner='scope_mapping',kind='coverage')
    # An original equation cannot be avoided by quoting a neighboring sentence.
    raw=source.get('active_text',source['text'])
    actual_formulas=explicit_formulas(raw)
    # Only the original first row of a verified percentage matrix can
    # own category aliases. The same slash in an ordinary row is division.
    if (actual_formulas and source.get('structural_header') and source.get('table')
            and source.get('row')==1 and not source.get('authority')):
        header=[normalized(c) for c in source.get('table_header') or []]
        if named_category_labels(header) and normalized(raw)=='|'.join(header):
            actual_formulas=[]
    if disposition=='context' and actual_formulas and not source.get('superseded_entirely') and not re.search(r'示例|例如|举例|仅供|废止|原口径|旧规则',source.get('active_text',source['text'])):
        raise ProgramError(f'{uid} 原件有明确算式 {actual_formulas}，不能仅标记为上下文',owner='scope_mapping',kind='coverage',
                           details={'unresolved_source_formulas':actual_formulas})
    if disposition in ('operative','output'):
        missing=set(actual_formulas)-set(found_formulas)
        if missing:raise ProgramError(f'{uid} 未覆盖原件完整算式 {sorted(missing)!r}',owner='scope_mapping',kind='coverage',
                                      details={'unresolved_source_formulas':sorted(missing)})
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
        if k in ('ref','param','key','field','period'):return (k,v)
        if k in ('tier','query'):
            # A typed actual row expression can contain a table lookup or a
            # nested bounded query. Match its complete structure, not a
            # rounded output or a guessed scalar equivalence.
            from bonus_agent.recovery import fingerprint
            return (k,fingerprint(v))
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


def literal_arithmetic_text(formula):
    """Remove only a trailing document citation, keeping the complete source quote."""
    return re.sub(r'(?<![+*/\-,(])\([^()]{0,30}(?:规则|说明|制度|表格|原文)[^()]{0,20}第\d+(?:行|页|条|列)\)$',
                  '', normalized(formula))


def compound_formula_dependencies(obligations):
    """Return the explicitly defined compound symbols used by each consumer."""
    definitions = defaultdict(list)
    for rid, rule in obligations.items():
        if rule.get('formula'):
            for name in re.findall(r'「([^」]+)」\s*[=＝]', rule['quote']):
                symbol = normalized(name)
                if re.search(r'[+*/-]', symbol):
                    definitions[symbol].append(rid)
    if not definitions:
        return {}
    consumers = {}
    for rid, rule in obligations.items():
        if not rule.get('formula'):
            continue
        literal = normalized(rule['formula'])
        dependencies = {name: ids[0] for name, ids in definitions.items()
                        if len(ids) == 1 and rid != ids[0] and name in literal}
        if dependencies:
            consumers[rid] = dependencies
    return consumers


def parse_literal_formula(formula,symbols,*,require_all=True,used_symbols=None):
    """Compile every source symbol in a literal arithmetic/ROUND expression.

    Symbols must bind to real named metrics/parameters, not invented constants
    or arbitrary replacement expressions. This deliberately rejects a fifth
    factor unless the new indicator is actually in the program.
    """
    if not isinstance(symbols,dict):raise ProgramError('公式符号绑定需要对象',kind='coverage')
    mapped={normalized(k):v for k,v in symbols.items()}
    if len(mapped)!=len(symbols) or any(not k for k in mapped):raise ProgramError('公式符号重复/为空',kind='coverage')
    # A model may incorrectly list "0" or "2" in symbols and point it at a
    # parameter. A source number is not a variable. Preserve compatibility
    # with old correctly valued parameter leaves, but the exact formula
    # lexer (and subsequent tree/value comparison) always owns the literal.
    numeric_aliases={k for k in mapped if re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:%|万元|亿元|万|亿|元)?',k)}
    signature_map={}
    for k,v in mapped.items():
        if not isinstance(v,dict) or len(v)!=1 or next(iter(v)) not in ('ref','param','key') or not isinstance(next(iter(v.values())),str):
            raise ProgramError(f'公式原文符号 {k!r} 必须指向真实具名指标/参数',kind='coverage')
        if k not in numeric_aliases:signature_map[k]=_signature(v)
    text=literal_arithmetic_text(formula)
    tokens=[];i=0;used={k for k in numeric_aliases if re.search(r'(?<![\d.])'+re.escape(k)+r'(?![\d.%％万亿元])',text)}
    keys=sorted(set(mapped)-numeric_aliases,key=len,reverse=True)
    while i<len(text):
        # Function tokens are lexical units. A genuine variable such as R
        # must not consume the first letter of the actual ROUND(...) call.
        fn=re.match(r'(ROUND|MIN|MAX|ABS|IF)\(',text[i:],re.I)
        if fn:tokens.append(('fn',fn[1].lower()));i+=len(fn[1]);continue
        symbol=next((k for k in keys if text.startswith(k,i)),None)
        if symbol is not None:tokens.append(('value',mapped[symbol]));used.add(symbol);i+=len(symbol);continue
        num=re.match(r'(?:\d+(?:\.\d+)?|\.\d+)(?:%|万元|亿元|万|亿|元)?',text[i:])
        if num:tokens.append(('value',{'num':str(to_decimal(num[0].removesuffix('元')))}));i+=len(num[0]);continue
        op=next((x for x in ('>=','<=','==','!=','<>','+','-','*','/','>','<','=','(',')',',') if text.startswith(x,i)),None)
        if op is None:raise ProgramError(f'原文公式仍有未绑定符号：{text[i:i+60]!r}',kind='coverage')
        tokens.append((op,op));i+=len(op)
    if require_all and set(mapped)-used:raise ProgramError(f'公式绑定了原件中不存在的符号 {sorted(set(mapped)-used)}',kind='coverage')
    active_signatures=[signature_map[k] for k in used if k in signature_map]
    if len(set(active_signatures))!=len(active_signatures):raise ProgramError('原文同一算式的不同符号被合并成同一指标，需分别绑定',kind='coverage')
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


def explicit_zero_denominator_definition(clause):
    """Recognize only an original, explicit zero-denominator-to-zero rule."""
    literal=normalized(clause.get('formula') or '')
    symbol=r'(?:[A-Za-z][A-Za-z0-9_]*|[\u3400-\u9fff]{1,40})'
    division=re.fullmatch(r'(?P<num>'+symbol+r')/(?P<den>'+symbol+r')',literal)
    if not division:return None
    raw=normalized(clause.get('quote',''))
    zero=re.search(r'(?<![A-Za-z0-9_])'+re.escape(division['den'])+r'(?:=|为|等于)0时(?P<target>'+symbol+r')(?:=|取|为)0(?:[。;,]|$)',raw)
    if not zero or not re.search(re.escape(zero['target'])+r'='+re.escape(literal)+r'(?:[。;,]|$)',raw):return None
    return division['den']


def annotate_named_formula_dependencies(obligations):
    """A separately defined symbolic intermediate is a real output, not a
    subexpression of a later capped/rounded amount.

    Only literal equality definitions in actual quotes qualify. Repeated
    extraction of the very same source definition can share one target;
    different definitions of a symbol are not silently unified.
    """
    definitions={}
    for rid,r in obligations.items():
        literal=normalized(r.get('formula') or '')
        if not literal:continue
        quote=normalized(r['quote']);match=re.search(r'(?<![A-Za-z0-9_])([A-Z][A-Za-z0-9_]{0,15})='+re.escape(literal)+r'(?=[。;,|]|$)',quote)
        if match:definitions.setdefault(match[1],[]).append(rid)
    for symbol,rids in definitions.items():
        source_shapes={re.sub(r'^\|?\d+\|','',normalized(obligations[rid]['quote'])).rstrip('|') for rid in rids}
        if len(rids)>1 and len(source_shapes)!=1:continue
        consumers=[rid for rid,r in obligations.items() if rid not in rids and r.get('formula') and re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbol)+r'(?![A-Za-z0-9_])',normalized(r['formula']))]
        if not consumers:continue
        for rid in consumers:
            obligations[rid].setdefault('defined_formula_symbols',{})[symbol]=rids[0]
        same_units={obligations[rid].get('unit') for rid in rids}
        condition=any(r.get('unit') in same_units and re.search(r'(?:时|否则|情况下)[,，:]?[^。;,|]{0,30}'+re.escape(symbol)+r'(?:=|取|为)',normalized(r['quote'])) for r in obligations.values())
        for rid in rids:obligations[rid]['named_intermediate']={'symbol':symbol,'definitions':rids,'consumers':consumers,'source_condition':bool(condition)}


def explicit_eligibility_zero_definition(clause):
    """The literal formula applies to eligible objects; the source explicitly
    requires zero for ineligible objects. Do not rely on upstream coincidence.
    """
    literal=normalized(clause.get('formula') or '');quote=normalized(clause.get('quote',''))
    if not literal:return False
    qualified=re.search(r'有(?:计奖|发放|计发)?资格(?:者|人员|时)[^。;|]{0,35}='+re.escape(literal),quote)
    if not qualified:return False
    return bool(re.search(r'无(?:计奖|发放|计发)?资格(?:者|人员|时)[^。;|]{0,35}(?:=|直接为|为|取)0(?:\.0+)?(?:[。;,|]|$)',quote[qualified.end():]))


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


def verify_paired_literal(definition,binding,actual,metrics,obligations,parameters,*,rule_id,physical_condition=None):
    """Prove actual complementary branches and a real condition consumer.

    Separate branch lexing is essential: a source's two names for the same
    amount in different branches do not imply two independent inputs. A
    reuse of an existing metric is valid only if its real expression tree
    equals the original branch; matching numeric samples is insufficient.
    """
    if not isinstance(actual,dict) or actual.get('op')!='if' or len(actual.get('args',[]))!=3:
        raise ProgramError('原文明确同一个金额的两个互补分支，必须绑定完整条件公式，不能只绑定其中一个分支')
    predicate,yes,no=actual['args'];symbols=binding['symbols'];used=set()
    branches=[parse_literal_formula(x,symbols,require_all=False,used_symbols=used) for x in definition['expressions']]
    unused={normalized(k):v for k,v in symbols.items() if normalized(k) not in used}
    if set(unused)-{normalized(x) for x in definition['conditions']}:
        raise ProgramError('条件公式含未出现在实际原文算式或两个明确条件中的符号')
    def condition_symbols(true_condition):
        # Models sometimes include the two original condition phrases in the
        # symbols map. They are not arithmetic factors; accept only an actual
        # boolean reference structurally identical to this IF's predicate or
        # its exact complement. A same-valued unrelated metric is not proof.
        def identity(tree,seen=()):
            positive=True
            while isinstance(tree,dict):
                if set(tree)=={'ref'} and tree['ref'] in metrics and metrics[tree['ref']].get('type')=='bool':
                    mid=tree['ref']
                    if mid in seen:return None
                    seen=(*seen,mid);tree=metrics[mid]['expr'];continue
                args=tree.get('args',[])
                if tree.get('op')=='not' and len(args)==1:positive=not positive;tree=args[0];continue
                op=tree.get('op')
                if op in ('eq','ne') and len(args)==2 and sum(isinstance(x,bool) for x in args)==1:
                    a,b=args;flag=b if isinstance(b,bool) else a
                    tree=a if isinstance(b,bool) else b
                    positive=positive==(flag if op=='eq' else not flag)
                    continue
                break
            return (_signature(tree),positive)
        expected=identity(predicate)
        for label,expr in unused.items():
            mid=expr.get('ref') if isinstance(expr,dict) and set(expr)=={'ref'} else None
            bound=identity(expr) if metrics.get(mid,{}).get('type')=='bool' else None
            wanted=(label==normalized(true_condition))
            if not expected or not bound or bound[0]!=expected[0] or (bound[1]==expected[1])!=wanted:
                raise ProgramError('原文条件符号只能绑定实际IF的同向布尔指标或其真实反向指标，不能绑定同名或同额的辅助字段')
        return deepcopy(unused)
    def equal_branch(tree,expected):
        seen=set()
        while True:
            if _same_literal_tree(tree,expected,parameters):return True
            mid=tree.get('ref') if isinstance(tree,dict) and set(tree)=={'ref'} else None
            if mid is None or mid in seen or mid not in metrics:return False
            seen.add(mid);tree=metrics[mid]['expr']
    from bonus_agent.adaptive_paired_category import category_pair_branches,membership_pair_branches
    membership=(physical_condition or {}).get('membership')
    category_source=(physical_condition or {}).get('category') if physical_condition and ('category' in physical_condition or 'membership' in physical_condition) else physical_condition
    category=membership_pair_branches(definition,actual,metrics,membership) or category_pair_branches(definition,actual,metrics,category_source)
    if category:
        i,yes,no,condition=category
        if not equal_branch(yes,branches[i]) or not equal_branch(no,branches[1-i]):
            raise ProgramError('实际状态的两个金额分支与对应原文算式不一致，不能互换或以同额代替',kind='coverage')
        if unused:condition['explicit_condition_symbols']=condition_symbols(condition['true_source_condition'])
        existing=binding.get('paired_condition')
        if existing is not None and existing!=condition:
            # Frozen legacy contracts used the same demonstrable Boolean
            # predicate before the independent physical membership evidence
            # existed. Preserve their original approval identity only when
            # the actual predicate and both branch meanings are unchanged.
            legacy=condition['mode']=='authoritative_complete_key_membership' and existing.get('mode') is None and all(existing.get(k)==condition.get(k) for k in ('metric','predicate','true_source_condition','false_source_condition','explicit_condition_symbols'))
            if not legacy:raise ProgramError('同一原文条件的已登记实际来源与当前完整状态覆盖不一致')
        else:binding['paired_condition']=condition
        binding['path']=[]
        return actual
    if membership:
        raise ProgramError('原件明确按实际清单冻结；当前条件既非已核验完整项目键清单成员判断，也非逐对象证明等价的实际原始状态',kind='coverage',
            details={'failure_code':'paired_membership_authority','actual_membership_evidence':membership,'actual_predicate':predicate})
    orders=[]
    if equal_branch(yes,branches[0]) and equal_branch(no,branches[1]):orders.append(0)
    if equal_branch(yes,branches[1]) and equal_branch(no,branches[0]):orders.append(1)
    if not orders:raise ProgramError('实际IF的两个金额分支与原文完整算式不同，不能以同名或同额代替')
    pred=predicate
    if isinstance(pred,dict) and pred.get('op')=='not' and len(pred.get('args',[]))==1:pred=pred['args'][0]
    if isinstance(pred,dict) and pred.get('op') in ('eq','ne') and len(pred.get('args',[]))==2:
        a,b=pred['args'];pred=a if isinstance(b,bool) else b if isinstance(a,bool) else pred
    mid=pred.get('ref') if isinstance(pred,dict) and set(pred)=={'ref'} else None
    metric=metrics.get(mid,{})
    token=definition['condition_token'];sources=[obligations[r]['quote'] for r in metric.get('rules',[]) if r in obligations]
    if metric.get('type')!='bool' or not sources or not any(normalized(token) in normalized(q) for q in sources):
        raise ProgramError('完整双分支公式须使用有当前实际原文依据的布尔判断；不能凭指标名称、未绑定原始字段或金额相似认定条件'+('。本期实际唯一物理状态及全部对象类别已提供，可直接比较该真实源字段及原文字面值' if category_source and category_source.get('exhaustive') else ''),
            kind='coverage',details={'failure_code':'paired_condition_source','actual_condition':predicate,'actual_physical_condition':physical_condition} if physical_condition else {})
    # When the original positively authorizes membership of an incomplete
    # class, an actual exists-query's truth direction can also be proved
    # structurally. In other condition families the independent reviewer
    # must check the recorded true/false source meanings.
    member=metric.get('expr',{});query=member.get('query') if isinstance(member,dict) and set(member)=={'query'} else None
    incomplete='未'+token
    if query and query.get('aggregate')=='exists' and any(re.search(r'(?:包括|纳入|列入|标记)[^。；;]{0,80}'+re.escape(incomplete),normalized(q)) for q in sources) and not any('全部已'+token in normalized(q) for q in sources):
        positive=predicate=={'ref':mid}
        if isinstance(predicate,dict) and predicate.get('op')=='not' and predicate.get('args')==[{'ref':mid}]:positive=False
        if isinstance(predicate,dict) and predicate.get('op') in ('eq','ne') and len(predicate.get('args',[]))==2:
            left,right=predicate['args'];flag=right if left=={'ref':mid} and isinstance(right,bool) else left if right=={'ref':mid} and isinstance(left,bool) else None
            if flag is not None:positive=flag==(predicate['op']=='eq')
        if len(orders)==1 and ((incomplete in definition['conditions'][orders[0]])!=positive):
            raise ProgramError('实际名单布尔判断的真/假方向与原文互补条件颠倒，不能交换两个金额分支')
    # The branch predicate meaning/orientation is reviewed from the full
    # original conditions and actual named Boolean producer, not guessed by
    # matching numbers. Record the actual binding for independent review.
    actual_condition={'metric':mid,'predicate':predicate,'true_source_condition':definition['conditions'][orders[0]],'false_source_condition':definition['conditions'][1-orders[0]],'source_rules':[r for r in metric.get('rules',[]) if r in obligations]}
    if unused:actual_condition['explicit_condition_symbols']=condition_symbols(actual_condition['true_source_condition'])
    if 'paired_condition' in binding and binding['paired_condition']!=actual_condition:
        raise ProgramError('同一原文条件的已登记实际布尔来源与当前执行公式不一致')
    binding['paired_condition']=actual_condition;binding['path']=[]
    return actual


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
             keys=(),roles=None,validate_literals=True,required_ids=None,financial_metrics=None,person_metrics=None,person_keys=(),program_evidence=None,paired_category_evidence=None):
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
                if obligations[rid].get('parameter_provenance') and (not path or path[0] not in ('parameters','schedules')):
                    # Checking an unrelated raw status/amount is not proof
                    # of the actual policy parameter's source.
                    continue
                source_binding=phase in PHASES[:2] and responsible in PHASES[:2] and path and path[0]=='datasets'
                if responsible==phase or source_binding:links[rid].append({'phase':phase,'path':list(path)})
    # Receipts are produced only by trusted, actual catalog/schema validators
    # after reading current inputs. They are never accepted from model JSON.
    # A rule that validates the entire workbook layout is already executed
    # even if the reference node has no new data to import.
    program_evidence=program_evidence or {}
    for rid,evidence in program_evidence.items():
        if rid in wanted:
            for link in evidence['components']:
                if link not in links[rid]:links[rid].append(link)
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
                contract(b,required=('target','symbols'),optional=('path','paired_condition'),label=f'{rid} 公式绑定',owner=clause['phase'])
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
                full_actual=actual;named=clause.get('named_intermediate')
                if named:
                    targets={formula_bindings[x]['target'] for x in named['definitions'] if x in formula_bindings}
                    if len(targets)>1:raise ProgramError(f'原文中同一实际中间量「{named["symbol"]}」被编成多个不同输出，必须共用一个独立指标')
                path=b.get('path',[])
                if not isinstance(path,list) or any(not isinstance(part,(str,int)) or isinstance(part,bool) for part in path):
                    raise ProgramError('公式子树路径必须由实际字段名和数组索引组成，不能包含表达式')
                paired=clause.get('paired_formula')
                conditional=None if paired else conditional_literal_definition(clause)
                row_value_scope=False
                zero_denominator=None if conditional or paired else explicit_zero_denominator_definition(clause)
                eligibility_zero=not paired and not conditional and not zero_denominator and explicit_eligibility_zero_definition(clause)
                if paired:
                    symbols=b['symbols'];actual=full_actual
                elif conditional:
                    # A primary object can have different currencies,
                    # coefficients or categories on its constituent records.
                    # Its real complete IF can therefore execute as the
                    # entire value of a record aggregation. Preserve the
                    # outer query and verify the *whole* row conditional,
                    # never just its favorable branch or an unused check.
                    if path==['query','value']:
                        query=full_actual.get('query') if isinstance(full_actual,dict) and set(full_actual)=={'query'} else None
                        if (isinstance(query,dict) and query.get('aggregate') in ('sum','avg','min','max','unique')
                                and isinstance(query.get('value'),dict)):
                            actual=query['value'];row_value_scope=True
                        else:
                            raise ProgramError('行级条件公式必须是实际消费明细值的完整聚合query.value，而非只计记录数或任意子树',
                                kind='coverage',details={'failure_code':'conditional_formula_target_path','actual_target_path':path,
                                    'actual_complete_source_condition':conditional,'actual_target_expression':full_actual})
                    elif path not in ([],['args',1]):
                        raise ProgramError('条件公式必须对应整个原文条件及两个分支',
                            kind='coverage',details={'failure_code':'conditional_formula_target_path','actual_target_path':path,
                                'actual_complete_source_condition':conditional,'actual_target_expression':full_actual})
                    symbols=conditional_binding_symbols(conditional,b,actual)
                elif zero_denominator or eligibility_zero:
                    # The original source explicitly specifies the whole
                    # conditional. Verifying a division hidden in one branch
                    # alone would not prove the required zero result.
                    symbols=b['symbols']
                else:
                    # Fix a locator, not a formula. For a normal named
                    # literal expression, an exact structural match at the
                    # root or a real source-authorized conditional branch
                    # can prove the intended actual subpath. Never search
                    # arbitrary arithmetic/check subtrees or match amounts.
                    if isinstance(b.get('symbols'),dict) and all(isinstance(v,dict) and len(v)==1 and next(iter(v)) in ('ref','param','key') for v in b['symbols'].values()):
                        expected_path_expr=parse_literal_formula(literal,b['symbols']);whole=actual
                        def verified_path(node,parts=()):
                            try:
                                if _same_literal_tree(node,expected_path_expr,parameters):yield list(parts)
                            except ProgramError:pass
                            if isinstance(node,dict) and node.get('op')=='if' and isinstance(node.get('args'),list) and len(node['args'])==3 and known_conditional:
                                yield from verified_path(node['args'][1],(*parts,'args',1))
                                yield from verified_path(node['args'][2],(*parts,'args',2))
                        known_conditional=(named['source_condition'] if named else any(r.get('unit')==clause.get('unit') and r.get('unit') and re.search(r'若|如果|否则|为0时|=0时|等于0时|满足.{0,16}时',r['quote']) for r in obligations.values()))
                        located=None
                        try:
                            located=whole
                            for part in path:located=located[part]
                            if not _same_literal_tree(located,expected_path_expr,parameters):located=None
                        except (ProgramError,KeyError,TypeError,IndexError):located=None
                        if located is None:
                            matches=list(verified_path(whole))
                            if len(matches)==1:path=matches[0];b['path']=path
                    for index,part in enumerate(path):
                        if (part=='query' and isinstance(actual,dict) and set(actual)=={'query'} and index+1<len(path) and path[index+1]=='value'):
                            row_value_scope=True
                        actual=actual[part]
                    symbols=b['symbols']
                    if named and path and not row_value_scope:
                        # An original named intermediate is consumed later as
                        # the *whole* value. Finding its multiplication buried
                        # inside ROUND/MIN/MAX is not proof of the named value.
                        # The only scalar exception is an actual source-backed
                        # conditional on that same output, with a pure branch
                        # path (not arbitrary arithmetic inside that branch).
                        node=full_actual;rest=list(path);allowed=bool(named['source_condition'])
                        while allowed and rest:
                            if len(rest)<2 or rest[0]!='args' or rest[1] not in (1,2) or not isinstance(node,dict) or node.get('op')!='if' or len(node.get('args',[]))!=3:allowed=False;break
                            node=node['args'][rest[1]];rest=rest[2:]
                        if not allowed:raise ProgramError(f'原文将「{named["symbol"]}」定义为后续单独引用的完整中间值。当前只在较大金额的子表达式中出现，已提前增加了计算、扣减、封顶或舍入；必须独立输出原文完整公式，后续公式再引用该值')
                # The primary calculation engine has already validated the
                # actual query and its row fields. For a literal formula
                # executed *inside* that query's value, the factors can be
                # actual record-local subtrees rather than nonexistent
                # employee-level metrics. A relative proper path is proof
                # of the very expression that executes, not arbitrary code.
                row_symbols={};parser_symbols={};resolved_symbols={}
                for sym,expr in symbols.items():
                    if not isinstance(expr,dict) or len(expr)!=1:raise ProgramError(f'{sym} 未绑定单一指标')
                    k,v=next(iter(expr.items()))
                    if k=='path':
                        if paired or not row_value_scope or not isinstance(v,list) or not v or any(type(part) not in (str,int) for part in v):
                            raise ProgramError(f'{sym} 行级公式因子必须绑定真实聚合query.value内的非空相对子树路径')
                        leaf=actual
                        try:
                            for part in v:leaf=leaf[part]
                        except (KeyError,IndexError,TypeError):
                            # Models sometimes repeat the already-declared
                            # absolute target prefix. Accept only the exact
                            # same existing path, never search by value.
                            if len(v)<=len(path) or v[:len(path)]!=path:raise
                            relative=v[len(path):];leaf=actual
                            for part in relative:leaf=leaf[part]
                            expr['path']=relative
                        if not isinstance(leaf,dict) or set(leaf)=={'num'}:raise ProgramError(f'{sym} 行级公式因子不能绑定任意字面常量，实际制度参数须引用已读取来源')
                        _signature(leaf)
                        placeholder=f'@row_formula_symbol_{len(row_symbols)}'
                        while placeholder in symbol_metrics:
                            placeholder+='_'
                        row_symbols[placeholder]=leaf;parser_symbols[sym]={'ref':placeholder};resolved_symbols[sym]=leaf
                        continue
                    permitted={'ref':set(symbol_metrics)|({'@alloc','@role_rate','@share'} if target=='settlement_contribution' else set()),'param':set(parameters),'key':set(symbol_keys)}
                    if k not in permitted or not isinstance(v,str) or v not in permitted[k]:raise ProgramError(f'{sym} 引用了不存在的 {k} {v}')
                    parser_symbols[sym]=expr;resolved_symbols[sym]=expr
                if row_symbols and len({_signature(x) for x in resolved_symbols.values()})!=len(resolved_symbols):
                    raise ProgramError('原文不同记录公式符号不能绑定同一实际因子')
                for sym,definition in clause.get('defined_formula_symbols',{}).items():
                    binding=formula_bindings.get(definition);bound={normalized(k):v for k,v in b['symbols'].items()}.get(sym)
                    if binding is None or bound!={'ref':binding.get('target')}:
                        raise ProgramError(f'原文已将「{sym}」定义为一个完整金额指标，必须引用 {definition} 的定义目标，不可拆成其他加减项')
                expected=verify_paired_literal(paired,b,actual,symbol_metrics,obligations,parameters,rule_id=rid,physical_condition=(paired_category_evidence or {}).get(rid)) if paired else compile_conditional_literal(conditional,parser_symbols) if conditional else parse_literal_formula(literal,parser_symbols)
                if row_symbols:
                    def substitute(value):
                        if isinstance(value,dict):
                            if set(value)=={'ref'} and value['ref'] in row_symbols:return row_symbols[value['ref']]
                            return {k:substitute(v) for k,v in value.items()}
                        if isinstance(value,list):return [substitute(x) for x in value]
                        return value
                    expected=substitute(expected)
                if zero_denominator:
                    den=next((v for k,v in symbols.items() if normalized(k)==zero_denominator),None)
                    if den is None or not isinstance(expected,dict) or expected.get('op')!='div':raise ProgramError('原文明示零分母分支必须绑定实际分母指标')
                    zero={'num':'0'};variants=[]
                    for args in ([den,zero],[zero,den]):
                        variants.append({'op':'if','args':[{'op':'eq','args':args},zero,expected]})
                        variants.append({'op':'if','args':[{'op':'ne','args':args},expected,zero]})
                    matched=next((tree for tree in variants if _same_literal_tree(actual,tree,parameters)),None)
                    if matched is None:raise ProgramError(f'原文明示 {zero_denominator} 为0时结果为0；实际公式必须完整实现该判断及非零时原文商值，不能只绑定除法子树')
                    expected=matched;b['path']=[]
                if eligibility_zero:
                    # A zero result for an ineligible object must be the
                    # actual branch of this formula, not a coincidental zero
                    # from an earlier factor (or an already capped amount).
                    args=full_actual.get('args',[]) if isinstance(full_actual,dict) and full_actual.get('op')=='if' else []
                    pred=args[0] if len(args)==3 else None;reverse=False
                    if isinstance(pred,dict) and pred.get('op')=='not' and isinstance(pred.get('args'),list) and len(pred['args'])==1:
                        pred=pred['args'][0];reverse=True
                    mid=pred.get('ref') if isinstance(pred,dict) and set(pred)=={'ref'} else None
                    eligibility=symbol_metrics.get(mid,{})
                    if eligibility.get('type')!='bool' or not any('资格' in obligations.get(r,{}).get('quote','') for r in eligibility.get('rules',[])):
                        raise ProgramError('原文明示有资格者使用算式、无资格者为0；必须在该实际金额公式中引用已核验的真实资格判断，不能依赖前序碰巧为0')
                    branch={'num':'0'};expected={'op':'if','args':[args[0],branch,expected] if reverse else [args[0],expected,branch]}
                    actual=full_actual;b['path']=[]
                if not _same_literal_tree(actual,expected,parameters):raise ProgramError(f'原文完整算式与实际计算树不同：原文 {literal!r} -> {expected!r}，执行 {actual!r}')
            except (ProgramError,KeyError,TypeError,IndexError,ValueError) as exc:
                if isinstance(exc,ProgramError) and exc.details.get('failure_code') in ('paired_category_uncovered','paired_condition_source','paired_membership_conflict','paired_membership_authority','conditional_formula_target_path'):
                    raise ProgramError(f'{rid} 公式覆盖失败：{exc}',owner=clause['phase'],kind=exc.kind,metric=exc.metric,rules=[rid],details=exc.details) from exc
                raise ProgramError(f'{rid} 公式覆盖失败：{exc}',owner=clause['phase'],kind='coverage',rules=[rid]) from exc
    return {rid:{'clause':obligations[rid],'components':links[rid],**({'execution_evidence':program_evidence[rid]['execution_evidence']} if rid in program_evidence else {})} for rid in sorted(wanted)}
