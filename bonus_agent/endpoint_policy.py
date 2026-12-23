"""Source-scoped endpoint conventions for the common interval compiler.

Literal recognition is a safe shortcut. Unrecognized wording stays with a
reviewed schedule candidate. The executor accepts any verified physical axis;
amounts, thresholds, table IDs and historical counts are never hardcoded.
"""
from __future__ import annotations

import re
from copy import deepcopy
from bonus_agent.adaptive_rules import normalized
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError
from bonus_core.engine.intervals import parse_interval,resolve_inclusions


def declared_endpoint_policy(quote):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).strip('。.;；')
    if re.match(r'例如|示例|举例|舊|旧|如果|若|不得|禁止|不再|是否|请确认',q):return None
    directions={x.replace('開','开').replace('閉','闭') for x in re.findall(r'左开右闭|左開右閉|左闭右开|左閉右開',q)}
    if len(directions)!=1 or not re.search(r'相邻|相鄰|档位|檔位|阶梯|階梯|区间|區間',q):return None
    if not re.search(r'未(?:注明|标明|明示|明确|标注)|未(?:註明|標明|明確)|无明确|没有明确|含糊|未写',q):return None
    # Extra independent policy action is not absorbed by a shortcut.
    # Quoted companion clauses have their own precise linkage below.
    if re.search(r'扣减|扣除|暂扣|冻结|另加|另乘|不参与|不纳入|四舍五入|封顶|保底',q):return None
    inclusive=directions.pop()=='左闭右开'
    if (inclusive and re.search(r'等于上界归本档|等於上界歸本檔',q) or
            not inclusive and re.search(r'等于下界归本档|等於下界歸本檔',q)):
        return {'conflict':True,'default_shared':inclusive,'quote':quote}
    axis=re.search(r'相(?:邻|鄰)(?P<axis>[^,，。；;:：]{1,32}?)(?:档位|檔位|区间|區間)',q)
    name=axis['axis'] if axis else None
    if not name and not re.search(r'本批.{0,25}(?:阶梯|階梯|区间|區間)表|所有.{0,20}(?:阶梯|階梯|区间|區間)表',q):return None
    return {'default_shared':inclusive,'axis':name,'quote':quote}


def possible_endpoint_obligation(quote):
    """Prioritize unresolved semantic candidates; never treat this as proof."""
    q=normalized(quote)
    return bool(re.search(r'档|檔|阶梯|階梯|区间|區間',q) and re.search(r'端点|端點|边界|邊界|上下界|上界|下界|比较符号|比較符號|左开|左開|左闭|左閉|等于|等於|刚好|剛好|恰好',q))


def quoted_band_choice(text):
    """A question can quote both actual bands without saying 'endpoint'."""
    def band(label,rate):
        return rf'[“「"](?P<{label}>[^”」"]{{1,70}})[”」"][档檔]的?(?P<{rate}>[+-]?\d+(?:\.\d+)?[%‰]?)'
    if '?' in text.rstrip('?') or re.search(r'是否|另[有按]|还要|还需|封顶|保底|舍入|扣减|冻结|改用',text):return None
    return re.search(r'(?:(?:正好|恰好|刚好|剛好)(?:为|為|是)?|等于|等於)'
                     r'(?P<point>[+-]?\d+(?:\.\d+)?(?:万元|亿元|万|亿|元|%|‰)?)时?,?(?:应|应该)?按'
                     +band('label','rate')+r'还是(?:按)?'+band('other','second')
                     +r'(?:计算(?:提成|奖励|奖金|金额)?)?\?*$',text)


