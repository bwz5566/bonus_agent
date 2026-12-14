"""Source/schema assertions have actual program receipts, not fake metrics.

Exact declarations about a batch, workbook structure, input layout, and
validation policy are proved against the current catalog and input contracts.
They remain original-source obligations and review evidence, even when a
preceding node has already bound every table and the reference proposal is {}.
"""
from __future__ import annotations

from decimal import Decimal
import re

from openpyxl.utils import column_index_from_string
from bonus_agent.adaptive_rules import normalized,explicit_binding_assertions,explicit_formulas
from bonus_core.engine.adaptive import ProgramError


EFFECTS=frozenset(('declared_source_counts','workbook_manifest','global_layout','current_rule_scope','input_quality_contract','acceptance_checklist','physical_schema_manifest','reference_lookup','reference_key_comparison','policy_source_index'))
_CNUM=dict(zip('一二三四五六七八九十',range(1,11))) | {'两':2}
_WORDS=r'[\u3400-\u9fffA-Za-z_]{1,30}'
_COUNT=r'(?:\d+|[一二两三四五六七八九十])'


def _q(text):return normalized(text).strip('。；;.')
def _number(x):return _CNUM[x] if x in _CNUM else int(x)
def _list(x):return re.split(r'、|和|及|与|,',x)


def _counts(q):
    if not q.startswith('数据包含'):return None
    parts=_list(q.removeprefix('数据包含'));result=[]
    for part in parts:
        m=re.fullmatch(r'(?P<count>\d+)(?:名|位|笔|条|个|项|份)(?P<subject>'+_WORDS+r')',part)
        if not m:return None
        result.append({'subject':m['subject'],'count':int(m['count'])})
    return result if len(result)>=2 and len({x['subject'] for x in result})==len(result) else None


def _manifest(q):
    m=re.fullmatch(r'(?P<file>[^/\\:|]{1,120}\.xlsx?)包含(?P<names>[^。；;]{1,100}?)(?P<count>'+_COUNT+r')张表',q,re.I)
    if not m:return None
    names=_list(m['names']);n=_number(m['count'])
    return {'file':m['file'],'sheets':names} if len(names)==n and len(set(names))==n and all(re.fullmatch(_WORDS,x) for x in names) else None


def quality_contract(quote):
    """Whole, explicitly stated schema policy. No inferred field/value limits."""
    q=_q(quote);pieces=re.split(r'[。；;]',q);checks=[];gate=False
    for part in pieces:
        if re.fullmatch(r'唯一键(?:不允许|不得|不应)为空或重复',part):checks.append({'kind':'unique'});continue
        if re.fullmatch(r'所有关联键必须存在且唯一匹配',part):checks.append({'kind':'foreign'});continue
        if re.fullmatch(r'必填金额、日期、费率、系数不得为空',part):checks.append({'kind':'required_types'});continue
        if re.fullmatch(r'违反上述要求应说明具体表、行和字段,先补正材料,不应默认为0或继续给出完整发放结论',part):
            gate=True;continue
        if m:=re.fullmatch(r'(?P<field>'+_WORDS+r')(?:只|仅)允许(?P<values>(?:[“「\"][^”」\"]{1,40}[”」\"]){2,8})',part):
            values=re.findall(r'[“「\"]([^”」\"]+)[”」\"]',m['values']);checks.append({'kind':'enum','field':m['field'],'values':values});continue
        # This may be a combined independent nonnegative and ratio range
        # statement. Both clauses must be recognised, not only a substring.
        numeric=[]
        for clause in part.split(','):
            if m:=re.fullmatch(r'(?P<fields>'+_WORDS+r'(?:[、和及与]'+_WORDS+r')*)不得为负',clause):
                numeric.append({'kind':'bounds','fields':_list(m['fields']),'minimum':'0'});continue
            if m:=re.fullmatch(r'费率(?:与|和|及)系数在(?P<min>[+-]?\d+(?:\.\d+)?)至(?P<max>[+-]?\d+(?:\.\d+)?)之间',clause):
                if Decimal(m['min'])>Decimal(m['max']):return None
                numeric.append({'kind':'ratio_bounds','minimum':m['min'],'maximum':m['max']});continue
            return None
        checks.extend(numeric)
    # The failure policy links all preceding actual schema checks; isolated
    # generic advice or a partial exception is not consumed by this grammar.
    return {'checks':checks,'fail_closed':True} if gate and checks else None


