"""Compile physical material bindings into the adaptive financial program.

The model chooses coordinates and semantic fields. Actual values are always
read again by this module. A dataset may consist of many sheets/files and its
grain, units, exclusions, and duplicate handling are explicit contracts.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal as D
import re

from openpyxl.utils import column_index_from_string,get_column_letter

from bonus_agent.commission_sources import Catalog,ChainError,string,month
from bonus_core.data.table import to_date,to_bool
from bonus_core.data.numeric import UNITS,normalize_number
from bonus_core.engine.adaptive import ProgramError,Record,Dataset,Inputs,Schedule,contract,names
from bonus_core.engine.intervals import parse_interval,ordered_intervals,Interval
from bonus_agent.adaptive_rules import normalized,explicit_rounding_precisions
from bonus_agent.source_months import month_heading


FIELD_KINDS={'text','id','number','money','ratio','month','date','bool'}


def canonical_sheet_identity(catalog,spec,*,owner,path=(),allowed_ids=None,compatible=None):
    """Resolve a physical source reference, without guessing a workbook.

    The executable contract always uses the catalog's unique S ID. A model
    may echo a physical workbook sheet name instead. Normalize only an
    unambiguous exact source (or a uniquely compatible physical layout).
    Two same-named, compatible sheets are a technical binding counterexample,
    not authority to choose either by order, similarity or expected money.
    """
    if not isinstance(spec,dict) or 'sheet' not in spec:return None
    requested=spec['sheet'];qualified_file=spec.get('file');allowed=set(catalog.sheets if allowed_ids is None else allowed_ids)
    def describe(s):return {'id':s.id,'file':s.file,'physical_sheet_name':s.name}
    def error(candidates,reason,rejected=()):
        ids=[describe(s) for s in catalog.sheets.values() if s.id in allowed]
        raise ProgramError('合同字段 sheet 必须填本次材料的唯一 S 编号，不是 Excel 工作表名称。'
            f'当前字段 {list(path)!r} 填了 {requested!r}；{reason}。请从实际 id/file/physical_sheet_name 中选择真实 S 编号，不能通过更改 Sheet1 的大小写解决。',
            owner=owner,kind='binding',dataset=path[1] if len(path)>1 and path[0]=='datasets' else None,
            details={'failure_code':'physical_sheet_identity','actual_path':list(path),'requested_sheet':requested,'explicit_file':qualified_file,
                'compatible_physical_sources':[describe(s) for s in candidates],'incompatible_physical_sources':list(rejected),'available_sheet_ids':ids})
    if not isinstance(requested,str) or not requested or qualified_file is not None and not isinstance(qualified_file,str):
        error([], '来源标识不是可核对的字符串')
    if requested in catalog.sheets:
        sheet=catalog.sheets[requested]
        if sheet.id not in allowed or qualified_file is not None and qualified_file!=sheet.file:
            error([sheet],'实际S编号与当前来源范围或回显文件不一致')
        if 'file' not in spec:return None
        candidates=[sheet];rejected=[];mode='exact_catalog_id_and_verified_file_echo'
    else:
        candidates=[s for s in catalog.sheets.values() if s.id in allowed and (qualified_file is None or s.file==qualified_file)
            and requested in (s.name,f'{s.file}/{s.name}',f'{s.file} / {s.name}',f'{s.file}::{s.name}')]
        rejected=[];mode='exact_physical_name'
        if len(candidates)>1 and compatible is not None:
            valid=[]
            for s in candidates:
                try:compatible(s)
                except (ChainError,ProgramError,TypeError,ValueError,IndexError,KeyError) as exc:rejected.append({**describe(s),'actual_layout_failure':str(exc)[:500]})
                else:valid.append(s)
            candidates=valid;mode='exact_physical_name_and_unique_column_layout'
        if len(candidates)!=1:
            error(candidates,'当前物理名称没有唯一匹配的实际工作表' if not candidates else '多个真实工作簿具有相同名称且均符合实际列位置，不能猜测',rejected)
        sheet=candidates[0]
    proof={'actual_path':list(path),'requested_sheet':requested,'actual_sheet':sheet.id,'actual_file':sheet.file,
        'actual_physical_sheet_name':sheet.name,'resolution':mode,'excluded_same_name_sources':rejected}
    if qualified_file is not None:proof['verified_file_echo']=qualified_file
    spec['sheet']=sheet.id;spec.pop('file',None)
    return proof


def normalize_dataset_source_identities(catalog,datasets,*,owner='scope_mapping',allowed_ids=None):
    """Canonicalize the explicit physical source slots before any row read."""
    if not isinstance(datasets,dict):return []
    result=[]
    for name,ds in datasets.items():
        if not isinstance(ds,dict) or not isinstance(ds.get('sources'),list):continue
        for i,src in enumerate(ds['sources']):
            if not isinstance(src,dict) or 'sheet' not in src:continue
            def layout(sheet):
                columns=src.get('columns')
                if not isinstance(columns,dict) or not columns:raise ChainError('候选没有可核对的物理列，无法消解同名工作表')
                cols={f:v.get('column') if isinstance(v,dict) else v for f,v in columns.items()}
                sheet.validate({**src,'sheet':sheet.id,'columns':cols},tuple(cols),allow_empty=True)
            allowed=allowed_ids.get(name) if isinstance(allowed_ids,dict) else allowed_ids
            if proof:=canonical_sheet_identity(catalog,src,owner=owner,path=('datasets',name,'sources',i,'sheet'),allowed_ids=allowed,compatible=layout):
                if isinstance(src.get('columns'),dict):
                    proof['actual_bound_columns']={f:v.get('column') if isinstance(v,dict) else v for f,v in src['columns'].items()}
                result.append(proof)
    return result


def convert_value(value,spec,*,location='',unit=None):
    """Convert one atomic value without treating a missing value as zero."""
    kind=spec['kind'];unit=unit or spec.get('unit','raw')
    if value is None or isinstance(value,str) and not value.strip():
        if spec.get('nullable',False):return None
        raise ProgramError(f'{location} 必需字段为空',owner='scope_mapping',kind='data',location=location,
                           details={'physical_required_value_missing':True})
    try:
        if kind in ('text','id'):
            val=string(value)
            if spec.get('normalize')=='casefold':val=val.casefold()
            return val
        if kind=='month':return month(value,location)
        if kind=='date':return to_date(value)
        if kind=='bool':return to_bool(value)
        return normalize_number(value,kind=kind,unit=unit).value
    except (ValueError,TypeError,ChainError,ArithmeticError) as exc:
        raise ProgramError(f'{location} 原值 {value!r} 不能按 {kind}/{unit} 转换：{exc}',owner='scope_mapping',kind='data',location=location) from exc


def _field_spec(spec,name,owner):
    contract(spec,required=('kind','nullable'),optional=('unit','normalize','label','minimum','maximum','allowed','rules'),label=f'字段 {name}',owner=owner)
    if spec['kind'] not in FIELD_KINDS or type(spec['nullable']) is not bool:raise ProgramError(f'字段 {name} 类型或空值政策无效',owner=owner)
    if spec.get('unit','raw') not in UNITS or spec.get('normalize','trim') not in ('trim','casefold'):
        raise ProgramError(f'字段 {name} 单位或归一化策略无效',owner=owner)
    return spec


def _check_value(value,spec,location,owner):
    if value is None:return
    for bound,cmp in [('minimum',lambda a,b:a<b),('maximum',lambda a,b:a>b)]:
        if bound in spec:
            limit=convert_value(spec[bound],{**spec,'nullable':False,'unit':'raw'},location=location)
            if cmp(value,limit):raise ProgramError(f'{location} 原值 {value} 违反 {bound}={limit}',owner=owner,kind='data',location=location,rules=spec.get('rules',[]))
    if 'allowed' in spec:
        if not isinstance(spec['allowed'],list) or value not in [convert_value(x,{**spec,'nullable':False,'unit':'raw'},location=location) for x in spec['allowed']]:
            raise ProgramError(f'{location} 原值 {value!r} 不在授权值域 {spec["allowed"]}',owner=owner,kind='data',location=location,rules=spec.get('rules',[]))


def source_unpivot_columns(source):
    """Physical column identities of a source-backed one-to-many view."""
    u=source.get('unpivot')
    raw=u.get('columns',[]) if isinstance(u,dict) else []
    return [c.get('column') if isinstance(c,dict) else c for c in raw]


def physical_field_columns(source,field):
    """A field can be produced by actual data columns or actual header cells."""
    binding=source.get('columns',{}).get(field)
    if binding is not None:return [binding.get('column') if isinstance(binding,dict) else binding]
    u=source.get('unpivot')
    if isinstance(u,dict) and field in (u.get('label'),u.get('value')):return source_unpivot_columns(source)
    constant=source.get('constants',{}).get(field)
    if isinstance(constant,dict) and constant.get('sheet')==source.get('sheet') and constant.get('row') in source.get('header_rows',[source.get('header_row')]):
        col=constant.get('column')
        return [get_column_letter(col) if type(col) is int else col] if col is not None else []
    return []


def validate_row_scope_authority(datasets,obligations,*,owner='scope_mapping'):
    """A read-window restriction is operative only with actual reviewed rules.

    This does not infer a partial-year filter from a date column's name.
    Independent source review still checks the real relation and its scope.
    """
    for name,ds in datasets.items():
        for rel in ds.get('relationships',[]):
            if (scope:=rel.get('scope')) is not None:
                _validate_relationship_scope_authority(name,ds,rel,scope,obligations,owner=owner)
        for source in ds.get('sources',[]):
            scope=source.get('row_scope')
            if scope is None:continue
            if not isinstance(scope,dict) or not isinstance(scope.get('rules'),list) or not scope['rules']:
                raise ProgramError('来源行期间范围须引用本批已审核原文',owner=owner,kind='coverage',dataset=name)
            actual=[obligations[r] for r in scope['rules'] if r in obligations and obligations[r].get('kind')!='output']
            if len(actual)!=len(scope['rules']) or any(not str(r.get('quote','')).strip() for r in actual):
                raise ProgramError('来源行期间范围引用了不存在或非业务计算原文；不能通过未确认的缩小范围绕过取数错误',owner=owner,kind='coverage',dataset=name,rules=scope['rules'])
            combined='；'.join(normalized(r['quote']) for r in actual)
            window=scope.get('window')
            period_words=r'本期|当期|核算期|核算月|本月|当月|所选期间|当前期间|结算期'
            if window=='period':
                proved=bool(re.search(rf'(?:仅|只|限于|限定|范围(?:为|是))[^。；]{{0,40}}(?:{period_words})|(?:{period_words})[^。；]{{0,16}}(?:以外|之外).{{0,10}}(?:不参与|不纳入|排除|剔除)',combined))
                history=[obligations[r]['quote'] for r in ds.get('rules',[]) if r in obligations and requires_history(obligations[r]['quote'])]
                if history:raise ProgramError('当前数据集还承担实际历史/跨月累计取数义务，不能在材料读取前仅保留本期。保留历史或按真实规则分开当前与历史数据集。',owner=owner,kind='coverage',dataset=name,rules=scope['rules'],
                    details={'failure_code':'source_period_scope','scope':scope,'actual_quotes':[r['quote'] for r in actual],'historical_quotes':history})
            elif window=='year_to_date':proved=bool(re.search(r'年初|本年|当年|1月|一月',combined) and re.search(r'累计|至|到',combined))
            else:proved=bool(re.search(r'此前|以前|截止|截至|历史|累计|至本|到本',combined))
            if not proved:raise ProgramError('所引用的真实原文没有授权该来源读取窗口；保留历史原始行，或引用适用的明确期间规则后再核验',owner=owner,kind='coverage',dataset=name,rules=scope['rules'],
                details={'failure_code':'source_period_scope','scope':scope,'actual_quotes':[r['quote'] for r in actual]})


def requires_history(quote):
    text=normalized(quote)
    return bool(re.search(r'历史(?:数据|明细|期间|月|出货|销售|金额|记录|业务)|跨月|前[一二三四五六七八九十\d]+个?月|上月|上期|往期|滚动|(?:年初|1月|一月|本年|当年).{0,20}(?:累计|至|到)|累计.{0,18}(?:至|到|月|年)|平均(?:出货|销售|收入|交易)',text) and
        not re.search(r'(?:不得|不使用|不读取|不纳入|排除|不保留|不含).{0,8}历史',text))


def _period_integrity_rule(quote):
    q=normalized(quote)
    return bool(re.search(r'本期|当期|本月|当月|核算期|当前期间|所选期间|currentperiod|currentmonth',q,re.I)
        and re.search(r'匹配|关联|对应|外键|身份|match|link|referential',q,re.I)
        and re.search(r'未|无|没有|找不到|必须|应当|不得|须|异常|问题|核验|校验|must|required|unmatched|missing',q,re.I)
        and not requires_history(q))


def _validate_relationship_scope_authority(name,ds,rel,scope,obligations,*,owner):
    contract(scope,required=('field','window','rules'),label='关联校验期间',owner=owner)
    field=scope['field'];rules=scope['rules']
    if field not in ds['fields'] or ds['fields'][field].get('kind') not in ('month','date') or scope['window']!='period' or not names(rules,'关联校验期间依据',owner) or not set(rules)<=set(rel['rules']):
        raise ProgramError('关联的当前期间限制必须是该关联真实日期字段、period及同一关联实际原文，不能为跳过缺失键任意缩小范围',owner=owner,kind='coverage',dataset=name)
    actual=[obligations.get(r,{}).get('quote','') for r in rules]
    opposite=[obligations[r]['quote'] for r in rel['rules'] if r in obligations and (requires_history(obligations[r]['quote']) or
        re.search(r'(?:所有|全部|每条|每笔|每行).{0,50}(?:必须|均须|都须|不得缺|须).{0,20}(?:匹配|对应|关联)',normalized(obligations[r]['quote'])) and not _period_integrity_rule(obligations[r]['quote']))]
    if not actual or not all(_period_integrity_rule(q) for q in actual) or opposite:
        raise ProgramError('原文没有明确把这条关联校验限定于本期，或另有全期/历史完整性要求；不能忽略实际失配记录',owner=owner,kind='coverage',dataset=name,rules=rules,details={'failure_code':'relationship_scope','actual_quotes':actual,'conflicting_quotes':opposite})


def normalize_relationship_scopes(datasets,obligations,*,owner='reference_mapping'):
    """Limit only a real period-specific FK check, never the historical rows.

    Normalize an independently reviewed explicit period-specific integrity
    obligation when the actual relationship already contains a unique date
    key.  All source records remain available for other calculation windows.
    """
    changes=[]
    for name,ds in datasets.items():
        for rel in ds.get('relationships',[]):
            if rel.get('scope') is not None:
                _validate_relationship_scope_authority(name,ds,rel,rel['scope'],obligations,owner=owner);continue
            if rel.get('cardinality') not in ('exactly_one','at_least_one'):continue
            dates=[f for f in rel.get('fields',[]) if ds.get('fields',{}).get(f,{}).get('kind') in ('month','date')]
            ids=[r for r in rel.get('rules',[]) if r in obligations and _period_integrity_rule(obligations[r]['quote'])]
            if len(dates)!=1 or not ids:continue
            scope={'field':dates[0],'window':'period','rules':ids}
            try:_validate_relationship_scope_authority(name,ds,rel,scope,obligations,owner=owner)
            except ProgramError:continue
            rel['scope']=scope;changes.append({'dataset':name,'target':rel['target'],'scope':scope,'actual_quotes':[obligations[r]['quote'] for r in ids]})
    return changes


def repair_authorized_source_window(catalog,candidate,error,obligations,*,period):
    """One reversible contract repair, only on an actual proven irrelevant row.

    No inference from the accounting month alone. If the batch contains a
    historical dependency, a human/model must distinguish the sources; this
    local repair never narrows it. The caller runs the whole validator and
    sends the changed candidate to independent review before acceptance.
    """
    from copy import deepcopy
    details=error.details;dataset=error.dataset;index=details.get('source_view');row=details.get('physical_row')
    ds=candidate.get('datasets',{}).get(dataset) if isinstance(candidate,dict) else None
    if (not isinstance(ds,dict) or type(index) is not int or type(row) is not int or error.kind not in ('data','material')
        or not isinstance(ds.get('sources'),list) or not 0<=index<len(ds['sources'])
        or any(requires_history(r.get('quote','')) for r in obligations.values())):return None
    source=ds['sources'][index]
    if source.get('row_scope') or source.get('unpivot'):return None
    fields=ds.get('fields',{});dates=[f for f,c in fields.items() if c.get('kind') in ('month','date') and f in source.get('columns',{})]
    if len(dates)!=1 or dates[0]==details.get('field'):return None
    field=dates[0];col=source['columns'][field];col=col.get('column') if isinstance(col,dict) else col
    try:
        from bonus_core.data.period import Period
        sheet=catalog.sheets[source['sheet']];ci=column_index_from_string(col);loc=f'{sheet.file}/{sheet.name}!{col}{row}'
        actual=convert_value(sheet.literal(row,ci,merge='group'),fields[field],location=loc)
        selected=Period.parse(period)
        if selected is None or selected.contains(actual) is not False:return None
        for rid in ds.get('rules',[]):
            if rid not in obligations:continue
            repaired=deepcopy(candidate);target=repaired['datasets'][dataset]['sources'][index]
            target['row_scope']={'field':field,'window':'period','rules':[rid]}
            try:
                validate_row_scope_authority({dataset:repaired['datasets'][dataset]},obligations,owner=error.owner)
                result,proof=read_datasets(catalog,{dataset:repaired['datasets'][dataset]},period=period,owner=error.owner)
            except (ProgramError,ChainError):continue
            excluded=proof[dataset]['excluded']
            if result[dataset].rows and any(x.get('source_view')==index and x.get('physical_row')==row and x.get('period_scope') for x in excluded):
                return repaired,{'dataset':dataset,'source_view':index,'row_period_location':loc,'actual_period':str(actual),
                    'selected_period':selected.label,'actual_scope_rule':{'id':rid,'quote':obligations[rid]['quote']},
                    'selected_rows':len(result[dataset].rows),'excluded_rows':len(excluded)}
    except (ProgramError,ChainError,ValueError,KeyError,TypeError,IndexError):return None
    return None


def _repair_column(catalog, candidate, error):
    """Propose a per-source override only for an exact, re-observed discrepancy."""
    from copy import deepcopy
    d = error.details
    if d.get('conflicting_headings') or d.get('incompatible_field'):
        return None
    try:
        name, view, field, column = error.dataset, d['source_view'], d['field'], d['physical_column']
        ds = candidate['datasets'][name]
        source, spec = ds['sources'][view], ds['fields'][field]
        sheet = catalog.sheet(source)
        if sheet.id != d['source_sheet']:
            return None
        target = deepcopy(candidate)
        patch = target['datasets'][name]['sources'][view]
        if field in source['columns']:
            bindings, key = patch['columns'], field
        elif field == source.get('unpivot', {}).get('value'):
            bindings = patch['unpivot']['columns']
            key = source_unpivot_columns(source).index(column)
        else:
            return None
        before = bindings[key]
        physical = before['column'] if isinstance(before, dict) else before
        unit = before['unit'] if isinstance(before, dict) else spec.get('unit', 'raw')
        if physical != column:
            return None
        index = column_index_from_string(column)
        evidence = _column_evidence(sheet, source, index, spec, unit)
        row = d['physical_row']
        if (not evidence or any(d.get(k) != v for k, v in evidence.items())
                or error.location != f'{sheet.file}/{sheet.name}!{column}{row}'
                or string(sheet.literal(row,index,display=True)) != d['actual_raw']):
            return None
        population = candidate.get('population') or {}
        if population.get('dataset') == name:
            limit = dict(field='column_unit', column_field=field, before=unit, after=evidence['required_unit'],
                         source=error.location, evidence=evidence)
            guard_repeated_unit_conversion([limit], {'population': dict(
                expr=population.get('where'), label='主表筛选条件')}, owner=error.owner)
        change = dict(column=column, unit=evidence['required_unit'])
        bindings[key] = change
        return target, dict(dataset=name, source_view=view, field=field, column=column,
                            source=error.location, before=before, after=change, **evidence)
    except ProgramError as exc:
        if exc.details.get('failure_code') == 'possible_double_scale':
            raise
        return None
    except (ChainError, KeyError, ValueError, TypeError, IndexError, AttributeError):
        return None


def validate_source_draft(catalog, obj, validator, *, stage, period, obligations, event, locked=False):
    """For the current independent review only. Archive validation stays strict."""
    fixed, pending = set(), []
    working = obj
    while True:
        try:
            result = validator(working)
        except ProgramError as exc:
            if exc.details.get('failure_code') == 'physical_column_unit':
                if locked:
                    raise
                proof = _repair_column(catalog, working, exc)
                label = 'actual_column_unit_repair'
                action = '只更正原表明示单位的这一列，其他来源不变。整份候选重新校验并提交独立复核。'
            else:
                proof = repair_authorized_source_window(catalog, working, exc, obligations, period=period)
                label = 'actual_source_window_repair'
                action = '仅按本批原文明示范围修复不属于本期的原始行读取，完整合同重验后仍进入独立复核。'
            if not proof:
                raise
            repaired, evidence = proof
            identity = (evidence['dataset'], evidence['source_view'], evidence.get('column'))
            if identity in fixed:
                raise
            fixed.add(identity)
            working = repaired
            pending.append((stage+'/'+label, dict(actual_counterexample=exc.diagnostic(),
                            actual_authorization=evidence, action=action)))
        else:
            if working is not obj:
                obj.clear()
                obj.update(working)
            for key, payload in pending:
                event(key, True, payload)
            return result


def _unpivot_shape(source,owner):
    if 'unpivot' not in source:return None,[]
    u=contract(source['unpivot'],required=('columns','label','value'),optional=('label_row','rules'),label='宽表展开',owner=owner)
    if (not isinstance(u['label'],str) or not u['label'] or not isinstance(u['value'],str) or not u['value']
            or not isinstance(u['columns'],list)):
        raise ProgramError('宽表展开的label与value必须为已声明字段ID字符串，columns必须为实际物理列数组；不支持在label内提交自定义解析器。月份标签由程序从实际表头及期间核验后转换。',
            owner=owner,kind='binding',details={'failure_code':'unpivot_shape','actual_unpivot':u})
    columns=source_unpivot_columns(source)
    if u['label']==u['value'] or not columns or any(not isinstance(c,str) or not re.fullmatch(r'[A-Z]{1,3}',c) for c in columns) or len(columns)!=len(set(columns)):
        raise ProgramError('宽表展开需要实际不重复的物理列、不同的标签字段与数值字段',owner=owner,kind='binding',details={'failure_code':'unpivot_shape','actual_unpivot':u})
    return u,columns


def validate_unpivot_shapes(datasets,*,owner):
    """Reject malformed model JSON before any normalizer hashes field IDs."""
    if not isinstance(datasets,dict):return
    for ds in datasets.values():
        if not isinstance(ds,dict) or not isinstance(ds.get('sources'),list):continue
        for src in ds['sources']:
            if isinstance(src,dict):_unpivot_shape(src,owner)


def _unpivot_view(sheet,source,fields,period,owner):
    u,columns=_unpivot_shape(source,owner)
    if u is None:return None,[]
    label,value=u['label'],u['value']
    if label not in fields or value not in fields:
        raise ProgramError('宽表展开需要实际不重复的物理列、不同的标签字段与数值字段',owner=owner,kind='binding')
    if 'label_row' in u and u['label_row'] not in sheet.header_indices(source):
        raise ProgramError('宽表标签必须来自实际选定的表头层，不能自行指定月份或类别',owner=owner,kind='binding')
    result=[];seen=set()
    for raw,col in zip(u['columns'],columns):
        if isinstance(raw,dict):
            contract(raw,required=('column','unit'),label='宽表单列单位',owner=owner)
            if raw['unit'] not in UNITS:raise ProgramError('宽表列单位无效',owner=owner)
        index=column_index_from_string(col)
        row=u.get('label_row',source['header_row'])
        actual=sheet.literal(row,index,display=True,merge='header') if 'label_row' in u else sheet.header_label(source,index,verify=True)
        loc=f'{sheet.file}/{sheet.name}!{col}{row}'
        if actual in (None,''):raise ProgramError(f'{loc} 宽表列缺实际表头',owner=owner,kind='binding',location=loc)
        if fields[label]['kind']=='month':
            heading=month_heading(actual)
            try:
                if not heading:raise ValueError('实际标题没有可识别的年月')
                converted=heading.value(period)
            except ValueError as exc:raise ProgramError(f'{loc}「{actual}」不能作为独立月份展开：{exc}',owner=owner,kind='binding',location=loc,
                details={'failure_code':'source_month_axis','actual_heading':str(actual),'expected_period':period}) from exc
        else:converted=convert_value(actual,fields[label],location=loc)
        if converted in seen:
            raise ProgramError(f'{loc} 宽表展开后的实际标签 {converted!r} 重复；须明确区分单位、层级或实际业务粒度',owner=owner,kind='duplicate',location=loc)
        seen.add(converted)
        result.append({'column':col,'index':index,'label':converted,'heading':string(actual),'header_source':loc,
                       'unit':raw.get('unit') if isinstance(raw,dict) else None})
    return u,result


def _source_row_scope(source,ds,fields,period,owner):
    """An explicit, rule-cited read window, not an implicit month filter.

    Historical datasets remain complete by default. A source-scoped window
    verifies its date first, then only materializes the selected row fields.
    The compiler separately proves the authority of the scope rule.
    """
    if 'row_scope' not in source:return None,None
    from bonus_core.data.period import Period
    scope=contract(source['row_scope'],required=('field','window','rules'),optional=('reason',),label='来源行期间范围',owner=owner)
    field=scope['field']
    if field not in fields or fields[field]['kind'] not in ('month','date') or scope['window'] not in ('period','year_to_date','to_date'):
        raise ProgramError('来源行范围必须使用真实日期/月字段和明确的期间窗口',owner=owner,kind='binding')
    if not names(scope['rules'],'来源行范围原文',owner) or not set(scope['rules'])<=set(ds['rules']):
        raise ProgramError('提前限定来源行必须有本数据集实际适用的范围原文，不能为了跳过异常擅自缩小历史数据',owner=owner,kind='coverage')
    selected=Period.parse(period)
    if selected is None:raise ProgramError('来源行范围需要真实核算期间',owner=owner,kind='binding')
    return scope,selected.window(scope['window'])


def _explicit_column_mentions(catalog,heading):
    """Literal source evidence that names a physical column, not a guessed alias."""
    label=normalized(heading);result=[]
    if not label:return result
    forms=(f'「{label}」',f'“{label}”',f'"{label}"',f'『{label}』',label+'列',label+'字段')
    for sid,block in catalog.blocks.items():
        for segment in re.split(r'[\n。；;]',block.get('active_text',block['text'])):
            text=normalized(segment)
            for form in forms:
                at=text.find(form)
                if at<0:continue
                prefix=text[max(0,at-22):at];suffix=text[at+len(form):at+len(form)+12]
                # Negative or excluded column references are not positive
                # evidence for retaining a binding.
                if re.search(r'未提供|没有|沒有|缺少|不存在|不使用|不用|无需读取|无须读取|忽略|不要使用|不得使用',prefix[-14:]):continue
                if not (form.endswith(('列','字段')) or re.search(r'列|字段',suffix) or re.search(r'(?:文件|表|明细|資料|数据).{0,14}(?:有|为|為|包含|提供|读取|讀取)',prefix)):continue
                result.append({'source_id':sid,'file':block['file'],'where':block['where'],'quote':segment.strip()[:350]})
                break
            if len(result)>=4:return result
    return result


def preserve_explicit_source_columns(catalog,before,after,*,owner):
    """A reviewer cannot erase real, explicitly named input by declaring absence.

    Semantic field names may be corrected. The actual named physical column
    must remain bound (possibly under a different semantic field), unless
    actual materials exclude it. This is checked only for a locally validated
    original binding and a revision turning that binding into physical absence.
    """
    if not isinstance(before,dict) or not isinstance(after,dict):return
    prior=before.get('datasets',{});current=after.get('datasets',{})
    if not isinstance(prior,dict) or not isinstance(current,dict):return
    def col(binding):return binding.get('column') if isinstance(binding,dict) else binding
    for name,old_ds in prior.items():
        new_ds=current.get(name)
        if not isinstance(old_ds,dict) or not isinstance(new_ds,dict):continue
        for old in old_ds.get('sources',[]):
            if not isinstance(old,dict):continue
            new_sources=[s for s in new_ds.get('sources',[]) if isinstance(s,dict) and (s.get('sheet'),s.get('header_row'))==(old.get('sheet'),old.get('header_row'))]
            if len(new_sources)!=1:continue
            new=new_sources[0];absent=new.get('absent_fields',{});new_cols=new.get('columns',{})
            if not isinstance(absent,dict) or not isinstance(new_cols,dict):continue
            retained={col(x) for x in new_cols.values() if isinstance(col(x),str)}
            for field,binding in old.get('columns',{}).items():
                physical=col(binding)
                if field not in absent or not isinstance(physical,str) or physical in retained:continue
                sheet=catalog.sheet(old);h=old['header_row'];index=column_index_from_string(physical)
                heading=string(sheet.literal(h,index,display=True))
                evidence=_explicit_column_mentions(catalog,heading)
                if not evidence:continue
                samples=[];seen=set()
                for row in range(h+1,len(sheet.rows)+1):
                    value=sheet.rows[row-1][index-1] if index<=len(sheet.rows[row-1]) else None
                    if value is None or value=='':continue
                    marker=(type(value).__name__,string(value))
                    if marker in seen:continue
                    seen.add(marker);samples.append({'row':row,'type':marker[0],'value':marker[1][:120]})
                    if len(samples)>=4:break
                proof=absent[field];rules=proof.get('rules',[]) if isinstance(proof,dict) else []
                raise ProgramError(f'{name}/{sheet.id}：复核把实际存在的原始列「{heading}」({physical}{h})改成缺列；原材料明确引用该列，新候选又未保留其物理值。混合文字和数字可用text保留原值，真实空单元格仍为空；不要将整列原始证据当成不存在。若需更正语义字段，请保留该实际列或提供原件明确排除依据。',
                                   owner=owner,kind='binding',dataset=name,location=f'{sheet.file}/{sheet.name}!{physical}{h}',rules=rules,
                                   details={'field':field,'physical_header':heading,'source_evidence':evidence,'actual_values':samples,'rejected_absence':proof})


def validate_dataset_container_shapes(specs,*,owner='scope_mapping'):
    """Check container/type contracts BEFORE cross-dataset optional proofs.

    A rejected archived model patch is untrusted input too. Optional source
    recognition must never traverse its malformed grain/field/source shapes
    and turn a recoverable candidate error into a Python exception.
    Physical values and key/grain correctness are still verified by the full
    reader after any actual current grain normalization.
    """
    if not isinstance(specs,dict):raise ProgramError('数据集合同须为对象，不能使用数组或说明文字',owner=owner,kind='contract')
    for name,ds in specs.items():
        contract(ds,required=('label','fields','sources','grain','rules'),optional=('relationships','purpose'),label=f'数据集 {name}',owner=owner)
        if not isinstance(ds['fields'],dict) or not ds['fields'] or any(not isinstance(k,str) or not isinstance(v,dict) for k,v in ds['fields'].items()):
            raise ProgramError(f'{name} fields必须是字段ID到字段合同对象的非空映射',owner=owner,kind='contract',dataset=name)
        grain=contract(ds['grain'],required=('kind','keys','duplicates'),optional=('rules',),label=f'{name} 数据粒度',owner=owner)
        for part, item in [('数据集',ds),('粒度',grain),*ds['fields'].items()]:
            ids=item.get('rules',[])
            if not isinstance(ids,list) or any(not isinstance(rid,str) or not rid.strip() for rid in ids):
                raise ProgramError(f'{name}/{part} 的 rules 必须是实际规则编号列表',owner=owner,kind='contract',dataset=name)
        if grain['kind'] not in ('detail','unique') or grain['duplicates'] not in ('error','identical') or not isinstance(grain['keys'],list) or any(not isinstance(k,str) for k in grain['keys']):
            raise ProgramError(f'{name} grain必须是包含kind、keys字符串列表及duplicates的合法粒度对象',owner=owner,kind='contract',dataset=name)
        if not isinstance(ds['sources'],list) or not ds['sources']:
            raise ProgramError(f'{name} sources必须是实际物理来源对象列表',owner=owner,kind='contract',dataset=name)
        for index,src in enumerate(ds['sources']):
            contract(src,required=('sheet','header_row','columns'),optional=('start_row','end_row','skip','constants','excluded_ranges','absent_fields','header_rows','unpivot','row_scope'),label=f'{name}/来源{index+1}',owner=owner)
            if type(src['header_row']) is not int or not isinstance(src['columns'],dict):
                raise ProgramError(f'{name}/来源{index+1}的header_row须为整数且columns须为实际字段到列的对象',owner=owner,kind='contract',dataset=name)
            for field,binding in src['columns'].items():
                col=binding.get('column') if isinstance(binding,dict) else binding
                if not isinstance(col,str) or not re.fullmatch(r'[A-Z]{1,3}',col):
                    raise ProgramError(f"{name}/{src['sheet']}.{field} 未提供有效物理列字母，请对照原件表头填写列号。",owner=owner,kind='binding',dataset=name)
            if any(not isinstance(src.get(k,{}),dict) for k in ('constants','absent_fields')) or any(not isinstance(src.get(k,[]),list) for k in ('skip','excluded_ranges')):
                raise ProgramError(f'{name}/来源{index+1}的常量、缺列、排除范围或筛选容器类型无效',owner=owner,kind='contract',dataset=name)
    return specs


def physical_skip_filters(sheet,source,*,owner='scope_mapping'):
    """One OR of physical row predicates for execution and review examples."""
    filters=[]
    for item in source.get('skip',[]):
        compound=isinstance(item,dict) and 'all_of' in item
        keys=('all_of','reason','rules') if compound else ('column','values','reason','rules')
        contract(item,required=keys,label=f'{sheet.file}/{sheet.name} 排除行',owner=owner)
        if not isinstance(item['reason'],str) or not item['reason'].strip():
            raise ProgramError(f'{sheet.file}/{sheet.name} 排除行缺少依据',owner=owner,kind='binding')
        names(item['rules'],'排除行的原文引用',owner,nonempty=compound)
        parts=item['all_of'] if compound else [item]
        if compound and (not isinstance(parts,list) or len(parts)<2):
            raise ProgramError('组合排除条件至少需要两个原文条件',owner=owner,kind='binding')
        conditions=[]
        for part in parts:
            if compound:
                contract(part,required=('column','values'),label='组合排除条件',owner=owner)
            column,values=part['column'],part['values']
            if (not isinstance(column,str) or not re.fullmatch('[A-Za-z]{1,3}',column)
                    or column_index_from_string(column)>len(sheet.rows[source['header_row']-1])
                    or not isinstance(values,list) or any(isinstance(v,(dict,list)) for v in values)):
                raise ProgramError(f'{sheet.file}/{sheet.name} 排除列或条件无效',owner=owner,kind='binding')
            conditions.append((column_index_from_string(column),{string(x) for x in values}))
        if compound:
            # A stored or model-edited object cannot smuggle in a second
            # predicate without an exact source instruction and real columns.
            from bonus_agent.rule_routing import literal_marker_groups
            headers=sheet.header_values(source)
            labels=[normalized(h) if h is not None else '' for h in headers]
            def matches(tests):
                return len(tests)==len(conditions) and all(
                    n<=len(labels) and labels[n-1]==normalized(h) and labels.count(normalized(h))==1 and vals=={v}
                    for (h,v),(n,vals) in zip(tests,conditions))
            if not any(matches(tests) for tests,_ in literal_marker_groups(item['reason'])):
                raise ProgramError(f'{sheet.file}/{sheet.name} 组合排除条件与实际表头或原文不一致',
                                   owner=owner,kind='binding',rules=item['rules'])
        filters.append((conditions,item['reason']))
    return filters


def physical_skip_reason(sheet,n,filters):
    """Read the same row, including vertical merges and missing tail cells."""
    width=len(sheet.rows[n-1])
    for tests,reason in filters:
        for index,values in tests:
            cell=sheet.literal(n,index,merge='group') if index<=width else None
            if string(cell) not in values:break
        else:return reason
    return None


def _column_evidence(sheet, source, index, field, unit):
    """Only the column's own headers can declare units for bare values."""
    from bonus_agent.adaptive_interval_evidence import physical_heading_unit
    from bonus_agent.adaptive_role_units import heading_unit
    if field['kind'] not in ('number', 'money', 'ratio'):
        return None
    headings = []
    for row in sheet.header_indices(source):
        if index > len(sheet.rows[row-1]):
            continue
        r, c = sheet.merge_anchor(row, index)
        if row != source['header_row'] and any(
                r == r1 and c == c1 and c1 != c2 for c1, r1, c2, _ in sheet.merges):
            continue  # A whole group caption can span amounts, rates and counts.
        text = string(sheet.literal(r, c, display=True))
        if not (declared := physical_heading_unit(text)):
            continue
        dimension = 'ratio' if heading_unit(text) else 'money'
        label = f'{get_column_letter(c)}{r}「{text}」'
        if (label, declared, dimension) not in headings:
            headings.append((label, declared, dimension))
    if not headings:
        return None
    declared, dimension = headings[-1][1:]
    conflict = len({h[1:] for h in headings}) > 1
    wrong_field = field['kind'] not in ('number', dimension)
    if not conflict and not wrong_field and unit == declared:
        return None
    return dict(required_unit=declared, actual_unit=unit, conflicting_headings=conflict,
                incompatible_field=wrong_field, actual_heading='、'.join(h[0] for h in headings))


