"""Source-span semantic contracts, independent of model clause segmentation.

The model's independently reviewed extraction remains immutable evidence.
Only complete, explicitly recognised original-source grammars are assigned
program-owned effects. Compound units retain all other actual source spans;
unknown prose is never turned into a guessed operation or discarded to make
coverage pass. Old completed contracts are replayed under their saved form.
"""
from __future__ import annotations

from copy import deepcopy
import re

from bonus_agent.adaptive_authority import authority_requirement_kind,self_document_scope_limit,self_document_nonreplacement_guard,self_document_registered_scope_limit
from bonus_agent.adaptive_rules import (normalized, explicit_primary_sum_sequence,
    explicit_formulas, conditional_literal_definition, literal_branch_pair, source_spans_missing,_primary_money_flow,_source_quote,explicit_role_dictionary_line)
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError,contract


SOURCE_SEMANTIC_VERSION='actual_source_effects_v18'
LEGACY_ROLE_UNIT_VERSIONS=frozenset(('actual_source_effects_v3','actual_source_effects_v4','actual_source_effects_v5','actual_source_effects_v6','actual_source_effects_v7'))
LEGACY_SEMANTIC_VERSIONS=LEGACY_ROLE_UNIT_VERSIONS|{'actual_source_effects_v8'}
SUPPORTED_SEMANTIC_VERSIONS=LEGACY_SEMANTIC_VERSIONS|{'actual_source_effects_v9','actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17',SOURCE_SEMANTIC_VERSION}
PRIMARY_ENTITIES=r'项目|合同|订单|对象|主对象|交易'
_STAGES={
    'authority':('reference_mapping','source','validation','validation'),
    'self_document_scope_limit':('reference_mapping','source','validation','validation'),
    'self_document_registered_scope_limit':('reference_mapping','source','validation','validation'),
    'self_document_nonreplacement_guard':('reference_mapping','source','validation','validation'),
    'reference_scope_observation':('reference_mapping','source','validation','validation'),
    'primary_field_origin':('scope_mapping','source','binding','policy'),
    'reference_object_keys':('reference_mapping','source','binding','policy'),
    'preserve_source_null':('reference_mapping','source','validation','validation'),
    'confirmed_marker_provenance':('reference_mapping','source','validation','validation'),
    'primary_grouping':('scope_mapping','source','population','policy'),
    'primary_sum':('project_policy','primary','calculation','policy'),
    'primary_category':('project_policy','primary','calculation','policy'),
    'conditional_formula':('project_policy','primary','calculation','formula'),
    'conditional_coefficient':('coefficient_policy','primary','adjustment','formula'),
    'conditional_funding':('hold_policy','primary','funding','formula'),
    'literal_funding':('hold_policy','primary','funding','formula'),
    'funding_branches':('hold_policy','primary','funding','formula'),
    'group_budget':('coefficient_policy','primary','adjustment','policy'),
    'reference_ratio':('coefficient_policy','primary','adjustment','policy'),
    'reference_axis_title':('coefficient_policy','primary','adjustment','policy'),
    'native_interval_project_row':('project_policy','primary','parameter','table'),
    'native_interval_coefficient_row':('coefficient_policy','primary','adjustment','table'),
    'history_average':('coefficient_policy','primary','calculation','policy'),
    'history_constraint':('coefficient_policy','primary','validation','validation'),
    'recipient_matching':('roster','person','assignment','policy'),
    'recipient_missing_share':('roster','person','assignment','policy'),
    'recipient_unassigned':('roster','person','assignment','policy'),
    'recipient_role_directory':('roster','person','assignment','policy'),
    'role_unit_policy':('roster','person','parameter','policy'),
    'recipient_role_product_policy':('roster','person','assignment','policy'),
    'role_table_unit_descriptor':('roster','person','parameter','table'),
    'role_category_alias_answer':('roster','person','parameter','policy'),
    'shared_rounding_contract':('roster','person','validation','validation'),
    'shared_rounding_display':('roster','person','validation','validation'),
    'shared_rounding_exclusion':('roster','person','validation','validation'),
    'declared_source_counts':('reference_mapping','source','validation','validation'),
    'workbook_manifest':('reference_mapping','source','validation','validation'),
    'global_layout':('reference_mapping','source','binding','validation'),
    'current_rule_scope':('reference_mapping','source','validation','validation'),
    'input_quality_contract':('reference_mapping','source','validation','validation'),
    'acceptance_checklist':('reference_mapping','source','validation','validation'),
    'physical_schema_manifest':('reference_mapping','source','validation','validation'),
    'reference_lookup':('reference_mapping','source','binding','validation'),
    'reference_key_comparison':('reference_mapping','source','validation','validation'),
    'policy_source_index':('reference_mapping','source','validation','validation'),
}


def _clean(quote):return normalized(quote).strip('。.;；')


def _span(raw,start,end):
    while start<end and (raw[start].isspace() or raw[start] in '，,；;'):start+=1
    while end>start and (raw[end-1].isspace() or raw[end-1] in '。；;，,'):end-=1
    return start,end,raw[start:end]


def _effect(raw,start,end,kind,*,formula=None,detail=None):
    a,b,quote=_span(raw,start,end);phase,level,operation,rule_kind=_STAGES[kind]
    result={'effect':kind,'span':[a,b],'quote':quote,'phase':phase,'level':level,'operation':operation,'kind':rule_kind}
    if formula is not None:result['formula']=formula
    if detail is not None:result['detail']=detail
    return result


def _pure_primary_sum(quote):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_clean(quote))
    # Exactly one actual amount name, optional name of this subtotal. Do not
    # accept an additional filter, adjustment, or numeric policy.
    m=re.fullmatch(r'(?:先)?(?:合计|汇总|求和|相加)(?:每个|每一|逐个|逐|按)?(?:'+PRIMARY_ENTITIES+r')(?:的)?[^,;。()]{1,30}(?:\([^()]{1,30}\))?',q)
    return bool(m and not re.search(r'若|如果|不参与|排除|剔除|归零|扣减|扣除|加上|四舍五入|[=<>%％×*/]|\d',q))


def _explicit_grouping(quote):
    p=re.sub(r'^(?:[-*]|\d+[.、)])','',_clean(quote))
    keys=r'(?:“[^”]+”|「[^」]+」|"[^"]+")'
    shape=(r'(?:[^:;。]{0,30}按(?:'+PRIMARY_ENTITIES+r')核算[:：])?'
           r'[^,;。:]{0,40}?'+keys+r'(?:\d+|[一二三四五六七八九十两]+)?(?:个)?(?:字段|列|键)'
           r'(?:相同|一致)的(?:行|记录)(?:归为|归集为|合并为|归并为)(?:一个|同一)(?P<entity>'+PRIMARY_ENTITIES+r')'
           r'(?:\(见[^()。;]{1,80}\))?')
    if re.search(r'不参与|排除|剔除|扣减|归零|例外|[=<>%％]',p) or not grouping_fields(quote):return None
    return re.fullmatch(shape,p)


def _compound_primary(raw):
    """A complete grouping definition followed by an explicit raw sum.

    The generic later-phase description is part of the sum's ordering
    obligation, not a second coefficient formula. The actual quoted key
    list and all original text remain in two independently addressable spans.
    """
    candidates=[]
    for m in re.finditer(r'先\s*(?:合计|汇总|求和|相加)',raw):
        suffix=raw[m.start():].strip()
        if not explicit_primary_sum_sequence(suffix):continue
        a,b,prefix=_span(raw,0,m.start());g=_explicit_grouping(prefix)
        if not g or not re.search(r'(?:合计|汇总|求和|相加)(?:每个|每一|逐个|逐|按)?'+re.escape(g['entity']),normalized(suffix)):continue
        candidates.append([_effect(raw,a,b,'primary_grouping'),_effect(raw,m.start(),len(raw),'primary_sum')])
    return candidates[0] if len(candidates)==1 else []


def _recipient_effect_kind(quote):
    """Exact allocation obligations, never a project funding/eligibility rule.

    A calculation *for a role* remains after approval of the primary pool,
    even when the sentence says "按项目". A missing recipient is not a
    missing project or an additional withholding. Preserve any actual
    percentage, destination, role label and source condition verbatim.
    """
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_clean(quote))
    if re.search(r'[。；;\n]|回款后|到账后|未回款|冻结|扣减|扣除|不参与|剔除|排除|归零|封顶|例外',q):return None
    cells=q.split('|');bodies=[q]
    if len(cells)==2 and cells[0] and len(cells[0])<=80 and not re.search(r'示例|例如|举例|废止|旧规则|[=<>%％]',cells[0]):bodies.append(cells[1])
    for body in bodies:
        if re.fullmatch(r'按(?:'+PRIMARY_ENTITIES+r')(?:准确|实际)?匹配(?:(?:\d+|[一二三四五六七八九十两]+)个?)?角色[:：][^。；;]{1,160}[,，]按角色(?:分配|分成)?比例分配(?:提成|奖金|奖励|计奖)金额',body):
            return 'recipient_matching'
        if re.fullmatch(r'根据(?:实际)?(?:'+PRIMARY_ENTITIES+r')匹配(?:好)?(?:实际)?分配名单(?:及|与|和)?(?:金额|比例)',body):
            return 'recipient_matching'
        if re.fullmatch(r'(?:业务|实际)?(?:名单|名單|人员|员工|角色)(?:中|的)?(?:个人)?分配比例(?:为|是)?空(?:值)?时[,，](?:(?:则|指定)?(?:该|此)角色(?:的)?(?:分配)?比例(?:为|取|指定为|按))([+-]?\d+(?:\.\d+)?)[%％]',body):
            return 'recipient_missing_share'
        if re.fullmatch(r'(?:当|若|如果)?(?:该|某)?角色(?:姓名|名单)?(?:为|是)?空(?:值)?时[,，]?(?:归类为|归为|记为|计入|列为)(?:该)?角色(?:未分配|待分配)(?:并(?:计算|保留|汇总)(?:未分配|待分配)金额)?',body):
            return 'recipient_unassigned'
        if len(cells)==2 and body==cells[1] and re.fullmatch(r'单独作为(?:一个|独立)角色[,，]按(?:'+PRIMARY_ENTITIES+r')计算(?:分配提成|分配奖金|分配金额|角色金额)[,，](?:待分配|未分配)',body):
            return 'recipient_unassigned'
    return None


def _exact_named_literal(quote,literal):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_clean(quote));f=normalized(literal).strip('。.;；')
    if '|' in q:
        cells=q.split('|')
        if len(cells)!=2:return None
        label,body=cells
    elif '=' in q:label,body=q.split('=',1)
    else:return None
    if body!=f or not re.fullmatch(r'[A-Za-z\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]{0,60}',label):return None
    if re.search(r'示例|举例|例如|旧规则|废止|作废|草案|假设|参考答案|目标结果',label):return None
    return label


def _reference_scope_observation(quote):
    """Explicit source-period/column evidence, not an inferred business value."""
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_clean(quote))
    if re.fullmatch(r'[^。；;]{1,70}(?:源表|参考表|数据表|台账|清单|名单)(?:均)?(?:未包含|不包含|没有|无)(?:日期|月份|期间|时间|账期)(?:字段|列)',q):return True
    # An explicitly described list plus the explicit prohibition against
    # interpreting absent rows as complete historical payment evidence.
    return bool(re.fullmatch(r'[^。；;]{1,70}(?:清单|名单|台账)为[^。；;]{1,40}的(?:标记|实际|已登记)记录[;；]'
        r'[^。；;]{1,35}(?:没有|无|未列出)(?:清单|名单|台账)?记录(?:并)?(?:不|不能)证明(?:已)?(?:取得|获得)[^。；;]{1,60}完整(?:快照|凭证|证据)',q))


