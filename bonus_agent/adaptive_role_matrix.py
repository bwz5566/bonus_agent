"""Source-backed role allocation matrices for the adaptive commission chain.

A native role table describes institutional rates, independently of roster
shares. Only a complete physical matrix with exact 100% vectors is recognized.
The model binds observed business categories and recipient fields; the
program constructs every rate from a real cell and rejects incomplete routes.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from copy import deepcopy
import re
import unicodedata

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError, contract, names
from bonus_core.data.numeric import scale_decimal


def _text(value):
    return unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()


def _label(value):
    return re.sub(r"\s+", "", _text(value))


def numeric_rate_line(raw):
    """One numeric prefix, optional explicit percent sign and branch label."""
    text = _text(raw)
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*([%‰]?)\s*(.*?)", text)
    if not match:
        return None
    token, percent, branch = match.groups()
    if "%" in branch or "‰" in branch or not token:
        return None
    try:
        value = Decimal(token)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return {"token": token + percent, "value": value, "explicit_percent": percent=='%', "branch": branch.strip(),
            **({'explicit_permille':True} if percent=='‰' else {})}


def _cell_parts(raw, default_percent=False, *, table=None, row=None, column=None, policies=None):
    lines = [(i, line) for i, line in enumerate(str(raw).splitlines(), 1) if line.strip()]
    if not lines:
        return None
    result = {}
    for i, line in lines:
        part = numeric_rate_line(line)
        if part is None:return None
        branch = part["branch"]
        if (len(lines)>1 and not branch) or branch in result:
            return None
        if table is None:  # historical frozen role contracts
            if part.get('explicit_permille') or not (part["explicit_percent"] or default_percent):return None
            unit,proof='percent','legacy'
        else:
            from bonus_agent.adaptive_role_units import resolve_role_unit,is_nonrole_value_suffix
            # A money/count/multiplier suffix must not masquerade as a
            # conditional role label (e.g. '25万元' is not a 25% share).
            if is_nonrole_value_suffix(branch):return None
            unit,proof=resolve_role_unit(table,row,column,part,policies or {})
            if unit is None:return None
        value = scale_decimal(part['value'],unit,quotient_representation=True)
        if value > 1:
            return None
        result[branch] = {"line": i if branch else None, "rate": str(value),'unit':unit,'unit_source':proof,'raw':part['token']}
    # A single labeled line is a conditional cell, not an unconditional rate.
    return result


def _default_percentage(rule):
    quote = _text(rule.get("quote", ""))
    return bool(re.search(r"角色|分成|份额|比例", quote)
                and re.search(r"百分数|百分比|%", quote)
                and re.search(r"未标|未注明|无单位|裸数|默认", quote))


def recognize_role_matrix(catalog, units, rules, *, legacy=False):
    """Return a strictly proven, complete native role matrix or no recognition."""
    table_rules = defaultdict(lambda: defaultdict(list))
    for rid, rule in rules.items():
        unit = units.get(rule["unit"], {})
        if unit.get("table") and isinstance(unit.get("row"), int):
            table_rules[unit["table"]][unit["row"]].append(rid)
    if not table_rules:
        return None
    from bonus_agent.adaptive_role_units import table_policies,role_table_context,heading_label,role_category_alias_proofs
    legacy_defaults = sorted(rid for rid, rule in rules.items() if _default_percentage(rule)) if legacy else []
    rows, vectors, parameters, matrix_rules = {}, {}, {}, set(legacy_defaults)
    unit_evidence={};category_alias_proofs={}
    expected = None
    for tid, by_row in sorted(table_rules.items()):
        table = catalog.tables.get(tid)
        if table is None or len(table.rows)<3:
            return None
        policies={} if legacy else table_policies(table,rules)
        if not legacy and not (policies or role_table_context(table)):return None
        default_rules=legacy_defaults if legacy else sorted(policies)
        matrix_rules.update(default_rules)
        alias_rules={} if legacy else role_category_alias_proofs(table,rules)
        category_alias_proofs.update(alias_rules)
        matrix_rules.update(alias_rules)
        header = list(table.rows[0])
        if len(header)<2 or not all(_text(x) for x in header[1:]) or len(set(_label(x) for x in header[1:]))!=len(header)-1:
            return None
        # The entire physical role table is used. Do not guess a subset or
        # quietly turn a non-role table into a distribution matrix.
        if set(by_row) != set(range(2, len(table.rows)+1)):
            return None
        role_label=lambda v:_text(v) if legacy else heading_label(v)
        labels = [_label(role_label(row[0])) for row in table.rows[1:] if len(row)==len(header)]
        if len(labels)!=len(table.rows)-1 or not labels or not all(labels) or len(set(labels))!=len(labels):
            return None
        if expected is None:
            expected=set(labels)
        elif expected!=set(labels):
            return None
        row_ids = []
        for r, raw_label in enumerate(labels, 2):
            rid = "role_"+fingerprint(raw_label)[:12]
            role = rows.setdefault(rid, {"source_label": role_label(table.rows[r-1][0]), "rules": [], "sources": []})
            role["rules"] = sorted(set(role["rules"])|set(by_row[r])|set(default_rules)|set(alias_rules))
            role["sources"].append({"table":tid,"row":r,"label":_text(table.rows[r-1][0])})
            matrix_rules.update(by_row[r]);row_ids.append(rid)
        for c, heading in enumerate(header[1:], 2):
            column_rules={rid for rid,p in alias_rules.items() if p['column']==c}
            parsed = [_cell_parts(table.rows[r-1][c-1], bool(default_rules) or "%" in _text(heading)) if legacy else
                      _cell_parts(table.rows[r-1][c-1],table=table,row=r,column=c,policies=policies) for r in range(2,len(table.rows)+1)]
            if any(p is None for p in parsed):
                return None
            conditional = [set(p) for p in parsed if set(p)!={""}]
            if conditional and any(not group or "" in group or group!=conditional[0] for group in conditional):
                return None
            branches = sorted(conditional[0]) if conditional else [""]
            for branch in branches:
                rates, values = {}, {}
                for r, role_id, cell in zip(range(2,len(table.rows)+1),row_ids,parsed):
                    part = cell.get(branch) or cell.get("")
                    if part is None:
                        return None
                    source = {"table":tid,"row":r,"column":c}
                    if part["line"] is not None:
                        source["line"]=part["line"]
                    parameter_id="source_role_rate:"+fingerprint(source)[:16]
                    parameters[parameter_id]={"source":source,"kind":"ratio","unit":part['unit'],"rules":sorted(set(by_row[r])|set(default_rules)|column_rules)}
                    if not legacy:
                        unit_evidence[parameter_id]={'source':table.location(r,c),'raw':part['raw'],'unit':part['unit'],
                            'unit_source':part['unit_source'],'row_header':str(table.rows[r-1][0]),'column_header':str(heading),
                            'policy_rules':default_rules,'normalized_value':part['rate']}
                    rates[role_id]=parameter_id;values[role_id]=part["rate"]
                if sum((Decimal(v) for v in values.values()),Decimal(0))!=1:
                    return None
                vid="vector_"+fingerprint([tid,c,branch])[:16]
                vectors[vid]={"table":tid,"title":table.title,"column":c,"category":_text(heading) if legacy else heading_label(heading),"branch":branch,"rates":rates,"values":values}
    required={rid for rid,r in rules.items() if r.get('source_effect')=='role_category_alias_answer'}
    if required-set(category_alias_proofs):return None
    return {"rows":rows,"vectors":vectors,"parameters":parameters,"rule_ids":sorted(matrix_rules),**({} if legacy else {'unit_evidence':unit_evidence}),
            **({'category_alias_proofs':category_alias_proofs} if category_alias_proofs else {})}


def category_domains(basis, limit=24):
    """Exact counted categories from the current, already confirmed basis."""
    values = defaultdict(Counter)
    total=len(basis["projects"])
    for p in basis["projects"].values():
        for kind,group in (("key",p["key_values"]),("ref",p["metrics"])):
            for name,value in group.items():
                if type(value) in (str,bool):
                    values[kind+":"+name][value]+=1
    result={}
    for name,counts in values.items():
        if 0<len(counts)<=limit and sum(counts.values())==total:
            kind, ident=name.split(":",1)
            result[name]={"expression":{kind:ident},"values":[{"value":v,"projects":n} for v,n in counts.items()]}
    return result


def _op(name,*args): return {"op":name,"args":list(args)}


def _condition(selectors, values):
    parts=[_op("eq",selector,value) for selector,value in zip(selectors,values)]
    return True if not parts else parts[0] if len(parts)==1 else _op("and",*parts)


def _decision_tree(entries):
    if len(entries)==1:
        condition,parameter=entries[0]
        return {"param":parameter} if condition is True else _op("if",condition,{"param":parameter},None)
    mid=len(entries)//2;left,right=entries[:mid],entries[mid:]
    test=left[0][0] if len(left)==1 else _op("or",*(c for c,_ in left))
    return _op("if",test,_decision_tree(left),_decision_tree(right))


def compile_matrix_binding(matrix,basis,binding):
    contract(binding,required=("selectors","cases"),label="制度角色比例类别绑定",owner="roster")
    selectors=names(binding["selectors"],"实际项目类别指标","roster",nonempty=False)
    domains=category_domains(basis)
    if len(selectors)>4 or any(s not in domains for s in selectors):
        raise ProgramError("角色矩阵必须使用已核验的小类别指标，不得引用名单份额或虚构指标",owner="roster",kind="binding")
    exprs=[domains[s]["expression"] for s in selectors]
    observed={tuple(p["key_values" if "key" in e else "metrics"][next(iter(e.values()))] for e in exprs) for p in basis["projects"].values()}
    cases=binding["cases"]
    if not isinstance(cases,list) or not cases:
        raise ProgramError("角色矩阵缺少实际类别路由",owner="roster",kind="coverage")
    routes={}
    for case in cases:
        contract(case,required=("values","vector"),label="角色矩阵实际路由",owner="roster")
        vals=case["values"]
        if not isinstance(vals,list) or len(vals)!=len(exprs) or any(type(v) not in (str,bool) for v in vals) or case["vector"] not in matrix["vectors"]:
            raise ProgramError("角色矩阵路由使用了不存在的类别或源向量",owner="roster",kind="binding")
        key=tuple(vals)
        if key in routes:
            raise ProgramError("同一实际类别组合重复选择角色矩阵",owner="roster",kind="coverage")
        routes[key]=case["vector"]
    if set(routes)!=observed:
        raise ProgramError("角色矩阵未准确覆盖全部真实项目类别",owner="roster",kind="coverage",
                           details={"missing":[list(v) for v in sorted(observed-set(routes),key=str)],"extra":[list(v) for v in sorted(set(routes)-observed,key=str)]})
    # Conserving 100% is necessary but not sufficient: a wrong table or
    # missing conditional axis can also conserve every cent. Where the
    # current source labels uniquely prove routing, validate every object.
    inferred=infer_matrix_binding(matrix,basis)
    if inferred is not None:
        expected={tuple(c['values']):c['vector'] for c in inferred['cases']}
        expected_exprs=[domains[k]['expression'] for k in inferred['selectors']]
        def values(project,expressions):
            return tuple(project['key_values' if 'key' in e else 'metrics'][next(iter(e.values()))] for e in expressions)
        for key,project in basis['projects'].items():
            actual=routes[values(project,exprs)];required=expected[values(project,expected_exprs)]
            if actual!=required:
                raise ProgramError('制度角色比例路由与真实类别/分支原文不一致',owner='roster',kind='coverage',key=key,
                    details={'actual_vector':actual,'required_vector':required,'actual_categories':list(values(project,expected_exprs)),'required_selectors':inferred['selectors']})
    used=set();rates={}
    for rid,row in matrix["rows"].items():
        entries=[]
        for key,vid in routes.items():
            parameter=matrix["vectors"][vid]["rates"][rid]
            used.add(parameter);entries.append((_condition(exprs,key),parameter))
        rates[rid]={"rate":_decision_tree(entries),"rules":row["rules"]}
    return rates,{k:deepcopy(v) for k,v in matrix["parameters"].items() if k in used}


def contingent_candidate(rule):
    """A separate event/decision rule, not an extra current pool role."""
    quote=_text(rule.get("quote",""))
    return not rule.get("formula") and bool(
        re.search(r"当|若|如果|如遇|发生后|以后|后续|一事一议",quote)
        and re.search(r"之前|此前|以前|补发|補發|追回|恢复发放|清掉|清理|清偿|更换|更換|坏账|壞賬|一事一议|决策|決策|另行",quote)
    )


def normalize_matrix_scope(matrix,rules,datasets,scope,context_rule_ids=()):
    """Canonicalize harmless representation differences without changing any
    model judgment. The program owns the exact current clause set and maps
    real physical sheet IDs to their bound logical datasets.
    """
    contract(scope,required=('roles','deferred','person_program_required'),optional=('global_rules',),label='角色事件适用范围',owner='roster')
    if not isinstance(scope['roles'],dict) or not isinstance(scope['deferred'],dict):
        raise ProgramError('角色和条件规则范围必须为对象',owner='roster')
    allowed=set(rules)|set(context_rule_ids)
    def actual_ids(values):
        if not isinstance(values,list) or any(not isinstance(v,str) or v not in allowed for v in values):
            raise ProgramError('角色范围引用了不存在的实际规则ID',owner='roster',kind='coverage')
        return list(dict.fromkeys(v for v in values if v in rules))
    # Old model candidates may have listed already-known upstream contextual
    # rules. Those are not new personnel rules; compute the current set from
    # actual obligations instead of asking the model to enumerate it twice.
    if 'global_rules' in scope:actual_ids(scope['global_rules'])
    for rid,value in list(scope['roles'].items()):
        if isinstance(value,str):value={'label':value}
        contract(value,required=('label',),optional=('rules',),label='实际角色标签',owner='roster')
        scope['roles'][rid]={'label':value['label'],'rules':actual_ids(value.get('rules',[]))}
    physical=defaultdict(set)
    for name,dataset in datasets.items():
        for source in dataset.get('sources',[]):
            if source.get('sheet'):physical[source['sheet']].add(name)
    for rid,item in scope['deferred'].items():
        if rid not in rules or not isinstance(item,dict):raise ProgramError('条件规则ID不存在',owner='roster',kind='coverage',rules=[rid])
        contract(item,required=('missing_fact','reason'),optional=('trigger_quote','checked_datasets'),label='条件规则判断',owner='roster')
        item.setdefault('trigger_quote',rules[rid]['quote'])
        # A source ID can identify an already validated sheet instead of its
        # logical alias. Resolve only actual existing bindings, never guess.
        checks=item.get('checked_datasets')
        if checks is None:
            checks=list(datasets)  # complete actual inventory was supplied
        if not isinstance(checks,list) or not checks:raise ProgramError('条件规则缺少实际来源范围',owner='roster',rules=[rid])
        resolved=set()
        for name in checks:
            if name in datasets:resolved.add(name)
            elif name in physical:resolved.update(physical[name])
            else:raise ProgramError(f'条件规则引用不存在的来源 {name!r}',owner='roster',rules=[rid])
        item['checked_datasets']=sorted(resolved)
    scope['global_rules']=sorted(set(rules)-set(matrix['rule_ids'])-set(scope['deferred']))
    return validate_matrix_scope(matrix,rules,datasets,scope)


def validate_matrix_scope(matrix,rules,datasets,scope):
    contract(scope,required=("roles","global_rules","deferred","person_program_required"),label="本期角色及条件规则适用范围",owner="roster")
    if not isinstance(scope["roles"],dict) or set(scope["roles"])!=set(matrix["rows"]) or type(scope["person_program_required"]) is not bool:
        raise ProgramError("本期角色必须与真实完整制度矩阵逐行一致，不能新增业务员/补发等非矩阵角色",owner="roster",kind="coverage")
    used=set(matrix["rule_ids"]);labels=set()
    source_text="\n".join(_label(r["quote"]) for r in rules.values())
    for rid,role in scope["roles"].items():
        contract(role,required=("label","rules"),label="角色名称和适用原文",owner="roster")
        label=_label(role["label"])
        if not label or label in labels or (label!=_label(matrix["rows"][rid]["source_label"]) and label not in source_text):
            raise ProgramError("角色名称必须来自真实制度行或原文语义标签",owner="roster",kind="coverage")
        labels.add(label);used.update(names(role["rules"],"角色规则","roster",nonempty=False))
    global_rules=set(names(scope["global_rules"],"当前全局归属及舍入规则","roster",nonempty=False))
    used.update(global_rules)
    deferred=scope["deferred"]
    if not isinstance(deferred,dict):
        raise ProgramError("条件性另期补发/调整政策必须列明实际适用状态",owner="roster")
    records=[]
    for rid,item in deferred.items():
        if rid not in rules or rid in used or not contingent_candidate(rules[rid]):
            raise ProgramError(f"不能将当前有效角色或计算规则 {rid} 当成另期事件规则",owner="roster",kind="coverage",rules=[rid])
        contract(item,required=("trigger_quote","missing_fact","checked_datasets","reason"),label="条件事件适用证据",owner="roster")
        quote=item["trigger_quote"];checked=names(item["checked_datasets"],"已核验的实际数据集","roster")
        if not isinstance(quote,str) or not _label(quote) or _label(quote) not in _label(rules[rid]["quote"]) or any(k not in datasets for k in checked) or any(not isinstance(item[k],str) or not item[k].strip() for k in ("missing_fact","reason")):
            raise ProgramError("条件规则必须有真实连续原文、已核对的材料及缺少的独立触发事实",owner="roster",kind="coverage",rules=[rid])
        records.append({"rules":[rid],"status":"separate_event_not_in_current_pool","trigger_quote":quote,"missing_fact":item["missing_fact"],"checked_datasets":checked,"reason":item["reason"]})
    if used|set(deferred)!=set(rules):
        raise ProgramError("角色适用计划遗漏或虚构实际原文",owner="roster",kind="coverage",
                           details={"missing":sorted(set(rules)-used-set(deferred)),"extra":sorted((used|set(deferred))-set(rules))})
    unresolved_events={rid for rid,r in rules.items() if contingent_candidate(r)}-set(deferred)
    if unresolved_events and not scope["person_program_required"]:
        raise ProgramError("条件性另期事件不能仅登记为当前全局规则；必须说明本期是否触发及实际凭证",owner="roster",kind="coverage",rules=sorted(unresolved_events))
    if scope["person_program_required"]:
        # Ordinary role allocation and after-sum rounding are already handled
        # by the engine; a distinct employee program needs a real additional
        # current calculation (not a later discretionary release).
        actual_person_rules=[r for rid,r in rules.items() if rid not in deferred and
                             (contingent_candidate(r) or r.get("formula") and r.get("level")=="person" or
                              re.search(r"个人.*(?:系数|抵扣|预发|上限|下限)|员工.*(?:系数|抵扣|预发)|人员.*(?:系数|抵扣|预发)",r["quote"]))]
        if not actual_person_rules:
            raise ProgramError("本期没有额外人员计奖/扣抵公式；累计角色金额与人的舍入不是独立人员计奖层",owner="roster",kind="coverage")
    return records

def matrix_scope_review_fields(matrix,rules,datasets,scope):
    """The current rule-coverage index is bookkeeping, not applicability.

    Keep native row labels, actual deferred decisions, their evidence and the
    employee-program choice editable. The materialized ID list is rebuilt
    when those real decisions change. This avoids an endless review loop
    deleting technical fields inserted by the validator.
    """
    validate_matrix_scope(matrix,rules,datasets,scope)
    expected=sorted(set(rules)-set(matrix['rule_ids'])-set(scope['deferred']))
    if scope['global_rules']!=expected:
        raise ProgramError('角色原文覆盖索引与当前实际矩阵、规则或另期条件不一致',owner='roster',kind='coverage')
    proof=[{'path':['global_rules'],'value':expected,'source':{'kind':'actual_native_roster_coverage_index',
        'actual_rule_ids':sorted(rules),'actual_matrix_rule_ids':sorted(matrix['rule_ids']),'actual_deferred_rule_ids':sorted(scope['deferred']),
        'coverage_only_not_period_or_rate_applicability':True,
        'meaning':'所有非矩阵、非另期角色原文的覆盖索引，不表示每条原文适用于所有时期/部门或需要另外计算。真实适用范围、原件、名单、份额及舍入规则分别验证；只能通过实际另期事件判断或负责的公式纠正，不通过删除覆盖ID改变规则。'}}]
    for rid,row in scope['roles'].items():
        if row['rules']==[]:
            proof.append({'path':['roles',rid,'rules'],'value':[],'source':{'kind':'actual_native_roster_empty_extra_rule_links',
                'actual_role':matrix['rows'][rid],'meaning':'当前角色的表格原文和共享规则由程序分别装配，无附加手工条款ID；不代表角色无规则。'}})
    return proof


# Text equivalence is lexical only. These common Traditional/Simplified
# financial-document variants do not identify any specific business or rate.
_TRADITIONAL = str.maketrans("負責執務區業項員經銷類組國門發東廣灣臺體權額總計應歸屬", "负责执务区业项员经销类组国门发东广湾台体权额总计应归属")


def semantic_label(value):
    return _label(value).translate(_TRADITIONAL).casefold().rstrip("*＊")


def _choose_domain(domains, projects, evaluator):
    """Accept an axis only if every observed project has one source match.
    Several exactly equivalent fields are safe; conflicting partitions are not.
    """
    matches=[]
    for name,domain in domains.items():
        expr=domain['expression'];kind,ident=next(iter(expr.items()))
        values={k:p['key_values' if kind=='key' else 'metrics'][ident] for k,p in projects.items()}
        result=evaluator(values)
        if result is not None:matches.append((name,result))
    if not matches:return None
    base=matches[0][1]
    if any(v!=base for _,v in matches[1:]):return None
    return min(matches,key=lambda x:x[0])


def infer_matrix_binding(matrix,basis):
    """Prove exact table/header/complementary branch routing from the native
    labels and actual evaluated category domains; no expected amounts or
    business-specific field/value assumptions.
    """
    projects=basis['projects'];domains=category_domains(basis)
    tables=defaultdict(list)
    for vid,v in matrix['vectors'].items():tables[v['table']].append((vid,v))
    selectors=[]
    if len(tables)==1:table_map={k:next(iter(tables)) for k in projects}
    else:
        titles={tid:semantic_label(rows[0][1]['title']) for tid,rows in tables.items()}
        def map_tables(values):
            result={}
            for key,raw in values.items():
                label=semantic_label(raw)
                if not isinstance(raw,str) or len(label)<2:return None
                possible=[tid for tid,title in titles.items() if label in title]
                if len(possible)!=1:return None
                result[key]=possible[0]
            return result if len(set(result.values()))>1 else None
        selected=_choose_domain(domains,projects,map_tables)
        if selected is None:return None
        axis,table_map=selected;selectors.append(axis)
    from bonus_agent.adaptive_role_units import category_column_label
    aliases=defaultdict(dict)
    for p in matrix.get('category_alias_proofs',{}).values():
        aliases[p['table']][category_column_label(p['alias'])]=category_column_label(p['target'])
    # An explicitly confirmed table alias is narrower than lexical
    # equivalence. Preserve real columns that differ only by a marker.
    def header_label(tid,value,*,observed=False):
        if tid not in aliases:return semantic_label(value)
        strict=category_column_label(value)
        if not observed:return strict
        if strict in aliases[tid]:return aliases[tid][strict]
        physical={category_column_label(v['category']) for _,v in tables[tid]}
        if strict in physical:return strict
        candidates={category_column_label(v['category']) for _,v in tables[tid] if semantic_label(v['category'])==semantic_label(value)}
        return next(iter(candidates)) if len(candidates)==1 else None
    headers={tid:{header_label(tid,v['category']) for _,v in rows} for tid,rows in tables.items()}
    if all(len(v)==1 for v in headers.values()):
        header_map={k:next(iter(headers[t])) for k,t in table_map.items()}
    else:
        def map_headers(values):
            result={}
            for k,raw in values.items():
                if not isinstance(raw,str):return None
                label=header_label(table_map[k],raw,observed=True)
                if label not in headers[table_map[k]]:return None
                result[k]=label
            return result
        selected=_choose_domain(domains,projects,map_headers)
        if selected is None:return None
        axis,header_map=selected
        if axis not in selectors:selectors.append(axis)
    choices={k:[(vid,v) for vid,v in tables[table_map[k]] if header_label(table_map[k],v['category'])==header_map[k]] for k in projects}
    if any(not v for v in choices.values()):return None
    if all(len(v)==1 for v in choices.values()):
        vector_map={k:v[0][0] for k,v in choices.items()}
    else:
        def branch_result(values):
            result={};observed=defaultdict(set);branch_sets={}
            for k,candidates in choices.items():
                if len(candidates)==1:result[k]=candidates[0][0];continue
                raw=values[k]
                if not isinstance(raw,str):return None
                actual=semantic_label(raw)
                labels={semantic_label(v['branch']):vid for vid,v in candidates}
                if len(labels)!=len(candidates) or any(not x for x in labels):return None
                pair=next(((label,neg) for label in labels for neg in ('非'+label,'not'+label) if neg in labels),None)
                if pair and len(labels)==2:
                    label,negative=pair
                    stem=re.sub(r'(?:区域|地区|区|组|部)$','',label)
                    if len(stem)<2:return None
                    target=label if stem in actual and negative not in actual else negative
                else:
                    possible=[label for label in labels if actual==label or len(label)>=2 and label in actual]
                    if len(possible)!=1:return None
                    target=possible[0]
                result[k]=labels[target];group=(table_map[k],tuple(sorted(labels)))
                observed[group].add(target);branch_sets[group]=set(labels)
            # A complement lookup must actually discriminate the observed
            # population; an unrelated field cannot prove absence of a branch.
            if any(len(observed[group])<2 for group in observed):return None
            return result
        selected=_choose_domain(domains,projects,branch_result)
        if selected is None:return None
        axis,vector_map=selected
        if axis not in selectors:selectors.append(axis)
    if len(selectors)>4:return None
    combinations={}
    for key,p in projects.items():
        values=[]
        for axis in selectors:
            kind,ident=next(iter(domains[axis]['expression'].items()))
            values.append(p['key_values' if kind=='key' else 'metrics'][ident])
        group=tuple(values)
        if group in combinations and combinations[group]!=vector_map[key]:return None
        combinations[group]=vector_map[key]
    return {'selectors':selectors,'cases':[{'values':list(k),'vector':v} for k,v in combinations.items()]}


def observed_named_share_agreement(dataset,basis,name_fields,share_field):
    """Prove equality of the *current actual* named recipients and text shares.

    The actual name columns must give the same identities as every named
    percentage entry. An empty share may name at most one person. This is
    neither authorization to prefer one conflicting source nor a rule for a
    future batch. Duplicate or missing current object rows cannot prove it.
    """
    keys=basis['key_fields'];wanted={tuple(p['key_values'][k] for k in keys) for p in basis['projects'].values()}
    rows=defaultdict(list)
    for row in dataset.rows:
        key=tuple(row.values[k] for k in keys)
        if key in wanted:rows[key].append(row)
    if not wanted or set(rows)!=wanted or any(len(v)!=1 for v in rows.values()):return None
    counts=Counter();reasons=Counter();conflicts=[];observations=[]
    for key in sorted(wanted,key=str):
        row=rows[key][0];names=[str(row.values[f]) for f in name_fields if row.values.get(f) not in (None,'')]
        text=row.values.get(share_field);entries=[];reason=None
        if text in (None,''):
            counts['blank_single' if len(names)==1 else 'blank_empty' if not names else 'blank_multiple']+=1
            if len(names)>1:reason='multiple_names_without_shares'
        else:
            counts['named_text']+=1
            for part in re.split(r'[,，、;；\n]+',str(text)):
                m=re.fullmatch(r'\s*(.+?)\s*(\d+(?:\.\d+)?)\s*([%％‰])\s*',part)
                if not m or not m[1].strip():reason='shared_text_is_not_complete_named_percentages';break
                entries.append((m[1].strip(),Decimal(m[2])/(1000 if m[3]=='‰' else 100)))
            if not reason and (len({n for n,_ in entries})!=len(entries) or len(set(names))!=len(names)):
                reason='duplicate_recipient_identity'
            if not reason and {n for n,_ in entries}!=set(names):reason='named_text_and_name_columns_disagree'
            if not reason and (any(not 0<=share<=1 for _,share in entries) or sum((share for _,share in entries),Decimal(0))>1):
                reason='named_shares_outside_accepted_range'
        observed={'key':list(key),'source':row.source,'actual_names':names,'actual_share_text':text,'parsed_shares':entries}
        observations.append(observed)
        if reason:
            counts['conflicts']+=1;reasons[reason]+=1
            if len(conflicts)<4:conflicts.append({**observed,'reason':reason})
    return {'kind':'actual_named_share_agreement','actual_key_fields':list(keys),'actual_projects':len(wanted),
            'name_fields':list(name_fields),'share_field':share_field,'named_text_rows':counts['named_text'],
            'blank_single_name_rows':counts['blank_single'],'blank_empty_name_rows':counts['blank_empty'],
            'actual_conflict_count':counts['conflicts'],'actual_conflict_reasons':dict(reasons),'actual_conflict_examples':conflicts,
            'actual_current_rows_digest':fingerprint(observations),'equivalent_on_current_actual_rows':not conflicts,
            'does_not_authorize_future_conflicts':True}


def recognize_native_recipients(catalog,matrix,rules,datasets,basis,*,period=None,actual_data=None,
                                allow_current_text_equivalence=False,text_conflicts=None):
    """Strict wide-roster recognition using actual physical role-name headers
    and adjacent share columns. No fixed dataset, column letters, person,
    customer, percentage, or project IDs. Fall back when ambiguous.
    """
    from openpyxl.utils import column_index_from_string,get_column_letter
    observed={}
    def observed_wide_grain(name,ds):
        # A model may honestly declare a detail table even where all actual
        # current project keys happen to have exactly one physical row.
        # Prove that key shape from the imported records; do not demand a
        # different declaration or change the underlying dataset contract.
        if name in observed:return observed[name]
        if ds['grain']['kind']=='unique':observed[name]={};return observed[name]
        observed[name]=None
        # An explicitly deduplicated detail view is not a proof of physical
        # one-row uniqueness. Its receipt must retain that separate policy.
        if period is None or ds['grain'].get('duplicates')!='error':return None
        try:
            if actual_data is not None and name in actual_data:actual=actual_data[name]
            else:
                from bonus_agent.adaptive_sources import read_datasets
                actual=read_datasets(catalog,{name:ds},period=period,owner='roster')[0][name]
            keys=basis['key_fields'];wanted={tuple(p['key_values'][k] for k in keys) for p in basis['projects'].values()}
            counts=Counter(tuple(r.values[k] for k in keys) for r in actual.rows)
            matches={k:n for k,n in counts.items() if k in wanted}
        except (ProgramError,KeyError,ValueError,TypeError):return None
        if not matches or any(n!=1 for n in matches.values()):return None
        observed[name]={'declared_grain':'detail','actual_key_fields':list(keys),'matched_projects':len(matches),
            'matched_physical_rows':sum(matches.values()),'missing_projects':len(wanted)-len(matches),'period':str(period)}
        return observed[name]
    def explicit_text_priority(sheet,named,share,stem):
        # Multiple fallback name columns with one composite text column can
        # only be resolved from an actual priority rule. Do not infer the
        # priority merely because one kind of cell happens to be populated.
        text_col=get_column_letter(share[0]).casefold();name_cols=[get_column_letter(x[0]).casefold() for x in named]
        result=[]
        for rid,r in rules.items():
            q=semantic_label(r['quote'])
            if stem not in q or r.get('formula'):continue
            files=re.findall(r'《([^》]+\.(?:xlsx|xlsm|csv|json))》',q,re.I)
            if files and semantic_label(sheet.file) not in files:continue
            col_ref=re.escape(text_col)+r'(?:列)?'
            priority=re.search(r'(?<![a-z])'+col_ref+r'(?:有文字|有内容|非空|有值)时(?:按|以|使用|采用|取|依据|读取)'+col_ref+r'(?:的)?(?:姓名|人名)[^。；;]{0,20}?(?:比例|份额)',q)
            fallback=re.search(r'(?<![a-z])'+col_ref+r'(?:为)?(?:空白|空|无文字|无值)时(?:按|以|使用|采用|取|依据|读取)[^。；;]{0,100}',q)
            if not priority or not fallback:continue
            actual=fallback.group()
            if not all(re.search(r'(?<![a-z])'+re.escape(c)+r'(?![a-z])',actual) for c in name_cols):continue
            if not re.search(r'(?:单一|仅一|只有一)(?:姓名|人员|人名|人)(?:时)?(?:按|为|取)?100%',actual):continue
            result.append(rid)
        return sorted(result)
    def current_text_priority_claims(sheet,named,share,stem):
        # Do not use observed equivalence to overrule a real, potentially
        # different original authority statement about these actual columns.
        col=get_column_letter(share[0]).casefold();refs=[]
        for rid,r in rules.items():
            q=semantic_label(r['quote'])
            if stem not in q or r.get('formula'):continue
            if re.search(r'(?<![a-z])'+re.escape(col)+r'(?:列)?(?![a-z])|文字(?:名单|比例|份额)|姓名列',q) and re.search(r'以.{0,30}为准|优先|不采用|不使用|忽略|覆盖|不参与|不按|仅用|只用|有文字时|非空时|为空时',q):refs.append(rid)
        return sorted(refs)
    def policy(r):
        return semantic_label(r['quote'])
    def actual_share_shape(sheet,source,header,column):
        kinds=set()
        start=source.get('start_row',header+1);end=source.get('end_row',len(sheet.rows))
        for n in range(start,end+1):
            if n>len(sheet.rows) or column>len(sheet.rows[n-1]):continue
            try:value=sheet.literal(n,column,display=True)
            except ProgramError:return None  # optional layout recognition; actual bound reads remain strict
            if value in (None,''):continue
            text=_text(value)
            if not text:continue
            if not isinstance(value,bool) and re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[%‰])?',text):
                kinds.add('scalar');continue
            parts=re.split(r'[,，、;；\n]+',text)
            if parts and all((m:=re.fullmatch(r'\s*(.+?)\s*(\d+(?:\.\d+)?)\s*[%‰]\s*',p)) and m[1].strip() for p in parts):
                kinds.add('named');continue
            return None
        return kinds
    default_rules=[rid for rid,r in rules.items() if re.search(r'(?:比例|份额).*(?:空值|为空|缺失).*(?:100%|百分之百)',policy(r))]
    pending_rules=[rid for rid,r in rules.items() if re.search(r'(?:角色|名单|姓名|人名).*(?:为空|空值|未提供|没分完|未分完).*(?:未分配|待分配)',policy(r))]
    matching_rules=[rid for rid,r in rules.items() if re.search(r'(?:按项目|根据项目|核算月).*(?:名单|角色|匹配)|(?:名单|角色).*(?:匹配|核算月)',policy(r))]
    if not default_rules or not pending_rules or not matching_rules:return None
    result={};actual_keys=set(basis['key_fields'])
    for role_id,row in matrix['rows'].items():
        stem=semantic_label(row['source_label'])
        candidates=[];conflicting=[]
        for name,ds in datasets.items():
            if not isinstance(ds,dict) or not isinstance(ds.get('grain'),dict) or not isinstance(ds.get('fields'),dict) or not isinstance(ds.get('sources'),list):continue
            declared=ds['grain'].get('keys')
            if not isinstance(declared,list) or any(not isinstance(k,str) for k in declared):continue
            if ds['grain'].get('kind') not in ('unique','detail') or set(declared)!=actual_keys or not ds['sources']:continue
            uniqueness=observed_wide_grain(name,ds)
            if uniqueness is None:continue
            definitions=[];source_proofs=[]
            for source in ds['sources']:
                if not isinstance(source,dict) or not isinstance(source.get('columns'),dict):definitions=[];break
                sid=source.get('sheet');sheet=catalog.sheets.get(sid) if isinstance(sid,str) else None;header=source.get('header_row')
                if sheet is None or type(header) is not int:definitions=[];break
                fields=[]
                for field,cell in source['columns'].items():
                    if not isinstance(ds['fields'].get(field),dict) or not isinstance(ds['fields'][field].get('kind'),str):continue
                    col=cell.get('column') if isinstance(cell,dict) else cell
                    try:
                        index=column_index_from_string(col) if isinstance(col,str) else col
                        heading=sheet.header_label(source,index,verify=True)
                    except (ValueError,TypeError,IndexError):continue
                    fields.append((index,field,_text(heading),ds['fields'][field]['kind']))
                fields.sort()
                named=[x for x in fields if x[3] in ('text','id') and re.fullmatch(re.escape(stem)+r'(?:\d+|姓名|人员|名称)?',semantic_label(x[2]))]
                if not named:definitions=[];break
                if len(named)>1 and [x[0] for x in named]!=list(range(named[0][0],named[-1][0]+1)):definitions=[];break
                following=[x for x in fields if x[0]==named[-1][0]+1 and x[3] in ('ratio','text') and re.search(r'比例|份额|占比|权重|百分数',semantic_label(x[2]))]
                if len(following)!=1:definitions=[];break
                share=following[0]
                if len(named)>1 and share[3]!='text':definitions=[];break
                shape=actual_share_shape(sheet,source,header,share[0]) if share[3]=='text' else {'scalar'}
                if shape is None or len(named)>1 and 'scalar' in shape:
                    # A single scalar weight next to multiple named people
                    # has no unambiguous recipient. Retain the actual source
                    # for the ordinary binding/financial clarification path.
                    definitions=[];break
                priority=[];agreement=None
                if period is not None and len(named)>1:
                    priority=explicit_text_priority(sheet,named,share,stem)
                    if not priority and allow_current_text_equivalence and len(ds['sources'])==1 and not current_text_priority_claims(sheet,named,share,stem):
                        try:
                            if actual_data is not None and name in actual_data:observed_data=actual_data[name]
                            else:
                                from bonus_agent.adaptive_sources import read_datasets
                                observed_data=read_datasets(catalog,{name:ds},period=period,owner='roster')[0][name]
                            agreement=observed_named_share_agreement(observed_data,basis,[x[1] for x in named],share[1])
                        except (ProgramError,KeyError,ValueError,TypeError):agreement=None
                        if agreement and not agreement['equivalent_on_current_actual_rows']:
                            conflicting.append({'dataset':name,'role':row['source_label'],'file':sheet.file,'sheet':sheet.name,'sheet_id':sheet.id,
                                'header_row':header,'name_columns':[get_column_letter(x[0]) for x in named],'share_column':get_column_letter(share[0]),
                                'actual_evidence':agreement,'rules':sorted(set(default_rules+pending_rules+matching_rules))})
                    if not priority and not (agreement and agreement['equivalent_on_current_actual_rows']):definitions=[];break
                label=re.sub(r'(?:\d+|姓名|人员|名称)$','',named[0][2]).strip()
                if not label:definitions=[];break
                pairs=[{'name':x[1]} for x in named]
                spec={'kind':'columns','dataset':name,'match':{f:{'key':f} for f in basis['key_fields']},'pairs':pairs,
                      'missing_share':'single','default_share':1,'missing':'pending','pending_label':label+'未分配',
                      'duplicates':ds['grain'].get('duplicates','error'),'rules':sorted(set(default_rules+pending_rules+matching_rules+priority))}
                # The model may conservatively declare an entire share
                # column text. Actual scalar cells still belong to their
                # adjacent single person; only actual name+percent content
                # uses the composite parser. A mixed single-person column
                # can explicitly use both modes without guessing weights.
                if len(named)>1 or 'named' in shape:spec['text_share']=share[1]
                if len(named)==1 and ('scalar' in shape or not shape):pairs[0]['share']=share[1]
                definitions.append((label,spec))
                source_proofs.append({'sheet':source['sheet'],'header_row':header,'names':[{'column':x[0],'field':x[1],'header':x[2]} for x in named],
                                      'share':{'column':share[0],'field':share[1],'header':share[2],'kind':share[3]},
                                      **({'actual_text_priority_rules':{rid:rules[rid]['quote'] for rid in priority}} if priority else {}),
                                      **({'actual_text_equivalence':agreement} if agreement else {})})
            if definitions and all(v==definitions[0] for v in definitions):
                label,spec=definitions[0];candidates.append({'label':label,'recipients':spec,'sources':source_proofs,
                    **({'actual_wide_key_uniqueness':uniqueness} if uniqueness else {})})
        if len(candidates)>1:return None
        if candidates:result[role_id]=candidates[0];continue
        if conflicting:
            if len(conflicting)==1 and text_conflicts is not None:text_conflicts.append(conflicting[0])
            return None  # do not turn a real conflicting named roster into a pending role
        role_pending=[rid for rid,r in rules.items() if stem in policy(r) and re.search(r'未分配|待分配|单独挂',policy(r))]
        if not role_pending:return None
        # The explicit named pending category must appear in the actual rule,
        # rather than creating a new recipient or a zero default.
        label=row['source_label'];pending=label+'未分配'
        if not any(semantic_label(pending) in policy(rules[rid]) for rid in role_pending):return None
        result[role_id]={'label':label,'recipients':{'kind':'pending','label':pending,'rules':sorted(role_pending)},'sources':[]}
    return result


def proven_existing_native_roster(catalog,matrix,rules,datasets,basis,inventory,*,period,actual_data=None):
    """Prove all physical roster fields are already in the accepted basis.

    This is a mapping-only proof: it deliberately does not decide text-share
    priority, identity or amounts. The subsequent native role contract must
    independently verify those rules and all actual contributions.
    """
    from bonus_agent.adaptive_material_disposition import unused_data_sheets
    from bonus_agent.adaptive_reference_evidence import validate_named_recipient_contract
    from bonus_agent.adaptive_sources import read_datasets
    if not matrix or unused_data_sheets(inventory,datasets) or any(r.get('formula') for r in rules.values()):return None
    # Only an already bound physically unique wide source can replace a
    # redundant mapping request. A new detail/long source stays explicit.
    structural=recognize_native_recipients(catalog,matrix,rules,datasets,basis)
    if structural is None:return None
    keys=basis['key_fields'];wanted={tuple(p['key_values'][k] for k in keys) for p in basis['projects'].values()}
    if not wanted:return None
    names={x['recipients']['dataset'] for x in structural.values() if x['recipients']['kind']!='pending'}
    if not names:return None
    proof={}
    try:
        for name in sorted(names):
            d=datasets[name]
            if d['grain']['kind']!='unique' or set(d['grain']['keys'])!=set(keys):return None
            actual=actual_data[name] if actual_data is not None and name in actual_data else read_datasets(catalog,{name:d},period=period,owner='roster')[0][name]
            counts=Counter(tuple(row.values[k] for k in keys) for row in actual.rows)
            if any(counts[k]!=1 for k in wanted):return None
            proof[name]={'actual_projects':len(wanted),'matched_exactly_once':len(wanted),'actual_other_rows':sum(n for k,n in counts.items() if k not in wanted),
                'actual_key_fields':list(keys),'matched_key_digest':fingerprint(sorted(wanted,key=str)),
                'actual_source_contract_digest':fingerprint(d)}
        validate_named_recipient_contract(catalog,rules,datasets,{rid:{'label':v['label'],'recipients':v['recipients'],'rules':v['recipients']['rules']} for rid,v in structural.items()})
    except (ProgramError,KeyError,ValueError,TypeError):return None
    return {'kind':'existing_physical_native_roster','actual_existing_datasets':proof,
            'actual_role_fields':{rid:{'label':v['label'],'dataset':v['recipients'].get('dataset'),'physical_sources':v['sources']} for rid,v in structural.items()},
            'all_actual_data_sheets_bound':True,'source_mapping_only':True,'requires_actual_recipient_policy_and_all_amount_review':True}


def complete_physical_single_role_pairs(catalog,matrix,rules,datasets,basis,*,period):
    """Add only missing adjacent scalar share columns on an actual roster.

    The approved basis view is immutable. A separate recipient-only projection
    includes the same complete physical key and just the previously incomplete
    name/share pairs. It does NOT duplicate already complete roles. The source
    must be explicitly named by current recipient rules and each role must be
    named in the actual matching rule. Nonempty shares need an explicit
    percentage/per-mille representation; no magnitude-based unit inference.
    All current keys must be covered by exactly one real original row.
    """
    from pathlib import Path
    from openpyxl.utils import column_index_from_string,get_column_letter
    from bonus_agent.adaptive_reference_evidence import explicit_recipient_sources
    from bonus_agent.adaptive_sources import read_datasets
    from bonus_core.data.numeric import normalize_number
    if not matrix or not basis.get('projects'):return {},{}
    keys=list(basis['key_fields']);wanted={tuple(p['key_values'][k] for k in keys) for p in basis['projects'].values()}
    authorities=explicit_recipient_sources(catalog,rules)
    physical_files={s.file for s in catalog.sheets.values()}
    default=[rid for rid,r in rules.items() if re.search(r'(?:比例|份额).*(?:空值|为空|缺失).*(?:100%|百分之百)',semantic_label(r['quote'])) and not r.get('formula')]
    if not default:return {},{}
    grouped=defaultdict(list)
    for role,row in matrix['rows'].items():
        stem=semantic_label(row['source_label'])
        matching=[rid for rid,r in rules.items() if stem in semantic_label(r['quote']) and re.search(r'名单|按项目|匹配',semantic_label(r['quote'])) and re.search(r'比例|份额|分配',semantic_label(r['quote'])) and not r.get('formula')]
        if not stem or not matching:continue
        named_titles={}
        for rid in matching:
            quote=semantic_label(rules[rid]['quote']);matches={}
            for file in physical_files:
                pieces=[semantic_label(p) for p in re.split(r'[-—_（）()：:·、\s]+',Path(file).stem)]
                labels=[p for p in pieces if len(p)>=6 and '名单' in p and re.search(r'比例|份额|分配',p) and p in quote]
                if labels:matches[file]=max(labels,key=len)
            if len(matches)==1:
                file,label=next(iter(matches.items()));named_titles.setdefault(file,[]).append({'rule':rid,'actual_title':label,'actual_quote':rules[rid]['quote']})
        candidates=[];already_complete=False
        for name,ds in datasets.items():
            if ds.get('grain',{}).get('kind')!='unique' or ds['grain'].get('duplicates')!='error' or set(ds['grain']['keys'])!=set(keys) or len(ds.get('sources',[]))!=1:continue
            src=ds['sources'][0];sheet=catalog.sheet(src)
            explicit=[a for a in authorities if a['source_present'] and a['file']==sheet.file and stem in semantic_label(a['quote'])]
            authority={'exact_role_source':explicit,'unique_literal_source_title':named_titles.get(sheet.file,[])}
            if src.get('unpivot') or (src.get('row_scope') or {}).get('field') not in (None,*keys) or not any(authority.values()):continue
            if any(not isinstance(src['columns'].get(k),str) for k in keys):continue
            by_col={}
            for field,c in src['columns'].items():
                if isinstance(c,str):by_col[column_index_from_string(c)]=field
            header=src['header_row'];named=[]
            try:
                for col in range(1,len(sheet.rows[header-1])+1):
                    heading=sheet.header_label(src,col,verify=True)
                    if re.fullmatch(re.escape(stem)+r'(?:\d+|姓名|人员|名称)?',semantic_label(heading)):named.append(col)
            except (ProgramError,ValueError,TypeError,IndexError):continue
            if len(named)!=1:continue  # multi-name priority remains its own explicit rule binding
            col=named[0];share=col+1
            if share>len(sheet.rows[header-1]) or col not in by_col or ds['fields'][by_col[col]]['kind'] not in ('text','id'):continue
            try:label=sheet.header_label(src,share,verify=True)
            except (ProgramError,ValueError,TypeError,IndexError):continue
            if not re.search(r'比例|份额|占比|权重|百分数',semantic_label(label)):continue
            if share in by_col:
                already_complete=True;continue
            count=0;valid=True
            start=src.get('start_row',header+1);end=src.get('end_row',len(sheet.rows))
            for n in range(start,end+1):
                if n>len(sheet.rows) or share>len(sheet.rows[n-1]):continue
                try:value=sheet.literal(n,share,display=True)
                except (ProgramError,ValueError,TypeError,IndexError):valid=False;break
                if value in (None,''):continue
                text=_text(value)
                if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)\s*[%‰]',text):valid=False;break
                try:num=normalize_number(text,kind='ratio',unit='raw').value
                except (ValueError,TypeError,ArithmeticError):valid=False;break
                if not 0<=num<=1:valid=False;break
                count+=1
            if valid:candidates.append((name,by_col[col],col,share,label,count,sorted(set(default+matching)),authority))
        if not already_complete and len(candidates)==1:
            name,nfield,col,share,label,count,rr,authority=candidates[0]
            grouped[name].append({'role':role,'role_label':row['source_label'],'name_field':nfield,'name_column':get_column_letter(col),
                'share_column':get_column_letter(share),'share_heading':label,'explicit_nonempty_share_cells':count,'rules':rr,'actual_source_authority':authority})
    projected={};proof={}
    for name,pairs in grouped.items():
        source=datasets[name];src=source['sources'][0];sheet=catalog.sheet(src)
        new_id='source_roster_pairs:'+fingerprint({'actual_dataset':name,'source_sheet':src['sheet'],'roles':sorted(p['role'] for p in pairs)})[:16]
        if new_id in datasets:return {},{}
        fields={k:deepcopy(source['fields'][k]) for k in keys};columns={k:deepcopy(src['columns'][k]) for k in keys};rules_ids=set()
        for pair in pairs:
            f=pair['name_field'];fields[f]=deepcopy(source['fields'][f]);columns[f]=pair['name_column'];rules_ids.update(pair['rules'])
            share_id='actual_share_'+pair['share_column'];pair['share_field']=share_id
            if share_id in fields:return {},{}
            fields[share_id]={'kind':'ratio','nullable':True,'unit':'raw','rules':pair['rules']};columns[share_id]=pair['share_column']
        new_source={k:deepcopy(v) for k,v in src.items() if k not in ('columns','constants','absent_fields')};new_source['columns']=columns
        candidate={'label':source['label']+'（原件人员姓名及缺失相邻份额列的独立读取）','purpose':'lookup','fields':fields,
            'sources':[new_source],'grain':deepcopy(source['grain']),'rules':sorted(set(source['rules'])|rules_ids)}
        try:
            data=read_datasets(catalog,{new_id:candidate},period=period,owner='roster')[0][new_id]
            counts=Counter(tuple(r.values[k] for k in keys) for r in data.rows)
        except (ProgramError,KeyError,ValueError,TypeError):continue
        if any(counts[k]!=1 for k in wanted):continue
        projected[new_id]=candidate
        proof[new_id]={'kind':'physical_missing_single_role_pair_projection','original_dataset':name,'physical_file':sheet.file,'physical_sheet':sheet.name,
            'source_sheet_id':sheet.id,'actual_key_columns':{k:columns[k] for k in keys},'actual_role_pairs':pairs,
            'actual_project_count':len(wanted),'matched_exactly_once':len(wanted),'actual_source_rows':len(data.rows),
            'actual_key_digest':fingerprint(sorted(wanted,key=str)),'approved_basis_dataset_unchanged':True,'source_binding_only':True,
            'requires_independent_recipient_and_amount_review':True}
    return projected,proof


def prove_current_native_roster_grains(catalog,matrix,rules,existing,candidates,basis,*,period):
    """Prove a new wide roster's actual grain before independent review.

    A model may declare detail/empty keys even when the audited native role
    layout has a single physical row for each complete current object key.
    Strictly read it as unique/error, require every current object exactly
    once and validate the actual role columns/source authority. Only then
    may that candidate use a unique roster grain; no new business policy,
    roster row, person, share or future deduplication rule is introduced.
    """
    from bonus_agent.adaptive_sources import read_datasets
    from bonus_agent.adaptive_reference_evidence import validate_named_recipient_contract
    if not matrix or not isinstance(candidates,dict):return {}
    keys=basis['key_fields'];wanted={tuple(p['key_values'][k] for k in keys) for p in basis['projects'].values()}
    if not wanted:return {}
    result={}
    for name,d in candidates.items():
        if not isinstance(d,dict) or not isinstance(d.get('grain'),dict):continue
        grain=d['grain'];kind=grain.get('kind');duplicates=grain.get('duplicates');declared=grain.get('keys',[])
        if not isinstance(declared,list) or not all(isinstance(k,str) for k in declared) or not isinstance(d.get('fields'),dict):continue
        if kind not in ('detail','unique') or duplicates not in ('error','identical') or not set(keys)<=set(d['fields']):continue
        if kind=='unique' and set(declared)!=set(keys) or kind=='detail' and not set(declared)<=set(keys):continue
        sources=d.get('sources')
        if not isinstance(sources,list) or len(sources)!=1 or not isinstance(sources[0],dict) or not isinstance(sources[0].get('columns'),dict) or not set(keys)<=set(sources[0]['columns']):continue
        trial=deepcopy(d);trial['grain']={**grain,'kind':'unique','keys':list(keys),'duplicates':'error'}
        combined={**existing,**candidates,name:trial}
        try:
            actual=read_datasets(catalog,{name:trial},period=period,owner='roster')[0][name]
            counts=Counter(tuple(r.values[k] for k in keys) for r in actual.rows)
            if any(counts[k]!=1 for k in wanted):continue
            selected=recognize_native_recipients(catalog,matrix,rules,combined,basis,period=period,actual_data={name:actual},allow_current_text_equivalence=True)
            if not selected:continue
            role_fields={rid:v for rid,v in selected.items() if v['recipients'].get('dataset')==name}
            if not role_fields:continue
            validate_named_recipient_contract(catalog,rules,combined,{rid:{'label':v['label'],'recipients':v['recipients'],'rules':v['recipients']['rules']} for rid,v in selected.items()})
        except (ProgramError,KeyError,ValueError,TypeError):continue
        before=deepcopy(grain)
        if kind!='unique' or duplicates!='error':d['grain']=trial['grain']
        sh=catalog.sheet(d['sources'][0])
        result[name]={'actual_source':{'file':sh.file,'sheet':sh.name,'sheet_id':sh.id,'header_row':d['sources'][0]['header_row'],
                                     'key_columns':{k:d['sources'][0]['columns'][k] for k in keys}},
                      'before_grain':before,'effective_grain':deepcopy(d['grain']),'actual_project_count':len(wanted),
                      'matched_exactly_once':len(wanted),'actual_other_source_rows':sum(n for k,n in counts.items() if k not in wanted),
                      'current_key_digest':fingerprint(sorted(wanted,key=str)),
                      'actual_role_columns':{rid:v['sources'] for rid,v in role_fields.items()},
                      'proof_applies_only_to_current_actual_rows':True,'independent_review_still_required':True}
    return result


def recipient_worked_examples(rules):
    """Verify explicitly non-operative numerical examples of role allocation.

    A written base * role percentage * person percentage = example amount
    can demonstrate the shared contribution operator without becoming a
    production formula using those literal sample values. The actual
    policy must still be covered by real roster components.
    """
    from fractions import Fraction
    from bonus_agent.adaptive_rules import normalized
    from bonus_core.data.numeric import normalize_number
    result={};n=r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)'
    for rid,r in rules.items():
        if r.get('phase')=='roster' and r.get('source_effect')=='recipient_role_product_policy':
            from bonus_agent.adaptive_role_units import role_product_policy
            policy=role_product_policy(r['quote'])
            if policy is None:
                raise ProgramError('角色份额与个人比例的实际原文证据不能重现',owner='roster',kind='coverage',rules=[rid])
            if example:=policy.get('worked_product_example'):
                if not example['consistent']:
                    raise ProgramError('原文角色裸数、个人比例或乘积示例与明示口径不一致；请核对示例原文，不把示例金额用于本期',owner='roster',kind='material',
                        rules=[rid],location=(r.get('source') or {}).get('where'),details={'failure_code':'recipient_worked_example','actual_material_conflict':True,'actual_quote':r['quote'],'actual_product_example':example})
                result[rid]={'kind':'recipient_worked_example','actual_quote':r['quote'],
                    'example':{k:example[k] for k in ('base','role_rate','person_share','calculated')},
                    'engine_expression':{'op':'mul','args':[{'ref':'@alloc'},{'ref':'@role_rate'},{'ref':'@share'}]}}
            continue
        if r.get('phase')!='roster' or not r.get('formula'):continue
        q=normalized(r['quote']);formula=normalized(r['formula']);at=q.find(formula)
        if at<0:continue
        prefix,suffix=q[:at],q[at+len(formula):]
        if not re.search(r'例子|例如|示例|举例|示意',prefix) or not re.search(r'(?:该例|本例|此例|该示例|本示例).{0,30}(?:示意|演示|说明|参考).{0,40}(?:不是|不代表|不作为|不用于|不得作为).{0,20}(?:本期|本批|实际)(?:核算)?金额',suffix):continue
        policy=re.split(r'(?:例如|示例|举例|(?:通用)?例子)',prefix,maxsplit=1)[0]
        if not re.search(r'角色',policy) or not re.search(r'个人(?:份额|比例)',policy) or not re.search(r'相乘|乘以|相乘计算',policy):continue
        m=re.fullmatch(r'('+n+r'(?:元)?)\*('+n+r'[%‰])\*('+n+r'[%‰])=('+n+r'(?:元)?)',formula)
        if not m:continue
        base=normalize_number(m[1],kind='money').value;role=normalize_number(m[2],kind='ratio').value
        share=normalize_number(m[3],kind='ratio').value;stated=normalize_number(m[4],kind='money').value
        calculated=Fraction(base)*Fraction(role)*Fraction(share)
        if not 0<=role<=1 or not 0<=share<=1 or calculated!=Fraction(stated):
            raise ProgramError('实际制度例子与其明示金额、角色率或个人份额不一致；不能按示例金额改写实际计算',owner='roster',kind='material',
                rules=[rid],location=(r.get('source') or {}).get('where'),details={'failure_code':'recipient_worked_example','actual_material_conflict':True,
                    'actual_quote':r['quote'],'actual_calculated':str(calculated),'stated':str(stated)})
        result[rid]={'kind':'recipient_worked_example','actual_quote':r['quote'],'example':{'base':str(base),'role_rate':str(role),
            'person_share':str(share),'calculated':str(stated)},'engine_expression':{'op':'mul','args':[{'ref':'@alloc'},{'ref':'@role_rate'},{'ref':'@share'}]}}
    return result


def infer_person_rounding(rules):
    """Compile explicitly stated timing and precision only; conflicts remain
    for an independent business decision rather than a guessed default.
    """
    from bonus_agent.adaptive_rules import explicit_rounding_precisions
    decisions={}
    has_person=False
    for rid,rule in rules.items():
        q=semantic_label(rule['quote'])
        if not explicit_rounding_precisions(q):continue
        # Examples and older policies are not instructions for this batch.
        if re.search(r'例如|示例|举例|演示|仅供参考|上月|上期|历史|以往|旧版|曾经',q):
            if re.search(r'本批|本次|当前|改为',q):return None
            continue
        # One global operator cannot encode a conditional rule, another
        # aggregation grain, or a choice among different treatments.
        if re.search(r'[?]|是否|或|二选一|展示|显示|废止|撤销|停用|取消|不执行|不采用'
                     r'|按月|逐月|每月|各月|分月|分段|按季|逐季|各季度|分部门|分区域',q):return None
        for sentence in re.split(r'[;。!]',q):
            if not explicit_rounding_precisions(sentence):continue
            if re.search(r'若|如果|仅当|只有|仅限|只适用|除非|例外|取决于',sentence):return None
            # Join “先按人汇总，再四舍五入” but never read the precision
            # of another amount or a negated second step across a boundary.
            sentence=re.sub(r'(?<=汇总|累计),(?=(?:再|然后)?(?:四舍五入|保留))','',sentence)
            for part in sentence.split(','):
                precision=explicit_rounding_precisions(part)
                if not precision:continue
                if re.search(r'不再(?:进行)?(?:四舍五入|舍入)',part):continue
                if re.search(r'不|未|无须|无需|禁止|严禁|避免|切勿',part):return None
                if re.search(r'项目|订单|部门|团队|奖金包|全公司',part):continue
                person=re.search(r'人员|员工|个人|按人|每人|逐人|姓名|工号|收款人',part)
                if not person and '待分配' not in part:continue
                rounding=re.search(r'四舍五入|(?:保留)?(?:到|至)分',part)
                if not rounding:return None
                before=part[:rounding.start()]
                grouped=bool(re.search(r'汇总|累计',before))
                each=bool(re.search(r'逐条|逐记录|逐笔|每条|每笔',before))
                if each==grouped or len(precision)!=1:return None
                decision=('after_sum' if grouped else 'per_record',next(iter(precision)))
                if rid in decisions and decisions[rid]!=decision:return None
                decisions[rid]=decision
                has_person=has_person or bool(person)
    if not has_person or len(set(decisions.values()))!=1:return None
    when,digits=next(iter(decisions.values()))
    # Keep an original same-unit reconciliation instruction with the actual
    # recipient rounding decision rather than inventing a new person formula.
    linked_units={rules[rid].get('unit') for rid in decisions if rules[rid].get('unit')}
    tails={rid for rid,r in rules.items() if r.get('unit') in linked_units and not r.get('formula') and
           re.fullmatch(r'(?:舍入(?:产生的)?(?:资金)?(?:对账)?差额单列|若逐人舍入后合计与理论分配总额存在差额[,，]单列舍入对账[,，]不擅自转加到人员)[。.]?',semantic_label(r['quote']))}
    return {'when':when,'digits':digits,'rules':sorted(set(decisions)|tails)}
