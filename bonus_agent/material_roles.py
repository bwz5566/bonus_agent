"""Local, explicit separation of mixed acceptance workbooks from inputs.

Candidate discovery exposes only sheet names, headers and physical coordinates.
An unconfirmed acceptance answer is never a model input. A user may retain
it for comparison, or select literal raw columns to create a new auditable
input view. Originals are never deleted, moved or overwritten by this tool.
"""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import shutil
from datetime import datetime
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError, fromstring

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.utils import get_column_letter, column_index_from_string

from bonus_agent.recovery import fingerprint
from bonus_agent.source_workbook import unresolved


REFERENCE_NAME=re.compile(r'标准答案|结果参考|参考答案|期望结果|验收答案|expected[_ -]?(?:result|answer)|reference[_ -]?result|^result(?:[-_ (]|$)',re.I)
SUMMARY_NAME=re.compile(r'(?:核算|人员|个人|奖金|提成|发放).{0,10}(?:汇总|结果)|(?:employee|recipient|bonus|commission).{0,20}(?:summary|results)|^results?$',re.I)
OUTPUT_NAME=re.compile(r'(?:提成|奖金|项目)(?:奖)?核算底稿|内部核算结果',re.I)
OUTPUT_HEADER=re.compile(r'(?:应发|实发|应得|可分配|已核算|最终|净发).{0,14}(?:金额|提成|奖金|总额)|(?:分配|暂扣|冻结).{0,12}(?:提成|奖金|金额)|提成总(?:金额|额)|阶梯.{0,8}提成|提成.{0,8}结果|奖金结果|(?:expected|final)\s*(?:amount|commission|bonus)',re.I)
DERIVED_HEADER=re.compile(r'系数|最终提成比例|计算基数|金额check|金额核对|新老项目|阶梯|匹配列|匹配键',re.I)


def _sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''):digest.update(b)
    return digest.hexdigest()


