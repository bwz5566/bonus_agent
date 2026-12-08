"""Source-proven residual withholding plans.

Only the explicitly stated funding topology is recognized here. The model
binds source symbols and the already verified condition; the program owns
all arithmetic, branches, signed values, conservation and rounding. Other
policies remain on the general adaptive contract path.
"""
from __future__ import annotations

from copy import deepcopy
from itertools import permutations
import re

from bonus_agent.adaptive_rules import normalized,parse_literal_formula,explicit_rounding_precisions
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError,contract


def materialize_literal_single_offset(plan,formula_bindings,rules,*,phase,local_metrics=None):
    """Complete an accounting bridge implied by MAX(total - offset, 0).

    This is the exact difference between two already defined amounts, not
    a new payment rule. Only a single, explicit named literal subtraction
    with a zero floor and no other destination is eligible. All original
    literal formulas and actual per-object funding conservation still run.
    """
    f=plan.get('funding',{});metrics=plan.get('metrics',{});total=f.get('total');payable=f.get('payable')
    if not total or total==payable or total not in metrics or payable not in metrics or f.get('destinations')!={}:return None
    candidates=[]
    for rid,b in formula_bindings.items():
        r=rules.get(rid,{});target=b.get('target') if isinstance(b,dict) else None
        if not isinstance(target,str) or target.removeprefix('person:')!=payable or b.get('path') or not r.get('formula') or not isinstance(b.get('symbols'),dict):continue
        try:original=parse_literal_formula(r['formula'],b['symbols'])
        except ProgramError:continue
        if original.get('op')!='max' or len(original['args'])!=2:continue
        from bonus_core.dsl.models import to_decimal
        args=original['args'];zero=lambda x:isinstance(x,dict) and set(x)=={'num'} and to_decimal(x['num'])==0
        if zero(args[0]):expr=args[1]
        elif zero(args[1]):expr=args[0]
        else:continue
        if not isinstance(expr,dict) or expr.get('op')!='sub' or len(expr['args'])!=2 or expr['args'][0]!={'ref':total}:continue
        deducted=expr['args'][1]
        if not isinstance(deducted,dict) or set(deducted)!={'ref'} or deducted['ref'] not in metrics or deducted['ref']==total:continue
        labels=[name for name,value in b['symbols'].items() if value==deducted]
        if len(labels)!=1:continue
        candidates.append((rid,deducted['ref'],labels[0],original))
    if len(candidates)!=1:return None
    rid,deducted,label,original=candidates[0];expr={'op':'sub','args':[{'ref':total},{'ref':payable}]}
    # Reuse an actual already computed equivalent metric if unique; don't
    # use numerical equality on the current batch as an identity test.
    compatible=[k for k,v in metrics.items() if k not in (total,payable,f.get('alloc')) and rid in v.get('rules',[]) and v['expr'] in (expr,{'op':'min','args':[{'ref':deducted},{'ref':total}]},{'op':'min','args':[{'ref':total},{'ref':deducted}]})]
    mid=compatible[0] if len(compatible)==1 else 'source_funding_offset:'+fingerprint({'rule':rid,'total':total,'payable':payable,'offset':deducted})[:16]
    if mid not in metrics:
        metric={'label':str(label)+'实际抵扣','expr':expr,'type':'number','owner':phase,'rules':[rid]}
        metrics[mid]=metric
        if local_metrics is not None:local_metrics[mid]=deepcopy(metric)
    f['destinations']={mid:str(label)+'实际抵扣'};f['rules']=list(dict.fromkeys(f['rules']+[rid]))
    return {'formula_rule':rid,'actual_formula':rules[rid]['quote'],'verified_original_shape':original,'amount_metric':mid,'total':total,'payable':payable,'deduction_source_metric':deducted}