def _funding_branch_definition(quote,formulas):
    """Keep a named funding state's complete explicitly written branches.

    In the common identity-or-arithmetic case, the entire source row is
    one actual definition. Do not infer that predicates are complementary
    or manufacture a branch; the later executable funding validator tests
    the actual predicates and amounts. Multiple different arithmetic RHSs
    remain in the independent general compilation path.
    """
    if len(formulas)!=1:return False
    pair=literal_branch_pair(quote,require_complementary=False)
    if not pair or any(not re.search(r'存在|全部|所有|满足|不满足|(?:^|时)若|如果|当|没有|无|(?:已|未)(?:支付|付款|回款|结算|结清|验收)|为真|为假',condition) for condition in pair['conditions']):return False
    return _primary_money_flow(quote,pair['target'],level='primary',kind='formula')


def _confirmed_marker_provenance(unit,raw):
    """A historical source note followed by an actually resolved question.

    Only a complete provenance/confirmation note can become a procedural
    obligation. Do not remove another current filter, exception or formula.
    The actual confirmed marker rule still executes in the population gate.
    """
    evidence=unit.get('current_confirmed_marker_evidence') or []
    if len(evidence)!=1:return None
    marker=evidence[0];heading=re.escape(normalized(marker['heading']));value=re.escape(normalized(marker['value']))
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_clean(raw));head=r'「'+heading+r'」'
    pattern=(r'(?:历史|原始)原件保留'+head+r'列(?:及|和|与)明细[;；]'
        r'[^。；;]{0,40}(?:原始|历史)?(?:汇总)?透视明确筛选'+head+r'(?:为|=)空白。'
        r'[^。；;]{1,80}标记'+value+r'[,，]是否采用该标记以(?:实际)?财务确认(?:及规则)?为准')
    if re.fullmatch(pattern,q) and not re.search(r'例外|豁免|除外|另行|必须|一律|扣减|[%％=<>](?!空白)',q):return marker
    return None


def _ordinary_effect(raw,start,end,recognizers,*,history_constraint=False):
    a,b,q=_span(raw,start,end)
    if not q:return None
    if recognizers.get('self_document_nonreplacement') and (guard:=self_document_nonreplacement_guard(q)):
        return _effect(raw,a,b,'self_document_nonreplacement_guard',detail=guard)
    if auth:=authority_requirement_kind(q):return _effect(raw,a,b,'authority',detail=auth)
    if _reference_scope_observation(q):return _effect(raw,a,b,'reference_scope_observation')
    if recognizers.get('physical_binding') and (demand:=recognizers['physical_binding'](q)):
        return _effect(raw,a,b,demand['kind'],detail=demand)
    if recipient:=_recipient_effect_kind(q):return _effect(raw,a,b,recipient)
    if _explicit_grouping(q):return _effect(raw,a,b,'primary_grouping')
    if explicit_primary_sum_sequence(q) or _pure_primary_sum(q):return _effect(raw,a,b,'primary_sum')
    if any(recognizers.get(name) and recognizers[name](q) for name in ('literal_category','elapsed_category')):
        return _effect(raw,a,b,'primary_category')
    if not re.search(r'[。；;\n]',_clean(q)):
        for name in ('group_budget','reference_ratio','history_average'):
            if name in recognizers and recognizers[name](q):return _effect(raw,a,b,name)
    if history_constraint and recognizers.get('history_constraint') and recognizers['history_constraint'](q):return _effect(raw,a,b,'history_constraint')
    formulas=explicit_formulas(q)
    if len(formulas)==1:
        literal=formulas[0]
        if _funding_branch_definition(q,formulas):return _effect(raw,a,b,'funding_branches',formula=literal)
        if definition:=conditional_literal_definition({'quote':q,'formula':literal}):
            target=definition['target']
            if _primary_money_flow(q,target,level='primary',kind='formula'):return _effect(raw,a,b,'conditional_funding',formula=literal)
            if re.search(r'系数|係数|系數|达成率|达成比例|毛利率',target):return _effect(raw,a,b,'conditional_coefficient',formula=literal)
            if re.search(r'计算基数|计提基数|计奖基数|阶梯基数|核算基数',target):return _effect(raw,a,b,'conditional_formula',formula=literal)
        elif (label:=_exact_named_literal(q,literal)) and _primary_money_flow(q,label,level='primary',kind='formula'):
            return _effect(raw,a,b,'literal_funding',formula=literal)
    return None