def verified_band_choice(catalog,tid,text,choice,evidence):
    """Validate both proposed rates on one physical axis and one actual edge."""
    from bonus_agent.adaptive_compiler import native_interval_layouts
    from bonus_agent.adaptive_interval_evidence import determined_native_bound_unit
    from bonus_core.engine.intervals import ordered_intervals
    table=catalog.tables[tid]
    if len(evidence)!=1:return False
    layout=native_interval_layouts(catalog).get(tid,{})
    for form in layout.get('forms',[]):
        axis=re.split(r'阶梯|階梯|区间|區間|档位|檔位|\(',normalized(str(form['axis'])))[0]
        if not axis or not text[:choice.start()].endswith(axis):continue
        labels=[normalized(str(v)) for v in form['labels']]
        if any(labels.count(choice[k])!=1 for k in ('label','other')):continue
        i,j=labels.index(choice['label']),labels.index(choice['other'])
        if i==j or normalized(str(form['rates'][i]))!=choice['rate'] or normalized(str(form['rates'][j]))!=choice['second']:continue
        unit=determined_native_bound_unit(form,layout.get('percent_axis',False))
        if not unit:continue
        try:
            iv=intervals_for_schedule(form['labels'],unit)
            point=intervals_for_schedule(['>='+choice['point']],unit)[0].lower
            order,_=ordered_intervals(iv,resolve_inclusions(iv,[True]*len(iv)))
        except (ValueError,KeyError,TypeError,ArithmeticError):continue
        if abs(order.index(i)-order.index(j))!=1:continue
        if not (iv[i].upper==point==iv[j].lower or iv[j].upper==point==iv[i].lower):continue
        physical=form['layout']
        for k in (i,j):
            row,col=((physical['rows'][k],physical['band_column']) if physical['orientation']=='rows'
                     else (physical['band_row'],physical['columns'][k]))
            loc=table.location(row,col)
            e=evidence[0]
            if (e.get('ok') and e.get('file') in (loc,table.file+' / '+loc)
                    and labels[k] in normalized(str(e.get('quote','')))):return True
    return False


def _current_source_units(sources,period):
    from bonus_core.data.period import Period
    try:current=Period.parse(str(period)) if period else None
    except ValueError:current=None
    allowed={}
    for u in sources.values():
        if u.get('superseded_entirely'):continue
        raw=normalized(u.get('active_text',u.get('text','')))
        for m in re.finditer(r'(?:仅|只)适用于(?:核算期间|核算期|期间)?[:：]?(\d{4}[-年/.]?\d{1,2}月?(?:(?:~|～|至|到|—|–)\d{4}[-年/.]?\d{1,2}月?)?)(?!\d)',raw):
            try:window=Period.parse(m[1])
            except ValueError:window=None
            valid=bool(current and window and window.start<=current.start and current.end<=window.end)
            allowed[u['file']]=allowed.get(u['file'],True) and valid
    return {uid:u for uid,u in sources.items() if not u.get('table') and not u.get('superseded_entirely') and allowed.get(u['file']) is not False}


def verified_endpoint_source_policies(catalog,period,*,units=None,table_ids=None,layouts=None):
    """Project literal current endpoint declarations to their actual axes.

    This is a source/physical-table proof before calculation, not a guessed
    choice of an interval or a financial user answer. A different axis,
    conflicting declarations, or an explicitly out-of-period note cannot
    resolve a question. The schedule compiler still verifies its actual
    bound labels, units, inclusions and monetary method separately.
    """
    if catalog is None:return {}
    sources=_current_source_units(units if units is not None else catalog.blocks,period)
    if layouts is None:
        from bonus_agent.adaptive_compiler import native_interval_layouts
        layouts=native_interval_layouts(catalog)
    declarations=[]
    for uid,u in sources.items():
        quote=u.get('active_text',u.get('text',''));d=declared_endpoint_policy(quote)
        if not d:continue
        if d.get('conflict'):return {}  # material conflict needs independent handling
        declarations.append({**d,'unit':uid,'file':u['file'],'where':u['where'],'source_digest':fingerprint(quote)})
    result={}
    for tid,layout in layouts.items():
        if table_ids is not None and tid not in table_ids:continue
        forms=[];complete=True
        for f in layout.get('forms',[]):
            axis=normalized(str(f['axis']))
            matching=[d for d in declarations if not d['axis'] or normalized(d['axis']) in axis]
            defaults={d['default_shared'] for d in matching}
            if len(defaults)!=1:complete=False;break
            lower_inclusive=next(iter(defaults))
            forms.append({'id':f['id'],'axis':f['axis'],'source_layout':f['layout'],'actual_labels':f['labels'],
                'default_shared':lower_inclusive,'direction':'左闭右开（等于下界归本档）' if lower_inclusive else '左开右闭（等于上界归本档）',
                'actual_authority':deepcopy(matching),'explicit_native_comparators_take_precedence':True})
        if complete and forms:
            t=catalog.tables[tid]
            result[tid]={'table':tid,'file':t.file,'page':t.page,'title':t.title,'forms':forms,
                'actual_table_digest':fingerprint({'rows':t.rows,'title':t.title})}
    return result