def validate_funding_rounding(program,rules,*,phase='hold_policy',formula_bindings=None):
    """Prove the separate allocation-rounding obligation against real rules.

    CalculationProgram proves the shape and the actual numeric result of the
    bridge. Here we check its policy (which amount, when, precision) against
    the current source, not a guessed default or the reporting precision.
    The proof is derived on every replay and does not mutate the amount view
    or the frozen financial contract.
    """
    from bonus_core.dsl.models import to_decimal
    f=program.funding;metrics=program.metrics;base=f['payable'];allocation=f['alloc']
    relevant={rid:r for rid,r in rules.items() if r.get('phase')==phase}
    cited=set(f.get('rules',[]));mid=allocation;seen=set()
    while mid not in seen:
        seen.add(mid);m=metrics[mid];cited.update(m.get('rules',[]));e=m['expr']
        if not isinstance(e,dict) or set(e)!={'ref'}:break
        mid=e['ref']
    def precision(expr):
        value=program.resolve_metric_alias(expr)
        if isinstance(value,dict) and set(value)=={'num'}:value=value['num']
        elif isinstance(value,dict) and set(value)=={'param'}:value=program.inputs.parameters.get(value['param'])
        try:
            n=to_decimal(value)
            return int(n) if n==int(n) and 0<=n<=8 else None
        except (ValueError,TypeError,ArithmeticError):return None
    def leaves(expr):
        if expr=={'ref':base}:return [None]
        if isinstance(expr,dict) and expr.get('op')=='round':return [precision(expr['args'][1])]
        if isinstance(expr,dict) and expr.get('op')=='if':return leaves(expr['args'][1])+leaves(expr['args'][2])
        return [None]
    def rounding_nodes(expr):
        if not isinstance(expr,dict):return []
        if expr.get('op')=='round':return [expr]
        if expr.get('op')=='if':return rounding_nodes(expr['args'][1])+rounding_nodes(expr['args'][2])
        return []
    def positive_policy(q):
        return not re.search(r'(?:不|不得|禁止|无需|不应|不要)(?:进行|提前|再|额外)?(?:四舍五入|舍入|保留(?:到|至)分)',q) and not re.search(r'(?:报表|展示|显示)(?:金额|精度|格式|值)?[^。；;]{0,15}(?:保留|舍入|小数)|(?:仅|只)(?:供|作)?(?:展示|显示|报表)',q)
    def actual_final_policy(q):
        if not positive_policy(q):return False
        money=r'(?:正常)?(?:可分配|分配|归属|应发|实发|支付|发放)(?:提成|奖金|金额|奖励|额)?'
        if phase=='roster':
            # An earlier allocation/recipient rounding rule is distinct from
            # rounding a final independently computed employee payment.
            return bool(re.search(r'(?:最终|实际|本期|本次|个人|员工|人员|每人|逐人)?(?:实发|应发|支付|发放)(?:金额|奖金|提成|额)?[^。；;]{0,60}(?:四舍五入|保留(?:到|至)分|保留\d位)',q))
        return bool(re.search(r'(?:项目|订单|合同|交易|主对象)[^。；;]{0,40}'+money+r'[^。；;]{0,60}(?:四舍五入|保留(?:到|至)分|保留[0-8零一二两三四五六七八]位)',q)
                    or re.search(money+r'[^。；;]{0,50}(?:四舍五入|保留(?:到|至)分)[^。；;]{0,35}(?:再|后|先于)?(?:分配|归属|角色|人员)',q))
    mandatory={};witness={};literal_targets=set()
    for rid,r in relevant.items():
        q=normalized(r['quote']);ds=explicit_rounding_precisions(q)
        literal=bool(r.get('formula') and re.search(r'\bROUND\s*\(',str(r['formula']),re.I))
        if literal:
            ds.update(int(m[1]) for m in re.finditer(r'[,，]\s*([0-8])\s*\)',str(r['formula'])))
            b=(formula_bindings or {}).get(rid,{})
            if isinstance(b,dict) and isinstance(b.get('target'),str):literal_targets.add(b['target'].removeprefix('person:'))
        if rid in cited and positive_policy(q) and (ds or literal):witness[rid]={'digits':sorted(ds),'literal':literal,'quote':r['quote']}
        # Only an unambiguous, explicit final-money instruction makes every
        # allocation branch round; reporting, prior-phase formulas and
        # optional/conditional rules do not become invented defaults.
        if ds and actual_final_policy(q) and not re.search(r'(?:若|如果|仅当|只有|除非|视情况|按情况)',q):
            if len(ds)!=1:raise ProgramError('同一分配舍入规则给出了不同位数，需要按原文区分实际适用金额',owner=phase,kind='coverage',rules=[rid],details={'failure_code':'funding_rounding_source','quote':r['quote'],'precisions':sorted(ds)})
            mandatory[rid]=next(iter(ds))
    recipe=program.allocation_rule;rounds=rounding_nodes(recipe);actual=leaves(recipe)
    # A fixed direct commission may already BE the source-authorized rounded
    # amount; in that case the funding handoff has no additional rounding.
    if not rounds and mandatory:
        intrinsic=program.resolve_metric_alias({'ref':base})
        if isinstance(intrinsic,dict) and intrinsic.get('op')=='round':
            rounds=[intrinsic];actual=[precision(intrinsic['args'][1])]
    def reject(message,ids):
        raise ProgramError(message,owner=phase,kind='coverage',metric=allocation,rules=list(dict.fromkeys(ids)),
            details={'failure_code':'funding_rounding_source','payable_metric':base,'allocation_metric':allocation,'allocation_expression':metrics[allocation]['expr'],
                     'actual_precisions':actual,'required_precisions':mandatory,'source_rounding_rules':witness})
    if mandatory:
        expected=set(mandatory.values())
        if len(expected)!=1 or not rounds or set(actual)!=expected:
            reject('实际分配金额没有落实原文明确的舍入时点/位数；应对正常余额执行原文规定的舍入，而不是更改金额或略过规则',list(mandatory))
    if rounds:
        allowed={n for v in witness.values() for n in v['digits']}
        exact_literal=bool(literal_targets&seen)
        if not witness or any(x not in allowed and not exact_literal for x in (precision(n['args'][1]) for n in rounds)):
            reject('分配舍入没有可核对的实际来源或位数依据；汇总显示精度不能代替业务分配舍入',list(cited&set(relevant)))
    return {'method':'source_proven_rounding' if rounds else 'no_extra_rounding','precisions':actual,'rules':sorted(witness),'required':mandatory}


def recognize_project_rounding(rules,*,extended=False):
    """Recognize the real post-withholding project amount and its rounding.

    The source may put precision and residual in a single clause or in
    distinct clauses from the same physical paragraph. Both spellings bind
    the same actual operator. An unrelated residual is not silently consumed.
    """
    precisions={};residuals=[]
    def delta(text):
        q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(text)).rstrip('。;；.')
        return bool(re.fullmatch(r'(?:(?:每个)?(?:项目|订单|合同|主对象|对象))?舍入(?:产生的)?(?:资金)?(?:对账)?(?:差额|尾差)(?:须|应|需)?(?:单列|单独列示|单独记录)(?:并汇总)?',q))
    for rid,r in rules.items():
        if r.get('formula'):continue
        q=normalized(r['quote'])
        actual=explicit_rounding_precisions(q)
        object_prefix=r'(?:每个|逐个|每笔|逐笔|每项)?' if extended else r'(?:每个|逐个|每笔|逐笔|每项)'
        if actual and re.search(object_prefix+r'(?:项目|订单|合同|主对象|对象)[^。；;]{0,55}(?:正常可分配|正常分配|可分配|归属)(?:提成|奖金|金额|奖励)[^。；;]{0,25}(?:四舍五入|保留(?:到|至)分|保留(?:到|至)?(?:小数点后)?[0-8零一二两三四五六七八]位)',q) and not re.search(r'(?:不|不得|禁止|无需)(?:进行)?(?:四舍五入|保留(?:到|至)分|保留(?:到|至)?(?:小数点后)?[0-8零一二两三四五六七八]位)',q):
            if len(actual)!=1:return None
            precisions[rid]=next(iter(actual))
    if not precisions or len(set(precisions.values()))!=1:return None
    for rid,r in rules.items():
        if r.get('formula'):continue
        if rid in precisions and any(delta(x) for x in re.split(r'[。；;]',r['quote'])):
            residuals.append(rid);continue
        if rid not in precisions and delta(r['quote']) and r.get('unit') and any(rules[p].get('unit')==r['unit'] for p in precisions):
            residuals.append(rid)
    return {'digits':next(iter(precisions.values())),'precision_rules':list(precisions),'residual_rules':residuals,
            'rules':list(dict.fromkeys([*precisions,*residuals]))}