def _check_column_evidence(evidence, cell, location, owner):
    if cell is None or cell == '':
        return
    try:
        actual = normalize_number(cell, unit=evidence['actual_unit'])
    except (ValueError, TypeError, ArithmeticError):
        return  # Standard typed conversion reports malformed data.
    if actual.explicit_unit:
        return  # The declared scale only applies to bare values.
    header = evidence['actual_heading']
    expected = normalize_number(cell, unit=evidence['required_unit']).value
    if evidence['conflicting_headings']:
        reason = '这列的表头给出了不同单位，请先核对原表。'
    elif evidence['incompatible_field']:
        reason = '这一列的金额与比例类型不匹配，请检查所选列和字段用途。'
    elif expected == actual.value:
        return
    else:
        reason = f'按表头应读为 {expected}，当前方案读成了 {actual.value}。请仅调整这张表的这一列。'
    raise ProgramError(f'{location} 原值为 {cell}，对应 {header}。{reason}', owner=owner,
        kind='binding', location=location, details=dict(evidence, failure_code='physical_column_unit',
            actual_raw=string(cell), actual_value=str(actual.value), required_value=str(expected)))


def read_datasets(catalog: Catalog, specs: dict, *, period, owner='scope_mapping'):
    """Build source-backed logical views, retaining actual physical evidence.

    Coverage is relative to the declared physical table, not every side note
    in a worksheet. Period windows and wide-column labels are resolved before
    value conversion. A real merged group label may be inherited, whereas
    a merged monetary value is never multiplied across rows.
    """
    validate_dataset_container_shapes(specs,owner=owner)
    normalize_dataset_source_identities(catalog,specs,owner=owner)
    result={};diagnostics={}
    for name,ds in specs.items():
        try:
            contract(ds,required=('label','fields','sources','grain','rules'),optional=('relationships','purpose'),label=f'数据集 {name}',owner=owner)
            if ds.get('purpose','business') not in ('business','lookup'):raise ProgramError(f'{name} 数据用途无效',owner=owner)
            fields=ds['fields']
            if not isinstance(fields,dict) or not fields:raise ProgramError(f'{name} 缺少语义字段',owner=owner)
            for f,sp in fields.items():_field_spec(sp,f,owner)
            grain=contract(ds['grain'],required=('kind','keys','duplicates'),optional=('rules',),label=f'{name} 数据粒度',owner=owner)
            grain={**grain,'rules':grain.get('rules',[])}
            names(grain['rules'],f'{name} 粒度规则引用',owner,nonempty=False)
            if grain['kind'] not in ('detail','unique') or grain['duplicates'] not in ('error','identical'):
                raise ProgramError(f'{name} 粒度必须声明明细或唯一对象，以及重复处理',owner=owner)
            keys=names(grain['keys'],f'{name} 粒度键',owner,nonempty=grain['kind']=='unique')
            if not set(keys)<=set(fields):raise ProgramError(f'{name} 粒度键不在字段合同中',owner=owner)
            if not isinstance(ds['sources'],list) or not ds['sources']:raise ProgramError(f'{name} 没有实际材料',owner=owner)
            nowhere={f for f in fields if all(isinstance(src,dict) and isinstance(src.get('absent_fields'),dict) and f in src['absent_fields'] for src in ds['sources'])}
            rows=[];seen_physical=set();seen_row_modes={};excluded=[];source_summary=[];seen_keys={}
            ranges_by_sheet=defaultdict(list);headers_by_sheet=defaultdict(set);outside_by_sheet=defaultdict(list)
            projected_by_sheet=defaultdict(set);unrelated={}
            for source_number,src in enumerate(ds['sources']):
                contract(src,required=('sheet','header_row','columns'),optional=('start_row','end_row','skip','constants','excluded_ranges','absent_fields','header_rows','unpivot','row_scope'),label=f'{name} 物理来源',owner=owner)
                sheet=catalog.sheet(src);h=src['header_row'];hrows=sheet.header_indices(src)
                cols=src['columns'];constants=src.get('constants',{});absent=src.get('absent_fields',{})
                if not all(isinstance(v,dict) for v in (cols,constants,absent)):raise ProgramError(f'{name}/{sheet.id} columns/constants/absent_fields 必须是对象',owner=owner)
                u,pivots=_unpivot_view(sheet,src,fields,period,owner)
                generated={u['label'],u['value']} if u else set()
                groups=[set(cols),set(constants),set(absent),generated]
                supplied=set().union(*groups);overlap={f for f in supplied if sum(f in g for g in groups)>1}
                if overlap or supplied!=set(fields):
                    missing=sorted(set(fields)-supplied);extra=sorted(supplied-set(fields))
                    raise ProgramError(f'{name}/{sheet.id} 语义字段绑定不完整：未绑定 {missing}，多余 {extra}，重复 {sorted(overlap)}。若本来源确实没有可空字段，需以 absent_fields 明确实际缺列证据，不能猜测映射或填0。',owner=owner,kind='contract',details={'missing_fields':missing,'extra_fields':extra,'overlap':sorted(overlap),'source':sheet.file+'/'+sheet.name})
                raw_cols={};units={}
                for f,c in cols.items():
                    if isinstance(c,dict):
                        contract(c,required=('column','unit'),label=f'{name}.{f} 列单位',owner=owner)
                        units[f]=c['unit'];c=c['column']
                        if units[f] not in UNITS:raise ProgramError(f'{name}.{f} 未知列单位',owner=owner)
                    raw_cols[f]=c
                sheet.validate({**src,'columns':raw_cols},tuple(raw_cols),allow_empty=True)
                indices={k:column_index_from_string(v) for k,v in raw_cols.items()}
                if set(indices.values())&{v['index'] for v in pivots}:raise ProgramError('宽表值列不能同时作为另一个普通字段重复读取',owner=owner,kind='binding')
                constant_values={};constant_locations={}
                headers={normalized(string(v)) for v in sheet.header_values(src) if string(v).strip()}
                for f,proof in absent.items():
                    contract(proof,required=('reason','rules'),label=f'{name}.{f} 来源缺列',owner=owner)
                    if not fields[f]['nullable'] or f in keys or not isinstance(proof['reason'],str) or not proof['reason'].strip():
                        raise ProgramError(f'{name}/{sheet.id} 缺失字段 {f} 必须可空、非粒度键并说明实际缺列证据；不能将待计算的派生指标伪装为物理缺列，应在公式节点由真实原始字段计算',owner=owner,kind='binding')
                    names(proof['rules'],f'{name}.{f} 缺列条款',owner,nonempty=False)
                    known={normalized(f),normalized(fields[f].get('label',f))}
                    for other in ds['sources']:
                        col=other.get('columns',{}).get(f)
                        if isinstance(col,dict):col=col.get('column')
                        if not col:continue
                        try:known.add(normalized(catalog.sheet(other).header_label(other,column_index_from_string(col))))
                        except (ChainError,ValueError,TypeError,KeyError):continue
                    if headers&known:raise ProgramError(f'{name}/{sheet.id} 声明缺列的 {f} 实际存在已知表头 {sorted(headers&known)}，必须真实绑定',owner=owner,kind='binding')
                    constant_values[f]=None;constant_locations[f]=f'{sheet.file}/{sheet.name}!{h}：来源未提供 {f}；{proof["reason"]}'
                from bonus_core.data.period import Period
                window=Period.parse(period)
                for f,source in constants.items():
                    if source=={'period':'month'}:
                        if window is None or window.months!=1:raise ProgramError('跨月核算不能把整个期间赋成一个月份常量；必须读取实际期间列或分月源',owner=owner,kind='binding')
                        constant_values[f]=convert_value(window.end.strftime('%Y%m'),fields[f],location=f'{name}.{f} 核算期')
                        constant_locations[f]='本版核算期间'
                    else:
                        try:literal,loc=read_literal(catalog,source)
                        except ProgramError as exc:
                            exc.owner=owner;exc.dataset=exc.dataset or name;exc.location=exc.location or f'{sheet.file}/{sheet.name}!{h}'
                            actual_headers={get_column_letter(i+1):str(v) for i,v in enumerate(sheet.header_values(src)) if v not in (None,'')}
                            relevant=list(dict.fromkeys([*raw_cols.values(),*(c for c,v in actual_headers.items() if isinstance(source,str) and normalized(v)==normalized(source)),*list(actual_headers)[:16]]))[:40]
                            exc.details={**exc.details,'failure_code':exc.details.get('failure_code','source_constant_binding'),
                                'source_view':source_number,'field':f,'source_sheet':sheet.id,'actual_constant':source,
                                'actual_header_row':h,'actual_physical_headers':{c:actual_headers[c] for c in relevant if c in actual_headers},
                                'actual_physical_header_count':len(actual_headers),
                                'actual_bound_columns':raw_cols,'actual_field_kind':fields[f].get('kind'),'actual_field_rule_ids':fields[f].get('rules',[]),
                                'reason':'该字段的常量必须有实际单元格或连续原文参照，原始字符串不是来源坐标；不能为了通过而虚构常量。若同一物理宽表已经绑定完整字段，不应重复创建衍生数据表。'}
                            raise
                        # A source-backed month header is different from a
                        # general date scalar. Resolve its year explicitly.
                        header_source=(isinstance(source,dict) and source.get('sheet')==sheet.id and source.get('row') in hrows and fields[f]['kind']=='month')
                        axis=month_heading(literal) if header_source else None
                        if axis:
                            try:literal=axis.value(window)
                            except ValueError as exc:raise ProgramError(f'{loc} 不是可唯一确定的月份：{exc}',owner=owner,kind='binding',location=loc) from exc
                        constant_values[f]=convert_value(literal,fields[f],location=loc)
                        constant_locations[f]=loc
                fixed_months={v for f,v in constant_values.items() if f in constants and fields[f]['kind']=='month' and v is not None}
                for f,i in indices.items():
                    heading=sheet.header_label(src,i,verify=True);hit=month_heading(heading)
                    if hit and len(fixed_months)==1:
                        loc=f'{sheet.file}/{sheet.name}!{get_column_letter(i)}{h}'
                        expected_month=next(iter(fixed_months))
                        try:actual=hit.value(window)
                        except ValueError as exc:
                            raise ProgramError(f'{loc}「{heading}」不能作为独立当月金额列：{exc}',owner=owner,kind='binding',location=loc,
                                details={'failure_code':'source_month_axis','actual_heading':str(heading),'expected_period':period}) from exc
                        if actual!=expected_month:
                            raise ProgramError(f'{loc}「{heading}」的月份与核算期间 {period} 不符（实际 {actual}，绑定月份 {expected_month}）',owner=owner,kind='binding',location=loc,
                                details={'failure_code':'source_month_axis','actual_heading':str(heading),'actual_month':actual,'expected_period':period})
                # Also accept the equivalent explicit single-column monthly
                # projections when a source contract binds more than one
                # disjoint month from the same physical wide row. The month
                # constant must cite the very header of its value column.
                projection=None
                if not u and sum(isinstance(v,dict) and v.get('sheet')==sheet.id for v in ds['sources'])>1 and len(fixed_months)==1:
                    witnesses=[]
                    for f,c in constants.items():
                        if fields[f]['kind']!='month' or not isinstance(c,dict) or c.get('sheet')!=sheet.id or c.get('row') not in hrows:continue
                        col=c.get('column')
                        col=get_column_letter(col) if type(col) is int else col
                        if isinstance(col,str) and col in raw_cols.values() and month_heading(sheet.literal(c['row'],column_index_from_string(col),merge='header')):
                            witnesses.append(col)
                    if len(set(witnesses))==1:projection=witnesses[0]
                scope,scope_window=_source_row_scope(src,ds,fields,period,owner)
                start=src.get('start_row',h+1);end=src.get('end_row',len(sheet.rows))
                if type(start) is not int or type(end) is not int or not h<start<=end+1 or end>len(sheet.rows):
                    raise ProgramError(f'{name}/{sheet.id} 物理范围 {start}..{end} 无效',owner=owner)
                ranges_by_sheet[sheet.id].append((start,end));headers_by_sheet[sheet.id].update(hrows)
                for section in src.get('excluded_ranges',[]):
                    contract(section,required=('start','end','reason','rules'),label=f'{name} 源外范围排除',owner=owner)
                    a,b=section['start'],section['end']
                    if type(a) is not int or type(b) is not int or not 1<=a<=b<=len(sheet.rows) or not section['reason']:
                        raise ProgramError(f'{name}/{sheet.id} 排除范围无效',owner=owner)
                    outside_by_sheet[sheet.id].append((a,b,section['reason'],source_number))
                skip=physical_skip_filters(sheet,src,owner=owner)
                used_columns=set(indices.values())|{v['index'] for v in pivots}|{i for tests,_ in skip for i,_ in tests}
                # The physical table rectangle includes intervening columns,
                # so incomplete real rows within the table are not silently
                # lost because a key/amount is blank.
                span=set(range(min(used_columns),max(used_columns)+1)) if used_columns else set()
                projected_by_sheet[sheet.id].update(span)
                prefix=f'{sheet.file}/{sheet.name}!'
                count=0;dupes=0;empty_rows=0;inheritance=[];scope_excluded=0
                bound = [*indices, *([u['label'], u['value']] if u else [])]
                constrained = [f for f in (*constant_values, *bound)
                               if fields[f].keys() & {'minimum', 'maximum', 'allowed'}]
                # Plan each physical column once per source. Never reuse the
                # literal, cell address or format of a previous observation.
                prefixes = {i: prefix + get_column_letter(i) for i in used_columns}
                displayed = {f for f in bound if fields[f]['kind'] in ('id','ratio','number','money')}
                inherited_fields = {f for f in indices if fields[f]['kind'] in ('text','id','month','date')} if sheet.merges else set()
                units_by_field = {f: units.get(f) or fields[f].get('unit','raw') for f in bound}
                months = {f: {} for f in bound if fields[f]['kind'] == 'month'}
                unit_checks = {}
                def raw_field(n,raw,f,pivot):
                    if f in constant_values:return constant_values[f],constant_locations[f],None
                    if u and f==u['label']:return pivot['label'],pivot['header_source'],None
                    is_pivot = u and f == u['value']
                    i = pivot['index'] if is_pivot else indices[f]
                    ar,ac = sheet.merge_anchor(n,i,group_only=True) if f in inherited_fields and i<=len(raw) else (n,i)
                    # Group merges are vertical, so ac is the original column.
                    loc = prefixes[ac] + str(ar)
                    try:
                        cell = sheet.literal(ar, ac, display=f in displayed) if i<=len(raw) else None
                        unit = (pivot['unit'] if is_pivot else None) or units_by_field[f]
                        if i not in unit_checks:
                            unit_checks[i]=_column_evidence(sheet,src,i,fields[f],unit)
                        if unit_checks[i]:
                            _check_column_evidence(unit_checks[i],cell,loc,owner)
                        # Month conversion is pure for a fixed field. Cache
                        # only successes for simple typed literals in this view.
                        if f in months and type(cell) in (str, int):
                            memo = months[f]
                            token = (type(cell), cell)
                            if token in memo:
                                val = memo[token]
                            else:
                                val = convert_value(cell,fields[f],location=loc,unit=unit)
                                if len(memo) < 128:
                                    memo[token] = val
                        else:
                            val = convert_value(cell,fields[f],location=loc,unit=unit)
                    except ProgramError as exc:
                        exc.owner=owner;exc.dataset=name
                        exc.details={**exc.details,'source_view':source_number,'source_sheet':sheet.id,'physical_row':n,
                            'physical_column':get_column_letter(i),'field':f,'expected_field_type':fields[f]['kind'],
                            'actual_header':string(sheet.header_label(src,i)),
                            'rule_refs':ds['rules'],'row_scope':scope,'actual_source_rows':[start,end]}
                        raise
                    inherited={'field':f,'from':loc,'to':prefix+get_column_letter(i)+str(n)} if (ar,ac)!=(n,i) else None
                    return val,loc,inherited
                for n in range(start,end+1):
                    raw=sheet.rows[n-1];row_where=f'{prefix}{n}'
                    if all(v in (None,'') for v in raw):empty_rows+=1;continue
                    if span and not any(i<=len(raw) and raw[i-1] not in (None,'') for i in span):
                        unrelated[row_where]={'where':row_where,'reason':'所绑定的真实表列范围内没有数据；表外其他原件内容仍保留'};continue
                    reason=physical_skip_reason(sheet,n,skip) if skip else None
                    for pivot in pivots or [None]:
                        physical_column=pivot['column'] if pivot else projection
                        where=prefix+(physical_column+str(n) if physical_column else str(n))
                        view_info={'source_view':source_number,'physical_row':n,'projection_column':physical_column} if physical_column or scope else {}
                        if reason:
                            excluded.append({'where':where,'reason':reason,**view_info});continue
                        preliminary={}
                        if scope:
                            f=scope['field'];v,loc,inh=raw_field(n,raw,f,pivot)
                            inside=scope_window.contains(v)
                            if inside is None:
                                raise ProgramError(f'{loc} 不能确定实际记录是否在授权来源期间 {scope_window.label} 内',owner=owner,kind='data',location=loc,
                                    details={'failure_code':'source_period_scope','field':f,'actual_value':str(v),'scope':scope})
                            if not inside:
                                scope_excluded+=1;excluded.append({'where':where,'reason':f'实际原文授权的来源期间范围之外：{v}',**view_info,
                                    'period_scope':dict(scope),'actual_period':str(v)});continue
                            preliminary[f]=(v,loc,inh)
                        physical=(sheet.id,n,physical_column)
                        row_id=(sheet.id,n);mode='cell' if physical_column else 'row'
                        if physical in seen_physical or row_id in seen_row_modes and seen_row_modes[row_id]!=mode:
                            label='同一物理值单元格' if physical_column else '同一物理行'
                            raise ProgramError(f'{name} {label}被多次导入：{where}',owner=owner,kind='duplicate',location=where)
                        seen_physical.add(physical);seen_row_modes[row_id]=mode
                        vals=dict(constant_values);locations=dict(constant_locations)
                        for f in bound:
                            v,loc,inh=preliminary[f] if f in preliminary else raw_field(n,raw,f,pivot)
                            vals[f]=v;locations[f]=loc
                            if inh:inheritance.append(inh)
                        for f in constrained:_check_value(vals[f],fields[f],locations[f],owner)
                        if keys:
                            key=tuple(vals[k] for k in keys)
                            if any(v is None or v=='' for v in key):raise ProgramError(f'{name} 数据粒度键存在空值 {key}：{where}',owner=owner,kind='data',location=where)
                            if key in seen_keys:
                                before=seen_keys[key]
                                if grain['duplicates']=='identical' and before.values==vals:
                                    dupes+=1;excluded.append({'where':where,'reason':'经明确声明的同键完全相同记录去重','first':before.source,**view_info});continue
                                raise ProgramError(f'{name} 数据粒度键 {key} 重复：{before.source} / {where}；不能猜测加总或去重。若真实材料是多条明细对应同一主对象，保留明细粒度并由population分组、公式节点聚合，不得声明已聚合唯一表',owner=owner,kind='duplicate',dataset=name,location=where,
                                                   details={'first':before.source,'second':where,'key':list(key),'first_values':before.values,'second_values':vals})
                        record=Record(vals,where,locations);rows.append(record);count+=1
                        if keys:seen_keys[key]=record
                summary={'sheet':sheet.id,'file':sheet.file,'name':sheet.name,'header_row':h,'range':[start,end],
                         'physical_rows':max(0,end-start+1),'included':count,'blank':empty_rows,'duplicate_identical':dupes,'columns':raw_cols,
                         'absent_fields':{f:{**proof,'source':constant_locations[f]} for f,proof in absent.items()}}
                if 'header_rows' in src:summary['header_rows']=hrows
                if u:summary['unpivot']={**u,'actual_columns':pivots}
                if projection:summary['cell_projection']=projection
                if scope:summary['row_scope']={**scope,'actual_window':scope_window.label,'excluded':scope_excluded}
                if (u or projection or scope) and constant_values:
                    summary['actual_constant_fields']={f:{'value':v,'source':constant_locations[f]} for f,v in constant_values.items()}
                if inheritance:summary['merged_group_inheritance']=inheritance
                source_summary.append(summary)
            if nowhere:raise ProgramError(f'{name} 字段 {sorted(nowhere)} 在所有来源均声明缺列，不能当作物理数据字段。若是业务派生指标，删除该物理字段，在后续公式节点由已有真实字段计算；若是实际必需输入，明确材料缺口。absent_fields仅用于部分来源真缺列。',owner=owner,kind='binding',dataset=name,details={'all_sources_absent':sorted(nowhere)})
            for sid,ranges in ranges_by_sheet.items():
                sheet=catalog.sheets[sid];start=min(headers_by_sheet[sid])+1;span=projected_by_sheet[sid]
                for n in range(start,len(sheet.rows)+1):
                    raw=sheet.rows[n-1]
                    if n in headers_by_sheet[sid] or all(x in (None,'') for x in raw):continue
                    covered=any(a<=n<=b for a,b in ranges);explicit=[(r,idx) for a,b,r,idx in outside_by_sheet[sid] if a<=n<=b]
                    where=f'{sheet.file}/{sheet.name}!{n}'
                    if covered and explicit:raise ProgramError(f'{name}/{sheet.id} 第{n}行同时被纳入和排除',owner=owner,kind='binding')
                    if not covered and not explicit:
                        if span and not any(i<=len(raw) and raw[i-1] not in (None,'') for i in span):
                            unrelated[where]={'where':where,'reason':'所绑定的真实表列范围内没有数据；表外其他原件内容仍保留'}
                            continue
                        raise ProgramError(f'{name} 未交代实际数据范围之外的非空行 {where}；必须绑定或明确排除依据',owner=owner,kind='coverage',dataset=name,location=where)
                    if explicit:
                        emitted=set()
                        for reason,idx in explicit:
                            selected=source_summary[idx];actual=(selected.get('unpivot') or {}).get('actual_columns',[])
                            projections=[c['column'] for c in actual] or [selected.get('cell_projection')]
                            for col in projections:
                                if col in emitted:continue
                                emitted.add(col)
                                excluded.append({'where':f'{sheet.file}/{sheet.name}!{col}{n}' if col else where,'reason':reason,
                                    **({'source_view':idx,'physical_row':n,'projection_column':col} if col else {})})
            result[name]=Dataset(fields,tuple(rows),tuple(ds['rules']))
            diagnostics[name]={'grain':grain,'sources':source_summary,'included':len(rows),'excluded':excluded,
                               'sample':[{'source':r.source,'values':r.values} for r in rows[:3]],
                               'null_counts':{k:sum(r.values[k] is None for r in rows) for k in fields}}
            if unrelated:diagnostics[name]['outside_projection_rows']=list(unrelated.values())
        except ChainError as exc:
            raise ProgramError(str(exc),owner=owner,dataset=name,kind='binding') from exc
        except ProgramError as exc:
            exc.dataset=exc.dataset or name;exc.owner=owner;raise
    return result,diagnostics


