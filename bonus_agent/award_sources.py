"""Source ledger and direct column adapters for calculation plans."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import re
from openpyxl.utils import column_index_from_string as index, get_column_letter as letter

from bonus_agent.recovery import fingerprint
from bonus_agent.commission_sources import ChainError
from bonus_core.data.table import to_date
from bonus_core.data.numeric import UNIT_SUFFIX, normalize_number, normalized_field_unit, scale_decimal
from bonus_core.engine.adaptive import Dataset, Inputs, ProgramError, Record, contract
from bonus_core.engine.award_plan import require


def clean(value):
    return re.sub(r'\s+', ' ', str(value if value is not None else '')).strip()


def delivery_evidence(ev):
    """Find explicit final-report instructions, including omitted source blocks.

    A mention of a person, a payment condition or an unselected option is
    insufficient. A matching clause challenges a plan, never builds one.
    Scope-specific answers outrank the request, then the underlying documents.
    """
    sources = (
        {key: value['answer'] for key, value in ev.answers.items()},
        {'request': ev.notes.get('text', '')},
        {key: text for key, text in ev.sources.items() if key not in ev.context},
    )
    for level, blocks in enumerate(sources):
        matches = {}
        for key, text in blocks.items():
            for sentence in re.split(r'[。；;！!\r\n]', str(text)):
                s = re.sub(r'\s+', '', sentence)
                if not s or re.search(r'[?？□☐]|是否|例如|示例|假设|另一个奖|其他奖项', s):
                    continue
                # Policies often describe later work for other teams. Only
                # challenge a plan on an explicit, staged reporting request.
                marker = re.search(r'(?:确认|审批|审核|核准)(?:总额|金额|通过|完成|无误|完毕){0,2}[以之]?后', s)
                if level == 2 and not marker:
                    continue
                clause = s[marker.end():] if marker else s
                for part in re.split(r'[，,、]', clause):
                    if not (re.search(r'每人|个人|人员|每位|按人|逐人', part)
                            and re.search(r'合计|金额|汇总|明细|报表|奖金|分配表', part)
                            and re.search(r'给出|输出|提供|列[出示]|生成|汇总|计算|出具|需要|无需', part)):
                        continue
                    if re.search(r'另案|另行|其他部门|另由|自行|酌情|可选|如需|若需', part):
                        continue
                    excluded = re.search(r'无需|不必|不用|不再|不需要|不要|不予|不(?:给出|输出|提供|列[出示]|生成|汇总|计算|出具)', part)
                    matches.setdefault('excluded' if excluded else 'required', dict(
                        source=key, location=ev.where.get(key, '本次核算要求'), quote=sentence.strip()))
        if matches:
            return matches
    return {}


def _read(source, row, col, *, display=False):
    if row > len(source.rows) or col > len(source.rows[row-1]):
        return None
    if hasattr(source,'literal'):
        return source.literal(row,col,display=display)
    return source.cell(row,col)


def _preview(source,row,col):
    try:
        v = _read(source,row,col,display=True)
        return '' if v is None else clean(str(v))[:140]
    except (ProgramError,ChainError):
        return '单元格需单独核验'


def _location(src, row, col=None):
    if hasattr(src,'literal'):
        return f'{src.file}/{src.name}!{(letter(col) if col else "")}{row}'
    return src.location(row,col or 1)


def _scalar(value, kind, unit=None):
    if value is None or (isinstance(value,str) and not value.strip()):
        return None
    if kind=='text':
        return clean(str(value))
    if kind=='mixed':
        try:
            return _scalar(value,'number',unit)
        except (InvalidOperation,ValueError):
            return clean(value)
    if kind=='date':
        return to_date(value)
    if isinstance(value,(bool,date)):
        raise ValueError('不是数字')
    raw=str(value).strip().replace('％','%')
    pct=raw.endswith(('%', '‰'))
    if unit and kind in ('mixed','number','percent'):
        if kind=='percent' and (unit!='percent' or raw.endswith('‰')):
            raise ValueError('只有百分比字段可按 percent 绑定')
        resolved=normalize_number(value,kind='ratio' if unit in ('percent','permille') else 'money',
                                  unit=unit,quotient_representation=True)
        if abs(resolved.value.adjusted())>100:
            raise ValueError('数值超界')
        return resolved.value
    if ',' in raw:
        if not re.fullmatch(r'[+-]?\d{1,3}(,\d{3})+(\.\d+)?[%‰]?',raw):
            raise ValueError('千分位格式无效')
        raw=raw.replace(',','')
    number=Decimal(raw[:-1] if pct else raw)
    if not number.is_finite() or abs(number.adjusted())>100:
        raise ValueError('数值超界')
    if kind=='percent' and not raw.endswith('%'):
        raise ValueError('percent 需要原表百分号或百分比格式，裸数请查证单位后选 number 或 percent_points')
    if kind=='percent_points' and pct:
        raise ValueError('字段已带比例单位，不能再次除以 100')
    if pct or kind=='percent_points':
        return scale_decimal(number,'permille' if raw.endswith('‰') else 'percent',quotient_representation=True)
    return number


def _binding_unit(heading, kind):
    from bonus_agent.adaptive_interval_evidence import physical_heading_unit
    if kind in ('text','date') or len(heading)>=140:
        return None  # a preview can end in the middle of a longer heading
    return physical_heading_unit(heading)


def attach_award_units(record):
    """Record source units on fresh drafts. The strict reader verifies each header."""
    from copy import deepcopy
    record=deepcopy(record)
    bindings=record.get('bindings')
    for spec in bindings.values() if isinstance(bindings,dict) else ():
        cols=spec.get('columns') if isinstance(spec,dict) else None
        for entry in cols.values() if isinstance(cols,dict) else ():
            if (isinstance(entry,list) and len(entry)==2 and isinstance(entry[0],str)
                    and entry[1] in ('number','mixed','percent')):
                unit=_binding_unit(clean(entry[0]),entry[1])
                if unit and unit!='raw':
                    entry.append(unit)
    return record


def bind(catalog, bindings):
    """Bind exactly the selected physical fields. No implicit row joins or fill-down."""
    require(isinstance(bindings,dict) and bindings,'缺少原表列绑定。',owner='scope_mapping')
    tables={**catalog.sheets, **{k:v for k,v in catalog.tables.items() if not v.sheet_name}}
    data={}
    diagnostics={}
    for sid,spec in bindings.items():
        require(sid in tables, f'来源 {sid} 不在本批材料中。',owner='scope_mapping')
        src=tables[sid]
        contract(spec,required=('header','columns'),label=f'{sid}列绑定',owner='scope_mapping')
        h,cols=spec['header'],spec['columns']
        require(type(h) is int and 1<=h<len(src.rows) and isinstance(cols,dict) and cols,
                f'{sid} 表头或列清单无效。',owner='scope_mapping')
        fields={'ROW':dict(kind='number',label='原始行号')}
        for col,binding in cols.items():
            require(isinstance(col,str) and re.fullmatch('[A-Z]{1,3}',col) and col!='ROW'
                    and isinstance(binding,list) and len(binding) in (2,3) and isinstance(binding[0],str)
                    and binding[1] in ('text','date','number','percent','percent_points','mixed'),
                    f'{sid}.{col} 需要 [原表头, text/date/number/percent/percent_points/mixed]。',owner='scope_mapping',table=sid,column=col)
            num=index(col)
            actual=_preview(src,h,num)
            require(actual and clean(binding[0])==actual,
                    f'{sid} 的 {col}{h} 实际表头为“{actual}”，与绑定的“{binding[0]}”不一致。',
                    owner='scope_mapping',column=col,actual=actual,table=sid)
            kind=binding[1]
            heading=_binding_unit(actual,kind)
            recorded=binding[2] if len(binding)==3 else None
            require((len(binding)==2 or (kind in ('number','mixed','percent')
                    and heading not in (None,'raw') and recorded==heading))
                    and (kind not in ('percent_points','percent') or heading in (None,'percent')),
                    f'{sid}.{col} 表头「{actual}」与选择的单位不符，请按原表核对类型。',
                    owner='scope_mapping',table=sid,column=col)
            fields[col]=dict(label=actual,kind=kind,index=num)
            if recorded:
                fields[col]['unit']=recorded
            elif kind in ('number','mixed','percent') and heading not in (None,'raw'):
                fields[col]['unverified_unit']=heading
        records=[]
        # A number or mixed binding can still receive percentages from the
        # original display or text. Infer no column unit from bare magnitudes.
        marked={}
        for n in range(h+1,len(src.rows)+1):
            if all(x is None or x=='' for x in src.rows[n-1]):
                continue
            values={'ROW':Decimal(n)}
            cells={}
            for col in cols:
                col_def=fields[col]
                j=col_def['index']
                loc=_location(src,n,j)
                # Use the same active numeric section and lossless unit as
                # parameter and dataset binding. Text never acquires a style's unit.
                kind=col_def['kind']
                v=_read(src,n,j,display=kind!='date')
                try:
                    values[col]=_scalar(v,kind,col_def.get('unit'))
                    # Keep a single actual source -> formula example, including
                    # cell-level overrides. Never reverse-engineer the raw cell.
                    if isinstance(values[col],Decimal) and values[col]:
                        if kind in ('number','mixed') and 'unit' not in col_def:
                            suffix=str(v).strip()[-1:].replace('％','%')
                            unit=UNIT_SUFFIX.get(suffix) if suffix in ('%', '‰') else None
                            if marked.setdefault(col,unit)!=unit:
                                marked[col]=None
                        if (('unit' in col_def or kind in ('percent','percent_points') or marked.get(col))
                                and 'unit_sample' not in col_def and len(str(v))<=100):
                            col_def['unit_sample']=dict(cell=loc,raw=str(v),normalized=str(values[col]))
                    if old:=col_def.get('unverified_unit'):
                        expected=_scalar(v,kind,old)
                        require(expected==values[col],
                                f'{loc} 的表头「{col_def["label"]}」明确了单位，旧方案读为 {values[col]}，按表头应为 {expected}。请重新绑定并复核。',
                                table=sid,column=col,owner='scope_mapping')
                except (InvalidOperation,ValueError,TypeError,OverflowError) as exc:
                    raise ProgramError(f'{loc}「{col_def["label"]}」的值 {str(v)[:60]!r} 不能按 {col_def["kind"]} 读取。{str(exc)[:120]}',
                                       dataset=sid,location=loc,owner='scope_mapping',kind='data',
                                       details={'column':col,'value':str(v)[:60]}) from exc
                cells[col]=loc
            records.append(Record(values,_location(src,n),cells))
        for col,unit in marked.items():
            if unit:
                fields[col]['unit']=unit
            else:
                fields[col].pop('unit_sample',None)
        data[sid]=Dataset(fields,tuple(records))
        diagnostics[sid]=dict(count=len(records),columns={c:{'blank':sum(r.values[c] is None for r in records),
            'distinct':len({r.values[c] for r in records if r.values[c] is not None})} for c in cols})
    return Inputs(data,diagnostics=diagnostics)


def normalized_units(inputs):
    """Column headings may describe the original unit, not the value in main_input."""
    return {f'{sid}.{col}':dict(header=field['label'],source_unit=unit,
                formula_unit='元' if unit in ('wan','yi') else '小数比例',
                **field.get('unit_sample',{}))
            for sid,dataset in inputs.datasets.items()
            for col,field in dataset.fields.items() if (unit:=normalized_field_unit(field)) not in (None,'raw')}


def binding_stats(inputs,main,keys):
    require(isinstance(main,str) and main in inputs.datasets, '必须指定已绑定的真实主表。',owner='scope_mapping')
    ds=inputs.datasets[main]
    require(isinstance(keys,list) and keys and all(isinstance(k,str) and k in ds.fields for k in keys),
            f'{main} 需要有效主键，比如逐行粒度可使用 ["ROW"]。',owner='scope_mapping')
    counts=Counter(tuple(r.values[k] for k in keys) for r in ds.rows)
    return dict(fields=inputs.diagnostics,main=main,keys=keys,rows=len(ds.rows),groups=len(counts),
                duplicate_groups=sum(n>1 for n in counts.values()),missing_keys=sum(v for k,v in counts.items() if None in k))


def grouping_fields(goal):
    """Require the calculation unit independently of the later physical key selection."""
    by=goal.get('group_by')
    require(isinstance(by,list) and by and all(isinstance(k,str) and k.strip() for k in by)
            and len(set(by))==len(by),
            '已选择先合并再计奖，但没有明确按哪些列分组，或列名重复。请按原文在 group_by 列出全部分组表头。'
            '例如同一人多笔先合并，填该人员编号列。多列共同决定一组时逐一列出。',stage='goal')
    return by


def _group_headers(catalog,main,h):
    source=catalog.sheets.get(main) or catalog.tables[main]
    return {letter(j):_preview(source,h,j) for j in range(1,len(source.rows[h-1])+1)}


def group_key_aliases(catalog,binding):
    """Translate a complete list of literal headers only after validating column bindings."""
    main,keys=binding['main'],binding['keys']
    if (not isinstance(main,str) or main not in binding['bindings'] or not isinstance(keys,list) or not keys
            or not all(isinstance(k,str) and k.strip() and not re.fullmatch('[A-Z]{1,3}',k) for k in keys)):
        return None
    table=binding['bindings'][main]
    headers=_group_headers(catalog,main,table['header'])
    resolved=[]
    for key in keys:
        matches=[col for col,label in headers.items() if key in (label,main+'.'+col)]
        if len(matches)!=1 or matches[0] not in table['columns'] or matches[0] in resolved:
            return None
        resolved.append(matches[0])
    return resolved


def grouping_columns(catalog,goal,binding,*,allow_extra=False):
    """Resolve against the whole header, including columns omitted by the author."""
    by=grouping_fields(goal)
    main,keys=binding['main'],binding['keys']
    selected=binding['bindings']
    require(isinstance(main,str) and main in selected and isinstance(keys,list) and keys and
            all(isinstance(k,str) and (k in selected[main]['columns'] or k=='ROW') for k in keys)
            and len(set(keys))==len(keys),
            '分组列必须是已绑定的主表列，且不能重复。keys 只填列字母，保留每个分组字段在 columns 中的绑定。',stage='binding')
    h=selected[main]['header']
    headers=_group_headers(catalog,main,h)
    expected={}
    for name in by:
        matches=[col for col,label in headers.items() if label==clean(name)]
        # A qualified coordinate disambiguates a repeated physical header.
        if not matches and name.startswith(main+'.'):
            col=name[len(main)+1:]
            if headers.get(col):matches=[col]
        require(len(matches)==1 and matches[0]!='ROW' and matches[0] not in expected,
                f'{main} 第 {h} 行的分组依据“{name}”没有唯一对应列。'
                '请核对主表和表头。重名时用表编号和实际列号指明，如 S1.C。',
                stage='goal',actual=[f'{main}.{k}' for k in matches],expected=name)
        expected[matches[0]]=headers[matches[0]]
    require(set(expected)==set(keys) or (allow_extra and set(expected)<set(keys)),
            '分组列与计奖依据不一致。实际用的是“'+'、'.join(headers.get(k,k) for k in keys)
            +'”，应按“'+'、'.join(expected.values())+'”合并。请核对缺列和多余列，避免把一组拆成多笔。',
            stage='binding',actual=keys,expected=expected)
    return {f'{main}.{col}':label for col,label in expected.items()}


def _native_rows(src):
    return [[_preview(src,n,j) for j in range(1,len(row)+1)] for n,row in enumerate(src.rows,1)]


class Evidence:
    """Index actual, case-local documents once. The ID is never the rule itself."""
    def __init__(self, catalog, state):
        self.catalog=catalog
        self.period=state['period']
        self.target=state.get('award_target','')
        self.scope=state.get('business_scope') or {}
        self.sources={}
        self.sheets={}
        self.tables={}
        self.answers={}
        self.notes=state.get('initial_instruction') or {}
        self.where={}
        self.refs=set()
        from bonus_agent.parsing.docs import md_table
        duplicates={(t.file, t.source_location or str(t.page), md_table(t.rows).strip())
                    for t in catalog.tables.values() if not t.sheet_name}
        for uid,u in catalog.blocks.items():
            loc=u['file']+' / '+u['where']
            if (u['file'],u['where'],u['text'].strip()) in duplicates:
                continue
            if (u.get('authority') or {}).get('kind')=='question_answer':
                continue
            self.sources[uid]=u['text']
            self.where[uid]=loc
        from bonus_agent.scope_decisions import closed_choice
        self.context={}
        for q in state.get('questions',[]):
            if q.get('decision_type')=='source_quality':continue
            if (not q.get('answer') or q.get('withdrawn') or q.get('scope_fingerprint')!=state.get('question_scope')
                    or not q.get('decision_key') or not any(e.get('ok') for e in q.get('evidence',()))):
                continue
            self.answers[q['id']]={'question':q['text'],'answer':q['answer'],
                                'sources':[e['file'] for e in q.get('evidence',()) if e.get('ok')]}
            self.where[q['id']]='本批财务确认 / '+q['id']
            decision=closed_choice(q,self.target,state.get('question_scope'))
            if decision and 'target' not in decision['relations']:
                match=[k for k,text in self.sources.items() if self.where[k]==decision['unit_location']
                       and clean(text)==clean(decision['quote'])]
                if len(match)==1:
                    self.context[match[0]]=q['id']
        for sid,s in catalog.sheets.items():
            if not s.rows:continue
            sample=range(1,min(4,len(s.rows))+1)
            cols=max(len(s.rows[i-1]) for i in sample)
            self.sheets[sid]=dict(file=s.file,sheet=s.name,rows=len(s.rows),
                head={letter(j):[_preview(s,i,j) for i in sample] for j in range(1,cols+1)})
            self.where[sid]=f'{s.file} / {s.name}'
        for tid,t in catalog.tables.items():
            if t.sheet_name:continue
            self.tables[tid]=dict(file=t.file,location=t.location(1,1),columns=[letter(j+1) for j in range(max(map(len,t.rows)))],
                                  rows=_native_rows(t))
            table=self.tables[tid]
            mixed=[]
            for j,col in enumerate(table['columns']):
                values=[r[j] for r in table['rows'][1:] if j<len(r) and r[j]]
                if (any(v.endswith(('%','％','‰')) and isinstance(_scalar(v,'mixed'),Decimal) for v in values)
                        and any(isinstance(_scalar(v,'mixed'),str) for v in values)):
                    mixed.append(col)
            if mixed:
                table['percent_with_text']=mixed
            self.where[tid]=t.location(1,1)
        self.refs=set(self.where)-set(self.context)
        self.key=fingerprint([self.target,self.period,self.scope,self.notes,state.get('files'),state.get('source_order'),
                              self.sources,self.where,self.answers,state.get('active_rules')])

    def outline(self):
        grouped=defaultdict(list)
        for k in self.sources:
            if k in self.context: continue
            grouped[self.where[k].split(' / ',1)[0]].append([k,self.where[k].split(' / ',1)[-1],self.sources[k]])
        return {'award':self.target,'period':self.period,'organization':self.scope,'request':self.notes,
                'documents':dict(grouped),'answers':self.answers,'excluded_by_answer':self.context,
                'sheets':{k:{'file':v['file'],'sheet':v['sheet'],'rows':v['rows'],
                            'headers':{c:x[0] for c,x in v['head'].items()}} for k,v in self.sheets.items()},
                'tables':{k:{**v,'rows':v['rows'][:2],'count':len(v['rows'])} for k,v in self.tables.items()}}

    def question_context(self, ids):
        """Keep a form answer with the nearby question it answers.

        The surrounding text is context only. Never promote options, examples
        or another document's paragraphs to financial decisions.
        """
        groups={}
        active={}
        selected=set(ids)
        for uid,text in self.sources.items():
            src=self.catalog.blocks[uid]
            file=src['file']
            position=str(src['where'])
            if not position.isdigit() or uid in self.context:
                continue
            line=int(position)
            text=text.strip()
            if text.endswith(('？','?')) and len(text)<=300:
                active[file]=(uid,line,{})
                continue
            if file not in active:
                continue
            question,start,notes=active[file]
            if not 0<line-start<=10 or re.match(r'^[一二三四五六七八九十]+、',text):
                active.pop(file)
                continue
            if uid in selected:
                section=groups.setdefault(question,dict(question=self.sources[question],
                    location=self.where[question],context=dict(notes),selected=[]))
                section['selected'].append(uid)
            elif (len(notes)<2 and 8<=len(text)<=350 and
                  not text.startswith(('☐','☑','□','☒'))):
                notes[uid]=text
        return groups

    def has_column(self,table,col):
        if not isinstance(table,str) or not isinstance(col,str) or not re.fullmatch('[A-Z]{1,3}',col):
            return False
        if table in self.tables:
            return col in self.tables[table]['columns']
        if table in self.sheets:
            j=index(col)
            return any(len(row)>=j and row[j-1] not in (None,'') for row in self.catalog.sheets[table].rows)
        return False

    def selected(self, ids):
        require(isinstance(ids,list) and all(isinstance(x,str) and x in self.refs for x in ids),
                '引用不存在，请检查这些编号 '+str([x for x in ids if x not in self.refs][:12] if isinstance(ids,list) and all(isinstance(x,str) for x in ids) else '') )
        return {k:self.sources.get(k,self.answers.get(k,self.tables.get(k,self.sheets.get(k)))) for k in ids}