def recognize_residual_funding(rules,*,diagnostic=None,extended=False,allow_partial=False):
    def one(predicate):
        ids=[rid for rid,r in rules.items() if predicate(r)]
        return ids[0] if len(ids)==1 else None
    def pipe_label(r):
        parts=r['quote'].split('|')
        return parts[0].strip() if len(parts)==2 and normalized(parts[1]).rstrip('。')==normalized(r.get('formula') or '').rstrip('。') else ''
    gross=one(lambda r:r.get('formula') and re.search(r'总金额|总额',pipe_label(r)) and not re.search(r'冻结|暂扣|扣减|分配',pipe_label(r)))
    risk=one(lambda r:r.get('formula') and re.search(r'每个项目.*先算[「“][^」”]+[」”]\s*[=＝]',r['quote']) and re.search(r'也一样要算|均要计算|均须计算|无论',r['quote']))
    if not gross or not risk:return None
    risk_label=re.search(r'先算[「“]([^」”]+)[」”]',rules[risk]['quote'])[1];gross_label=pipe_label(rules[gross])
    normal=one(lambda r:r.get('formula') and risk in r.get('defined_formula_symbols',{}).values() and re.search(r'没有.+?的项目[：:]',r['quote']))
    if not normal:return None
    n=re.search(r'没有(.+?)的项目[：:]\s*([^=＝]+?)\s*[=＝]',rules[normal]['quote'])
    if not n:return None
    condition,normal_label=n[1].strip(),n[2].strip()
    pattern=r'有'+re.escape(condition)+r'的项目[：:]\s*剩下的部分[（(](.+?)[）)]\s*整笔记为[「“]([^」”]+)[」”][，,]\s*'+re.escape(normal_label)+r'为\s*0'
    debt=one(lambda r:re.search(pattern,r['quote']) and normalized(re.search(pattern,r['quote'])[1])==normalized(rules[normal]['formula']))
    if not debt:return None
    debt_label=re.search(pattern,rules[debt]['quote'])[2]
    legacy=one(lambda r:r.get('formula') and re.search(r'未回款.*冻结.{0,12}[=＝].*总(?:额|金额).*已回款.*冻结.{0,12}[=＝]',r['quote']))
    net=one(lambda r:r.get('formula') and '可分配' in pipe_label(r) and '-' in normalized(r['formula']))
    rounding=recognize_project_rounding(rules,extended=extended)
    if not all((legacy,net,rounding)) or not extended and not rounding['residual_rules']:return None
    digits=rounding['digits']
    rounding_rules=list(rounding['rules']);freeze_rules=[];summary_rules=[];balance=[];releases=[];alloc_label=pipe_label(rules[net])
    classified={gross,risk,normal,debt,legacy,net,*rounding_rules}
    destinations=(normalized(debt_label),normalized(risk_label),normalized(normal_label))
    gross_labels={normalized(gross_label),normalized(gross_label).replace('总金额','总额')}
    balance_literals={'+'.join(order)+'='+name+'合计' for order in permutations(destinations) for name in gross_labels}
    for rid,r in rules.items():
        if rid in classified or r.get('formula'):continue
        q=normalized(r['quote'])
        if digits==2 and re.search(r'先按.*可分配金额保留到分',q):
            rounding_rules.append(rid);classified.add(rid)
            label=re.search(r'[“「]([^”」]+)[”」]',r['quote'])
            if label:alloc_label=label[1]
        elif (condition in q and re.search(r'清单内.*冻结.*未列.*不冻结',q)) or re.search(r'存在未回款.*整个项目冻结',q):
            freeze_rules.append(rid);classified.add(rid)
        elif re.fullmatch(r'汇总(?:各项目)?(?:提成|奖金)(?:总)?金额[。.]?',q):
            summary_rules.append(rid);classified.add(rid)
        elif re.fullmatch(r'(?:其余|其他)(?:暂扣|扣减|冻结)(?:仍|继续)?按(?:现行|原有|原)(?:的)?规则(?:执行|计算)?[。.]?',q):
            # A confirmed continuation does not specify an additional
            # deduction. Retain it only when the rest of the actual
            # original funding topology is completely classified below.
            summary_rules.append(rid);classified.add(rid)
        elif '汇总' in q and any(form in q for form in balance_literals):
            balance.append(rid);classified.add(rid)
        # Exact prior-period release only: preserve the original condition
        # without adding a second current-period amount or deduction. Do
        # not recognize a new formula, current payment or unproven exception.
        elif not re.search(r'本次|本期|当前|当期|本月|另扣|加发|补发金额[=：:]',q) and (
              re.fullmatch(r'当[^。；;]{1,100},?(?:会)?把(?:之前|此前|往期)暂(?:时)?未发放的(?:提成|奖金)(?:发放|补发)[。.]?',q) or
              re.fullmatch(r'如果有(?:奖金|提成)暂缓发放[,，]以[^。；;]{1,20}为单位依据[^。；;]{1,30}情况做(?:奖金|提成)补发[。.]?',q)):
            releases.append({'rule':rid,'kind':'prior_period_release'});classified.add(rid)
        elif (re.match(r'^(?:两类|两种|分别).{0,16}(?:分开记|分开列|分别记录)',q) and
              '补发条件' in q and q.count('补发')>=3 and all(normalized(x) in q for x in (debt_label,risk_label)) and
              not re.search(r'本次|本期|当前|当期|加发|另扣|补发金额[=：:]',q)):
            releases.append({'rule':rid,'kind':'separate_release_conditions'});classified.add(rid)
    # Never silently consume a new deduction, exception or different policy.
    # A proven explicit aggregate equality also supplies the total-summary
    # obligation when the source's separate "sum total and each person"
    # sentence was correctly kept in the downstream person stage.
    if diagnostic is not None:
        # The recognized arithmetic topology is distinct from completeness
        # of the phase's responsibility set. Unclassified actual clauses
        # must not silently disable the model-independent path or disappear.
        diagnostic.update({'core_complete':bool(freeze_rules and balance),
            'recognized_rules':sorted(classified),'unclassified_rules':sorted(set(rules)-classified),
            'core_rules':{'gross':gross,'risk':risk,'normal':normal,'debt':debt,'legacy':legacy,'net':net,
                          'rounding':rounding_rules,'freeze':freeze_rules,'balance':balance}})
    remaining=sorted(set(rules)-classified)
    if (remaining and not (extended and allow_partial)) or not freeze_rules or not balance:return None
    ids={name:'source_funding:'+name+':'+fingerprint({'gross':rules[gross]['quote'],'risk':rules[risk]['quote'],'debt':rules[debt]['quote'],'role':name})[:12] for name in ('gross','risk','remainder','debt','freeze','payable','alloc','round_delta')}
    return {'gross':gross,'risk':risk,'normal':normal,'debt':debt,'legacy':legacy,'net':net,'rounding_rules':rounding_rules,'freeze_rules':freeze_rules,'summary_rules':summary_rules+balance,'release_conditions':releases,'digits':digits,'condition':condition,'ids':ids,'labels':{'gross':gross_label,'risk':risk_label,'debt':debt_label,'normal':normal_label,'net':pipe_label(rules[net]),'alloc':alloc_label},'rules':list(rules),**({'unclassified_rules':remaining} if remaining else {})}


