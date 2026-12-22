"""Independent membership proof for a completely declared raw population.

Period containment is necessary but not sufficient: a model can add an
unauthorised in-period restriction and still pass every money reconciliation.
Where actual sources explicitly specify the complete physical partitions and
the eligibility/exclusion grammar is fully understood, enumerate expected
physical rows *without* using the candidate's filters, skips or result values.
Unknown business restrictions are never silently erased by this proof.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import re

from openpyxl.utils import column_index_from_string,get_column_letter
from bonus_agent.adaptive_rules import normalized,primary_population_invariants
from bonus_agent.adaptive_sources import convert_value
from bonus_agent.adaptive_scope import expression_fields,_local_predicate,_zero,_clean
from bonus_agent.rule_routing import literal_marker_groups
from bonus_agent.commission_sources import string
from bonus_agent.recovery import fingerprint
from bonus_core.data.period import Period,parse_declared_period
from bonus_core.engine.adaptive import Context,ProgramError


def _declared_period(quote):
    result=[]
    for part in re.split(r'[。；;]',_clean(quote)):
        if m:=re.fullmatch(r'(?:本次|本批|本)?(?:核算|计奖|计提|统计)(?:期间|周期|范围)(?:为|是|:)(.+)',part):
            if period:=parse_declared_period(m[1]):result.append(period);continue
        # The actual inventory preface is descriptive, not a second
        # eligibility restriction. Never absorb arbitrary companion rules.
        if not re.fullmatch(r'(?:本|该)(?:目录|文件夹|材料包)(?:仅|只)?包含[^。；;]{1,100}',part) or re.search(r'(?:仅|只)(?:核算|计算|计入|参与|纳入)|排除|剔除|资格|方可|才(?:计算|参与|核算)|不参与',part):return None
    return result[0] if len(result)==1 else None


def _grouping(quote):
    q=_clean(quote)
    # A grouping instruction does not remove any original transaction.
    return bool(re.search(r'(?:字段|列|键|条件)(?:条件)?相同.{0,20}(?:归为|归并为|合并为|归集为)(?:一个|同一)(?:项目|订单|合同|交易|业务对象)',q)
        and not re.search(r'不参与|排除|剔除|不计算|不计入|筛选|仅保留|只保留|资格|未回款|(?:才|方可)(?:参与|核算|计算|计入|纳入)',q))


def _source_expected(catalog,scope,rules,period,partitions):
    """Exact supported source-only grammar; otherwise do not claim closure."""
    if not partitions or any(not re.search(r'(?:全部物理行(?:均|都)?保留|保留[^。；;]{0,18}全部物理行)',normalized(p.get('quote',''))) for p in partitions.values()):return None
    selected=Period.parse(str(period));pop=scope['population'];ds=scope['datasets'][pop['dataset']]
    if selected is None or selected.start.year!=selected.end.year:return None
    actual_scope={rid:r for rid,r in rules.items() if r.get('phase')=='scope_mapping'}
    declarations={rid:r['quote'] for rid,r in actual_scope.items() if _declared_period(r['quote'])==selected}
    if not declarations:return None
    all_periods=[p for r in actual_scope.values() if (p:=_declared_period(r['quote'])) is not None]
    if any(p!=selected for p in all_periods):return None
    window_months=set(range(selected.start.month,selected.end.month+1));fields={p['field'] for p in partitions.values()}
    if len(fields)!=1 or any(set(m for part in p['declared_partitions'] for m in part)!=window_months for p in partitions.values()):return None
    month_field=next(iter(fields));srcs=ds['sources']
    if ds['grain']['kind']!='detail' or ds['grain'].get('keys') or len({s['sheet'] for s in srcs})!=len(srcs) or any(s.get('unpivot') or month_field not in s['columns'] for s in srcs):return None
    claimed=set(declarations)|set(partitions)|set(primary_population_invariants(actual_scope))
    marker_rules={rid:m for rid,r in actual_scope.items() if (m:=literal_marker_groups(r['quote'],period=period))}
    claimed.update(marker_rules)
    marks={tuple((normalized(h),val) for h,val in tests) for groups in marker_rules.values() for tests,_ in groups}
    singles={tests[0] for tests in marks if len(tests)==1}
    zero_rules={rid:z for rid,r in actual_scope.items() if (z:=_zero(r['quote'],singles))};claimed.update(zero_rules)
    # Claim no full membership if a genuine remaining population restriction
    # is outside this exact grammar. In particular no proposed additional
    # exclusion is discarded merely because it contains a month field.
    for rid,r in actual_scope.items():
        if rid in claimed:continue
        q=_clean(r['quote'])
        if _grouping(r['quote']) or r.get('operation') in ('binding','validation','parameter') and re.search(r'匹配|关联|获取|来源|字段|主键|外键|读取|取值|保留.*空',q) and not re.search(r'不参与|排除|剔除|不计算|不计入|仅保留|只保留|仅核算|只核算|参与条件|资格|(?:才|方可)(?:参与|核算|计算|计入|纳入)',q):claimed.add(rid)
        else:return None
    expected={};raw_counts=Counter();eligible_counts=Counter();excluded=Counter();seen_marks=set();seen_zeros=set()
    for src in srcs:
        s=catalog.sheet(src);header=s.header_values(src);month=src['columns'][month_field];month=month['column'] if isinstance(month,dict) else month;mc=column_index_from_string(month)
        markers=[];zeros=[]
        for group in sorted(marks):
            # Reconstruct the expected raw row membership independently of
            # the actual bound skip list, including the complete conjunction.
            tests=[]
            for h,value in group:
                cols=[i for i,v in enumerate(header,1) if v is not None and normalized(v)==h]
                if len(cols)>1:return None
                if cols:tests.append((cols[0],h,value))
            if tests:
                if len(tests)!=len(group):return None
                markers.append(tests);seen_marks.add(group)
        for h in set(zero_rules.values()):
            # A literal zero is unit-invariant. A unique actual header
            # such as "amount (base currency)" can implement the original
            # unqualified amount term; two physical variants remain ambiguous.
            cols=[i for i,v in enumerate(header,1) if v is not None and (normalized(v)==h or re.sub(r'\([^()]*\)$','',normalized(v))==h)]
            if len(cols)!=1:return None
            zeros.append((cols[0],h));seen_zeros.add(h)
        # The actual partition proof checked every nonempty physical row
        # after the real original header, not a candidate end_row/skip.
        headers=set(s.header_indices(src))
        for n in range(min(headers)+1,len(s.rows)+1):
            if n in headers or all(v in (None,'') for v in s.rows[n-1]):continue
            loc=f'{s.file}/{s.name}!{n}';mv=convert_value(s.literal(n,mc),ds['fields'][month_field],location=loc)
            raw_counts[mv]+=1;inside=selected.contains(mv)
            if inside is None:raise ProgramError('实际物理月份不能确定本期成员资格',owner='scope_mapping',kind='data',location=loc,details={'actual_value':mv,'period':str(period)})
            if not inside:excluded['outside_period']+=1;continue
            if hit:=next((tests for tests in markers if all(string(s.literal(n,c,merge='group'))==v for c,_,v in tests)),None):
                excluded['literal_marker:'+' & '.join(h+'='+v for _,h,v in hit)]+=1;continue
            if hit:=next((h for c,h in zeros if convert_value(s.literal(n,c,display=True),{'kind':'number','unit':'raw','nullable':False},location=loc+' '+get_column_letter(c))==0),None):excluded['literal_zero:'+hit]+=1;continue
            if loc in expected:return None
            expected[loc]=mv;eligible_counts[mv]+=1
    if seen_marks!=marks or seen_zeros!=set(zero_rules.values()):return None
    return expected,{'kind':'actual_source_population_membership','source_rules':{rid:actual_scope[rid]['quote'] for rid in sorted(claimed)},
        'actual_period':selected.label,'month_field':month_field,'physical_raw_rows_by_month':dict(raw_counts),'required_eligible_rows_by_month':dict(eligible_counts),
        'actual_exclusions':dict(excluded),'required_eligible_rows':len(expected),'required_row_identity_digest':fingerprint(sorted(expected.items()))}


def verify_primary_population_membership(catalog,scope,rules,period,program,partitions,*,allow_repair=False):
    """Return exact local proof; repair only an independently disproved month term."""
    result=_source_expected(catalog,scope,rules,period,partitions)
    if result is None:return None
    expected,proof=result;required=Counter(expected.items());field=proof['month_field'];pop=scope['population']
    actual=Counter((r.source,r.values[field]) for r in program._population_rows)
    proof['actual_selected_rows_by_month']=dict(Counter(r.values[field] for r in program._population_rows))
    proof['actual_selected_rows']=sum(actual.values());proof['actual_row_identity_digest']=fingerprint(sorted((r.source,r.values[field]) for r in program._population_rows))
    if actual==required:return proof
    original=deepcopy(pop['where'])
    if allow_repair:
        def terms(x):return [t for v in x.get('args',[]) for t in terms(v)] if isinstance(x,dict) and x.get('op')=='and' else [x]
        current=terms(original);keep=[];removed=[];eligible=[r for r in program.sales.rows if r.source in expected]
        for term in current:
            # Only a real isolated date/month predicate that demonstrably
            # rejects independently eligible rows is eligible for removal.
            if _local_predicate(term) and expression_fields(term)=={field} and any(not program._bool(program.eval(term,Context(row=row))) for row in eligible):removed.append(term)
            else:keep.append(term)
        if removed:
            guard={'op':'in_period','args':[{'field':field}]}
            if guard not in keep:keep.append(guard)
            proposed=keep[0] if len(keep)==1 else {'op':'and','args':keep}
            trial=Counter((r.source,r.values[field]) for r in program.sales.rows if program._bool(program.eval(proposed,Context(row=r))))
            if trial==required:
                pop['where']=proposed;proof.update(normalized_month_predicate=True,previous_where=original,corrected_where=deepcopy(proposed),removed_unauthorised_month_terms=removed)
                return proof
    missing=required-actual;extra=actual-required
    raise ProgramError('当前主集合与实际明确的完整期间及原始记录排除规则不一致，存在遗漏或额外业务行；不能仅因项目总额闭合就通过。',owner='scope_mapping',kind='coverage',dataset=pop['dataset'],rules=list(proof['source_rules']),
        details={'failure_code':'source_population_membership_mismatch','actual_period':str(period),'actual_predicate':original,'independent_population_proof':proof,
                 'missing_rows':sum(missing.values()),'extra_rows':sum(extra.values()),'first_missing_actual_rows':[{'source':k,'month':m} for k,m in list(missing)[:8]],'first_extra_actual_rows':[{'source':k,'month':m} for k,m in list(extra)[:8]]})
