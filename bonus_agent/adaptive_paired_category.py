"""Physical, exhaustive categorical evidence for a literal two-branch formula.

No domain-specific field IDs or category names are assumed. A source header
must uniquely identify the original condition, the scalar must really read
that source, and every included object must belong to the two literal
classes. Unknown/new states are never treated as a paid/eligible default.
"""
from collections import Counter
from copy import deepcopy
import re
from openpyxl.utils.cell import column_index_from_string
from bonus_core.engine.adaptive import ProgramError


def _labels(definition):
    token=definition.get('condition_token')
    if not token:return None
    for a,b in (('存在未','全部已'),('不符合','符合')):
        names=[]
        for c in definition['conditions']:
            if c.endswith(a+token):names.append(('未' if a=='存在未' else a)+token)
            elif c.endswith(b+token):names.append(('已' if b=='全部已' else b)+token)
            else:break
        if len(names)==2 and len(set(names))==2:return names
    return None


def actual_paired_category_contracts(catalog,scope,metrics,pairs,program):
    from bonus_agent.adaptive_rules import normalized
    if not pairs:return {}
    pop=scope['population'];dataset=pop['dataset'];ds=scope['datasets'][dataset]
    groups=program.prepare_population()[0];result={}
    for rid,definition in pairs.items():
        labels=_labels(definition)
        if labels is None:continue
        token=normalized(definition['condition_token']);headers={token,token+'状态','是否'+token,token+'情况',token+'标记',token+'标识'}
        choices=[]
        for field,spec in ds['fields'].items():
            if spec['kind'] not in ('text','id') or field in pop['keys']:continue
            mid=f'source:{dataset}:{field}';metric=metrics.get(mid,{})
            query=metric.get('expr',{}).get('query',{}) if isinstance(metric.get('expr'),dict) else {}
            if metric.get('type')!='text' or metric.get('owner')!='scope_mapping' or query.get('dataset')!='$project' or query.get('aggregate')!='unique' or query.get('match')!={} or query.get('value')!={'field':field} or set(query)-{'dataset','aggregate','match','value','empty','nulls','duplicates'}:continue
            physical=[]
            for src in ds['sources']:
                column=src['columns'].get(field)
                if isinstance(column,dict):column=column.get('column')
                if not isinstance(column,str):break
                sheet=catalog.sheet(src);raw=sheet.header_values(src)[column_index_from_string(column)-1]
                if raw is None or normalized(raw) not in headers:break
                physical.append({'file':str(sheet.file),'sheet':str(sheet.name),'header_row':src['header_row'],'column':column,'header':str(raw)})
            if not physical or len(physical)!=len(ds['sources']):continue
            values=Counter();unknown=[]
            for key,rows in groups.items():
                observed={r.values[field] for r in rows}
                value=next(iter(observed)) if len(observed)==1 else None
                values[value]+=1
                if value not in labels and len(unknown)<4:unknown.append({'key':list(key),'actual_values':sorted(observed,key=str),'source':str(rows[0].source) if rows else ''})
            choices.append({'metric':mid,'field':field,'true_source':physical,'query':deepcopy(query),'source_categories':labels,
                'actual_domain':[{'value':v,'objects':n} for v,n in sorted(values.items(),key=lambda x:str(x[0]))],
                'actual_objects':len(groups),'exhaustive':bool(groups) and not unknown,'uncovered_examples':unknown,
                'source_conditions':list(definition['conditions']),'rule_id':rid})
        # Do not decide between two real, different source columns by name or
        # coincidentally equal observed values. Ambiguous columns stay in the
        # independently reviewed binding path.
        if len(choices)==1:result[rid]=choices[0]
    return result