def physical_schema_manifest(raw,*,native_header=None,allow_row=False):
    """Both the actual document table and its native row representation.

    Exact schema headers distinguish a table directory from a business rate
    or amount table. No declared financial field or unique key is inferred.
    """
    def cells(line):return [normalized(x) for x in line.strip().strip('|').split('|')]
    header=['表名','字段','唯一键'];lines=[x for x in raw.strip().splitlines() if x.strip()];rows=[]
    if not lines:return None
    if cells(lines[0])==header:
        lines=lines[1:]
        if lines and all(re.fullmatch(r'[-:]+',x) for x in cells(lines[0])):lines=lines[1:]
    elif not (allow_row or native_header and list(map(normalized,native_header))==header):return None
    for line in lines:
        p=cells(line)
        if len(p)!=3:return None
        table,fields,keys=p;fields=re.split(r'、|,',fields);keys=re.split(r'、|,|\+',keys)
        valid=lambda s:bool(re.fullmatch(r'[\u3400-\u9fffA-Za-z_0-9.()（）\-]{1,60}',s))
        if not valid(table) or not fields or not keys or not all(valid(x) for x in fields+keys) or not set(keys)<=set(fields) or len(set(fields))!=len(fields) or len(set(keys))!=len(keys):return None
        rows.append({'table':table,'fields':fields,'keys':keys})
    return rows or None


def reference_lookup_statement(quote):
    m=re.fullmatch(r'(?:根据|按)(?P<entity>订单|项目|合同|交易|工单|记录)(?:的)?(?P<key>'+_WORDS+r')(?:查找|查询|匹配)(?P<value>'+_WORDS+r')',_q(quote))
    return {'entity':m['entity'],'key':m['key'],'value':m['value']} if m and m['key']!=m['value'] else None


def assertion_spans(raw,*,unit=None,include_schema_lookup=True,include_reference_evidence=True):
    if include_reference_evidence:
        from bonus_agent.adaptive_reference_evidence import reference_evidence_spans
        if proof:=reference_evidence_spans(raw):
            # Whole linked literal contracts are safe to own here; partial
            # spans are combined with the remaining existing recognizers.
            if proof[0][0]==0 and proof[0][1]==len(raw):return proof
        else:proof=[]
    else:proof=[]
    if include_schema_lookup and (schema:=physical_schema_manifest(raw,native_header=(unit or {}).get('table_header'))):
        return [(0,len(raw),'physical_schema_manifest',schema)]
    if q:=quality_contract(raw):return [(0,len(raw),'input_quality_contract',q)]
    result=list(proof);layout=explicit_binding_assertions(raw);formulas=explicit_formulas(raw)
    for part in re.finditer(r'[^。；;\n]+(?:[。；;]|$|\n)',raw):
        q=_q(part.group());kind=None;detail=None
        if detail:=_counts(q):kind='declared_source_counts'
        elif detail:=_manifest(q):kind='workbook_manifest'
        elif include_schema_lookup and (lookup:=reference_lookup_statement(q)) and any(lookup['value'] in normalized(f) for f in formulas):kind='reference_lookup';detail=lookup
        elif re.fullmatch(r'(?:以下|下列)(?:口径|规则)是本(?:批|期)唯一(?:计算|核算)规则',q):kind='current_rule_scope';detail={'current_materials_only':True}
        elif re.fullmatch(r'验收重点包括[^。；;=<>%]{1,240}',q) and not re.search(r'必须|一律|固定|应按|不得|只能|若|如果|[0-9]',q):
            kind='acceptance_checklist';detail={'independent_review_focus':q.removeprefix('验收重点包括')}
        else:
            observed=[a for a in layout if a['source'] in q]
            # A recognised physical directive is not a second calculation.
            # Require that removing the recognised terms leaves only the
            # literal input/layout connective, never another obligation.
            if observed:
                remain=q
                for a in observed:remain=remain.replace(a['source'],'',1)
                if re.fullmatch(r'(?:(?:所有|全部|各)(?:输入|业务|工作|数据)*表(?:的)?)?[,，、;；]*',remain):
                    kind='global_layout';detail={'assertions':observed}
        if kind and not any(a<=part.start()<b for a,b,_,_ in result):result.append((part.start(),part.end(),kind,detail))
    return result