def signed_value_policy_proof(quote):
    """Distinguish a prohibition against altering a sign from an instruction.

    Only complete negative directives about negative values themselves are
    removed from the *conflict scan*. Their original text and obligation are
    never removed. A new zero floor, absolute value, or extra deduction still
    requires its own actual financial contract.
    """
    # Source blocks retain Markdown/Word list punctuation. Remove only an
    # actual presentation marker at the start of a physical line BEFORE
    # whitespace normalization. A minus in a value or expression is not a
    # list marker. Keep the full original quote and every removed marker.
    markers=[]
    def presentation(m):
        markers.append(m['marker']);return ''
    plain=re.sub(r'(?m)^[ \t]*(?P<marker>[-*+•][ \t]+|\d{1,3}[.)][ \t]+|\d{1,3}、[ \t]*|[（(]\d{1,3}[）)][ \t]+)(?=[^\r\n])',
                 presentation,str(quote))
    q=normalized(plain);subject=r'负(?:值|数|基数|金额|提成|奖金|的后续金额|的金额)'
    subjects=subject+r'(?:(?:或|和|及|、)'+subject+r')*'
    prohibit=r'(?:不得|不能|不应|不允许|禁止)';action=r'(?:归零|置零|记为0|设为0|取绝对值|改为正值)'
    negated=re.compile(r'(?:'+prohibit+r'(?:擅自|直接|一律)?(?:将|把)?'+subjects+r'|'+subjects+prohibit+r')(?:擅自|直接|一律)?'+action)
    protected=[];ordinary=[]
    for span in re.split(r'[。；;\n]+',q):
        if not span:continue
        if negated.fullmatch(span):protected.append(span)
        else:ordinary.append(span)
    text='。'.join(ordinary)
    if (not re.search(r'负值|负数|负基数|负金额|负提成|负奖金|negative',text,re.I)
            or not re.search(r'同一公式|按原公式|同样|照算|保留符号|same|sign',text,re.I)
            or re.search(r'归零|置零|绝对值|不计算|额外|例外|除外|另扣|另行扣|新增扣|改为|改按',text)
            or re.search(r'(?:扣款|扣减|扣除|暂扣|加发|补发|发放|分配).{0,12}\d+(?:%|‰|元|万|亿)',text)):
        return None
    if protected:
        # Expanding acceptance to a negated prohibited operation requires
        # every other sentence to be an actual same-formula sign statement.
        # A separate transfer, amount, or exception cannot hide behind the
        # prohibition; old simple signed rules retain their original route.
        destination=r'(?:暂扣|扣减|冻结|可分配(?:金额)?|人员汇总|个人汇总|项目汇总|金额汇总|奖金汇总)'
        body=r'(?:保留(?:原)?符号|保持负号|照算|计算(?:并保留符号)?|(?:进入|计入|参与)'+destination+r'(?:(?:、|和|及|与)'+destination+r')*)'
        positive=re.compile(subjects+r'(?:也|仍|均|继续)?(?:(?:按|依)(?:原有|原|同一|相同|同样)(?:计算)?(?:公式|算式|规则))?'+body)
        for span in ordinary:
            if m:=re.fullmatch(r'(?:财务(?:原)?答复|财务确认)[:：][“"](.+)[”"]',span):span=m[1]
            if not positive.fullmatch(span):return None
    return {'kind':'same_signed_formula','actual_quote':quote,'actual_preserve_sign_statements':ordinary,
        'actual_prohibitions_against_changing_sign':protected,'does_not_add_new_money_action':True,
        **({'actual_presentation_markers':markers} if markers else {})}


