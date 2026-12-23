"""Evidence and instructions for the common Web / MCP ledger author."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, localcontext

from bonus_agent.commission_sources import ChainError
from bonus_core.engine.commission import rounded


VERSION = "agent-expressions-v1"

_TASKS = {
    "project_policy": "核对实际销售筛选、币种、例外路线和月龄，再绑定阶梯表。累进阶梯在相邻端点连续，整笔阶梯仍需明确端点。",
    "coefficient_policy": "按本期口径确认每张表的分子、分母、默认条件与系数位置。缺值与数值零分开处理。",
    "hold_policy": "写出项目金额的完整计算过程。按本期规则区分两类暂扣、欠款和可分配余额，舍入交给项目结算。",
    "roster": "根据本期制度表和实际名单，写出单个角色单份额的原值。区分待分配金额和实名金额，舍入交给人员汇总。",
}
_EXPRESSIONS = {
    "hold_policy": {
        "total": "提成总额。变量 tier 阶梯金额、region_factor 区域系数、customer_factor 客户系数、gross_factor 毛利系数",
        "hold": "库存和逾期暂扣。变量 total、stock_factor 库存系数、overdue_factor 逾期系数",
        "debt": "欠款暂扣。变量 total、hold、frozen 是否冻结",
        "payable": "本期正常可分配未舍入值。变量 total、hold、debt、frozen",
    },
    "roster": {"raw": "单份额未舍入金额。变量 alloc 项目已到分可分配金额、role_rate 制度比例、share 名单份额。比例均已转为比值"},
}


def author_packet(owner, data, prompt):
    data = dict(data, authoring=VERSION, objective=_TASKS[owner])
    if owner in _EXPRESSIONS:
        data["python_fields"] = _EXPRESSIONS[owner]
        prompt += (
            "上述 JSON 还必须增加同级字段 python，对象内逐个填写 python_fields 所列的全部键。"
            "值是对应的 Python 算式字符串，只写等号右侧。每个算式只用该键声明的变量、括号、0、1、+、-、*。"
            "有 frozen 变量时可以用 x if frozen else y 形式的条件表达式。不使用函数、取整、赋值、注释或具体金额。"
        )
    if owner == "hold_policy":
        prompt += "核对场景是否细分欠款与库存逾期暂扣。冻结总金额与其中一项暂扣的含义要分开。"
    if owner == "roster":
        prompt += "角色表实际表头数决定列数。区分表头中的脚注标记和分区标签。仅按提供的制度表和名单作判断。"
    prompt += ("本次只处理 objective 内的事项。其他步骤的要求由各自节点负责。"
               "遇校验反例先对照原件修正，返回修改后的完整节点。若现有算子不能表达原文，附具体出处。")
    return data, prompt


def verify_ledger(basis, settlement=None):
    """Reconcile the engine's per-line rational checks with what is being published."""
    projects, checks = basis['projects'], basis['checks']
    def require(ok, message, owner='hold_policy'):
        if not ok:
            raise ChainError('全量金额核对失败。'+message, owner=owner)
    require(bool(projects) and checks['project_cross_checks']==checks['projects']==len(projects)
            and set(basis['objects'])==set(projects), '独立复算数量或项目编号与明细不符。')
    with localcontext() as ctx:
        ctx.prec=42
        zero=Decimal(0)
        months=defaultdict(lambda:defaultdict(Decimal))
        labels={'total':'合计','hold':'呆滞+逾期系数暂扣奖金','debt':'客户欠款暂扣奖金','alloc':'正常核算分配提成奖'}
        for key,p in projects.items():
            require(p['key']==key and basis['objects'][key]==dict(raw=p['payable'],amount=p['alloc'])
                    and rounded(p['payable'],2)==p['alloc']
                    and abs(p['total']-p['hold']-p['debt']-p['payable'])<=Decimal('1e-12'),
                    f'{key} 的提成、暂扣、欠款、可分配金额或报表对象不一致。')
            for field in labels:
                months[p['month']][field]+=p[field]
        require(set(months)==set(basis['monthly_totals']), '纳入月份与报表月份不一致。')
        for field,label in labels.items():
            for month, amounts in months.items():
                require(rounded(amounts[field],2)==basis['monthly_totals'][month][label],
                        f'{month} 的{label}与项目明细不符。')
            value=sum((row[field] for row in months.values()),zero)
            require(value==basis['sums'][field] and rounded(value,2)==basis['totals'][label],
                    f'{label}与全期未舍入明细合计不符。')
        require(basis['pool']==basis['sums']['alloc'], '项目可分配合计与奖金池不符。')
        result=dict(projects=len(projects),months=list(months),tier_boundaries=checks['tier_boundary_checks'])
        if settlement is None:
            return result
        rows=settlement['rows']
        require(len(rows)==settlement['checks']['role_rows'], '角色复算数量与明细不符。','roster')
        raw, by_project = defaultdict(Decimal), defaultdict(Decimal)
        for row in rows:
            raw[row['destination'],row['name']]+=row['raw']
            by_project[row['project']]+=row['raw']
        require(set(by_project)==set(projects) and all(abs(by_project[k]-p['alloc'])<=Decimal('1e-12')
                    for k,p in projects.items()),'项目金额与该项目所有角色原值之和不符。','roster')
        totals=defaultdict(Decimal)
        for person in settlement['people']:
            k=person['destination'],person['name']
            require(k in raw and k[0] in ('person','pending') and person['raw']==raw[k]
                    and person['amount']==rounded(raw[k],2),f'{k[1]} 的份额、归属或汇总舍入不符。','roster')
            totals[k[0]]+=person['amount']
            del raw[k]
        require(not raw and totals['person']==settlement['allocated'] and totals['pending']==settlement['pending']
                and totals['person']+totals['pending']+settlement['residual']==basis['pool'],
                '人员、待分配和尾差没有对平。','roster')
        return dict(result, role_rows=len(rows), people=settlement['checks']['people'])