def _headers(cat,ds,field):
    from bonus_agent.adaptive_sources import physical_field_columns
    values=[]
    for src in ds['sources']:
        sh=cat.sheets[src['sheet']]
        for col in physical_field_columns(src,field):
            values.append((normalized(str(sh.header_label(src,column_index_from_string(col),verify=True))),sh.file+'/'+sh.name+'!'+col+str(src['header_row'])))
    return values


def _rate_heading(h):return bool(re.search(r'(?:费率|提成率|佣金率|奖励率|奖金率|计奖率|系数)$',h))


def _attach(item,rid):item['rules']=list(dict.fromkeys(item.get('rules',[])+[rid]))
def _bound(item,kind,value):
    n=Decimal(value);old=item.get(kind)
    try:replace=old is None or (Decimal(str(old))<n if kind=='minimum' else Decimal(str(old))>n)
    except (ValueError,ArithmeticError):replace=True  # the source supplied the exact valid bound
    if replace:item[kind]=int(n) if n==int(n) else str(n)


def apply_quality_contracts(cat,datasets,rules,*,owner,complete=False):
    """Normalise actual schema constraints on every real bound field.

    The candidate is still independently reviewed and read from real files.
    Full-source matching is required before the basis can be approved.
    """
    result={}
    for rid,r in rules.items():
        if r.get('source_effect')!='input_quality_contract':continue
        spec=quality_contract(r['quote']);assert spec is not None;receipt=[]
        fields=[(did,ds,f,field,_headers(cat,ds,f)) for did,ds in datasets.items() for f,field in ds['fields'].items()]
        def fail(msg,**detail):raise ProgramError(msg,owner=owner,kind='binding',rules=[rid],details={'failure_code':'source_quality_contract','actual_source':r['quote'],**detail})
        for check in spec['checks']:
            kind=check['kind'];paths=[]
            if kind=='unique':
                for did,d in datasets.items():
                    g=d['grain']
                    if g['kind']!='unique':continue
                    g['duplicates']='error';_attach(g,rid);paths.append(['datasets',did,'grain'])
                    for f in g['keys']:d['fields'][f]['nullable']=False;_attach(d['fields'][f],rid);paths.append(['datasets',did,'fields',f])
            elif kind=='foreign':
                for did,d in datasets.items():
                    for j,rel in enumerate(d.get('relationships',[])):
                        rel['cardinality']='exactly_one';_attach(rel,rid);paths.append(['datasets',did,'relationships',j])
            else:
                matched=set()
                for did,ds,f,field,headers in fields:
                    h={x[0] for x in headers};hits=set()
                    if kind=='bounds':hits=h&set(check['fields'])
                    elif kind=='enum':hits=h&{check['field']}
                    elif kind=='ratio_bounds' and h and all(_rate_heading(x) for x in h):
                        if field['kind'] not in ('ratio','number'):fail('原文规定费率/系数为数值范围，实际字段却不是数值类型',dataset=did,field=f,actual_columns=headers)
                        hits=h
                    elif kind=='required_types' and (field['kind'] in ('money','date','month') or field['kind']=='ratio' and any(_rate_heading(x) for x in h)):
                        # A proven explicit optional-field rule must not be
                        # overridden by a generic statement about REQUIRED fields.
                        optional=any((other.get('source_effect')=='preserve_source_null' or re.search(r'允许为空|可以为空|可为空|可空|保留空值|空值保留',other['quote']))
                                     and any(x in normalized(other['quote']) for x in h) for other in rules.values())
                        if not optional:hits=h
                    if not hits:continue
                    if kind in ('bounds','enum') and h-hits:fail('同一逻辑字段跨物理来源的列名不一致，无法证明全局约束适用到每张表',dataset=did,field=f,actual_columns=headers)
                    if kind in ('bounds','ratio_bounds'):
                        for bound in ('minimum','maximum'):
                            if bound in check:_bound(field,bound,check[bound])
                    elif kind=='enum':field['allowed']=list(check['values'])
                    elif kind=='required_types':field['nullable']=False
                    _attach(field,rid);matched.update(hits);paths.append(['datasets',did,'fields',f])
                expected=set(check.get('fields',[]))|({check['field']} if 'field' in check else set())
                if complete and expected-matched:fail('原文明确约束的字段尚未绑定到实际物理列',missing_fields=sorted(expected-matched))
                if complete and kind=='ratio_bounds' and not paths:fail('原文明确费率/系数范围，但未找到真实费率/系数物理字段')
            receipt.append({'constraint':check,'paths':paths})
        result[rid]={'checks':receipt,'fail_closed':spec['fail_closed']}
    return result