def source_unit_effects(unit,recognizers):
    """Enumerate independently addressable, exact original-source effects.

    Complete source contracts win over arbitrary subdivisions. For a mixed
    paragraph the recognised actual sentences are separated, but all
    remaining original model-reviewed clauses must survive unchanged in
    substance. Unknown text yields no effect, not a fabricated default.
    """
    if recognizers.get('role_category_alias_answer') and not unit.get('superseded_entirely'):
        from bonus_agent.adaptive_role_units import proven_category_answer
        if proof:=proven_category_answer(unit):
            raw=unit['text']
            return [_effect(raw,0,len(raw),'role_category_alias_answer',detail=deepcopy(proof))]
    if any(unit.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration','report_field_list')):return []
    raw=str(unit.get('active_text',unit['text']))
    # Never read a worked illustration or an expressly superseded policy as
    # an additional current rule merely because its formula is well formed.
    if re.match(r'^(?:[-*]\s*|\d+[.、]\s*)?(?:例如|示例|举例|计算示例|旧规则|废止|作废|草案)',raw.strip()) or re.fullmatch(r'(?:计算|核算|分配|计奖)?(?:示例|举例|旧规则|废止规则|作废规则|草案)',normalized(unit.get('title',''))):return []
    if recognizers.get('self_document_scope') and (scope:=self_document_scope_limit(raw)):
        return [_effect(raw,0,len(raw),'self_document_scope_limit',detail=scope)]
    if recognizers.get('self_document_registered_scope') and (scope:=self_document_registered_scope_limit(raw)):
        return [_effect(raw,0,len(raw),'self_document_registered_scope_limit',detail=scope)]
    if unit.get('native_reference_axis_contract') and unit.get('primary_grain')!='direct_recipient_primary':
        proof=unit['native_reference_axis_contract']
        if normalized(proof.get('quote',''))==normalized(raw):
            return [_effect(raw,0,len(raw),'reference_axis_title',detail=deepcopy(proof))]
    if recognizers.get('role_table_unit_descriptor') and (proof:=unit.get('role_table_unit_descriptor')):
        if proof.get('source_digest')==fingerprint(raw) and proof.get('actual_rate_values_not_in_descriptor') is True:
            return [_effect(raw,0,len(raw),'role_table_unit_descriptor',detail=deepcopy(proof))]
    if proof:=unit.get('native_interval_row_contract'):
        if proof['source_digest']==fingerprint(raw):
            kind={'project_policy':'native_interval_project_row','coefficient_policy':'native_interval_coefficient_row'}[proof['phase']]
            return [_effect(raw,0,len(raw),kind,detail=deepcopy(proof))]
    # A direct-recipient primary contract can explicitly define sums over
    # separate order/work records. Do not mistake those for the recipient
    # grain or force a coefficient out of its actual direct-primary phase.
    direct=unit.get('primary_grain')=='direct_recipient_primary'
    def eligible(effect):return effect and (not direct or effect['effect'] in ('authority','reference_scope_observation','preserve_source_null','self_document_nonreplacement_guard'))
    if not direct and recognizers.get('role_product') and (product:=recognizers['role_product'](raw)):
        return [_effect(raw,0,len(raw),'recipient_role_product_policy',detail=product)]
    if proof:=_confirmed_marker_provenance(unit,raw):
        return [_effect(raw,0,len(raw),'confirmed_marker_provenance',detail=deepcopy(proof))]
    # A heading and its fully proved actual role/duty dictionary are one
    # recipient structure, never a sales population selector. The existing
    # literal role grammar excludes lines containing financial exceptions,
    # eligibility, rates or other obligations not covered by this proof.
    lines=[line for line in raw.splitlines() if normalized(line)]
    if not direct and len(lines)>=2 and all(explicit_role_dictionary_line(line,raw) for line in lines[1:]):
        return [_effect(raw,0,len(raw),'recipient_role_directory')]
    if not direct and (compound:=_compound_primary(raw)):return compound
    # Unit declarations describe how the actual role-table values are read,
    # not a new object-level coefficient or a separate numeric parameter.
    # The complete source span beats even an independently reviewed but
    # incorrectly classified model clause; preserve all other source spans.
    role_units=[]
    if not direct and recognizers.get('role_units'):
        role_units=[_effect(raw,a,b,'role_unit_policy',detail=detail) for a,b,detail in recognizers['role_units'](raw)]
    if not role_units and eligible(whole:=_ordinary_effect(raw,0,len(raw),recognizers)):return [whole]
    pieces=[(m.start(),m.end()) for m in re.finditer(r'[^。；;\n]+(?:[。；;]|$|\n)',raw)]
    # A complete linked source-scope statement may itself contain a
    # semicolon. Preserve the whole verified evidence chain, and do not
    # duplicate its subclauses under different temporary model IDs.
    effects=[_effect(raw,m.start(),m.end(),'reference_scope_observation') for m in re.finditer(r'[^。\n]+(?:。|$|\n)',raw)
             if _reference_scope_observation(m.group())]
    effects.extend(role_units)
    if not direct and recognizers.get('shared_rounding'):
        effects.extend(_effect(raw,a,b,kind,detail=detail) for a,b,kind,detail in recognizers['shared_rounding'](raw))
    if recognizers.get('source_assertions'):
        for a,b,kind,detail in recognizers['source_assertions'](raw,unit=unit):
            lo,hi,_=_span(raw,a,b)
            if not any(e['span'][0]<hi and lo<e['span'][1] for e in effects):effects.append(_effect(raw,a,b,kind,detail=detail))
    for a,b in pieces:
        lo,hi,_=_span(raw,a,b)
        if any(e['span'][0]<=lo and hi<=e['span'][1] for e in effects):continue
        if eligible(e:=_ordinary_effect(raw,a,b,recognizers)):effects.append(e)
    if any(e['effect']=='history_average' for e in effects):
        for a,b in pieces:
            if (e:=_ordinary_effect(raw,a,b,recognizers,history_constraint=True)) and e['effect']=='history_constraint':effects.append(e)
    return sorted(effects,key=lambda e:e['span'][0])


def _clause(effect):
    result={k:deepcopy(effect[k]) for k in ('quote','kind','level','operation')}
    result['meaning']=effect['quote']
    if 'formula' in effect:result['formula']=effect['formula']
    return result


def _find_quote(raw,quote):
    """The original validator froze exact continuous raw source characters."""
    if not isinstance(quote,str) or not quote:return None
    at=raw.find(quote)
    if at>=0:return at,at+len(quote)
    chars=[];positions=[]
    for i,c in enumerate(raw):
        for x in normalized(c):chars.append(x);positions.append(i)
    target=normalized(quote);at=''.join(chars).find(target)
    return (positions[at],positions[at+len(target)-1]+1) if target and at>=0 else None


def _residual_clauses(raw,clause,location,spans):
    start,end=location;remaining=[(start,end)]
    for a,b in spans:
        next_parts=[]
        for lo,hi in remaining:
            if b<=lo or a>=hi:next_parts.append((lo,hi));continue
            if lo<a:next_parts.append((lo,a))
            if b<hi:next_parts.append((b,hi))
        remaining=next_parts
    if remaining==[(start,end)]:return [(start,deepcopy(clause))]
    result=[]
    for lo,hi in remaining:
        a,b,quote=_span(raw,lo,hi)
        if not any(ch.isalnum() for ch in normalized(quote)):continue
        c=deepcopy(clause);c.pop('source_line',None);c.pop('source_lines',None);c['quote']=quote;c['meaning']=quote
        if c.get('formula') and normalized(c['formula']) not in normalized(quote):
            c.pop('formula',None)
            if c.get('kind')=='formula':c['kind']='policy'
        result.append((a,c))
    return result


def canonicalize_source_units(units,reviewed,recognizers,*,version=SOURCE_SEMANTIC_VERSION):
    """Map actual reviewed source variants to exact, typed source contracts.

    Return a separate canonical proposal and auditable source-span witness.
    The reviewed raw candidate is not modified. Cardinality of a model's
    clauses cannot decide whether a complete source formula runs.
    """
    proposals=deepcopy(reviewed);contracts={};changes=[]
    for uid,unit in units.items():
        effects=source_unit_effects(unit,recognizers)
        if not effects:continue
        raw=str(unit.get('active_text',unit['text']));before=deepcopy(proposals[uid]);actual=before.get('clauses',[])
        spans=[tuple(e['span']) for e in effects];parts=[];locations_valid=True
        for c in actual:
            location=_find_quote(raw,c.get('quote'))
            if location is None:locations_valid=False;break
            parts.extend(_residual_clauses(raw,c,location,spans))
        if not locations_valid:continue
        parts.extend((e['span'][0],_clause(e)) for e in effects)
        clauses=[c for _,c in sorted(parts,key=lambda x:x[0])]
        wanted=[c['quote'] for c in actual]+[e['quote'] for e in effects]
        missing=source_spans_missing(unit,clauses,wanted)
        if missing:
            raise ProgramError('原文语义归一化不能保留全部已审核实际片段；不应用可能丢失业务义务的转换',owner='scope_mapping',kind='coverage',rules=[uid],
                location=f'{unit["file"]} / {unit["where"]}',details={'failure_code':'source_semantic_coverage','missing_actual_spans':missing})
        canonical={'disposition':'operative','reason':'实际原文可证明的语义义务单独登记；其余真实已审核条款保留，执行阶段不由模型分段决定','clauses':clauses}
        proposals[uid]=canonical
        contracts[uid]={'source_digest':fingerprint(raw),'file':unit['file'],'where':unit['where'],'effects':effects}
        if before!=canonical:changes.append({'unit':uid,'raw_reviewed_digest':fingerprint(before),'canonical_digest':fingerprint(canonical),'effects':[e['effect'] for e in effects]})
    return proposals,{'version':version,'units':contracts,'changes':changes,'digest':fingerprint(contracts)}


def actual_source_effect_witness(units,recognizers):
    """Small source-only input to both independent reviewers and compilers."""
    return {uid:effects for uid,unit in units.items() if (effects:=source_unit_effects(unit,recognizers))}


def _complete_assignment_contract(quote):
    # A plain identifier assignment is a real RHS even though the arithmetic
    # extractor used by legacy single-formula fields does not report it.
    pair=literal_branch_pair(quote,require_complementary=False)
    if not pair:return None
    complementary=literal_branch_pair(quote) is not None
    return {'target':pair['target'],'branches':[{'condition':condition,'expression':expression}
                for condition,expression in zip(pair['conditions'],pair['expressions'])],
            'condition_relationship':'complementary' if complementary else 'not_proven',
            'condition_token':pair['condition_token'],'requires_actual_condition_and_symbol_binding':True}


def complete_source_assignment_evidence(units):
    """Complete original assignments, including non-arithmetic RHSs."""
    result={}
    for uid,unit in units.items():
        if any(unit.get(k) for k in ('authority','structural_header','superseded_entirely','administrative_preamble','report_declaration')):continue
        quote=unit.get('active_text',unit['text'])
        if re.match(r'^(?:[-*]\s*|\d+[.、]\s*)?(?:例如|示例|举例|计算示例|旧规则|废止|作废|草案)',quote.strip()) or re.fullmatch(r'(?:计算|核算|分配|计奖)?(?:示例|举例|旧规则|废止规则|作废规则|草案)',normalized(unit.get('title',''))):continue
        if assignment:=_complete_assignment_contract(quote):
            result[uid]={**assignment,'quote':quote,'file':unit.get('file'),'where':unit.get('where')}
    return result


def source_effect_review_witness(witness):
    """Expose full semantics in the review-only view, not stored contracts.

    The historical source effect's ``formula`` is a compatibility projection
    for one arithmetic RHS. Never present it as the complete paired meaning.
    Both actual original branches are independently reviewed and later bound.
    """
    result=deepcopy(witness)
    for effects in result.values():
        for effect in effects:
            if effect.get('effect')=='role_table_unit_descriptor':
                proof=effect['detail'];effect['review_route']=proof['review_route'];effect['execution_route']=proof['execution_route']
                effect['projection_note']='实际制度表描述是来源范围和裸数单位元数据。审查可采用source/binding/table说明其来源性质，或person/parameter/table说明同一真实制度单位的消费；唯一执行消费节点是roster。当前描述行没有费率数值，不产生新增分配或主对象资金。两种审查表述共享同一实际证据，不互相覆盖。'
            if assignment:=_complete_assignment_contract(effect.get('quote','')):
                effect['complete_formula_contract']=assignment
                effect['canonical_formula_field_projection']=effect.pop('formula',None)
                effect['projection_note']='formula的旧单值投影不是全部执行公式。complete_formula_contract列出完整原文赋值，包括仅有变量/常数的分支；只有已证明互补的条件才作为单一条件公式，实际条件和符号仍须后续绑定及复算。'
    return result


def effective_source_review_semantics(units,candidate):
    """Tie reviewed literal semantics to the exact normalized candidate."""
    result={}
    for uid,selected in candidate.get('units',{}).items():
        if uid not in units or not isinstance(selected,dict):continue
        unit=units[uid];raw=normalized(unit.get('active_text',unit['text']))
        for i,clause in enumerate(selected.get('clauses',[])):
            quote=clause.get('quote','')
            if not isinstance(quote,str) or not normalized(quote) or normalized(quote) not in raw:continue
            assignment=_complete_assignment_contract(quote)
            if not assignment:continue
            display=clause.get('formula');matches=isinstance(display,str) and normalized(display) in {b['expression'] for b in assignment['branches']}
            result.setdefault(uid,[]).append({'actual_clause_id':f'{uid}:{i+1}','actual_quote':quote,
                'actual_location':{'file':unit.get('file'),'where':unit.get('where')},
                'actual_route':{k:clause.get(k) for k in ('phase','level','operation')},
                'canonical_formula_field':display,'canonical_formula_field_is_not_full_contract':True,
                'formula_field_matches_original_assignment':matches,'complete_formula_contract':assignment,
                'compiled_as_one_conditional_contract':bool(matches and assignment['condition_relationship']=='complementary'),
                'actual_execution_verified':False,
                'note':'当前是规范化的原文语义审核，而非金额验收。程序用实际成对原文编译为一个条件合同；不得用单formula兼容字段推断漏了分支，也不能重复计算两笔金额。核对完整原文及真实条件是否互补；后续必须验证实际对象分类及各分支符号、金额和资金闭合。'})
    return result


def source_rule_review_projection(all_units,chunk,unit_proofs=None):
    """Separate owned source text from a linked physical source context.

    A continuation row does not own the preceding report heading. Prove the
    exact other source unit and its independent coverage, rather than letting
    a repeated context excerpt look like a second required quotation.
    The actual units used by the compiler remain untouched.
    """
    from bonus_agent.adaptive_audit import deep_receipt
    visible=deepcopy(chunk);links={};unit_proofs=unit_proofs or {}
    locations={}
    for sid,u in all_units.items():
        if u.get('superseded_entirely'):continue
        key=(u.get('file'),u.get('where'),u.get('active_text',u.get('text','')))
        locations.setdefault(key,[]).append(sid)
    for uid,unit in chunk.items():
        context=unit.get('report_field_list')
        if not isinstance(context,dict) or not isinstance(context.get('text'),str):continue
        candidates=locations.get((context.get('file'),context.get('where'),context['text']),[])
        if len(candidates)!=1 or candidates[0]==uid:continue
        sid=candidates[0];own=unit.get('active_text',unit['text']);header=all_units[sid]
        if normalized(own)==normalized(context['text']):continue
        link={'owned_quote':own,'owned_location':{'file':unit.get('file'),'where':unit.get('where')},
              'linked_source_unit':sid,'linked_source_quote':context['text'],
              'linked_source_location':{'file':context.get('file'),'where':context.get('where')},
              'linked_source_is_not_owned_quote':True,'linked_source_status':'separate_source_requires_review',
              'explanation':'这是连续报表字段所属的实际父标题/公式要求。父行是真实独立原文ID，按自己的原文责任覆盖；当前子行只登记自身实际字段，不复制父行引文或把父行当成缺失。完整报表仍须执行全部独立原文及回读。'}
        prior=unit_proofs.get(sid,{});receipt=prior.get('receipt',{});proposal=prior.get('proposal',{})
        if (prior.get('digest')==fingerprint(header) and deep_receipt(receipt) and not receipt.get('semantic_review',{}).get('simulated') and
            any(normalized(c.get('quote',''))==normalized(context['text']) and c.get('phase')=='export' for c in proposal.get('clauses',[]) if isinstance(c,dict))):
            link.update(linked_source_status='separate_source_already_independently_reviewed',linked_source_receipt={'task':prior.get('task'),'receipt_digest':fingerprint(receipt)})
        links[uid]=link
        visible[uid]['report_field_list']={'file':context.get('file'),'where':context.get('where'),'linked_source_unit':sid,'context_only':True}
    return visible,links


def _native_page(unit):
    """Exact physical slide scope; never infer a page from the unit ID."""
    where=str(unit.get('where',''))
    match=re.fullmatch(r'第(\d+)页(?:/.*)?',where) or re.search(r'(?:^|/)P(\d+)\.T\d+\.R\d+\.C\d+$',where)
    return (unit.get('file'),int(match[1])) if match and unit.get('file') else None


def native_source_context_links(all_units,chunk,unit_proofs=None,*,title_sources=None):
    """Review-only ownership graph for native table rows and their context.

    A table reader can repeat page prose and column headings on every row.
    Those repetitions are not additional quotations owned by each row. Link
    only exact current physical sources; one shared registry avoids repeating
    the proof for every row. A link is not a rule/amount approval. The actual
    source units, parameters and downstream execution obligations are intact.
    """
    from bonus_agent.adaptive_audit import deep_receipt
    unit_proofs=unit_proofs or {};title_sources=title_sources or {}
    prose={};headers={};sources={};rows={}
    def raw(u):return u.get('active_text',u.get('text',''))
    for sid,u in all_units.items():
        if u.get('superseded_entirely') or u.get('authority') or not isinstance(raw(u),str) or not raw(u).strip():continue
        if u.get('table') and u.get('row')==1:
            # Table IDs are scoped to the actual source file and location.
            headers.setdefault((u.get('file'),u['table']),[]).append(sid)
        elif not u.get('table') and (page:=_native_page(u)):
            prose.setdefault(page,{}).setdefault(normalized(raw(u)),[]).append(sid)
    def register(sid,kind):
        if sid in sources:return
        unit=all_units[sid];quote=raw(unit);prior=unit_proofs.get(sid,{})
        receipt=prior.get('receipt',{});proposal=prior.get('proposal',{})
        link={'linked_source_unit':sid,'linked_source_kind':kind,'linked_source_quote':quote,
              'linked_source_location':{'file':unit.get('file'),'where':unit.get('where')},
              'linked_source_is_not_owned_quote':True,'linked_source_status':'separate_source_requires_review'}
        clauses=proposal.get('clauses',[]) if isinstance(proposal,dict) else []
        disposition=proposal.get('disposition') if isinstance(proposal,dict) else None
        valid_selection=(disposition=='context' and clauses==[]) or (disposition in ('operative','output') and isinstance(clauses,list) and bool(clauses) and all(
            isinstance(c,dict) and isinstance(c.get('quote'),str) and normalized(c['quote']) and normalized(c['quote']) in normalized(quote) for c in clauses))
        if (prior.get('digest')==fingerprint(unit) and deep_receipt(receipt) and not receipt.get('semantic_review',{}).get('simulated') and valid_selection):
            link.update(linked_source_status='separate_source_already_independently_reviewed',
                linked_source_receipt={'task':prior.get('task'),'receipt_digest':fingerprint(receipt)},
                linked_source_disposition=disposition,linked_source_accepted_clauses=deepcopy(clauses))
        elif unit.get('structural_header'):
            link['linked_source_status']='physical_structural_header_preserved' if kind=='native_table_header' else 'physical_structural_context_preserved'
        sources[sid]=link
    for uid,unit in chunk.items():
        tid=unit.get('table');row=unit.get('row');own=raw(unit)
        if not tid or type(row) is not int or row<2 or unit.get('superseded_entirely'):continue
        page=_native_page(unit);selected=[]
        title=normalized(unit.get('title',''))
        if page and title:
            # Prefer the reader's actual page-shape IDs. For older readers,
            # only a unique, whole source text at a title-component boundary
            # on exactly the same file/page establishes a link.
            components=title_sources.get(tid)
            if components is not None:
                candidates=[sid for sid,actual in components if sid in all_units and not all_units[sid].get('superseded_entirely')
                    and not all_units[sid].get('authority') and not all_units[sid].get('table') and _native_page(all_units[sid])==page
                    and normalized(raw(all_units[sid]))==normalized(actual) and ('|'+normalized(actual)+'|') in ('|'+title+'|')]
            else:
                candidates=[ids[0] for quote,ids in prose.get(page,{}).items() if len(ids)==1 and ('|'+quote+'|') in ('|'+title+'|')]
            for sid in candidates:
                if sid!=uid and sid not in selected:
                    register(sid,'native_page_prose');selected.append(sid)
        # A header match also requires the actual distinct physical first row.
        header_quote=normalized(' | '.join(map(str,unit.get('table_header') or [])))
        candidates=headers.get((unit.get('file'),tid),[])
        if header_quote and len(candidates)==1:
            sid=candidates[0];header=all_units[sid]
            if sid!=uid and _native_page(header)==page and header.get('where')!=unit.get('where') and normalized(raw(header))==header_quote:
                register(sid,'native_table_header');selected.append(sid)
        if selected:
            rows[uid]={'owned_quote':own,'owned_location':{'file':unit.get('file'),'where':unit.get('where')},
                      'native_table':tid,'context_source_ids':selected}
    return {'sources':sources,'rows':rows} if rows else {}


def select_native_context_links(links,unit_ids):
    """Keep exactly the relevant rows and their deduplicated source proof."""
    rows={u:v for u,v in links.get('rows',{}).items() if u in unit_ids}
    if not rows:return {}
    ids={sid for row in rows.values() for sid in row['context_source_ids']}
    return {'rows':deepcopy(rows),'sources':{sid:deepcopy(v) for sid,v in links.get('sources',{}).items() if sid in ids}}


def native_table_row_scope(all_units,chunk,unit_proofs=None,*,tables=None,max_preview_rows=20,max_directory_rows=128):
    """Address every physical row of the actual table, with one owner.

    The current source packet can own only a subset: some rows may have an
    exact independent receipt, others are scheduled source obligations in
    another packet. A missing row in the editable packet must never be
    interpreted as an omitted physical rate or added a second time.
    """
    from bonus_agent.adaptive_audit import deep_receipt
    unit_proofs=unit_proofs or {};tables=tables or {};result={}
    keys={(u.get('file'),u['table']) for u in chunk.values() if u.get('table') and type(u.get('row')) is int}
    def raw(u):return u.get('active_text',u.get('text',''))
    for file,tid in sorted(keys,key=str):
        siblings=sorted(((uid,u) for uid,u in all_units.items() if u.get('file')==file and u.get('table')==tid and type(u.get('row')) is int),key=lambda x:(x[1]['row'],x[0]))
        if not siblings:continue
        physical=tables.get(tid);original_rows=getattr(physical,'rows',None)
        nonempty=[i for i,row in enumerate(original_rows,1) if any(c is not None and str(c).strip() for c in row)] if original_rows is not None else None
        positions=[u['row'] for _,u in siblings];owned=[uid for uid,_ in siblings if uid in chunk];directory=[]
        for uid,u in siblings:
            prior=unit_proofs.get(uid,{});receipt=prior.get('receipt',{});proposal=prior.get('proposal',{})
            clauses=proposal.get('clauses',[]) if isinstance(proposal,dict) else [];disposition=proposal.get('disposition') if isinstance(proposal,dict) else None
            valid=(disposition=='context' and clauses==[]) or (disposition in ('operative','output') and bool(clauses) and all(isinstance(c,dict) and isinstance(c.get('quote'),str) and normalized(c['quote']) and normalized(c['quote']) in normalized(raw(u)) for c in clauses))
            approved=prior.get('digest')==fingerprint(u) and deep_receipt(receipt) and not receipt.get('semantic_review',{}).get('simulated') and valid
            status=('owned_current_packet' if uid in chunk else 'superseded_original_row' if u.get('superseded_entirely') else
                    'structural_header' if u.get('structural_header') else 'separate_row_already_independently_reviewed' if approved else 'separate_row_pending_independent_review')
            entry={'unit':uid,'physical_row':u['row'],'actual_location':{'file':file,'where':u.get('where')},'status':status,'actual_quote_digest':fingerprint(raw(u))}
            if len(siblings)<=max_preview_rows or uid in chunk:entry['actual_row_quote']=raw(u)
            if status=='separate_row_already_independently_reviewed':entry['actual_review_receipt']={'task':prior.get('task'),'receipt_digest':fingerprint(receipt)}
            if status=='superseded_original_row':entry['superseded_by']=u.get('superseded_by',[])
            directory.append(entry)
        key=tid if tid not in result else str(file)+'/'+str(tid)
        from collections import Counter
        full_digest=fingerprint(directory);counts=dict(Counter(e['status'] for e in directory));physical_complete=nonempty is not None and len(positions)==len(set(positions)) and set(positions)==set(nonempty)
        complete=physical_complete and all(e['status'] in ('owned_current_packet','structural_header','superseded_original_row') for e in directory)
        full=len(directory)<=max_directory_rows;visible=directory
        if not full:
            indices={0,len(directory)-1}|{i+j for i,e in enumerate(directory) if e['unit'] in chunk for j in (-1,0,1) if 0<=i+j<len(directory)}
            visible=[e for i,e in enumerate(directory) if i in indices]
        result[key]={'actual_table':tid,'file':file,'actual_row_directory':visible,'owned_unit_ids':owned,
            'physical_nonempty_rows':nonempty if nonempty is None or len(nonempty)<=max_directory_rows else None,
            'physical_nonempty_row_count':len(nonempty) if nonempty is not None else None,
            'full_physical_directory_proved':physical_complete,
            'directory_has_all_rows_in_payload':full,'full_local_row_directory_digest':full_digest,'actual_unit_count':len(directory),'row_ownership_counts':counts,
            'complete_current_table_owned':complete,
            'rule_ownership':'仅owned_unit_ids在此片输出/修订；其他真实行由自己的片独立核验，当前片不得扩增、重复登记或把片内合计/费率档数当全表。最后在完整实际原件与下游全表参数合同中验证全部档位、比例和覆盖。'}
    return result


def select_native_table_row_scope(scope,unit_ids):
    """An independent sub/recheck packet owns only its actual source IDs."""
    allowed=set(unit_ids);result={}
    for tid,proof in scope.items():
        o=[uid for uid in proof['owned_unit_ids'] if uid in allowed]
        if not o:continue
        p=deepcopy(proof);p['owned_unit_ids']=o
        removed=len(proof['owned_unit_ids'])-len(o)
        if removed:
            counts=p.get('row_ownership_counts',{});counts['owned_current_packet']=len(o);counts['separate_row_current_batch_not_this_review']=counts.get('separate_row_current_batch_not_this_review',0)+removed
        for entry in p['actual_row_directory']:
            if entry['status']=='owned_current_packet' and entry['unit'] not in allowed:entry['status']='separate_row_current_batch_not_this_review'
        p['complete_current_table_owned']=proof['complete_current_table_owned'] and removed==0
        result[tid]=p
    return result


def source_rule_review_instructions(packet):
    """Build a focused prompt for this actual source packet, not all phases.

    The same builder is used for initial parsing, independent audit, and
    single-source rechecks. Specialized advice is present only with its
    current evidence, and applies only to the exact source IDs/quotes there.
    """
    base=(
        '只覆盖当前一小组实际原文，不构造金额合同或猜测节点名称。保留所有真实条件、例外、参数、范围和资金/人员义务，不能将实际义务作背景省略。引用仅能来自该unit.text或active_text内连续原文；title、table_header及明确的其他来源关联是只读上下文，不能把另一个原文ID的引文复制成本单元义务。多行可用source_line实际行号或连续行号列表。只有不含实际取数、核算、验证、归属或输出要求的纯标题/纯说明才是context，必须clauses=[]并说明理由；标题中明确的实际项目粒度、字段、公式形式等义务仍须登记。每个原文单元恰一项；一个条款对应一个实际义务，不能虚构公式。\n'
        'level仅source/primary/person/report；source为物理原始表、字段关联、主集合、完整性，primary为真实主对象上的计算、比率、条件及资金处理，person为确认后的归属、身份、角色和个人汇总（实际去向也可为组织或未分配），report为结果输出。kind仅policy/formula/table/validation/output；原生数值或费率表行通常table。operation仅population主集合、binding字段关联、calculation普通指标、adjustment调节系数或相应前置条件（不是所有分类）、funding主对象资金动作、assignment确认后归属、validation实际校验或程序已证明的特定内部兼容路由、parameter制度参数、report输出；程序据level和operation派生内部路由。勿将责任标签当作已执行金额。主对象资金动作与条件指标、确认后人员归属不同；直接核对实际原文的作用和金额范围。\n'
        '原生制度表table_header/title只是实际上下文；参数进入真正消费指标，物理输入单位属source/binding。authority.owner若存在仅为实际财务指定的责任，程序派生其phase。币种、税前税后声明及已证实纯文档交叉引用为report/report，不变成额外数值参数。实际计奖期间属source/population。跨主对象与人员层的段落分别登记各自真实义务。若active_text存在仅它有效。\n'
        '逐个实际ID输出{"units":{ID:{"disposition":"operative/context/output","reason":"真实理由","clauses":[{"quote":"实际连续原文","meaning":"真实义务","level":"source/primary/person/report","operation":"population/binding/calculation/adjustment/funding/assignment/validation/parameter/report","kind":"policy/formula/table/validation/output"}]}}}。')
    guidance={
        'program_verified_source_effects':'程序按实际连续原文已证明的义务及内部执行责任，必须保留。仍独立核对当前原文条件；如有真实反例指出差异，不仅因阶段名称重复编制。',
        'program_verified_nonexecuting_source_links':'真实原生表格、标题与唯一完整公式的关联，只需context且clauses=[]；同一计算在合同中执行一次。独立核对实际关系，不另造一次调整。',
        'program_verified_formula_notations':'真实参考工作簿的公式结构，kind可formula或policy；不要直接把参考底稿列地址当输入字段，保留真实条件、舍入和变量关系。',
        'program_observed_narrated_math':'原文以冒号引出带文字限定的运算。kind 可为 formula 或 policy，保留完整限定条件。不要把带括注的文字当作可直接执行的 formula 字段。实际取数和运算还需单独编译和核验。',
        'program_verified_project_rounding_notations':'仅这些完整实际原文同时明确主对象正常可分配金额先舍入、参考ROUND列结构不含结果。原文精度是hold_policy真实资金义务，不是参考表的额外完整性检查。程序保留完整一项实际原文、只读资金责任及精度证据，不能按参考列号绑定本批输入或重复生成资金算式；独立核对真实适用金额、精度及规则是否与其他当前原件一致，后续实际计算/舍入和资金闭合必须验证。',
        'program_verified_recipient_roster_collections':'真实纯人员名单收集，保持person层，population/binding/assignment均为同一roster责任；只对已证明的名单收集适用，不扩展到金额、扣减或比例规则。',
        'program_verified_classification_routes':'仅这些实际原文分类及具名制度标准适用义务由project_policy产生真实类别并供后续费率/公式选择。程序兼容的phase/level/operation为project_policy/primary/validation，validation在这个已证明的执行路由不是只检查质量，也不是忽略类别运算；不因为类别发生变化就将它改为系数adjustment或另一个parameter标签。复核实际期限、类别、条件、实际部门标准及原文是否完整；内部责任字段只读，不代表原文适用标准已经决定。不扩展到原文其他数值、金额、过滤、条件例外或其他部门。',
        'program_verified_recipient_compositions':'这些实际原文的具名人员角色构成比例完整闭合100%，是确认后归属层参数，不能因数字出现在制度页而归到项目费率或计奖基数。程序保持已证明的roster/person责任，正确的person内部参数或调整标签兼容；实际比例原文、名单、适用对象与金额归属仍须独立核对，不推定每位成员已存在或应发当前金额。',
        'program_verified_funding_conditions':'仅该证明列出的完整清单成员原文属于前置状态计算。coefficient_policy/primary/adjustment可生成实际成员bool，不是数值系数或资金扣减；hold_policy在后续实际消费状态。不得把这些原文改为funding，也不得将此结论扩展到其他明确的资金动作；键、例外及实际金额仍须绑定复验。',
        'program_verified_primary_funding_actions':'仅该证明列出的实际原文明确要求主对象资金处理动作。条件可以由上游状态提供，funding是后续hold_policy实施资金义务的责任标签，不表示抽取节点已经计算金额。不能把实际资金动作弱化成仅生成bool；保留真实动作和金额范围，必要时纠正仅说明前置状态的候选meaning。',
        'program_verified_report_formula_contexts':'真实Excel公式列示及输出字段，保留完整公式和输出义务。按实际输出字段绑定、写入和回读；report/report或真实report/validation，kind可formula/policy/output，不另填执行formula字段。不要因输出附带算式重复计算主对象或人员金额。',
        'program_verified_report_field_requirements':'程序已按实际完整物理原文核对明确的报表字段/公式格式义务。含“写成公式”“不要只写结果值”等真实要求的父标题并非纯标题，必须保留output；linked_physical_field_units只是各自另有真实字段义务的子行，不替代父行本身的格式要求。程序固定仅该已证明的完整原文输出责任，不固定数据取值、金额公式或业务规则；后续仍核验实际报表字段、公式及回读。',
        'program_verified_report_field_contexts':'仅此已证明的连续报表字段父子来源关系：owned_quote是本单元唯一实际引文；linked_source_quote是另一个真实原文ID的上下文，该父行的公式/输出要求由它自己的源规则独立覆盖。子行不复制父行、不因父行未出现在当前候选而判定遗漏；完整报表仍实际执行两者并核验。若父行状态已独立审核，不能重复要求登记同一引文。',
        'program_verified_native_source_contexts':'仅核对该实际原生表的rows.owned_quote；context_source_ids指向另一真实物理原文或表头，sources给出各自引文与当前审核状态。title/table_header是同页阅读上下文，不是本数值行额外拥有的条款。实际例外、条件、参数由其自己的原文ID独立覆盖并在后续实际绑定和计算中共同执行。已独立审核的例外不需在每个表行的quote或meaning重复登记；状态separate_source_requires_review的原文仍须各自审核，physical_structural_*_preserved只说明真实结构上下文已经保留，不是已审核金额规则。审查实际行参数及适用关系，不因另一原文未重复出现在当前候选而判遗漏；此证据不证明后续公式或金额已正确。',
        'program_verified_native_table_row_scope':'这是当前物理制度表的完整实际行目录及独立审核归属状态。只输出/修订owned_unit_ids并逐行核对当前真实行；already_independently_reviewed表示原件与独立回执已核对，pending_independent_review表示另片的真实原件仍待审核，二者均不属于本片候选。不要因为当前片只有同一表的若干行，就判断整张表缺最低档、角色比例不满100%等，更不能将兄弟行添加到本片units。原表真实行数和最后全表校验由程序核对，当前片并不宣称整张表已经通过。若真正物理原件缺档或冲突，指出实际完整表而非当前片子集。',
        'program_verified_endpoint_policies':'仅此实际原生阶梯表和已明确本期端点原文/物理轴。表内明确比较符号优先，未标注共享边界按实际确认方向复算，不重复询问或扩展到其他表、负数、累进算法和未来期间。',
        'program_verified_continuous_amount_endpoints':'仅这些实际金额阶梯表，原文明确分段超额累进。程序用当前真实费率和端点对两种未标注共享边界归属逐一复算，累进金额完全相同。这里只抽取实际规则和档位，不把假设的整档费率当成累进金额；不需财务决定一个不影响该金额的理论边界，也不得推定财务已确认左闭或右闭。后续真实需要离散档位、整档费率或边界类别且影响计算时仍须核对相应原文或交互确认。',
        'program_verified_explicit_native_endpoints':'这些实际完整制度轴的每一共享端点都被相邻原始单元格的比较符号或含/不含标记唯一决定，程序已用正式执行解析器核验，无重叠、缺口或冲突。不采用统一左闭/右闭覆盖不同实际逐档归属；核对当前真实源码及标记，直接保留原文，不重复询问。真实未标或明确冲突的其他表仍须另行核验。',
        'program_verified_recipient_destinations':'仅此实际缺位角色的已有份额或角色未分配完的算后余额归属组织奖金包/待分配，并按原文保留各角色未分配追踪；person/assignment是确认后归属账，不是减少主对象已批准金额，也不限于实名个人。核对份额范围、条件及实际去向并保持全额闭合，不按接收方名称换内部路由。',
        'program_observed_literal_formulas':'按原件逐字摘录。核对候选算式时，末尾的文档行号引注只保留在原文中，原文明确定义的带运算符的完整指标名可用括号标明。核对运算顺序、条件和完整含义。',
    }
    def present(name):
        value=packet.get(name)
        return bool(value.get('units')) if isinstance(value,dict) and 'version' in value and 'units' in value else bool(value)
    focused=[base]
    if packet.get('award_target'):
        focused.append('只编制本次“'+packet['award_target']+'”及原文明确适用的共同条款。同一张表可能同时介绍多个奖项，逐句区分。'
                       '保留本奖适用条件、变更及生效时间。明确只属其他奖项的内容在理由里说明，不登记为本奖参数。无法确定且影响结果时指出原文和疑点。')
    if packet.get('business_scope'):
        from bonus_agent.scenarios.scope import scope_note
        focused.append(scope_note(packet['business_scope']))
    units=packet.get('units') or {}
    scopes=[u['review_scope'] for u in units.values() if isinstance(u,dict) and u.get('review_scope')] if isinstance(units,dict) else []
    if scopes:
        focused.append('review_scope 是本条的奖项适用范围。shared 表示共同适用，部门不同不等于奖项不同。preceding 和 references 是相邻原文、本批范围或已答复内容，引用编号见 linked_scope_sources，只读、不得复制到本条。核对实际适用条件，发现矛盾指出双方依据。')
    if any(s.get('recipient_equation') for s in scopes):
        focused.append('recipient_equation 标明个人从既有奖金包分配的完整公式。登记为 operative、person、calculation，保留实际公式和适用人员。只算团队总额时不执行个人分配，不能把个人公式放进总额或删成背景。')
    if any(s.get('comparison_sources') for s in scopes):
        focused.append('comparison_sources 是其他原件中有相同档名和端点的比较式。先核对端点与实际答复，若已明确就不再询问。预测量和实绩量的选择是另一问题，不能仅因分档相同就互换。')
    if isinstance(units,dict) and any(u.get('related_rate_sources') for u in units.values() if isinstance(u,dict)):
        focused.append('related_rate_sources 是按当前类别定位的原表摘录。核对原表表头、分档与适用答复，区分清单中曾要求补充和本批实际已补充。样例不代表全表，不能外推费率。只在仍有具体冲突或缺档时提问，说明相关行和影响。')
    if isinstance(units,dict) and any(u.get('nearby_form_reply') for u in units.values() if isinstance(u,dict)):
        focused.append('nearby_form_reply 是同一表单确认栏的邻近原文。核对题号、适用对象和是否明确填写。context_only=true 表示范围复核暂列背景，不得直接拿来计算。若疑似实际决定，须同时指出确认栏原话、位置和疑点，不能只说材料未提供。')
    if isinstance(units,dict) and any(u.get('physical_cells') for u in units.values() if isinstance(u,dict)):
        focused.append('physical_cells 为原表逐格定位，含空白列。按列号核对真实值，不能把省略空白的引文当作列顺序。')
    if isinstance(units,dict) and any(u.get('input_checklist') for u in units.values() if isinstance(u,dict)):
        focused.append('仅带input_checklist的行已核实为取数清单。按原文完整保留各资料和字段，使用source/binding，不把名称连接符编成算式。accounting_scope若存在，是所选期间与本批明确范围一致的原文证据，不因取数指令里的相对时间把主核算期再前移。真实历史基数、比较或回溯规则仍需独立落实，材料有冲突时指出原文和影响。')
    if isinstance(units,dict) and any(u.get('readonly_report_answer') for u in units.values() if isinstance(u,dict)):
        focused.append('readonly_report_answer由当前原件明确的原始报表列和实际用户只读答复证明。整条答复均属报表输出义务，包括所指物理列、仅使用已核验入选行、唯一值和冲突不猜；不把其中“读取/原始行/核算”等局部词语拆到上游主集合或资金计算，不据此新增金额或改批准。实际报表字段仍须按原件独立证明。')
    answers=[u for u in units.values() if isinstance(u,dict) and u.get('question_execution_route_version')
             and not u.get('superseded_entirely')] if isinstance(units,dict) else []
    if answers:
        focused.append('财务答复的原文、范围、答复者和提问位置不可改写。提问所在节点不等于所有语句的执行责任。按每项真实义务分别登记level/operation，纯数值或没有独立动作的选择保留原业务上下文。核对完整答复和实际原件，不遗漏独立义务，不将原始比率直接当系数。')
    if any(u.get('reference_coefficient_answer_consumer') for u in answers):
        focused.append('仅对标有reference_coefficient_answer_consumer的答复，程序已交叉核对物理来源、实际列名、原制度分档表和原规则。同一参考系数消费关系归coefficient_policy。此证明不决定具体部门、档位或金额。')
    # Follow the same answer eligibility as executable routing. Mentioning
    # a column or a page alone cannot establish which table a record uses.
    from bonus_agent.adaptive_questions import answer_route_flexible
    if any(not any(u.get(k) for k in ('reference_coefficient_answer_consumer','readonly_report_answer','role_category_alias_authority'))
           and answer_route_flexible(u) for u in answers):
        focused.append(
            '对可逐条判断的答复，结合整段原文区分取数与计奖。只指定从哪个文件、页、表或字段取数，用level=source、operation=binding、kind=policy。关联完整性检查可用kind=validation。'
            '若根据主对象的实际取值决定适用哪张计奖表、制度页或档位，选择条件和对应关系用level=primary、operation=calculation、kind=policy。保留联合条件及每条对应关系，不能因写了列号或页码就当作物理定位。独立的字段绑定、参数、公式仍各自登记。'
            '若另要求核实上述计奖条件未列的组合，单列level=primary、operation=validation、kind=validation。按实际对象核实，不猜默认档位或擅自排除。')
    if isinstance(units,dict) and any(isinstance(u,dict) and u.get('current_recipient_share_branch_proof') for u in units.values()):
        focused.append('current_recipient_share_branch_proof给出本期真实名单全量检查：原文所说空比例且多个不同姓名条件的实际命中为0。保留原文中的真实条件、单名与空名口径和后续财务确认义务；当前不选择多人均分或首人，不就未发生的情况重复问财务。若后续实际项目数据触发该条件，才提供真实行、影响金额及可回答选项。')
    for key,content in guidance.items():
        if present(key):focused.append(key+'：'+content)
    if any(e.get('effect')=='self_document_scope_limit' for effects in packet.get('program_verified_source_effects',{}).get('units',{}).values() for e in effects):
        focused.append('实际文档自身适用范围：只确定该文件/说明原有的适用期间及禁止自动扩展，不是销售明细等主集合的全局月份过滤。按程序已证实source/validation归属原文；当期是否有明确延伸、是否有真实适用范围冲突由后续来源权威验证，不能据此把跨期主集合缩成该文件原月份。未经确证不扩大口径。')
    if any(e.get('effect')=='self_document_registered_scope_limit' for effects in packet.get('program_verified_source_effects',{}).get('units',{}).values() for e in effects):
        focused.append('实际历史确认文件的登记范围：仅按source/validation记录；registered_confirmation_proof是本案正式装载时由程序核对的实际登记组织、期间和原件指纹，不是业务表一行、金额输入或审批。没有实际登记凭证时必须保留并解决材料适用疑义，不将历史确认文件扩展到新组织/数据，也不把该限制变成主集合筛选或恒真检查。')
    if any(e.get('effect')=='self_document_nonreplacement_guard' for effects in packet.get('program_verified_source_effects',{}).get('units',{}).values() for e in effects):
        focused.append('实际补充说明的非替代边界：本句的主语是文档、动作是仅补充某一口径且不替代其他制度；protected_topics中的冻结、计算基数等只是被保留的原制度主题，不是本句发出的扣款或新公式。登记为source/validation，后续按实际原件分别核验、执行其他规则；若同段另有真实金额动作须保留，不得把其他真实条款省略或授权缺失口径。')
    if any(e.get('effect')=='role_table_unit_descriptor' for effects in packet.get('program_verified_source_effects',{}).get('units',{}).values() for e in effects):
        focused.append('实际制度表描述：程序已核对本行的连续实际描述表头、唯一原生制度表标题、角色行、类别列及明确默认单位。此行没有实际费率数值。审查用source/binding/table描述来源，或用person/parameter/table描述同一单位的消费，均可；唯一执行消费为roster/person/parameter（仅该实际表的裸数单位元数据）。程序保留合法审查表述，不因这两个内部标签互相覆盖或重复修订。核对实际范围和单位是否一致；具体费率只从原生制度表的实际单元格读取并验证完整角色份额，明示单位优先；真正冲突仍须解决，其他数值和规则不受影响。')
    # Evidence detail is effect-specific: declared source counts and physical
    # schema manifests are lists, while a proven role alias is an object.
    if any(e.get('effect')=='role_category_alias_answer' or (isinstance(e.get('detail'),dict) and e['detail'].get('confirmed_category_aliases'))
           for effects in packet.get('program_verified_source_effects',{}).get('units',{}).values() for e in effects):
        focused.append('已确认的实际角色类别列别名：程序核对了本批真实答复、精确原文位置、唯一原生制度表、完整实际类别域和实际物理列号。答复只影响证明所列制度表的类别比例列选择，实际执行责任为roster/person/parameter，不是提出问题时所在的销售主集合节点。保留答复原文，不生成新的费率列或复制到其他部门；同一已证实的列名差异不需再次提问。真实不同列、费率或适用范围冲突仍须指出实际原件。')
    if any(e.get('effect')=='recipient_role_product_policy' for effects in packet.get('program_verified_source_effects',{}).get('units',{}).values() for e in effects):
        focused.append('实际角色裸数解释与名单个人份额相乘属于已确认项目金额之后的人员归属。原文明确排除本期金额的算例只校验单位及乘积，不是新项目奖金或独立扣减公式。程序保留完整原文及该实际消费责任；明示单位优先，实际比例与人员仍由本批制度和名单读取。')
    if present('program_verified_complete_formula_sources') or present('program_verified_effective_source_semantics'):
        keys='、'.join(k for k in ('program_verified_complete_formula_sources','program_verified_effective_source_semantics') if present(k))
        focused.append(keys+'：按实际记录核对完整条件、目标、全部赋值（含仅变量/常数）。互补条件的同一条原文编译为一个条件合同；旧formula单值只是兼容投影，不能仅据此认定遗漏或要求拆分双计。condition_relationship=not_proven不得推定互补。确有实体差异指出具体分支和原文，后续仍须实际绑定及复算。')
    if any(u.get('primary_grain')=='direct_recipient_primary' for u in packet.get('units',{}).values() if isinstance(u,dict)):
        focused.append('本片实际原文明示直接人员主对象：primary是每名员工本人，单独计奖在总额确认前完成，person只表示归属本人，不人为增加第二次人员层计算。')
    return '\n'.join(focused)


def verified_nonexecuting_source_links(units,effects):
    """A proved comparison axis is source linkage, not another calculation.

    The same actual unit may have an internal execution-coverage alias, but
    the independent source reader must not be asked to call that alias a
    separate executable adjustment. Only a complete, physically derived
    native-table/unique-definition proof qualifies; never suppress a real
    formula, a partial clause or an unproved title.
    """
    links={}
    for uid,values in effects.items():
        if len(values)!=1 or values[0]['effect']!='reference_axis_title':continue
        unit=units[uid];e=values[0];actual=unit.get('active_text',unit['text']);proof=e.get('detail',{})
        if normalized(e['quote'])!=normalized(actual) or not proof.get('table') or not proof.get('definition'):continue
        definition=proof.get('definition_source',{})
        if not definition.get('quote') or definition.get('digest')!=fingerprint(definition['quote']):continue
        links[uid]={'effect':'reference_axis_title','actual_quote':e['quote'],'actual_table':proof['table'],
                    'actual_definition_unit':proof['definition'],'actual_definition_source':definition,
                    'review_disposition':'context','execution_role':'由程序把本标题的实际原文证据关联到同一个已定义比例及其原生系数表；不增加独立运算，不丢弃系数表或缺省分支'}
    return links


def narrated_arithmetic(units):
    """Find quoted arithmetic in a definition, without parsing prose as code.

    A labelled division may describe the time window or exclusions inside
    the operands. Its *review* category need not be the literal RHS category.
    Keep punctuation as evidence. Normalising a slash before matching would
    make paths, alternatives, dates and units look like division.
    """
    observed={}
    for uid,unit in units.items():
        if any(unit.get(k) for k in ('superseded_entirely','structural_header','administrative_preamble','table')):
            continue
        raw=unit.get('active_text',unit['text'])
        if explicit_formulas(raw):
            continue
        for part in re.finditer(r'[^。；;\r\n]+',raw):
            text=part.group().strip()
            if (re.search(r'[=＝|\\]|示例|举例|例如|假设|废止|旧口径|仅供|参考示意|(?:^|\s)example\b',text,re.I)
                    or not re.fullmatch(r'[^:：]+[:：][^:：]+',text)):
                continue
            title,rhs=re.split(r'[:：]',text,maxsplit=1)
            # Multiplication can also describe dimensions. Require a metric
            # heading for ambiguous operators, and two named quantities.
            if '÷' not in rhs and not re.search(
                    r'率|系数|单价|平均|均值|金额|奖金|得分|计分|提成|总额|占比|比值|绩效|计算|'
                    r'\b(?:average|ratio|rate|amount|cost|score|bonus|mean)\b', title,re.I):
                continue
            operands=re.split(r'[÷×]|\s+[*/]\s+',rhs)
            if len(operands)<2 or any(
                    not re.search(r'[^\W\d_]{2,}',v) or re.search(r'[/\\*]|[.][a-zA-Z]',v)
                    or v.count('(')!=v.count(')') or v.count('（')!=v.count('）')
                    for v in operands):
                continue
            if re.search(r'[/\*]',rhs) and not all(
                    re.search(r'额|量|数|率|值|价|预算|成本|收入|销量|目标|工时|费用|'
                              r'\b(?:expense|sales|revenue|days|cost|units|hours|total|budget|quantity)\b',v,re.I)
                    for v in operands):
                continue
            start=part.start()+part.group().index(text)
            observed.setdefault(uid,[]).append(dict(quote=text,start=start,end=start+len(text),
                source_digest=fingerprint(raw),executable_binding=False))
    return observed


def _preserve_review_math(units,working,canonical,witness):
    # Only restore a descriptive kind the reviewer actually supplied for
    # this exact source and route. Never create a formula, drop a binding,
    # or undo a route derived from the real source.
    for uid,observed in narrated_arithmetic(units).items():
        for clause in canonical[uid].get('clauses',[]):
            if (clause.get('kind')!='policy' or clause.get('formula')
                    or clause.get('level') not in ('primary','person')
                    or clause.get('operation') not in ('calculation','adjustment','funding','assignment')):
                continue
            matching=[item for item in observed if item['quote'] in clause['quote']]
            if not matching:
                continue
            for original in working[uid].get('clauses',[]):
                if (original.get('kind')!='formula' or original.get('formula')
                        or any(original.get(k)!=clause.get(k) for k in ('operation','level'))):
                    continue
                cited=deepcopy(original)
                _source_quote(uid,units[uid],cited)
                if cited['quote']==clause['quote']:
                    clause['kind']='formula'
                    witness.setdefault('review_arithmetic',{}).setdefault(uid,[]).extend(matching)
                    break


def verified_reference_formula_notations(units):
    """Literal formula structures of a reference workpaper are review facts.

    They are not current worksheet-column bindings. Recognize only explicit
    declarations of a spreadsheet's formula/column structure, without another
    executable assignment in the same actual unit. Keep the exact balanced
    original expression, never generate a formula from model descriptions.
    """
    result={}
    for uid,u in units.items():
        if any(u.get(k) for k in ('superseded_entirely','structural_header','administrative_preamble')):continue
        raw=u.get('active_text',u['text']);semantic=normalized(raw)
        if explicit_formulas(raw) or not re.search(r'参考|底稿|工作表|Excel|workpaper|spreadsheet',semantic,re.I):continue
        if not re.search(r'公式(?:的)?结构|列(?:的)?结构|公式示意|formula\s*structure|column\s*formula',semantic,re.I):continue
        expressions=[]
        for m in re.finditer(r'(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_.]{0,25}\s*\(',raw):
            depth=1;end=m.end()
            while end<len(raw) and depth:
                depth+=(raw[end]=='(')-(raw[end]==')');end+=1
            if depth:continue
            expression=raw[m.start():end];inside=expression[expression.index('(')+1:-1]
            if not re.search(r'(?<![A-Za-z0-9_])\$?[A-Z]{1,3}\$?\d*(?![A-Za-z0-9_(])',inside):continue
            if any(x['start']<=m.start()<x['end'] for x in expressions):continue
            expressions.append({'expression':expression,'start':m.start(),'end':end,'file':u['file'],'where':u['where'],
                                'source_digest':fingerprint(raw),'executable_binding':False,
                                'meaning':'实际参考工作簿公式结构，仅作为当前业务口径的原文证据；不将参考列地址当成本批实际输入绑定'})
        if expressions:result[uid]=expressions
    return result


def reference_project_rounding_contract(unit):
    """Complete primary precision rule with a non-executable workpaper notation.

    The original must explicitly require rounding the normal allocatable
    primary amount first, and separately say the reference ROUND structure
    contains no result values. Merely showing a reference expression or a
    report display format cannot acquire a new accounting operation. No
    referenced workbook column is bound to current inputs.
    """
    from bonus_agent.adaptive_funding import recognize_project_rounding
    from bonus_agent.adaptive_rules import explicit_rounding_precisions
    if any(unit.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble','report_declaration')):return None
    actual=unit.get('active_text',unit['text']);notations=verified_reference_formula_notations({'actual':unit}).get('actual',[])
    if len(notations)!=1:return None
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(actual)).rstrip('。.;；');parts=q.split('。')
    if len(parts)!=2:return None
    head,sep,policy=parts[0].partition(':')
    if not sep or not re.fullmatch(r'[^:;。]{0,80}(?:参考|底稿|工作表|工作簿)[^:;。]{0,25}(?:公式(?:的)?结构|公式示意)',head):return None
    obj=r'(?:每个|逐个|每笔|逐笔|每项)?(?:项目|订单|合同|主对象|对象)'
    label=r'(?:[“「"](?:[^”」";。]{1,30})(?:金额|提成|奖金|奖励)[”」"]|(?:的)?(?:分配|可分配|正常分配)(?:提成|奖金|奖励)?金额)?'
    rounding=r'(?:四舍五入(?:保留)?|保留)(?:(?:到|至)分|(?:到|至)?(?:小数点后)?[0-8零一二两三四五六七八]位(?:\(元\))?)'
    if not re.fullmatch(obj+label+r'先(?:按|将|对)(?:正常可分配|正常分配|本次可分配|可分配|归属)(?:金额|(?:提成|奖金|奖励)(?:金额)?)'+rounding,policy):return None
    matched=recognize_project_rounding({'actual':{'quote':policy}},extended=True)
    precise=explicit_rounding_precisions(policy)
    if not matched or len(precise)!=1:return None
    expr=normalized(notations[0]['expression']);col=r'\$?[A-Z]{1,3}\$?\d*'
    form=re.fullmatch(r'ROUND\('+col+r'(?:[-+]'+col+r')?,([0-8])\)',expr,re.I)
    if not form or int(form[1])!=matched['digits']:return None
    if not re.fullmatch(r'该(?:列|字段)(?:公式)?结构(?:为|是)'+re.escape(expr)+r'[,，](?:不包含(?:任何)?结果值|不含(?:任何)?结果值|未提供(?:任何)?结果值)',parts[1],re.I):return None
    return {'actual_quote':actual,'file':unit['file'],'where':unit['where'],'actual_source_digest':fingerprint(actual),
        'actual_precision_only':matched['digits'],'actual_reference_notation':notations[0],'phase':'hold_policy','level':'primary','operation':'funding','kind':'policy',
        'executable_reference_columns':False,'explanation':'原文实际要求主对象正常可分配金额先舍入，属于资金计算的真实精度义务；旧底稿ROUND只说明公式结构，不含参考结果，不将列号绑定为本期输入，不重复计算资金。当前资金图、真实公式及舍入后的金额仍须独立核验。'}


def verified_reference_project_rounding_contracts(units):
    return {uid:p for uid,u in units.items() if (p:=reference_project_rounding_contract(u))}


def reference_rounding_review_fields(units,candidate):
    fields=[]
    for uid,p in verified_reference_project_rounding_contracts(units).items():
        for i,c in enumerate(candidate.get('units',{}).get(uid,{}).get('clauses',[])):
            if _clean(c.get('quote','')).lstrip('-*')!=_clean(p['actual_quote']).lstrip('-*') or c.get('formula'):continue
            if any(c.get(k)!=p[k] for k in ('phase','level','operation','kind')):continue
            for k in ('phase','level','operation','kind'):
                fields.append({'path':['units',uid,'clauses',i,k],'value':p[k],'source':{'kind':'actual_proved_rule_route','route_kind':'reference_project_rounding','quote':c['quote'],'source_unit':uid,'actual_clause_index':i,'actual_rounding_contract':p}})
    return fields


def verified_recipient_roster_collections(units):
    """Source-only proof that collecting a payee list is not allocating money.

    The execution engine historically carries collection with the recipient
    assignment obligations. For source review, a whole, non-arithmetic
    collection directive may equally be described as population or binding
    *at the recipient level*. The aliases do not create another allocation
    or change the primary-object population. Do not qualify a compound
    monetary condition, report, direct-recipient or finance-authority rule.
    """
    from bonus_agent.adaptive_rules import explicit_roster_collection
    result={}
    for uid,u in units.items():
        if any(u.get(k) for k in ('superseded_entirely','structural_header','administrative_preamble',
                'report_field_list','report_declaration','authority','direct_handoff_quote','primary_grain_roles','table')):
            continue
        raw=u.get('active_text',u['text'])
        body=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(raw)).rstrip('。.;；')
        if not explicit_roster_collection(raw) or explicit_formulas(raw):continue
        if re.search(r'[。；;!！?？%=×÷]|扣(?:除|减|款)|冻结|停发|不发|暂扣|金额|费率|系数|比例|剔除|排除|不纳入|不参与|不收[取集]|不得|否则|除非|如果|若有|只有',body):continue
        if re.search(r'(?:不|无需|无须|不用|免于|取消|禁止|停止|暂停)[^，,。；;]{0,8}(?:收取|收集|获取|取得|提供)',body):continue
        result[uid]={'file':u['file'],'where':u['where'],'actual_quote':raw,'source_digest':fingerprint(raw),
            'review_level':'person','review_allowed_operations':['population','binding','assignment'],
            'execution_route':{'phase':'roster','level':'person','operation':'assignment'},
            'meaning':'实际人员名单收集义务；只准备后续归属所需人员范围或名单关联，不产生金额，不改变主业务对象集合'}
    return result


