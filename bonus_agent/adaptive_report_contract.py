"""Executable report obligations over an already verified calculation graph.

Report generation must not change a financial contract or borrow an answer
from a reference workbook.  A column's business meaning, temporal grouping
and mandatory formulas are independent of successful numeric readback.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal as D, ROUND_HALF_UP, localcontext
from fractions import Fraction as F
import re

from bonus_agent.adaptive_report_layout import norm, explicit_project_columns, direct_primary_table_fields, split_fields
from bonus_agent.recovery import fingerprint
from bonus_core.data.period import Period
from bonus_core.engine.adaptive import ProgramError


VERSION = 'actual_report_obligations_v1'


def report_rules_from_state(state):
    """The saved, actually source-reviewed clauses, not model layout labels."""
    saved=state.get('adaptive_basis_contract') or {};index=state.get('adaptive_rule_obligation_index') or {}
    result={}
    for uid,proposal in saved.get('clause_proposals',{}).items():
        for i,clause in enumerate(proposal.get('clauses',[]),1):
            rid=f'{uid}:{i}';source=index.get(rid,{}).get('source') or state.get('adaptive_rule_sources',{}).get(uid,{})
            result[rid]={**clause,'unit':uid,'source':{k:source[k] for k in ('file','where') if k in source}}
    return result


def report_context(state):
    parts=(state.get('adaptive_basis_contract') or {}).get('parts') or {}
    metrics={k:v for part in parts.values() for k,v in part.get('metrics',{}).items()}
    return metrics,parts.get('scope_mapping') or {}


def _source_order(rules):
    def sort_key(item):
        i,(rid,rule)=item;source=rule.get('source') or {};where=source.get('where','')
        line=re.fullmatch(r'第(\d+)行',str(where))
        return (str(source.get('file','')),int(line[1]) if line else i,i)
    return dict(v for _,v in sorted(enumerate(rules.items()),key=sort_key))


def _requested_fields(rules,basis):
    fields=explicit_project_columns(rules)
    if basis.get('primary_grain_proof'):
        existing={norm(f['label']) for f in fields}
        for v in direct_primary_table_fields(rules):
            if norm(v['label']) not in existing:fields.append(v);existing.add(norm(v['label']))
    labels={norm(f['label']) for f in fields}
    # The parenthesized literal formula is a display expression, not a
    # different financial metric or a longer physical column name.
    result=[]
    for f in fields:
        label=f['label'];m=re.fullmatch(r'(.+?)[（(](.+)[）)]',label)
        if m and re.search(r'[÷×*/+−-]',m[2]):
            operands=[norm(x) for x in re.split(r'[÷×*/+−-]',m[2]) if x.strip()]
            if len(operands)>=2 and all(x in labels for x in operands):label=m[1].strip()
        result.append({**f,'display_label':label})
    return result


def _refs(expr):
    if isinstance(expr,dict):
        if set(expr)=={'ref'} and isinstance(expr['ref'],str):return {expr['ref']}
        return set().union(*(_refs(v) for v in expr.values()))
    if isinstance(expr,list):return set().union(*(_refs(v) for v in expr))
    return set()


def _balance_signature(mid,metrics,leaves,seen=frozenset()):
    """Prove a linear balance by the expression graph, NEVER by equal totals."""
    if mid in leaves:return {mid:1}
    if mid in seen or mid not in metrics:return None
    return _balance_expression_signature(metrics[mid].get('expr'),metrics,leaves,seen|{mid})


def _balance_expression_signature(expr,metrics,leaves,seen=frozenset()):
    if isinstance(expr,dict):
        if set(expr)=={'ref'}:return _balance_signature(expr['ref'],metrics,leaves,seen)
        if set(expr)=={'num'}:
            try:return {} if D(str(expr['num']))==0 else None
            except ValueError:return None
        if expr.get('op') in ('add','sub','neg'):
            args=expr.get('args',[]);parts=[_balance_expression_signature(x,metrics,leaves,seen) for x in args]
            if not parts or any(x is None for x in parts):return None
            sums=defaultdict(int)
            for i,part in enumerate(parts):
                sign=-1 if expr['op']=='neg' or expr['op']=='sub' and i else 1
                for k,v in part.items():sums[k]+=sign*v
            return {k:v for k,v in sums.items() if v}
    elif type(expr) in (int,float,D) and expr==0:return {}
    return None


def _amount_expression_paths(expr,path=()):
    """Actual amount branches, not conditions, labels, or query filters."""
    if not isinstance(expr,dict):return
    op=expr.get('op');args=expr.get('args',[])
    if op in ('add','sub','neg'):yield expr,path
    if op=='if':indices=range(1,len(args))
    elif op in ('add','sub','neg','mul','div','min','max','round'):indices=range(len(args))
    else:return
    for i in indices:yield from _amount_expression_paths(args[i],(*path,'args',i))


def _deduction_stem(s):
    s=norm(s)
    # A narrow label equivalence, only for the actual named destination set.
    # Uniqueness and a verified funding dependency must still be proved.
    s=re.sub(r'^(?:客户|本期|本次|项目)','',s)
    return re.sub(r'(?:暂扣(?:金额|奖金|提成)?|不发放|冻结(?:金额|奖金)?|扣减金额|扣除金额|抵扣金额|抵扣|扣款)$','',s)


def _gross_stem(s):
    return norm(s).replace('总金额','总额')


def _allocation_stem(s):
    # The authoritative funding node is already the project/object-level
    # allocation. Compare its plain label, preserving any actual stage word
    # such as 未舍入 or 扣前. Generic object prefixes alone are not a stage.
    return re.sub(r'^(?:本期|本次|项目|订单|合同|核算对象)','',s)


def _funding_bindings(fields,rules,basis,metrics,obligations):
    funding=basis.get('funding') or {}
    if not {'total','payable','alloc','destinations','labels'}<=set(funding):return {}
    total,alloc=funding['total'],funding['alloc'];dest=funding['destinations'];leaves={total,*dest}
    names=defaultdict(set)
    for k,v in basis['metric_fields'].items():
        names[norm(v)].add(k)
        # The compiler appends provenance descriptions to real metric names.
        # Drop only clear evidence annotations, never "before deduction",
        # "after adjustment", "unrounded", period, currency or unit scopes.
        m=re.fullmatch(r'(.+?)[（(]((?:实际|真实|原文明示|原文明确|完整原文|原文超额|原文缺值|原文分组|原文月差|原文条件)[^）)]*)[）)]',v)
        if m:names[norm(m[1])].add(k)
    names[norm(funding['labels']['total'])].add(total)
    names[norm(funding['labels']['alloc'])].add(alloc)
    for k,v in dest.items():names[norm(v)].add(k)
    bindings={}
    for item in fields:
        label=item['display_label'];target=None
        exact=names.get(norm(label),set())
        if len(exact)==1:target=next(iter(exact))
        if target is None and label==item['label']:
            # Explicit "(...之前)" is a pre-deduction qualifier of the
            # actual total label, not a synonym for an arbitrary balance.
            m=re.fullmatch(r'(.+?)[（(](.+)[）)]',label)
            actual_topics={x for v in dest.values() for x in re.split(r'[+、/,和与]',_deduction_stem(v)) if len(x)>=2}
            if m and re.search(r'之前|扣除前|扣减前|扣款前',m[2]) and _gross_stem(m[1])==_gross_stem(funding['labels']['total']) and any(x in norm(m[2]) for x in actual_topics):target=total
            elif _gross_stem(label)==_gross_stem(funding['labels']['total']):target=total
            elif not exact and not re.search(r'[（(]',label) and _allocation_stem(norm(label))==_allocation_stem(_metric_subject(funding['labels']['alloc'])):target=alloc
            else:
                stems=[k for k,v in dest.items() if _deduction_stem(v) and _deduction_stem(v)==_deduction_stem(label)
                       and re.search(r'暂扣|不发放|冻结|扣减|扣除|抵扣|扣款',label)]
                if len(stems)==1:target=stems[0]
        if target and label==item['label']:
            bindings[label]={'label':label,'source':{'ref':target},'rules':[item['rule']],'kind':'actual_metric_label'}
    # Only a complete, explicit ordered funding section can establish an
    # otherwise unnamed intermediate balance. Ordering alone is NOT enough:
    # the following actual deduction must consume that very stage, and the
    # expression graph must prove the amount remaining after the prior holds.
    groups=defaultdict(list)
    for field in fields:groups[(rules[field['rule']].get('source') or {}).get('file','')].append(field)
    for group in groups.values():
        ids=[bindings.get(f['display_label'],{}).get('source',{}).get('ref') for f in group]
        if ids.count(total)!=1 or ids.count(alloc)!=1 or total==alloc:continue
        start,end=ids.index(total),ids.index(alloc)
        if start>=end:continue
        actual=[k for k in ids[start+1:end] if k in dest]
        if len(actual)!=len(dest) or set(actual)!=set(dest):continue
        passed=[]
        for i in range(start+1,end):
            target=ids[i];field=group[i];label=field['display_label']
            if target in dest:passed.append(target);continue
            if target is not None or not passed or len(passed)==len(dest) or not re.search(r'应发|应付|余额|剩余|待分配|可用',label):continue
            # A separate actual financial definition of this label is an
            # authority stronger than the displayed ordering. Do not infer
            # a different stage merely because it sits between deductions.
            literal=re.escape(norm(label))
            if any(r.get('phase')!='export' and re.search(r'(?:^|[。；;：:，,「“])'+literal+r'["」”]?(?:=|＝|为|:|：|\|)',norm(r['quote']).lstrip('-*'))
                   for r in obligations.values()):continue
            # One meaningful balance between immediately adjacent deduction
            # stages, not free-form neighboring descriptive columns.
            if ids[i-1] not in dest or ids[i+1] not in dest:continue
            following=ids[i+1]
            signature={total:1,**{k:-1 for k in passed}}
            candidates=[k for k in _refs(metrics.get(following,{}).get('expr')) if k not in {total,alloc,funding['payable'],*dest}
                        and _balance_signature(k,metrics,leaves)==signature]
            if len(candidates)>1:continue
            mid=candidates[0] if candidates else None;projection=None
            if mid is None:
                # Some correct compiled policies inline the actual previous
                # balance in the next hold's amount branch. Expose that
                # exact reviewed subtree rather than asking the reviewer to
                # choose an unrelated payable/allocated metric.
                from bonus_agent.adaptive_report_layout import validate_display_expr
                matches={};consumer=metrics.get(following,{}).get('expr')
                for expr,path in _amount_expression_paths(consumer):
                    if _balance_expression_signature(expr,metrics,leaves)!=signature:continue
                    try:validate_display_expr(expr,basis)
                    except ProgramError:continue
                    sig=fingerprint(expr);matches.setdefault(sig,{'expr':expr,'paths':[]})['paths'].append(list(path))
                if len(matches)!=1:continue
                selected=next(iter(matches.values()));projection=deepcopy(selected['expr'])
                witness={'label':label,'rules':[field['rule']],'kind':'verified_inline_funding_balance','total':total,'prior_deductions':list(passed),
                         'next_deduction':following,'consumer':following,'consumer_digest':fingerprint(consumer),'expression_paths':selected['paths'],
                         'actual_output_quote':rules[field['rule']]['quote'],'expression_digest':fingerprint(projection)}
                metric_id='report:'+fingerprint(witness)[:16]
                display={'label':label,'expr':projection,'formula':funding['labels']['total']+'−'+'−'.join('('+dest[k]+')' for k in passed),'rules':[field['rule']],
                         'definition':'展示下一实际扣减公式已使用的前一资金阶段；保留项目原值，未新增扣减或分配。'}
            for key,p in basis['projects'].items():
                vals=p['metrics'];expected=F(str(vals[total]))-sum((F(str(vals[k])) for k in passed),F(0))
                from bonus_agent.adaptive_report_layout import display_value
                actual_value=F(str(vals[mid] if mid is not None else display_value(projection,p)))
                if abs(actual_value-expected)>F(1,10**24)*max(1,abs(expected)):
                    raise ProgramError('报表中间资金阶段与实际核算表达式不一致',owner='export',kind='check',key=key,
                        rules=[field['rule']],details={'failure_code':'report_semantic_binding','column':label,'expected':str(expected),
                        'actual':str(actual_value),'metric':mid,'actual_source_quote':rules[field['rule']]['quote']})
            if mid is not None:
                bindings[label]={'label':label,'source':{'ref':mid},'rules':[field['rule']],'kind':'verified_intermediate_balance',
                                 'total':total,'prior_deductions':list(passed),'next_deduction':following,
                                 'expression_digest':fingerprint(metrics[mid]['expr'])}
            else:bindings[label]={**witness,'source':{'display':metric_id},'metric':display}
    return bindings


def _metric_subject(label):
    return re.split(r'[（(]',norm(label),maxsplit=1)[0]


def _division_operand_proven(term,mid,metrics,rid):
    """A literal operand must be the reviewed metric attached to this rule.

    Descriptive amount names may expand a short literal by one qualifier
    (e.g. a named period total may specify the activity measured). Require
    the same subject and unit, not a similar ID or equal numerical values.
    """
    m=metrics.get(mid,{})
    if m.get('type')!='number' or rid not in m.get('rules',[]):return False
    actual=_metric_subject(m.get('label',''));term=norm(term)
    if actual==term:return True
    n=len(actual)-len(term)
    return 0<n<=8 and len(term)>=5 and any(actual[:i]+actual[i+n:]==term for i in range(3,len(term)-1))


def _reviewed_division_display(fields,bindings,basis,metrics,obligations):
    """Expose a named, already evaluated tier input without redoing funding.

    Only a literal named division in the real calculation source and a
    unique exact division node of the reviewed graph establish a display
    field. A conditional tier skipped because its numerator is missing did
    not evaluate a ratio: preserve blank, not the tier's fallback factor.
    No new source query, schedule, period, assumption or payable is made.
    """
    proofs=[];available=basis['metric_fields']
    for field in fields:
        label=field['display_label'];subject=norm(label)
        if label!=field['label'] or label in bindings or any(_metric_subject(v)==subject for v in available.values()):continue
        if not re.search(r'(?:率|比例|比值|占比)$',subject):continue
        matches=[]
        for rid,rule in obligations.items():
            if rule.get('phase')=='export':continue
            quote=rule.get('quote','');named=re.match(r'^\s*[-*]*\s*([^|=＝]+?)\s*[|=＝]\s*(.+)$',quote,re.S)
            if not named or norm(named[1])!=subject:continue
            divisions=re.findall(r'([\w]+)\s*[/÷]\s*([\w]+)',named[2])
            if len(divisions)!=1:continue
            numerator,denominator=divisions[0]
            for mid,metric in metrics.items():
                if mid not in available or metric.get('type')!='number' or rid not in metric.get('rules',[]):continue
                consumer=metric.get('expr');tier=consumer;guard=None;path=[]
                if isinstance(consumer,dict) and consumer.get('op')=='if':
                    args=consumer.get('args',[])
                    if len(args)!=3 or not isinstance(args[0],dict) or args[0].get('op')!='is_missing' or len(args[0].get('args',[]))!=1:continue
                    if isinstance(args[1],dict) and set(args[1])!={'num'} or args[1] is not None and not isinstance(args[1],(int,float,D,dict)):continue
                    guard=args[0];tier=args[2];path=['args',2]
                if not isinstance(tier,dict) or set(tier)!={'tier'} or tier['tier'].get('output')!='rate':continue
                quotient=tier['tier'].get('value');path+=['tier','value']
                if not isinstance(quotient,dict) or quotient.get('op')!='div' or len(quotient.get('args',[]))!=2:continue
                a,b=quotient['args']
                if any(not isinstance(x,dict) or set(x)!={'ref'} or x['ref'] not in available for x in (a,b)):continue
                if guard and guard['args'][0]!=a:continue
                if _metric_subject(metrics.get(a['ref'],{}).get('label',''))!=norm(numerator):continue
                if not _division_operand_proven(numerator,a['ref'],metrics,rid) or not _division_operand_proven(denominator,b['ref'],metrics,rid):continue
                expr={'op':'if','args':[deepcopy(guard),None,deepcopy(quotient)]} if guard else deepcopy(quotient)
                location={k:rule.get('source',{})[k] for k in ('file','where') if k in (rule.get('source') or {})}
                witness={'kind':'verified_calculation_subexpression','label':label,'consumer':mid,'consumer_digest':fingerprint(consumer),
                         'calculation_rule':rid,'calculation_quote':quote,'calculation_location':location,'expression_path':path,
                         'operands':{'numerator':a['ref'],'denominator':b['ref']},'rules':[field['rule']]}
                display='report:'+fingerprint(witness)[:16]
                matches.append({**witness,'source':{'display':display},'metric':{'label':label,'expr':expr,'formula':numerator+'/'+denominator,
                    'rules':[field['rule']],'definition':f'只读展示已核验计算指标 {mid} 的实际比例子表达式；未执行该比例的缺值分支留空，不改变任何核算金额'}})
        # Two different calculation paths or source definitions need their
        # own review, even if their values happen to be identical today.
        if len(matches)==1:proofs.append(matches[0])
    return proofs


def _formula_requirements(rules,fields):
    """A physical formula heading governs its contiguous explicit field list."""
    by_rule=defaultdict(list)
    for field in fields:by_rule[field['rule']].append(field)
    active=None;previous_file=None;previous_line=None;out={}
    for rid,rule in rules.items():
        source=rule.get('source') or {};filename=source.get('file','');m=re.fullmatch(r'第(\d+)行',str(source.get('where','')))
        line=int(m[1]) if m else None;quote=rule['quote']
        if filename!=previous_file or active and line is not None and previous_line is not None and line>previous_line+1:active=None
        if re.search(r'计算(?:列|字段)',quote) and re.search(r'Excel\s*公式|excel\s*公式',quote,re.I) and re.search(r'每列|各列|全部|均|都|必须|不要只写',quote):
            active=rid
        elif re.search(r'^\s*(?:\d+[.、]\s*)?(?:原始列|分配列|备注列|核算汇总|[一二三四五六七八九十]+、)',quote):
            active=None
        elif active and not by_rule.get(rid):active=None
        if active:
            for field in by_rule.get(rid,[]):
                out[field['display_label']]={'label':field['display_label'],'rules':list(dict.fromkeys([active,rid]))}
        previous_file,previous_line=filename,line
    return list(out.values())


def _monthly_rules(rules):
    return [rid for rid,r in rules.items() if re.search(
        r'汇总[^。\n]{0,24}按月(?:份)?(?!均)|按月(?:份)?(?:分别|分组|统计|汇总|分块)|逐月汇总|每(?:个)?月(?:一块|一组|分别汇总)',r['quote'])]


def _period_fields(expr):
    if isinstance(expr,dict):
        if expr.get('op')=='in_period' and isinstance(expr.get('args'),list) and len(expr['args'])==1:
            v=expr['args'][0]
            if isinstance(v,dict) and set(v)=={'field'}:return {v['field']}
        return set().union(*(_period_fields(v) for v in expr.values()))
    if isinstance(expr,list):return set().union(*(_period_fields(v) for v in expr))
    return set()


def _month_labels(period):
    p=Period.parse(period);start=p.start.year*12+p.start.month-1
    return [f'{m//12:04d}{m%12+1:02d}' for m in range(start,start+p.months)]


def _month_value(period,raw):
    p=Period.parse(period);span=p.span_of(str(raw) if isinstance(raw,D) else raw)
    if span is None or (span[0].year,span[0].month)!=(span[1].year,span[1].month):return None
    if p.contains(raw if not isinstance(raw,D) else str(raw)) is not True:return None
    return span[0].strftime('%Y%m')


def _monthly_contract(rules,basis,settlement,scope,metrics,period):
    rids=_monthly_rules(rules)
    if not rids:return None
    months=_month_labels(period);pop=scope.get('population') or {};fields=(scope.get('datasets') or {}).get(pop.get('dataset'),{}).get('fields',{})
    temporal={k for k,v in fields.items() if v.get('kind') in ('month','date')};filtered=_period_fields(pop.get('where'))
    keys=[k for k in basis['key_fields'] if k in temporal]
    preferred=[k for k in keys if k in filtered]
    if len(preferred)==1:keys=preferred
    elif len(preferred)>1:keys=preferred
    source={'key':keys[0]} if len(keys)==1 else None
    if source is None and not keys:
        # A unique, primary-row date/month lookup can also prove a single
        # calendar month per already verified object; never split a total.
        candidates=[]
        for mid,item in metrics.items():
            q=(item.get('expr') or {}).get('query') if isinstance(item.get('expr'),dict) else None
            if isinstance(q,dict) and q.get('dataset')=='$project' and q.get('aggregate')=='unique':
                field=(q.get('value') or {}).get('field') if isinstance(q.get('value'),dict) else None
                if field in temporal and (not filtered or field in filtered):candidates.append(mid)
        if len(candidates)==1:source={'ref':candidates[0]}
    if source is None and len(months)==1:source={'period':'month'}
    if source is None:
        raise ProgramError('输出要求按月汇总，但当前已核算对象没有唯一可证明的计奖月份；不能把跨月金额任意拆到月份',owner='export',kind='coverage',
            rules=rids,details={'failure_code':'report_month_grain','actual_source_quote':rules[rids[0]]['quote'],
                'actual_keys':basis['key_fields'],'actual_temporal_fields':sorted(temporal),'blocked_without_request':True})
    for key,p in basis['projects'].items():
        k,v=next(iter(source.items()));raw=p['key_values'][v] if k=='key' else p['metrics'][v] if k=='ref' else months[0]
        if _month_value(period,raw) not in months:
            raise ProgramError('实际项目月份不能唯一落入已确认核算期间',owner='export',kind='data',key=key,rules=rids,
                details={'failure_code':'report_month_grain','actual_value':raw,'source':source,'actual_source_quote':rules[rids[0]]['quote']})
    return {'source':source,'months':months,'rules':rids,'role_attribution':bool(settlement),
            'independent_person_layer':bool((settlement or {}).get('person_basis'))}


def _same_row_source_projections(fields,bindings,rules,basis,scope,program,catalog):
    """Expose explicitly requested *raw* fields from already bound sibling views.

    The verified population owns the selection, not a report model or a new
    query/grouping. Join only identical physical row identities in an actual
    scope dataset; require one actual value for each entire approved object.
    No source money aggregation, sampling, first/last, fill, conversion or
    default is invented. Proven source coordinates and values are replayed
    separately from the approved calculation and settlement.
    """
    from openpyxl.utils.cell import column_index_from_string
    from bonus_agent.adaptive_sources import physical_field_columns

    if program is None or catalog is None or not basis.get('projects'):return [],{}
    raw_rules={rid for rid,r in rules.items() if re.match(r'^\s*(?:\d+[.、]\s*)?原始(?:列|字段)\s*[：:]',r['quote'])}
    if not raw_rules:return [],{}
    # A formula operand is not an independent raw-display obligation; leave
    # it to the existing actual calculation/derived expression contract.
    operands=set()
    for f in fields:
        if f['label']!=f['display_label']:
            m=re.fullmatch(r'.+?[（(](.+)[）)]',f['label'])
            if m:operands.update(norm(x) for x in re.split(r'[÷×*/+−-]',m[1]))
    wanted={f['display_label']:f['rule'] for f in fields if f['rule'] in raw_rules
            and f['label']==f['display_label'] and f['display_label'] not in bindings
            and norm(f['display_label']) not in operands
            and not any(_metric_subject(v)==norm(f['display_label']) for v in basis['metric_fields'].values())}
    if not wanted:return [],{}
    main=program.population['dataset'];datasets=scope.get('datasets',{})
    if main not in datasets:return [],{}
    eligible={key:tuple(p['sources']) for key,p in basis['projects'].items()}
    # Check complete selected-row identity against the actually executed
    # program contexts; frozen or model-supplied source IDs are not enough.
    contexts=getattr(program,'_contexts',{})
    if set(contexts)!=set(eligible) or any(tuple(r.source for r in contexts[k][0].project_rows)!=v for k,v in eligible.items()):
        raise ProgramError('实际报表原始字段无法重放已核算对象的完整物理记录集合',owner='export',kind='check',details={'failure_code':'report_population_projection'})
    locations=[loc for rows in eligible.values() for loc in rows]
    if len(set(locations))!=len(locations):return [],{}  # not an ordinary row-grain projection

    def header_key(label,kind):
        label=norm(label)
        # Same narrow currency-heading equivalence as the actual conditional
        # source formula binder: retain the full currency qualifier.
        if kind in ('text','id'):label=re.sub(r'(币)(?:别|种)$',r'\1',label)
        return label

    def physical_bindings(name,spec):
        result=defaultdict(list)
        for src in spec.get('sources',[]):
            if src.get('unpivot'):continue
            sheet=catalog.sheet(src);head=list(sheet.header_values(src))
            prefix=f'{sheet.file}/{sheet.name}!'
            for field,info in spec.get('fields',{}).items():
                kind=info.get('kind')
                if kind not in ('text','id','number','ratio','date','month','bool'):continue
                if info.get('unit','raw')!='raw':continue
                bound=src.get('columns',{}).get(field)
                if isinstance(bound,dict) and bound.get('unit','raw')!='raw':continue
                for col in physical_field_columns(src,field):
                    i=column_index_from_string(col)-1
                    if i>=len(head) or head[i] in (None,''):continue
                    actual=str(head[i]);symbol=header_key(actual,kind)
                    # Two physically different columns with an equivalent
                    # name are not proved by selecting one of their IDs.
                    if sum(header_key(h,kind)==symbol for h in head if h not in (None,''))!=1:continue
                    witness={'dataset':name,'field':field,'sheet':sheet.id,'file':sheet.file,'name':sheet.name,
                             'header_row':src['header_row'],'column':col,'header':actual,'kind':kind}
                    for label in wanted:
                        if header_key(label,kind)==symbol:result[label].append((prefix,witness))
        return result

    # Already mapped primary attributes retain their existing key/ref route.
    # Only fields missing from the primary view are eligible for this
    # projection, not a replacement of reviewed primary scalar arithmetic.
    primary=physical_bindings(main,datasets[main])
    candidates=defaultdict(list);wanted={k:v for k,v in wanted.items() if k not in primary}
    if not wanted:return [],{}
    for name,spec in datasets.items():
        if name==main or name not in program.inputs.datasets:continue
        matches=physical_bindings(name,spec)
        if not matches:continue
        index=defaultdict(list)
        for row in program.inputs.datasets[name].rows:
            index[row.source].append(row)
        if any(len(index[loc])!=1 for loc in locations):continue
        for label,matched in matches.items():
            by_field=defaultdict(list)
            for prefix,w in matched:by_field[w['field']].append((prefix,w))
            for field,headers in by_field.items():
                evidence={};physical={};valid=True;conflicts=[]
                for key,project_locs in eligible.items():
                    cells=[];values={}
                    for loc in project_locs:
                        row=index[loc][0];cell=row.cells.get(field)
                        hit=[w for prefix,w in headers if loc.startswith(prefix) and
                             re.fullmatch(r'\d+',loc[len(prefix):]) and cell==prefix+w['column']+loc[len(prefix):]]
                        if len(hit)!=1 or field not in row.values:
                            valid=False;break
                        w=hit[0];physical[(w['sheet'],w['header_row'],w['column'])]=w
                        v=row.values[field]
                        values[fingerprint(v)]=v;cells.append({'cell':cell,'value':v})
                    if not valid:break
                    if len(values)!=1:
                        conflicts.append({'project':key,'values':list(values.values())[:5],'cells':cells[:8]})
                    else:evidence[key]={'value':next(iter(values.values())),'cells':cells}
                if not valid:continue
                if conflicts:
                    # No scalar value is invented. A distinct source may
                    # still be proved, but an equally named competing source
                    # needs a real reporting decision rather than guessing.
                    candidates[label].append({'conflicts':conflicts[:3],'headers':list(physical.values())});continue
                coordinates=sorted(physical)
                row_digest=fingerprint(evidence)
                proof={'kind':'verified_primary_row_source_projection','label':label,'rules':[wanted[label]],
                       'physical_headers':[physical[k] for k in coordinates],
                       'project_count':len(evidence),'physical_rows':len(locations),'row_digest':row_digest,
                       'definition':'仅展示当前已核算对象的真实入选物理行中该原始列的唯一值；未改变任何计奖、资金分配或舍入口径'}
                # Dedup only literally identical physical source evidence.
                identity=fingerprint({'coordinates':coordinates,'rows':evidence,'kinds':[physical[k]['kind'] for k in coordinates]})
                candidates[label].append({'identity':identity,'proof':proof,'evidence':evidence})

    proofs=[];data={}
    for label,items in candidates.items():
        distinct={item['identity']:item for item in items if 'identity' in item}
        if len(distinct)!=1 or any('conflicts' in item for item in items):
            continue  # real ambiguity remains with the ordinary report reviewer
        item=next(iter(distinct.values()));proof=item['proof']
        ident='source_report:'+fingerprint(proof)[:20]
        proofs.append({**proof,'source':{'projection':ident}});data[ident]=item['evidence']
    return sorted(proofs,key=lambda v:(v['rules'],v['label'])),data


def derive_report_requirements(obligations,basis,settlement,metrics,scope,period,*,program=None,catalog=None,projection_values=None):

    from bonus_agent.adaptive_record_detail import record_output_rules,ordinary_output_rules
    rules=_source_order({k:v for k,v in obligations.items() if v.get('phase')=='export'})
    rules=ordinary_output_rules(rules,record_output_rules(rules))
    fields=_requested_fields(rules,basis)
    bindings=_funding_bindings(fields,rules,basis,metrics,obligations)
    # Exact source-key labels are also provable; never use a similar name.
    for field in fields:
        label=field['display_label']
        if label==field['label'] and label not in bindings and label in basis['key_fields']:
            bindings[label]={'label':label,'source':{'key':label},'rules':[field['rule']],'kind':'actual_key_label'}
    displays=[v for v in bindings.values() if 'display' in v['source']]+_reviewed_division_display(fields,bindings,basis,metrics,obligations)
    bindings={k:v for k,v in bindings.items() if 'display' not in v['source']}
    source_projections,values=_same_row_source_projections(fields,bindings,rules,basis,scope,program,catalog)
    if projection_values is not None:projection_values.update(values)
    # Bind the physical quote and position. Canonical clause annotations can
    # be richer in a live compiler than in a frozen historical index.
    return {'version':VERSION,'source_digest':fingerprint({rid:{'quote':r['quote'],'source':{k:(r.get('source') or {})[k] for k in ('file','where') if k in (r.get('source') or {})}} for rid,r in rules.items()}),
            'bindings':list(bindings.values()),'requested_columns':[{'label':x['display_label'],'rules':[x['rule']]} for x in fields],
            'formula_columns':_formula_requirements(rules,fields),
            'monthly':_monthly_contract(rules,basis,settlement,scope,metrics,period),
            **({'display_subexpressions':displays} if displays else {}),
            **({'source_projections':source_projections} if source_projections else {})}


def normalize_report_aliases(aliases,requirements):
    """Only correct bindings that the real graph and original output prove."""
    changes=[]
    for binding in requirements['bindings']:
        label=binding['label'];source=binding['source']
        if label in aliases and aliases[label]!=source:
            changes.append({'column':label,'before':deepcopy(aliases[label]),'after':deepcopy(source),'proof':binding})
            aliases[label]=deepcopy(source)
    return changes


def enforce_report_requirements(layout,basis,settlement,requirements,metrics,*,repair=True):
    """Validate/normalize report-only fields.  Never mutate basis or settlement."""
    changes=[];columns=layout['columns'];by={norm(c['label']):c for c in columns}
    for binding in requirements['bindings']+requirements.get('display_subexpressions',[])+requirements.get('source_projections',[]):
        label=binding['label'];source=binding['source'];column=by.get(norm(label))
        display=source.get('display')
        metric_ok=not display or layout.get('display_metrics',{}).get(display)==binding['metric']
        if column is not None and column.get('source')==source and metric_ok:continue
        if not repair:
            raise ProgramError(f'报表列「{label}」未绑定到实际应有的业务阶段',owner='export',kind='binding',rules=binding['rules'],
                details={'failure_code':'report_semantic_binding','column':label,'actual':column.get('source') if column else None,'expected':source,'proof':binding})
        before=deepcopy(column.get('source')) if column else None
        if column is None:
            column={'label':label,'source':deepcopy(source),'rules':binding['rules'][:]}
            columns.append(column);by[norm(label)]=column
        else:
            column['source']=deepcopy(source);column['rules']=list(dict.fromkeys(column.get('rules',[])+binding['rules']))
        if display:layout.setdefault('display_metrics',{})[display]=deepcopy(binding['metric'])
        changes.append({'column':label,'before':before,'after':source,'proof':binding})
    # A derived classifier and its raw physical attribute are different
    # things. Give the real raw attribute a readable label without renaming
    # the source-requested calculation column or changing its formula.
    if repair:
        for column in list(columns):
            mid=column.get('source',{}).get('ref');expr=metrics.get(mid,{}).get('expr')
            if not isinstance(mid,str) or not mid.startswith('source_category:') or not isinstance(expr,dict) or expr.get('op')!='if':continue
            fallback=expr
            while isinstance(fallback,dict) and fallback.get('op')=='if':fallback=fallback['args'][2]
            raw=fallback.get('ref') if isinstance(fallback,dict) else None
            if raw not in basis['metric_fields'] or raw==mid or any(c.get('source')=={'ref':raw} for c in columns):continue
            label=column['label']+'（原始来源）'
            if norm(label) in by:continue
            item={'label':label,'source':{'ref':raw},'rules':column.get('rules',[])[:]}
            columns.append(item);by[norm(label)]=item
    for obligation in requirements['formula_columns']:
        if norm(obligation['label']) not in by:
            raise ProgramError(f'输出原文要求计算列「{obligation["label"]}」写成Excel公式，但当前报表缺少该列',owner='export',kind='coverage',
                rules=obligation['rules'],details={'failure_code':'report_output_missing','column':obligation['label'],'missing_columns':[obligation['label']]})
    actual_names=set(by)|{norm(k) for k in basis['key_fields']}|{norm(v) for v in basis['metric_fields'].values()}|{norm('项目编号')}
    missing=[x for x in requirements.get('requested_columns',[]) if norm(x['label']) not in actual_names]
    if missing:
        raise ProgramError('实际原文要求的报表列尚未全部绑定：'+str([x['label'] for x in missing]),owner='export',kind='coverage',
            rules=list(dict.fromkeys(r for x in missing for r in x['rules'])),
            details={'failure_code':'report_output_missing','missing_columns':[x['label'] for x in missing]})
    if not repair and layout.get('report_requirements')!=requirements:
        raise ProgramError('正式报表缺少本版实际输出义务核验合同',owner='export',kind='coverage',details={'failure_code':'report_output_missing'})
    layout['report_requirements']=deepcopy(requirements)
    return changes


def monthly_summary(basis,settlement,spec,period):
    """Exact per-month funding and upstream attribution; no new payment rule."""
    if not spec:return []
    groups={m:{'month':m,'projects':[],'recipients':{},'funds':{}} for m in spec['months']};by_project={}
    kind,name=next(iter(spec['source'].items()));funding=basis['funding'];digits=funding['summary_digits']
    # Labels can differ even when a total and an allocation share one ID.
    funds=[(funding['labels']['total'],funding['total']),*((v,k) for k,v in funding['destinations'].items()),
           (funding['labels']['alloc'],funding['alloc'])]
    with localcontext() as ctx:
        ctx.prec=55
        for key,p in basis['projects'].items():
            raw=p['key_values'][name] if kind=='key' else p['metrics'][name] if kind=='ref' else spec['months'][0]
            m=_month_value(period,raw)
            if m not in groups:raise ProgramError('月度分组出现未经核验的项目月份',owner='export',kind='check',key=key,rules=spec['rules'])
            groups[m]['projects'].append(key);by_project[key]=m
        for group in groups.values():
            for label,mid in funds:
                raw=sum((D(str(basis['projects'][k]['metrics'][mid])) for k in group['projects']),D(0))
                group['funds'][label]={'metric':mid,'raw':raw,'amount':raw.quantize(D(1).scaleb(-digits),rounding=ROUND_HALF_UP)}
        for label,_ in funds:
            raw=sum((g['funds'][label]['raw'] for g in groups.values()),D(0))
            if raw.quantize(D(1).scaleb(-digits),rounding=ROUND_HALF_UP)!=D(str(basis['totals'][label])):
                raise ProgramError('月度对象完整分组后累计资金与已确认总额不一致',owner='export',kind='check',rules=spec['rules'],
                    details={'failure_code':'report_month_balance','column':label,'actual':str(raw),'expected':str(basis['totals'][label])})
        if settlement:
            rounding=settlement['rounding'];unit=D(1).scaleb(-rounding['digits'])
            for i,row in enumerate(settlement['rows'],1):
                if row['project'] not in by_project:raise ProgramError('月度人员归属引用未知项目',owner='export',kind='check',rules=spec['rules'])
                group=groups[by_project[row['project']]];k=(row['destination'],row['person_id'])
                item=group['recipients'].setdefault(k,{'id':row['person_id'],'name':row['name'],'destination':row['destination'],'rows':[],'amount':D(0)})
                if item['name']!=row['name']:raise ProgramError('月度归属同一真实身份存在不同姓名',owner='export',kind='check',rules=spec['rules'])
                raw=D(str(row['raw']));item['rows'].append(i);item['amount']+=raw.quantize(unit,rounding=ROUND_HALF_UP) if rounding['when']=='per_record' else raw
            for group in groups.values():
                group['recipients']=sorted(group['recipients'].values(),key=lambda v:(v['destination'],v['id']))
                group['attributed']=sum((v['amount'] for v in group['recipients']),D(0))
                group['residual']=group['funds'][funding['labels']['alloc']]['raw']-group['attributed']
                if rounding['when']!='per_record' and abs(group['residual'])>D('1e-24')*max(D(1),abs(group['attributed'])):
                    raise ProgramError('月度项目资金与全部真实角色归属原值未闭合',owner='export',kind='check',rules=spec['rules'],
                        details={'failure_code':'report_month_balance','month':group['month'],'difference':str(group['residual'])})
    return list(groups.values())
