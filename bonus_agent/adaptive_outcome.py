"""Read-only reasons for direct-primary money outcomes.

Explanations are actual evaluated branches, bounds and rounding choices of
the frozen financial DAG. They do not calculate or adjust the approved pay.
"""
from collections import defaultdict
from decimal import Decimal as D,localcontext
import re

from bonus_agent.recovery import fingerprint
from bonus_agent.adaptive_record_detail import _operand,_expression_children,_display
from bonus_core.engine.adaptive import ProgramError,_same,_number


SCHEMA='verified-primary-outcome-v1'


def requested_outcome_fields(rules):
    fields=defaultdict(list)
    pattern=r'(?:零(?:金额|奖金|应发|计奖)(?:(?:或|和|及)(?:封顶|上限))?原因|封顶原因|达到上限原因)'
    for rid,r in rules.items():
        if r.get('phase')!='export':continue
        for m in re.finditer(pattern,r['quote']):
            if rid not in fields[m[0]]:fields[m[0]].append(rid)
    return [{'label':label,'rules':rs} for label,rs in fields.items()]


def _error(message,**details):return ProgramError(message,owner='export',kind='coverage',details={'failure_code':'outcome_explanation',**details})


def build_outcome_explanations(program,basis,fields):
    if not fields:return None
    if not basis.get('primary_grain_proof') or program is None or set(program._contexts)!=set(basis['projects']):
        raise _error('实际最终应发说明必须绑定当前独立员工主对象和已执行资金公式，不能以其他对象金额代替')
    target=program.funding['alloc'];rows={}
    with localcontext() as arithmetic:
        arithmetic.prec=40
        for obj,(dc,fc) in program._contexts.items():
            final=dc.metrics[target];exact=fc.metrics[target]
            if not _same(final,exact) or not _same(final,basis['projects'][obj]['alloc']):raise _error('员工结果说明所用金额不是当前已确认实际金额',object=obj)
            seen=set();decisions=[]
            def checked(expr):
                a=program.eval(expr,dc);b=program.eval(expr,fc,exact=True)
                if not _same(a,b):raise _error('结果说明中的实际分支或约束在独立路径之间不同',object=obj,expression=expr)
                return a
            def add(mid,kind,expr,actual,result,reason):
                m=program.metrics[mid];decisions.append({'metric':mid,'label':m['label'],'kind':kind,'expression':expr,'actual':actual,'result':result,'reason':reason,'rules':m.get('rules',[])})
            def walk_metric(mid):
                if mid in seen:return
                seen.add(mid);walk(mid,program.metrics[mid]['expr'])
            def walk(mid,e):
                if not isinstance(e,dict):return
                if set(e)=={'ref'}:walk_metric(e['ref']);return
                if set(e)=={'query'}:return  # the executed aggregate is in the frozen metric, not a branch at row grain
                op=e.get('op');a=e.get('args',[]);label=program.metrics[mid]['label']
                if op=='if':
                    condition=checked(a[0]);branch=1 if condition else 2;v=checked(a[branch])
                    add(mid,'if',e,{'condition':condition,'selected_branch':branch},v,
                        f'{label}：实际条件 {_operand(program,a[0],dc,{})}，选择结果 {_display(v)}')
                    walk(mid,a[0]);walk(mid,a[branch]);return
                if op in ('and','or','coalesce'):
                    for x in a:
                        v=checked(x);walk(mid,x)
                        if (op=='and' and not v) or (op=='or' and v) or (op=='coalesce' and v is not None):break
                    return
                if op in ('min','max'):
                    values=[checked(x) for x in a];v=checked(e)
                    if any(not _same(x,v) for x in values):
                        rule='取较小值约束' if op=='min' else '取较大值约束'
                        if op=='min':
                            bounds=[i for i,x in enumerate(a) if isinstance(x,dict) and set(x)=={'ref'} and re.search(r'上限|封顶|限额|上界',program.metrics[x['ref']]['label'])]
                            if len(bounds)==1:
                                cap=values[bounds[0]]
                                rule='实际触发上限（原候选超过此值）' if _same(v,cap) and any(x>cap for i,x in enumerate(values) if i!=bounds[0]) else '未触发该上限' if v<cap else rule
                        add(mid,op,e,values,v,f'{label}：{rule}，'+ '、'.join(_operand(program,x,dc,{}) for x in a)+f'，实际取 {_display(v)}')
                elif op=='round':
                    before=checked(a[0]);v=checked(e)
                    if before!=v:add(mid,'round',e,{'before':before,'digits':checked(a[1])},v,f'{label}：按实际舍入规则将 {_display(before)} 变为 {_display(v)}')
                for _,child in _expression_children(e):walk(mid,child)
            walk_metric(target)
            payable=dc.metrics[program.funding['payable']]
            important=[d for d in decisions if (final==0 and _number(d['result']) and d['result']==0 and d['kind'] in ('if','max','round','min'))
                       or d['kind']=='min' and (_same(d['result'],final) or _same(d['result'],payable))]
            base=f'本对象实际最终应发 {_display(final)} 元。'
            if important:reason=base+'；'.join(d['reason'] for d in important[:6])
            else:
                f=program.funding;reason=base+f'实际总额 {_display(dc.metrics[f["total"]])}，扣除真实资金去向后未舍入金额 {_display(dc.metrics[f["payable"]])}；未另行推定缺资格或封顶。'
            rows[obj]={'amount':final,'reason':reason,'decisions':decisions}
    payload={'schema':SCHEMA,'fields':fields,'basis_digest':fingerprint(basis),'rows':rows}
    return {**payload,'digest':fingerprint(payload)}


def verify_outcome_explanations(details,basis,columns):
    if not isinstance(details,dict) or details.get('schema')!=SCHEMA or details.get('basis_digest')!=fingerprint(basis) or details.get('digest')!=fingerprint({k:v for k,v in details.items() if k!='digest'}):
        raise _error('实际员工结果说明缺少与当前冻结金额一致的分支核验回执')
    if set(details['rows'])!=set(basis['projects']) or any(not _same(r['amount'],basis['projects'][key]['alloc']) or not r['reason'] for key,r in details['rows'].items()):
        raise _error('实际员工结果说明未完整覆盖当前员工与已核算金额')
    for field in details['fields']:
        if not any(isinstance(c,dict) and c.get('label')==field['label'] and c.get('source')=={'explanation':'primary_outcome'} and isinstance(c.get('rules'),list) and all(isinstance(r,str) for r in c['rules']) and set(field['rules'])<=set(c['rules']) for c in columns):
            raise _error('实际原文要求的零金额或约束原因列未绑定真实结果说明',field=field)
    return details
