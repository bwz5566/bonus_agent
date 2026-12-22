"""Deterministic primary-scope repairs witnessed by actual physical bindings.

Bind primary filters, actual columns, monthly partitions and global physical
requirements here. Compilation and model-free replay share these gates.
Keep business choices in the source evidence and the final checks on the
actual rows, periods and grouping independent of the proposed amounts.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re

from collections import defaultdict
from openpyxl.utils import column_index_from_string, get_column_letter

from bonus_agent.adaptive_sources import convert_value
from bonus_agent.commission_sources import string
from bonus_agent.recovery import fingerprint
from bonus_agent.rule_routing import PHASES, explicit_primary_month_partitions, literal_marker_groups, normalized
from bonus_core.data.period import Period
from bonus_core.dsl.models import to_decimal
from bonus_core.engine.adaptive import Context, ProgramError, Record


def expression_fields(expr):
    if isinstance(expr,dict):
        if set(expr)=={'field'} and isinstance(expr['field'],str):return {expr['field']}
        return set().union(*(expression_fields(v) for v in expr.values()))
    if isinstance(expr,list):return set().union(*(expression_fields(v) for v in expr))
    return set()


def _local_predicate(expr):
    if isinstance(expr,dict):return not any(k in expr for k in ('query','agg','lookup','ref')) and all(_local_predicate(v) for v in expr.values())
    if isinstance(expr,list):return all(_local_predicate(v) for v in expr)
    return True


def _same_field_contract(a,b):
    return isinstance(a,dict) and isinstance(b,dict) and {k:v for k,v in a.items() if k not in ('rules','label')}=={k:v for k,v in b.items() if k not in ('rules','label')}


def normalize_primary_projection(scope,rules):
    """A key-only projection of the same raw rows is not an aggregate table.

    The repair is admitted only if the requested filter cannot execute on
    the chosen projection, and there is exactly one actual detail dataset
    with the same physical sources/ranges/filters and the same key bindings.
    A genuinely unique master, different source snapshot/relationship, or
    ambiguous alternative is never guessed or removed.
    """
    pop=scope.get('population',{});datasets=scope.get('datasets',{});chosen=pop.get('dataset') if isinstance(pop,dict) else None
    if not isinstance(datasets,dict) or not isinstance(chosen,str) or not all(isinstance(v,dict) for v in datasets.values()):return None
    alias=datasets.get(chosen)
    if not isinstance(alias,dict) or not isinstance(pop.get('keys'),list) or not _local_predicate(pop.get('where')):return None
    if not all(isinstance(x,str) for x in pop['keys']):return None
    if not {'label','fields','sources','grain','rules'}<=set(alias) or set(alias)-{'label','fields','sources','grain','rules','relationships','purpose'}:return None
    if alias.get('purpose','business')!='business' or not isinstance(alias.get('rules'),list) or not isinstance(pop.get('rules'),list):return None
    keys=set(pop['keys']);fields=alias.get('fields',{});needed=keys|expression_fields(pop.get('where'))
    if not isinstance(fields,dict) or not all(isinstance(v,dict) and isinstance(v.get('rules',[]),list) for v in fields.values()):return None
    if needed<=set(fields) or not keys<=set(fields) or alias.get('purpose')=='lookup' or alias.get('relationships'):return None
    grain=alias.get('grain',{})
    if not isinstance(grain,dict) or not {'kind','keys','duplicates'}<=set(grain) or set(grain)-{'kind','keys','duplicates','rules'} or grain.get('duplicates') not in ('error','identical'):return None
    grain_rules=grain.get('rules',[])
    if not isinstance(grain.get('keys'),list) or not all(isinstance(k,str) for k in grain['keys']) or not isinstance(grain_rules,list) or not all(isinstance(r,str) for r in grain_rules):return None
    if grain.get('kind')=='unique':
        if set(grain.get('keys',[]))!=keys or not grain_rules:return None
        # The original clauses must actually define grouping/identity, not
        # assert that each physical raw row is already unique.
        quotes=[str(rules.get(r,{}).get('quote','')) for r in grain_rules]
        if not all(q and re.search(r'组合|拼接|归为|归属|归类|项目编号|订单编号|合同编号|同一(?:项目|订单|合同|对象)|相同.{0,25}(?:项目|订单|合同|对象)',q)
                   and not re.search(r'原始.{0,25}(?:唯一|不得重复|不能重复)|物理.{0,25}(?:唯一|不得重复)|每行.{0,20}唯一',q) for q in quotes):return None
    elif grain.get('kind')!='detail':return None
    # An independent relationship may legitimately need the projection.
    if any(not isinstance(ds.get('relationships',[]),list) for ds in datasets.values()):return None
    if any(rel.get('dataset')==chosen or rel.get('target')==chosen or rel.get('from')==chosen or rel.get('to')==chosen
           for ds in datasets.values() for rel in (ds.get('relationships') or []) if isinstance(rel,dict)):return None
    def source_key(src):
        # Preserve all actual physical row constraints; only column
        # projections and per-nonshared absent-field evidence may differ.
        return fingerprint({k:v for k,v in src.items() if k not in ('columns','absent_fields')})
    def physical_sources(ds):
        srcs=ds.get('sources',[])
        if not isinstance(srcs,list) or not all(isinstance(s,dict) and isinstance(s.get('columns'),dict) and isinstance(s.get('absent_fields',{}),dict) for s in srcs):return {}
        v={source_key(s):s for s in srcs}
        return v if srcs and len(v)==len(srcs) else {}
    original=physical_sources(alias)
    if not original:return None
    matches=[]
    for ident,ds in datasets.items():
        if ident==chosen or not isinstance(ds.get('grain'),dict) or ds['grain'].get('kind')!='detail' or ds.get('purpose','business')!='business' or not isinstance(ds.get('rules'),list):continue
        dest_fields=ds.get('fields',{})
        if not isinstance(dest_fields,dict) or not (needed|set(fields))<=set(dest_fields) or not all(_same_field_contract(f,dest_fields[k]) and isinstance(dest_fields[k].get('rules',[]),list) for k,f in fields.items()):continue
        actual=physical_sources(ds)
        if not actual or set(actual)!=set(original):continue
        same=True
        for signature,s in original.items():
            t=actual[signature]
            for field in fields:
                if s.get('columns',{}).get(field)!=t.get('columns',{}).get(field) or s.get('absent_fields',{}).get(field)!=t.get('absent_fields',{}).get(field):same=False;break
            if not same:break
        if same:matches.append(ident)
    if len(matches)!=1:return None
    dest=matches[0];actual=datasets[dest]
    actual['rules']=list(dict.fromkeys(actual.get('rules',[])+alias.get('rules',[])))
    for key,f in fields.items():
        if f.get('rules'):actual['fields'][key]['rules']=list(dict.fromkeys(actual['fields'][key].get('rules',[])+f['rules']))
    pop['rules']=list(dict.fromkeys(pop.get('rules',[])+grain_rules));pop['dataset']=dest
    del datasets[chosen]
    return {'old_projection':chosen,'actual_detail_dataset':dest,'missing_filter_fields':sorted(needed-set(fields)),
        'physical_sources':[s.get('sheet') for s in alias['sources']],'key_fields':pop['keys'],'grouping_rules':grain_rules,
        'proof':'实际相同物理来源、行范围、筛选及全部共有字段绑定；真实明细包含所需过滤字段，按原主键由引擎分组，不生成伪聚合源。'}


def normalize_exact_numeric_predicates(expr,fields):
    """Canonicalize exact identities on non-null real numeric fields.

    x != -x iff x != 0; |x| != 0 iff x != 0. No sign restriction is
    introduced. Nullable/non-numeric fields and arbitrary algebra stay
    unchanged, so errors and different business predicates are not hidden.
    """
    def numeric_field(v):
        return isinstance(v,dict) and set(v)=={'field'} and isinstance(v['field'],str) and isinstance(fields.get(v['field']),dict) and fields[v['field']].get('kind') in ('number','money','ratio') and fields[v['field']].get('nullable') is False
    def literal_zero(v):
        try:
            if type(v) is bool:return False
            if isinstance(v,(int,float,Decimal)):return Decimal(str(v))==0
            if isinstance(v,dict) and set(v)=={'num'}:return Decimal(str(v['num']))==0
            if isinstance(v,dict) and set(v)=={'op','args'} and v.get('op') in ('neg','abs') and isinstance(v.get('args'),list) and len(v['args'])==1:return literal_zero(v['args'][0])
        except (InvalidOperation,ValueError,TypeError):pass
        return False
    def unary(v,op,operand):return isinstance(v,dict) and set(v)=={'op','args'} and v.get('op')==op and v.get('args')==[operand]
    def canonical_zero(op,f):return {'op':op,'args':[deepcopy(f),0]}
    def walk(v):
        if isinstance(v,list):return [walk(x) for x in v]
        if not isinstance(v,dict):return v
        if 'query' in v:return deepcopy(v)  # a different actual row scope
        result={k:walk(x) for k,x in v.items()}
        if set(result)!={'op','args'} or not isinstance(result['args'],list):return result
        op=result['op'];args=result['args']
        if op in ('eq','ne') and len(args)==2:
            for a,b in (args,args[::-1]):
                if numeric_field(a) and (literal_zero(b) or unary(b,'neg',a)):return canonical_zero(op,a)
                if isinstance(a,dict) and set(a)=={'op','args'} and a.get('op') in ('abs','neg') and isinstance(a['args'],list) and len(a['args'])==1 and numeric_field(a['args'][0]) and literal_zero(b):return canonical_zero(op,a['args'][0])
        if op=='not' and len(args)==1 and isinstance(args[0],dict) and set(args[0])=={'op','args'} and args[0].get('op') in ('eq','ne') and isinstance(args[0].get('args'),list):
            sub=args[0].get('args',[])
            if len(sub)==2 and numeric_field(sub[0]) and literal_zero(sub[1]):return canonical_zero('ne' if args[0]['op']=='eq' else 'eq',sub[0])
        if op in ('and','or'):
            # Pure predicate expressions with the same structure have the
            # same truth value; preserve short-circuit order for all others.
            seen=set();dedup=[]
            for a in args:
                h=fingerprint(a)
                if h not in seen:seen.add(h);dedup.append(a)
            if len(dedup)==1 and len(args)>1:return dedup[0]
            if len(dedup)==2:
                def signed(p):
                    if not isinstance(p,dict) or set(p)!={'op','args'} or p.get('op') not in ('lt','le','gt','ge') or not isinstance(p.get('args'),list) or len(p['args'])!=2:return None
                    a,b=p['args'];name=p['op']
                    if numeric_field(a) and literal_zero(b):return a,name
                    if numeric_field(b) and literal_zero(a):return b,{'lt':'gt','le':'ge','gt':'lt','ge':'le'}[name]
                    return None
                left,right=map(signed,dedup)
                if left and right and left[0]==right[0]:
                    if op=='or' and {left[1],right[1]}=={'lt','gt'}:return canonical_zero('ne',left[0])
                    if op=='and' and {left[1],right[1]}=={'le','ge'}:return canonical_zero('eq',left[0])
            result['args']=dedup
        return result
    result=walk(expr)
    return result,({'before':expr,'after':result,'proof':'非空数值字段的精确代数/布尔等价；不改变正、负、零值或其他实际参与条件。'} if result!=expr else None)


def _clean(quote):return re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')


def _zero(quote,markers):
    q=_clean(quote)
    if '|' in q:
        parts=q.split('|')
        if len(parts)!=2 or not re.fullmatch(r'(?:筛选|过滤|排除)(?:原始)?(?:数据|明细|记录)',parts[0]):return None
        q=parts[1]
    m=re.fullmatch(r'(?P<heading>[^|,;:。()]{1,36}?)(?:为|等于|=)0(?:元)?(?:的(?:行|记录|明细))?(?:\((?P<extra>[^()]*)\))?[,]?(?:不计算|不参与(?:核算|计算|统计)|不计入(?:核算|计算|统计)|排除|剔除)(?:[,]?(?:也)?不算作有出货的月份)?',q)
    if not m:return None
    if m['extra']:
        extra=re.fullmatch(r'包括([^"“「]+)为["“「]([^"”」]+)["”」]的(?:行|记录)',m['extra'])
        if not extra or (normalized(extra[1]),extra[2]) not in markers:return None
    return m['heading']


def _marker_error(sheet, src, rid, quote, message, *, columns=()):
    where = f"{sheet.file}/{sheet.name}!第{src['header_row']}行"
    raise ProgramError(f'{where}，{message}。请按原文核对每个条件的列名、取值以及“且”或“或”的关系。',
                       owner='scope_mapping', kind='binding', rules=[rid], location=where,
                       details={'failure_code':'source_marker_binding','actual_rule':quote,
                                'physical_columns':list(columns),'sheet':sheet.id})


def _resolve_marker_columns(sheet, src, tests, rid, quote):
    headers = sheet.header_values(src)
    hits = [[get_column_letter(i) for i,v in enumerate(headers,1)
             if v is not None and normalized(v)==normalized(heading)] for heading,_ in tests]
    if not any(hits):
        return ()
    for (heading,_),cols in zip(tests,hits):
        if len(cols)>1:
            _marker_error(sheet,src,rid,quote,f'「{heading}」同时对应 {"、".join(cols)} 列，不能擅自选择或全部排除',columns=cols)
        if not cols:
            _marker_error(sheet,src,rid,quote,f'只找到部分排除条件，缺少「{heading}」列')
    return tuple((cols[0],value) for cols,(_,value) in zip(hits,tests))


def _correct_partial_where(where, data, sources, witnesses, rules):
    """Remove only an isolated, provably mistranscribed component of AND.

    Keep valid NOT(A AND B), NOT A OR NOT B, period and other clauses intact.
    A global filter may only be repaired if the same physical clause is
    established on every source. Other possible authority needs rebinding.
    """
    if not any(witnesses):
        return where
    def partial(term):
        if not isinstance(term,dict) or set(term)!={'op','args'} or not isinstance(term['args'],list):
            return None
        op,args=term['op'],term['args']
        if op=='not' and len(args)==1 and isinstance(args[0],dict) and set(args[0])=={'op','args'} and args[0]['op']=='eq':
            op,args='ne',args[0]['args']
        if op!='ne' or not isinstance(args,list) or len(args)!=2:
            return None
        for ref,value in (args,args[::-1]):
            if not isinstance(ref,dict) or set(ref)!={'field'} or not isinstance(ref['field'],str) or not isinstance(value,str):
                continue
            field=ref['field']
            hits=set()
            for i,src in enumerate(sources):
                col=src['columns'].get(field)
                if isinstance(col,dict):col=col.get('column')
                for group in witnesses[i]:
                    if any(test['column']==col and test['values']==[value] for test in group['all_of']):
                        hits.add(i)
            if not hits:
                continue
            spec=data['fields'].get(field,{})
            if (len(hits)==len(sources) and len(rules)==1 and spec.get('kind')=='text'
                    and spec.get('normalize','trim')=='trim'):
                return True
            raise ProgramError(f'主表另有一条独立筛选会直接排除 {field} 为「{value}」的所有行。'
                               '原文要求同时满足多个条件，请保留组合排除，核实单列筛选有无另外的依据。',
                               owner='scope_mapping',kind='binding',rules=list(rules),
                               details={'failure_code':'source_marker_binding','actual_predicate':term,
                                        'field':field,'actual_rule_ids':list(rules)})
        return None
    drop=object()
    def visit(term):
        if isinstance(term,dict) and set(term)=={'op','args'} and term['op']=='and' and isinstance(term['args'],list):
            remaining=[t for child in term['args'] if (t:=visit(child)) is not drop]
            if not remaining and term["args"]:return drop
            if len(remaining)==1 and len(term['args'])>1:return remaining[0]
            return {'op':'and','args':remaining}
        return drop if partial(term) else term
    result=visit(where)
    return True if result is drop else result


def apply_literal_source_exclusions(catalog,scope,rules,*,period=None,changes=None):
    """Bind complete physical exclusions atomically on actual source sheets.

    A single extra flat skip is OR, so a compound instruction cannot be
    represented by appending another independent skip. Repair only a partial
    transcription citing that exact rule. Never change other source filters.
    """
    pop=scope['population']
    sources=scope['datasets'].get(pop['dataset'],{}).get('sources',[])
    original=[s.get('skip',[]) for s in sources]
    pending=deepcopy(original)
    applied=[]
    witnessed=[[] for _ in sources]
    for rid,rule in rules.items():
        if rule.get('phase')!='scope_mapping':
            continue
        quote=rule['quote']
        groups=literal_marker_groups(quote,period=period)
        if not groups:
            _reject_partial_marker(catalog,sources,pending,rid,quote)
            continue
        for tests,_ in groups:
            found=False
            for i,src in enumerate(sources):
                sheet=catalog.sheet(src)
                mapped=_resolve_marker_columns(sheet,src,tests,rid,quote)
                if not mapped:
                    continue
                found=True
                skips=pending[i]
                if len(mapped)==1:
                    col,value=mapped[0]
                    old=next((item for item in skips if isinstance(item,dict) and item.get('column')==col
                              and isinstance(item.get('values'),list) and value in item['values']),None)
                    if old is None:
                        skips.append({'column':col,'values':[value],'reason':quote,'rules':[rid]})
                    elif isinstance(old.get('rules'),list) and all(isinstance(k,str) for k in old['rules']):
                        old['rules']=list(dict.fromkeys([*old['rules'],rid]))
                    continue
                group={'all_of':[{'column':col,'values':[value]} for col,value in mapped],
                       'reason':quote,'rules':[rid]}
                witnessed[i].append(group)
                for item in list(skips):
                    if not isinstance(item,dict) or 'all_of' in item:
                        continue
                    refs=item.get('rules',[])
                    values=item.get('values')
                    if not isinstance(refs,list) or not isinstance(values,list):
                        _marker_error(sheet,src,rid,quote,'排除条件或其规则引用缺少有效列表')
                    overlaps=any((item.get('column'),string(v)) in mapped for v in values)
                    if not overlaps and refs==[rid] and len(groups)==1:
                        _marker_error(sheet,src,rid,quote,'候选排除的列或值与所引用的原文不同')
                    if not overlaps or (refs and rid not in refs):
                        continue
                    if ((refs!=[rid] and not (not refs and item.get('reason')==quote))
                            or len(groups)!=1 or len(values)!=1):
                        _marker_error(sheet,src,rid,quote,'候选筛选把部分条件单独排除，还有其他依据或值需要核实')
                    skips.remove(item)
                if group not in skips:
                    skips.append(group)
            if not found:
                names='、'.join(f'「{h}」' for h,_ in tests)
                raise ProgramError(f'原文明确按 {names} 筛选，但在主表找不到对应的列。请核对原文范围和表头。',
                                   owner='scope_mapping',kind='binding',rules=[rid],details={'actual_rule':quote})
            applied.append(rid)
    for i,src in enumerate(sources):
        for item in pending[i]:
            if isinstance(item,dict) and 'all_of' in item and item not in witnessed[i]:
                raise ProgramError('组合排除条件与本轮原文或物理列不符，需重新按现有表头绑定。',
                                   owner='scope_mapping',kind='binding',details={'sheet':src['sheet']})
    corrected=_correct_partial_where(pop.get('where'),scope['datasets'][pop['dataset']],sources,witnessed,rules)
    where_changed=corrected!=pop.get('where')
    if changes is not None and (where_changed or original!=pending):
        def snapshot(items):
            return [{k:deepcopy(v) for k,v in it.items() if k in ('column','values','all_of','rules')}
                    for it in items if isinstance(it,dict)]
        bindings=[]
        for i,src in enumerate(sources):
            if pending[i]==original[i] and not (where_changed and witnessed[i]):continue
            sheet=catalog.sheet(src)
            bindings.append({'location':f"{sheet.file}/{sheet.name}!第{src['header_row']}行",
                             'before':snapshot(original[i]),'after':snapshot(pending[i])})
        changes.append({'kind':'literal_exclusion_binding','sources':bindings,'where_repaired':where_changed,
                        'source_rules':{rid:rules[rid]['quote'] for rid in dict.fromkeys(applied)},
                        'reason':('已按组合条件核对，只有同一行同时满足全部条件才按该条排除。'
                                  if where_changed or any(witnessed) else '已按原文核对表头和排除标记。')})
    if where_changed:
        pop['where']=corrected
    for i,src in enumerate(sources):
        if original[i]!=pending[i]:
            src['skip']=pending[i]
    pop['rules']=list(dict.fromkeys(pop['rules']+applied))
    return applied


def _reject_partial_marker(catalog,sources,pending,rid,quote):
    """Do not revive the old lossy interpretation from an archived draft."""
    if '「' not in quote or not re.search(r'不参与|不纳入|排除|剔除',quote):
        return
    from bonus_agent.rule_routing import _MARKER_ATOM
    pairs=[(normalized(m[1]),m[2].strip()) for m in _MARKER_ATOM.finditer(quote)]
    if not pairs:return
    for src,skips in zip(sources,pending):
        for item in skips:
            if not isinstance(item,dict) or not isinstance(item.get('rules'),list) or rid not in item['rules']:
                continue
            if not isinstance(item.get('values'),list) or not re.fullmatch('[A-Z]{1,3}',str(item.get('column',''))):
                continue
            sheet=catalog.sheet(src)
            label=normalized(sheet.header_label(src,column_index_from_string(item['column'])))
            if any((label,string(v)) in pairs for v in item['values']):
                _marker_error(sheet,src,rid,quote,f"候选按 {item['column']} 列的一个标记删除整行，但原文还有范围、条件或例外，须用完整筛选表达式")


def validate_primary_source_month_partitions(catalog,scope,obligations):
    """Check literal source-file month partitions on all actual physical rows.

    The check is on source provenance, not a project-level field expression.
    Legitimate population markers still exclude rows later; those raw rows
    also participate in checking the original files' declared month ranges.
    """
    rules={rid:p for rid,r in obligations.items() if (p:=explicit_primary_month_partitions(r['quote'])) and not r.get('formula')}
    if not rules:return {}
    pop=scope['population'];name=pop['dataset'];ds=scope['datasets'][name]
    months=[k for k in pop.get('keys',[]) if ds['fields'].get(k,{}).get('kind')=='month']
    if not months:months=[k for k,v in ds['fields'].items() if v.get('kind')=='month']
    if len(months)!=1:raise ProgramError('原文明确文件月段互斥，需要一个实际物理月份字段；不能用项目金额或文件名代替',owner='scope_mapping',kind='binding',rules=list(rules))
    field=months[0];by_sheet=defaultdict(list)
    for src in ds['sources']:by_sheet[src['sheet']].append(src)
    files=defaultdict(lambda:{'months':set(),'rows':0,'sheets':[]})
    for sid,sources in by_sheet.items():
        sheet=catalog.sheets[sid];columns={v if isinstance(v,str) else v.get('column') if isinstance(v,dict) else None for src in sources for v in [src.get('columns',{}).get(field)]}
        if len(columns)!=1 or None in columns:raise ProgramError(f'{sheet.file}/{sheet.name} 的实际月份列未唯一绑定，无法验证明示的文件月段',owner='scope_mapping',kind='binding',dataset=name,rules=list(rules))
        col=column_index_from_string(next(iter(columns)));headers={src['header_row'] for src in sources};actual=files[sheet.file];actual['sheets'].append(sid)
        for n in range(min(headers)+1,len(sheet.rows)+1):
            if n in headers or all(v in (None,'') for v in sheet.rows[n-1]):continue
            where=f'{sheet.file}/{sheet.name}!{get_column_letter(col)}{n}'
            value=convert_value(sheet.literal(n,col),ds['fields'][field],location=where)
            if not isinstance(value,str) or not re.fullmatch(r'\d{4}(?:0[1-9]|1[0-2])',value):raise ProgramError('文件月段检查需要真实年月值',owner='scope_mapping',kind='data',location=where,rules=list(rules))
            actual['months'].add(value);actual['rows']+=1
    result={}
    for rid,declared in rules.items():
        assignments={};observed={};used=set()
        for file,actual in files.items():
            values=actual['months'];numbers={int(v[-2:]) for v in values};matches=[i for i,p in enumerate(declared) if numbers and numbers<=set(p)]
            overlaps={v:observed[v] for v in values if v in observed}
            if len(matches)!=1 or matches[0] in used or overlaps:
                raise ProgramError(f'{file} 实际月份 {sorted(values)} 不满足原文明示互斥文件月段 {declared}',owner='scope_mapping',kind='data',dataset=name,rules=[rid],details={'file':file,'actual_months':sorted(values),'matching_partitions':matches,'actual_overlaps':overlaps,'declared_partitions':declared})
            used.add(matches[0]);observed.update({v:file for v in values});assignments[file]={'months':sorted(values),'raw_rows':actual['rows'],'sheets':actual['sheets'],'declared_months':declared[matches[0]]}
        if len(used)!=len(declared):raise ProgramError('原文明示的文件月段没有全部物理来源对应',owner='scope_mapping',kind='coverage',dataset=name,rules=[rid],details={'declared_partitions':declared,'actual_files':assignments})
        result[rid]={'field':field,'dataset':name,'declared_partitions':declared,'actual_files':assignments,'quote':obligations[rid]['quote']}
    return result


def normalize_full_period_population(scope,rules,period):
    """A selected multi-month period is not an alias for its final month.

    Repair only the exact wrong relative-month comparison on the physical
    primary month, with an actual full-period source witness. Never widen a
    real 'last month only' business filter or guess a missing time policy.
    """
    window=Period.parse(period);population=scope['population']
    if window is None or window.months<=1:return []
    if not isinstance(population,dict) or 'where' not in population or not isinstance(population.get('keys'),list):return []
    fields=scope['datasets'].get(population.get('dataset'),{}).get('fields',{})
    month_keys=[k for k in population['keys'] if fields.get(k,{}).get('kind')=='month']
    if len(month_keys)!=1:return []
    field=month_keys[0];old={'op':'eq','args':[{'field':field},{'period':'month'}]};guard={'op':'in_period','args':[{'field':field}]}
    reverse={'op':'eq','args':list(reversed(old['args']))}
    def wrong_terms(node):
        if node==old or node==reverse:return True
        return isinstance(node,dict) and node.get('op')=='and' and isinstance(node.get('args'),list) and any(wrong_terms(x) for x in node['args'])
    if not wrong_terms(population['where']):return []
    full={};last={}
    for rid,r in rules.items():
        quote=r.get('quote','');q=normalized(quote)
        if (re.search(r'(?:仅|只)(?:在)?(?:本|本次|当前|所选|整个)核算(?:期间|期)(?:内|的)?[^。；;]{0,25}(?:交易|订单|项目|记录|明细|业务)[^。；;]{0,20}(?:参与|纳入|计入|核算)',q)
                or re.search(r'(?:本次|整个|所选|完整)核算(?:期间|期)(?:内|的)?(?:全部|所有|全量)[^。；;]{0,22}(?:交易|订单|项目|记录|明细|业务)',q)):
            full[rid]=quote
        if re.search(r'(?:仅|只)(?:计入|核算|纳入|保留|计算|取)?(?:核算期间的?|本期的?)?(?:最后(?:一个)?月|末月|期末月份|核算期末月)',q):last[rid]=quote
    if last and not full:return []
    if not full or last:
        raise ProgramError(f'本案实际选择多个核算月份 {window.label}，但主集合按最后一个月 {window.end:%Y%m} 过滤，其他月份会被遗漏。需要用实际制度确认是完整所选期间还是明确只计算末月。',owner='scope_mapping',kind='coverage',rules=list(full)+list(last),
            details={'failure_code':'population_period_scope','actual_period':window.label,'last_month':window.end.strftime('%Y%m'),'actual_expression':population['where'],
                     'required_full_period_witness':full,'explicit_last_month_witness':last,'month_field':field})
    def replace(node):
        if node==old or node==reverse:return deepcopy(guard)
        if isinstance(node,dict) and node.get('op')=='and' and isinstance(node.get('args'),list):
            args=[]
            for v in node['args']:
                item=replace(v)
                if item not in args:args.append(item)
            return args[0] if len(args)==1 else {'op':'and','args':args}
        return node
    population['where']=replace(population['where'])
    population['rules']=list(dict.fromkeys(population['rules']+list(full)))
    return [{'actual_period':window.label,'old_predicate':old,'correct_predicate':guard,'source_rules':full}]


def validate_explicit_zero_exclusion(catalog,scope,rules,program):
    """Check explicit zero-only exclusions using source labels and actual DSL.

    A sign-sensitive expression (e.g. x != abs(x)) is not equivalent to the
    literal instruction x != 0. Other actual source restrictions remain
    permitted; only isolated predicates on the stated field are probed.
    """
    pop=scope['population'];ds=scope['datasets'][pop['dataset']]
    labels=defaultdict(set)
    for src in ds['sources']:
        sheet=catalog.sheet(src);h=src['header_row']
        for field,binding in src['columns'].items():
            if ds['fields'][field]['kind'] not in ('number','money','ratio'):continue
            col=binding['column'] if isinstance(binding,dict) else binding
            heading=normalized(sheet.header_label(src,column_index_from_string(col),verify=True))
            labels[field].update([heading,re.sub(r'\([^)]*\)$','',heading)])
    def conjuncts(expr):
        if isinstance(expr,dict) and expr.get('op')=='and':return [x for a in expr.get('args',[]) for x in conjuncts(a)]
        return [expr]
    singles={(normalized(tests[0][0]),tests[0][1]) for rule in rules.values()
             for tests,_ in literal_marker_groups(rule['quote']) if len(tests)==1}
    zero_headings={rid:_zero(rule['quote'],singles) for rid,rule in rules.items()}
    for field,headings in labels.items():
        zero_rules=[rid for rid,h in zero_headings.items() if h and h in headings]
        if not zero_rules:continue
        selected=program._population_rows
        bad=next((row for row in selected if row.values.get(field)==0),None)
        if bad:raise ProgramError(f'原文明确零值不参与，但实际主集合保留 {field}=0',owner='scope_mapping',kind='coverage',location=bad.source,rules=zero_rules)
        # If another original rule explicitly restricts the same amount's
        # sign or threshold, do not equate the entire amount filter to !=0.
        more=any(any(h and h in normalized(r['quote']) for h in headings) and re.search(r'大于|小于|超过|少于|正数|负数|正值|负值|为正|为负|[<>≥≤]',r['quote']) and re.search(r'只|仅|排除|不参与|不计算|剔除',r['quote']) for r in rules.values())
        isolated=[x for x in conjuncts(pop['where']) if expression_fields(x)=={field}]
        if not isolated or more:continue
        probes=[-1,0,1]
        for value in probes:
            actual=all(program._bool(program.eval(x,Context(row=Record({field:to_decimal(value)},'原文零值规则反例')))) for x in isolated)
            if actual!=(value!=0):
                raise ProgramError(f'原文该字段仅明确排除0，但当前独立字段筛选在 {field}={value} 时结果为 {actual}，不等价于非零；其他条件应按各自真实条款另行筛选',owner='scope_mapping',kind='coverage',rules=zero_rules,details={'field':field,'test_value':value,'expected':value!=0,'actual':actual,'actual_predicates':isolated})


def normalize_primary_key_occurrences(catalog,scope,obligations):
    """Apply an explicit source declaration of which repeated header is used.

    A numbered business alias alone does NOT authorize a physical occurrence.
    Require both the actual primary-key rule and an unambiguous original
    declaration of its first/last/nth column. Preserve the other physical
    column rather than letting a review silently exchange its meaning.
    """
    pop=scope.get('population',{});data=scope.get('datasets',{}).get(pop.get('dataset'),{});keys=pop.get('keys',[])
    fields=data.get('fields',{});changes=[]
    if not isinstance(keys,list) or not isinstance(fields,dict) or not isinstance(data.get('sources'),list):return changes
    key_rules={rid:normalized(r['quote']) for rid,r in obligations.items() if r['phase'] in PHASES[:2] and
               re.search(r'主键|唯一键|组合键|项目编号|组合绑定|归类项目|归为(?:一个|同一)(?:项目|订单|合同|对象)|(?:字段|列)条件相同.{0,15}项目',r['quote'])}
    if not key_rules:return changes
    quotes={rid:normalized(r['quote']) for rid,r in obligations.items() if r.get('kind')!='output'}
    def column(binding):return binding.get('column') if isinstance(binding,dict) else binding
    def replace(binding,physical):return {**binding,'column':physical} if isinstance(binding,dict) else physical
    for src in data.get('sources',[]):
        if not isinstance(src,dict) or not isinstance(src.get('columns'),dict):continue
        sheet=catalog.sheet(src);h=src.get('header_row')
        if type(h) is not int or not 1<=h<=len(sheet.rows):continue
        head=[normalized(x) if x is not None else '' for x in sheet.header_values(src)]
        for label in sorted(set(head)-{''}):
            actual=[get_column_letter(i+1) for i,x in enumerate(head) if x==label]
            if len(actual)<2:continue
            declared=[]
            for no in range(1,len(actual)+1):
                alias=label+str(no);key_ids=[rid for rid,q in key_rules.items() if re.search(re.escape(alias)+r'(?!\d)',q)]
                if not key_ids:continue
                positions=defaultdict(list)
                for rid,q in quotes.items():
                    for segment in re.split(r'[。；;,，]',q):
                        if re.search(r'示例|例如|假设|不得|不应|未确认',segment):continue
                        m=re.search(re.escape(alias)+r'[」”"』]?(?:对应|指|取|采用|使用)(后一个|最后一个|前一个|第([1-9]\d*|[一二三四五六七八九])个?)[^。；;,，]{0,18}列',segment)
                        if not m:continue
                        ordinal=m[1];pos=None
                        if ordinal=='最后一个' or ordinal=='后一个' and len(actual)==2:pos=len(actual)
                        elif ordinal=='前一个' and len(actual)==2:pos=1
                        elif m[2]:pos=int(m[2]) if m[2].isdigit() else '一二三四五六七八九'.index(m[2])+1
                        if pos is not None:positions[pos].append(rid)
                if len(positions)==1:
                    pos,ids=next(iter(positions.items()))
                    if 1<=pos<=len(actual):declared.append((alias,actual[pos-1],key_ids+ids))
            if len(declared)!=1:continue  # Multiple key occurrences need explicit separate semantic bindings.
            alias,expected,rids=declared[0];cols=src['columns']
            targets=[f for f in keys if f in cols and column(cols[f]) in actual]
            if len(targets)!=1:continue
            target=targets[0];old=column(cols[target])
            if old==expected:continue
            other=[f for f,v in cols.items() if f not in keys and column(v)==expected]
            location=f'{sheet.file}/{sheet.name}!{expected}{h}'
            if len(other)!=1 or fields.get(target,{}).get('kind') not in ('text','id') or fields.get(other[0],{}).get('kind') not in ('text','id'):
                raise ProgramError(f'原文明确主键「{alias}」应对应实际 {expected} 列，而当前用了 {old} 列；须按原文绑定并保留两列实际内容',owner='scope_mapping',kind='binding',location=location,rules=list(dict.fromkeys(rids)))
            spare=other[0];cols[target]=replace(cols[target],expected);cols[spare]=replace(cols[spare],old)
            changes.append({'field':target,'preserved_field':spare,'old_column':old,'new_column':expected,'location':location,'rules':list(dict.fromkeys(rids))})
    return changes


def _validate_data_use(inventory,datasets,*,complete=False,context_sources=()):
    used={s['sheet'] for d in datasets.values() for s in d['sources']}
    for dataset,d in datasets.items():
        for source in d['sources']:
            sid=source['sheet'];kind=inventory['sheets'].get(sid,{}).get('kind')
            if sid not in inventory['sheets']:
                raise ProgramError(f'{dataset} 的source.sheet={sid!r} 不是实际S编号。必须保留physical_sheets中的真实ID，不能改用工作表名称或猜测位置。',owner='scope_mapping',kind='binding',dataset=dataset,details={'invalid_sheet_id':sid,'actual_sheet_ids':list(inventory['sheets'])})
            if kind not in ('data','mixed') and not (kind=='rule' and d.get('purpose')=='lookup'):
                raise ProgramError(f'数据集错误使用非数据材料 {sid}；制度表仅可明示为lookup参数关联源',owner='scope_mapping',kind='coverage')
    if complete:
        missing={sid for sid,v in inventory['sheets'].items() if v['kind'] in ('data','mixed')}-used-set(context_sources)
        if missing:raise ProgramError(f'已识别业务数据表尚未绑定：{sorted(missing)}；需核对是否遗漏指标/人员，或提交有原文及实际生产者证明的辅助材料用途供独立复核',owner='reference_mapping',kind='coverage',details={'failure_code':'source_disposition','missing_sheets':sorted(missing),'actual_bound_sheets':sorted(used)})


def _validate_global_bindings(catalog,inventory,obligations,datasets,*,owner,complete=False):
    """Global physical directives must hold on actual source contracts.

    When the source explicitly governs all input tables, binding the personnel
    master before approval is a data-quality check, not calculating any person's
    payout. Existing datasets can be reused by the later attribution program.
    """
    from bonus_agent.adaptive_sources import validate_row_scope_authority
    validate_row_scope_authority(datasets,obligations,owner=owner)
    requirements=[(rid,a) for rid,c in obligations.items() for a in c.get('binding_assertions',[])]
    if not requirements:return {}
    receipts=defaultdict(lambda:{'paths':[],'verified':[]})
    if complete:_validate_data_use(inventory,datasets,complete=True)
    for name,ds in datasets.items():
        for source_index,src in enumerate(ds['sources']):
            sheet=catalog.sheets[src['sheet']]
            if inventory['sheets'][sheet.id]['kind']=='rule':continue
            location=f'{sheet.file}/{sheet.name}'
            for rid,a in requirements:
                kind=a['kind'];expected=a['value'];h=src['header_row']
                if kind in ('header_row','data_start'):
                    actual=h if kind=='header_row' else src.get('start_row',h+1)
                    if actual!=expected:
                        raise ProgramError(f'{location} 实际绑定第{actual}行与制度物理绑定「{a["source"]}」不符',owner=owner,kind='binding',dataset=name,location=location,rules=[rid],details={'expected':expected,'candidate':actual})
                    receipts[rid]['paths'].append(['datasets',name,'sources',source_index,'header_row' if kind=='header_row' or 'start_row' not in src else 'start_row'])
                    receipts[rid]['verified'].append({'file':location,'kind':kind,'actual':actual,'expected':expected})
                elif kind=='money_unit':
                    bindings=[(f,c,['columns',f]) for f,c in src['columns'].items()]
                    if u:=src.get('unpivot'):
                        bindings.extend((u['value'],c,['unpivot','columns',i]) for i,c in enumerate(u['columns']))
                    for f,column,field_path in bindings:
                        field=ds['fields'][f];col=column['column'] if isinstance(column,dict) else column
                        unit=column.get('unit',field.get('unit','raw')) if isinstance(column,dict) else field.get('unit','raw')
                        header=sheet.header_label(src,column_index_from_string(col),verify=True)
                        # A generic number field with a monetary source label
                        # also cannot bypass an explicit amount-unit rule.
                        money=field['kind']=='money' or field['kind']=='number' and bool(re.search(r'(?:金额|额|amount)(?:\s*[（(][^）)]*[）)])?$',str(header),re.I))
                        if money and unit!=expected:
                            where=f'{location}!{col}{h}';label=field.get('label',f)
                            raise ProgramError(f'{where} 金额字段「{label}」单位 {unit} 与制度金额单位「{a["source"]}」不符',owner=owner,kind='binding',dataset=name,metric=f,location=where,rules=[rid],details={'candidate_unit':unit,'expected_unit':expected})
                        if money:
                            receipts[rid]['paths'].append(['datasets',name,'sources',source_index,*field_path]);receipts[rid]['verified'].append({'file':location,'column':col,'heading':str(header),'kind':kind,'actual':unit,'expected':expected})
    return dict(receipts)