def category_pair_branches(definition,actual,metrics,proof):
    if not proof:return None
    mid=proof['metric'];labels=proof['source_categories']
    def index(predicate):
        if not isinstance(predicate,dict) or predicate.get('op') not in ('eq','ne') or len(predicate.get('args',[]))!=2:return None
        a,b=predicate['args'];ref={'ref':mid}
        literal=b if a==ref else a if b==ref else None
        if literal not in labels:return None
        i=labels.index(literal);return i if predicate['op']=='eq' else 1-i
    predicate,yes,no=actual['args'];i=index(predicate)
    if i is None:return None
    if labels!=_labels(definition) or proof['source_conditions']!=definition['conditions'] or metrics.get(mid,{}).get('expr')!={'query':proof['query']}:
        raise ProgramError('实际条件字段与当前原件的已核验来源不一致',kind='coverage')
    if not proof['exhaustive']:
        raise ProgramError('当前项目实际状态存在原文两类以外的值或空白，未覆盖对象不能套用另一类金额公式',kind='material',
            metric=mid,details={'failure_code':'paired_category_uncovered','actual_category_evidence':proof})
    second=None
    # A fail-closed explicit second category guard is also a complete pair.
    # Its null/unknown path is not a third business formula; the current
    # actual source must prove that every object hits one of the two branches.
    if isinstance(no,dict) and no.get('op')=='if':
        args=no.get('args',[])
        if len(args)!=3 or args[2] is not None or index(args[0])!=1-i:
            raise ProgramError('第二个实际状态保护必须明确匹配同一来源的互补类别，未覆盖值不得默认金额',kind='coverage')
        second=args[0];no=args[1]
    condition={'mode':'physical_exhaustive_categories','metric':mid,'predicate':predicate,'true_source_condition':definition['conditions'][i],
        'false_source_condition':definition['conditions'][1-i],'source_rules':[proof['rule_id']],'actual_category_evidence':deepcopy(proof)}
    if second is not None:condition['second_category_guard']=second
    return i,yes,no,condition