def _count_subject_matches(cat,ds,subject):
    subs={subject}|({'员工','人员'} if subject in ('员工','人员') else set())
    names=[normalized(cat.sheets[s['sheet']].name) for s in ds['sources']]
    if names and all(any(n==sub or n.startswith(sub) for sub in subs) for n in names):return True
    if ds['grain']['kind']=='unique' and len(ds['grain']['keys'])==1:
        h={x[0] for x in _headers(cat,ds,ds['grain']['keys'][0])}
        return bool(h and all(any(re.fullmatch(re.escape(sub)+r'(?:编号|编码|号|ID)',x,re.I) for sub in subs) for x in h))
    return False


def processing_overview_rule(rule):
    # This is a *whole* workflow-navigation sentence, not a formula, source
    # field, selection condition or a rule naming an indicator. The adjacent
    # substantive provisions remain independent obligations.
    if (rule.get('phase')!='reference_mapping' or rule.get('level')!='source' or rule.get('operation')!='binding'
        or rule.get('formula') or rule.get('source_effect') or rule.get('binding_assertions')):return False
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_q(rule['quote']))
    prefix=r'(?:对应|按照|依据|根据|按)(?:实际|本期|当前)?(?:激励|业务|核算|计奖)?(?:制度|规则)(?:文件)?'
    source=r'(?:实际|本期|当前)?(?:原始|业务|输入)数据'
    action=r'(?:处理|核对|整理)'
    return bool(re.fullmatch(prefix+r'[,，](?:对'+source+r'(?:进行)?'+action+'|'+action+source+r')[,，](?:明确|确定|建立)(?:各项|所需|实际)?(?:核算|计奖|计算)指标',q))


