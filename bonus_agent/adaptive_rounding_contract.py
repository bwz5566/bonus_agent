"""Shared, source-proved rounding constraints over two calculation grains.

A source rule can constrain both project arithmetic and later employee
arithmetic without requiring a duplicate quote or assigning the whole rule
to a physical-table stage. Only an explicit exclusive list is recognised;
other rounding prose stays on the ordinary independent compilation path.
"""
from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
import re

from bonus_agent.adaptive_rules import normalized, _formula_lhs
from bonus_core.engine.adaptive import ProgramError, _round


_PRIMARY = r'(?:订单|项目|合同|交易|主对象)'
_PERSON = r'(?:人员|个人|员工)'
_NAME = r'[\u3400-\u9fffA-Za-z_][\u3400-\u9fffA-Za-z_0-9]{0,24}'
_METHOD = re.compile(r'ROUND(?:函数)?(?:使用|采用)十进制四舍五入[,，]恰好半(?:分|单位)时向上进位'
                     r'(?:[,，](?:例如|如)(?P<value>[+-]?\d+(?:\.\d+)?)元(?:为|得)(?P<result>[+-]?\d+(?:\.\d+)?)元)?', re.I)
_SCOPE = re.compile(r'(?:仅|只)在(?P<a>'+_NAME+r')(?:和|与|及|、)(?P<b>'+_NAME+
                    r')(?:两|2)处(?:四舍五入|舍入)[,，]其余步骤(?:保留原值|不舍入|保持原值)')
_DISPLAY = re.compile(r'最终金额(?:显示|展示)(?P<digits>[0-8零一二两三四五六七八])位小数')
_EXCLUSION = re.compile(r'(?:不计算|不计提)(?P<tax>税(?:费)?)、(?P<deferred>暂缓款)(?:或|及|和)其他扣款')
_DIGITS = dict(zip('零一二三四五六七八',range(9))) | {'两':2}


def _text(q):return normalized(q).strip('。；;.')


def parse_shared_rounding(quote):
    pieces=re.split(r'[。；;]',_text(quote))
    if len(pieces)!=2:return None
    method=_METHOD.fullmatch(pieces[0]);scope=_SCOPE.fullmatch(pieces[1])
    if not method or not scope:return None
    targets=[scope['a'],scope['b']]
    primary=[x for x in targets if re.fullmatch(_PRIMARY+_NAME,x)]
    person=[x for x in targets if re.fullmatch(_PERSON+_NAME,x)]
    if len(primary)!=1 or len(person)!=1:return None
    result={'method':'decimal_half_up','primary_target':primary[0],'person_target':person[0],'exclusive':True}
    if method['value'] is not None:result['example']={'value':method['value'],'result':method['result']}
    return result


def shared_rounding_spans(raw):
    """Only exact actual sentences, retaining all nonrecognised residuals."""
    pieces=list(re.finditer(r'[^。；;\n]+(?:[。；;]|$|\n)',raw));effects=[]
    for i in range(len(pieces)-1):
        a,b=pieces[i].start(),pieces[i+1].end()
        if not (detail:=parse_shared_rounding(raw[a:b])):continue
        effects.append((a,b,'shared_rounding_contract',detail))
        for piece in pieces[i+2:]:
            q=_text(piece.group())
            if m:=_DISPLAY.fullmatch(q):
                effects.append((piece.start(),piece.end(),'shared_rounding_display',{'digits':_DIGITS.get(m['digits'],int(m['digits']) if m['digits'].isdigit() else None)}))
            elif m:=_EXCLUSION.fullmatch(q):
                effects.append((piece.start(),piece.end(),'shared_rounding_exclusion',{'excluded':[m['tax'],m['deferred']]}))
            else:break
        break
    return effects


def _round_nodes(expr,path=()):
    if isinstance(expr,dict):
        if expr.get('op')=='round':yield list(path),expr
        for k,v in expr.items():yield from _round_nodes(v,(*path,k))
    elif isinstance(expr,list):
        for i,v in enumerate(expr):yield from _round_nodes(v,(*path,i))