def actual_paired_membership_contracts(catalog,scope,datasets,metrics,pairs,obligations,program,categories,*,include_linked_metric_authority=False,registered_list_membership=False):
    """Prove a current, explicitly authorized status-list membership source.

    The rule must name list-based withholding, the actual reference worksheet
    must itself state the incomplete condition, and the executable Boolean
    must query the complete, physically identified object key. For a list
    without literal closed-world authority, the full observed status domain
    must independently agree object for object, not merely have equal counts.
    """
    from bonus_agent.adaptive_rules import normalized,explicit_closed_debt_membership
    from bonus_agent.adaptive_compiler import _complete_object_match
    if not pairs:return {}
    groups=program.prepare_population()[0];pop=scope['population'];keys=pop['keys'];result={}
    registered_checked=False;registered_proof=None
    def member_query(expr,name,match):
        if not isinstance(expr,dict):return False
        q=expr.get('query') if set(expr)=={'query'} else None
        args=expr.get('args',[])
        if q is None and expr.get('op') in ('gt','ne') and len(args)==2 and args[1] in (0,{'num':'0'}):
            q=args[0].get('query') if isinstance(args[0],dict) and set(args[0])=={'query'} else None
            if not isinstance(q,dict) or q.get('aggregate')!='count' or q.get('empty')!='zero':return False
        elif not isinstance(q,dict) or q.get('aggregate')!='exists':return False
        return q.get('dataset')==name and q.get('match')==match and not set(q)-{'dataset','aggregate','match','empty','nulls'}
    for rid,pair in pairs.items():
        names=_labels(pair)
        if not names:continue
        token=normalized(pair['condition_token']);incomplete=next((i for i,c in enumerate(pair['conditions']) if '存在未'+token in normalized(c) or '不符合'+token in normalized(c)),None)
        if incomplete is None:continue
        choices=[]
        for name,data in datasets.items():
            if name==pop['dataset'] or not (match:=_complete_object_match(catalog,scope,data)):continue
            physical=[catalog.sheet(src) for src in data['sources']]
            printed={k:r['quote'] for k,r in obligations.items() if '存在未'+token in normalized(r['quote']) and re.search('冻结|不发',r['quote']) and
                any(r.get('source',{}).get('file')==s.file and str(r.get('source',{}).get('where','')).startswith(s.name+'!') for s in physical)}
            if not printed:continue
            candidates={mid:{'expr':deepcopy(m['expr']),'rules':list(m.get('rules',[]))} for mid,m in metrics.items() if m.get('type')=='bool' and member_query(m.get('expr'),name,match)}
            if not candidates:continue
            linked=set(data.get('rules',[]))|set(data.get('grain',{}).get('rules',[]))|{k for f in data['fields'].values() for k in f.get('rules',[])}
            def is_authority(k,source_text=''):
                return k in obligations and (explicit_closed_debt_membership(obligations[k]['quote'],source_text) or
                    re.search(r'(?:按|以|根据|依据).{0,25}(?:清单|名单).{0,25}(?:冻结|标记不发|不发放)',normalized(obligations[k]['quote']))) and not re.search(r'豁免|例外|除外',obligations[k]['quote'])
            authority={k:obligations[k]['quote'] for k in linked if is_authority(k)};metric_links={}
            if include_linked_metric_authority:
                # A source-binding clause and its sibling closed-list
                # obligation are legitimately owned by different stages.
                # Accept the latter only when the already-witnessed complete
                # key member producer actually cites it *and* a physical
                # binding citation has the same exact original source unit.
                # Merely using "冻结" in a metric's name is never evidence.
                for mid,m in candidates.items():
                    for authority_id in m['rules']:
                        if authority_id in authority or authority_id not in obligations:continue
                        rule=obligations[authority_id];location=rule.get('source',{});unit=rule.get('unit')
                        siblings=[k for k in sorted(linked) if k in obligations and location.get('file') and location.get('where') and
                            obligations[k].get('source')==location and (not unit or obligations[k].get('unit')==unit) and
                            re.search(r'清单|名单',obligations[k]['quote'])]
                        if not siblings or not is_authority(authority_id,'；'.join(obligations[k]['quote'] for k in siblings)):continue
                        authority[authority_id]=rule['quote'];metric_links[authority_id]={'actual_metric':mid,'matching_physical_binding_rule_ids':siblings,
                            'actual_source_unit':unit,'actual_source_location':deepcopy(location)}
            # Explicit, original batch-specific list authority can also
            # establish the closed set when no independent status column
            # exists. It must be admitted via the registered source, and
            # the exact witnessed Boolean must cite that authority.
            actual_registered=None
            if registered_list_membership and not any(explicit_closed_debt_membership(q) for q in authority.values()):
                if not registered_checked:
                    from bonus_agent.adaptive_debt_list import registered_list_membership_contract
                    registered_proof=registered_list_membership_contract(catalog,scope,datasets,obligations,program)
                    registered_checked=True
                if (registered_proof and registered_proof['dataset']==name and registered_proof['complete_physical_match']==match
                        and set(printed)&set(registered_proof['worksheet_rules'])
                        and any(set(m['rules'])&set(registered_proof['authority_rules']) for m in candidates.values())):
                    actual_registered=registered_proof
                    authority.update(actual_registered['authority_rules'])
            if not authority:continue
            ds=program.inputs.datasets.get(name)
            if ds is None:continue
            inverse={v['key']:k for k,v in match.items()};members={tuple(r.values[inverse[k]] for k in keys) for r in ds.rows}
            selected=set(groups)&members;cat=categories.get(rid);same=None;different=[]
            if cat and cat.get('exhaustive'):
                status={key for key,rows in groups.items() if rows and rows[0].values[cat['field']]==names[incomplete]}
                diff=status^selected;same=not diff
                different=[{'key':list(k),'in_authorized_list':k in selected,'incomplete_source_status':k in status} for k in sorted(diff,key=str)[:4]]
            closed=any(explicit_closed_debt_membership(q) or re.search(r'(?:清单|名单)内.{0,16}冻结.{0,16}未列.{0,12}不冻结',normalized(q)) for q in authority.values())
            choices.append({'dataset':name,'complete_physical_match':match,'metric_candidates':candidates,'authority_rules':dict(sorted(authority.items())),
                'worksheet_rules':printed,'physical_sources':[{'file':s.file,'sheet':s.name} for s in physical],
                'incomplete_condition_index':incomplete,'closed_list_explicit':closed,'source_status_objectwise_agrees':same,
                'actual_objects':len(groups),'matched_objects':len(selected),'unmatched_list_objects':len(members-set(groups)),
                'different_examples':different,'authority_proved':bool(groups) and (closed or same is True or actual_registered is not None),
                'rule_id':rid,'source_conditions':pair['conditions'],'meaning':'原件明确由清单冻结，完整主键成员查询才是金额条件；销售明细状态如存在仅作为逐对象交叉核对。清单外本期项目不因参考表额外行被加入。',
                **({'linked_metric_authority_proofs':metric_links} if metric_links else {}),
                **({'registered_list_membership':actual_registered} if actual_registered else {})})
        if len(choices)==1:result[rid]=choices[0]
    return result