def verified_report_formula_contexts(units):
    """Identify exact output formula requirements already handled by the
    report engine. This is routing evidence, NOT permission to omit a formula
    or infer a financial rule from a column label.
    """
    from bonus_agent.adaptive_report_layout import report_plan
    result={}
    for uid,u in units.items():
        if any(u.get(k) for k in ('superseded_entirely','structural_header','administrative_preamble','authority')):continue
        raw=u.get('active_text',u['text'])
        if context:=u.get('report_field_list'):
            # The report plan itself proves that every operand is an actual
            # named column of this physical list.
            heading=context.get('text','')
            if re.search(r'计算(?:列|字段)',heading) and re.search(r'Excel\s*公式|每列.{0,25}公式',heading,re.I):
                plan=report_plan({uid:{'quote':raw,'formula':None}})
                if plan and plan['derived']:
                    result[uid]={'file':u['file'],'where':u['where'],'actual_quote':raw,'source_digest':fingerprint(raw),
                        'actual_report_heading':deepcopy(context),'derived_columns':deepcopy(plan['derived']),
                        'execution':'export_display_metric','meaning':'按已核算的实际字段公式生成报表展示列，并验证Excel公式；不另设项目奖金计算或改变资金总额'}
                    continue
        # A standard role-contribution formula explicitly specified as an
        # output column is already emitted from the actual confirmed amount,
        # role rate and individual share. Do not recognize other formulas
        # (e.g. extra numerical adjustments) as this equivalence.
        body=normalized(raw)
        if not re.match(r'^(?:\d+[.、])?(?:分配列|人员分配列|角色分配列|角色金额列)[:：]',body):continue
        m=re.search(r'(?:金额|原值)(?:写成|列示为|显示为|以)公式[（(]([^）)]+)[）)]',body)
        if not m:continue
        factors=re.split(r'[*×]',m[1])
        alloc=r'(?:项目|合同|订单)?(?:正常|本期)?(?:可分配|分配)(?:提成|奖金|奖励)?金额'
        role=r'(?:制度)?(?:角色|岗位)(?:比例|费率|份额)'
        share=r'(?:名单|个人|人员|员工)(?:分配)?(?:比例|份额)'
        if len(factors)!=3 or not all(any(re.fullmatch(pattern,x) for x in factors) for pattern in (alloc,role,share)):continue
        result[uid]={'file':u['file'],'where':u['where'],'actual_quote':raw,'source_digest':fingerprint(raw),
            'actual_formula':m[1],'execution':'export_verified_role_contribution',
            'meaning':'实际报表展示已确认资金归属账的角色贡献公式；归属引擎和Excel回读必须核对同一金额、制度角色比例及名单个人份额，不新增一笔资金或第二道分配'}
    return result