def read_literal(catalog,source):
    """Resolve a parameter from an actual table/sheet cell or exact quote."""
    if not isinstance(source,dict):raise ProgramError('参数必须指向原始单元格或规则原文')
    try:
        if 'table' in source:
            contract(source,required=('table','row','column'),optional=('line',),label='参数表坐标')
            t=catalog.table(source['table']);r,c=source['row'],source['column']
            raw,location=t.cell(r,c),t.location(r,c)
            if 'line' in source:
                from bonus_agent.adaptive_role_matrix import numeric_rate_line
                index=source['line'];lines=str(raw).splitlines()
                if type(index) is not int or not 1<=index<=len(lines):raise ProgramError(f'{location} 不存在实际比例分支行 {index}')
                part=numeric_rate_line(lines[index-1])
                if not part or not part['branch']:raise ProgramError(f'{location} 第{index}行不是明确数值及适用分支')
                return part['token'],f'{location}/第{index}行：{lines[index-1]}'
            return raw,location
        if 'sheet' in source:
            canonical_sheet_identity(catalog,source,owner='project_policy',path=('parameter','source','sheet'))
            contract(source,required=('sheet','row','column'),label='工作表参数坐标')
            s=catalog.sheet(source);r=source['row'];col=source['column']
            c=column_index_from_string(col) if isinstance(col,str) else col
            return s.literal(r,c,display=True),f'{s.file}/{s.name}!{get_column_letter(c)}{r}'
        if 'block' in source:
            contract(source,required=('block','quote','value'),label='原文参数')
            sid=source['block'];quote=source['quote'];value=source['value']
            if sid not in catalog.blocks or not isinstance(quote,str) or not quote.strip():raise ProgramError('参数缺少实际原文ID或引用')
            raw=catalog.blocks[sid];norm=normalized
            if norm(quote) not in norm(raw['text']):raise ProgramError(f'{sid} 引用不在提供的原文中')
            token=norm(value)
            # Never validate 1 by finding the character inside 10 or 0.1.
            if re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:%|‰|万|亿|万元|亿元|元)?',token):
                contains=bool(re.search(r'(?<![\d.])'+re.escape(token)+r'(?![\d.%％‰万亿元])',norm(quote)))
                if not contains:
                    # Decimal formatting is not a different source value:
                    # an exact complete token 8.00元 can prove the base
                    # amount 8. Do not match a digit inside 80/0.8, or erase
                    # a percent / scaled monetary unit when comparing them.
                    number=r'(?P<number>[+-]?(?:\d+(?:\.\d+)?|\.\d+))(?P<unit>万元|亿元|万|亿|元|%|‰)?'
                    wanted=re.fullmatch(number,token)
                    if wanted:
                        for actual in re.finditer(r'(?<![\d.])'+number+r'(?![\d.%‰万亿元])',norm(quote)):
                            units=(wanted['unit'],actual['unit'])
                            if D(wanted['number'])==D(actual['number']) and (units[0]==units[1] or units==(None,'元')):
                                contains=True;break
                # Explicit small Chinese numerals in count/precision phrases
                # are source values, not a model's conversion guess.
                cn={'零':0,'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9}
                if not contains and re.fullmatch(r'[0-9]',token):
                    contains=any(cn[m[1]]==int(token) for m in re.finditer(r'(?<![零一二两三四五六七八九十百千万亿])([零一二两三四五六七八九])(?=位小数|位人员|名员工|名人员|人|名|条记录|次|处)',norm(quote)))
                    contains=contains or int(token) in explicit_rounding_precisions(quote)
            else:contains=bool(token and token in norm(quote))
            if not contains:
                raise ProgramError(f'{sid} 所选参数 {value!r} 不在精确引用中',location=f'{raw["file"]}/{raw["where"]}',
                    details={'failure_code':'parameter_source','actual_source_quote':quote,'actual_source':raw['text'],'requested_value':value,'source_unit':sid})
            return value,f'{raw["file"]}/{raw["where"]}：{quote}'
    except (ChainError,ValueError) as exc:
        if isinstance(exc,ProgramError):raise
        raise ProgramError(str(exc)) from exc
    raise ProgramError('参数未指向 table、sheet 或 block')


def _check_parameter_unit(catalog, name, spec, value, location, owner):
    from bonus_agent.adaptive_interval_evidence import parameter_headings

    if spec["kind"] not in ("number", "ratio", "money"):
        return
    try:
        current = normalize_number(value, kind="number", unit=spec["unit"])
    except (ValueError, TypeError, ArithmeticError):
        return  # The typed converter below reports the original value and coordinate.
    if current.explicit_unit:
        return
    headers = parameter_headings(catalog, spec["source"])
    if not headers:
        return
    units = {item["unit"] for item in headers}
    captions = "、".join(f"{item['location']}「{item['label']}」" for item in headers)
    details = dict(failure_code="physical_parameter_unit", actual_raw=string(value),
                   headings=headers, actual_heading=captions, actual_unit=spec["unit"])
    if len(units) > 1:
        raise ProgramError(f"{location} 的原值是 {value}，行列标题分别为 {captions}，单位不一致，不能自动选取。",
                           owner=owner, kind="binding", metric=name, location=location, rules=spec["rules"],
                           details={**details, "conflicting_headings": True})
    required = units.pop()
    if required == spec["unit"]:
        return
    actual = convert_value(value, dict(kind=spec["kind"], unit=required, nullable=False), location=location)
    if actual != current.value:
        raise ProgramError(f"{location} 的原值是 {value}。按 {captions} 应读取为 {actual}，当前方案读成了 {current.value}。",
                           owner=owner, kind="binding", metric=name, location=location, rules=spec["rules"],
                           details={**details, "required_unit": required, "required_value": str(actual),
                                    "actual_value": str(current.value)})


def read_parameters(catalog,specs,*,owner='project_policy'):
    values={};proof={}
    if not isinstance(specs,dict):raise ProgramError('参数合同必须是对象',owner=owner)
    for name,p in specs.items():
        try:
            contract(p,required=('source','kind','unit','rules'),optional=('label',),label=f'参数 {name}',owner=owner)
            if 'label' in p and not isinstance(p['label'],str):raise ProgramError(f'参数 {name} label 只能为描述性文字',owner=owner)
            value,loc=read_literal(catalog,p['source'])
            if p['kind'] not in FIELD_KINDS or p['unit'] not in UNITS:raise ProgramError(f'{name} 参数类型/单位无效',owner=owner)
            _check_parameter_unit(catalog, name, p, value, loc, owner)
            values[name]=convert_value(value,{'kind':p['kind'],'unit':p['unit'],'nullable':False},location=loc)
            proof[name]={'source':loc,'raw':string(value),'value':values[name],'unit':p['unit'],'rules':p['rules']}
        except ProgramError as exc:exc.owner=owner;exc.metric=name;raise
    return values,proof


def guard_repeated_unit_conversion(changes, candidates, *, owner, available=None):
    """A proposed scale change must not silently stack with a matching formula.

    Inspect consumers of this exact input (or the value entering a threshold).
    An explicit, reviewed formula is never rewritten by this check.
    """
    from bonus_core.data.numeric import UNIT_SCALE, finite_decimal

    metrics = {**(available or {}), **candidates}

    def walk(node):
        seen = set()
        stack = [node]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            if not isinstance(item, dict):
                continue
            yield item
            stack.extend(item.values())
            ref = item.get("ref")
            if isinstance(ref, str) and ref not in seen and ref in metrics:
                seen.add(ref)
                stack.append(metrics[ref].get("expr"))

    def literal(value):
        if isinstance(value, dict) and set(value) == {'num'}:
            value = value['num']
        if isinstance(value, (int, float, str, D)) and not isinstance(value, bool):
            try:
                return finite_decimal(value)
            except (TypeError, ValueError, ArithmeticError):
                return None

    def scaled(node, factor):
        args = node.get("args")
        if not isinstance(args, list):
            return False
        if node.get("op") == "div" and len(args) == 2:
            return literal(args[1]) == 1 / factor
        if node.get("op") == "mul":
            return any(literal(x) == factor for x in args)
        return False

    for change in changes:
        field = change["field"]
        if field not in ("unit", "rate_unit", "bound_unit", "column_unit"):
            continue
        ratio = UNIT_SCALE[change["after"]] / UNIT_SCALE[change["before"]]
        key = change.get("parameter") or change.get("schedule") or change.get("column_field")

        def uses(node):
            if field == "column_unit":
                return node.get("field") == key
            if field == "unit":
                return node.get("param") == key
            tier = node.get("tier")
            if not isinstance(tier, dict):
                return False
            cases = tier.get("cases")
            return tier.get("schedule") == key or isinstance(cases, list) and any(
                isinstance(item, dict) and item.get("schedule") == key for item in cases)

        for mid, metric in candidates.items():
            # For a bound change, look for pre-scaled inputs to this lookup.
            # For a value change, look for an additional conversion downstream.
            for part in walk(metric.get("expr")):
                if field == "bound_unit":
                    if not uses(part):
                        continue
                    conflict = any(scaled(x, 1 / ratio) for x in walk(part["tier"].get("value")))
                else:
                    conflict = scaled(part, ratio) and any(uses(x) for x in walk(part))
                if conflict:
                    raise ProgramError(
                        f"{change['source']} 的单位需要从 {change['before']} 调整为 {change['after']}，"
                        f"但指标「{metric.get('label') or mid}」里已有相应的乘除。仅改单位可能重复换算。",
                        owner=owner, metric=mid, location=change["source"], kind="binding",
                        rules=metric.get("rules", ()), details=dict(failure_code="possible_double_scale",
                            binding=key, field=field, actual_unit=change["before"], required_unit=change["after"],
                            actual_heading=change["evidence"].get("actual_heading"), actual_expr=part,
                            action="按原件修正单位并核对相应的乘除。仅在制度另有明确规定时保留额外乘除，提交完整公式重新复核。"))


def repair_physical_bindings(catalog, fragment, *, owner, check_source=None, available=None):
    """Repair only the working candidate. Publish changes together after all checks."""
    from copy import deepcopy

    schedules = deepcopy(fragment["schedules"])
    repairs = repair_schedule_bindings(catalog, schedules, owner=owner, check_source=check_source)
    parameters = deepcopy(fragment["parameters"])
    for name, spec in parameters.items():
        try:
            read_parameters(catalog, {name: spec}, owner=owner)
        except ProgramError as exc:
            d = exc.details
            if d.get("failure_code") != "physical_parameter_unit" or not d.get("required_unit"):
                raise
            repairs.append(dict(parameter=name, field="unit", before=spec["unit"], after=d["required_unit"],
                                source=exc.location, evidence=d))
            spec["unit"] = d["required_unit"]
            read_parameters(catalog, {name: spec}, owner=owner)
    if repairs:
        guard_repeated_unit_conversion(repairs, fragment["metrics"], owner=owner, available=available)
        fragment.update(parameters=parameters, schedules=schedules)
    return repairs


def repair_schedule_bindings(catalog, schedules, *, owner, check_source=None):
    """Normalize a candidate only. Replay and approval always call the strict reader.

    Each edit needs a witness from the physical reader. Read the entire result
    again, and publish no edits if any part remains invalid or contradictory.
    """
    from copy import deepcopy

    proposals = {}
    changes = []
    for name, original in schedules.items():
        trial = deepcopy(original)
        changed = set()
        while True:
            try:
                read_schedules(catalog, {name: trial}, owner=owner)
                if check_source is not None:
                    check_source({name: trial})
            except ProgramError as exc:
                d = exc.details or {}
                if d.get("failure_code") == "physical_band_pair" and d.get("rate_order") and "bands" in trial:
                    field = "bands"
                    rates = [b["rate"] for b in trial[field]]
                    value = [{**b, "rate": rates[i]} for b, i in zip(trial[field], d["rate_order"], strict=True)]
                elif (d.get("failure_code") == "physical_rate_unit" and d.get("uniform_heading")
                      and d.get("unit_field") in ("rate_unit", "bound_unit")):
                    field, value = d["unit_field"], d["required_unit"]
                else:
                    raise
                if field in changed or value == trial[field]:
                    raise
                changes.append(dict(schedule=name, field=field, before=trial[field], after=value,
                                    source=exc.location, evidence=d))
                trial[field] = value
                changed.add(field)
            else:
                if changed:
                    proposals[name] = trial
                break
    for name, trial in proposals.items():
        schedules[name].update(trial)
    return changes


def read_schedules(catalog,specs,*,owner='project_policy'):
    result={};proof={}
    if not isinstance(specs,dict):raise ProgramError('阶梯表合同必须是对象',owner=owner)
    for name,s in specs.items():
        try:
            contract(s,required=('bound_unit','rate_unit','method','negative','below','includes','rules'),optional=('bands','layout','interpretation','endpoint_policy'),label=f'阶梯 {name}',owner=owner)
            if s['bound_unit'] not in UNITS or s['rate_unit'] not in UNITS or s['method'] not in ('whole','progressive') or s['negative'] not in ('signed','zero','error') or s['below'] not in ('first','zero','error'):
                raise ProgramError(f'{name} 阶梯计算、单位、负值或最低档口径未明确',owner=owner)
            raw_bands=s.get('bands')
            if 'layout' in s:
                if raw_bands is not None:raise ProgramError(f'{name} 阶梯不能同时声明bands和layout',owner=owner)
                layout=s['layout'];orientation=layout.get('orientation') if isinstance(layout,dict) else None
                common=('orientation',);source_keys=('table','sheet')
                if orientation=='rows':
                    contract(layout,required=common+('rows','band_column','rate_column'),optional=source_keys,label=f'{name} 纵向阶梯',owner=owner)
                elif orientation=='columns':
                    contract(layout,required=common+('columns','band_row','rate_row'),optional=source_keys,label=f'{name} 横向阶梯',owner=owner)
                else:raise ProgramError(f'{name} 未知阶梯表布局',owner=owner)
                source={k:layout[k] for k in source_keys if k in layout}
                if len(source)!=1:raise ProgramError(f'{name} layout 必须指向一个实际表',owner=owner)
                if 'sheet' in source:
                    canonical_sheet_identity(catalog,source,owner=owner,path=('schedules',name,'layout','sheet'))
                    layout['sheet']=source['sheet']
                if orientation=='rows':raw_bands=[{'label':{**source,'row':r,'column':layout['band_column']},'rate':{**source,'row':r,'column':layout['rate_column']}} for r in layout['rows']]
                else:raw_bands=[{'label':{**source,'row':layout['band_row'],'column':c},'rate':{**source,'row':layout['rate_row'],'column':c}} for c in layout['columns']]
            if not isinstance(raw_bands,list) or not raw_bands:raise ProgramError(f'{name} 没有实际参数格',owner=owner)
            from bonus_agent.adaptive_interval_evidence import band_headers, physical_heading_unit, wrong_bound_dimension
            cells = []
            for band in raw_bands:
                contract(band,required=('label','rate'),label=f'{name} 档位格',owner=owner)
                cells.append((*read_literal(catalog,band['label']), *read_literal(catalog,band['rate'])))
            heads = band_headers(catalog, raw_bands, cells, owner=owner, metric=name)
            units = [(physical_heading_unit(h), physical_heading_unit(v)) for h,v in heads]
            same_bound = len({u for u,_ in units}) == 1
            same_rate = len({u for _,u in units}) == 1
            bands=[];refs=[];intervals=[]
            for (label,loc1,raw,loc2),(bound_heading,rate_heading),(declared_bound,declared_rate) in zip(cells,heads,units,strict=True):
                rate=convert_value(raw,{'kind':'number','unit':s['rate_unit'],'nullable':False},location=loc2)
                if declared_rate:
                    actual=convert_value(raw,{'kind':'number','unit':declared_rate,'nullable':False},location=loc2)
                    if actual!=rate:raise ProgramError(f'{loc2} 的值列/行标题「{rate_heading}」明示单位与候选费率不一致。原值 {string(raw)} 应按 {actual} 计算，当前读成了 {rate}。',owner=owner,kind='binding',location=loc2,rules=s['rules'],
                        details={'failure_code':'physical_rate_unit','unit_field':'rate_unit','uniform_heading':same_rate,'actual_raw':string(raw),'actual_heading':str(rate_heading),'required_unit':declared_rate,'actual_unit':s['rate_unit'],'required_value':str(actual),'actual_value':str(rate)})
                if wrong_bound_dimension(label, declared_bound, s['bound_unit'], s.get('interpretation','intervals')):
                    raise ProgramError(f'{loc1} 的档位标题「{bound_heading}」明示单位与候选边界单位不一致',owner=owner,kind='binding',location=loc1,rules=s['rules'],
                        details={'failure_code':'physical_rate_unit','unit_field':'bound_unit','uniform_heading':same_bound,'actual_raw':string(label),'actual_heading':str(bound_heading),'required_unit':declared_bound,'actual_unit':s['bound_unit']})
                mode=s.get('interpretation','intervals')
                if mode=='intervals':
                    unit={'raw':'元','wan':'万','yi':'亿','percent':'%','permille':'‰'}[s['bound_unit']]
                    intervals.append(parse_interval(label,percent=s['bound_unit'] in ('percent','permille'),unit=unit))
                elif mode=='thresholds':
                    # Explicit lower-threshold schedules are not interval
                    # strings with the upper endpoint thrown away.
                    if not isinstance(label,(str,int,float,D)):raise ValueError('下限不是单个数值')
                    lo=convert_value(label,{'kind':'number','unit':s['bound_unit'],'nullable':False},location=loc1)
                    intervals.append(Interval(string(label),lo,None))
                else:raise ValueError(f'未知档位表含义 {mode}')
                bands.append(rate);refs.append({'label':string(label),'band_source':loc1,'rate_source':loc2,'raw_rate':string(raw),'rate':rate})
            includes=s['includes']
            if policy:=s.get('endpoint_policy'):
                from bonus_core.engine.intervals import resolve_inclusions
                contract(policy,required=('default_shared','rule_ids'),label=f'{name} 端点证明',owner=owner)
                ids=names(policy['rule_ids'],f'{name} 端点规则',owner)
                if type(policy['default_shared']) is not bool or not set(ids)<=set(s['rules']) or includes!=resolve_inclusions(intervals,includes,default_shared=policy['default_shared']):
                    raise ProgramError('实际阶梯端点未执行已绑定口径或缺少当前原文ID',owner=owner,kind='coverage',metric=name,rules=ids)
            if s.get('interpretation')=='thresholds':
                order=sorted(range(len(intervals)),key=lambda i:intervals[i].lower)
                bounds=[intervals[i].lower for i in order]
                if len(set(bounds))!=len(bounds) or len(includes)!=len(bounds) or any(type(x) is not bool for x in includes):raise ValueError('阈值重复或端点未完整声明')
            else:
                finite=[x.lower for x in intervals if x.lower is not None]
                start=min(finite) if finite and all(x.lower is not None for x in intervals) else D(0)
                if start>0 and s['below']=='first':raise ValueError('首档从正阈值开始，需要明确阈值以下是零还是不允许')
                order,bounds=ordered_intervals(intervals,includes,start=start)
            if s['method']=='progressive' and bounds[0]<0:raise ValueError('超额累进不能从负下限凭空累计金额')
            steps=tuple((lo,bands[i],inc) for lo,i,inc in zip(bounds,order,includes))
            evidence=tuple({**refs[i],'lower':lo,'inclusive':inc,'upper':intervals[i].upper} for lo,i,inc in zip(bounds,order,includes))
            unresolved=()
            if s['method']=='progressive' and not s.get('endpoint_policy') and s.get('interpretation','intervals')=='intervals':
                unresolved=tuple(bounds[j] for j in range(1,len(order)) if intervals[order[j]].include_lower is None and
                    intervals[order[j-1]].include_upper is None and bands[order[j-1]]!=bands[order[j]])
            result[name]=Schedule(steps,s['method'],s['negative'],s['below'],evidence,unresolved)
            proof[name]={'kind':'schedule','bands':evidence,'rules':s['rules'],'method':s['method'],'negative':s['negative'],'below':s['below']}
        except (ProgramError,ChainError,ValueError,TypeError) as exc:
            if isinstance(exc,ProgramError):exc.owner=owner;exc.metric=name;raise
            raise ProgramError(f'{name}：{exc}',owner=owner,metric=name,kind='contract') from exc
    return result,proof


def _identity_evidence(datasets, name, keys, target, target_keys, index, key):
    """Explain a failed ID join without ever changing a source ID or cardinality.

    Look for one differing component in the actual compound key. A proposed
    crosswalk has to work for every distinct input key, including values that
    already match. Semantics and source authority still require review.
    """
    def digits(value):
        if isinstance(value, str) and re.fullmatch('[0-9]+', value):
            return value.lstrip('0') or '0'
        return None

    for i, (local, remote) in enumerate(zip(keys, target_keys)):
        if (datasets[name].fields[local].get('kind') != 'id'
                or datasets[target].fields[remote].get('kind') != 'id'
                or digits(key[i]) is None):
            continue
        def substitute(k, value):
            return (*k[:i], value, *k[i+1:])
        similar = [k for k in index if digits(k[i]) == digits(key[i])
                   and k == substitute(key, k[i])]
        if not similar:
            continue
        population = {}
        for r in datasets[name].rows:
            population.setdefault(tuple(r.values[field] for field in keys), r.source)
        evidence = {'possible_format_difference': {
            'field':local, 'target_field':remote, 'reference_key':list(similar[0]),
            'reference_source':index[similar[0]][0]}, 'verified_paths':[]}
        message = (f' 原表字段 {local} 的“{key[i]}”与 {index[similar[0]][0]} '
                   f'字段 {remote} 的“{similar[0][i]}”仅前导零不同。')
        variants = {k[i] for k in population if digits(k[i]) == digits(key[i])}
        targets = {k[i] for k in index if digits(k[i]) == digits(key[i])}
        if len(variants) > 1 or len(targets) > 1 or len(index[similar[0]]) != 1:
            evidence['conflict'] = True
            return evidence, message + '同表存在多种写法或重复记录，合并可能造成身份冲突，请先核对唯一编号和对照依据。'
        codes = {k[i] for k in population}
        for dataset, table in datasets.items():
            if dataset in (name, target):
                continue
            # Restrict diagnostics to a two-ID relation. Never search
            # amounts, ratios, free-form names or arbitrary permutations.
            fields = [f for f, spec in table.fields.items() if spec.get('kind') == 'id']
            if len(fields) != 2:
                continue
            for a, b in (fields, fields[::-1]):
                cross = {}
                for row in table.rows:
                    value = row.values[a]
                    if value not in codes:
                        continue
                    mapped = row.values[b]
                    if (value in cross or not mapped or not value
                            or (mapped != value and (digits(value) is None or digits(value) != digits(mapped)))):
                        break
                    cross[value] = (mapped, row.source)
                else:
                    if (key[i] not in cross or len({v for v,_ in cross.values()}) != len(cross)
                            or substitute(key, cross[key[i]][0]) != similar[0]):
                        continue
                    missing = [k for k in population if k[i] not in cross or
                               len(index.get(substitute(k, cross[k[i]][0]), ())) != 1]
                    if missing:
                        previous = evidence.get('incomplete_path')
                        if not previous or len(missing) < previous['unmatched_keys']:
                            evidence['incomplete_path'] = dict(dataset=dataset,source_field=a,target_field=b,
                                unmatched_keys=len(missing),example=list(missing[0]),source=population[missing[0]])
                        continue
                    mapped, location = cross[key[i]]
                    evidence['verified_paths'].append(dict(dataset=dataset,source_field=a,target_field=b,
                        source=location,original=key[i],mapped=mapped,covered_keys=len(population)))
        paths = evidence['verified_paths']
        if len(paths) == 1:
            evidence.pop('incomplete_path', None)
            path = paths[0]
            return evidence, message + (f' 已找到对照表候选 {path["dataset"]}（{path["source"]}），'
                f'按 {path["source_field"]} 查 {path["target_field"]} 可唯一匹配全部 {len(population)} 组键。'
                '请依据原文核对用途，确认适用后先查对照表，再用返回的编号关联目标表，并保留其余匹配条件。')
        if not paths and (gap := evidence.get('incomplete_path')):
            return evidence, message + (f' 对照表候选 {gap["dataset"]} 能对应这一行，但仍有 {gap["unmatched_keys"]} 组键没有唯一匹配。'
                f'例如 {gap["source"]} 的 {gap["example"]}。请先核对制度中的剔除条件和关联范围，仍参与核算的记录必须补齐对照。')
        return evidence, message + '未找到唯一且完整的对照依据，请核对材料中的编码对照表或确认两种编号是否代表同一对象。不能直接去零合并。'
    return None, ''


def check_relationships(datasets,specs,*,period=None,allow_unbound=False,owner='reference_mapping'):
    result={}
    for name,ds in specs.items():
        for i,rel in enumerate(ds.get('relationships',[])):
            contract(rel,required=('fields','target','target_fields','cardinality','rules'),optional=('scope',),label=f'{name} 关联关系',owner=owner)
            target=rel['target'];keys=names(rel['fields'],f'{name} 外键',owner);target_keys=names(rel['target_fields'],f'{name} 目标键',owner)
            if len(keys)!=len(target_keys) or not set(keys)<=set(datasets[name].fields) or rel['cardinality'] not in ('exactly_one','at_least_one','optional_unique','optional_many'):
                raise ProgramError(f'{name} 关联关系键/匹配数量无效',owner=owner)
            if target not in datasets:
                if allow_unbound:continue
                raise ProgramError(f'{name} 关联目标 {target} 尚未绑定',owner=owner,dataset=target,kind='binding')
            if not set(target_keys)<=set(datasets[target].fields):raise ProgramError(f'{target} 缺少实际关联目标字段',owner=owner,dataset=target,kind='binding')
            # Each column has one declared kind after conversion. A boolean
            # column can only match another boolean, just as in query.eq.
            compatible = all((datasets[name].fields[a].get('kind') == 'bool') ==
                             (datasets[target].fields[b].get('kind') == 'bool')
                             for a, b in zip(keys, target_keys))
            index=defaultdict(list)
            if compatible:
                for row in datasets[target].rows:index[tuple(row.values[k] for k in target_keys)].append(row.source)
            matched=0;optional_missing=0;outside=0;window=None;scope=rel.get('scope')
            if scope is not None:
                from bonus_core.data.period import Period
                contract(scope,required=('field','window','rules'),label='关联校验期间',owner=owner)
                window=Period.parse(period)
                if window is None or scope['window']!='period' or datasets[name].fields.get(scope['field'],{}).get('kind') not in ('month','date'):
                    raise ProgramError('关联校验期间需要实际核算期间与真实日期字段',owner=owner,kind='binding',dataset=name)
            for row in datasets[name].rows:
                if window is not None:
                    inside=window.contains(row.values[scope['field']])
                    if inside is None:raise ProgramError(f'{row.source} 无法确定此行是否属于关联校验期间',owner=owner,kind='data',dataset=name,location=row.source,rules=scope['rules'])
                    if not inside:outside+=1;continue
                key=tuple(row.values[k] for k in keys);hits=index.get(key,[]) if not any(v is None or v=='' for v in key) else []
                n=len(hits);mode=rel['cardinality'];ok=n==1 if mode=='exactly_one' else n>=1 if mode=='at_least_one' else n<=1 if mode=='optional_unique' else True
                if not ok:
                    details = {'target':target,'key':list(key),'actual_matches':hits}
                    hint = ''
                    if not n and all(v not in (None,'') for v in key):
                        proof,hint = _identity_evidence(datasets,name,keys,target,target_keys,index,key)
                        if proof:details['identity_evidence'] = proof
                    raise ProgramError(f'{row.source} 关联 {target} 的键 {key} 实际匹配 {n} 行，不符合 {mode}。{hint}',
                                       owner=owner,dataset=name,location=row.source,kind='data',rules=rel['rules'],details=details)
                matched+=bool(n);optional_missing+=not n
            result[f'{name}:{i}']={'target':target,'matched':matched,'optional_missing':optional_missing,'cardinality':rel['cardinality'],'rules':rel['rules']}
            if scope:result[f'{name}:{i}']['scope']={**scope,'actual_period':window.label,'outside_scope':outside}
    return result


def compile_inputs(catalog, datasets, parameters, schedules, *, period, owner='scope_mapping',allow_unbound=False,owners=None):
    if owners:
        data={};diag={};values={};p={};tables={};t={}
        for name,s in datasets.items():
            d,q=read_datasets(catalog,{name:s},period=period,owner=owners.get('datasets',{}).get(name,owner));data.update(d);diag.update(q)
        for name,s in parameters.items():
            d,q=read_parameters(catalog,{name:s},owner=owners.get('parameters',{}).get(name,'project_policy'));values.update(d);p.update(q)
        for name,s in schedules.items():
            d,q=read_schedules(catalog,{name:s},owner=owners.get('schedules',{}).get(name,'project_policy'));tables.update(d);t.update(q)
    else:
        data,diag=read_datasets(catalog,datasets,period=period,owner=owner);values,p=read_parameters(catalog,parameters,owner=owner);tables,t=read_schedules(catalog,schedules,owner=owner)
    rels=check_relationships(data,datasets,period=period,allow_unbound=allow_unbound,owner='roster' if owner=='roster' else 'reference_mapping')
    for name,rep in rels.items():diag[name.split(':',1)[0]].setdefault('relationships',[]).append(rep)
    if set(values)&set(tables):raise ProgramError('参数与阶梯表ID重复')
    return Inputs(data,values,tables,{**p,**t},diag)