def _live_metrics(program,roots):
    found=set();todo=list(roots)
    while todo:
        mid=todo.pop()
        if mid not in found:found.add(mid);todo.extend(program.deps[mid])
    return found


def _named_target(name,person):
    name=_text(name)
    return re.sub(r'^'+_PERSON,'',name,count=1) if person else name


def _digits(program,expr):
    value=program.resolve_metric_alias(expr)
    if isinstance(value,dict) and set(value)=={'num'}:value=value['num']
    elif isinstance(value,dict) and set(value)=={'param'}:value=program.inputs.parameters.get(value['param'])
    try:
        n=Decimal(str(value));return int(n) if n==int(n) and 0<=n<=8 else None
    except (ValueError,TypeError,ArithmeticError):return None


def validate_shared_rounding(program,rules,bindings,*,person=False,attribution=None):
    """Return actual executed-expression receipts, not model rule citations."""
    shared={rid:r for rid,r in rules.items() if r.get('source_effect')=='shared_rounding_contract'}
    if not shared:return {}
    owner='roster' if person else 'hold_policy';stage='person' if person else 'primary';result={}
    def fail(rid,message,*,metric=None,formula=None,details=None):
        actual_owner='roster' if person else program.metrics.get(metric,{}).get('owner',rules.get(formula,{}).get('phase',owner))
        raise ProgramError(message,owner=actual_owner,kind='coverage',metric=metric,rules=list(dict.fromkeys([x for x in (formula,rid) if x])),
            details={'failure_code':'shared_rounding_source','grain':stage,'actual_source':rules[rid]['quote'],**(details or {})})
    f=program.funding;financial=_live_metrics(program,[f[k] for k in ('total','payable','alloc')]+list(f['destinations']))
    actual_rounds=[(mid,path,expr) for mid,m in program.metrics.items() for path,expr in _round_nodes(m['expr'])]
    for rid,r in shared.items():
        spec=parse_shared_rounding(r['quote']);assert spec is not None
        expected=spec['person_target' if person else 'primary_target'];name=_named_target(expected,person)
        formulas=[(fid,c,b) for fid,b in bindings.items() if (c:=rules.get(fid)) and c.get('formula')
                  and (c['phase']=='roster')==person and _named_target(_formula_lhs(c['quote'],c['formula']),person)==name]
        if len(formulas)!=1:
            fail(rid,'原文只允许在指定金额舍入，但当前未找到唯一对应的实际原文公式；须绑定该具名金额而不是用说明或汇总精度替代',details={'required_target':expected,'formula_candidates':[x[0] for x in formulas]})
        fid,clause,binding=formulas[0];target=binding.get('target','');mid=target.removeprefix('person:') if person else target
        m=program.metrics.get(mid,{})
        expr=m.get('expr');actual=program.resolve_metric_alias(expr)
        if not isinstance(actual,dict) or actual.get('op')!='round' or mid not in financial:
            fail(rid,'指定舍入金额必须是进入实际资金计算的完整ROUND指标',metric=mid,formula=fid,details={'required_target':expected,'actual_expression':expr})
        # Follow pure aliases, then insist on exactly one actual rounding
        # node. Rounding inside an intermediate or inside ROUND is not allowed.
        root=mid
        while isinstance(program.metrics[root]['expr'],dict) and set(program.metrics[root]['expr'])=={'ref'}:root=program.metrics[root]['expr']['ref']
        extras=[(k,p) for k,p,_ in actual_rounds if (k,p)!=(root,[])]
        if extras:
            k,path=extras[0];fail(rid,'原文明确只在指定金额舍入；实际中间步骤又执行了ROUND，必须保留原值',metric=k,formula=fid,details={'allowed_metric':root,'unexpected_metric':k,'unexpected_path':path})
        digits=_digits(program,actual['args'][1]);literal=re.search(r'[,，]([0-8])\)$',normalized(clause['formula']))
        if digits is None or not literal or digits!=int(literal[1]):
            fail(rid,'指定舍入金额实际位数与其原文ROUND公式不一致',metric=root,formula=fid,details={'actual_digits':digits,'actual_formula':clause['formula']})
        if example:=spec.get('example'):
            value=Decimal(example['value']);expected_value=Decimal(example['result']);example_digits=max(0,-expected_value.as_tuple().exponent)
            if not 0<=example_digits<=8 or _round(value,example_digits,False)!=expected_value or _round(Fraction(value),example_digits,True)!=Fraction(expected_value):
                fail(rid,'原文舍入方法与其示例不能同时成立；不能为了通过审核改写例子的金额',metric=root,formula=fid,details={'example':example})
        if person and (attribution or {}).get('when')!='none':
            fail(rid,'原文仅允许订单/项目金额和人员特定金额舍入；中间人员归属不得再次舍入',formula=fid,details={'actual_attribution_rounding':attribution})
        result[rid]={'kind':'shared_rounding_scope','grain':stage,'formula_rule':fid,'metric':root,'path':['metrics',root,'expr'],
            'component_phase':'roster' if person else program.metrics[root].get('owner',clause['phase']),
            'source_target':expected,'actual_expression':actual,'digits':digits,'extra_rounding_nodes':0,'method':spec['method'],'example':spec.get('example')}
    for rid,r in rules.items():
        if r.get('source_effect')=='shared_rounding_display':
            m=_DISPLAY.fullmatch(_text(r['quote']));assert m
            digits=_DIGITS.get(m['digits'],int(m['digits']) if m['digits'].isdigit() else None)
            if f['summary_digits']!=digits:fail(rid,'最终金额显示位数不符合原文；显示精度不是额外中间舍入',details={'expected_digits':digits,'actual_digits':f['summary_digits']})
            result[rid]={'kind':'shared_rounding_display','grain':stage,'path':['funding','summary_digits'],'digits':digits}
        elif r.get('source_effect')=='shared_rounding_exclusion':
            m=_EXCLUSION.fullmatch(_text(r['quote']));assert m
            forbidden=[m['tax'],m['deferred']]
            for mid,label in f['destinations'].items():
                metric=program.metrics[mid]
                labels=normalized(str(label)),normalized(str(metric['label']))
                if any(m['deferred'] in name or name.endswith(m['tax']) or re.search(r'税费|税额|税金|税款|扣税|代扣税',name) for name in labels):
                    fail(rid,'原文明确不计算该项扣款，实际资金去向却包含该项',metric=mid,details={'actual_destination':label,'excluded':forbidden})
            # Keep the whole actual no-other-deduction clause in independent
            # review, with the actual funded destinations, never invent a zero
            # destination just to cite it. Funding/conservation and literal
            # formula verification independently validate allowed offsets.
            result[rid]={'kind':'shared_rounding_exclusion','grain':stage,'path':['funding','destinations'],'excluded':forbidden,
                'named_prohibitions_checked':True,'remaining_deductions_require_independent_source_review':True,
                'actual_destinations':{mid:{'label':label,'expr':program.metrics[mid]['expr'],
                    'source_rules':{fid:rules[fid]['quote'] for fid in program.metrics[mid]['rules'] if fid in rules}} for mid,label in f['destinations'].items()}}
    return result


def shared_rounding_coverage(rules,proof,phase):
    return {rid:{'clause':rules[rid],'components':[{'phase':w.get('component_phase',phase),'path':w['path']}], 'execution_evidence':w} for rid,w in proof.items()}


def validate_shared_attribution(basis,roster_plan,person_program_required):
    proof=basis.get('shared_rounding_proof')
    if not proof:return
    extra=[(path,expr) for path,expr in _round_nodes(roster_plan['roles'])]
    if not person_program_required or roster_plan['rounding']['when']!='none' or extra:
        raise ProgramError('实际原文要求独立人员层金额舍入，并明确排除其他中间舍入；归属阶段必须保留原值，后续再按人员原文计算',owner='roster',kind='coverage',rules=list(proof),
            details={'failure_code':'shared_rounding_source','actual_rounding':roster_plan['rounding'],'actual_person_program_required':person_program_required,'extra_role_rounding_paths':[path for path,_ in extra]})