@lru_cache(maxsize=64)
def _inspect(path_text,size,mtime,ctime):
    path=Path(path_text)
    named=bool(REFERENCE_NAME.search(path.stem));evidence=[];summary=False;output_cells=False;calculation_sheet=False
    if not named:
        # Ordinary inputs only need a lightweight sheet-name role check.
        # Avoid reopening/decoding every large business worksheet just to
        # render the case page. A possible unlabelled mixed result still
        # needs the real calculation/summary titles and actual headers.
        with ZipFile(path) as archive:
            if 'xl/workbook.xml' in archive.namelist():
                titles=[v.get('name','') for v in fromstring(archive.read('xl/workbook.xml')).iter() if v.tag.rsplit('}',1)[-1]=='sheet']
                if titles and not (any(OUTPUT_NAME.search(x) for x in titles) and any(SUMMARY_NAME.search(x) for x in titles)):
                    return None
    book=load_workbook(path,read_only=True,data_only=False,keep_links=False)
    try:
        for sheet in book.worksheets:
            if SUMMARY_NAME.search(sheet.title):summary=True;evidence.append({'where':sheet.title,'quote':sheet.title})
            if OUTPUT_NAME.search(sheet.title):calculation_sheet=True;evidence.append({'where':sheet.title,'quote':sheet.title})
            for row in sheet.iter_rows(min_row=1,max_row=min(12,sheet.max_row or 12),max_col=min(100,sheet.max_column or 100)):
                for cell in row:
                    if cell.data_type!='f' and isinstance(cell.value,str) and len(cell.value)<=100 and OUTPUT_HEADER.search(cell.value):
                        output_cells=True;evidence.append({'where':f'{sheet.title}!{cell.coordinate}','quote':cell.value})
    finally:book.close()
    # An ordinary historical payment/offset ledger is not an acceptance
    # answer merely because it has an amount field or an old payroll label.
    if not (named and evidence or calculation_sheet and summary and output_cells):return None
    from bonus_agent.commission_sources import Catalog,string
    cat=Catalog([path]);candidates=[]
    for sheet in cat.sheets.values():
        if SUMMARY_NAME.search(sheet.name) or not sheet.rows:continue
        h=sheet.header_candidates(1)[0];head=sheet.header_values({'header_row':h})
        # In a literal/derived mixed result sheet the first calculated/result
        # column marks the end of the clearly raw prefix. A later literal
        # result/person cell is not evidence that it is an upstream input.
        # Other independent raw sheets retain their actual literal columns.
        raw_limit=len(head)
        if OUTPUT_NAME.search(sheet.name) or any(OUTPUT_HEADER.search(string(x)) for x in head):
            for i,label in enumerate(head,1):
                if OUTPUT_HEADER.search(string(label)) or DERIVED_HEADER.search(string(label)) or any(i<=len(row) and unresolved(row[i-1]) for row in sheet.rows[h:]):
                    raw_limit=i-1;break
        for i,label in enumerate(head,1):
            # A transformed input may not include a formula or known result
            # field from the reference workbook. User confirms which actual
            # literal columns, not arbitrary calculated answers, are inputs.
            if i>raw_limit or label in (None,'') or len(string(label))>250 or OUTPUT_HEADER.search(string(label)) or DERIVED_HEADER.search(string(label)):continue
            raw=[row[i-1] for row in sheet.rows if i<=len(row)]
            if any(unresolved(v) for v in raw):continue
            if not any(v not in (None,'') for v in raw):continue
            col=get_column_letter(i);key=fingerprint([sheet.name,h,col,string(label)])[:18]
            candidates.append({'id':key,'sheet':sheet.name,'header_row':h,'column':col,'heading':string(label)[:250],
                               'literal_cells':sum(v not in (None,'') for v in raw)})
    digest=_sha(path)
    result={'file':path.name,'sha256':digest,'evidence':evidence[:8],'raw_candidates':candidates,
            'reason':'文件标明参考结果或包含实际核算汇总及结果字段；须分开核算原始输入与参考答案'}
    result['signature']=fingerprint(result)
    return result


def reference_file_report(path):
    path=Path(path).resolve()
    if path.suffix.lower() not in ('.xlsx','.xlsm'):return None
    stat=path.stat()
    from bonus_core.engine.adaptive import ProgramError
    try:return _inspect(str(path),stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)
    except ProgramError as exc:
        from bonus_agent.commission_sources import ChainError
        raise ChainError(str(exc)+' 本轮尚未发送模型请求。',finance=True,owner='scope_mapping') from exc
    except (BadZipFile,InvalidFileException,ParseError,KeyError,ValueError,OSError) as exc:
        from bonus_agent.commission_sources import ChainError
        raise ChainError(f'无法打开《{path.name}》核对实际工作表及表头（{type(exc).__name__}）。请先确认它可以在 Excel 中正常打开、未加密，并提供完整的 .xlsx/.xlsm 原件；本轮尚未发送模型请求。',finance=True,owner='scope_mapping') from exc


def reference_explanation(report):
    examples='；'.join(f'{x["where"]}（{x["quote"]}）' for x in report['evidence'][:5])
    return (f'发现《{report["file"]}》可能包含已经算好的参考答案。实际识别到：{examples}。'
            '如果整份直接交给模型，可能把旧结果当本次输入。请选择：仅用于结果核对，'
            '或在材料用途区域勾选确实属于原始业务数据的列；程序会保留原件、创建不含答案公式及已知结果列的输入视图。'
            '没有确认前不发送该文件的内容，也不需要为了通过校验删除原始工作簿。')