_REVIEW = (
    '依据本段原件独立核对当前选择及例外，其他事项由独立段负责。'
    '当前 evidence 可能仅为该段的一部分。不得因未展示其他段的数据推断材料缺失。'
    '引擎已经逐笔独立复算，勿重算整表、加总样本或复述全量数据。'
    '通过时只给 {"status":"PASS","reason":"所核对的原件位置、条件和结论"}。'
    '有具体反例返回 REVISE、owner、reason 和 repair_advice，说明受影响字段和依据。'
    '只有现有原文与已答复仍不能决定业务含义时才返回 questions。'
)


def audit_sections(data, packets, verified, *, people):
    """Put decisions alongside their own source blocks, not an entire case history."""
    sections={}
    base={k:data[k] for k in ('period','business_scope','confirmed_source_choices') if k in data}
    def section(key, owner, objective, context, units):
        sections[key]=(owner,objective+_REVIEW,dict(base,**context),units)
    def sources(owner):
        return {'原文/'+sid:v for sid,v in packets[owner].get('sources',{}).items()}
    def examples(fields):
        return {'实例/'+str(i):{k:v for k,v in p.items() if k in fields or k=='key'}
                for i,p in enumerate(data['project_examples'])}
    def selected(owner):
        refs=data['policy_evidence'][owner]
        return dict(selected=data['selections'][owner],policy_evidence=refs,
                    sources={v['id']:data['selected_sources'][v['id']] for v in refs.values()})
    def parameters(factors):
        return {'已解析参数/'+str(i):p for i,p in enumerate(data['table_parameters'])
                if bool(p.get('indicator'))==factors}
    if people:
        packet=packets['roster']
        shared=dict(selected=data['selections'],evidence=data['evidence'],rules=data['rules'],
                    confirmed_answers=data.get('confirmed_roster_answers',{}))
        section('role_rules','roster','只核对制度角色表、名单各列用途和个人比例。要结合实际答复核对同名及兼任归属。as_listed 表示按名单分角色列示，同人汇总，不跨人转移。若答复与此冲突须拒绝。身份列不表示额外份额。',
                dict(shared,tables=packet['tables'],roster=packet['roster'],variants=packet['allowed_variants']),
                {**sources('roster'),'制度比例取数':data['role_rate_evidence']})
        section('attribution','roster','只核对名单份额进入实际角色的算式、人员汇总时点和待分配去向。每个项目样例包含该项目全部角色。不得用样本推断全期总额。',
                dict(shared,expression_definitions=_EXPRESSIONS['roster'],pool=data['pool'],
                     rounding=data['rounding'],verified=verified),
                {'完整项目/'+str(i):row for i,row in enumerate(data['complete_project_samples'])})
        return sections
    project,coefficient,hold='project_policy','coefficient_policy','hold_policy'
    packet=packets[project]
    notes={**packet.get('scope_notes',{}),**data['source_notes']}
    section('bindings',project,'只核对期间、原始列绑定、剔除和跨表关联。实际取数错误可退回 scope_mapping 或 reference_mapping。',
            dict(physical_bindings=data['physical_bindings'],sales_scope=packet['sales_scope'],
                 filters=packet['written_filters'],checks=data['checks']),
            {**{'工作表/'+k:v for k,v in packet['source_headers'].items()},
             **{'依据/'+k:v for k,v in notes.items()}})
    section('tier',project,'只核对销售基数、阶梯适用、新老和例外路线。区分销售原始区域和按例外选择的路线，达成率分组独立判断。',
            dict(selected(project),tables=packet['tables'],routing_contract=data['routing_contract']),
            {**sources(project),**parameters(False),**examples(('region','route','customer','route_proof','age','old','base','tier','sales'))})
    section('factors',coefficient,'只核对达成、毛利、库存和逾期的取值规则及表格列。核对默认值和零分母的区别、历史月份和计量单位。',
            dict(selected(coefficient),tables=packets[coefficient]['tables'],routes=packets[coefficient]['routes']),
            {**sources(coefficient),**parameters(True),**examples(('region','route','region_actual','region_budget','region_factor',
               'customer_actual','customer_budget','customer_factor','gross','gross_factor','history_months',
               'history_average','stock','stock_factor','overdue','overdue_factor'))})
    section('funding',hold,'只核对提成、暂扣、冻结与可分配的算式和舍入顺序。检查负数、冻结及例外的处理。分项汇总可能有舍入尾差。',
            dict(selected(hold),expression_definitions=_EXPRESSIONS['hold_policy'],verified=verified,
                 totals=data['totals'],monthly_totals=data['monthly_totals']),
            {**sources(hold),**examples(('tier','region_factor','customer_factor','gross_factor','stock_factor',
               'overdue_factor','frozen','total','hold','debt','alloc'))})
    return sections