def _report_formula_expressions(proof):
    return ([proof['actual_formula']] if proof.get('actual_formula') else
            [v['formula'] for v in proof.get('derived_columns',[])])


def _project_verified_report_formula_review(units,working,canonical,contexts,witness):
    """Permit 'formula' as an accurate review label for actual report math.

    Only the exact source expression and a canonical *export* obligation
    qualify. No current calculation formula property or duplicated monetary
    obligation is introduced. The final execution contract still revalidates
    the source and uses the existing report display/role formula machinery.
    """
    for uid,proof in contexts.items():
        expressions=[normalized(x) for x in _report_formula_expressions(proof)]
        if uid in witness['units'] or not expressions:continue
        if canonical[uid].get('disposition')!='output':continue
        for c in canonical[uid].get('clauses',[]):
            if c.get('kind') not in ('policy','output') or c.get('formula') or c.get('level')!='report' or c.get('phase')!='export':continue
            if not any(e in normalized(c.get('quote','')) for e in expressions):continue
            for orig in working[uid].get('clauses',[]):
                if not isinstance(orig,dict) or orig.get('kind')!='formula' or orig.get('level')!='report' or orig.get('operation') not in ('report','validation','calculation'):continue
                quoted=deepcopy(orig)
                try:_source_quote(uid,units[uid],quoted)
                except ProgramError:continue
                if normalized(quoted['quote'])==normalized(c['quote']):
                    c['kind']='formula';break
    if contexts:witness['verified_report_formula_contexts']=contexts