def proved_signed_companion_assignments(rules,additional):
    """Only a complete, separately verified same-formula sign policy is fixed.

    The strict prohibition path in signed_value_policy_proof checks EVERY
    other statement; older broad sign hints remain editable. The actual
    funding graph and downstream person computation must still be verified.
    """
    result={}
    for rid in additional:
        r=rules[rid]
        if r.get('formula') or not (p:=signed_value_policy_proof(r['quote'])) or not p['actual_prohibitions_against_changing_sign']:continue
        result[rid]={'assignment':{'quote':r['quote'],'effect':'signed_values',
             'reason':'原文每段均明确同一金额算式保留符号或禁止擅自改变负号；不新增独立扣减、条件或金额，资金及人员仍须按真实算式复算。'},
             'source':p}
    return result


def normalize_proved_signed_companions(decision,proved):
    if isinstance(decision,dict) and isinstance(decision.get('assignments'),dict):
        for rid,p in proved.items():decision['assignments'][rid]=deepcopy(p['assignment'])
    return decision


def complete_residual_companions(plan,rules,decision):
    """A separately reviewed source companion must not invent new funding.

    Retain every extra clause. A repeated literal formula uses the same
    actual risk metric (structural equality is rechecked after symbol
    binding). A true additional policy returns to the generic compiler.
    """
    if not plan.get('unclassified_rules'):return plan
    contract(decision,required=('assignments',),label='资金原文补充义务合同',owner='hold_policy')
    assignments=decision['assignments'];need=set(plan['unclassified_rules'])
    if not isinstance(assignments,dict) or set(assignments)!=need:
        raise ProgramError('须逐条核对真实未归类资金义务，不得跳过或增加原文',owner='hold_policy',kind='coverage',rules=sorted(need))
    result=deepcopy(plan);result.pop('unclassified_rules');duplicates=[];separate=False
    for rid,a in assignments.items():
        contract(a,required=('quote','effect','reason'),label='资金补充规则责任',owner='hold_policy')
        r=rules[rid];q=normalized(a['quote']);effect=a['effect']
        if not isinstance(a['quote'],str) or q!=normalized(r['quote']) or not isinstance(a['reason'],str) or not a['reason'].strip() or effect not in ('same_risk_formula','confirmed_same_graph','signed_values','separate'):
            raise ProgramError('补充资金义务必须使用完整真实原文及可核对的责任类别',owner='hold_policy',kind='coverage',rules=[rid])
        if effect=='same_risk_formula':
            if not r.get('formula'):raise ProgramError('没有真实字面算式，不能宣称与已有扣减公式重复',owner='hold_policy',kind='coverage',rules=[rid])
            duplicates.append(rid)
        elif effect=='confirmed_same_graph':
            if r.get('formula') or not re.search(r'仍按|沿用|以.{1,50}为准|继续按|按原|same|unchanged',q,re.I) or re.search(r'另扣|额外|新增加|例外|除外|改为|仅对|[0-9]+[%‰]',q):
                raise ProgramError('确认沿用原分类规则不能代替新的资金分支或参数；该条需独立处理',owner='hold_policy',kind='coverage',rules=[rid])
        elif effect=='signed_values':
            if r.get('formula') or not signed_value_policy_proof(r['quote']):
                raise ProgramError('负值规则不是已证明的同一有符号运算；保留其独立资金义务',owner='hold_policy',kind='coverage',rules=[rid])
        else:separate=True
    if separate:return None
    result['risk_duplicates']=duplicates
    result['companion_rules']=list(assignments)
    return result


def required_membership_binding(physical_condition):
    """A single physically proved, authoritative list is a fixed input.

    Do not resolve genuine disputes or alternate executable predicates by
    their names or their current aggregate amounts.
    """
    proof=(physical_condition or {}).get('membership',{})
    candidates=proof.get('metric_candidates',{})
    return next(iter(candidates)) if proof.get('authority_proved') and len(candidates)==1 else None


def normalize_required_membership_binding(binding,physical_condition):
    flag=required_membership_binding(physical_condition)
    if flag is not None:
        contract(binding,required=('gross_symbols','risk_symbols'),optional=('freeze_flag',),label='原文资金符号绑定',owner='hold_policy')
        binding['freeze_flag']=flag
    return flag


def literal_operand_names(formula):
    """Read actual operands, not the left-hand result or model-produced keys.

    A conservative lexical pass is checked by the existing literal parser.
    Unsupported/ambiguous names leave symbol selection to the ordinary
    independent compiler rather than fabricating a new formula.
    """
    text=normalized(formula)
    text=re.sub(r'(?<![+*/\-,(])\([^()]{0,30}(?:规则|说明|制度|表格|原文)[^()]{0,20}第\d+(?:行|页|条|列)\)$','',text)
    names=[];i=0
    while i<len(text):
        if fn:=re.match(r'(ROUND|MIN|MAX|ABS|IF)\(',text[i:],re.I):i+=len(fn[1]);continue
        if num:=re.match(r'(?:\d+(?:\.\d+)?|\.\d+)(?:%|万元|亿元|万|亿|元)?',text[i:]):i+=len(num[0]);continue
        if op:=next((x for x in ('>=','<=','==','!=','<>','+','-','*','/','>','<','=','(',')',',') if text.startswith(x,i)),None):i+=len(op);continue
        if name:=re.match(r'[A-Za-z_\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]{0,79}',text[i:]):
            token=name[0]
            if token not in names:names.append(token)
            i+=len(token);continue
        return None
    try:parse_literal_formula(formula,{n:{'ref':f'actual_operand:{j}'} for j,n in enumerate(names)})
    except ProgramError:return None
    return names


def _operand_metric_label(value):
    text=normalized(value)
    match=re.fullmatch(r'(.+?)\((?:实际|真实|原文|完整原文|已核验)[^()]*\)',text)
    return match[1] if match else text


def _coefficient_subject(value):
    m=re.fullmatch(r'(.{2,60}?)(?:系数|系數|係数|係數)',value)
    return m[1] if m else None