def verified_explicit_native_endpoints(catalog,*,table_ids=None,layouts=None):
    """Prove uniquely stated shared boundaries from the complete physical axis.

    Ask no user to choose a uniform open/closed convention for a table that
    already explicitly assigns each boundary, possibly to different sides.
    Resolve two opposite proposals using the SAME executor parser, including
    adjacency/gap/overlap checks. Mixed or missing authority is never guessed.
    The first computational origin is not a shared boundary.
    """
    from bonus_agent.adaptive_interval_evidence import determined_native_bound_unit
    from bonus_core.engine.intervals import ordered_intervals
    if catalog is None:return {}
    if layouts is None:
        from bonus_agent.adaptive_compiler import native_interval_layouts
        layouts=native_interval_layouts(catalog)
    result={}
    for tid,layout in layouts.items():
        if table_ids is not None and tid not in table_ids:continue
        table=catalog.tables[tid];forms=[];sources={}
        for f in layout.get('forms',[]):
            try:
                bound=determined_native_bound_unit(f,layout.get('percent_axis',False))
                if bound is None:break
                iv=intervals_for_schedule(f['labels'],bound)
                a=resolve_inclusions(iv,[True]*len(iv));b=resolve_inclusions(iv,[True]+[False]*(len(iv)-1))
                if a!=b:break  # at least one shared endpoint has no literal authority
                order,low=ordered_intervals(iv,a);other,other_low=ordered_intervals(iv,b)
                if order!=other or low!=other_low:break
                checks=[];physical=f['layout']
                def location(i):
                    row,col=(physical['rows'][i],physical['band_column']) if physical['orientation']=='rows' else (physical['band_row'],physical['columns'][i])
                    val=str(table.cell(row,col))
                    assert normalized(val)==normalized(str(f['labels'][i]))
                    loc={'unit':f'{tid}R{row}','file':table.file,'where':table.location(row,col),'quote':val,'row':row,'column':col}
                    sources[fingerprint(loc)]=loc
                    return loc
                for i in range(1,len(order)):
                    prev,cur=iv[order[i-1]],iv[order[i]]
                    if prev.include_upper is None and cur.include_lower is None:raise ValueError('shared endpoint not explicit')
                    checks.append({'bound':str(low[i]),'lower_band':location(order[i-1]),'upper_band':location(order[i]),
                        'literal_lower_band_includes_upper':prev.include_upper,'literal_upper_band_includes_lower':cur.include_lower,
                        'belongs_to':'upper_band' if a[i] else 'lower_band'})
                if not checks:break
                forms.append({'id':f['id'],'axis':f['axis'],'source_layout':physical,'bound_unit':bound,'actual_labels':list(f['labels']),
                              'actual_shared_boundaries':checks})
            except (ValueError,TypeError,KeyError,IndexError,AssertionError,ArithmeticError,ProgramError):break
        if forms and len(forms)==len(layout.get('forms',[])):
            result[tid]={'table':tid,'file':table.file,'page':table.page,'title':table.title,'forms':forms,
                'actual_authority':list(sources.values()),'actual_table_digest':fingerprint({'rows':table.rows,'title':table.title}),
                'all_shared_boundaries_explicit':True,'new_default_inferred':False}
    return result