def source_assertion_receipts(cat,inventory,rules,datasets,inputs,layout_receipts,quality_receipts,*,population=None,period=None,source_checks=None,redundant_checks=None,workflow_overview=False):
    """All current-source declarations checked after complete source import."""
    results={}
    for rid,r in rules.items():
        kind=r.get('source_effect')
        from bonus_agent.adaptive_reference_evidence import EFFECTS as REFERENCE_EFFECTS,reference_observation,policy_locator,prove_reference_comparison,prove_policy_index,explicit_recipient_sources
        if kind not in EFFECTS|REFERENCE_EFFECTS:continue
        q=_q(r['quote']);paths=[];evidence={'kind':kind,'actual_source':r['quote']}
        def fail(msg,*,material=False,**detail):raise ProgramError(msg,owner='reference_mapping',kind='material' if material else 'binding',rules=[rid],dataset=detail.get('dataset'),location=r['source']['file']+'/'+r['source']['where'],details={'failure_code':'source_assertion_mismatch','actual_source':r['quote'],'source_unit':r['unit'],'actual_material_conflict':material,**detail})
        def bound_field(ds,heading):
            from bonus_agent.adaptive_sources import physical_field_columns
            matches=[f for f in ds['fields'] if (columns:=_headers(cat,ds,f)) and all(physical_field_columns(src,f) for src in ds['sources']) and all(h==heading for h,_ in columns)]
            return matches[0] if len(matches)==1 else None
        if kind=='reference_key_comparison':
            demand=reference_observation(r['quote'])
            if not demand or not population or period is None:fail('实际来源比较缺少可重放的范围或完整原文')
            evidence,paths=prove_reference_comparison(cat,datasets,inputs,population,period,r,demand,authorities=explicit_recipient_sources(cat,rules))
        elif kind=='policy_source_index':
            demand=policy_locator(r['quote'])
            if not demand:fail('实际制度索引缺少完整原文')
            evidence,paths=prove_policy_index(cat,r,demand)
        elif kind=='global_layout':
            if rid not in layout_receipts:fail('原文全表布局没有实际物理校验回执')
            evidence.update(layout_receipts[rid]);paths=layout_receipts[rid]['paths']
        elif kind=='input_quality_contract':
            if rid not in quality_receipts:fail('原文全局质量约束尚未执行')
            evidence.update(quality_receipts[rid]);paths=[p for c in evidence['checks'] for p in c['paths']]
            evidence['actual_import_validated']=True
        elif kind=='workbook_manifest':
            m=_manifest(q);assert m;actual={sid:sh.name for sid,sh in cat.sheets.items() if normalized(sh.file)==m['file']}
            if set(map(normalized,actual.values()))!=set(m['sheets']):fail('规则列明的工作簿或工作表与实际上传文件不一致，请核对材料版本',material=True,expected=m,actual=actual)
            paths=[['source_catalog','sheets',sid] for sid in actual];evidence.update(expected=m,actual=actual)
        elif kind=='physical_schema_manifest':
            rows=physical_schema_manifest(r['quote'],allow_row=True);assert rows
            observed=[]
            for row in rows:
                candidates=[did for did,ds in datasets.items() if ds['sources'] and all(normalized(cat.sheets[s['sheet']].name)==row['table'] for s in ds['sources'])]
                if len(candidates)!=1:fail('原文表结构目录中的真实工作表未唯一绑定',expected=row,candidate_datasets=candidates)
                did=candidates[0];ds=datasets[did];fields={name:bound_field(ds,name) for name in row['fields']}
                if None in fields.values():fail('原文明确列名未绑定到该表的真实物理列',dataset=did,expected=row,actual_fields=fields)
                actual_keys=ds['grain']['keys'];required_keys=[fields[k] for k in row['keys']]
                if ds['grain']['kind']!='unique' or ds['grain']['duplicates']!='error' or set(actual_keys)!=set(required_keys):
                    fail('实际数据集的唯一键与原文表结构目录不一致',dataset=did,expected=row,actual_grain=ds['grain'])
                paths.extend(['datasets',did,'fields',field] for field in fields.values());paths.append(['datasets',did,'grain'])
                observed.append({'declared_table':row['table'],'dataset':did,'actual_fields':fields,'actual_keys':actual_keys,'physical_columns':{name:_headers(cat,ds,field) for name,field in fields.items()}})
            evidence['verified_schema_rows']=observed
        elif kind=='reference_lookup':
            spec=reference_lookup_statement(r['quote']);assert spec and population
            root=population['dataset']
            named=[did for did,ds in datasets.items() if ds['sources'] and
                   all(normalized(cat.sheets[s['sheet']].name)==spec['entity'] for s in ds['sources'])]
            if len(named)>1:fail('原文指定的查找对象未能唯一绑定到实际表',expected=spec,candidate_datasets=named)
            primary=named[0] if named else root
            main=datasets[primary];key=bound_field(main,spec['key'])
            if key is None:fail('原文指定的查找对象缺少真实物理查询键',dataset=primary,expected=spec)
            if primary!=root:
                # For a secondary key source, prove the entire link back to
                # the current object. A matching column name alone never
                # authorizes a cartesian join or an arbitrary first detail.
                join={}
                for pk in population['keys']:
                    headers={h for h,_ in _headers(cat,datasets[root],pk)}
                    fk=bound_field(main,next(iter(headers))) if len(headers)==1 else None
                    if not fk or fk in join:
                        fail('明细查找键缺少到主对象的完整唯一关联，请核对两表的实际列',dataset=primary,
                             expected=spec,primary_key=pk,actual_headers=sorted(headers))
                    join[fk]={'key':pk}
                if not join:fail('缺少明细到主对象的关联键',expected=spec)
                evidence.update(population_dataset=root,required_source_match=join)
            choices=[]
            for did,ds in datasets.items():
                if did in (primary,root) or ds['grain']['kind']!='unique' or ds['grain']['duplicates']!='error':continue
                ref_key=bound_field(ds,spec['key']);ref_value=bound_field(ds,spec['value'])
                if ref_key and ref_value and ds['grain']['keys']==[ref_key]:choices.append((did,ref_key,ref_value))
            if len(choices)!=1:fail('原文要求按真实键查找指定值，尚未找到唯一的真实参考字段和唯一键',dataset=primary,expected=spec,candidate_datasets=choices)
            did,ref_key,ref_value=choices[0];target_values={row.values[ref_key] for row in inputs.datasets[did].rows}
            # A source lookup for current calculated objects is not proof
            # that excluded/history rows must also match. The executing
            # calculation query and any explicit global FK validate scope.
            paths=[['datasets',primary,'fields',key],['datasets',did,'fields',ref_key],['datasets',did,'fields',ref_value],['datasets',did,'grain']]
            for fk,pk in evidence.get('required_source_match',{}).items():
                paths.extend([['datasets',primary,'fields',fk],['datasets',root,'fields',pk['key']]])
            evidence.update(source_lookup=spec,primary_dataset=primary,primary_field=key,reference_dataset=did,reference_key=ref_key,reference_value=ref_value,actual_key_population=len(target_values),formula_usage_pending=True)
        elif kind=='declared_source_counts':
            observations=[]
            for item in _counts(q):
                candidates=[did for did,ds in datasets.items() if _count_subject_matches(cat,ds,item['subject'])]
                if len(candidates)!=1:fail('规则声明的原始记录数量不能唯一对应真实数据表，请核对表名或实际材料',subject=item['subject'],candidate_datasets=candidates)
                did=candidates[0];actual=len(inputs.datasets[did].rows)
                if actual!=item['count']:
                    diag=inputs.diagnostics[did];sources=diag.get('sources',[]);raw=sum(x['physical_rows']-x['blank'] for x in sources)
                    # A candidate that skipped real rows must first fix its
                    # binding, not ask the user to approve the missing amount.
                    physical_complete=bool(sources and not diag.get('excluded') and len({x['sheet'] for x in sources})==len(sources) and raw==actual)
                    fail('材料中的数据数量与规则说明不一致；请核对实际材料或绑定范围，不按声明数字删减真实记录',material=physical_complete,
                         subject=item['subject'],expected=item['count'],actual=actual,physical_nonblank_rows=raw,dataset=did,actual_sources=[{'file':x['file'],'sheet':x['name'],'range':x['range']} for x in sources])
                observations.append({**item,'dataset':did,'actual_count':actual});paths.append(['datasets',did])
            evidence['observations']=observations
        elif kind=='current_rule_scope':
            evidence.update(current_loaded_rule_files=sorted({v['source']['file'] for v in rules.values()}),note='实际当前原文与真实授权；历史候选只可重新验证，不是本批规则')
            paths=[['rule_catalog','current_source_rules']]
        elif kind=='acceptance_checklist':
            evidence.update(review_focus=q.removeprefix('验收重点包括'),requires_independent_basis_and_person_review=True)
            paths=[['review','basis_and_settlement']]
        results[rid]={'components':[{'phase':'reference_mapping','path':p} for p in paths], 'execution_evidence':evidence}
    if workflow_overview:
        for rid,r in rules.items():
            if not processing_overview_rule(r):continue
            # Concrete proof of the completed source stage; retain every
            # substantive indicator, formula and amount review as an
            # independent downstream release obligation.
            if not datasets or inputs is None or not set(datasets)<=set(inputs.datasets):
                raise ProgramError('总流程说明中的真实原始数据尚未全部完成导入校验',owner='reference_mapping',kind='coverage',rules=[rid])
            pending=sorted(k for k,x in rules.items() if x['phase'] in ('project_policy','coefficient_policy','hold_policy'))
            if not pending:raise ProgramError('实际原文要求明确核算指标，当前还没有独立计算义务',owner='project_policy',kind='coverage',rules=[rid])
            results[rid]={'components':[{'phase':'reference_mapping','path':['datasets',did]} for did in sorted(datasets)],
                'execution_evidence':{'kind':'processing_overview','actual_rule':r['quote'],
                    'actual_imported_sources':sorted(datasets),'remaining_basis_rule_ids':pending,
                    'requires_complete_basis_rule_coverage_and_independent_review':True}}
    if source_checks is not None:
        from bonus_agent.source_proofs import typed_source_check_receipts
        # A recognised original may be proved deterministically before the
        # model proposes the same typed proof. Do not make two producers
        # compete for that obligation. Only an actual successful, complete
        # program proof of the exact same source can own the duplicate.
        # Other clauses still go through their full typed-proof validator.
        from bonus_agent.recovery import fingerprint
        correspondence={'reference_key_comparison':'key_coverage_comparison','policy_source_index':'policy_table_index'}
        typed_checks=source_checks
        if isinstance(source_checks,dict) and len(source_checks)<=32:
            typed_checks=dict(source_checks)
            for rid in set(source_checks)&set(results):
                spec=source_checks[rid];rule=rules[rid];proof=results[rid];evidence=proof['execution_evidence']
                kind=correspondence.get(rule.get('source_effect'))
                if (not kind or not isinstance(spec,dict) or spec.get('kind')!=kind
                    or spec.get('quote')!=rule['quote'] or evidence.get('actual_rule')!=rule['quote']
                    or evidence.get('kind')!=rule['source_effect'] or not proof['components']):
                    continue  # mismatch remains an actionable coverage error
                if kind=='policy_table_index' and spec.get('usage')!='tier':
                    continue  # a different funding-use contract is not a duplicate
                if redundant_checks is not None:
                    redundant_checks[rid]={'actual_rule':rule['quote'],'duplicate_operator':kind,
                        'proposed_check_digest':fingerprint(spec),'actual_program_proof_digest':fingerprint(proof),
                        'actual_program_proof':proof}
                typed_checks.pop(rid)
        typed=typed_source_check_receipts(cat,rules,datasets,inputs,population,period,typed_checks)
        if set(typed)&set(results):raise ProgramError('模型来源检查不能替代已实际核验的来源义务',owner='reference_mapping',kind='coverage',rules=sorted(set(typed)&set(results)))
        results.update(typed)
    return results