def write_literal_input_view(path,report,selected,destination):
    """Create a physical-coordinate-preserving workbook from approved columns.

    No cached or unsupported formula value, output summary, or hidden original
    column is copied. The full original's digest is the view's authority.
    """
    from bonus_agent.commission_sources import Catalog
    path=Path(path);destination=Path(destination)
    current=reference_file_report(path)
    if not current or _sha(path)!=report['sha256'] or current['signature']!=report['signature']:
        raise ValueError('参考文件或候选列已经变化，请重新核对实际材料用途')
    allowed={x['id']:x for x in current['raw_candidates']};selected=list(dict.fromkeys(selected))
    if not selected or any(x not in allowed for x in selected):raise ValueError('请选择实际确认属于原始输入的候选列')
    if destination.exists():raise ValueError('输入视图已经存在，不能覆盖')
    by_sheet=defaultdict(list)
    for key in selected:by_sheet[allowed[key]['sheet']].append(allowed[key])
    cat=Catalog([path]);w=Workbook();w.remove(w.active);proof=[]
    try:
        for sheet in cat.sheets.values():
            if sheet.name not in by_sheet:continue
            views=by_sheet[sheet.name];columns={column_index_from_string(x['column']) for x in views};out=w.create_sheet(sheet.name)
            count=0
            for n,row in enumerate(sheet.rows,1):
                for col in columns:
                    if col>len(row) or row[col-1] in (None,''):continue
                    value=row[col-1]
                    if unresolved(value):raise ValueError(f'{sheet.name}!{get_column_letter(col)}{n} 不是可确认的原始字面数据')
                    c=out.cell(n,col,value)
                    if isinstance(value,str):c.data_type='s'  # never reinterpret source text as a formula
                    if fmt:=(sheet.formats or {}).get((n,col)):c.number_format=fmt
                    count+=1
            for c1,r1,c2,r2 in sheet.merges:
                if set(range(c1,c2+1))<=columns:out.merge_cells(start_row=r1,start_column=c1,end_row=r2,end_column=c2)
            proof.append({'sheet':sheet.name,'columns':views,'literal_cells':count})
        if not w.worksheets:raise ValueError('没有实际可提取的业务输入工作表')
        destination.parent.mkdir(parents=True,exist_ok=True);w.save(destination)
    finally:w.close()
    readback=Catalog([destination]);old_sheets={s.name:s for s in cat.sheets.values()}
    for sh in readback.sheets.values():
        cols={column_index_from_string(x['column']) for x in by_sheet[sh.name]};original=old_sheets[sh.name]
        for n,row in enumerate(original.rows,1):
            for col in cols:
                expected=row[col-1] if col<=len(row) else None
                actual=sh.rows[n-1][col-1] if n<=len(sh.rows) and col<=len(sh.rows[n-1]) else None
                if expected in (None,''):expected=None
                if actual!=expected:raise ValueError(f'业务输入视图回读不一致：{sh.name}!{get_column_letter(col)}{n}')
        if any(unresolved(v) for row in sh.rows for v in row):raise ValueError('业务输入视图不应包含结果公式或错误缓存')
    if _sha(path)!=report['sha256']:raise ValueError('生成视图过程中原件发生变化')
    return {'source_file':path.name,'source_sha256':report['sha256'],'derived_file':destination.name,'derived_sha256':_sha(destination),'views':proof}


def _role_records(case_dir):
    root=Path(case_dir)/'material_view_records'
    if not root.is_dir():return [],[]
    records=[];errors=[]
    for p in sorted(root.glob('*.json'),key=lambda x:x.stat().st_mtime_ns):
        try:item=json.loads(p.read_text(encoding='utf8'))
        except (OSError,ValueError):
            errors.append({'file':p.name,'message':f'材料用途确认记录《{p.name}》无法完整读取；需要恢复记录，不能将可能的参考材料送入模型。'});continue
        if (isinstance(item,dict) and item.get('confirmed_by') and item.get('role') in ('reference_only','raw_view','raw_original','absent')
                and isinstance(item.get('source_file'),str) and Path(item['source_file']).name==item['source_file']
                and (not item.get('derived_file') or isinstance(item['derived_file'],str) and Path(item['derived_file']).name==item['derived_file'])):
            records.append(item)
        else:errors.append({'file':p.name,'message':f'材料用途确认记录《{p.name}》缺少实际确认人与用途；不能使用该记录。'})
    return records,errors