def verified_progressive_amount_endpoints(catalog,period,*,units=None,table_ids=None,layouts=None):
    """Prove a *non-decision* for actual continuous progressive amounts.

    A shared boundary only matters to a discrete band/rate selection. When
    the original method explicitly defines a regional marginal award and
    the physical tables are contiguous monetary rate bands, evaluate both
    possible assignments of every unmarked boundary. Neither is a financial
    endpoint confirmation. Leave unfamiliar, conflicting or whole-rate
    methods to the actual consumer/finance rather than guessing a default.
    """
    from decimal import Decimal,localcontext
    from fractions import Fraction
    from bonus_agent.adaptive_interval_evidence import determined_native_bound_unit,determined_native_rate_unit
    from bonus_agent.adaptive_sources import convert_value
    from bonus_core.engine.intervals import ordered_intervals
    from bonus_core.engine.commission import tier_amount,tier_check
    if catalog is None:return {}
    if layouts is None:
        from bonus_agent.adaptive_compiler import native_interval_layouts
        layouts=native_interval_layouts(catalog)
    sources=_current_source_units(units if units is not None else catalog.blocks,period)
    # This proof is not permission to ignore explicit or disputed endpoint
    # policy. Those obligations have their own normal source-bound handling.
    if any(possible_endpoint_obligation(u.get('active_text',u.get('text',''))) for u in sources.values()):return {}
    declarations=[];contrary=[]
    for uid,u in sources.items():
        quote=u.get('active_text',u.get('text',''));q=normalized(quote).strip('。.;；')
        if re.search(r'整档|整檔|全额(?:计算|計算)|全額(?:计算|計算)|非累进|非累進|不(?:按|采用|使用)?(?:超额|超額)?累[进進]',q):contrary.append(q)
        # Positive, complete method declaration (not an example, question,
        # refusal or one half of an alternative). The subject and the stated
        # mapping scope must both be present; no inference from rate values.
        m=re.fullmatch(r'(?:销售|銷售)?阶梯(?P<award>提成|佣金|奖金|獎金)[|:：=]按(?:区域|區域|地区|地區)(?:对应|對應|分别|分別|适用|適用)(?:超额|超額)累[进進](?:阶梯|階梯)?(?:比例|费率|費率)?(?:计算|計算)',q)
        if m:declarations.append({'unit':uid,'file':u['file'],'where':u['where'],'quote':quote,
            'award_subject':m['award'],'source_digest':fingerprint(quote),'explicit_method':'progressive','scope':'by_region'})
    if not declarations or contrary:return {}
    result={}
    for tid,layout in layouts.items():
        if table_ids is not None and tid not in table_ids:continue
        if layout.get('percent_axis'):continue
        forms=[];table=catalog.tables[tid]
        award_text=normalized(str(table.title))
        matching=[d for d in declarations if d['award_subject'] in award_text]
        if not matching:continue
        for form in layout.get('forms',[]):
            # The criterion is money, not a performance percentage or score;
            # coefficient axes and raw multiplier values are not amount bands.
            axis=normalized(str(form['axis']));rate_label=normalized(str(form['rate_label']))
            bound=determined_native_bound_unit(form,False);rate_unit=determined_native_rate_unit(form)
            if (bound not in ('raw','wan','yi') or rate_unit not in ('percent','permille') or
                not re.search(r'销售额|銷售額|销售金额|銷售金額|金额|金額|RMB|CNY|元|万元|億元',axis,re.I) or
                re.search(r'系数|係数|coefficient|factor',rate_label,re.I)):
                forms=[];break
            try:
                iv=intervals_for_schedule(form['labels'],bound)
                left=resolve_inclusions(iv,[True]*len(iv),default_shared=True)
                right=resolve_inclusions(iv,[True]*len(iv),default_shared=False)
                order,low=ordered_intervals(iv,left);other_order,other_low=ordered_intervals(iv,right)
                if order!=other_order or low!=other_low:forms=[];break
                rates=[convert_value(raw,{'kind':'number','unit':rate_unit,'nullable':False}) for raw in form['rates']]
                a=tuple((x,rates[i],flag) for x,i,flag in zip(low,order,left));b=tuple((x,rates[i],flag) for x,i,flag in zip(low,order,right))
                probes=[]
                with localcontext() as ctx:
                    ctx.prec=80
                    for i,(x,l,r) in enumerate(zip(low,left,right)):
                        if i==0 or l==r:continue
                        aa=tier_amount(x,a,'progressive','error');bb=tier_amount(x,b,'progressive','error')
                        ea=tier_check(x,a,'progressive','error');eb=tier_check(x,b,'progressive','error')
                        if not (Fraction(aa)==Fraction(bb)==ea==eb):raise ValueError('actual amount not invariant')
                        probes.append({'exact_shared_amount':str(x),'previous_label':str(iv[order[i-1]].label),'current_label':str(iv[order[i]].label),
                            'lower_band_rate':str(a[i-1][1]),'upper_band_rate':str(a[i][1]),'amount_under_both_assignments':str(aa)})
                forms.append({'id':form['id'],'axis':form['axis'],'rate_label':form['rate_label'],'source_layout':form['layout'],
                    'actual_labels':form['labels'],'actual_shared_boundary_probes':probes})
            except (ValueError,TypeError,KeyError,ProgramError,ArithmeticError):forms=[];break
        if forms and len(forms)==len(layout['forms']) and any(f['actual_shared_boundary_probes'] for f in forms):
            result[tid]={'table':tid,'file':table.file,'page':table.page,'title':table.title,'forms':forms,
                'actual_authority':deepcopy(matching),'method':'progressive','amount_invariant_only':True,'endpoint_policy_confirmed':False,
                'discrete_rate_consumer_still_requires_authority':True,'actual_table_digest':fingerprint({'rows':table.rows,'title':table.title})}
    return result