def _actual_rate_shape(expr,metrics,seen=frozenset()):
    """A coefficient lookup is not its ratio input or its amount output."""
    if not isinstance(expr,dict):return None
    if set(expr)=={'tier'} and isinstance(expr['tier'],dict):return 'rate' if expr['tier'].get('output')=='rate' else None
    if set(expr) in ({'num'},{'param'}):return 'scalar'
    if set(expr)=={'ref'} and expr['ref'] not in seen:
        m=metrics.get(expr['ref'],{})
        if m.get('type')=='number':return _actual_rate_shape(m.get('expr'),metrics,seen|{expr['ref']})
    if expr.get('op')=='if' and len(expr.get('args',[]))==3:
        outcomes=[_actual_rate_shape(x,metrics,seen) for x in expr['args'][1:]]
        if 'rate' in outcomes and all(x in ('rate','scalar') for x in outcomes):return 'rate'
    return None


def _operand_source_evidence(name,mid,metrics,rules,consumer_subject):
    m=metrics[mid]
    if m.get('type')!='number' or m.get('expr') is None:return None
    label=_operand_metric_label(m.get('label',''));term=normalized(name)
    relevant={rid:rules[rid]['quote'] for rid in m.get('rules',[]) if rid in rules and isinstance(rules[rid].get('quote'),str)}
    if not relevant:return None
    exact={rid:q for rid,q in relevant.items() if term in normalized(q)}
    if label==term and exact:
        return {'kind':'actual_exact_named_metric','metric':mid,'actual_label':m['label'],'actual_source_rules':exact,
            'metric_expression_digest':fingerprint(m['expr']),'binding_proved':True}
    # A source-declared subject's coefficient may have a longer descriptive
    # display name, e.g. a physical ratio's exact subject. This is weaker
    # than textual identity, so require the actual tier-rate graph and a
    # named physical definition that produced that coefficient. Never use
    # numerical equality, ID spelling, or simply a shared character.
    short=_coefficient_subject(term);subject=_coefficient_subject(label)
    if not short or not subject or short not in subject or len(subject)-len(short)>8 or _actual_rate_shape(m['expr'],metrics)!='rate':return None
    named={}
    for rid,q in relevant.items():
        raw=normalized(q);head=raw.split('|',1)[0] if '|' in raw else raw.split(':',1)[0] if ':' in raw else ''
        if not head or not re.search(r'系数|系數|係数|係數',raw):continue
        if head in (label,subject,subject+'比例',subject+'比率',subject+'率',subject+'金额',subject+'金額',subject+'达成率'):
            named[rid]=q
    if not named:return None
    # A shorter symbol must not erase an actual department, product, period
    # or customer segment qualifier. Only neutral measured-quantity words
    # (or an explicit separate topic in the consumer's own original amount
    # name) justify automatic abbreviation. Other real matches remain
    # candidates for independent binding, even when there is just one.
    before,_,after=subject.partition(short)
    neutral=r'(?:(?:达成|達成|完成|比率|比例|率|应收款|應收款|应付款|應付款|应收|應收|应付|應付|款项|款項|金额|金額))*'
    topics=set(re.split(r'[+、/,]',normalized(consumer_subject)))
    abbreviation=(subject.count(short)==1 and bool(re.fullmatch(neutral,after)) and
                  (bool(re.fullmatch(neutral,before)) or before in topics))
    return {'kind':'actual_named_subject_rate_lookup','metric':mid,'actual_label':m['label'],'actual_subject':subject,'literal_subject':short,
        'actual_source_rules':named,'actual_rate_expression':deepcopy(m['expr']),'metric_expression_digest':fingerprint(m['expr']),
        'consumer_original_subject':consumer_subject,'binding_proved':abbreviation}


def residual_operand_contract(plan,rules,available):
    """Describe the exact original gross and risk operand domains.

    Only unique, current-source-proven numeric producers are read-only.
    Ambiguous subjects stay model-editable and still undergo independent
    review. The new total can be a risk input, never its own gross input.
    """
    metrics=available['metrics'];gross=plan['ids']['gross'];labels=plan['labels']
    gross_label=normalized(labels['gross']);risk_label=normalized(labels['risk'])
    normal=normalized(rules[plan['normal']]['formula']);suffix='-'+risk_label
    gross_aliases={gross_label,gross_label.replace('总金额','总额')}
    linked_gross=normal[:-len(suffix)] if normal.endswith(suffix) and normal[:-len(suffix)] in gross_aliases else None
    result={}
    for slot,rid in [('gross_symbols',plan['gross']),('risk_symbols',plan['risk'])]:
        literal=rules[rid]['formula'];text=normalized(literal)
        # A label with arithmetic punctuation may itself be an explicitly
        # defined compound operand. Do not split such an ambiguous token.
        compound=any((label:=_operand_metric_label(m.get('label',''))) and re.search(r'[+*/-]',label) and label in text for m in metrics.values())
        names=None if compound else literal_operand_names(literal)
        if names is None:continue
        proofs={};fixed={};candidates={}
        risk_totals=[name for name in names if slot=='risk_symbols' and linked_gross and normalized(name) in gross_aliases]
        for name in names:
            if len(risk_totals)==1 and name==risk_totals[0]:
                options=[{'kind':'actual_gross_output_consumed_only_by_risk','metric':gross,'actual_total_definition':rules[plan['gross']]['quote'],
                    'actual_same_balance_definition':rules[plan['normal']]['quote'],'actual_risk_formula':rules[rid]['quote'],'binding_proved':True}]
            else:
                consumer=labels['gross'] if slot=='gross_symbols' else labels['risk']
                options=[p for mid in metrics if mid not in plan['ids'].values() and (p:=_operand_source_evidence(name,mid,metrics,rules,consumer))]
            candidates[name]=options
            if len(options)==1 and options[0]['binding_proved']:
                fixed[name]={'ref':options[0]['metric']};proofs[name]=options[0]
        result[slot]={'actual_rule':rid,'actual_quote':rules[rid]['quote'],'literal':literal,'required_names':names,
            'fixed':fixed,'fixed_proofs':proofs,'candidates':candidates,
            'allowed_new_funding_input':gross if slot=='risk_symbols' and len(risk_totals)==1 else None}
    return result