def _direct_child(root,name):
    if not isinstance(name,str) or Path(name).name!=name:raise ValueError('材料文件名非法')
    p=(root/name).resolve()
    if p.parent!=root:raise ValueError('材料文件超出案卷目录')
    return p


def material_role_state(case_dir):
    """Active excludes are exact user-confirmed source/derived fingerprints.

    Stale views are isolated too, so an updated original cannot be combined
    with an older derived input. The original bytes remain in place.
    """
    root=Path(case_dir).resolve();materials=(root/'materials').resolve();records,errors=_role_records(root)
    latest={r['source_file']:r for r in records};excluded=set();active=[];stale=[]
    known_views=set()
    for r in records:
        if r.get('derived_file'):
            view=_direct_child(materials,r['derived_file']);known_views.add(view);excluded.add(view)
    for r in latest.values():
        original=_direct_child(materials,r['source_file']);derived=_direct_child(materials,r['derived_file']) if r.get('derived_file') else None
        if r['role'] in ('raw_original','absent'):
            valid=(original.is_file() and _sha(original)==r.get('source_sha256')) if r['role']=='raw_original' else not original.exists()
            (active if valid else stale).append(r);continue
        archive=(root/r.get('reference_archive','')).resolve()
        if (not original.is_file() or _sha(original)!=r.get('source_sha256') or
                not archive.is_relative_to(root/'material_view_records'/'reference') or not archive.is_file() or _sha(archive)!=r.get('source_sha256') or
                r['role']=='raw_view' and (derived is None or not derived.is_file() or _sha(derived)!=r.get('derived_sha256'))):
            stale.append(r);continue
        excluded.add(original)
        if derived is not None:excluded.discard(derived)
        active.append(r)
    return {'excluded':excluded,'known_views':known_views,'active':active,'stale':stale,'errors':errors}


def active_material_paths(case_dir):
    root=Path(case_dir).resolve();state=material_role_state(root)
    return sorted(p for p in (root/'materials').rglob('*') if p.is_file() and p.resolve() not in state['excluded'])


def role_source_digest(case_dir,state):
    """Preserve pending instructions only for the same uploaded originals.

    Confirming a role adds an input view, not a new business original.
    Uploading/changing a real file instead invalidates the pending context.
    """
    root=(Path(case_dir).resolve()/'materials')
    return fingerprint({p.relative_to(root).as_posix():_sha(p) for p in sorted(root.rglob('*'))
        if p.is_file() and not p.name.startswith(('~$','.')) and p.resolve() not in state['known_views']})


def material_role_report(case_dir):
    state=material_role_state(case_dir)
    reports=[];errors=list(state['errors'])
    for path in active_material_paths(case_dir):
        if path.name.startswith(('~$','.')):continue
        from bonus_agent.commission_sources import ChainError
        try:
            if report:=reference_file_report(path):reports.append(report)
        except ChainError as exc:errors.append({'file':path.name,'message':str(exc)})
    return {**state,'reports':reports,'errors':errors}


def validate_role_inputs(case_dir,paths):
    """A saved approval cannot outlive a source exclusion or its byte proof."""
    state=material_role_state(case_dir)
    if state['stale'] or state['errors']:raise ValueError('已确认的材料用途、确认记录或输入视图原件有变化；先重新核对材料用途，再恢复核算。')
    if state['excluded'].intersection(p.resolve() for p in map(Path,paths)):
        raise ValueError('本版仍使用已隔离的参考材料或旧输入视图；必须重新核验本批实际输入。')


