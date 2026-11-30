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

from bonus_agent.adaptive_rules import normalized,parse_literal_formula
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError,contract


def recognize_residual_funding(rules):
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
    rounding=one(lambda r:not r.get('formula') and re.search(r'每个项目[^。；]*四舍五入到([一二两三四五六七八0-9]+)位',r['quote']) and re.search(r'舍入[^。；]*差额[^。；]*单列',r['quote']))
    if not all((legacy,net,rounding)):return None
    number=re.search(r'四舍五入到([一二两三四五六七八0-9]+)位',rules[rounding]['quote'])[1]
    digits=int(number) if number.isdigit() else {'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8}.get(number,-1)
    if not 0<=digits<=8:return None
    rounding_rules=[rounding];freeze_rules=[];summary_rules=[];balance=[];releases=[];alloc_label=pipe_label(rules[net])
    classified={gross,risk,normal,debt,legacy,net,rounding}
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
    if classified!=set(rules) or not freeze_rules or not balance:return None
    ids={name:'source_funding:'+name+':'+fingerprint({'gross':rules[gross]['quote'],'risk':rules[risk]['quote'],'debt':rules[debt]['quote'],'role':name})[:12] for name in ('gross','risk','remainder','debt','freeze','payable','alloc','round_delta')}
    return {'gross':gross,'risk':risk,'normal':normal,'debt':debt,'legacy':legacy,'net':net,'rounding_rules':rounding_rules,'freeze_rules':freeze_rules,'summary_rules':summary_rules+balance,'release_conditions':releases,'digits':digits,'condition':condition,'ids':ids,'labels':{'gross':gross_label,'risk':risk_label,'debt':debt_label,'normal':normal_label,'net':pipe_label(rules[net]),'alloc':alloc_label},'rules':list(rules)}


def build_residual_funding(plan,rules,available,binding):
    owner='hold_policy';ids=plan['ids'];labels=plan['labels']
    contract(binding,required=('gross_symbols','risk_symbols','freeze_flag'),label='原文资金符号绑定',owner=owner)
    known=available['metrics'];flag=binding['freeze_flag']
    if not isinstance(flag,str) or flag not in known or known[flag].get('type')!='bool' or plan['condition'] not in normalized(known[flag]['label']):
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
             ids['risk']:metric(labels['risk'],risk_expr,[plan['risk'],*separation]),
             ids['remainder']:metric('无条件暂扣后余额',remainder,[plan['normal']]),
             ids['debt']:metric(labels['debt'],operation('if',ref(flag),ref(ids['remainder']),0),[plan['debt'],*plan['freeze_rules'],*separation]),
             ids['freeze']:metric('全部冻结提成',operation('if',ref(flag),ref(ids['gross']),legacy),[plan['legacy'],*plan['freeze_rules']]),
             ids['payable']:metric(labels['net']+'（未舍入）',payable,[plan['net'],plan['debt']]),
             ids['alloc']:metric(labels['alloc'],operation('round',ref(ids['payable']),plan['digits']),plan['rounding_rules']),
             ids['round_delta']:metric('项目舍入对账差额',operation('sub',ref(ids['alloc']),ref(ids['payable'])),plan['rounding_rules'])}
    def formula(rid,mid,symbols,path=()):return rid,{'target':mid,'symbols':symbols,**({'path':list(path)} if path else {})}
    formulas=dict([formula(plan['gross'],ids['gross'],gs),formula(plan['risk'],ids['risk'],rs),formula(plan['normal'],ids['remainder'],ns),formula(plan['legacy'],ids['freeze'],ls,('args',2)),formula(plan['net'],ids['payable'],ps)])
    funding={'total':ids['gross'],'payable':ids['payable'],'alloc':ids['alloc'],'destinations':{ids['risk']:labels['risk'],ids['debt']:labels['debt']},'labels':{'total':labels['gross'],'alloc':labels['alloc']},'summary_digits':plan['digits'],'rules':plan['rules']}
    return {'metrics':metrics,'parameters':{},'schedules':{},'checks':[],'formula_bindings':formulas,'funding':funding}


def replay_residual_funding(plan,rules,available,fragment):
    ids=plan['ids']
    try:binding={'gross_symbols':fragment['formula_bindings'][plan['gross']]['symbols'],'risk_symbols':fragment['formula_bindings'][plan['risk']]['symbols'],'freeze_flag':fragment['metrics'][ids['debt']]['expr']['args'][0]['ref']}
    except (KeyError,TypeError,IndexError) as exc:raise ProgramError('保存的来源资金合同不完整',owner='hold_policy',kind='coverage') from exc
    expected=build_residual_funding(plan,rules,available,binding)
    if expected!=fragment:raise ProgramError('保存的资金图与原文条件、完整余额或项目舍入不一致',owner='hold_policy',kind='coverage')