def validate_reference_lookup_usage(program,rules,formula_bindings,receipts):
    """Close the actual lookup across binding and calculation, not citation.

    The source declares the primary key/value names and a literal formula
    consumes that value. Prove the actual query reads its unique bound table
    with the current object's real physical key, then normal program and
    literal-formula verification evaluate every object.
    """
    for rid,record in receipts.items():
        evidence=record['execution_evidence']
        if evidence['kind']!='reference_lookup':continue
        spec=evidence['source_lookup'];rule=rules[rid]
        bindings=[(fid,b,expr) for fid,b in formula_bindings.items() if fid in rules and rules[fid]['unit']==rule['unit'] and rules[fid].get('formula')
                  for symbol,expr in b.get('symbols',{}).items() if normalized(symbol)==spec['value']]
        if not bindings:raise ProgramError('真实查找值尚未进入同一原文的实际字面公式，不能只证明参考表存在',owner='project_policy',kind='coverage',rules=[rid],
            details={'failure_code':'source_binding_evidence','actual_source_rule':rule['quote'],'required_symbol':spec['value']})
        proofs=[]
        for fid,b,expr in bindings:
            mid=expr.get('ref') if isinstance(expr,dict) and set(expr)=={'ref'} else None
            metric=program.metrics.get(mid,{});actual=program.resolve_metric_alias(metric.get('expr'))
            q=actual.get('query') if isinstance(actual,dict) and set(actual)=={'query'} else None
            owner=metric.get('owner',rules[fid]['phase']);ref_key=evidence['reference_key'];primary_field=evidence['primary_field']
            def fail(msg):raise ProgramError(msg,owner=owner,kind='coverage',metric=mid,rules=[rid,fid],details={'failure_code':'source_binding_evidence','actual_source_rule':rule['quote'],'actual_query':actual,'required_reference_dataset':evidence['reference_dataset'],'required_reference_key':ref_key,'required_reference_value':evidence['reference_value'],'required_primary_field':primary_field})
            if not isinstance(q,dict) or q.get('dataset')!=evidence['reference_dataset'] or q.get('value')!={'field':evidence['reference_value']} or q.get('aggregate') not in ('unique','max','min','sum','first','last') or q.get('where') not in (None,True) or set(q.get('match',{}))!={ref_key}:
                fail('实际公式的查找值没有从已核验的真实参考表及唯一键读取，必须修复实际取数指标')
            m=q['match'][ref_key];origin=program.resolve_metric_alias(m)
            link=evidence.get('required_source_match')
            primary_match=not link and m=={'key':primary_field} and primary_field in program.keys
            if isinstance(origin,dict) and set(origin)=={'query'}:
                pq=origin['query']
                primary_match=bool(pq.get('dataset')==(evidence['primary_dataset'] if link else '$project')
                    and pq.get('value')=={'field':primary_field} and pq.get('aggregate')=='unique'
                    and pq.get('match',{})==(link or {}) and pq.get('where') in (None,True)
                    and (not link or (pq.get('empty')=='error' and pq.get('nulls')=='error')))
            if not primary_match:fail('实际取数使用的主对象匹配字段与原文指定的真实物理键不一致')
            proofs.append({'formula_rule':fid,'actual_metric':mid,'actual_query':q,'actual_primary_binding':m,'actual_primary_source':origin,'producer':owner})
        evidence['formula_usage_pending']=False;evidence['verified_formula_use']=proofs