def isolate_reference_material(case_dir,report,role,selected,*,by):
    """Record a reversible input exclusion; do not delete/move the original."""
    root=Path(case_dir).resolve();materials=(root/'materials').resolve()
    records=(root/'material_view_records').resolve();expected=(records/'reference').resolve()
    if not materials.is_relative_to(root) or not records.is_relative_to(root) or not expected.is_relative_to(records):raise ValueError('材料目录超出案卷')
    original=_direct_child(materials,report['file'])
    if not original.is_file() or _sha(original)!=report['sha256']:raise ValueError('当前实际参考原件已变化')
    if role not in ('reference_only','raw_view') or not str(by).strip():raise ValueError('需要明确材料用途及确认人')
    records.mkdir(parents=True,exist_ok=True);expected.mkdir(parents=True,exist_ok=True)
    stamp=fingerprint([report['signature'],role,sorted(set(selected)),datetime.now().isoformat(timespec='microseconds')])[:16]
    manifest={'role':role,'source_file':original.name,'source_sha256':report['sha256'],'confirmed_by':by,'confirmed_at':datetime.now().isoformat(timespec='seconds')}
    target=derived=None
    if role=='raw_view':
        derived=records/f'业务输入视图-{stamp}.xlsx'
        if derived.exists():raise ValueError('同一原件输入视图已存在；请先核对案卷中的材料记录')
        manifest.update(write_literal_input_view(original,report,selected,derived))
        target=_direct_child(materials,derived.name)
        if target.exists():raise ValueError('输入视图同名文件已存在，不能覆盖')
    archive=_direct_child(expected,original.name)
    if archive.exists() and _sha(archive)!=report['sha256']:archive=_direct_child(expected,f'{original.stem}-{report["sha256"][:12]}{original.suffix}')
    if archive.exists() and _sha(archive)!=report['sha256']:raise ValueError('参考归档文件冲突，保留原材料不覆盖')
    if not archive.exists():shutil.copy2(original,archive)
    if _sha(archive)!=report['sha256']:raise ValueError('参考原件归档校验失败')
    manifest['reference_archive']=str(archive.relative_to(root));manifest['model_access']='only_derived_literal_input' if role=='raw_view' else 'none'
    from bonus_agent.infra.atomic import write_text
    # Write authority before placing a new view in the active directory.
    # A crash during the copy leaves a stale, blocked role, not an
    # unconfirmed business input that could be sent silently.
    write_text(records/(stamp+'.json'),json.dumps(manifest,ensure_ascii=False,indent=2,default=str))
    if target is not None:
        shutil.copy2(derived,target)
        if _sha(target)!=manifest['derived_sha256']:raise ValueError('输入视图保存校验失败')
    return manifest


def confirm_changed_input(case_dir,name,role,signature,*,by):
    """Resolve a stale view after an actual material change, not silently."""
    root=Path(case_dir).resolve();materials=(root/'materials').resolve();original=_direct_child(materials,name)
    old=next((v for v in material_role_state(root)['stale'] if v['source_file']==name),None)
    if not old or not str(by).strip() or fingerprint(old)!=signature:raise ValueError('原确认记录已变化，请重新核对材料用途')
    if role=='absent':
        if original.exists():raise ValueError('原材料仍存在；请选择实际文件用途')
        digest=''
    elif role=='raw_original':
        if not original.is_file() or reference_file_report(original):raise ValueError('当前原件未明确属于原始输入，请选择实际参考材料用途')
        digest=_sha(original)
    else:raise ValueError('未知材料用途')
    record={'role':role,'source_file':name,'source_sha256':digest,'confirmed_by':by,'confirmed_at':datetime.now().isoformat(timespec='microseconds'),
        'replaces':signature,'model_access':'raw_original' if role=='raw_original' else 'none'}
    from bonus_agent.infra.atomic import write_text
    write_text(root/'material_view_records'/(fingerprint(record)[:20]+'.json'),json.dumps(record,ensure_ascii=False,indent=2))
    return record
