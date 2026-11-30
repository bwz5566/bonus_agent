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


def _text(value):
    return unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()


def _label(value):
    return re.sub(r"\s+", "", _text(value))


def numeric_rate_line(raw):
    """One numeric prefix, optional explicit percent sign and branch label."""
    text = _text(raw)
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(%?)\s*(.*?)", text)
    if not match:
        return None
    token, percent, branch = match.groups()
    if "%" in branch or not token:
        return None
    try:
        value = Decimal(token)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return {"token": token + percent, "value": value, "explicit_percent": bool(percent), "branch": branch.strip()}


def _cell_parts(raw, default_percent):
    lines = [(i, line) for i, line in enumerate(str(raw).splitlines(), 1) if line.strip()]
    if not lines:
        return None
    result = {}
    for i, line in lines:
        part = numeric_rate_line(line)
        if part is None or not (part["explicit_percent"] or default_percent):
            return None
        branch = part["branch"]
        if (len(lines)>1 and not branch) or branch in result:
            return None
        value = part["value"]/100
        if value > 1:
            return None
        result[branch] = {"line": i if branch else None, "rate": str(value)}
    # A single labeled line is a conditional cell, not an unconditional rate.
    return result


def _default_percentage(rule):
    quote = _text(rule.get("quote", ""))
    return bool(re.search(r"角色|分成|份额|比例", quote)
                and re.search(r"百分数|百分比|%", quote)
                and re.search(r"未标|未注明|无单位|裸数|默认", quote))


def recognize_role_matrix(catalog, units, rules):
    """Return a strictly proven, complete native role matrix or no recognition."""
    table_rules = defaultdict(lambda: defaultdict(list))
    for rid, rule in rules.items():
        unit = units.get(rule["unit"], {})
        if unit.get("table") and isinstance(unit.get("row"), int):
            table_rules[unit["table"]][unit["row"]].append(rid)
    if not table_rules:
        return None
    default_rules = sorted(rid for rid, rule in rules.items() if _default_percentage(rule))
    rows, vectors, parameters, matrix_rules = {}, {}, {}, set(default_rules)
    expected = None
    for tid, by_row in sorted(table_rules.items()):
        table = catalog.tables.get(tid)
        if table is None or len(table.rows)<3:
            return None
        header = list(table.rows[0])
        if len(header)<2 or not all(_text(x) for x in header[1:]) or len(set(_label(x) for x in header[1:]))!=len(header)-1:
            return None
        # The entire physical role table is used. Do not guess a subset or
        # quietly turn a non-role table into a distribution matrix.
        if set(by_row) != set(range(2, len(table.rows)+1)):
            return None
        labels = [_label(row[0]) for row in table.rows[1:] if len(row)==len(header)]
        if len(labels)!=len(table.rows)-1 or not labels or not all(labels) or len(set(labels))!=len(labels):
            return None
        if expected is None:
            expected=set(labels)
        elif expected!=set(labels):
            return None
        row_ids = []
        for r, raw_label in enumerate(labels, 2):
            rid = "role_"+fingerprint(raw_label)[:12]
            role = rows.setdefault(rid, {"source_label": _text(table.rows[r-1][0]), "rules": [], "sources": []})
            role["rules"] = sorted(set(role["rules"])|set(by_row[r])|set(default_rules))
            role["sources"].append({"table":tid,"row":r,"label":_text(table.rows[r-1][0])})
            matrix_rules.update(by_row[r]);row_ids.append(rid)
        for c, heading in enumerate(header[1:], 2):
            parsed = [_cell_parts(table.rows[r-1][c-1], bool(default_rules) or "%" in _text(heading)) for r in range(2,len(table.rows)+1)]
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
                    parameters[parameter_id]={"source":source,"kind":"ratio","unit":"percent","rules":sorted(set(by_row[r])|set(default_rules))}
                    rates[role_id]=parameter_id;values[role_id]=part["rate"]
                if sum((Decimal(v) for v in values.values()),Decimal(0))!=1:
                    return None
                vid="vector_"+fingerprint([tid,c,branch])[:16]
                vectors[vid]={"table":tid,"title":table.title,"column":c,"category":_text(heading),"branch":branch,"rates":rates,"values":values}
    return {"rows":rows,"vectors":vectors,"parameters":parameters,"rule_ids":sorted(matrix_rules)}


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
