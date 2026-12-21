"""Evidence-backed complete-history binding for a selected accounting month.

The current population and its historical denominator are different scopes.
Discovery uses original header coordinates and actual current transactions,
not expected commission amounts, filenames or an assumed number of projects.
Only a uniquely reconciling literal source is automatically projected.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
from calendar import monthrange
import re

from openpyxl.utils import get_column_letter,column_index_from_string
from bonus_agent.adaptive_binding_evidence import _physical_columns
from bonus_agent.adaptive_rules import normalized
from bonus_agent.adaptive_sources import read_datasets,physical_field_columns
from bonus_agent.commission_history import _header,TOLERANCE
from bonus_agent.recovery import fingerprint
from bonus_agent.source_workbook import unresolved
from bonus_core.data.period import Period
from bonus_core.engine.adaptive import ProgramError,Context


def history_axes(catalog,scope,obligations):
    from bonus_agent.adaptive_compiler import source_aggregates
    from bonus_agent.history_window import CALENDAR, definition, resolve
    from bonus_agent.answer_history import answered_history_axes
    answer=answered_history_axes(catalog,scope,obligations)
    if answer:
        # No match and conflicting matches both yield None from resolve.
        # Neither a single competing policy nor two contradicting ones may
        # silently disappear behind the physical binding from an answer.
        if any(definition(r['quote']) for r in obligations.values() if r.get('kind')!='output'):
            return None
        return answer
    selection=resolve(obligations)
    if not selection:return None
    definitions,window=selection
    pop=scope['population'];ds=scope['datasets'][pop['dataset']]
    months=[k for k in pop['keys'] if ds['fields'][k]['kind']=='month']
    if len(months)!=1:return None
    month=months[0];sums=source_aggregates(catalog,scope,obligations)
    amounts={x['expr']['query']['value']['field'] for x in sums.values()}
    if len(amounts)!=1:return None
    physical=_physical_columns(catalog,ds)
    if window.amount_basis:
        columns=physical.get(next(iter(amounts)))
        if (window.amount_basis!='local_sales' or not columns
                or any(not re.fullmatch(r'(?:实际)?销售(?:金额|额)\(本位币\)',c['heading']) for c in columns)):
            return None
    groups={k for k in pop['keys'] if k!=month and any(re.search(r'月平均|月均',r['quote']) and
        any(c['heading'] and c['heading'] in normalized(r['quote']) for c in physical.get(k,[])) for r in obligations.values() if r['phase']=='coefficient_policy')}
    if len(groups)!=1:return None
    group=next(iter(groups))
    if window.subject and any(not re.fullmatch(re.escape(window.subject)+r'(?:(?:简称|名称|代码|编码|编号)\d*)?',c['heading'])
                              for c in physical[group]):
        return None
    return {'month':month,'group':group,'amount':next(iter(amounts)),'definition_rules':definitions,
            **({'denominator':CALENDAR} if window.denominator==CALENDAR else {})}


def history_months(period):
    w=Period.parse(period)
    if w is None:return set()
    return {f'{y:04d}{m:02d}' for y in range(w.start.year,w.end.year+1) for m in range(1,13) if (y,m)<=(w.end.year,w.end.month)}


def _current_totals(rows,axes,period):
    w=Period.parse(period);totals=defaultdict(Decimal)
    for row in rows:
        v=row.values;when=v[axes['month']];amount=v[axes['amount']]
        if w.start.strftime('%Y%m')<=when<=w.end.strftime('%Y%m') and amount:
            totals[(when,v[axes['group']])]+=amount
    return dict(totals)


def _same_amounts(a,b):
    return set(a)==set(b) and all(abs(a[k]-b[k])<=TOLERANCE for k in a)


def _observed_months(rows,axes):return {str(r.values[axes['month']]) for r in rows if r.values.get(axes['month']) is not None}


def _candidate_projections(cat,inventory,scope,reference,axes,rules):
    main=scope['datasets'][scope['population']['dataset']];physical=_physical_columns(cat,main)
    fields=[axes[x] for x in ('month','group','amount')];headings={f:{_header(c['heading']) for c in physical.get(f,[])} for f in fields}
    if any(not labels for labels in headings.values()):return []
    # A separately bound gross/launch/role/other reference is not guessed
    # to be the complete history just because it has sales-looking columns.
    # A model's broad purpose label is not a physical exclusion. In
    # particular, a real shipment-summary table may also be a project
    # lookup. Exclude a *different, bound ratio/parameter producer*, not
    # every dataset called lookup; its current sales context is not itself
    # proof of a complete transactional history.
    def other_rate_producer(d):
        if d.get('purpose')!='lookup' or set(d.get('rules',[]))&set(axes['definition_rules']):return False
        for f,columns in _physical_columns(cat,d).items():
            ids=[*d.get('rules',[]),*d['fields'][f].get('rules',[])]
            quotes=[normalized(rules[r]['quote']) for r in ids if r in rules and rules[r]['phase']=='coefficient_policy']
            if any(re.search(r'(?:率|比例|系数|係数|份额)$',c['heading']) and any(c['heading'] in q for q in quotes) for c in columns):return True
        return False
    other_role={s['sheet'] for d in reference['datasets'].values() if other_rate_producer(d) for s in d['sources']}
    primary_sheets={s['sheet'] for s in main['sources']}
    result=[]
    for sid,sh in cat.sheets.items():
        if sid in primary_sheets or inventory['sheets'].get(sid,{}).get('kind') not in ('data','mixed'):continue
        for h in sorted(set([1,*sh.header_candidates(6)])):
            labels=[normalized(v) if v is not None else '' for v in sh.header_values({'header_row':h})]
            physical_labels=[v+str(labels[:i+1].count(v)) if v and labels.count(v)>1 else v for i,v in enumerate(labels)]
            cols={}
            for f in fields:
                hits=[i+1 for i,v in enumerate(physical_labels) if _header(v) in headings[f]]
                if len(hits)!=1:break
                cols[f]=hits[0]
            if len(cols)!=len(fields) or len(set(cols.values()))!=len(fields):continue
            # Discovery never makes a formula dependency merely by looking
            # at a plausible table. Actual formula-based histories require
            # a normal explicitly reviewed binding instead.
            unresolved_cells=[f'{get_column_letter(c)}{r}' for r,row in enumerate(sh.rows[h:],h+1) for c in cols.values() if c<=len(row) and unresolved(row[c-1])]
            spec={'label':'真实年初累计出货历史','purpose':'business','fields':{f:deepcopy(main['fields'][f]) for f in fields},
                  'sources':[{'sheet':sid,'header_row':h,'columns':{f:get_column_letter(c) for f,c in cols.items()}}],
                  'grain':{'kind':'detail','keys':[],'duplicates':'error'},'rules':list(axes['definition_rules'])}
            # Main fields may carry current population constraints; these
            # are not automatically historical-value constraints.
            for f,field in spec['fields'].items():
                for k in ('allowed','minimum','maximum'):field.pop(k,None)
                field['rules']=[]
            def bound_history(d):
                if not set(d.get('rules',[]))&set(axes['definition_rules']):return False
                for s in d['sources']:
                    if s['sheet']!=sid or s['header_row']!=h:continue
                    try:bound={column_index_from_string(col) for f in d['fields'] for col in physical_field_columns(s,f)}
                    except (TypeError,ValueError):continue
                    if set(cols.values())<=bound:return True
                return False
            explicit=any(bound_history(d) for d in reference['datasets'].values())
            result.append((spec,unresolved_cells if not explicit else [],sid not in other_role))
    return result


def _missing_history_answer(cat,marker,missing):
    option='确认'+ '、'.join(sorted(missing))+'均无应纳入累计出货的记录，现有历史材料完整'
    matches=[]
    for b in cat.blocks.values():
        auth=b.get('authority') or {}
        if auth.get('kind')=='question_answer' and str(auth.get('question','')).startswith(marker) and auth.get('value')==option and auth.get('owner')=='reference_mapping':matches.append(auth)
    return option,matches[0] if len(matches)==1 else None


def _same_generated_history_core(previous,spec):
    # A generated history view is an internal month/group/amount projection.
    # Extra model-suggested identity columns or grain metadata do not create
    # an authority to change its physical record scope. Distinguish a pure
    # projection extension from an actual source/range/filter change.
    if not isinstance(previous,dict) or previous.get('label')!=spec['label']:return False
    if {k:v for k,v in previous.items() if k not in ('fields','sources','grain')}!={k:v for k,v in spec.items() if k not in ('fields','sources','grain')}:return False
    fields=previous.get('fields');sources=previous.get('sources');core=set(spec['fields'])
    if not isinstance(fields,dict) or not core<=set(fields) or not isinstance(sources,list) or len(sources)!=len(spec['sources']):return False
    for before,actual in zip(sources,spec['sources']):
        if not isinstance(before,dict) or not isinstance(before.get('columns'),dict):return False
        projected={**before,'columns':{k:v for k,v in before['columns'].items() if k in core}}
        if projected!=actual:return False
    # Existing physical types and actual rules of the three axes must match;
    # only extra columns and non-executing uniqueness metadata can differ.
    return all(fields[k]==spec['fields'][k] for k in core) and previous.get('rules')==spec['rules'] and previous.get('purpose')==spec['purpose']


def prepare_history_contract(cat,inventory,rules,period,scope,reference,*,parent_period=None,normalized_projection=None,allow_answer_history=True,use_window_policy=True):
    """Bind an actual full history or surface a specific missing/conflict.

    Full-year selected inputs retain the existing native calculation. A
    narrow current-month calculation must prove its broader source before
    any coefficient requests. The produced contract is regenerated during
    frozen basis replay, not trusted from model JSON.
    """
    from bonus_agent.adaptive_compiler import _compile_prefix,_empty_fragment
    from bonus_agent.commission_segments import partition_history_where
    w=Period.parse(period);axes=history_axes(cat,scope,rules)
    answered=bool(axes and axes.get('answer_binding'))
    if (parent_period or not axes or w is None or (answered and not allow_answer_history)
            or (not use_window_policy and axes.get('denominator')=='calendar')):
        reference.pop('history_contract',None);return None
    main_id=scope['population']['dataset'];main=scope['datasets'][main_id];required=history_months(period)
    program=_compile_prefix(cat,scope['datasets'],scope['population'],_empty_fragment(),period,calculate=False,allow_unbound=True)
    groups,_=program.prepare_population();current=_current_totals([r for rs in groups.values() for r in rs],axes,period)
    if not current:return None  # real zero business is handled by the existing population contract
    if not answered and (w.start.month,w.start.day)==(1,1) and required<=_observed_months(program.sales.rows,axes):
        # Complete ordinary full-window source: keep the existing exact
        # native $population calculation and its previously verified values.
        reference.pop('history_contract',None);return None
    actual_candidates=[];observed=[]
    # If the primary itself contains the true history, preserve its actual
    # eligibility predicates (apart from the selected accounting-window guard).
    elig=partition_history_where(scope['population'],main['fields'],period)
    if answered and elig!={'op':'ne','args':[{'field':axes['amount']},0]}:
        # The answer names a particular nonzero population. Do not infer
        # that another exclusion in the primary population applies to history.
        reference.pop('history_contract',None)
        return None
    if elig is not None:
        rows=[r for r in program.sales.rows if program._bool(program.eval(elig,Context(row=r)))]
        if _same_amounts(current,_current_totals(rows,axes,period)):
            # A month with only zero amounts proves source coverage but adds
            # no activity to any group's denominator.
            nonzero={'op':'ne','args':[{'field':axes['amount']},0]}
            observed_rows=program.sales.rows if answered or (use_window_policy and elig==nonzero) else rows
            actual_candidates.append({'dataset':main_id,'spec':None,'rows':rows,'where':elig,'months':_observed_months(observed_rows,axes)&required,'sources':main['sources']})
    # A previously program-generated projection is not a separate authority
    # and must be recomputed from the actual source rather than reused blindly.
    old=reference.pop('history_contract',None)
    if isinstance(old,dict) and old.get('generated') and isinstance(old.get('dataset'),str) and old['dataset'].startswith('source_history:'):
        previous=reference['datasets'].get(old['dataset'])
        if previous and previous.get('label')=='真实年初累计出货历史' and old['dataset']=='source_history:'+fingerprint(previous.get('sources'))[:20] and set(previous.get('fields',{}))=={axes['month'],axes['group'],axes['amount']} and previous.get('rules')==axes['definition_rules']:
            reference['datasets'].pop(old['dataset'],None)
    # An active answer naming the physical primary table cannot be
    # satisfied by substituting another similarly shaped workbook.
    projections=[] if answered else _candidate_projections(cat,inventory,scope,reference,axes,rules)
    for spec,unresolved_cells,eligible_history in projections:
        if unresolved_cells:
            observed.append({'sources':spec['sources'],'error':'实际候选历史列含公式或错误值，须先明确该真实取数来源并核验公式','unresolved_cells':unresolved_cells[:8],'unresolved_count':len(unresolved_cells)})
            continue
        name='source_history:'+fingerprint(spec['sources'])[:20]
        try:dataset,_=read_datasets(cat,{name:spec},period=period,owner='reference_mapping');rows=list(dataset[name].rows)
        except ProgramError as e:
            observed.append({'sources':spec['sources'],'error':e.diagnostic()});continue
        months=_observed_months(rows,axes)&required;totals=_current_totals(rows,axes,period);same=_same_amounts(current,totals)
        observed.append({'sources':spec['sources'],'months':sorted(months),'current_reconciles':same,'current_groups':len(totals),'eligible_history_source':eligible_history})
        if same and eligible_history:actual_candidates.append({'dataset':name,'spec':spec,'rows':rows,'where':True,'months':months,'sources':spec['sources']})
    full=[x for x in actual_candidates if required<=x['months']]
    # A complete real primary raw relation is authoritative for its own
    # directly observed eligibility. Otherwise require one physical view.
    primary=next((x for x in full if x['dataset']==main_id),None)
    declared={normalized(n) for rid in axes['definition_rules'] for n in re.findall(r'《([^》]+\.(?:xlsx|csv|xlsm|json))》',rules[rid]['quote'],re.I)}
    if declared:
        named=[x for x in actual_candidates if all(normalized(cat.sheet(s).file) in declared for s in x['sources'])]
        if not named:raise ProgramError('原文明示的历史出货原件尚未与本期销售核对一致，不能用另一份历史金额代替',owner='reference_mapping',kind='binding',rules=axes['definition_rules'],details={'failure_code':'source_history_coverage','required_files':sorted(declared),'observed_alternatives':observed})
        actual_candidates=named;full=[x for x in named if required<=x['months']];primary=next((x for x in full if x['dataset']==main_id),None)
    compare_zeros=use_window_policy and not axes.get('denominator') and elig!={'op':'ne','args':[{'field':axes['amount']},0]}
    chosen=primary or (full[0] if len(full)==1 else None);equivalent=[];answer=None
    if chosen is None and len(full)>1:
        def actual_history_signature(x):
            totals=defaultdict(Decimal);active=set()
            for row in x['rows']:
                v=row.values;amount=v[axes['amount']];key=(v[axes['month']],v[axes['group']])
                if key[0] not in required or amount is None:continue
                if amount:active.add(key)
                if amount or compare_zeros:totals[key]+=amount
            # A zero-only month, no record and offsetting transactions
            # have equal sums but can differ under the two activity rules.
            return {k:(v,k in active) for k,v in totals.items()}
        a=actual_history_signature(full[0])
        if all(actual_history_signature(x)==a for x in full[1:]):
            chosen=full[0];equivalent=[x['sources'] for x in full[1:]]
        else:
            options={}
            for x in full:
                where='；'.join(f'{cat.sheet(s).file}/{cat.sheet(s).name}' for s in x['sources'])
                opt='采用'+where+'作为本批累计出货的实际来源'
                if opt in options:opt+='（实际列 '+str(x['sources'][0].get('columns'))+'）'
                options[opt]=x
            marker='历史出货来源确认（'+str(period)+' / '+fingerprint([x['sources'] for x in full])[:16]+'）'
            answers=[b['authority'] for b in cat.blocks.values() if isinstance(b.get('authority'),dict) and b['authority'].get('kind')=='question_answer'
                and b['authority'].get('owner')=='reference_mapping' and str(b['authority'].get('question','')).startswith(marker) and b['authority'].get('value') in options]
            if len(answers)==1:answer=answers[0];chosen=options[answer['value']]
            else:
                signatures={opt:actual_history_signature(x) for opt,x in options.items()};example=None
                for k in sorted(set().union(*(set(v) for v in signatures.values())),key=str):
                    if len({sig.get(k) for sig in signatures.values()})==1:continue
                    values={opt:{'has_activity':k in sig and sig[k][1],'amount':str(sig[k][0]) if k in sig else None}
                            for opt,sig in signatures.items()}
                    example={'month':k[0],'group':k[1],'sources':values,'compares_zero_rows':compare_zeros};break
                raise ProgramError('找到多份都能对上本期销售的完整历史来源，但早期月份实际金额或活动月份不同；需要确认本批采用哪份原件',owner='reference_mapping',kind='material',rules=axes['definition_rules'],details={'failure_code':'source_history_coverage','actual_material_conflict':True,'history_choice_marker':marker,'history_choice_options':list(options),'history_choice_example':example,'actual_sources':[s for x in full for s in x['sources']]})
    if chosen is None and not full and actual_candidates:
        best=[x for x in actual_candidates if x['months']==set().union(*(y['months'] for y in actual_candidates))]
        if len(best)==1:
            missing=required-best[0]['months'];marker='历史出货范围确认（'+str(period)+' / '+fingerprint({'sources':best[0]['sources'],'missing':sorted(missing),'axes':axes})[:16]+'）'
            if any(x.get('error') or missing&set(x.get('months',[])) for x in observed):
                raise ProgramError('材料中已观察到历史记录或无法核对的候选；须先解决真实历史来源/当期销售勾稽问题，不可直接确认这些月份没有出货',owner='reference_mapping',kind='binding',rules=axes['definition_rules'],details={'failure_code':'source_history_coverage','missing_months':sorted(missing),'observed_alternatives':observed})
            option,answer=_missing_history_answer(cat,marker,missing)
            if answer:chosen=best[0]
            else:
                raise ProgramError('真实历史出货尚有月份缺口；需要核对是否没有出货或材料缺失，不能用本月出货替代年初累计',owner='reference_mapping',kind='material',rules=axes['definition_rules'],details={'failure_code':'source_history_coverage','actual_material_conflict':True,'required_months':sorted(required),'actual_months':sorted(best[0]['months']),'missing_months':sorted(missing),'actual_sources':best[0]['sources'],'observed_alternatives':observed,'confirmation_marker':marker,'confirmation_option':option})
    if chosen is None:
        raise ProgramError('实际规则需要年初至各对象月的出货记录，但当前不能唯一证明哪份历史来源完整且与当期销售一致',owner='reference_mapping',kind='binding',rules=axes['definition_rules'],details={'failure_code':'source_history_coverage','required_months':sorted(required),'current_groups':len(current),'reconciling_sources':[{'sources':x['sources'],'months':sorted(x['months'])} for x in actual_candidates],'observed_alternatives':observed})
    result={'dataset':chosen['dataset'],'axes':axes,'where':deepcopy(chosen['where']),'sources':deepcopy(chosen['sources']),'generated':chosen['spec'] is not None,
            'actual_months':sorted(chosen['months']),'required_months':sorted(required),'current_groups_verified':len(current),'current_reconciliation_tolerance':str(TOLERANCE),'rules':[]}
    if compare_zeros and chosen['spec']:
        # The projected source may have earlier zero-only months not visible
        # in the selected primary transactions.
        from bonus_agent.history_activity import contrast
        if sample:=contrast(chosen['rows'],current,axes):
            result['activity_example']=sample
    if equivalent:result['exactly_equivalent_history_sources']=equivalent
    if answer:
        result['actual_financial_decision']={'id':answer['id'],'value':answer['value'],'scope':answer['scope']}
        result['rules']=[rid for rid,r in rules.items() if r['source'].get('file')=='本批实际财务答复' and r['source'].get('where')==answer['id']]
    if chosen['spec']:
        if chosen['dataset'] in reference['datasets'] and reference['datasets'][chosen['dataset']]!=chosen['spec']:
            previous=reference['datasets'][chosen['dataset']]
            if not _same_generated_history_core(previous,chosen['spec']):
                raise ProgramError('累计出货历史专用数据集ID与实际来源、字段或物理范围冲突；该ID只能由程序生成。若其他规则需要额外字段，请另行绑定实际数据集，不修改当前历史证明',owner='reference_mapping',kind='binding',
                    dataset=chosen['dataset'],rules=axes['definition_rules'],details={'failure_code':'source_history_contract_collision','actual_projection':chosen['spec'],'proposed_projection':previous,'actual_history_proof':result})
            if normalized_projection is not None:
                normalized_projection.update({'dataset':chosen['dataset'],'actual_axes':axes,
                    'proposed_projection_digest':fingerprint(previous),'actual_projection_digest':fingerprint(chosen['spec']),
                    'removed_additional_columns':sorted(set(previous['fields'])-set(chosen['spec']['fields'])),
                    'proposed_grain':previous.get('grain'),'actual_grain':chosen['spec']['grain']})
        reference['datasets'][chosen['dataset']]=chosen['spec']
    reference['history_contract']=deepcopy(result)
    return result