def audit_packet(data, prompt, packets, *, people):
    """Give Pro the actual source, current drafts and results at each financial checkpoint.

    Keep raw task instructions, old feedback and out-of-scope stages out of this view.
    Deduplicate by physical id rather than matching similar text.
    """
    owners = ("roster",) if people else ("project_policy","coefficient_policy","hold_policy")
    blocks, tables, physical = {}, {}, {}
    for owner in owners:
        packet = packets[owner]
        for key in ("sources","scope_notes"):
            blocks.update(packet.get(key, {}))
        tables.update(packet.get("tables", {}))
        for key in ("roster","sales_scope","source_headers","written_filters","allowed_variants"):
            if key in packet:
                physical[key] = packet[key]
    data = dict(data, authoring=VERSION, original_tables=tables, original_blocks=blocks,
                actual_bindings=physical, expression_definitions=_EXPRESSIONS[owners[-1]])
    prompt += ("本阶段合并复核各项绑定、算式和实际结果。使用 original_blocks 和 original_tables 对照 selections、"
               "actual_bindings 和实际样例。Python 只负责金额表达式，程序单独执行取数、分组、舍入及全量算术复算。"
               "同一内容的展示别名不构成额外列。只对能指出原文位置、实际绑定及影响的错误退回责任节点。"
               "规则之间有优先说明时按明确的适用范围判定。若仍需决定，给出实际受影响的项目、两个可选口径及差别。")
    return data, prompt