def _project_recipient_collection_review(units,working,canonical,witness):
    collections=verified_recipient_roster_collections(units)
    for uid,proof in collections.items():
        if uid in witness['units']:continue  # never mask another proved effect
        selected=canonical[uid];clauses=selected.get('clauses',[])
        originals=working[uid].get('clauses',[])
        if selected.get('disposition')!='operative' or len(clauses)!=1 or len(originals)!=1:continue
        c=clauses[0];original=deepcopy(originals[0])
        if c.get('formula') or c.get('kind')!='policy' or any(c.get(k)!=v for k,v in proof['execution_route'].items()):continue
        if not isinstance(original,dict) or original.get('level')!='person' or original.get('operation') not in proof['review_allowed_operations']:continue
        try:_source_quote(uid,units[uid],original)
        except ProgramError:continue
        if normalized(original['quote'])!=normalized(proof['actual_quote']) or normalized(c['quote'])!=normalized(proof['actual_quote']):continue
        c['operation']=original['operation']
    if collections:witness['verified_recipient_roster_collections']=collections


def normalize_verified_source_echoes(units,proposal):
    """Remove exact read-only source echoes, not changes to actual evidence.

    Models sometimes copy the displayed file/location/text along with their
    proposed interpretation. Verify those bytes against the current source
    first; a wrong quotation/location remains a real validation error.
    """
    if not isinstance(proposal,dict) or not isinstance(proposal.get('units'),dict):return []
    echoes=[]
    from bonus_agent.adaptive_rules import source_lines
    for uid,selected in proposal['units'].items():
        if uid not in units or not isinstance(selected,dict):continue
        source=units[uid];readonly={**source,'source_lines':source_lines(source)}
        fields=sorted((set(selected)-{'disposition','reason','clauses'}).intersection(readonly))
        for field in fields:
            if fingerprint(selected[field])!=fingerprint(readonly[field]):
                raise ProgramError(f'{uid} 修订中的只读原文字段 {field} 与实际材料不一致，不能把模型返回的文字当原件',
                    owner='scope_mapping',kind='coverage',rules=[uid],location=f'{source["file"]} / {source["where"]}',
                    details={'failure_code':'source_echo_mismatch','source_unit':uid,'actual_field':field,
                             'actual_source':readonly[field],'received_source':selected[field]})
        for field in fields:selected.pop(field)
        if fields:echoes.append({'unit':uid,'verified_readonly_fields':fields,'actual_source_digest':fingerprint(source)})
    return echoes


