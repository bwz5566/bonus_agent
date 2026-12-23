"""Goal-directed planning for an independent award.

The language model proposes scope, columns and a small dependency graph.
No proposed amount, generated Python or implicit financial choice is accepted.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
import ast
import json

from bonus_agent.adaptive_audit import deep_receipt, review_evidence
from bonus_agent.award_sources import (Evidence, bind, binding_stats, attach_award_units, normalized_units,
                                       delivery_evidence, group_key_aliases, grouping_columns, grouping_fields)
from bonus_agent.award_probes import lookup_alternatives, lookup_probes, main_input, normalized_tables, review_input
from bonus_agent.commission_sources import ChainError
from bonus_agent.recovery import fingerprint
from bonus_core.data.numeric import rate_spans
from bonus_core.engine.adaptive import ProgramError, contract
from bonus_core.engine.award_plan import build, calculate, require


VERSION='award_plan_v1'
GROUPING_VERSION='physical_group_columns_v1'
OWNER={'goal':'scope_mapping','binding':'reference_mapping','formula':'project_policy'}
LABEL={'goal':'核对本次要交付的结果','binding':'核对原表、字段和明细粒度','formula':'编制公式并用全部明细试算'}
GOAL="""只规划本次要求交付什么。outputs只列可相加的独立组成项，程序自动计算合计及总和，禁止把总和再次作为一项。例如甲包、乙包及合计只填甲包和乙包。返回对象字段 mode、grain、outputs、rules、tables、reason。mode 必须且只能是 summary、direct、distribution 之一。outputs为独立奖金项名称数组，rules和tables均为真实编号数组，reason简述原文依据。先判断是否需要给出个人金额，其次判断在哪一层计算。
mode决定交付给谁。每笔或每组奖金直接归属一个人，需列个人金额时用direct，程序会另按人汇总。仅算总额或奖金包用summary。
grain决定在哪一层首次计奖。逐笔计奖再按人加总用row，保留逐笔金额。先汇总基数再按组计奖用group，group_by只列分组依据在主表的真实表头。两种都可按人交付。reason要指出原文要求的计算先后顺序。
distribution=涉及奖金再分配、角色拆分、多重扣留去向、定制报表或复杂人员层计算，交给分配引擎。按本次明确范围决定，制度同时提到其他奖或更远的流程不代表本次都要做。
rules列出必须给公式节点的原文ID，包括适用条件、排除、例外、计算、口径、舍入及实际勾选。简短的答复必须同时列出它所回答的问题、适用对象和条件。tables列出所需的所有原始数据表和原生费率表ID。
本批经核实的答复将自动传给后续节点。空白模板、未勾选选项和问题描述不属于生效规则。具体费率表行、数据匹配和计算留给下游。"""
BIND="""只选择实际消耗的物理字段及明细粒度。返回 {"main":"S1","keys":["A","B"],"bindings":{"S1":{"header":1,"columns":{"A":["原表头","text"],"B":["日期","date"],"C":["金额","number"]}}}}。
head按列列出前4行，rows为原表行，header从1计数。逐行可用技术键ROW，其他键会按相同键聚合。区分真实单据和重复明细，不得靠去重抹平冲突。
row粒度下避免选择非唯一的组合，重复记录会造成冲突或遗漏。text保留格式及前导零，date用于日期，number按明确表头单位取数，格内单位优先。带%文本自动转比例，小数百分比原值不再缩放。percent专用于全列已经有百分号或真实Excel百分比格式。percent_points仅用于已知裸百分数如25代表25%。同列混合数值及不计奖文字用mixed。
连接键类型须一致，核对原表同名列，实际映射表优先，不要猜测同名或别名。原生T表也用列字母，逐列查看末尾是否有特殊文字。percent_with_text 指出了同时包含百分比和文字的物理列，保留两种原值用 mixed。仅把数据源编号放在bindings内，不得在最外层重复。不要绑定无关公式列。缺表请返回 {"redo":"goal","reason":"原文及缺表编号"}。"""
LANGUAGE="""用简短表达式，数字用普通十进制，文本用单引号，布尔值True/False。先定义可复用中间指标，再引用变量。主表 S1.C 指本组唯一值。sum(S1.C)、avg(S1.C)、sum(S1.C*S1.D) 和 sum(逐行变量) 在本组聚合。不能嵌套汇总。in_period(S1.D) 只传一列实际日期，程序自动使用当前期间；year_month返回YYYYMM。
get(S2.D,A=S1.B,C=level) 同时按A、C两列精确匹配，条件可以更多，不需要拼接列。允许重复且结果相同，找不到会报错。每张表有数字列ROW代表真实行号。sum_by(S1.C,B=S1.B) 跨全部筛选后主表按字段匹配汇总，其他表按全表；min_by/max_by/count_by/avg_by/has同样写法。匹配条件左边仅列字母，右边要类型一致。
支持 + - * / == != < <= > >= and or not in ['甲','乙']，IF(条件,真值,假值)，CASE(条件1,值1,条件2,值2,默认值)，max,min,abs,round(数,位数),is_missing,concat,days_between(起,止),months_between,year_month,in_period(日期)。IF和CASE只计算选中分支。"""
FORMULA="""仅编制可执行的计算图，不填实算金额。返回字段结构如下
<schema>
具体表达式、列、来源、精度都要从原文确定。已明确整表为本期且没有排除条件时 where 写 "True"。期间筛选只能使用有依据的日期或期间字段。金额为零与排除整行含义不同，按原文判断。没有额外校验时 checks 留空数组，禁止写两边相同的自证式。
where为行级布尔表达式，只用主表字段，明确期间和剔除规则。只按照明确排除条款筛选，对照表中的编号本身不代表排除，不要枚举样本名单。sources对应本案真实原文、表或答复ID。outputs是可相加的奖金项变量，label依次严格等于目标名称，不要重复加入总计。digits是汇总精度，明细舍入仅按原文显式round。direct另写person为归属姓名/唯一标识的指标名。checks可为空，每条应是有真实依据的恒成立关系。
费率尽量按条件从实际表格读取。凡有例外都需要落到分支，不能复制样例金额、把缺失当零或把技术问题推给用户。关联时优先按真实对照表查找，禁止自行猜测编码转换。先引用已定义的指标，不要将其表达式展开重写，孤立指标会被拒绝。
列绑定第三项若有单位，金额已换算为元、比例已换算为小数，公式不重复换算。normalized 为小表全部绑定值，按此精确匹配，mixed 中百分比已转为数值，特殊文字须按规则分支。大表只展示样本，不代表只有这些值。lookup_tests 是程序对未筛选主表所做的查表试验，usable 为能取得唯一非空值的明细数。核对键的业务含义后可使用相应表达式，不代表必须采用。派生等级、分组统计应编制指标，不要求原表有现成列。
若绑定真的需要修改，返回 {"redo":"binding","change":"add","field":"S1.D","reason":"原文及需要的表头"}。change 可选 add 增加实际列、type 更正列类型、main 改主表、keys 改分组键（后两项不用field）。用错表或查表条件时先改公式。目标错误用goal。"""
REVIEW="""只独立复核当前给出的部分。按真实的本次要求、已确认答复和实际生效条款判断。未选项、未填写备选栏不生效。无需用户回答已明确、可从原表算出、或本批数据未触发的假设。
通过返回 {"status":"PASS","reason":"核验依据和结论"}。错误返回 {"status":"REVISE","redo":"goal或binding或formula","reason":"实际反例及影响","repair_advice":{"cause":"原因","change":"纠正办法","checks":["复验条件"]}}。
只有确实改变本次金额或归属的业务歧义才返回 {"questions":[问题]}。"""
INTERACTIVE="""\n请按要求直接返回JSON对象。只有现有原件与答复无法消除且影响本次结果的真实业务缺口才返回 {"questions":[问题]}，不要重复询问已答复的选择。"""


INPUT_SCOPE = ('main_input 是筛选前的主表绑定值，count 是全部绑定行数，ROW 为原表行号。'
               'complete=false 表示只展示样本。reference_previews 是辅助表的列预览。'
               '预览、样本和 trial.examples 都不能用来统计漏行或推算全表合计。')


def _formula_brief(goal):
    schema = dict(where='行级条件', sources=['R1'], rounding_sources=[],
                  metrics={'amount':dict(label='奖金项名称', expr='金额表达式', sources=['R1'])},
                  outputs=['amount'], digits=2, checks=[])
    if goal['mode']=='direct':
        schema['metrics']['owner']=dict(label='人员标识', expr='文本标识表达式', sources=['R1'])
        schema['person']='owner'
    return (FORMULA.replace('<schema>',json.dumps(schema, ensure_ascii=False, separators=(',', ':')))
            + '\n顶层 sources 仅对应 where。rounding_sources 只列决定最终汇总精度或人员舍入时点的原文或答复 ID。'
              '没有单独依据时填空数组，不能借用数据表或筛选条件。明细 round 的依据放在对应指标内。'
            + '\n' + INPUT_SCOPE)


def _output_keys(formula,expected):
    """Translate only a full list of goal labels with a unique metric for each."""
    outputs,metrics=formula.get('outputs'),formula.get('metrics')
    if (not isinstance(metrics,dict) or not isinstance(outputs,list) or not outputs
            or not all(isinstance(v,str) and v not in metrics for v in outputs)
            or Counter(outputs)!=Counter(expected)):
        return None
    by_label=defaultdict(list)
    for key,metric in metrics.items():
        if isinstance(metric,dict) and isinstance(metric.get('label'),str):
            by_label[metric['label']].append(key)
    if any(len(by_label[v])!=1 for v in outputs):
        return None
    keys=[by_label[v][0] for v in outputs]
    return keys if formula.get('person') not in keys else None


def _group_output_alias(goal,formula,error):
    """Only remove a terminal sum of a pure group amount. Never infer row weights."""
    code=error.details
    output,alias=error.metric,code.get('alias')
    metrics=formula.get('metrics')
    if (code.get('failure_code')!='nested_group_aggregate' or code.get('aggregate')!='sum'
            or goal.get('grain')!='group' or not goal.get('group_by') or len(goal.get('outputs',[]))!=1
            or not isinstance(metrics,dict) or not isinstance(output,str) or not isinstance(alias,str)
            or output not in metrics or alias not in metrics or output==alias
            or formula.get('outputs')!=[output] or formula.get('person') in (output,alias)
            or formula.get('checks',[])!=[]):
        return None
    # A row amount mixed with a group total may be a real per-row weight.
    # Stop at sums, and reject free columns, unknowns and circular references.
    grouped=set()
    def group_only(n,path):
        if isinstance(n,ast.Attribute):
            return False
        if isinstance(n,ast.Name):
            if n.id in grouped:
                return True
            if n.id in path or n.id not in trees:
                return False
            if not group_only(trees[n.id],path|{n.id}):
                return False
            grouped.add(n.id)
            return True
        if isinstance(n,ast.Call):
            if not isinstance(n.func,ast.Name) or n.keywords or n.func.id.lower()=='avg':
                return False
            return n.func.id.lower()=='sum' or all(group_only(a,path) for a in n.args)
        return all(group_only(child,path) for child in ast.iter_child_nodes(n))
    try:
        trees={key:ast.parse(item['expr'].strip(),mode='eval').body for key,item in metrics.items()}
        outer=trees[output]
        if (metrics[output]['expr']!=code.get('expression') or not isinstance(outer,ast.Call)
                or not isinstance(outer.func,ast.Name) or outer.func.id.lower()!='sum' or outer.keywords
                or len(outer.args)!=1 or not isinstance(outer.args[0],ast.Name) or outer.args[0].id!=alias
                or any(isinstance(n,ast.Name) and n.id==output for key,tree in trees.items()
                       if key!=output for n in ast.walk(tree))
                or not group_only(outer.args[0],{output})):
            return None
    except (SyntaxError,ValueError,RecursionError,OverflowError,KeyError,TypeError,AttributeError):
        return None
    return alias


def _population_evidence(original, basis, examples):
    """Reconcile each source location, including exclusions confirmed after binding."""
    expected = Counter(row.source for row in original.rows)
    projects, checks = basis['projects'], basis['checks']
    used = Counter(src for project in projects.values() for src in project['sources'])
    removed = Counter(checks['excluded'])
    seen = used + removed
    missing, extra = expected - seen, seen - expected
    included, objects = sum(used.values()), len(projects)
    require(not missing and not extra and included == checks['population_rows']
            and objects == checks['projects'] and examples.keys() <= projects.keys(),
            '核算明细和排除清单未能逐行对应原表，请核对取数与筛选。',
            owner='scope_mapping', input_rows=len(original.rows), included_rows=included,
            missing_sources=list(missing)[:5], unexpected_sources=list(extra)[:5])
    return dict(input_rows=len(original.rows), included_rows=included, excluded_rows=sum(removed.values()),
                objects=objects, shown_objects=len(examples), all_objects_shown=len(examples)==objects)


def _decision_digest(contract):
    import ast
    result={k:v for k,v in contract.items() if k!='reason'}
    if isinstance(result.get('metrics'),dict):
        result['metrics']={k:{**m,'expr':ast.dump(ast.parse(m['expr'].strip(),mode='eval'))}
                           for k,m in result['metrics'].items()}
    return fingerprint(result)


def _validate_goal(ev, goal, delivery=None):
    contract(goal,required=('mode','outputs','rules','tables','reason'),optional=('grain','group_by'),label='核算目标')
    require(goal.get('grain','row') in ('row','group'),'请明确逐行核算还是多行聚合。')
    require(goal['mode'] in ('summary','direct','distribution'),
            f"mode={str(goal['mode'])[:60]} 无效。团队或总额选 summary，直接到人选 direct，另需拆分选 distribution。")
    require(isinstance(goal['reason'],str) and goal['reason'].strip(),'需要说明实际交付范围和原文依据。')
    if goal['mode']!='distribution':
        if goal.get('grain')=='group':
            grouping_fields(goal)
        else:
            require(not goal.get('group_by'),'逐笔计奖不应同时指定分组列。请核对计奖顺序。')
    for key in ('outputs','rules','tables'):
        values=goal[key]
        require(isinstance(values,list) and values and all(isinstance(v,str) and v.strip() for v in values)
                and len(set(values))==len(values),f'{key} 要列出不重复的真实名称或编号。')
    ev.selected(goal['rules']+goal['tables'])
    require(all(k in ev.sheets or k in ev.tables for k in goal['tables']),'数据表须引用 S 或 T 编号。')
    if delivery is None:
        delivery=delivery_evidence(ev)
    if len(delivery)==1 and goal['mode']!='distribution':
        required='required' in delivery
        evidence=next(iter(delivery.values()))
        mismatch=('当前方案确认总额后直接结案，不会生成每个人的金额。' if required
                  else '当前方案还会生成人员汇总，但本次明确不需要。')
        require((goal['mode']=='direct')==required,
                f"{evidence['source']}（{evidence['location']}）写明“{evidence['quote']}”。{mismatch}"
                '请按最终交付要求重选模式并保留原文依据，出表和付款是两件事。若条款适用范围不明请提问。',
                owner='scope_mapping',stage='goal',evidence=evidence)


def rate_sources(catalog, refs):
    """Use the same source blocks on first compile, filtered retry and replay."""
    blocks = getattr(catalog, 'blocks', {})
    cited = {}
    for key in refs:
        block = blocks.get(key) or blocks.get('Rans_'+key) or {}
        authority = block.get('authority') or {}
        if authority.get('kind') == 'question_answer':
            cited[key] = authority.get('value') if authority.get('id') == key else None
        else:
            cited[key] = block.get('text')
    return cited


def _rates_verified(data, response):
    checks = data.get('rate_checks') or {}
    if not checks:
        return True
    reviewed = response.get('checked_rates')
    if not isinstance(reviewed, dict) or set(reviewed) != set(checks):
        return False
    used = set()
    for key, check in checks.items():
        item = reviewed[key]
        if not isinstance(item, dict) or item.get('source') not in check['sources']:
            return False
        source = item['source']
        text = data['rules'].get(source) or data['answers'].get(source)
        if isinstance(text, dict):
            text = text.get('answer')
        quote = item.get('quote')
        if not (isinstance(quote, str) and any(ch.isalpha() for ch in quote)):
            return False
        spans = rate_spans(text, Decimal(check['factor']), quote=quote)
        first = next(spans, None)
        if first is None:
            return False
        if 'product' in check:
            position = check['product'], source, first
            if position in used or next(spans, None) is not None:
                return False
            used.add(position)
    return True


def _addition_checks(program, basis, formula):
    checks = {}
    for base, derived in program.output_dependencies:
        first, second = (formula['metrics'][key] for key in (base, derived))
        checks[f'a{len(checks)+1}'] = dict(
            base=first['label'], derived=second['label'], derived_formula=second['expr'],
            base_amount=basis['components'][first['label']],
            derived_amount=basis['components'][second['label']],
            current_total=basis['pool'])
    return checks


def _reduced_sum(previous, current, formula, dependencies):
    """Only remove a summand still used to compute one of the retained awards."""
    old, new = previous['outputs'], current['outputs']
    if _decision_digest({**previous, 'outputs': new}) != _decision_digest(current):
        return None
    return _retained_terms(old, new, formula, dependencies)


def _retained_terms(old, new, formula, dependencies):
    if not new or not set(new) < set(old) or len(old) != len(set(old)):
        return None
    names = formula['outputs']
    if [formula['metrics'][k]['label'] for k in names] != old:
        return None
    keep = [key for key, label in zip(names, old) if label in new]
    if [formula['metrics'][k]['label'] for k in keep] != new:
        return None
    removed = set(names) - set(keep)
    if not removed.issubset(base for base, derived in dependencies if derived in keep):
        return None
    return dict(previous=old, removed=[v for v in old if v not in new],
                keep=keep, formula=fingerprint(formula))


def _formula_recheck(previous, current, old_binding, binding, formula, dependencies):
    """Only provide a draft, never a cached decision, across a scope revision."""
    if (not set(previous['rules']).issubset(current['rules'])
            or {**old_binding, 'keys':binding['keys']} != binding):
        return None
    def scope(goal):
        return {k:v for k,v in goal.items() if k not in ('group_by','outputs','rules','reason')}
    if scope(previous)!=scope(current):
        return None
    terms=_retained_terms(previous['outputs'],current['outputs'],formula,dependencies)
    if not terms:
        return None
    return dict(status='REVISE',redo='formula',removed=terms['removed'],
                added_rules=[k for k in current['rules'] if k not in previous['rules']],
                previous_keys=old_binding['keys'],current_keys=binding['keys'],
                reason='原合计多算了计奖基数。原公式只供对照，请按新分组和完整规则重编。'
                       '基数保留在明细，不加入合计。逐项检查原表达式，保留有依据的部分。')


def _additions_verified(data, response):
    """Bind the independent decision to an actual clause, never a draft or question."""
    checks = data.get('addition_checks')
    if not checks:
        return True
    confirmed = response.get('checked_additions')
    if not isinstance(confirmed,dict) or set(confirmed)!=set(checks):
        return False
    documents = {key:text for lines in data['documents'].values() for key,_,text in lines
                 if key in data['chosen']['rules']}
    for check_id,answer in confirmed.items():
        if not isinstance(answer,dict) or answer.get('decision')!='both_payable':
            return False
        key,quote = answer.get('source'),answer.get('quote')
        if not isinstance(key,str) or not isinstance(quote,str) or not quote.strip():
            return False
        source=documents.get(key) or data['answers'].get(key)
        if isinstance(source,dict):
            source=source.get('answer')
        if not isinstance(source,str) or quote not in source or not any(ch.isalpha() for ch in quote):
            return False
        # Keep the full answer. Clipping a condition or a negation can turn
        # an exclusion into an apparent approval.
        if key in documents:
            clause=''.join(quote.split()).casefold()
            if not all(''.join(checks[check_id][part].split()).casefold() in clause
                       for part in ('base','derived')):
                return False
        elif quote.strip()!=source.strip():
            return False
    return True


def _trial(inputs, binding, goal, result, period, refs):
    contract(result,required=('where','sources','metrics','outputs','digits'),optional=('person','checks','rounding_sources'),label='计算步骤')
    plan=dict(result,main=binding['main'],keys=binding['keys'])
    require(not plan.get('person') or goal['mode']=='direct',
            '公式要求列出个人金额，但交付目标只包含汇总。请按原文确认是否要按工号或姓名列出人员金额。',stage='goal')
    require(goal['mode']!='direct' or bool(plan.get('person')),
            '缺少顶层 person。请将它与 outputs 并列，值填 metrics 中实际使用的人员标识指标名。')
    program=build(inputs,plan,period,refs)
    labels=[plan['metrics'][k]['label'] for k in plan['outputs']]
    # Display wording is checked against the source by the independent
    # reviewer. A wording difference must not invalidate the data binding.
    require(len(labels)==len(goal['outputs']),'请核对独立组成项的数量，合计由程序另行生成。',actual=labels,expected=goal['outputs'],stage='goal')
    if goal.get('grain','row')=='row':
        groups,_=program.prepare_population()
        for k,rows in groups.items():
            if len(rows)>1:
                raise ProgramError(f'逐行核算却把 {len(rows)} 行合为同一对象 {k}。请重新选择原表唯一键，真实逐行也可以用 ROW。',owner='scope_mapping',
                    details={'stage':'binding','keys':binding['keys'],'samples':[r.source for r in rows[:3]]})
    basis=calculate(program,plan)
    if plan.get('person'):
        for row in basis['projects'].values():
            name=row['metrics'][plan['person']]
            require(isinstance(name,str) and name.strip(),f'{row["key"]} 缺少可核验的人员标识。',metric=plan['person'])
    return program,basis


def replay_basis(catalog,saved,period):
    from bonus_agent.source_integrity import material_source_proof
    require(saved['source_reader_version']==catalog.reader_version and
            fingerprint(saved['material_source_proof'])==fingerprint(material_source_proof(catalog)),
            '原件解析结果发生变化，需要重新绑定。')
    parts=saved['parts']
    require(parts['version']==VERSION and parts['period']==period,'核算版本或期间改变，请按原件重新计算。')
    binding=parts['binding']
    inputs=bind(catalog,binding['bindings'])
    # Legacy snapshots without a declaration can only replay their original
    # calculation. New or resumed proposals must pass _validate_goal and _bind.
    if 'grouping_version' in saved:
        require(saved['grouping_version']==GROUPING_VERSION and 'grouping' in parts,
                '缺少已核对的分组列记录或版本不匹配，须重新核对分组依据。')
    if 'grouping' in parts or parts['goal'].get('group_by'):
        require(parts['goal'].get('grain')=='group','原分组依据与当前计奖方式不一致。')
        actual=grouping_columns(catalog,parts['goal'],binding)
        require('grouping' not in parts or parts['grouping']==actual,'分组列与原核对记录不一致。')
    program,basis=_trial(inputs,binding,parts['goal'],parts['formula'],period,rate_sources(catalog,parts['refs']))
    if 'source_quality' in parts:
        from bonus_agent.source_quality import award_quality
        (program,basis),_=award_quality(catalog,parts,inputs,program,basis,saved=parts['source_quality'])
    return program,basis,{},program.inputs,{}


def replay_settlement(catalog,saved,roster,period,*,basis=None,overrides=()):
    """Recompute the original independent award, including direct attribution if present."""
    from bonus_agent.award_report import check_direct_allocations, settle
    program,current,obligations,_,_=replay_basis(catalog,saved,period)
    parts=saved['parts']
    formula=parts['formula']
    expected={'mode':parts['goal']['mode'],'person':formula.get('person')}
    require(isinstance(roster,dict) and roster.get('native')==VERSION and roster.get('spec')==expected,
            '本案的奖金汇总或人员归属方式与已核验版本不同，无法按原结果导出。',owner='roster')
    require(basis is None or fingerprint(basis)==fingerprint(current),
            '本次复算的明细与已核验金额不符。',owner='roster')
    settlement=settle(program,current,formula,overrides)
    if parts['goal']['mode']=='direct':
        if 'rounding_sources' not in formula:
            # Only historical replay reproduces the old receipt byte-for-byte.
            # Its filter citations must never become guidance for new work.
            settlement['rounding']['rules']=formula['sources']
        check_direct_allocations(program,current,formula,settlement,overrides)
    return program,current,settlement,obligations


def _direct_review_data(settlement,overrides):
    """Bound the semantic review. Exact reconciliation always covers every row."""
    result={k:v for k,v in settlement.items() if k not in ('rows','people','parameter_evidence')}
    people=settlement['people']
    changes={r['project'] for r in overrides}
    examples={}
    for row in settlement['rows']:
        dest,pid=row['destination'],row['person_id']
        kind='revision' if row['project'] in changes else 'original'
        key=kind,dest,(row['raw']>0)-(row['raw']<0)
        if key in examples:continue
        examples[key]=dict(project=row['project'],person_id=pid,name=row['name'],destination=dest,
                           raw=row['raw'],share=row['share'],source=row['source'][:240])
    selected={(r['destination'],r['person_id']) for r in examples.values()}
    sample=[p for p in people if (p['destination'],p['id']) in selected]
    sample.extend(p for p in people if (p['destination'],p['id']) not in selected)
    return dict(**result,people=sample[:24],complete_people=len(people)<=24,
                row_examples=list(examples.values()))


def summary(basis):
    """Counterexamples and varied concrete rows. Never broadcast the full case history."""
    rows=list(basis['projects'].values())
    selected={}
    if rows:
        for row in (rows[0],min(rows,key=lambda r:r['alloc']),max(rows,key=lambda r:r['alloc'])):
            selected[row['key']]=row['metrics']
    groups={}
    for k in basis['metric_fields']:
        counts=Counter(str(row['metrics'][k]) for row in rows)
        if len(counts)<=18:
            groups[k]=dict(counts)
            if len(selected)<10:
                for value,_ in reversed(counts.most_common()):
                    if len(selected)>=10:break
                    if not any(str(m[k])==value for m in selected.values()):
                        row=next(row for row in rows if str(row['metrics'][k])==value)
                        selected[row['key']]=row['metrics']
    return dict(totals=basis['totals'],checks={k:v for k,v in basis['checks'].items() if k!='excluded'},
                excluded=len(basis['checks']['excluded']),groups=groups,examples=selected)


def _review_parts(node, data):
    """Separate coverage, original joins and actual rule decisions from the amount sign-off."""
    from bonus_agent.context import estimate_tokens
    if node not in ('award/coverage','basis_review') or estimate_tokens(data)<=12000:
        return {}, data
    common={k:data[k] for k in ('period','award','organization','request','answers') if k in data}
    partial=('每段 evidence 只呈现部分原件，禁止据此断言其他段没有相关条款。'
             '只核对本段真实证据；登记具体受影响的来源和字段，不重算全部明细。'+REVIEW)
    if node=='award/coverage':
        # Scope decisions need the selected clauses AND the unselected source
        # material. A repeated selection is context, never an inferred approval.
        chosen=set(data['chosen']['rules'])
        selected={file:[row for row in rows if row[0] in chosen] for file,rows in data['documents'].items()}
        selected={f:rows for f,rows in selected.items() if rows}
        context=dict(common,chosen=data['chosen'],used_tables=data['used_tables'],
                     actual_delivery=data['actual_delivery'],selected=selected,
                     excluded_by_answer=data.get('excluded_by_answer',{}))
        files={f'D{i}':f for i,f in enumerate(data['documents'],1)}
        docs={rid:[fid,location,text] for fid,file in files.items()
              for rid,location,text in data['documents'][file]}
        require(len(docs)==sum(map(len,data['documents'].values())), '制度条款编号重复，无法逐段核对。')
        tables={f'{kind}/{key}':v for kind in ('sheets','tables') for key,v in data[kind].items()}
        sections={}
        if docs:
            sections['rules']=('scope_mapping','只核对此奖项有无遗漏的有效条款、例外、期间及交付边界。未选项、其他奖项和演示例不计入。'+partial,dict(context,files=files),docs)
        if tables:
            sections['sources']=('scope_mapping','只检查实际计奖所需表格是否已选。不能因另一个奖项出现相同表头而要求纳入。'+partial,context,tables)
        final={k:v for k,v in data.items() if k not in ('sheets','tables','documents')}
        final['documents']=selected
        return sections,final
    shared=dict(common,goal=data['goal'],binding=data['binding'],population=data['population'])
    joined={f'{name}/{sid}':value for name in ('reference_previews','normalized','lookup_tests','normalized_units')
            for sid,value in data.get(name,{}).items()}
    joined['主表']=data['main_input']
    fields=dict(shared,where=data['formula']['where'],profile=data['profile'],
                confirmed_source_choices=data.get('confirmed_source_choices'))
    decisions={k:dict(source=v,context=data.get('question_context',{}).get(k)) for k,v in data['rules'].items()}
    sections={'binding':('reference_mapping','核对期间、计奖对象、表头、键对应、筛选和原始单位。'+INPUT_SCOPE+partial,fields,joined)}
    if decisions:
        sections['formula']=('project_policy','逐条对照原题、答复和公式。检查条件出现时的取值、未触发的例外及比例单位。'
                             '只核对规则是否在公式实现，查表取值与总金额由另两段复核。'+partial,
                             dict(shared,formula=data['formula'],question_context=data.get('question_context',{})),decisions)
    # These are original examples and amounts. Preserve all source clauses
    # needed for a rate attestation or a change in rounding.
    final={k:v for k,v in data.items() if k not in ('profile','normalized','reference_previews','lookup_tests','question_context')}
    return sections,final


class DistributionRequired(Exception):
    """Switch engines before publishing any amount."""


class RepairExhausted(ProgramError):
    """Stop once. A terminal repair decision is not another model response."""


class Replan(Exception):
    pass


class AwardPlanner:
    def __init__(self,catalog,state,ask,model,checker,event,question):
        self.ev=Evidence(catalog,state)
        self.state=state
        self.ask,self.model,self.checker=ask,model,checker
        self.event,self.question=event,question
        self.cache=state.setdefault('award_steps',{})
        self.failures=state.setdefault('award_corrections',{})
        self.drafts=state.setdefault('award_drafts',{})
        # Older failed checkpoints could contain a translated display label as a key.
        for label in LABEL.values():
            self.drafts.pop(label,None)
        self.attempts=Counter()
        self.goal=self.formula=None
        self._bound=None
        self._previous_reviews={}
        self._previous_basis=None

    def reuse_candidates(self,previous):
        """Recompile proposals after a code upgrade. Only exact review inputs may reuse evidence."""
        from copy import deepcopy
        saved=previous.get('adaptive_basis_contract') or {}
        parts=saved.get('parts') or {}
        if (saved.get('native')!=VERSION or parts.get('evidence')!=self.ev.key
                or saved.get('source_reader_version')!=self.ev.catalog.reader_version
                or fingerprint(saved.get('material_source_proof'))!=fingerprint(self.state['material_source_proof'])
                or previous.get('award_drafts') or self.cache):
            return
        steps=previous.get('award_steps',{})
        for stage in OWNER:
            record=steps.get(stage,{})
            if (not record.get('input') or not isinstance(record.get('result'),dict)
                    or record['result']!=parts.get(stage) or record.get('output')!=fingerprint(record['result'])):
                return
        self.cache.update(deepcopy(steps))
        self.state['award_question_steps']=deepcopy(previous.get('award_question_steps',{}))
        self._previous_reviews={name:deepcopy(previous['receipts'][name])
                                for name in ('award/coverage','basis_review')
                                if deep_receipt(previous.get('receipts',{}).get(name))}
        self._previous_basis=previous.get('basis_digest')

    def _repair(self,stage,proposal,issue):
        # A failure is local to one set of sources and one actual candidate.
        # Never consume a review loop on an unchanged rejected plan.
        issue=json.loads(json.dumps(issue,ensure_ascii=False,default=str))
        identity={k:v for k,v in proposal.items() if k!='reason'} if isinstance(proposal,dict) else proposal
        if stage=='formula' and issue.get('metric') and isinstance(identity,dict):
            import ast
            formula=(identity.get('metrics') or {}).get(issue['metric']) if isinstance(identity.get('metrics'),dict) else None
            if isinstance(formula,dict) and isinstance(formula.get('expr'),str):
                try:identity={'failed_expression':ast.dump(ast.parse(formula['expr'].strip(),mode='eval'))}
                except (SyntaxError,RecursionError,ValueError,OverflowError):pass
        symptom=issue.get('details')
        if not isinstance(symptom,dict):symptom={}
        # A reworded rejection or a changed rationale isn't a new plan.
        token=fingerprint([self.ev.key,stage,identity,issue.get('metric'),issue.get('kind'),
                           symptom.get('column'),symptom.get('stage'),issue.get('redo')])
        repeats=self.failures.get(token,0)+1
        self.failures[token]=repeats
        self.attempts[stage]+=1
        previous=self.cache.pop(stage,{}).get('result')
        self.drafts[stage]={'previous':previous or proposal,'counterexample':issue,'evidence':self.ev.key,
                            'attempt':self.attempts[stage]}
        self.event('award/'+stage+'/纠正',False,{'message':LABEL[stage],'problem':issue,'identical_failures':repeats})
        if repeats>=3 or self.attempts[stage]>=8:
            reason=issue.get('identified') or issue.get('reason','')
            raise RepairExhausted(f'在“{LABEL[stage]}”未能继续。{reason} 已保留上次可核验的步骤，未发布疑似错误金额。',
                owner=OWNER[stage],kind='repair_exhausted',metric=issue.get('metric'),
                location=issue.get('location'),dataset=issue.get('dataset'),
                details={'task':stage,'stage':stage,'stage_label':LABEL[stage],'cause':issue,
                         'failure_code':'award_repair_exhausted','repeats':repeats,'attempts':self.attempts[stage]})
        raise Replan()

    def _questions(self,response,stage):
        questions=response.get('questions')
        if not questions:return
        require(isinstance(questions,list) and isinstance(questions[0],dict),'请按原文提出一个具体、可以回答的业务问题。')
        q=questions[0]
        require(all(q.get(k) for k in ('text','source','identified','missing','impact','example','decision_type')),
                '疑义须提供真实出处、已知情况、缺少什么、金额影响和一个例子。')
        try:
            known={x['id'] for x in self.state['questions']}
            self.question(OWNER[stage],q)
        except ChainError as exc:
            raise ProgramError(str(exc),owner=OWNER[stage],kind='question') from exc
        finally:
            for added in self.state['questions']:
                if added['id'] not in known:
                    self.state.setdefault('award_question_steps',{})[added['id']]=stage
        raise ProgramError('待确认的业务问题未成功登记。',owner=OWNER[stage])

    def _binding_change(self,request,*,review=False):
        """Require an actionable change before discarding a valid mapping."""
        binding=self.cache['binding']['result']
        change=request.get('change')
        if change in ('main','keys'):
            return
        field=request.get('field')
        hint=('已有绑定继续有效。可用 get(结果列,A=条件一,C=条件二) 同时按多列查表，'
              '无需拼接。查看 lookup_tests 的实际匹配和 normalized 的完整小表。'
              '请修正公式，或用 change 和 field 指明实际需要修改的绑定。')
        if review:
            hint=('请先核对 actual_delivery 的明细、汇总和确认后输出。程序生成的对账项目不需要绑定原表。'
                  '确有取数错误才退回 binding，指出具体 change 和实际列 field，如 S1.B。'
                  '若范围或公式有误，请改选对应步骤。有真实业务缺口请提问。')
        require(isinstance(field,str) and field.count('.')==1 and change in ('add','type'),
                hint,requested_change=request.get('reason'))
        table,col=field.split('.')
        cols=binding['bindings'].get(table,{}).get('columns',{})
        if change=='type':
            require(col in cols,f'{field} 未绑定，不能更改其类型。'+hint)
            return
        require(col not in cols and col!='ROW',f'{field} 已有绑定。'+hint)
        require(self.ev.has_column(table,col),f'原件中未找到 {field}。'+hint)

    def _propose(self,stage,data,prompt,validate,*,reduction=None,correction=None):
        digest=fingerprint([VERSION,stage,data,prompt,self.model.name])
        record=self.cache.get(stage,{})
        result=record.get('result') if record.get('input')==digest else None
        # Propose the existing graph only if restoring the old output labels
        # recreates the entire previous request (sources, model, mapping, etc.).
        # Both the local trial and independent reviews still run on the new sum.
        if reduction and result is None and stage not in self.drafts:
            old_data={**data,'goal':{**data['goal'],'outputs':reduction['previous']}}
            original=record.get('result')
            if (record.get('input')==fingerprint([VERSION,stage,old_data,prompt,self.model.name])
                    and isinstance(original,dict) and record.get('output')==fingerprint(original)):
                if stage=='binding':
                    from copy import deepcopy
                    result=deepcopy(original)
                elif stage=='formula' and record['output']==reduction['formula']:
                    result={**original,'outputs':reduction['keep']}
                    self.event('award/formula/调整合计',True,dict(removed=reduction['removed'],
                        message='将计奖基数保留在明细，从合计中移除。沿用原公式，重新试算并独立复核。'))
        repair={}
        if result is None:
            self.event('award/'+stage+'/开始',True,{'message':LABEL[stage]})
            repair=self.drafts.get(stage) or correction or {}
            payload=dict(data)
            if stage=='goal':
                prompt+='\nmode决定总额确认后的最终交付。summary 确认后直接结案，永远不出人员表。要求确认后给出每人金额也要规划在内，单一归属选 direct，需要拆分选 distribution。生成报表不等于付款。'
                prompt+='\n选 group 时必须返回 group_by 数组，列出先合并的全部主表表头。重名时按实际列号区分，如 S1.C。逐笔计奖选 row，不填分组列。'
                prompt+='\n先用原文确定“本次合计等于哪些钱相加”。要求单列展示的中间金额由明细呈现，不加入outputs。若从甲中提取乙，只计乙；除非原文明示甲和乙各自计奖并累加。'
                prompt+='\n限制用途、交付范围或核算阶段的条款也要保留在rules。不要将这些限制改成费率或扣款。'
            if stage=='binding':
                if data['goal'].get('grain')=='group':
                    prompt+='\n本次先归集再计奖。keys只使用group_by对应的列字母。每个分组列和其他取数列都要放在columns中。'
                else:
                    prompt+='\n本次逐行计奖。keys选能唯一标识原始明细的字段，人员汇总由后续处理。'
            if stage=='formula':
                if data.get('goal',{}).get('grain')=='group':
                    prompt+='\n每个输出指标表示一组应得金额，程序自动把各组相加。sum 只合计组内逐行值，不对已算好的组奖金再求和。'
                prompt+='\n每个中间金额单列在metrics，后续按变量名引用。outputs只放最终相加的奖金，计提基数不重复加。每一层费率分别引用对应制度条款ID，仅引用数据表不能证明制度费率。'
                prompt+='\n有门槛时核对计奖基数。仅对超出部分计奖要先减门槛，达标后按全额计奖则不减。条件判断本身不会扣除门槛。'
            # Cached proposals are always validated locally, including old
            # ones. Add the source example only when actually asking an author.
            if stage=='formula' and self._bound and (units:=normalized_units(self._bound[1][0])):
                payload['normalized_units']=units
                prompt+='\nnormalized_units 给出原格 raw 和公式实际读到的 normalized。按 formula_unit 直接计算，表头单位已经换算。'
            if repair.get('evidence')==self.ev.key:
                payload['correct']=repair
                prompt+='\n纠正实际反例，保留已经核对的其他规则，交回当前节点修正后的完整对象。'
                prompt+='\n重点查看 correct.counterexample。若反例成立必须改变实际字段，单改reason不产生变化。'
            result=self.ask(self.model,'award/'+stage,payload,prompt+INTERACTIVE,owner=OWNER[stage],
                            answer_ids=set(),think=bool(repair) and (stage=='formula' or self.attempts[stage]>=2))
        try:
            require(isinstance(result,dict),'本节点需要一个JSON对象。')
            self._questions(result,stage)
            if result.get('redo') in tuple(OWNER) and result.get('reason'):
                destination=result['redo']
                if destination in self.cache and list(OWNER).index(destination)<list(OWNER).index(stage):
                    if stage=='formula' and destination=='binding':
                        self._binding_change(result)
                    self._repair(destination,self.cache[destination]['result'],result)
                raise ProgramError(str(result['reason']))
            fresh=record.get('input')!=digest or record.get('result') is None
            if stage=='binding':
                result=self._local_columns(result)
                if fresh:
                    result=attach_award_units(result)
            elif stage=='formula' and fresh:
                # A missing citation is not a reference to the population filter.
                result={'rounding_sources':[],**result}
                if keys:=_output_keys(result,data.get('goal',{}).get('outputs',[])):
                    self.event('award/formula/指标对应',True,dict(
                        message='奖金项名称与计算指标逐项唯一对应，使用对应的变量名继续试算。',
                        mapping=dict(zip(result['outputs'],keys))))
                    result={**result,'outputs':keys}
            try:
                validated=validate(result,fresh=True) if stage=='binding' and fresh else validate(result)
            except ProgramError as exc:
                if stage!='formula' or not fresh or not (alias:=_group_output_alias(data.get('goal',{}),result,exc)):
                    raise
                metrics=result['metrics']
                before=metrics[exc.metric]
                result={**result,'metrics':{**metrics,exc.metric:{**before,'expr':alias}}}
                validated=validate(result)
                self.event('award/formula/分组汇总',True,dict(metric=exc.metric,before=before['expr'],after=alias,
                    message='组奖金已包含组内求和，程序会合计各组。移除输出项外层重复求和，全量试算通过，继续独立复核。'))
            if repair.get('evidence')==self.ev.key and repair.get('counterexample',{}).get('status')=='REVISE':
                previous=repair.get('previous') or {}
                if isinstance(previous,dict) and _decision_digest(previous)==_decision_digest(result):
                    # The reviewer has already seen this exact financial decision.
                    # Keep the concrete objection when escalating the producer.
                    self._repair(stage,result,repair['counterexample'])
        except RepairExhausted:
            raise
        except ProgramError as exc:
            destination=exc.details.get('stage',stage)
            if not isinstance(destination,str) or destination not in tuple(OWNER)[:list(OWNER).index(stage)+1]:
                destination=stage
            if stage=='formula':
                if self._bound and exc.details.get('failure_code')=='lookup_empty':
                    alternatives=lookup_alternatives(self._bound[1][0],exc.dataset,exc.details.get('match_values'))
                    if alternatives:
                        exc.details.update(other_keys_equal=alternatives,
                            correction='保持其余条件不变，原表这一列有这些实际取值。按原文分别构造各表的匹配值，不要擅自选近似值。')
                if exc.dataset=='$project' and exc.kind=='duplicate':
                    destination='binding'
                elif exc.owner=='scope_mapping' and exc.details.get('column'):
                    table,col=exc.details.get('table'),exc.details['column']
                    if self.ev.has_column(table,col):
                        destination='binding'
                    else:
                        exc.details['correction']='原表没有这个物理列。请改用实际绑定的字段和 lookup_tests 中可查到的列，核对取数表。'
            if destination!=stage:
                failed=exc.details
                failed['failed_step']=stage
                if exc.metric:failed['metric_contract']=result.get('metrics',{}).get(exc.metric)
            self._repair(destination,result if destination==stage else None,exc.diagnostic())
        self.cache[stage]={'input':digest,'result':result,'output':fingerprint(result)}
        self.drafts.pop(stage,None)
        return result,validated

    def _review(self,node,data,instruction,stage):
        sections,final_data=_review_parts(node,data)
        digest=fingerprint([VERSION,node,data,instruction,self.checker.name]+([sections] if sections else []))
        receipts=self.state['receipts']
        receipt=receipts.get(node) or self._previous_reviews.pop(node,{})
        if (receipt.get('inputs')==digest and receipt.get('reviewer')==self.checker.name
                and deep_receipt(receipt) and _rates_verified(data,receipt) and _additions_verified(data,receipt)):
            receipts[node]=receipt
            self.event(node,True,{'inputs':digest,'message':'输入与已独立复核版本完全一致，复用原审核。'})
            return
        expected_total=data['trial']['totals']['奖金合计'] if node=='basis_review' else None
        protocol=REVIEW
        delivery=data.get('actual_delivery')
        direct_coverage=(node=='award/coverage' and isinstance(delivery,dict)
                         and delivery.get('personal') is True)
        if direct_coverage:
            protocol+='\n人员汇总的 source_population 是筛选后、修订前的对象和标识统计，only_zero_ids 指只有零金额对象的标识数。确认后再核对个人金额。若退回 goal，须用顶层 goal_field 指明要改的字段（mode、grain、group_by、outputs、rules 或 tables）和实际冲突。人员标识表达式或筛选错误退回 formula。'
        if node=='basis_review':
            protocol+='\nformula.digits 仅指定汇总精度，不改变明细。请核对原文与实际表达式中的 round、试算原值和汇总结果。若明细舍入有误，指出具体表达式和受影响金额。'
            protocol+='\n确认前核对 rounding_sources 是否与最终精度及人员汇总时点的原文一致。若缺少已有依据或引用错误，退回 formula。无原文且不同口径会改变金额时提问。'
        protocol+='\n原表取数有误才退回 binding，并在顶层给出 change 为 main、keys、add 或 type。add 和 type 要给出真实列 field 如 S1.B。舍入规则不属于原表列。'
        if data.get('addition_checks'):
            protocol+='\naddition_checks 发现上游金额base和从它算出的derived被同时加进奖金。先独立读原文判断两笔是否都应计入。仅展示、参与计算不能证明两笔应相加。若只有下游金额计奖，返回REVISE、redo为goal，保留base为明细指标。只有条款明确两笔同时计奖才可PASS。逐项返回checked_additions，如 {"a1":{"decision":"both_payable","source":"R1","quote":"含两项名称且明确两笔同时计入的连续原话"}}。也可引用本批已经确认的答复。'
        if expected_total is not None:
            if data.get('rate_checks'):
                protocol+='\nrate_checks 中单个费率或多个费率的乘积和原列换算倍数相同。仅在原文明确另有此项独立费率且适用于本指标时通过，否则退回 formula。PASS 须逐项返回 checked_rates，例如 {"r1":{"source":"R1","quote":"包含额外费率及用途的连续原话"}}。source 必须属于对应的 sources。'
                if any('product' in check for check in data['rate_checks'].values()):
                    protocol+='\n同组 product 里的费率会连续相乘。每一项引用须唯一定位到原文的不同位置，不能重复引用同一个费率。'
            if data.get('normalized_units'):
                protocol+='\n从 normalized_units 的原格 raw 独立换算，核对 normalized 和公式使用的单位。按原格复算，发现重复换算退回 formula。'
            protocol+='\n'+INPUT_SCOPE+' 全量行数以 population 为准。逐条检查原文要求的筛选及分组，纳入行数加排除行数应等于输入行数。按组计算时对象数可能少于纳入行数。仅在有实际错误证据时退回，并指出受影响的原始行、字段或公式。'
            if 'groups' in data['main_input']:
                protocol+='\nmain_input.groups 按 trial.examples 的对象键列出实际来源行号。仅对 complete=true 的组用所列行复算整组金额。部分组只核验可见行和规则。excluded_rows 是已排除的原表行号样本。'
            protocol+='\n本次是总金额审核，PASS 必须额外返回 checked_total 字段，值为已核对的奖金合计金额（仅十进制字符串，不含单位、千分位）。若你核对的合计与 trial.totals 的奖金合计不一致，必须退回并说明原因。'
        feedback={}
        for _ in range(3):
            proof=None
            response=None
            if sections:
                from bonus_agent.adaptive_final_review_packets import review_sections
                def send(task,packet,prompt,owner):
                    return self.ask(self.checker,task,packet,prompt,owner=owner,answer_ids=set(),review=True,think=True)
                response,proof=review_sections(self.state,node,sections,send,self.event,self.checker.name)
            if not sections or proof:
                last=instruction
                if proof:
                    last=('原文覆盖及表格选择已有独立分段复核。只复核本段实际交付内容、选中原文与组成项是否一致。'
                          if node=='award/coverage' else
                          '取数和原文适用性已有独立分段复核。只核对当前实际算式、样例、舍入、比例及奖金组成和合计。'
                          '未列出的查表原件由取数段审核。只根据真实证据退回。')
                response=self.ask(self.checker,node,{**final_data,**feedback},last+'\n'+protocol,
                                  owner=OWNER[stage],answer_ids=set(),review=True,think=True)
            try:
                require(isinstance(response,dict),'复核结果必须是对象。')
                self._questions(response,stage)
                reason=response.get('reason')
                require(isinstance(reason,str) and reason.strip(),'复核应说明真实依据。')
                if response.get('status')=='REVISE':
                    target=response.get('redo',stage)
                    require(isinstance(target,str) and target in OWNER and target in self.cache,'请指出实际责任节点。')
                    if target=='binding':
                        self._binding_change(response,review=True)
                    if target=='goal' and direct_coverage:
                        require(response.get('goal_field') in ('mode','grain','group_by','outputs','rules','tables'),
                                '请核对本版人员汇总的实际范围和原文。确需改交付目标，请给出 goal_field 和具体反例。'
                                '仅改目标说明不能改变人员表的输出行为。')
                    self._repair(target,self.cache[target]['result'],response)
                require(response.get('status')=='PASS' and not any(response.get(k) for k in
                        ('redo','patches','repair_advice','replacement','findings')),'有异议应退回纠正，只有全部核对无误才能通过。')
                if not _additions_verified(data,response):
                    item=next(iter(data['addition_checks'].values()))
                    self._repair('goal',self.cache['goal']['result'],dict(status='REVISE',redo='goal',
                        reason=(f"“{item['base']}”已用于计算“{item['derived']}”，两笔又一起加进了奖金。"
                                f"目前合计 {item['current_total']} 元，缺少同时计入两笔的原文依据。"
                                "请核对交付目标，仅展示的金额留在明细中，只有独立应得的奖金进入合计。"),
                        addition_checks=data['addition_checks']))
                if expected_total is not None:
                    require(_rates_verified(data,response),
                            '请逐项核实额外费率。checked_rates 需引用原文中的完整费率和用途，若无独立依据请退回公式。')
                    try:actual=Decimal(str(response.get('checked_total','')))
                    except InvalidOperation:actual=None
                    require(actual is not None and actual.is_finite() and actual==expected_total,
                            '独立审核给出的合计与实际待确认金额不一致或未填写。请重新核对两个数，若存在实际差异按责任步骤退回。',
                            reviewed=response.get('checked_total'),reported=expected_total)
                receipt=dict(status='PASS',inputs=digest,reviewer=self.checker.name,review=reason,
                             semantic_review=review_evidence(self.state['events'],node,response))
                if sections:
                    if not proof or not deep_receipt(receipt):
                        raise ChainError('分段复核或最终金额复核缺少有效回执。')
                    receipt['semantic_review']['section_review']=proof
                    if proof.get('simulated'):receipt['semantic_review']['simulated']=True
                if not deep_receipt(receipt):raise ChainError('没有取得有效的独立深度复核回执。')
                if expected_total is not None:receipt['verified_total']=str(expected_total)
                if node=='settlement_review' and 'reconciliation' in data:
                    receipt['direct_reconciliation']=data['reconciliation']
                if data.get('rate_checks'):receipt['checked_rates']=response['checked_rates']
                if data.get('addition_checks'):receipt['checked_additions']=response['checked_additions']
                receipts[node]=receipt
                self.event(node,True,receipt)
                return
            except RepairExhausted:
                raise
            except ProgramError as exc:
                feedback={'invalid_previous_response':response,'please_correct':exc.diagnostic()}
        raise ProgramError('复核未能提供有效结论。'+feedback['please_correct']['identified'],owner=OWNER[stage],details=feedback)

    def _local_columns(self,result):
        # A malformed percentage or header on one column is not evidence
        # against the identity key or any other binding. Revalidate the merge.
        from copy import deepcopy
        repair=self.drafts.get('binding',{})
        if repair.get('evidence')!=self.ev.key:return result
        previous=repair.get('previous')
        issue=repair.get('counterexample',{})
        detail=issue.get('details',{})
        table=detail.get('table') or issue.get('dataset')
        column=detail.get('column')
        if (not isinstance(previous,dict) or not table or not column
                or detail.get('failed_step') or not isinstance(result,dict)):
            return result
        try:
            actual=previous['bindings'][table]['columns']
            fixed=result['bindings'][table]['columns'][column]
            if column not in actual:return result
            merged=deepcopy(previous)
            merged['bindings'][table]['columns'][column]=fixed
            return merged
        except (KeyError,TypeError):return result

    def _bind(self,record,*,fresh=False):
        contract(record,required=('main','keys','bindings'),label='数据绑定')
        stamp=fingerprint([record,self.goal.get('grain'),self.goal.get('group_by')])
        if self._bound and self._bound[0]==stamp:return self._bound[1]
        try:
            result=bind(self.ev.catalog,record['bindings'])
        except ChainError as exc:
            raise ProgramError(str(exc),owner='scope_mapping',kind='binding') from exc
        if self.goal.get('grain')=='group':
            aliases=group_key_aliases(self.ev.catalog,record) if fresh else None
            if aliases:
                original=record['keys']
                grouping=grouping_columns(self.ev.catalog,self.goal,{**record,'keys':aliases})
                record['keys']=aliases
                stamp=fingerprint([record,self.goal.get('grain'),self.goal.get('group_by')])
                self.event('award/binding/分组列名',True,dict(message='分组表头与原表列和计奖依据都能逐一对应，沿用原分组。',
                    original=original,keys=aliases,grouping=grouping))
            else:
                grouping=grouping_columns(self.ev.catalog,self.goal,record,allow_extra=fresh)
            if len(grouping)<len(record['keys']):
                # Only the new draft can be repaired. Keep all source columns.
                original=record['keys']
                record['keys']=[k for k in original if f"{record['main']}.{k}" in grouping]
                stamp=fingerprint([record,self.goal.get('grain'),self.goal.get('group_by')])
                self.event('award/binding/分组核对',True,dict(
                    message='按计奖依据去掉了多余的分组列，保留这些列用于取数。',original=original,
                    keys=record['keys'],grouping=grouping))
        stats=binding_stats(result,record['main'],record['keys'])
        self._probes={'main_input':main_input(result.datasets[record['main']]),
                      'normalized':normalized_tables(result,record['main']),
                      'lookup_tests':lookup_probes(result,record['main'])}
        self._bound=stamp,(result,stats)
        return result,stats

    def _compile(self):
        ev=self.ev
        overview=ev.outline()
        owners=self.state.get('award_question_steps',{})
        def relevant(stage):
            return {k:v for k,v in ev.answers.items() if owners.get(k,'goal') in tuple(OWNER)[:list(OWNER).index(stage)+1]}
        overview['answers']=relevant('goal')
        delivery=delivery_evidence(ev)
        if delivery:
            overview['personal_report_clauses']=delivery
        repair=self.drafts.get('goal',{})
        goal,_=self._propose('goal',overview,GOAL,lambda value:_validate_goal(ev,value,delivery))
        reduction=None
        previous=None
        if (self.goal and repair.get('evidence')==ev.key and repair.get('previous')==self.goal
                and repair.get('counterexample',{}).get('status')=='REVISE'
                and self.formula and not self.drafts):
            previous=self.goal
            reduction=_reduced_sum(previous,goal,self.formula,self.program.output_dependencies)
        self.goal=goal
        if goal['mode']=='distribution':
            raise DistributionRequired(goal['reason'])
        rules=ev.selected(goal['rules'])
        tables=ev.selected(goal['tables'])
        task={k:v for k,v in goal.items() if k!='reason'}
        base={'period':ev.period,'award':ev.target,'organization':ev.scope,'request':ev.notes,'rules':rules,
              'answers':ev.answers,'goal':task}
        form_context=ev.question_context(rules)
        if form_context:
            base['question_context']=form_context
        binding,(inputs,stats)=self._propose('binding',{**base,'tables':tables,'answers':relevant('binding')},
                                            BIND,self._bind,reduction=reduction)
        correction=None
        if previous and not reduction:
            issue=_formula_recheck(previous,goal,self.packet['binding'],binding,
                                   self.formula,self.program.output_dependencies)
            if issue:
                correction=dict(previous=self.formula,counterexample=issue,evidence=ev.key,attempt=repair.get('attempt',1))
        references={sid:ev.tables[sid] if sid in ev.tables else {c:ev.sheets[sid]['head'][c] for c in b['columns']}
                    for sid,b in binding['bindings'].items() if sid!=binding['main']}
        context_refs=set(form_context)
        for section in form_context.values():
            context_refs.update(section['context'])
        refs=sorted(set(rules)|set(binding['bindings'])|set(ev.answers)|context_refs)
        packet={**base,'binding':binding,'reference_previews':references,'profile':stats,**self._probes}
        brief=_formula_brief(goal)
        if form_context:
            brief+='\nquestion_context 把短答复与同一原件中的原题放在一起。按问题限定的对象、条件、奖金项处理，不能只在 sources 引用结论。未勾选和占位项不生效。对例外用 checks 检验触发条件下的实际金额或比例。'
        if goal['mode']=='direct':
            brief+='\n当前需要每人的金额。person与outputs同级，必须引用独立的文本型人员标识指标。'
            if goal.get('grain')=='group':
                brief+='\n按分组键归集后应用该组的计奖条件。只有制度要求逐组舍入时才对组金额使用round。'
            else:
                brief+='\n每笔一条。若原文要求汇总后舍入，保留逐笔原值，程序会按人累计后按digits舍入。'
        else:
            brief+='\n如果原文要求按员工分别汇总个人金额，当前目标不匹配，返回redo为goal并说明原文。'
        formula,(program,basis)=self._propose('formula',packet,brief+'\n'+LANGUAGE,
              lambda f:_trial(inputs,binding,goal,f,ev.period,rate_sources(ev.catalog,refs)),
              reduction=reduction,correction=correction)
        if units:=normalized_units(inputs):
            packet['normalized_units']=units
        parts=dict(version=VERSION,period=ev.period,goal=goal,binding=binding,formula=formula,refs=refs,evidence=ev.key)
        if goal.get('grain')=='group':
            parts['grouping']=grouping_columns(ev.catalog,goal,binding)
        from bonus_agent.source_quality import award_quality,decision_summary
        original=inputs.datasets[binding['main']]
        (program,basis),proof=award_quality(ev.catalog,parts,inputs,program,basis,state=self.state)
        if program.rate_checks:
            packet['rate_checks']=program.rate_checks
        if proof:
            parts['source_quality']=proof
            packet['confirmed_source_choices']=decision_summary(proof)
            inputs=program.inputs
        self.state['adaptive_basis_contract']={'native':VERSION,'parts':parts,
            'source_reader_version':ev.catalog.reader_version,'material_source_proof':self.state['material_source_proof']}
        if 'grouping' in parts:
            self.state['adaptive_basis_contract']['grouping_version']=GROUPING_VERSION
        self.state['adaptive_rule_sources']={k:ev.catalog.blocks[k] for k in refs if k in ev.catalog.blocks}
        evidence={k:{'id':k,'quote':block['text']} for k,block in self.state['adaptive_rule_sources'].items()}
        self.state['specs']={'scope_mapping':goal,'reference_mapping':binding,'project_policy':{**formula,'evidence':evidence},
                             'coefficient_policy':{'outputs':formula['outputs']},'hold_policy':{'mode':goal['mode']}}
        self.program=program
        self.packet=packet
        self.formula=formula
        self.report=summary(basis)
        self.population=_population_evidence(original,basis,self.report['examples'])
        if not self.packet['main_input']['complete']:
            self.packet={**self.packet,'main_input':review_input(original,basis,self.report['examples'])}
        self.state['award_analysis']=json.loads(json.dumps(self.report,ensure_ascii=False,default=str))
        self.event('scope_mapping',True,{'mode':goal['mode'],'reason':goal['reason'],'outputs':goal['outputs']})
        self.event('reference_mapping',True,stats)
        self.event('project_policy',True,{'metrics':basis['metric_fields'],'arithmetic_checks':basis['checks']['arithmetic_checks']})
        self.event('coefficient_policy',True,{'outputs':formula['outputs'],'evidence':refs,'digits':formula['digits']})
        self.event('hold_policy',True,{'mode':goal['mode'],'funding_checks':basis['checks']['funding_checks']})
        from bonus_agent.award_report import COMPONENT_ROUNDING,detail_columns,direct_delivery,direct_population
        self.delivery={'key_columns':binding['keys'],'key_labels':[inputs.datasets[binding['main']].fields[k]['label'] for k in binding['keys']],
            'components':list(basis['components']),'workbook_totals':list(basis['totals']),
            'separate_grand_total':'奖金合计','details':detail_columns(parts,basis)[0],
            'personal':goal['mode']=='direct','detail_sheet':'计算明细','detail_grain':goal.get('grain','row')}
        if 'grouping' in parts:
            self.delivery['grouping']=parts['grouping']
        if self.delivery['personal'] or len(basis['components'])>1:
            self.delivery['component_reconciliation']=COMPONENT_ROUNDING
        self.delivery['execution']='仅核算并生成报表，不执行付款或资金划转。'
        if self.delivery['personal']:
            self.source_population=direct_population(program,basis,formula)
            self.delivery['after_confirmation']=direct_delivery(formula,source_population=self.source_population)
        else:
            self.delivery['after_confirmation']={'人员汇总':False,'结案':'仅交付汇总和计算明细，确认后不再核算或列出每人金额。'}
        coverage={**overview,'answers':ev.answers,'chosen':task,'used_tables':list(binding['bindings']),
                  'actual_delivery':self.delivery}
        if additions:=_addition_checks(program,basis,formula):
            coverage['addition_checks']=additions
        self._review('award/coverage',coverage,
            '按最终交付要求核对 actual_delivery.after_confirmation。要求确认后出个人表却计划直接结案，或明确只要奖金包却生成个人表，均退回 goal。原文互相矛盾且无有效答复时提问。'
            '先核对本批答复和明确的交付边界，区分应计金额、当期发放和后续分配。若确实没有说明且影响本期，先提问要计算哪一种，并用同一笔金额举例，不能直接要求用户证明不涉及某种情况。按actual_delivery的实际汇总表头、明细和归属层级核对交付范围。chosen.outputs仅列独立金额组成，程序在workbook_totals另列合计。只检查规则、必要数据表和交付内容有无实质遗漏，费率和公式由后续审核。指出具体漏项编号。','goal')
        return program,basis,{},inputs,{}

    def build_basis(self):
        while True:
            try:return self._compile()
            except Replan:continue

    def review(self,node,basis,settlement=None):
        try:
            if settlement is None:
                checks=basis['checks']
                require(checks['funding_checks']==checks['projects']==len(basis['projects'])
                        and basis['totals']['奖金合计']==basis['pool']
                        and sum(basis['components'].values(),Decimal(0))+checks['component_rounding']==basis['pool'],
                        '逐笔资金核验数量或组成项与奖金合计不一致，不能发起总额复核。')
                if self._previous_basis and fingerprint(basis)!=self._previous_basis:
                    self._previous_reviews.pop('basis_review',None)
                data={**self.packet,'formula':self.formula,'trial':self.report,'actual_delivery':self.delivery,
                      'population':self.population}
                self._review(node,data,'先将 question_context 中的每个原题与实际答复、公式分支逐一对照。仅引用答复编号不代表实现了条件。根据原题构造一个触发例外的小例子，核对各项金额，遗漏须退回 formula。再从所附原表和规则复算关键样本，检查筛选、连接、例外和金额。逐项核对计算输出是否与原文要求的每一项对应，不得漏算或重复相加。trial.totals包含程序另行计算的奖金合计，outputs只列可相加的分项。主键定义在binding。'+LANGUAGE,'formula')
            elif self.goal['mode']=='summary':
                # No new financial decision after approval. The independent coverage
                # and basis reviews remain mandatory. Verify the final projection locally.
                from bonus_agent.award_report import reconcile_summary
                self.state['receipts'].pop(node,None)
                receipt=reconcile_summary(self.state,basis,settlement)
                self.state['receipts'][node]=receipt
                self.event(node,True,receipt)
            else:
                from bonus_agent.award_report import direct_delivery,reconcile_direct
                checked=reconcile_direct(self.state,self.program,basis,settlement)
                delivery={**self.delivery,'after_confirmation':direct_delivery(
                    self.formula,source_population=self.source_population,settlement=settlement)}
                data={'goal':self.goal,'period':self.ev.period,'answers':self.ev.answers,'rules':self.packet['rules'],'actual_delivery':delivery,
                      'formula':self.formula,'confirmed':checked['verified_totals'],'reconciliation':checked,
                      'result':_direct_review_data(settlement,self.state.get('recipient_overrides',()))}
                self._review(node,data,'只复核已确认金额与人员归属、舍入及对账。confirmed 含分项和单独合计，合计不再分配。'
                    '程序已逐笔核对原件、人员修订和精确金额。row_examples 为抽样，complete_people=false 时 people 也仅为抽样，不可用样本加总。'
                    '核对全量 allocated + pending + residual 是否等于已确认合计。按人累计原值后再舍入，尾差不转加个人。不要重新编制已确认的公式。','formula')
        except Replan:
            return 'project_policy'
        return None

    def build_roster(self,basis,overrides):
        from bonus_agent.award_report import settle
        result=settle(self.program,basis,self.formula,overrides)
        self.state['specs']['roster']={'mode':self.goal['mode'],'person':self.formula.get('person')}
        self.state['adaptive_roster_contract']={'native':VERSION,'spec':self.state['specs']['roster']}
        self.event('roster',True,{'mode':self.goal['mode'],'outputs':self.goal['outputs'],'checks':result['checks']})
        return self.program,basis,result

    def workbook(self,path,basis,settlement):
        from bonus_agent.award_report import workbook
        if settlement is not None and self.goal['mode']=='direct':
            receipt=self.state['receipts'].get('settlement_review',{})
            proof=receipt.get('direct_reconciliation',{})
            require(deep_receipt(receipt) and proof.get('settlement_digest')==fingerprint(settlement)
                    and self.state['basis_digest']==fingerprint(basis),
                    '人员核对后金额或归属已改变。请重新核对本版金额，未发布报表。',owner='export')
        return workbook(path,self.ev,self.state,basis,settlement,program=self.program)