def normalize_residual_operand_binding(binding,proof):
    if not isinstance(binding,dict):return
    for slot,p in proof.items():
        current=binding.get(slot,{})
        if not isinstance(current,dict) and set(p['fixed'])!=set(p['required_names']):continue
        current=current if isinstance(current,dict) else {}
        matched={};unresolved=set(p['required_names'])-set(p['fixed'])
        for k,v in current.items():
            if not isinstance(k,str):continue
            key=normalized(k)
            if key in unresolved and key in matched and matched[key]!=v:
                raise ProgramError('同一实际金额符号返回了互相冲突的候选绑定，尚未证明唯一来源',owner='hold_policy',kind='binding',rules=[p['actual_rule']],details={'actual_operand':key})
            matched[key]=v
        # The original literal lexer proves the complete operand names. Its
        # result label, invented constants and other formula's keys cannot
        # stand in for an operand. Unproved actual bindings are not guessed.
        binding[slot]={name:deepcopy(p['fixed'][name] if name in p['fixed'] else matched[normalized(name)])
            for name in p['required_names'] if name in p['fixed'] or normalized(name) in matched}


def residual_operand_review_fields(proof):
    readonly=[]
    for slot,p in proof.items():
        if not p['fixed']:continue
        if set(p['fixed'])==set(p['required_names']):
            readonly.append({'path':[slot],'value':deepcopy(p['fixed']),'source':{'kind':'actual_proved_residual_operands','actual_operand_contract':p}})
        else:
            for name,ref in p['fixed'].items():
                readonly.append({'path':[slot,name],'value':deepcopy(ref),'source':{'kind':'actual_proved_residual_operand','actual_rule':p['actual_rule'],
                    'actual_operand':name,'actual_proof':p['fixed_proofs'][name]}})
    return readonly