def _linked_companion(quote):
    q=normalized(quote).strip('。.;；')
    return bool(re.fullmatch(r'原文(?:已经|已)?明确(?:比较符号|边界|端点)(?:或(?:边界|端点|比较符号))?的[,，]?(?:以该条原文为准|按原文执行|以原文为准)',q)
        or re.fullmatch(r'(?:这里|本说明|本规则)仅确认(?:含糊|未明确|未标明)的(?:档位)?端点[,，]?(?:不改变|不修改)分段(?:累进|累计)计算规则',q))


def endpoint_contracts(phase_rules,units,layouts):
    declarations=[]
    for rid,r in phase_rules.items():
        if units[r['unit']].get('table'):continue
        if d:=declared_endpoint_policy(r['quote']):
            if d.get('conflict'):
                raise ProgramError('同一原文的端点方向与上/下界文字说明冲突，不能自行选择',owner=r['phase'],kind='material',rules=[rid],details={'failure_code':'endpoint_policy_conflict','actual_material_conflict':True,'actual_quote':r['quote']})
            linked=[other for other,v in phase_rules.items() if v['unit']==r['unit'] and other!=rid and _linked_companion(v['quote'])]
            declarations.append({**d,'rules':[rid,*linked]})
    result={}
    for tid,table in layouts.items():
        if not any(units[r['unit']].get('table')==tid for r in phase_rules.values()):continue
        for f in table['forms']:
            axis=normalized(str(f['axis']));applicable=[d for d in declarations if not d['axis'] or normalized(d['axis']) in axis]
            if not applicable:continue
            defaults={d['default_shared'] for d in applicable}
            rules=list(dict.fromkeys(r for d in applicable for r in d['rules']))
            if len(defaults)!=1:
                raise ProgramError('本次实际制度表存在互相矛盾的未标明端点口径',owner=phase_rules[rules[0]]['phase'],kind='material',metric=f['id'],rules=rules,details={'failure_code':'endpoint_policy_conflict','actual_material_conflict':True,'actual_axis':axis,'actual_table':tid,'actual_quotes':[d['quote'] for d in applicable]})
            result[f['id']]={'default_shared':defaults.pop(),'rules':rules,'table':tid,'layout':f['layout'],'axis':str(f['axis']),'labels':f['labels']}
    return result


def intervals_for_schedule(labels,unit):
    mark={'raw':'元','wan':'万','yi':'亿','percent':'%','permille':'‰'}[unit]
    return [parse_interval(x,percent=unit in ('percent','permille'),unit=mark) for x in labels]


def enforce_endpoint_schedule(schedule,policy,*,owner,schedule_id):
    """Compile the current source authority into the actual schedule."""
    try:
        actual=resolve_inclusions(intervals_for_schedule(policy['labels'],schedule['bound_unit']),schedule['includes'],
            default_shared=policy['default_shared'],continuous_amount=schedule['method']=='progressive')
    except (ValueError,KeyError,TypeError) as exc:
        raise ProgramError(f'{schedule_id} 真实档位端点核验失败：{exc}',owner=owner,kind='binding',metric=schedule_id,rules=policy['rules']) from exc
    schedule['includes']=actual
    schedule['rules']=list(dict.fromkeys([*schedule.get('rules',[]),*policy['rules']]))
    schedule['endpoint_policy']={'default_shared':policy['default_shared'],'rule_ids':list(policy['rules'])}


def verify_endpoint_usage(phase_rules,units,layouts,schedules,*,owner):
    for name,policy in endpoint_contracts(phase_rules,units,layouts).items():
        matches=[(sid,s) for sid,s in schedules.items() if s.get('layout')==policy['layout']]
        if not matches:
            raise ProgramError('实际端点规则有适用原生档位表，但该物理费率轴未进入计算合同',owner=owner,kind='coverage',metric=name,rules=policy['rules'])
        for sid,s in matches:
            expected=deepcopy(s);enforce_endpoint_schedule(expected,policy,owner=owner,schedule_id=sid)
            if expected!=s:
                raise ProgramError('实际未标明端点的财务约定没有落实到执行档位，不能用恒真检查或同额结果代替',owner=owner,kind='coverage',metric=sid,rules=policy['rules'],details={'failure_code':'endpoint_policy_binding','actual_includes':s.get('includes'),'required_includes':expected['includes'],'actual_table':policy['table']})