def membership_pair_branches(definition,actual,metrics,proof):
    if not proof:return None
    candidates=proof['metric_candidates']
    def index(pred):
        positive=True
        if isinstance(pred,dict) and pred.get('op')=='not' and len(pred.get('args',[]))==1:pred=pred['args'][0];positive=False
        if isinstance(pred,dict) and pred.get('op') in ('eq','ne') and len(pred.get('args',[]))==2:
            a,b=pred['args'];flag=b if type(b) is bool else a if type(a) is bool else None
            if flag is None:return None
            op=pred['op'];pred=a if type(b) is bool else b;positive=positive==(flag if op=='eq' else not flag)
        mid=pred.get('ref') if isinstance(pred,dict) and set(pred)=={'ref'} else None
        if mid not in candidates or metrics.get(mid,{}).get('expr')!=candidates[mid]['expr']:return None
        i=proof['incomplete_condition_index'];return (i if positive else 1-i),mid
    predicate,yes,no=actual['args'];found=index(predicate)
    if not proof['authority_proved']:
        raise ProgramError('当前实际清单与原始状态存在未解决的覆盖或口径差异，不能直接采用其中一方的未列项目金额',kind='material',
            details={'failure_code':'paired_membership_conflict','actual_membership_evidence':proof})
    if found is None:
        if proof.get('reconciled_detail'):
            raise ProgramError('已逐项目核对明细状态与清单，请直接使用已生成的冻结判断，不要自行把空值当作已回款。',kind='coverage',
                details={'failure_code':'paired_membership_authority','actual_membership_evidence':proof,'actual_predicate':predicate})
        if proof['source_status_objectwise_agrees'] is True:return None  # exact current physical-state equivalent may be proved separately
        raise ProgramError('原件已明确按实际清单冻结，当前完整项目键名单成员判断是金额条件；请使用已核验名单布尔指标，原始状态仅作交叉核对',kind='coverage',
            details={'failure_code':'paired_membership_authority','actual_membership_evidence':proof,'actual_predicate':predicate})
    i,mid=found;second=None
    if isinstance(no,dict) and no.get('op')=='if':
        args=no.get('args',[])
        if len(args)!=3 or args[2] is not None or index(args[0])!=(1-i,mid):
            raise ProgramError('名单真/假两个金额分支必须是同一实际成员判断的互补条件，不能另用状态或其他金额',kind='coverage')
        second=args[0];no=args[1]
    condition={'mode':'authoritative_complete_key_membership','metric':mid,'predicate':predicate,'true_source_condition':definition['conditions'][i],
        'false_source_condition':definition['conditions'][1-i],'source_rules':list(dict.fromkeys([*proof['authority_rules'],*proof['worksheet_rules']])),
        'actual_membership_evidence':deepcopy(proof)}
    if second is not None:condition['second_category_guard']=second
    return i,yes,no,condition


def actual_paired_source_contracts(catalog,scope,datasets,metrics,pairs,obligations,program,*,include_linked_metric_authority=False,registered_list_membership=False):
    categories=actual_paired_category_contracts(catalog,scope,metrics,pairs,program)
    memberships=actual_paired_membership_contracts(catalog,scope,datasets,metrics,pairs,obligations,program,categories,include_linked_metric_authority=include_linked_metric_authority,registered_list_membership=registered_list_membership)
    from bonus_agent.reconciled_status import paired_contract
    reconciled=paired_contract(catalog,scope,datasets,metrics,obligations,program,pairs)
    if set(reconciled) & (set(categories) | set(memberships)):
        raise ProgramError('项目自身状态或另有明确清单口径，不能再用明细核对结果替换。',owner='reference_mapping',kind='coverage')
    memberships.update(reconciled)
    return {rid:{**({'category':categories[rid]} if rid in categories else {}),**({'membership':memberships[rid]} if rid in memberships else {})}
            for rid in sorted(set(categories)|set(memberships))}