def _restore_literal_row_label(unit,selected):
    """Restore a literal source-row subject without changing its meaning.

    Native sheets commonly store the indicator name and formula in two
    adjacent cells. An exact quotation of only the start of the second cell
    is not missing business data. Extend that quote to the actual first cell;
    never append a guessed title or move text from a different source row.
    The ordinary formula/phase/independent coverage validator still runs.
    """
    if any(unit.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely','report_field_list','report_declaration')):return
    if not isinstance(selected,dict) or selected.get('disposition')!='operative' or not isinstance(selected.get('clauses'),list):return
    raw=str(unit.get('active_text',unit['text']));separators=list(re.finditer(r'\s+\|\s+',raw))
    if len(separators)!=1:return
    split=separators[0];body_start=split.end();label=raw[:split.start()]
    if not label.strip() or not raw[body_start:].strip() or len(label)>100:return
    candidates=[]
    for c in selected['clauses']:
        if not isinstance(c,dict) or 'source_line' in c or 'source_lines' in c:continue
        loc=_find_quote(raw,c.get('quote'))
        if loc is not None and loc[0]<body_start:return  # the actual label is already cited
        if loc is not None and loc[0]==body_start:candidates.append((loc[1],c))
    if not candidates:return
    end,c=max(candidates,key=lambda x:x[0]);c['quote']=raw[:end]


def preflight_source_candidate(units,proposal,recognizers):
    """Supplement a proved source effect BEFORE independent coverage review.

    Validate raw envelopes and exact quotations first. Only actual known
    effects can replace/supplement a candidate, including one incorrectly
    classified as context. Unknown reviewed obligations stay exact, and the
    full ordinary source/independent omission validation still runs after
    this step. No model receipt, business answer or calculation is invented.
    """
    from bonus_agent.adaptive_rules import validate_clause_chunk
    contract(proposal,required=('units',),label='原文义务编制',owner='scope_mapping')
    if not isinstance(proposal['units'],dict) or set(proposal['units'])!=set(units):return validate_clause_chunk(units,proposal)
    source_echoes=normalize_verified_source_echoes(units,proposal)
    working=deepcopy(proposal['units']);known=actual_source_effect_witness(units,recognizers);rejected=[]
    notations=verified_reference_formula_notations(units)
    report_contexts=verified_report_formula_contexts(units)
    for uid,p in verified_reference_project_rounding_contracts(units).items():
        selected=working[uid];contract(selected,required=('disposition','reason','clauses'),label=f'{uid} 原文义务',owner='scope_mapping')
        actual=selected.get('clauses',[]);old=actual[0] if isinstance(actual,list) and len(actual)==1 and isinstance(actual[0],dict) else None
        complete=old and _clean(old.get('quote','')).lstrip('-*')==_clean(p['actual_quote']).lstrip('-*') and old.get('level')=='primary' and old.get('operation')=='funding' and old.get('kind')=='policy'
        if complete:
            old.pop('formula',None);old.update(phase='hold_policy',level='primary',operation='funding',kind='policy')
            selected['disposition']='operative'
        else:
            # The complete actual unit is proved, so a mistaken split or
            # reference-only model route cannot discard the actual precision
            # obligation. Keep the actual unmodified full source and still
            # require independent semantic PASS.
            working[uid]={'disposition':'operative','reason':'原文实际项目金额舍入及参考公式结构共同定义一项精度义务',
                'clauses':[{'quote':p['actual_quote'],'meaning':p['explanation'],'kind':'policy','phase':'hold_policy','level':'primary','operation':'funding'}]}
    for uid,observed in notations.items():
        # A model may echo the exact reference expression in the executable
        # field. Preserve its source citation/classification, but never bind
        # reference-only column addresses as actual calculation symbols.
        selected=working[uid]
        for c in selected.get('clauses',[]) if isinstance(selected,dict) else []:
            if isinstance(c,dict) and isinstance(c.get('formula'),str) and any(
                    normalized(c['formula']).lstrip('=')==normalized(v['expression']) for v in observed):
                c.pop('formula')
    for uid,proof in report_contexts.items():
        if explicit_formulas(units[uid].get('active_text',units[uid]['text'])):continue
        selected=working[uid]
        expressions={normalized(v) for v in _report_formula_expressions(proof)}
        for c in selected.get('clauses',[]) if isinstance(selected,dict) else []:
            if (isinstance(c,dict) and c.get('level')=='report' and isinstance(c.get('formula'),str)
                    and normalized(c['formula']).lstrip('=') in expressions):
                c.pop('formula')
    for uid,selected in working.items():
        _restore_literal_row_label(units[uid],selected)
        if uid not in known:continue
        contract(selected,required=('disposition','reason','clauses'),label=f'{uid} 规则覆盖',owner='scope_mapping')
        if selected['disposition'] not in ('operative','context','output') or not isinstance(selected['reason'],str) or not selected['reason'].strip() or not isinstance(selected['clauses'],list):
            raise ProgramError(f'{uid} 原文义务合同结构不完整',owner='scope_mapping',kind='coverage',rules=[uid])
        if selected['disposition']=='context' and selected['clauses']:
            raise ProgramError(f'{uid} 上下文与执行条款不能同时声明',owner='scope_mapping',kind='coverage',rules=[uid])
        for c in list(selected['clauses']):
            contract(c,required=('meaning','kind'),optional=('quote','source_line','source_lines','phase','formula','level','operation'),label=f'{uid} 条款',owner='scope_mapping')
            if 'source_lines' in c:
                lines=c.pop('source_lines');existing=c.get('source_line')
                if existing is not None and (existing if isinstance(existing,list) else [existing])!=(lines if isinstance(lines,list) else [lines]):
                    raise ProgramError(f'{uid} 两种实际行号引用冲突',owner='scope_mapping',kind='coverage',rules=[uid])
                if existing is None:c['source_line']=lines
            try:_source_quote(uid,units[uid],c)
            except ProgramError as exc:
                # If every actual significant source character is already
                # covered by the independent, complete source grammar, an
                # erroneous model quotation need not be sent back repeatedly.
                # Reject *the whole model interpretation*, reconstruct the
                # actual source-only contract and still independently review
                # it. With any unknown residual whatsoever this is unsafe.
                proof_clauses=[{'quote':e['quote']} for e in known[uid]]
                actual=units[uid].get('active_text',units[uid]['text'])
                if not exc.details.get('received_quote') or source_spans_missing(units[uid],proof_clauses,[actual]):raise
                rejected.append({'unit':uid,'actual_rejected_model_digest':fingerprint(selected),'diagnostic':exc.diagnostic(),
                    'action':'拒绝错误模型引文；完整实际原文义务由程序重建，仍独立复核'})
                selected['clauses']=[];selected['disposition']='context';selected['reason']='程序拒绝不在实际原件的模型引文'
                break
    canonical,witness=canonicalize_source_units(units,working,recognizers)
    checked={'units':canonical};obligations,_=validate_clause_chunk(units,checked)
    apply_source_effects(obligations,witness)
    for rid,r in obligations.items():
        if not r.get('source_effect'):continue
        canonical[r['unit']]['clauses'][int(rid.rsplit(':',1)[1])-1].update(phase=r['phase'],level=r['level'],operation=r['operation'])
    # Deliberately separate model-visible source meaning from the canonical
    # execution obligation. The full actual source effect and table/ratio
    # link is still reconstructed by canonicalize_reviewed_rule_proposals.
    # Keeping the old internal adjustment enum in the review proposal leads
    # to an endless valid context repair -> normalization -> REVISE cycle.
    links=verified_nonexecuting_source_links(units,known)
    for uid in links:
        canonical[uid]={'disposition':'context','reason':'实际原生比例表的关联标题，程序保留完整原文及唯一比例定义、费率表的关系；不是独立公式或新增调整。真实计算由关联定义和参数表承担。','clauses':[]}
    if links:
        validate_clause_chunk(units,{'units':canonical})
        witness['verified_nonexecuting_source_links']=links
    if notations:
        # `kind` is a descriptive source-review category in this view;
        # actual executable `formula` is always program-owned. Allow a
        # reviewer to make the legitimate formula-vs-policy clarification
        # without restoring the old label or changing the canonical contract.
        for uid,observed in notations.items():
            for c in canonical[uid].get('clauses',[]):
                if c.get('kind')!='policy' or c.get('formula') or not any(normalized(v['expression']) in normalized(c['quote']) for v in observed):continue
                for orig in working[uid].get('clauses',[]):
                    if not isinstance(orig,dict) or orig.get('kind')!='formula':continue
                    quoted=deepcopy(orig)
                    try:_source_quote(uid,units[uid],quoted)
                    except ProgramError:continue
                    if normalized(quoted['quote'])==normalized(c['quote']):c['kind']='formula';break
        witness['verified_formula_notations']=notations
    _project_recipient_collection_review(units,working,canonical,witness)
    _project_verified_report_formula_review(units,working,canonical,report_contexts,witness)
    # Keep source-review wording and the actual consumer distinct, so a
    # legitimate metadata classification is not overwritten repeatedly.
    # The final canonical executor reconstructs the verified unit effect;
    # this review projection never changes any rate or source relation.
    for uid,source_contract in witness['units'].items():
        for effect in source_contract['effects']:
            if effect['effect']!='role_table_unit_descriptor':continue
            for clause in canonical[uid]['clauses']:
                if normalized(clause['quote'])==normalized(effect['quote']) and not clause.get('formula'):
                    route=effect['detail']['review_route']
                    execution=effect['detail']['execution_route']
                    if any(normalized(o.get('quote',''))==normalized(clause['quote']) and not o.get('formula')
                            and o.get('kind')=='table' and o.get('level')=='person' and o.get('operation')=='parameter'
                            for o in working[uid].get('clauses',[])):
                        route=execution
                    clause.update(route)
    _clarify_review_formulas(canonical, obligations)
    _preserve_review_math(units,working,canonical,witness)
    proposal['units']=canonical
    if rejected:witness['rejected_model_quotes']=rejected
    if source_echoes:witness['verified_source_echoes']=source_echoes
    return witness


def _clarify_review_formulas(canonical, obligations):
    """Present the parser's operands, leaving literal quotes and bindings intact.

    The full compiler extracts the original RHS again from each quote. Only
    show grouping proven by a unique, quoted definition in this very packet.
    """
    from bonus_agent.adaptive_rules import compound_formula_dependencies, literal_arithmetic_text
    references = compound_formula_dependencies(obligations)
    for rid, rule in obligations.items():
        literal = rule.get('formula')
        if not literal or rule.get('paired_formula') or explicit_formulas(rule['quote']) != [literal]:
            continue
        index = int(rid.rsplit(':', 1)[1]) - 1
        clauses = canonical[rule['unit']]['clauses']
        if index >= len(clauses) or clauses[index].get('formula') != literal:
            continue
        expression = literal_arithmetic_text(literal)
        for name, definition in references.get(rid, {}).items():
            source = obligations[definition]
            if source['source']['file'] != rule['source']['file']:
                continue
            # A substring of a longer name, an already grouped operand, or
            # overlapping definitions do not prove an extra pair of brackets.
            if any(name in other for other in references[rid] if name != other):
                continue
            token = r'(?<![\w])' + re.escape(name) + r'(?![\w])'
            def group(match):
                if expression[:match.start()].endswith('(') and expression[match.end():].startswith(')'):
                    return match.group()
                return '(' + match.group() + ')'
            expression = re.sub(token, group, expression)
        clauses[index]['formula'] = expression


def apply_source_effects(obligations,witness):
    """The final responsibility is a verified effect, not a heuristic enum."""
    for uid,contract in witness['units'].items():
        for e in contract['effects']:
            actual=[r for r in obligations.values() if r['unit']==uid and _clean(r['quote'])==_clean(e['quote'])]
            if len(actual)!=1:
                raise ProgramError('实际原文语义义务没有唯一的规范化执行条款',owner='scope_mapping',kind='coverage',rules=[uid],
                    details={'failure_code':'source_semantic_coverage','actual_effect':e,'matches':[r['id'] for r in actual]})
            r=actual[0]
            r.update(phase=e['phase'],level=e['level'],operation=e['operation'],source_effect=e['effect'])
            if e['effect']=='role_table_unit_descriptor':r['role_table_unit_descriptor']=deepcopy(e['detail'])
            if e['effect']=='role_category_alias_answer':r['role_category_alias_authority']=deepcopy(e['detail'])


def grouping_fields(quote):
    """Literal list in a source-proved grouping obligation, not guessed names."""
    match=re.search(r'(?:“([^”]+)”|「([^」]+)」|"([^"]+)")',normalized(quote))
    if not match:return []
    fields=re.split(r'[,、，]',next(x for x in match.groups() if x is not None))
    return fields if len(fields)>=2 and all(fields) and len(set(fields))==len(fields) else []