def build_residual_funding(plan,rules,available,binding,*,physical_condition=None):
    owner='hold_policy';ids=plan['ids'];labels=plan['labels']
    if plan.get('unclassified_rules'):raise ProgramError('资金图存在尚未独立核验的真实补充义务',owner=owner,kind='coverage',rules=plan['unclassified_rules'])
    contract(binding,required=('gross_symbols','risk_symbols','freeze_flag'),label='原文资金符号绑定',owner=owner)
    known=available['metrics'];flag=binding['freeze_flag']
    member=(physical_condition or {}).get('membership',{});proved_member=bool(member.get('authority_proved') and isinstance(flag,str) and flag in member.get('metric_candidates',{}))
    if not isinstance(flag,str) or flag not in known or known[flag].get('type')!='bool' or not proved_member and plan['condition'] not in normalized(known[flag]['label']):
        raise ProgramError('冻结条件必须是已经实际核验的对应业务布尔指标',owner=owner,kind='binding',rules=plan['freeze_rules'])
    def ref(mid):return {'ref':mid}
    def operation(op,*args):return {'op':op,'args':list(args)}
    def parse(rid,symbols,permitted):
        if not isinstance(symbols,dict) or any(not isinstance(v,dict) or set(v)!={'ref'} or v['ref'] not in permitted for v in symbols.values()):
            raise ProgramError('原文金额符号必须绑定已经编译的真实数值指标；不能创建新参数或引用未完成的资金指标',owner=owner,kind='binding',rules=[rid])
        try:return parse_literal_formula(rules[rid]['formula'],symbols)
        except ProgramError as exc:raise ProgramError(f'原文金额符号不完整：{exc}',owner=owner,kind='coverage',rules=[rid]) from exc
    numeric={k for k,v in known.items() if v.get('type')=='number'}
    gs=deepcopy(binding['gross_symbols']);rs=deepcopy(binding['risk_symbols'])
    gross_expr=parse(plan['gross'],gs,numeric);risk_expr=parse(plan['risk'],rs,numeric|{ids['gross']})
    for rid in plan.get('risk_duplicates',[]):
        if parse(rid,rs,numeric|{ids['gross']})!=risk_expr:
            raise ProgramError('重复声明的资金算式实际不同，必须分别核算，不能按相似金额或名称处理',owner=owner,kind='coverage',rules=[rid,plan['risk']])
    gross_operands=[symbol for symbol,v in rs.items() if v==ref(ids['gross'])]
    if len(gross_operands)!=1:raise ProgramError('每项目无条件暂扣必须以原文总额为基数',owner=owner,kind='coverage',rules=[plan['risk']])
    # The independent original clauses must agree algebraically; do not
    # infer a different residual from a guessed total or expected amount.
    normal_literal=normalized(rules[plan['normal']]['formula']);risk_name=normalized(labels['risk']);suffix='-'+risk_name
    if not normal_literal.endswith(suffix):raise ProgramError('原文未能证明正常分配为总额减同一暂扣',owner=owner,kind='coverage')
    gross_name=normal_literal[:-len(suffix)];gross_aliases={normalized(labels['gross']),normalized(labels['gross']).replace('总金额','总额')}
    if gross_name not in gross_aliases:raise ProgramError('原文剩余金额的总额符号不一致',owner=owner,kind='coverage')
    ns={gross_name:ref(ids['gross']),risk_name:ref(ids['risk'])};remainder=parse(plan['normal'],ns,{ids['gross'],ids['risk']})
    if remainder!=operation('sub',ref(ids['gross']),ref(ids['risk'])):raise ProgramError('剩余金额并非原文的同一资金余额',owner=owner,kind='coverage')
    legacy=None;ls=None
    for name in dict.fromkeys([gross_operands[0],labels['gross'],gross_name]):
        candidate={k:v for k,v in rs.items() if k!=gross_operands[0]};candidate[name]=ref(ids['gross'])
        try:expr=parse(plan['legacy'],candidate,numeric|{ids['gross']})
        except ProgramError:continue
        if expr==risk_expr:legacy=expr;ls=candidate;break
    if legacy is None:raise ProgramError('原文全部回款时的冻结公式与每项目无条件暂扣公式不一致',owner=owner,kind='coverage',rules=[plan['legacy'],plan['risk']])
    net_parts=normalized(rules[plan['net']]['formula']).split('-')
    if len(net_parts)!=2 or net_parts[0] not in gross_aliases or not re.search(r'冻结|暂扣',net_parts[1]):raise ProgramError('原文可分配金额不是总额减冻结额',owner=owner,kind='coverage')
    ps={net_parts[0]:ref(ids['gross']),net_parts[1]:ref(ids['freeze'])};payable=parse(plan['net'],ps,{ids['gross'],ids['freeze']})
    if set(ids.values())&set(known):raise ProgramError('来源资金指标与上游指标ID冲突',owner=owner)
    def metric(label,expr,rids):return {'label':label,'expr':expr,'type':'number','rules':list(dict.fromkeys(rids)),'owner':owner}
    separation=[r['rule'] for r in plan.get('release_conditions',[]) if r['kind']=='separate_release_conditions']
    metrics={ids['gross']:metric(labels['gross'],gross_expr,[plan['gross']]),
             ids['risk']:metric(labels['risk'],risk_expr,[plan['risk'],*plan.get('risk_duplicates',[]),*separation]),
             ids['remainder']:metric('无条件暂扣后余额',remainder,[plan['normal']]),
             ids['debt']:metric(labels['debt'],operation('if',ref(flag),ref(ids['remainder']),0),[plan['debt'],*plan['freeze_rules'],*separation]),
             ids['freeze']:metric('全部冻结提成',operation('if',ref(flag),ref(ids['gross']),legacy),[plan['legacy'],*plan['freeze_rules']]),
             ids['payable']:metric(labels['net']+'（未舍入）',payable,[plan['net'],plan['debt']]),
             ids['alloc']:metric(labels['alloc'],operation('round',ref(ids['payable']),plan['digits']),plan['rounding_rules']),
             ids['round_delta']:metric('项目舍入对账差额',operation('sub',ref(ids['alloc']),ref(ids['payable'])),plan['rounding_rules'])}
    def formula(rid,mid,symbols,path=()):return rid,{'target':mid,'symbols':symbols,**({'path':list(path)} if path else {})}
    formulas=dict([formula(plan['gross'],ids['gross'],gs),formula(plan['risk'],ids['risk'],rs),formula(plan['normal'],ids['remainder'],ns),formula(plan['legacy'],ids['freeze'],ls,('args',2)),formula(plan['net'],ids['payable'],ps)])
    for rid in plan.get('risk_duplicates',[]):formulas[rid]={'target':ids['risk'],'symbols':deepcopy(rs)}
    if pair:=rules[plan['legacy']].get('paired_formula'):
        # Bind the *whole* complementary condition, not the second branch
        # only. The two names of the original gross may legitimately be the
        # same metric in mutually exclusive branches.
        token=pair['condition_token'];incomplete=[i for i,c in enumerate(pair['conditions']) if '未'+token in c or '不符合'+token in c]
        if len(incomplete)!=1:raise ProgramError('资金冻结条件的真实互补分支无法确定，需要完整重新审核',owner=owner,kind='coverage',rules=[plan['legacy']])
        gross_branch=pair['expressions'][incomplete[0]];all_symbols={**ls,gross_branch:ref(ids['gross'])}
        from bonus_agent.adaptive_rules import verify_paired_literal
        pair_binding={'target':ids['freeze'],'symbols':all_symbols}
        try:
            # The closed physical list can be authorised in a different
            # source clause from the two amount branches. Do not require
            # an upstream Boolean's labels or cited prose to repeat the
            # same condition token when actual complete-key membership has
            # already been independently proved from current sources.
            verify_paired_literal(pair,pair_binding,metrics[ids['freeze']]['expr'],{**known,**metrics},rules,{},rule_id=plan['legacy'],physical_condition=physical_condition)
        except ProgramError as exc:
            exc.owner=owner;exc.metric=ids['freeze'];exc.rules=list(dict.fromkeys([plan['legacy'],*exc.rules]));exc.details={**exc.details,
                'failure_code':exc.details.get('failure_code','paired_condition_source'),
                'actual_condition_metric':flag,'actual_condition_expression':known[flag]['expr'],
                'actual_condition_rules':{rid:rules[rid]['quote'] for rid in known[flag].get('rules',[]) if rid in rules},
                'actual_physical_condition':physical_condition}
            raise
        formulas[plan['legacy']]=pair_binding
    funding={'total':ids['gross'],'payable':ids['payable'],'alloc':ids['alloc'],'destinations':{ids['risk']:labels['risk'],ids['debt']:labels['debt']},'labels':{'total':labels['gross'],'alloc':labels['alloc']},'summary_digits':plan['digits'],'rules':plan['rules']}
    return {'metrics':metrics,'parameters':{},'schedules':{},'checks':[],'formula_bindings':formulas,'funding':funding}


def replay_residual_funding(plan,rules,available,fragment,*,physical_condition=None):
    ids=plan['ids']
    try:binding={'gross_symbols':fragment['formula_bindings'][plan['gross']]['symbols'],'risk_symbols':fragment['formula_bindings'][plan['risk']]['symbols'],'freeze_flag':fragment['metrics'][ids['debt']]['expr']['args'][0]['ref']}
    except (KeyError,TypeError,IndexError) as exc:raise ProgramError('保存的来源资金合同不完整',owner='hold_policy',kind='coverage') from exc
    expected=build_residual_funding(plan,rules,available,binding,physical_condition=physical_condition)
    if expected!=fragment:raise ProgramError('保存的资金图与原文条件、完整余额或项目舍入不一致',owner='hold_policy',kind='coverage')