def reviewed_membership_projections(catalog,scope,datasets,metrics,pairs,obligations,program,*,include_linked_metric_authority=False,registered_list_membership=False):
    """Expose a proved upstream categorical membership predicate as Boolean.

    The reviewed text metric stays unchanged for reporting. Its exact IF
    predicate can be consumed by a downstream funding branch only if the
    actual complete-key list, its original authority and the original two
    conditions prove that predicate. Neither a metric name nor a text
    value's truthiness is an executable funding condition. Saved proofs are
    reconstructed from the current upstream contract and original files.
    """
    from bonus_agent.adaptive_rules import normalized
    from bonus_agent.recovery import fingerprint
    if not pairs:return None
    original=actual_paired_source_contracts(catalog,scope,datasets,metrics,pairs,obligations,program,
        include_linked_metric_authority=include_linked_metric_authority,registered_list_membership=registered_list_membership)
    proposed={};origins={}
    for mid,m in metrics.items():
        expr=m.get('expr');rids=m.get('rules',[])
        if m.get('type')!='text' or not rids or not isinstance(m.get('owner'),str) or not isinstance(m.get('label'),str) or not isinstance(expr,dict) or set(expr)!={'op','args'} or expr['op']!='if':continue
        args=expr['args']
        if not isinstance(args,list) or len(args)!=3:continue
        pred,yes,no=args
        if not isinstance(pred,dict) or not all(isinstance(v,str) and v.strip() for v in (yes,no)) or normalized(yes)==normalized(no):continue
        ident='source_condition:'+fingerprint({'origin':mid,'actual_if':expr,'rules':rids})[:20]
        if ident in metrics or ident in proposed:continue
        proposed[ident]={'label':m['label']+'（原件完整名单成员布尔条件）','expr':deepcopy(pred),'type':'bool','rules':list(rids),'owner':m['owner']}
        origins[ident]={'origin_metric':mid,'actual_if':deepcopy(expr),'actual_labels':[yes,no]}
    if not proposed:return None
    all_proofs=actual_paired_source_contracts(catalog,scope,datasets,{**metrics,**proposed},pairs,obligations,program,
        include_linked_metric_authority=include_linked_metric_authority,registered_list_membership=registered_list_membership)
    accepted={};proofs={}
    for rid,pair in pairs.items():
        if original.get(rid,{}).get('membership',{}).get('authority_proved'):continue
        member=all_proofs.get(rid,{}).get('membership',{})
        if not member.get('authority_proved'):continue
        candidates=member['metric_candidates']
        # A genuine alternative executable list predicate must not be
        # disambiguated by a convenient display label or matching totals.
        if len(candidates)!=1:continue
        ident=next(iter(candidates))
        if ident not in proposed:continue
        origin=origins[ident];yes,no=map(normalized,origin['actual_labels']);labels=_labels(pair);i=member['incomplete_condition_index']
        if labels and [yes,no]==[normalized(labels[i]),normalized(labels[1-i])]:
            label_proof={'kind':'literal_complementary_condition_labels','actual_rule':rid,'actual_labels':origin['actual_labels']}
        else:
            # The worksheet proof already identifies the action on the
            # incomplete class. The exact action/negated-action labels may
            # present the SAME predicate (e.g. 冻结/不冻结). Do not mistake a
            # substring of "冻结奖金发放" such as 发放 for the action, or
            # reverse the polarity of an approved membership test.
            action_rules={k:q for k,q in member['worksheet_rules'].items()
                if yes in re.findall(r'冻结|不发放|不发',normalized(q))}
            if no!='不'+yes or yes.startswith('不') or not action_rules:continue
            label_proof={'kind':'literal_action_and_its_negation','actual_action':yes,'actual_worksheet_rules':action_rules,'actual_labels':origin['actual_labels']}
        accepted[ident]=proposed[ident];proofs[rid]={'metric':ident,**origin,'label_proof':label_proof,'actual_membership_evidence':member}
    if not accepted:return None
    return {'metrics':accepted,'proofs':proofs}


PAIRED_SOURCE_GUIDANCE=('原文互补双分支条件必须绑定完整IF及两个金额算式；actual_paired_source_contracts包含当前逐对象实际来源证明。membership.authority_proved=true表示当前批次的完整键成员判断已验证，直接使用metric_candidates中的真实布尔指标（成员=true、非成员=false；也允许同一布尔指标明确true/false的两分支保护）。'
    '有reconciled_detail时，程序已逐项目核对原单和清单，只按本批相符的状态计算，不推断其他批次。另有明确清单规则时按其适用范围执行。若实际冲突且无优先顺序，列出差异项目提问。'
    'category.exhaustive=true且不存在冲突的名单授权时，可直接按物理状态与两类原文字面值比较，或同源第二类保护、未知分支null。nullable不代表本批实际有空白。actual_existing_formula_dependencies给出已编译金额的真实算式；结构完全相同的分支可以直接引用，不需重复展开。symbols只需绑定两条金额算式的实际因子，条件由IF独立验证；若明确绑定原文两个条件符号，只允许与实际谓词及其真实互补布尔指标一致。')
