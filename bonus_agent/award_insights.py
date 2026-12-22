"""Read-only answers from a verified case snapshot. No external calls or edits."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal,localcontext
import re

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.recovery import fingerprint


def _number(value):
    return format(Decimal(str(value)),',.2f')


def _label(value):
    return str(value).strip().casefold()


def _report_rows(rows):
    return '\n'.join(f'{k}  {_number(v)} 元' for k,v in rows)


def _object(key,row,basis,parts,query):
    lines=[f'核算对象 {key}，本次金额 {_number(row["alloc"])} 元。']
    metrics=row.get('metrics',{})
    labels=basis.get('metric_fields',{})
    formulas=parts.get('formula',{}).get('metrics',{})
    matches=[k for k in metrics if _label(labels.get(k,k)) in _label(query)]
    selected=matches or list(metrics)
    for k in selected[:60]:
        lines.append(f'{labels.get(k,k)} = {metrics[k]}')
        if k in formulas:
            spec=formulas[k]
            lines.append('  '+spec['expr']+'  依据 '+', '.join(spec['sources']))
        locations=[]
        for trace in row.get('traces',{}).get(k,[]):
            event=basis.get('trace_pool',{}).get(trace.get('id'),trace)
            for item in (event.get('rows') or [])[:3]:
                if isinstance(item,str):locations.append(item)
        if locations:lines.append('  查表位置 '+'、'.join(dict.fromkeys(locations)))
    if not metrics:
        for name,value in row.items():
            if name!='key' and isinstance(value,(int,float,str)) and len(str(value))<100:
                lines.append(f'{name} = {value}')
    if row.get('sources'):lines.append('明细来源 '+'、'.join(map(str,row['sources'][:6])))
    return '\n'.join(lines)


def answer(state,query,settlement=None):
    """Do not pretend a nearest text match is a verified attribution."""
    basis=state['basis_view']
    projects=basis['projects']
    parts=(state.get('adaptive_basis_contract') or {}).get('parts') or {}
    words=_label(query)
    if not words:return '请输入问题，例如“总额是多少”或“哪些明细为零”。'
    if re.search('改成|改为|调整为|重算|撤销|批准|发放给|如果|假如',words):
        return '这里可以查当前版本和计算依据。要改动规则或试算新口径，请回到案卷的“财务反馈与版本修订”，说明原文、改动和适用范围。当前结果没有改变。'
    if any(term in words for term in ('已答','已确认的规则','已确认口径','答复')):
        decisions=[f'{q["text"]}\n本批答复为{q["answer"]}' for q in state.get('questions',[])
            if q.get('answer') and not q.get('withdrawn') and q.get('scope_fingerprint')==state.get('question_scope')]
        return '\n\n'.join(decisions) or '本版没有可核验的有效答复。'
    checks=basis.get('checks',{})
    if '剔除' in words or '排除' in words:
        rows=checks.get('excluded',[])
        where=parts.get('formula',{}).get('where')
        if 'excluded' not in checks or not isinstance(rows,list):return '本版本没有保存逐行排除清单。'
        return f'共排除 {len(rows)} 行。'+(f'保留条件为 {where}。' if where else '')+'\n'+'\n'.join(map(str,rows[:10]))
    if '按' in words and ('汇总' in words or '分组' in words):
        groups=defaultdict(Decimal)
        keys=[k for k,v in basis.get('metric_fields',{}).items() if _label(v) in words or '按'+_label(k)+'汇总' in words]
        if len(keys)!=1:
            return '请指定一个实际字段，例如“按客户等级汇总”。本版可选字段有 '+'、'.join(basis.get('metric_fields',{}).values())
        with localcontext() as ctx:
            ctx.prec=60
            for row in projects.values():
                groups[str(row['metrics'][keys[0]])]+=Decimal(str(row['alloc']))
        return f'按{basis["metric_fields"][keys[0]]}汇总本次金额，共 {len(groups)} 组。按金额降序，最多显示 30 组。金额以原值相加后展示到分。\n'+_report_rows(sorted(groups.items(),key=lambda p:-p[1])[:30])
    if words in ('合计','总额','核算范围','金额','多少','总额是多少','计算结果','总额是多少？') or ('总额' in words and '组成' in words):
        rows=_report_rows(basis['totals'].items())
        return f'核算期间 {state["period"]}，共 {len(projects)} 个核算对象。\n'+rows+'\n'+parts.get('goal',{}).get('reason','')
    if any(t in words for t in ('为零','是零','零金额','为0','负数','负值','负金额','最多','最高','最大','最低','最少')):
        rows=[(k,Decimal(str(r['alloc']))) for k,r in projects.items()]
        if '负' in words:rows=[p for p in rows if p[1]<0]
        elif '零' in words or '为0' in words:rows=[p for p in rows if p[1]==0]
        rows.sort(key=lambda p:p[1],reverse=not ('最低' in words or '最少' in words))
        return f'符合条件的核算对象有 {len(rows)} 个，最多展示前 10 个。复制对象编号可追问计算依据。\n'+_report_rows(rows[:10])
    people, pending = cs.split_recipients(settlement) if settlement is not None else ([], [])
    if words in ('人员', '人员汇总', '个人金额', '待分配', '待分配汇总', '待分配金额'):
        is_pending = words.startswith('待分配')
        selected = pending if is_pending else people
        if not selected:
            return '当前版本没有待分配记录。' if is_pending else '当前版本没有个人分配结果。'
        heading = f'待分配共 {len(pending)} 类，未分给个人。' if is_pending else f'实名人员共 {len(people)} 人。'
        if len(selected) > 50:
            heading += '这里只展示前 50 项，完整明细请查看报表。'
        return heading + '\n' + _report_rows((p['name'], p['amount']) for p in selected[:50])
    found=[r for r in people + pending if _label(r['name']) in words or _label(r.get('id') or r['name'])==words]
    if len(found)==1:
        person=found[0]
        rows=[r for r in settlement.get('rows',[]) if r.get('destination') == person['destination']
              and r.get('person_id',r.get('name'))==person.get('id',person['name'])]
        kind = '待分配类别' if person['destination']=='pending' else '实名人员'
        return f'{kind}「{person["name"]}」的汇总原值为 {person["raw"]}，归属金额 {_number(person["amount"])} 元。明细最多显示 10 条。\n'+'\n'.join(
            f'{r["project"]}  {r["role"]}  分配原值 {r["raw"]}' for r in rows[:10])
    if len(found)>1:return '匹配到多项金额去向，请用完整人员编号或待分配类别名称查询。'
    if '公式' in words or '计算规则' in words:
        spec=parts.get('formula',{}).get('metrics',{})
        if spec:return '\n'.join(f'{v["label"]} ({k}) = {v["expr"]}  依据 {", ".join(v["sources"])}' for k,v in spec.items())
    exact=[k for k in projects if _label(k)==words or len(k)>2 and _label(k) in words]
    if not exact:
        exact=[k for k,r in projects.items() if any(_label(v) and (_label(v)==words or len(str(v))>=3 and _label(v) in words)
               for v in r.get('key_values',{}).values())]
    if len(exact)==1:return _object(exact[0],projects[exact[0]],basis,parts,query)
    if exact:return f'匹配到 {len(exact)} 条，请用完整对象编号继续查询。\n'+'\n'.join(exact[:10])
    for k,value in basis['totals'].items():
        if k in words:return f'{k} 为 {_number(value)} 元。'
    return '没有找到唯一的核算对象。可以查总额、已答复口径、排除行、金额最高的明细或输入完整对象编号。例如 '+'、'.join(list(projects)[:3])


def inspect_case(out,version,query):
    case=cs.load_case(out)
    cs.require_active_snapshot(out, case)
    state=rv.state_of(case) or {}
    if (not version or state.get('basis_digest')!=version or state.get('status') not in ('OK','AWAITING_TOTAL_CONFIRMATION')
            or not state.get('basis_view') or fingerprint(state['basis_view'])!=version):
        raise cs.ConfirmError('本次计算未完成或版本已变化，请回到案卷查看最新进度。')
    final=state['status']=='OK'
    rv.validate_current(out,case,final=final)
    settlement=None
    if final:
        last = case['rounds'][-1]
        if last.get('status') != 'OK':
            raise cs.ConfirmError('本轮还没有正式的人员结算记录。')
        settlement = cs.read_checked_details(out, last.get('outputs'))['settlement']
    return answer(state,query,settlement)
