"""One evidence-based failure taxonomy for the compiler, model and finance UI.

The original program diagnostic remains the authority. An observation of
an unmatched query, null value or rejected check is not proof that a source
file is wrong. The short recovery instructions never supply a financial
default, change a formula, or authorize a business decision.
"""
from __future__ import annotations

import json
import re


def _show(value, limit=140):
    if value is None:return '空值'
    if type(value) is bool:return '是' if value else '否'
    if isinstance(value,(list,dict)):
        text=json.dumps(value,ensure_ascii=False,default=str)
    else:text=str(value)
    return text if len(text)<=limit else text[:limit]+'…'


def _pairs(values, limit=4):
    if not isinstance(values,dict):return ''
    return '；'.join(f'{k}={_show(v)}' for k,v in list(values.items())[:limit])


def failure_code(diagnostic):
    d=diagnostic.get('details') or {};text=str(diagnostic.get('identified',''));kind=diagnostic.get('kind','')
    if d.get('review_protocol'):return 'review_protocol'
    if isinstance(d.get('failure_code'),str) and d['failure_code']:return d['failure_code']
    if d.get('uncompiled_plan_dependencies'):return 'planned_dependency'
    if d.get('record_scope_replan'):return 'record_scope'
    if d.get('operator') and 'received_arguments' in d:return 'operator_arity'
    if '完整中间值' in text or '同一实际中间量' in text:return 'named_intermediate_formula'
    if re.search(r'完整(?:双分支|互补条件)|两个互补分支|两个金额分支|实际IF的两个|条件公式.*原文分支',text):return 'paired_formula'
    if '有资格者使用算式、无资格者为0' in text:return 'eligibility_zero_branch'
    if d.get('unknown_refs') and d.get('group_id'):return 'plan_unresolved_ref'
    if 'Excel' in text and '回读不一致' in text:return 'report_readback'
    if '没有可用匹配行' in text or '没有可计算的明细行' in text:return 'lookup_empty'
    if '关联键含空值' in text:return 'lookup_key_null'
    if '匹配到空值' in text:return 'lookup_value_null'
    if '必需字段为空' in text:return 'raw_required_null'
    if '不能按' in text and '转换' in text and kind=='data':return 'raw_type'
    if '分母为零' in text:return 'zero_denominator'
    if re.search(r'需要数字.*(?:None|空值)',text):return 'numeric_null'
    if '未授权负基数' in text:return 'negative_base_policy'
    if '低于第一档' in text:return 'tier_below_first'
    if kind=='duplicate':return 'lookup_duplicate'
    if kind=='check':return 'check_failed'
    if kind=='balance' or '资金去向不闭合' in text:return 'funding_balance'
    if '实际计算树不同' in text or '未绑定符号' in text:return 'formula_mismatch'
    if '参数必须指向' in text or '参数' in text and re.search(r'不在精确引用|实际出处|缺少来源|缺少实际原文ID|来源.*不存在',text):return 'parameter_source'
    if re.search(r'field 引用不存在|不属于当前作用域|字段.*不在行级作用域|聚合表达式.*缺字段.*match',text):return 'field_scope'
    if '使用未支持的运算' in text or '未支持的聚合' in text or kind=='unsupported':return 'unsupported_operator'
    if '有效规则尚未进入任何执行组件' in text:return 'rule_coverage'
    if '指标组' in text and re.search(r'引用|缺少|遗漏|漏掉|重复|本阶段|声明',text):return 'rule_ownership'
    if d.get('preflight_residual_funding') or d.get('ownership_candidates') and d.get('local_attempts_exhausted'):return 'rule_ownership'
    if kind=='material':return 'material_unreadable'
    if kind=='arithmetic':return 'arithmetic'
    if kind=='binding':return 'binding'
    if kind=='coverage':return 'rule_coverage'
    if kind=='contract':return 'contract'
    return 'other'


def describe_adaptive_failure(diagnostic):
    """Produce bounded plain-language facts, cause and program repair steps.

    No inferred missing row count or policy is manufactured for old logs.
    `category=program` means the generated contract/check needs attention,
    not that a specific business answer has been established.
    """
    d=diagnostic.get('details') or {};text=str(diagnostic.get('identified','')).strip()
    code=failure_code(diagnostic);kind=diagnostic.get('kind','');facts=[]
    category='program' if kind in ('contract','coverage','binding','unsupported','check','balance','arithmetic') else 'data'
    title='核算未通过检查。还需要核对实际规则与程序执行方式，不能直接认定材料有错。'
    cause='当前步骤产生了不符合验收条件的结果或定义。'
    problem=text or '该步骤尚未取得通过回执。';example=''
    steps=['先核对当前实际原文、字段及计算依赖。','只修改有实际反例的责任合同，再运行全部受影响对象的检查。']
    if code=='award_repair_exhausted':
        category='program'
        failed=d.get('cause') if isinstance(d.get('cause'),dict) else {}
        stage=d.get('stage_label') or '当前步骤'
        title=f'“{stage}”没能通过检查，已停止重复尝试。'
        cause='程序连续修改后仍未通过验证，目前没有证据说明需要改动业务材料。'
        problem=_show(failed.get('identified') or failed.get('reason') or text,500)
        facts.append(f'这一步已纠正 {d.get("attempts",0)} 次，同一方案被退回 {d.get("repeats",0)} 次。')
        if diagnostic.get('location'):facts.append('原表位置为 '+_show(diagnostic['location'],180))
        steps=['保留已核对的步骤和本批答复，按最后一个失败原因修改取数或公式。','重新试算并独立核对，确认金额之前不会生成正式结果。']
    elif code in ('award_scope_shard_proof','award_scope_unit_too_large','award_scope_mixed_group'):
        title='实际制度规则组尚未取得完整、相互一致的适用范围证据。'
        cause=text;problem='不能因为原文太长或分段结论不同，就省略规则、删掉表格行或把另一奖项纳入本奖。'
        if d.get('actual_unit'):facts.append('实际原文单元：'+_show(d['actual_unit']))
        for v in d.get('actual_scope_conflicts',[])[:3]:facts.append('实际原文与适用关系：'+_show(v,300))
        example='例如一张300行制度表，第300行的特殊系数仍属于完整规则；每段读取后必须核对整表适用范围。'
        steps=['程序按真实原文位置和连续规则边界拆分，逐片独立审核，再核对完整组覆盖和适用关系。','若单条原文确实不可分割且超限，提供保留完整业务关系的可读取原件；若混合奖项不能分离，按实际矛盾原文确认范围。']
    elif code=='resolved_image_inventory':
        title='图片用途已经确认为有效，本步骤不应再次要求确认。'
        cause=text;problem='图像确认属于程序持有的真实来源授权，不是模型需要重新决定的业务规则。'
        steps=['按程序已经核验的原件位置、实际图片指纹和本批真实答复处理。','材料盘点只需登记仍未解决的实际内容；已确认排除的图像保留追溯，不生成新的待确认问题。']
    elif code=='effective_repair_conflict':
        title='审核要求的修改在程序检查后没有生效。'
        cause=text
        problem='同一项修改已经尝试过，程序检查后的内容仍和审核要求不同。'
        conflicts = d.get('effective_repair_conflicts', [])
        for v in conflicts[:4]:
            facts.append('实际字段 '+_show(v.get('path'),150)+'：原值 '+_show(v.get('before'),180)+'；要求 '+_show(v.get('requested'),180)+'；实际生效 '+_show(v.get('effective'),180))
        if conflicts:
            first = conflicts[0]
            path = first.get('path') or []
            requested = _show(first.get('requested'), 160)
            effective = _show(first.get('effective'), 160)
            if path[-1:] == ['formula']:
                example = f'审核要求采用「{requested}」，程序核对原文后得到的是「{effective}」。需要核对两种写法实际参与运算的项目和顺序。'
            elif path[:1] == ['assignments'] and path[-1:] == ['effect']:
                from bonus_agent.adaptive_rules import RULE_EFFECT_BOUNDARIES
                label = RULE_EFFECT_BOUNDARIES.get(requested, {}).get('effect', requested)
                result = '程序检查后未保留这项分类' if first.get('effective') == {'missing': True} else f'程序检查后的分类是「{effective}」'
                example = f'审核要求把这条规则归入「{label}」，{result}。'
            elif path:
                example = f'审核要求改成「{requested}」，程序检查后得到「{effective}」。'
        if resolved:=(d.get('repair_plan') or {}).get('source_audit_reconciliations'):
            problem='程序已经返回原文审核步骤重新阅读实际证据，并尝试更新该规则；后续独立核验仍没有消除冲突。'
            for v in resolved[:3]:facts.append('已实际重新核对原文 '+_show(v.get('unit'))+'：先前 '+_show(v.get('previous'))+'，要求 '+_show(v.get('requested'))+'，重新核对后 '+_show(v.get('rechecked'))+'；依据 '+_show(v.get('reason'),200))
        steps=['核对实际原文及规范化证据，确认请求修订和生效值哪一个才正确。','真实合同、材料或权威答复发生有效变化后重新核验责任节点；没有新证据不重复发送同一反例，也不自动确认金额。']
    elif code=='execution_version_changed':
        title='核算开始后程序版本或模型配置发生变化，本轮没有发布新的正式结果。'
        cause=text
        facts.append('发现变化的环节：'+_show(d.get('stage')))
        problem='旧版本的审核不能证明新版本计算正确；已经认可的历史结果仍是历史记录。'
        example='例如总额核对完后更换了分配程序，不能把旧的人员审核结果直接用来签发新版报表。'
        steps=['先使用已发布的固定版本运行，避免开发代码覆盖正在执行的程序。','从原案卷继续，程序按当前实际版本重新验收受影响的规则和计算；若总额合同改变，重新确认。']
    elif code=='award_scope_context_conflict':
        title='同一条制度在奖项范围和计算规则两次审核中被赋予不同用途。'
        cause=text;problem='已经找到实际规定，但尚未证明它属于本次奖项，不能把背景文字直接当计算公式。'
        facts.extend('实际原文：'+_show(x.get('actual_obligations'),300) for x in d.get('scope_conflicts',[])[:3])
        example='例如同一文件有甲奖与乙奖，乙奖乘20%不能直接用于甲奖。'
        steps=['程序回到发生冲突的真实原文组，重新独立确认本奖项、共同规则、其他奖项或纯背景。','若实际制度仍有歧义，请确认具体原文的适用对象；不得通过删除条款来通过校验。']
    elif code=='award_scope':
        title='本次选中的奖项还没有完成制度适用范围核对。';cause=text
        if d.get('target'):facts.append('本案选定奖项：'+_show(d['target']))
        if d.get('where'):facts.append('实际原件位置：'+_show(d['where'],300))
        if d.get('group'):facts.append('未通过的原件组：'+_show(d['group']))
        problem='只可以按本次奖项及真实共同适用的条款算钱，不能把其他奖项的金额表、提成公式或历史审批一起算入。'
        example='例如同一制度有首单奖励和销售提成；本次只算首单奖励时，销售提成比例不应增加首单的奖金。'
        steps=['重新核对所选奖项、实际原文位置及全部共同条件，确定遗漏或不适用的规则。','由独立深度审核确认完整范围。不同奖项写在同一不可分割的规则表时，先明确适用范围或提供单奖项规则表，不猜测金额。']
    elif code=='primary_grain_evidence':
        category='program';title='程序尚未把核算对象的判断绑定到原件的真实段落。';cause='模型引用了不存在的原文段落，或把几段文字拼成了一句；不是材料缺失。'
        if d.get('unit'):facts.append('实际原文单元：'+str(d['unit']))
        if d.get('span') is not None:facts.append('当前引用段号：'+str(d['span'])+'；实际可选段号：'+_show(d.get('actual_spans')))
        if d.get('quote'):facts.append('本次未核对上的引文：'+_show(d['quote'],300))
        problem='应先区分员工自己计奖，还是订单/项目先计奖再分给员工；不能让错误引用决定核算对象。'
        example='例如“每人独立计奖”与“每笔订单先算金额再汇总到员工”是两种不同链路。程序需重新选实际段号，不需要财务编写公式。'
        steps=['直接从原件取真实段落坐标，重新独立审核对象及归属方式。','只有真实规则冲突、确需业务选择才向用户提问。']
    elif code=='verified_rule_route_conflict':
        category='program';title='审核与程序对实际原文的执行责任存在冲突。不是材料缺失，也不是金额已经计算错误。'
        kinds={item.get('proof',{}).get('route_kind') for item in d.get('verified_route_reconciliation',[])}
        if 'derived_classification_producer' in kinds:
            cause='原文明确了由实际日期、期限等判定项目类别，程序与审核对内部计算责任名称产生冲突；不是缺少业务数据。'
            problem='核对真实原文的类别、期限和适用对象，以及分类结果是否进入相应费率；不能仅凭内部“校验”与“调整”的称呼要求重复修订。'
            example='例如某项目满规定期限从新项目转老项目，程序应先生成真实类别，再用对应费率算提成。分类标签本身不是扣款或乘数。'
            steps=['按真实原文重验分类责任与实际条件，不更改原文或人为指定费率。','对确有不同分类或费率的实际对象复算；真正有歧义时列明原文和金额影响，请财务确认。']
        elif kinds.intersection({'primary_funding_action','closed_debt_membership_predicate'}):
            cause='程序的原文路由与独立审核建议不一致。两次核对仍互相覆盖，需重新核实程序的原文识别是否准确，不能预先认定任一方正确。'
            problem='需要区分真正改变金额的资金动作、用于判断的状态条件、以及只约束文件适用范围或解释的说明。程序未将冲突修订认作通过。'
            example='例如“本说明只补充舍入时点，其他冻结规则不变”只是口径边界；“项目未回款时冻结本期提成”才是实际资金动作。查名单得到真假也不是再次扣款。'
            steps=['核对下列实际原文、语法主语、动作及作用范围；判断是程序误分类还是审核误解。','只在有真实新证据或程序修正后复核该原文；原有正确金额与规则不因标签冲突被改写。']
        else:
            cause='审核要求改变已有角色份额的归属阶段或动作标签，程序按原文保持总额确认后的归属。两次独立核对尚未达成一致，不能继续重复覆盖同一字段。'
            problem='需要区分已有奖金份额的接收方和主对象金额的扣减。程序保留实际规则和审核异议，未将冲突修订认作通过。'
            example='例如总额已确认1000元，缺位角色占250元：250元归组织奖金包、其余750元归其他接收方，仍合计1000元，而不是把项目奖金减为750元。'
            steps=['核对原文实际条件、转移的份额范围和接收去向，统一审核与执行阶段。','只在新的有效证据或程序修订后重新独立审核；若金额范围改变，再按责任节点复算并重新确认。']
        for item in d.get('verified_route_reconciliation',[])[:4]:
            facts.append(f'《{item.get("file")}》{item.get("where")}：{item.get("quote")}；审核建议 {_pairs(item.get("requested"))}；实际生效 {_pairs(item.get("effective"))}')
    elif code=='source_constant_binding':
        category='program';title='程序生成的数据字段没有引用实际原件，不需要财务补写技术参数。'
        cause='模型把直接填写的文字/数值当成数据源定位，但当前取数接口需要真正的单元格坐标或规则原文。'
        facts.append(f'工作表 {d.get("source_sheet")}，表头第 {d.get("actual_header_row")} 行，来源视图 {d.get("source_view")}，字段 {d.get("field")}：提交 {_show(d.get("actual_constant"))}。')
        if d.get('actual_physical_headers'):facts.append('实际相关列：'+_pairs(d['actual_physical_headers']))
        problem='先核实该字段是否已经存在于完整的已绑定原件；若需要新增，必须绑定实际表头、单元格或连续原文。不能猜常量，更不能重复展开同一行造成重复分配。'
        example='例如名单原件已经有“设计组”一列姓名，不能再虚构一个“设计组”常量同时把同一名单展开两次；应直接复用已核验的实际列或真正的源坐标。'
        steps=['只重验出错的数据源、字段与当前实际需求，保留已确认资金。','完整通过真实取数、唯一性和人员份额的独立审核后再计算下游金额。']
    elif code=='recipient_text_priority_conflict':
        category='material';title='实际名单的姓名列与文字比例存在冲突，需要确认真正应分给谁。'
        actual=d.get('actual_recipient_conflict',{});proof=actual.get('actual_evidence',{})
        cause='当前同一角色的两类实际姓名来源不一致，或多人没有明确份额，而原文没有明确本批处理口径。'
        for row in proof.get('actual_conflict_examples',[])[:3]:facts.append(f'{row.get("source")}：姓名列 {_show(row.get("actual_names"))}；比例文字 {_show(row.get("actual_share_text"))}。')
        problem='不能把旧批名单优先级当成本批新规则；具体人员和份额必须以用户确认或修正的原件为准。'
        example='例如角色有100元，姓名列为甲、乙，而比例文字为甲50%、丙50%；若不确认真正名单，就不知道另一半归乙还是丙。'
        steps=['核对当前原件具体行和列，确认真实生效的名单/比例规则或补正名单。','重新绑定该角色和逐项目人员份额；上游已确认总额保持不变，人员结果重新独立核验。']
    elif code=='review_thinking_required':
        category='program';title='独立审核尚未获得经过深度思考的结论。';cause=text
        problem='本次核验不能用普通模型回复、程序匹配结果或旧审核代替真实深度审核。'
        if d.get('actual_model'):facts.append('当前审核模型：'+str(d['actual_model']))
        steps=['保留已核算数据、公式和已确认金额，启用配置中具备实际思考能力的独立审核模型。','从当前审核节点续跑，使用真实证据重新审核；审核通过后才继续下游，不重新编制无关节点。']
    elif code=='direct_primary_population':
        category='program';title='制度要求保留的本期员工没有全部进入核算。';cause='把计奖资格或是否有奖励记录当成了删除人员的条件，或者把不同人员合并。'
        facts.append('实际应核对人员行：'+_show(d.get('source_rows'))+'；已进入主集合：'+_show(d.get('population_rows'))+'；已计算对象：'+_show(d.get('calculated_people')))
        problem='应该先保留本期每名人员的真实编号，资格只控制应发金额，不能删除人员。'
        example='例如员工甲有奖励100元、员工乙不合格，底稿仍需两人，乙应发0元；重名也不能合并。'
        steps=['返回主集合和资格指标，恢复全部实际本期人员。','逐人核验资格、金额和唯一身份后再执行资金计算。']
    elif code=='direct_primary_funding':
        category='program';title='人员自己的计奖金额、真实扣抵和最终实发尚未正确区分。';cause=text
        if d.get('required_subject'):facts.append('原文要求汇总：'+str(d['required_subject']))
        if d.get('actual_funding'):facts.append('当前实际资金映射：'+_show(d['actual_funding'],400))
        problem='没有共享奖金池只代表金额归本人，不代表没有预发、扣款或舍入。必须按本批原文分别连接实际总额、扣抵、未舍入余额和实发。'
        example='例如计奖100元、已预发30元，实发70元；不能把100元称为本期实发，也不能把计奖总额改成70元。'
        steps=['核对实际原文的各金额定义及已编译指标。','用同一资金守恒和舍入检查重新逐人核验，不增加没有来源的扣款。']
    elif code=='group_aggregation_grain':
        category='program';title='把单笔/单项目金额错当成一整组金额。';cause='实际分组比当前主对象更大，正在查询的范围不正确。'
        if d.get('actual_quote'):facts.append('实际原文：'+_show(d['actual_quote'],500))
        facts.append('原文要求分组字段：'+_show(d.get('required_group_fields'))+'；当前核算对象键：'+_show(d.get('actual_primary_keys')))
        problem='要在本期符合条件的真实明细里，按原文各分组字段合计，再与同一分组、同一期间的预算或标准对应。'
        example=d.get('example') or '例如同组有60元和40元，应先合计100元再算达成率，不是各自除以整组预算。'
        steps=['重新绑定实际分组键、原始金额和同期间的预算/标准。','逐组复算并核验所有下游系数；不根据目标金额逆推。']
    elif code=='premature_final_metric':
        category='program';title='同一个最终实发金额被安排在两个计算阶段。';cause='上游已生成终点金额，后面的真实终点规则又需要同一指标，导致重复定义。'
        if d.get('current_metric'):facts.append('本次提前声明的实际指标：'+str(d['current_metric']))
        if d.get('actual_final_source'):facts.append('实际终点原文：'+_show(d['actual_final_source'],400))
        problem='中间应发原值与按规则舍入后的最终实发不是同一个步骤；应保留中间值，只在实际终点编译最终金额一次。'
        example='例如未舍入余额100.125元，最终到分为100.13元；不能在前一节点提前舍入，再在后一节点重新计算另一个“最终实发”。'
        steps=['按实际规则归属撤下上游重复指标，重编受影响的原值和终点合同。','重新核验同一实际公式、资金去向及个人金额，保留无关已通过结果。']
    elif code=='direct_terminal_rounding':
        category='program';title='原文要求只在最后实发舍入，但当前中间金额被提前舍入或末端舍入不正确。';cause=text
        facts.append('原文：'+_show(d.get('actual_source'),400)+'；要求位数：'+_show(d.get('required_digits')))
        if d.get('other_rounding_paths'):facts.append('提前舍入的实际指标位置：'+_show(d['other_rounding_paths'],300))
        problem='上游原值须按本批制度保留完整精度，真实最终支付才按规定舍入。无须再复制一个终点金额或整批合计。'
        example='例如先把10.235元舍入成10.24元再乘比例，可能和保留10.235元到最后才舍入得到不同结果。'
        steps=['重新核验实际终点及上游依赖，修正提前舍入或遗漏末端舍入的责任节点。','重新验证全部受影响的金额和资金闭合。']
    elif code=='report_record_count':
        category='program';title='报表要求的真实记录数还没有绑定到实际筛选后的明细集合。';cause=text
        if d.get('requested_field') or d.get('requested_fields'):facts.append('实际要求的输出字段：'+_show(d.get('requested_field') or d.get('requested_fields')))
        problem='金额合计不能代替记录数量。必须按同一实际对象、月份、身份及原文状态条件统计真正入选记录。'
        example='例如两条合格记录分别是60元、40元，合格金额100元、合格记录2条；不能按100元反推多少条。'
        steps=['核对真实过滤及匹配合同，复用已经独立审核的同一记录集合执行计数。','总额审批前生成要求的实际字段；没有来源证据时返回真实责任节点，不在报表中补造值。']
    elif code=='relationship_scope':
        category='program';title='关联完整性检查的期间与制度规定未对齐。';cause=text
        if d.get('actual_quotes'):facts.append('实际关联范围规则：'+_show(d['actual_quotes'],500))
        if d.get('conflicting_quotes'):facts.append('另有全期/历史要求：'+_show(d['conflicting_quotes'],500))
        problem='只允许把原文明确要求的本期身份关系校验限定到本期；历史明细仍应保留，本期真实缺失身份绝不能忽略。'
        example='例如本月员工表只包含11月名册，10月历史记录未匹配不能自动当本月缺失；11月记录未匹配则必须核对。'
        steps=['核对关联双方真实月份及身份键、原文校验范围。','程序纠正关系范围，不擅自删历史、不放过本期失配。']
    elif code=='rule_assignment_protocol':
        category='program';title='模型返回的规则责任字段和实际执行协议不一致。';cause=text
        if d.get('received'):facts.append('实际返回：'+_show(d['received']))
        problem='这是模型与程序之间的责任协议问题，并非财务口径缺失；须按实际原文的作用对象和动作重新定位。'
        example='例如“参数”是执行动作，不是核算对象。把它放错字段会导致程序找不到负责节点。'
        steps=['规范化已知等价字段，未知或矛盾声明重新独立审核。','仅重编受影响节点和依赖，不询问用户内部协议。']
    elif code in ('endpoint_policy_conflict','endpoint_policy_binding'):
        category='data' if d.get('actual_material_conflict') else 'program';title='真实制度的档位边界或当前执行的端点归属不一致。';cause=text
        if d.get('actual_quotes'):facts.append('实际冲突原文：'+_show(d['actual_quotes'],400))
        if d.get('actual_table'):facts.append('实际制度表：'+_show(d['actual_table']))
        problem='原表明确的上下界优先；原件没写且会改变金额时才需要用户确认。不能因为本批恰好没有边界值就认为正确。'
        example='例如档位为100以下、100以上，整好100元的归属需要真实比较符号或明确口径。'
        steps=['逐档读取真实上下界和比较符号，核验实际适用的共享端点。','有真实冲突时列出两段原文让用户决定；技术绑定问题自行更正。']
    elif code=='structured_source_proof_changed':
        category='program';title='已保存的取数证明与当前材料不再一致。';cause=text
        problem='来源内容或绑定方式变化后，原有匹配回执不能直接继承。'
        example='例如换了客户编号列后，即使最终合计一样，也需要重新逐项匹配。'
        steps=['重读实际有效原件和真实键，重新生成来源证据。','独立复核当前版本后才继续金额计算。']
    elif code=='paired_formula':
        category='program';title='同一金额的完整条件和两条原文公式未一起落实。';cause=text
        problem='应使用同一个实际条件源分别执行原文真/假分支；不能只计算其中一个分支，也不能假造另一个条件。'
        example='例如有欠款冻结全额，无欠款只扣风险金额；应核验同一条件和两种分支，而不是凭金额相似改公式。'
        steps=['核对两条真实条件、条件对应来源和原文算式。','对两类真实对象复算并验证实际资金去向。']
    elif code=='source_key_comparison':
        category='program';title='当前项目键没有完成全部真实参考表的匹配核验。';cause=text
        if d.get('actual_rule'):facts.append('本批原文：'+_show(d['actual_rule'],500))
        if d.get('subject'):facts.append('发生在：'+str(d['subject']))
        if d.get('matched'):facts.append('实际各候选列匹配数：'+_show(d['matched']))
        if d.get('missing_selected_examples'):facts.append('实际未匹配项目例子：'+_show(d['missing_selected_examples'],500))
        problem='原文记录的历史匹配数量只用于说明如何判断取数列，不是固定核算目标。需要重新计算当前实际键和每张参考表的完整匹配。'
        example='例如同一份订单有两列客户简称，甲列匹配8个、乙列匹配10个；程序必须用实际原件和当期范围检查，不能硬认历史10个项目。'
        steps=['已有正确字段时生成实际全量匹配凭证；有缺项时只修真实字段、范围或参考键。','不补造项目、不改变实际财务口径；仅有无法裁决的来源冲突才请财务确认。']
    elif code=='policy_source_index':
        category='data' if d.get('actual_material_conflict') else 'program';title='制度来源页或实际档位调用还没有闭合。';cause=text
        if d.get('actual_rule'):facts.append('原文：'+_show(d['actual_rule'],500))
        if d.get('declared'):facts.append('要求查找的实际页与类别：'+_show(d['declared']))
        if d.get('missing_actual_tables'):facts.append('尚未进入实际资金计算的表：'+_show(d['missing_actual_tables']))
        problem='找到制度页不等于已经正确使用制度。须核对真实页标题、费率坐标、类别及最终金额的调用关系。'
        example='例如两个地区的费率恰好相同，仍不能把甲地区的制度表误绑定为乙地区。'
        steps=['先核实原件页标题和参数表，再检查实际分类选择和资金公式。','保留所有现行原文要求的分支；不凭相同结果确认错误来源。']
    elif code=='recipient_source_authority':
        category='data' if d.get('actual_material_conflict') else 'program';title='实际人员取数来源与本批已经写明的名单原件不一致。';cause=text
        if d.get('required_file'):facts.append('规则指定：'+str(d['required_file']))
        if d.get('actual_sources'):facts.append('模型当前绑定：'+_show(d['actual_sources'],450))
        problem='历史工作表中的旧金额不能自动代替本期实际姓名和比例。'
        example='例如某份历史底稿的Q列是旧金额，本期业务名单Q列却是姓名加50%份额；必须读本期制度指定列。'
        steps=['只核对实际需要的项目键、姓名和原文份额字段，参考阶段不读取无关的旧人员金额。','按已有财务来源决定修正真实映射，再重新独立核验。']
    elif code=='source_disposition':
        category='program';title='还有材料的实际用途没有核对清楚。';cause=text
        if d.get('missing_sheets'):facts.append('尚未登记用途的实际工作表：'+_show(d['missing_sheets']))
        if d.get('sheet'):facts.append('当前待核对工作表：'+str(d['sheet']))
        problem='需要确定是真正缺少计算输入，还是同一业务已有当前权威来源、另一张表仅用于追溯。不能为通过而乱读旧报表，也不能把未使用资料直接忽略。'
        example='例如旧名单和库存表都有“金额”列，但不是同一个业务含义，不能互相代替。只有实际制度已指定本期名单且真实份额字段已经绑定，旧金额才可作为辅助资料。'
        steps=['程序先核对实际来源指向和同类真实字段；独立复核确认辅助用途。','如果该表还有独立业务义务，回到实际责任节点绑定；两份原件冲突且无法裁决时向用户明确说明。']
    elif code=='source_history_coverage':
        category='data' if d.get('actual_material_conflict') else 'program';title='月平均出货需要的历史资料还没有完整核对。';cause=text
        if d.get('actual_months'):facts.append('当前已核实月份：'+_show(d['actual_months']))
        if d.get('missing_months'):facts.append('尚未核实月份：'+_show(d['missing_months']))
        if d.get('observed_alternatives'):facts.append('实际发现的历史来源：'+_show(d['observed_alternatives'],600))
        problem='不能把只核算一个月误认为只需要这个月的数据，也不能把没有资料当作没有销售。'
        example='例如某客户1月出货100元、2月200元，2月平均出货为150元，而不是200元。'
        steps=['先核对真实历史表的月份、分组键和出货金额，并与当期实际交易逐组对账。','若原件确实缺少历史月份，请财务补材料或明确确认这些月份无应计算的记录；不重复猜测。']
    elif code=='source_binding_evidence':
        category='program';title='材料已经写明取数要求，但当前字段或关联的实际执行依据还没对齐。';cause=text
        if d.get('actual_source_rule'):facts.append('实际原文：'+_show(d['actual_source_rule'],500)+'。')
        demand=d.get('demand') or {}
        if demand.get('heading'):facts.append('要求核对的实际列名：'+str(demand['heading'])+'。')
        if 'actual_matches' in d:facts.append('当前实际物理列匹配：'+_show(d['actual_matches'],500)+'。')
        if 'actual_sources' in d:facts.append('当前各参考来源识别：'+_show(d['actual_sources'],500)+'。')
        problem='先区分有没有找到对应原始列、关联是否完整，还是前置节点已经做了但漏登记这条原文。不能据此要求你再提供同一份材料。'
        example='例如两个制度段落都要求取当月订单的分类列，实际是一项取数；该物理绑定通过后两条原文可共用凭证。若某个月却绑定到另一个列，不能仅补一个条款编号就通过。'
        steps=['回到实际负责读取原表的节点核对每个来源的物理列、期间、完整键和空值政策。','已有正确绑定时，只补真实原文执行凭证并重新复核；绑定错误时局部修订实际字段。保留其他已通过合同。','仅当原件确有多种会改变金额的来源或口径且无法由其他材料裁决时，询问财务。']
    elif code in ('source_assertion_mismatch','source_quality_contract'):
        category='data' if d.get('actual_material_conflict') else 'program'
        title='原文规定的输入数据结构、数量或质量检查没有全部通过。';cause=text
        if d.get('actual_source'):facts.append('原文：'+_show(d['actual_source'],500)+'。')
        if 'expected' in d or 'actual' in d:facts.append('说明要求：'+_show(d.get('expected'),300)+'；实际核对：'+_show(d.get('actual'),300)+'。')
        if d.get('missing_fields'):facts.append('实际需要的物理列尚未绑定：'+_show(d['missing_fields'],300)+'。')
        problem='需要区分原表与规则说明真的不一致，还是程序漏绑定/漏执行了原文对全部表的检查；不能凑数量或填默认值。'
        example='例如说明写6笔订单，原表实际上7笔；程序不得为了匹配说明而删掉第7笔。如果规定所有费率在0至1，则每张费率表都要执行检查，而不是只检查其中一列。'
        steps=['若原件数量、工作表或版本确实不一致，确认哪份材料正确并补正，保留真实记录。' if d.get('actual_material_conflict') else '程序按实际文件、字段、关联及真实规则重新校验源绑定；正确的已有约束共用真实执行凭证，不构造空检查。','只有全量输入和实际约束通过才能提交总额。']
    elif code=='source_number_format':
        category='data';title='这格的数字格式有歧义。';cause=text
        facts.append(f"单元格存的数是 {d.get('actual_raw')}，它的显示格式为「{d.get('actual_format')}」。")
        problem='同一个数字可能被放大或缩小，确认前先保留原表。'
        example='例如 5% 和 500% 对 1,000 元算出的金额分别是 50 元和 5,000 元。'
        steps=['核对出错位置，用明确的数字或百分比重新填写该格，再上传更正后的材料。']
    elif code=='physical_column_unit':
        category='data' if d.get('conflicting_headings') else 'program'
        title='明细列的单位需要核对。';cause=text
        facts.append(f"原值为 {d.get('actual_raw')}，对应表头为 {d.get('actual_heading')}。")
        problem=('同一列的不同表头说明互相冲突。' if d.get('conflicting_headings') else
                 '金额列和比例列的用途不同。' if d.get('incompatible_field') else
                 f"按表头应读成 {d.get('required_value')}，当前读成了 {d.get('actual_value')}。")
        example='例如表头写“奖金（万元）”，格子里写 5，金额是 50,000 元。换成“奖金（元）”，同一个 5 就是 5 元。'
        steps=['先对照原表核对单位和字段用途。只更正受影响的列，再复核引用这列的计算。']
    elif code=='physical_parameter_unit':
        category='program';title='参数的单位需要重新核对。';cause=text
        facts.append(f"原值为 {d.get('actual_raw')}，对应的表头为 {d.get('actual_heading')}。")
        problem='行列标题写了不同的单位，程序不能只选其中一个。' if d.get('conflicting_headings') else '同一个数字按不同单位读取，会算出不同的金额。'
        example='例如费率写 5，按百分比计算时 1,000 元能提 50 元，按千分比计算时只能提 5 元。'
        steps=['先核对具体的表格和单元格，再检查原文是否写明单位。无法消除的冲突需要确认。','更正后重新核对使用这个参数的公式。']
    elif code=='possible_double_scale':
        category='program';title='参数和公式可能重复换算单位。';cause=text
        if d.get('field')=='column_unit':title='明细列和筛选条件可能重复换算单位。'
        facts.append(f"取数项 {d.get('binding')} 的原表标题为 {d.get('actual_heading')}。")
        problem='原表要求改变读取单位，公式里又有相应的乘除，需要一起核对。'
        example='例如 5% 已读成 0.05，再除以 100 会变成 0.0005，1,000 元的提成会从 50 元变成 0.50 元。'
        steps=[d['action'] if d.get('action') else '核对原文和实际公式，检查单位换算次数。']
    elif code=='physical_band_pair':
        category='program';title='提成档位和费率没有对齐。';cause=text
        facts.append(f"档位「{d.get('actual_label')}」在 {d.get('label_source')}，取到的费率「{d.get('actual_raw')}」在 {d.get('rate_source')}。")
        problem='这两格属于不同档位，继续计算会套用别的费率。'
        example='例如 100 元以下是 5%，达到 100 元是 10%。若把两档费率互换，1,000 元就会少算 50 元。'
        steps=['按原表重新配对档位和费率。只有能唯一对齐所有单元格时才自动更正。','重新核对各档边界及受影响的金额。']
    elif code in ('role_unit_conflict','role_unit_binding','physical_rate_unit'):
        conflict=code=='role_unit_conflict';category='data' if conflict else 'program'
        title='制度角色份额的单位说明相互矛盾。' if conflict else '实际档位或费率表的明示单位与候选绑定不一致。' if code=='physical_rate_unit' else '角色份额的单位规则没有连接到实际费率。';cause=text
        if d.get('cell'):facts.append('实际制度表原格：'+_show(d['cell'],250)+'。')
        if d.get('row_header') or d.get('column_header'):facts.append('实际行标题：'+_show(d.get('row_header'))+'；列标题：'+_show(d.get('column_header'))+'。')
        if d.get('actual_policies'):facts.append('当前有效单位原文：'+_show(d['actual_policies'],600)+'。')
        if d.get('actual_heading'):facts.append('实际参数表头：'+_show(d['actual_heading'])+'；原值：'+_show(d.get('actual_raw'))+'。')
        if 'required_value' in d:facts.append('按真实单位应读取 '+_show(d['required_value'])+'；当前绑定读取 '+_show(d.get('actual_value'))+'。')
        problem='原件的明示单位不一致，需要明确哪一份正确。' if conflict else '档位门槛和被选取的费率/系数是两个不同单位，不能因为门槛是百分数就把普通倍数系数也除以100。' if code=='physical_rate_unit' else '同一个制度角色份额应按实际单位读取一次；不能另造转换参数、重复除以100或只登记一个规则编号。'
        example='例如原值25在百分数列表示0.25，0.25在小数比例列也表示0.25，而25元金额或25倍系数仍是原值。'
        steps=['由财务更正冲突的原件或正式单位规则，仅重验受影响的份额和人员金额。'] if conflict else ['回到实际制度费率来源，按原格、行列表头及适用的单位说明重建参数合同。','重新核对实际角色率、所有相关资金去向以及人员金额，确认没有重复换算。']
    elif code=='shared_rounding_source':
        category='program';title='同一原文规定了不同计算层的舍入位置，实际公式或中间归属还不完全一致。';cause=text
        if d.get('actual_source'):facts.append('原文：'+_show(d['actual_source'],450)+'。')
        for k,label in (('required_target','指定舍入金额'),('unexpected_metric','多余舍入指标'),('actual_digits','实际舍入位数'),('expected_digits','要求显示位数')):
            if k in d:facts.append(label+'：'+_show(d[k],200)+'。')
        problem='金额先舍入、汇总后舍入、显示两位小数是三件不同的事；错误的中间舍入会改变金额。'
        example='例如两笔1.005元，逐笔到分后合计2.02元，先合计后到分是2.01元。必须在原文规定的金额位置执行。'
        steps=['程序追溯实际使用ROUND的指标、位数和上下游依赖，保留所有其他中间原值，再按原文重新编译有错的指标。','如果上游金额发生变化，必须重新核算并提交新版本确认；如果只是人员层错误，则保留已确认基础金额。']
    elif code.startswith('record_detail_') or code=='outcome_explanation':
        category='program';title='材料要求逐条说明记录参与情况或人员最终金额原因，当前报表的真实计算证据没有通过检查。';cause=text
        if code=='record_detail_missing_query':
            problem='不能用人员汇总金额反推工单/质检等原始记录是否计入；需要找到实际已经执行的记录筛选和取值公式。'
            steps=['检查对应实际记录表、有效状态、实际主对象关联和已编译计算指标。若上游确实漏掉实际规则，由相应计算节点补全，并重新核验总额。','如果已有正确计算，只需绑定其实际查询与完整来源，不重算或猜测另一份结果。']
        elif code=='record_detail_grain':
            problem='记录唯一键或所属主对象与真实计算范围不一致，可能把两条不同记录合并，或把一条记录的多个实际上下文误当成一个值。'
            steps=['核对实际物理源坐标、记录唯一编号与当前主对象关联条件；记录含同名或相同金额并不代表同一条。','按真实业务粒度保留每条记录；确有多层关联时保留每个实际上下文的证据，不任选一个值。']
        elif code=='record_detail_anchor_scope':
            problem='报表使用的“是否计入”条件与实际奖金计算使用的记录不一致。金额可能已经算对，但明细会告诉你错误的参与情况。'
            if d.get('selected_metric') is not None:facts.append(f"报表当前按“{_show(d['selected_metric'],160)}”标记了 {d.get('selected_rows','未知')} 条参与记录；实际资金计算涉及 {d.get('actual_used_rows','未知')} 条。")
            if d.get('financial_queries'):facts.append('实际计奖查询及记录数量：'+_show(d['financial_queries'],600)+'。')
            example='例如，检查是否有不合法状态的记录和统计所有正常完成的记录是两个不同问题。一个合法且金额为0的工单也可能已参与计算，不能因为金额为0或没有发现异常就标成未计入。'
            steps=['先用已核算的真实记录筛选条件核对报表中的计入标记。已有正确计入查询时直接绑定该查询，不修改金额。','如果计数、质量分和金额的参与范围确实不同，应按原文明确各视图的范围，不把一个范围当成所有记录的共同口径。']
        elif code=='outcome_explanation':
            problem='人员实际最终金额已有计算依据，但零金额或受上限约束的说明尚未与实际执行分支一致。'
            steps=['只读取本次已核算的资格、金额、上限及实际舍入分支，生成实际原因。','不得为了生成说明修改已确认金额或编造排除理由。']
        else:
            problem='逐条记录标记、原始贡献或Excel回读与已冻结的实际查询证据不一致，不能发布遗漏或错误记录的工作簿。'
            steps=['从已核算公式和完整实际物理来源重放逐条标记及值，查明有差异的源行。','只处理真实差异；不把未计入的合法记录删掉，也不把实际零金额当成未计入。']
        for name,label in [('dataset','实际数据集'),('actual_source','实际来源'),('source','实际物理位置'),('objects','实际主对象'),('actual_record_output_rules','原文记录要求'),('actual_calculation_rules','实际计算规则')]:
            if d.get(name):facts.append(f'{label}：{_show(d[name],480)}。')
    elif code=='population_period_scope':
        category='program';title='选择了多个月份，但程序的当前筛选只保留了最后一个月。'
        cause=f"实际核算期间是 {d.get('actual_period','多月')}，当前公式却按 {d.get('last_month','最后一月')} 过滤主明细。"
        problem='即使后面的公式全部正确，前面漏掉的月份也不会参与奖金核算，导致总额少算。'
        if d.get('required_full_period_witness'):facts.append('材料的实际全期范围原文：'+_show(d['required_full_period_witness'],480)+'。')
        if d.get('explicit_last_month_witness'):facts.append('材料的实际末月范围原文：'+_show(d['explicit_last_month_witness'],480)+'。')
        steps=['先按当前实际材料核对纳入计算的期间；原文明确所有所选月份时，由程序改为完整期间筛选，其他剔除条件不变。','若原文确实只计算最后一个月或有冲突，再请财务确认范围；不要为了通过检查删掉其他真实业务条件。']
    elif code=='segment_history_source_conflict':
        category='program';title='多个制度区间计算历史平均时，使用的实际历史来源或筛选条件不一致。';cause=text
        problem='不能把新费率生效当作历史出货从零开始，也不能用现在的排除条件随意改写以前月份的实际范围。'
        facts.append('其他区间筛选：'+_show(d.get('other_filter'),360)+'；当前筛选：'+_show(d.get('actual_filter'),360)+'。')
        facts.append(f"当前读到历史明细 {d.get('actual_history_rows','未知')} 条，其他区间 {d.get('other_history_rows','未知')} 条。")
        steps=['先由程序核对同一份实际明细和适用月份、所有真实排除条件；属于相同历史规则时统一历史来源。','若制度确实改变以前/之后历史口径，请确认历史应该用原日期有效规则还是统一回顾口径，再重验受影响指标。不要反复点击重试原错误。']
    elif code in ('segment_person_program','segment_person_contract_conflict','segment_person_source_conflict'):
        category='program';title='各制度期间的项目金额已分开核算，人员最终发放还需要一次全期核对。'
        cause=text
        if code=='segment_person_source_conflict':
            problem='不同期间人员公式读到的人员名单、考核或预发来源不一致。直接选一份可能多扣或漏扣。'
            if d.get('actual_input_conflicts'):facts.append('实际不同的来源/字段：'+_show(d['actual_input_conflicts'],600)+'。')
        elif code=='segment_person_contract_conflict':
            problem='不同期间生成的人员计算合同或有效人员规则不是同一份，不能按其中任意一份累计计算。'
            if d.get('contract_difference'):facts.append('实际计算字段差异：'+_show(d['contract_difference'],520)+'。')
            if d.get('source_rule_difference'):facts.append('实际规则原文差异：'+_show(d['source_rule_difference'],520)+'。')
        else:
            problem='还不能从真实规则证明先按人员累计全部项目，再统一计算个人系数、抵扣和实发，还是需要各月分别计算。'
            if d.get('conflicting_scope'):facts.append('实际可能冲突的规则：'+_show(d['conflicting_scope'],600)+'。')
            if d.get('scope_evidence'):facts.append('已识别的全期累计原文：'+_show(d['scope_evidence'],600)+'。')
        steps=['不用反复重试项目总额；保留已经复核的各期间项目和归属明细。','如果实际原文已明确全期一次计算，程序只需统一人员计算合同和真实完整来源；不应要求财务编技术公式。','如果材料确实没有说明或互相冲突，请通过本期规则修订明确人员系数、封顶、预发抵扣是全期一次还是各月分别执行。例如两段归属分别100和80，同一笔预发30只应全期抵扣一次时为150元，分别抵扣会错误少发30元。']
    elif code.startswith('segment_'):
        category='program';title='多个制度生效期间已被分开核算，但存在需要全期统一处理的实际规则。'
        cause=text
        problem='不能用各区间已经舍入或抵扣的人员金额直接相加，也不能让某一版制度覆盖不适用的月份。'
        steps=['保留各实际区间已经核验的来源、公式和金额，只核对上述跨区间依赖或全期口径。','如属于跨月累计、全期人员封顶/抵扣等独立层级，需明确实际全期计算合同；没有依据前不发布错误汇总。']
    elif code=='empty_population':
        category='data';title='目前没有找到纳入本期核算的业务对象。'
        cause=f"主集合实际读取 {d.get('source_rows','未知')} 条，剔除 {d.get('excluded_rows','未知')} 条，符合条件的对象为 {d.get('actual_population',0)}。"
        problem='需要区分真实零业务、选错期间、关联/筛选错误和缺少原始资料，不能直接把奖金填为0。'
        steps=['先核对实际源表、期间、筛选条件和应提供的完整业务清单。','若材料明确本期没有符合条件的业务即为零，核验该规则和完整来源后输出零；否则请明确缺少的材料或真实业务口径。']
    elif code=='unverified_excel_formula':
        category='data';title='本次实际取数依赖一个 Excel 公式，程序还不能核对其真实结果。'
        cause=f"实际公式：{d.get('formula','未知')}；本地核验遇到：{d.get('why','当前算子不支持')}。"
        problem='已有单元格缓存不一定是当前输入和公式算出的值，直接读取可能使奖金不正确。'
        if d.get('actual_header'):facts.append('当前绑定列标题：'+_show(d['actual_header'])+'。')
        example='例如实际销售额来自原始销售列，而旁边的外部链接列只供参考，就不应读取外部链接；若业务规则确实必须使用该列，则必须有可核对的真实值。'
        steps=['先检查本指标是否确实依赖该单元格、原文是否指定另一份可读来源；无关公式不阻断本次计算。','确实必需且无法独立复算时，请提供核对过的值版原件或完整可读依赖。保留原件，不使用未知缓存。']
    elif code=='source_excel_error':
        category='data';title='本次实际读取的单元格是 Excel 错误值，不是普通金额。'
        cause=f"原件实际错误值：{d.get('actual_error','未知')}。";problem=text
        example='例如 #N/A 可能表示客户未匹配到，不能自动当成销售额为0。'
        steps=['核对实际需要的字段、来源和关联；若选错列，程序重新绑定正确原件。','若原规则确实要求这个值而原件显示错误，需要补正实际材料或确认原文明确的缺值处理规则。']
    elif code=='source_month_axis':
        category='program';title='实际列标题与当前绑定月份或数据时间粒度不一致。'
        cause=f"实际标题「{d.get('actual_heading','未知')}」，当前计算范围 {d.get('expected_period','未知')}"+(f"，列所属月份 {d['actual_month']}。" if d.get('actual_month') else '；列的独立月份尚不能确定。')
        problem='不能取8月预算却把它标成9月，也不能把累计金额当作单月金额。'
        example='例如8月预算100元、9月预算900元，计算9月达成率应使用900元；若制度要求比较8月，应独立绑定8月参考来源。'
        steps=['根据原件实际表头选择真实月份；多月宽表按实际列或原生月份轴展开。','累计、同期、跨年或其他比较指标必须保留真实时间粒度，不猜测日期或将过去值改名成本月。']
    elif code=='source_period_scope':
        category='program';title='程序尚不能证明提前排除的原始记录确实不属于实际核算范围。'
        cause=text;problem='本期项目范围与后续计算需要的历史范围可能不同；过早删掉历史会使平均值、达成率或累计奖金算错。'
        if d.get('actual_quotes'):facts.append('当前引用的实际原文：'+_show(d['actual_quotes'],400)+'。')
        if d.get('historical_quotes'):facts.append('还需保留的历史规则：'+_show(d['historical_quotes'],400)+'。')
        example='例如只发9月项目提成，但平均出货需要1–9月记录，不能因为只发9月就删掉1–8月历史。'
        steps=['先明确具体数据集是仅当期、年初至当期还是历史截至；必须引用实际适用的原文。','原文明确排除的源行先按真实日期筛选；仍有历史用途的来源保留并单独核验。']
    elif code=='source_rectangle_limit':
        category='material';title='表格实际非空内容分布过远，当前程序不能安全展开完整物理范围。'
        cause=f"实际最远位置第{d.get('rows','未知')}行、第{d.get('columns','未知')}列；非空格约{d.get('occupied_cells','未知')}个，完整地址数{d.get('workbook_rectangular_cells','未知')}超过容量{d.get('limit','未知')}。"
        problem='不能为了一次读取就忽略远端可能有效的数据，也不能让无意义的空白占用大量资源。'
        steps=['确认远端是否包含真实业务记录，保留完整原件。仅无实际内容的格式尾行会自动去除。','实际有效的数据量过大时，按原表的真实业务分区提供多个文件，保留列、记录身份和规则。']
    elif code in ('source_structure_unreadable','material_source_incomplete','publication_source_changed'):
        category='material';title='实际原件还有未核验内容，或发布前原件已发生变化。'
        cause=text;problem='程序不能证明当前使用的规则内容齐全且与本版审核一致。'
        for v in d.get('actual_sources',[])[:5]:
            facts.append(f'实际位置：{v.get("file","")}/{v.get("where","")}；{v.get("reason","")}')
        example='例如小截图里写有73%费率，虽然其他页面文字可读，也不能漏掉截图中的费率。'
        steps=['按列出的真实位置展开原件中的内容，提供清晰、可核对的制度文字或表格。','若确为不含业务内容的同一图片，核对原图后确认列出的实际位置；材料更新后按新证据重新核验。']
    elif code in ('source_file_read','source_parser_internal'):
        category='material' if code=='source_file_read' else 'program';title='尚未完成实际材料读取。'
        cause=text;problem='这一异常发生在文件解析阶段，还没有证明业务数值或者计算公式本身有错。'
        if d.get('file'):facts.append('实际文件：'+_show(d['file'])+'。')
        steps=['核对该原件能否正常打开、是否完整及其真实格式和编码；如文件正常，应定位具体解析实现而非要求修改业务金额。','保留已读取的原件及本轮实际错误类型；不重发无关模型请求，也不把未读内容当成空值。']
    elif code=='source_image_transcription':
        category='material';title='实际图像含义仍没有可核对的规则文字或表格。'
        cause=text;problem='已提问的图片用途不能替代真实规则内容；图片可能包含会改变费率或条件的信息。'
        steps=['若图像确为无规则装饰，核对原图后明确确认其用途。','若包含制度，需要提供清晰图像转写或原生文字/表格；新材料会重新核验，不反复询问同一个原件。']
    elif code=='context_budget':
        category='program';title='这个步骤要交给模型的内容太多，尚未发送这一次请求。'
        cause=f"预计输入 {d.get('estimated_input_tokens','未知')} tokens，配置允许 {d.get('input_limit','未知')}，并须预留输出空间。"
        problem='材料没有因此损坏，也不能据此认为规则有误；当前任务的上下文无法完整装入模型。'
        steps=['程序先按真实来源或已确认的依赖分解任务，分别复核后合并，保留全部规则。','如单个必要合同仍超限，缩小该节点处理范围或配置支持更大窗口的模型；不能截断规则继续算。']
    elif code in ('lookup_empty','lookup_key_null','lookup_value_null','numeric_null','zero_denominator','numeric_type','raw_required_null','raw_type'):
        category='data'
        title='这一步没有取得可以直接用于计算的数值。还不能据此判定材料缺失。'
        if code=='lookup_empty':
            reason=d.get('empty_reason')
            causes={'empty_source':'当前已绑定的参考数据没有一行可供查询。原始文件是否为空还需核对。',
                    'no_key_match':'程序按当前关联字段和取值查找，没有找到相同的记录。',
                    'filtered_out':'关联字段找到了记录，但当前期间或附加筛选将它们全部排除了。',
                    'all_values_null':'已找到符合关联及筛选的记录，但要参与计算的数值全部为空。'}
            cause=causes.get(reason,'本次查询没有返回可用的参考值；旧日志未记录关联命中、筛选和空值分别有多少，需核对那张实际表。')
            observations=(('source_row_count','已绑定记录','条'),('matched_before_filter','按关联找到','条'),
                          ('selected_row_count','筛选后','条'),('usable_value_count','可用数值','个'),('null_value_count','其中空值','个'))
            if actual_counts:=[f'{label} {d[k]} {unit}' for k,label,unit in observations if k in d and d[k] is not None]:
                facts.append('；'.join(actual_counts)+'。')
            if match:=_pairs(d.get('match_values')):facts.append('本次实际查找值：'+match+'。')
            problem='当前取数方式要求查不到数值时报错，因而没有继续完成该指标。'
        elif code=='lookup_key_null':
            cause='计算需要使用的关联条件里有空值，因此无法确定应该查哪条记录。'
            if match:=_pairs(d.get('match_values')):facts.append('实际关联值：'+match+'。')
            problem='关联身份或当前绑定字段需要核对，不能用随意补的编号代替。'
        elif code=='lookup_value_null':
            cause='关联已命中实际记录，但所取的值为空，而当前规则要求有值。'
            if match:=_pairs(d.get('match_values')):facts.append('实际关联值：'+match+'。')
            if d.get('null_value_rows'):facts.append('实际空值位置：'+'；'.join(map(str,d['null_value_rows'][:3]))+'。')
            problem='要区分原表真实空白与程序取错列，不能把空白自动改为零。'
        elif code in ('raw_required_null','raw_type'):
            cause='程序当前绑定的实际单元格为空，而该字段被定义为必须有值。' if code=='raw_required_null' else '当前绑定的单元格内容无法按已声明的数据类型或单位读取。'
            problem=text
        elif code=='zero_denominator':
            cause='计算比例或平均值时，除数实际等于零。'
            if 'numerator' in d:facts.append(f'实际分子 {_show(d["numerator"])}；分母 {_show(d.get("denominator"))}。')
            problem='直接相除没有合法结果，需要按真实规则区分无数据、确为零和正常值。'
        else:
            cause='公式需要数字，但实际取到的是空白或不能作为数字使用的值。'
            if 'actual_value' in d:facts.append('实际值：'+_show(d['actual_value'])+'。')
            problem='当前公式缺少正确的取值或适用条件。'
        steps=['先核对真实表头、关联值、统计粒度、期间及附加筛选；有匹配记录但空值与根本未匹配须分开。',
               '查原文是否已明确找不到、空值、零分母的处理方式；若已明确，执行实际分支，不随意补零、补行或修改真实金额。',
               '若引用的是其他阶段已有指标，直接使用已核验依赖；仍有实际材料缺项或金额口径冲突才向财务提出具体问题。']
    elif code=='lookup_duplicate':
        category='data';title='同一个查找条件得到多条记录，当前取数要求唯一值。'
        cause='当前定义把实际记录视为唯一对应，但同一关联键下有重复或不同数值。'
        if match:=_pairs(d.get('match_values')):facts.append('实际关联值：'+match+'。')
        if examples:=d.get('conflict_examples'):
            facts.extend(f"《{item['source']}》的取值为{_show(item['value'])}。" for item in examples)
            for rule in (d.get('reference_exclusion_evidence') or {}).get('possible_scope_rules', []):
                facts.append('原文写着“'+rule['quote']+'”。')
                for cell in rule['observations']:
                    facts.append(f"同一行的{cell['cell']}（{rule['header']}）为{cell['value']}。")
                facts.append(f"本次查到{rule['checked_rows']}行，其中{rule['zero_rows']}行的{rule['header']}为零。"
                             f"另外{rule['nonzero_rows']}行的查询结果共有{rule['distinct_values_on_nonzero_rows']}种。")
        else:
            if d.get('rows'):facts.append('实际记录位置：'+'；'.join(map(str,d['rows'][:3]))+'。')
            elif d.get('first') and d.get('second'):facts.append(f'实际重复位置：{d["first"]}；{d["second"]}。')
            if d.get('values'):facts.append('实际取值：'+'、'.join(_show(v) for v in d['values'][:3])+'。')
        problem='这可能是合法的多笔明细，也可能是重复录入；不能直接选第一行或强制相加。'
        steps=['按原文核对每行代表的业务对象及完整关联键。','真实明细保留并按已明确口径汇总；实际唯一表存在冲突才核对具体原始行及财务依据。']
        if d.get('reference_exclusion_evidence'):
            steps.insert(0,'先核对原文中的零值排除规则是否也适用于这张表，再检查筛选后的全部记录是否仍有冲突。')
    elif code in ('negative_base_policy','tier_below_first'):
        category='program';title='实际数值超出了当前设置的阶梯处理方式，不代表原始数据一定有错。'
        cause='当前阶梯定义没有允许实际出现的负基数。' if code=='negative_base_policy' else '实际数值低于制度表当前已绑定的第一档。'
        if 'actual_value' in d:facts.append('实际数值：'+_show(d['actual_value'])+'。')
        if 'first_boundary' in d:facts.append('第一档下界：'+_show(d['first_boundary'])+'。')
        problem='程序还没有按真实制度确定这个值的阶梯算法或适用档位。'
        steps=['核对原文负值、冲销、最小档和端点规则，而不是只看数值是否常见。','有明确制度时修正实际阶梯设置；不把负数归零、不编造下界或费率。']
    elif code=='check_failed':
        title='金额或指标未满足一项检查；先核对检查本身是否来自原文。'
        cause='程序执行了一个核验条件，但实际计算结果不满足该条件。'
        if re.search(r'不应为负|不得为负|不能为负|非负|负值|non_negative',text,re.I):
            problem='这里存在正负值限制检查。真实退货、冲销或扣减可能产生负金额，不能仅凭该检查判定负数错误。'
        else:problem='当前程序检查未通过：'+text
        actual={m.get('label',k):m.get('value') for k,m in (d.get('referenced_metrics') or {}).items() if isinstance(m,dict)}
        if actual:facts.append('检查涉及的实际值：'+_pairs(actual)+'。')
        steps=['把检查的每个条件与实际引用原文逐项核对；原文没有规定的限制不能当作业务错误。',
               '若实际规则确有约束，定位最先出现差异的依赖指标、分支和来源行；保留资金守恒及所有真实检查。']
    elif code=='funding_balance':
        category='program';title='金额去向没有全部对上，不能进入总额确认。'
        cause='总额与实际应发、扣减或其他去向的合计不一致。'
        if 'total' in d:facts.append(f'总额 {_show(d["total"])}；应发 {_show(d.get("payable"))}；差额 {_show(d.get("difference"))}。')
        problem='可能重复扣减或遗漏了资金去向，已保存实际计算反例。'
        steps=['按实际原文拆分总额、各独立扣减、条件冻结、剩余可分配及舍入差额。','只修正有证据的金额依赖，不按期望总额反推规则，不以补差放行。']
    elif code in ('funding_rounding_invariant','funding_rounding_source'):
        category='program';title='最终可分配或实发金额没有按实际余额和舍入规则计算，不能提交确认。'
        cause='程序把余额以外的金额变化当成舍入，或没有落实原文要求的舍入时点及精度。不是材料必然有错。'
        problem=text
        if 'payable' in d:facts.append('未舍入余额 '+_show(d['payable'])+'；当前分配 '+_show(d.get('allocated'))+'；按合同应得 '+_show(d.get('expected_allocation'))+'。')
        if 'required_precisions' in d:facts.append('实际规则要求位数：'+_show(d['required_precisions'])+'；当前舍入位数：'+_show(d.get('actual_precisions'))+'。')
        steps=['先核对真正的扣减后余额及原文舍入对象、时点、位数。','仅修正负责最终金额的公式；额外扣款、调整或补发必须登记为独立真实资金去向。','重新执行受影响的所有对象，核对实际余额与舍入结果；不能用尾差掩盖错付金额。']
    elif code in ('report_semantic_binding','report_output_missing','report_month_grain','report_month_balance','report_formula_unsupported','report_formula_mismatch'):
        category='program';problem=text
        if d.get('column'):facts.append('实际报表字段：'+_show(d['column'])+'。')
        if d.get('actual_source_quote'):facts.append('原文输出要求：'+_show(d['actual_source_quote'],500)+'。')
        if 'actual' in d or 'expected' in d:facts.append('当前绑定或数值：'+_show(d.get('actual'),240)+'；应有绑定或数值：'+_show(d.get('expected'),240)+'。')
        if d.get('actual_keys'):facts.append('当前已核算对象键：'+_show(d['actual_keys'],240)+'。')
        if code=='report_semantic_binding':
            title='核算报表列的业务含义没有对齐，不能仅凭金额存在就通过。'
            cause='报表可能把一个真实金额放进另一个计算阶段的列，而不是财务材料一定写错。'
            example='例如总额1000元，质检扣100元，欠款冻结900元；欠款前应发900元，最终分配才是0元。两列不能互换。'
        elif code.startswith('report_month'):
            title='按月汇总的实际月份或金额去向还未核验完整。'
            cause='月度报表需要每个已核算对象的真实所属月；跨月总额不能按比例猜拆或把全期人员舍入改为逐月舍入。'
            example='例如同一人两个月的未舍入归属都是0.005元，全期先合计再到分为0.01元，不能把两个月分别到分后相加成0.02元。'
        elif code.startswith('report_formula'):
            title='原文要求的Excel公式尚未正确生成或独立复算，不能用结果常量冒充公式。'
            cause='已核算的实际表达式还未被导出器等价翻译，或者真实Excel表达式与程序金额不一致。'
            if d.get('reason'):facts.append('具体无法导出的原因：'+_show(d['reason'],240)+'。')
            if d.get('formula'):facts.append('实际生成公式片段：'+_show(d['formula'],350)+'。')
            example='例如制度按业务类别选择不同阶梯，报表必须选择实际那张表，不能直接填入已有结果或默认选第一档。'
        else:
            title='输出要求尚未完整实现，不能将缺少的列或汇总只登记为已覆盖。'
            cause='程序没有把实际输出原文落实成报表结构和可检查的工件。'
        steps=['保留已核验的项目和人员金额及真实审批，先定位输出合同、真实字段和原文要求。','仅修复报表节点，重新导出后核验字段语义、月份覆盖及实际公式；禁止修改金额、省略公式或用整批合计掩盖报表错误。']
        if d.get('blocked_without_request'):steps.append('同一静态导出能力缺口不会通过反复调用模型解决；需支持实际表达式或取得明确的输出口径修订。')
    elif code in ('named_intermediate_formula','eligibility_zero_branch','plan_unresolved_ref','report_readback'):
        category='program'
        if code=='named_intermediate_formula':
            title='中间金额被提前扣减、封顶或四舍五入了。材料已明确计算顺序，不需要你重新决定口径。'
            cause='程序把后一步的金额处理放进了前一步独立指标。即使最后合计碰巧相同，中间值和核算底稿仍是错的。'
            example='例如制度先算折算金额1,200元，再按1,000元上限确定应发：中间值必须仍是1,200元，最终应发才是1,000元。'
            steps=['按原文把中间指标恢复为独立完整算式，后续节点再引用该原值进行扣减、封顶或舍入。','逐对象重验中间指标及最终金额；不只比较整批合计。']
        elif code=='eligibility_zero_branch':
            title='最终金额缺少制度明确的资格判断。';cause='程序依赖前面碰巧算出0，而没有真正执行无资格必须为0的条件。'
            example='例如某人没有资格，即使中间金额为100元，最终也必须为0元。'
            steps=['引用已经核验的资格判断，在实际金额公式中完整执行有资格与无资格两种情况，再逐人核对。']
        elif code=='plan_unresolved_ref':
            title='计算顺序尚未安排好，某些前置指标没有负责计算的节点。';cause='模型规划引用了当前尚无计算合同的名称。'
            facts.append('涉及分组：'+str(d['group_id'])+'；尚无实际结果的指标：'+_show(d['unknown_refs'],240)+'。')
            steps=['检查实际原文和已规划的其他节点；真实前置指标应先安排计算，已有结果直接复用，不能随意填值。']
        else:
            title='程序算出的值与生成的Excel回读值不一致。';cause='报表写入、单元格类型或公式缓存与刚才通过核算的实际值存在差别。'
            example='例如文字说明为空时，Excel可能回读为空白；但数值0和缺少金额不能互相替代。'
            steps=['核对上述实际对象、字段和文件回读值；修复报表表示或真实公式问题后重新生成并逐项回读。','未核验的报表不能作为最终结果交付，不要求财务重新确定计算口径。']
    elif code in ('rule_ownership','rule_coverage','semantic_rule_omission'):
        category='program';title='材料已有的规则还没有正确落实到计算流程，不需要你替程序编公式。'
        cause='当前任务没有覆盖全部实际条款，或把其他阶段负责的规则放到了这个阶段。'
        problem='当前规则仍缺少与实际取数、计算或归属的完整执行对应。'
        if code=='rule_coverage' and text and not text.startswith('有效规则尚未进入任何执行组件'):
            problem=text
        if code=='semantic_rule_omission':
            cause='实际原文已有会影响核算范围或金额的义务，但编制时漏掉或错误归为背景。'
            problem='必须保留独立按原文识别出的具体义务，并进入真实取数、公式或人员归属，而不能只登记一条引用。'
            missing=d.get('missing_source_spans') or d.get('missing_independent_obligations')
            if missing:facts.append('漏掉的实际原文：'+_show(missing,600)+'。')
        if code=='rule_ownership' and (d.get('ownership_candidates') or d.get('preflight_residual_funding')):
            cause='已经找到具体尚未落实的原文义务；当前计算责任需要重新核对，不是缺少业务定义的证明。'
        steps=['用当前原文核对它属于材料绑定、项目指标、系数、资金、人员还是纯输出，并识别已完成的依赖。','只重新编排真实剩余义务；不得把未执行规则改成背景或靠移除条款完成检查。','责任修正后重验受影响节点，保留无关已通过回执。']
    elif code in ('planned_dependency','record_scope','operator_arity','false_parameter_table_absence'):
        category='program';title='系统在安排或读取计算步骤时遇到了技术问题，不需要你补写规则。'
        if code=='planned_dependency':
            cause='这一步需要一个稍后才会计算的指标，程序正在调整执行顺序。';problem='已找到对应的前置任务，先完成它，再计算现在这一步。'
            example='比如资格要先知道用工系数，不能在系数还没算出来时判断资格。'
            steps=['按实际前置指标重排任务，保留已经通过的计算。']
        elif code=='record_scope':
            cause='一位员工或一个项目可能对应多条明细，程序误把每条明细各自的值当成一个固定值。';problem='应当先按每条实际明细计算，再把结果汇总到所属人员或项目。'
            example='比如同一员工有两张工单，难度系数可能分别为1和2；不能随便选一个系数代表两单。'
            steps=['只合并真实明细公式和它的汇总任务，在实际行内计算。']
        elif code=='operator_arity':
            cause='计算表达式的参数个数与程序实际支持的写法不一致。';problem=f'本次运算需要{_show(d.get("minimum_arguments"))}个参数，实际用了{_show(d.get("received_arguments"))}个。'
            example='比如“是否属于本期”只需要一个日期，核算期间程序已经知道，不必再填一次月份。' if d.get('operator')=='in_period' else '运算含义不变，只把参数按实际支持的形式填写。'
            steps=['程序按真实运算签名修正当前表达式，重新验算受影响结果。']
        else:
            p=d.get('actual_parameter_table',{});cause='系统已经读到了参数表，却把尚未编译的参数误判为材料未提供。';problem=f'实际材料《{p.get("file","当前文件")}》中的「{p.get("header","参数")}」表已有{_show(p.get("rows"))}条参数，不需要再提供。'
            steps=['撤回未答复的错误提问，从已读取的原始参数表继续。']
    elif code=='already_authorized_source_decision':
        category='program';title='这项业务口径在本期材料中已确认，系统不应再次询问你。'
        cause='识别到待确认的描述后，没有正确关联同一批已经生效的明确财务确认。'
        problem=text or '需要将待确认描述与实际有效确认原文关联后继续。'
        if d.get('actual_confirmation'):facts.append('实际确认依据：'+_show(d['actual_confirmation'],600)+'。')
        steps=['核对本批期间、确认文件和真实标记取值，采用已经明确的有效口径。','只重验引用这项确认的规则，不重新读取无关已核验原文；若确有两条相冲突的明确口径才询问。']
    elif code=='source_population_membership_mismatch':
        category='program';title='系统选出的核算记录与实际完整期间及排除规则不一致。'
        cause='候选筛选条件或文件源范围删掉了本应参与的真实记录，或保留了原文明确排除的记录；总金额内部对账相等也不能证明没有漏算。'
        problem=text or '实际主集合未与原件逐行闭合。'
        facts.append(f'程序独立核对遗漏 {d.get("missing_rows","未知")} 行、额外 {d.get("extra_rows","未知")} 行。')
        if d.get('first_missing_actual_rows'):facts.append('实际遗漏位置：'+_show(d['first_missing_actual_rows'],1000)+'。')
        example='例如核算1–9月，却把月份限制成9月，9月内部加总可以完全正确，但无法代表1–9月奖金。'
        steps=['按当前真实期间、全部原始明细及原文排除条件独立生成应参加集合。','仅在原件证明多余独立月份条件时自动修正；否则带实际遗漏行回责任绑定节点重编，再完整复核。']
    elif code in ('registered_confirmation_scope_missing','registered_confirmation_changed'):
        category='material';title='这份历史财务确认不是对所有部门、所有月份和所有新数据都有效。'
        cause='原说明把适用范围限定在登记时的组织、期间及实际文件版本。当前完整登记凭证缺失或与原件不同，不能直接套用。'
        problem=text or '需要核对本期正式确认的材料版本。'
        if d.get('actual_source'):facts.append('具体原文：'+_show(d['actual_source'],1000)+'。')
        example='例如原名单已确认甲占60%、乙占40%；新部门或新版名单写了其他比例，不能沿用旧确认。'
        steps=['核对当前所属组织、核算期间和实际材料是否选错。','有真实变化时提供针对当前原件的新财务规则；不可根据旧结果补比例。']
    elif code in ('unpivot_shape','review_facet_technical_question_repeated'):
        category='program';title='数据绑定或审核误把宽表的内部展开方式当成业务口径。'
        cause='程序应从实际表头识别月份等标签，再读取每列原始数值；模型不应另造解析协议，也不应让财务决定程序内部的长表或宽表存储方式。'
        problem=text or '实际宽表物理列与当前审核描述不一致。'
        example='例如预算表B列标题是1月收入，数值100元；展开成（1月，100元）并不会改变预算金额。'
        steps=['保留实际原件及已验证列，给独立审核提供当前实际转换后的标签。','只修正当前责任片段并重新校验；若确有某个月的原始数据缺失，再请财务补充。']
    elif code=='document_scope_authority_missing':
        category='material';title='上传的规则说明只适用于原期间，但案卷选择了不同的核算期间。'
        cause='文件自己限制了适用范围，当前材料没有证明这份具体规则可以用于本案。不能把旧说明的月份当成整个核算范围。'
        problem=text or '缺少本批有效的适用范围说明。'
        if d.get('actual_source'):facts.append('具体原文：'+_show(d['actual_source'],1000)+'。')
        steps=['核对案卷期间及上传规则是否正确。','若确实延伸旧规则，请补充实际当期适用说明和相应口径；材料更正后程序自行重新核验。']
    elif code=='physical_sheet_identity':
        category='program';title='系统把 Excel 标签页名称当成唯一来源编号，无法确定要读哪一个文件。'
        cause='多个 Excel 文件可以都有 Sheet1。执行合同必须引用当前材料清单里的唯一 S 编号，不是工作表原名，也不是表名大小写有误。'
        problem=text or '尚未唯一绑定实际物理来源。'
        if d.get('requested_sheet') is not None:facts.append('模型实际填写：'+_show(d['requested_sheet'])+'。')
        if d.get('compatible_physical_sources'):facts.append('真实可选来源：'+_show(d['compatible_physical_sources'],1000)+'。')
        example='例如订单.xlsx 的 Sheet1 是 S1，人员.xlsx 的 Sheet1 是 S2。把订单来源写成 Sheet1 不唯一；应写 S1，不能靠大小写猜。'
        steps=['按实际文件、表名、表头和列位置唯一恢复正确 S 编号。','只有一个匹配来源时程序自动规范化；有多个真实候选时回编制节点根据规则和实际字段重新绑定，再独立复核，不要求用户改 Excel 表名。']
    elif code=='progressive_amount_endpoint_not_decisive':
        category='program';title='这道端点选择题不会改变原文要求的分段累进奖金，不应先卡住核算。'
        cause='系统把在整档费率表中选择一个费率，与按区间金额分别计奖后相加，混成了同一件事。'
        problem=text or '实际材料已明确超额累进，未明确的共享边界不改变该累进金额。'
        example='例如前100元按5%，100元以上的超出部分按8%；正好100元时都是5元，不是100×8%=8元。'
        steps=['保留实际费率和未标明的端点，不填造财务口径，继续核对累进金额。','只有后续某条公式实际需要整档费率或类别，并且边界归属会改变真实结果，才重新询问。']
    elif code=='progressive_rate_endpoint_needed':
        category='program';title='某条公式在实际未明确的档位边界直接选择费率，可能改变金额。'
        cause='当前规则规定分段累进，但这条实际公式使用了整档查费率的方式；如果原文确实需要整档，则缺少相邻档位的明确端点归属。'
        problem=text or '同一实际观测值落在共享边界，两种整档费率不同。'
        if d.get('actual_boundary_evidence'):facts.append('实际档位来源：'+_show(d['actual_boundary_evidence'],700)+'。')
        example='例如基数正好100元，前档5%、后档8%。分段累进仍是5元，整档乘算则可能是5元或8元。'
        steps=['先核对该实际公式是否应使用分段金额；若是，自动修正公式并重新复算。','真实规则若要求整档费率，列出实际边界、费率和原文发起确认，不猜测端点。']
    elif code=='review_facet_no_progress':
        category='program';title='当前小段审核提供的修改没有使合同继续通过，系统已停止重复修改。'
        cause='同一个真实定义被反复改回旧版本，或者有限的有效修订之后仍有未解决的审核反例。'
        problem=text or '这个审核片段仍未取得完整通过结论，不能用其他片段的通过代替它。'
        if d.get('facet'):facts.append('待处理审核片段：'+_show(d['facet'])+'。')
        if d.get('actual_review'):facts.append('最新独立审核实际意见：'+_show(d['actual_review'],600)+'。')
        example='例如已经确认客户编号来自A列，但审核一直在A列与B列之间改回去。程序应对照原件确认真实列，而不是无限替换。'
        steps=['保留当前已校验合同和没有变化的实际片段回执。','只核查此片段的最新真实反例及依赖，修改后必须重新独立复核；不降低覆盖要求。']
    elif code=='typed_symbol_scope':
        category='program';title='程序把原始表的一列当成了主对象唯一标识；不是需要你补充材料。'
        field=d.get('raw_field_evidence') or {};actual=d.get('actual_symbol') or {};symbol=actual.get('key','未知')
        cause=f'当前计算使用“{symbol}”作为主键，但实际主键只有：{_show(d.get("actual_primary_keys",[]),240)}。'
        problem='必须按真实表的分组和关联范围取数。不能任意选择某行或增加主键来让公式通过。'
        if field.get('varying_objects'):facts.append(f'实际有 {field["varying_objects"]} 个主对象的这一列包含不同值。')
        if sample:=field.get('example'):
            facts.append('同一个实际对象：'+_pairs(sample.get('primary_key',{}))+'；原始记录：'+_show(sample.get('records',[]),650))
        example='例如同一张订单的两条明细分别写着客户简称和客户全称。订单编号相同，并不代表这两列可以任选一个；按订单合计与按客户名称匹配参考表是两种不同操作。'
        steps=['核对真实分组键与当前行、当前对象、全体有效记录的区别，按原文选择实际查询范围。','如果该字段已由实际每对象唯一性证明，可以引用现有指标；否则需要正确逐行匹配或汇总，重新通过程序校验后再独立复核。']
    elif code=='primary_grouping_fields':
        category='program';title='程序绑定的核算对象字段与材料写明的分组字段不一致。'
        cause='还不能证明哪些原始行应该归入同一个核算对象。'
        problem='原文要求字段：'+_show(d.get('declared_fields',[]),240)+'；程序实际使用：'+_show(d.get('actual_primary_keys',[]),240)+'。'
        if d.get('physical_matches'):facts.append('实际表头对应关系：'+_show(d['physical_matches'],600))
        example='例如规则要求按月份、客户、产品合并，而程序还加上销售员姓名，就可能把同一项目拆成多个。'
        steps=['逐列核对材料中的真实字段及重复表头位置，只修正不一致的物理绑定。','重新检查实际分组及全部下游金额；不得用期望项目数调整主键。']
    elif code=='source_semantic_coverage':
        category='program';title='规则整理过程中可能遗漏了真实原文的一部分；本次没有应用这一转换。'
        cause='同一段材料可能同时规定分组、公式、例外或来源适用范围，拆分后必须保留所有实际要求。'
        problem=text
        if d.get('missing_actual_spans'):facts.append('尚未完整保留的原文：'+_show(d['missing_actual_spans'],600))
        example='例如“按订单汇总，然后按地区费率计奖”，既规定了怎样合并订单明细，也规定了后续计算顺序；不能只留下其中一项。'
        steps=['回到实际原文检查遗漏的具体片段和计算责任，不删除原有业务要求。','规则、实际字段及全部受影响计算重新核验。']
    elif code in ('field_scope','parameter_source','unsupported_operator','formula_mismatch','contract','binding','review_protocol'):
        category='program';title='程序生成的计算或复核写法没有通过检查，不需要你替它修改技术内容。'
        if code=='field_scope':
            cause='程序使用了当前这一步不能直接读取的字段，或遗漏了取数的关联条件。'
            problem='缺的是正确的关联条件或字段作用范围，不等于原材料缺少该列。'
            steps=['核对实际当前数据集及字段列表，区分项目内明细、全部有效明细和参考表。','通过真实匹配条件引用已经绑定的列或上游指标，不重复创建同名字段。']
        elif code=='parameter_source':
            cause='编制的一个费率、系数或参数没有绑定到实际原始单元格或连续原文。'
            problem='该参数的出处尚未核对，不能把模型猜出的数值参与计算。'
            steps=['从本组实际规则、原生费率表及已登记参数核对真实出处。','同一参数优先复用已核验绑定；不能虚构坐标或重新转录已经绑定的制度表。']
            if d.get('actual_source_quote'):
                cause=f'材料原文写的是「{_show(d["actual_source_quote"],180)}」，当前程序尝试读取的值是 {_show(d.get("requested_value"))}，尚未通过数值及单位核对。'
                problem='材料已经读到了；问题出在本次参数引用或数值识别，不能据此要求你重新上传制度。'
                example='例如金额8.00元与8元数值相同，但8%或8万元并不是8元。程序要按完整原始数值和单位核对。'
            precision=re.search(r'所选参数 [\'\"]?([0-8])[\'\"]? 不在精确引用中',text)
            if precision and d.get('actual_source'):
                from bonus_agent.adaptive_rules import explicit_rounding_precisions
                if int(precision[1]) in explicit_rounding_precisions(str(d['actual_source'])):
                    cause='原文已用中文或数字写明舍入位数，当前程序未正确识别原文参数。'
                    problem=f'材料已明确舍入精度 {precision[1]} 位，不是财务缺少舍入规则。'
                    steps=['使用原文明确的舍入位数、舍入时点及适用金额。','核对该金额属于当前阶段还是后续汇总；不得用销售额或其他指标代替。']
        elif code=='unsupported_operator':
            cause='模型使用了计算引擎尚不能执行的表达式，或把实体关联、数据粒度等检查重复写成了公式。'
            problem='本次检查写法不受支持，尚未证明实际材料或金额存在错误。'
            steps=['先判断原文是否真正要求该检查，并核对程序已有的物理字段、粒度及关联证明。','有独立真实计算义务时使用受支持的运算；没有可表达的真实算子时明确需扩展，不能伪造通过。']
        elif code=='formula_mismatch':
            cause='当前计算表达式与原文完整算式不一致，可能漏了分支或把前后两层计算合并了。'
            problem='已记录实际原文算式与执行算式的具体差异。'
            steps=['按实际原文绑定每个符号、条件和完整金额名称，区分余额计算、冻结分支及最后舍入。','只修改错误表达式及依赖，重新运行逐对象计算和独立复核。']
        elif code=='review_protocol':
            cause='独立复核的回复或补丁没有符合当前已核对候选的结构。'
            problem='当前候选未取得有效独立复核结论；不能将无效补丁当成已执行修复。'
            steps=['保留实际候选及其本地检查状态，隔离被拒的旧补丁。','只复核当前候选的具体来源与反例，必要时进行一次有界的短协议重试，不重新编制无关合同。']
        else:
            cause='当前生成的数据绑定或计算定义不符合实际合同要求。'
            problem=text or '实际定义未通过校验。'
    elif code in ('review_disagreement','review_counterexample'):
        category='program';title='独立复核提出了具体差异，现有纠错还未解决这项争议。'
        cause='责任节点的重新计算或绑定仍未使程序与独立复核取得一致。'
        c=d.get('counterexample') or {}
        if c:
            facts.append('独立复核所指出的对象：'+_show(c.get('object'))+'；指标：'+_show(c.get('target'))+'。')
            facts.append('复核的实际当前值：'+_show(c.get('verified_actual',c.get('actual')))+'；建议核对值：'+_show(c.get('expected'))+'。')
            if c.get('quote'):facts.append('复核所引用的原文：'+_show(c['quote'])+'。')
        problem='这是尚未解决的复核意见，不代表建议金额已被程序证明正确。'
        steps=['核对具体反例的当前对象、取值、规则原文和全部计算依赖。','有真实计算错误才修改责任合同；真实口径冲突才请财务确认。程序与独立复核未对齐之前不放行。']
    elif code=='material_unreadable':
        category='material';title='有原始材料尚未能够读取或得到核对。'
        cause='程序缺少可验证的实际原文、物理表或必要来源。';problem=text
        steps=['先定位实际文件、页或单元格，确认能否用现有可读材料补足。','只有真实缺少必要来源时才请财务补材料或确认该来源不参与本批。']
    elif code=='arithmetic':
        category='program';title='程序的独立算术复核未通过，不能发布金额。'
        cause='同一实际计算在独立算术路径上未得到一致结论。';problem=text
        steps=['定位具体对象、计算表达式及中间值，查类型、单位、精度及舍入时点。','修正后重跑完整受影响计算，不用期望结果替代运算。']
    if code in ('lookup_duplicate','lookup_empty') and d.get('reference_key_evidence'):
        for e in d['reference_key_evidence'][:3]:
            if not isinstance(e,dict) or not isinstance(e.get('columns'),dict):continue
            counts='，'.join(f"{c}列对上{n.get('matched')}个、漏{n.get('missing')}个" for c,n in e['columns'].items() if isinstance(n,dict))
            facts.append(f"{e.get('sheet')} 有同名列。当前用{e.get('selected')}列。按本次筛选的{e.get('selected_rows')}条明细核对{e.get('primary_keys')}个对象，{counts}。")
            if e.get('examples'):
                row=e['examples'][0]
                facts.append(f"例如第{row.get('row')}行，{e.get('selected')}列和{row.get('other')}列的内容不同。")
        steps.insert(0,'先查本批有效答复和原文指定了哪一列。对上更多对象只能帮助找问题，不能直接决定换列。')
    if code=='field_scope' and '聚合表达式 缺字段' in text and "'match'" in text:
        facts.append('本次具体反例：实际合计或查找表达式没有写明关联条件（哪些源表记录属于当前核算对象）；不是原始表缺列。')
    elif code in ('field_scope','parameter_source','unsupported_operator','formula_mismatch','review_protocol','rule_ownership') and text and text not in problem:
        # Keep the precise missing field, parameter or protocol issue visible
        # alongside the plain explanation, rather than replacing it with prose.
        facts.append('本次具体反例：'+_show(text,420)+'。')
    advice=('保留原材料和已经通过的节点。先由程序按上述实际反例修复；不需要重新填写已明确的规则。修复后从停点重验。' if category=='program' else
            '先按上述真实取数情况核对材料和当前规则。只有明确需要你补充材料或作出影响金额的选择时，才在待确认问题中回答。')
    from bonus_agent.adaptive_audit import repair_summary
    structured=repair_summary(d.get('repair_plan'))
    if structured.get('repair_steps'):
        plan=d['repair_plan'];steps=structured['repair_steps']
        if plan.get('execution_blocked'):steps.insert(0,'此方案尚缺根因证据，仅用于补充核对；未授权自动改动合同。')
        if code=='effective_repair_conflict' and plan.get('source_audit_reconciliations'):
            steps.insert(0,'已自动执行：回到原文独立审核、重新核对真实证据、校验当前修订并再次独立审核；同一矛盾仍在，因此未发布错误合同。')
        if plan.get('model_advice'):cause=('独立审核的待验证判断：' if plan.get('execution_blocked') else '')+plan['model_advice']['cause']
    trial=d.get('object_scope_trial')
    if (code=='lookup_duplicate' and isinstance(trial,dict) and trial.get('review_only') is True
            and trial.get('trial_dataset')=='$project' and type(trial.get('verified_objects')) is int
            and trial['verified_objects']>1):
        category='program'
        title='核对单个对象时，主表查询没有按对象区分记录。'
        cause='主表在整个筛选范围里查唯一值，另一张表按每个对象核对。不同对象的值可能不同。'
        problem='先确认原文要求逐个对象核对，不能直接把不同对象的记录认作原始数据冲突。'
        steps.insert(0,f"保留原筛选和全部核对项，只将这处主表查询改成 $project 试算，{trial['verified_objects']} 个对象逐一对上。"
                       '先核对原文，确为逐对象核对才提交这一改动，随后重新校验和复核。')
    return {'failure_code':code,'category':category,'title':title,'cause':cause,'problem':problem,'facts':facts,'example':example,
            'repair':'\n'.join(steps),'repair_steps':steps,'advice':advice,
            **({'recommendation':structured['recommendation'],'verification_conditions':structured['verification_conditions']} if structured else {})}


def model_repair_plan(feedback):
    """Only add a short repair card to a request with a current actual diagnostic."""
    if isinstance(feedback,str):
        try:feedback=json.loads(feedback)
        except (ValueError,TypeError):return None
    if not isinstance(feedback,dict) or not isinstance(feedback.get('identified'),str) or not feedback.get('owner') or not feedback.get('kind'):return None
    g=describe_adaptive_failure(feedback)
    details=feedback.get('details') or {}
    return {'failure_code':g['failure_code'],'responsible_phase':feedback['owner'],'observed_problem':g['problem'],
            'repair_steps':g['repair_steps'],'financial_question_policy':'仅当核对现有真实材料和已答规则后仍存在会改变金额的业务歧义/实际缺项时，给出原文位置、具体对象及影响；技术合同问题自行修正。',
            **({'actual_execution_plan':details['repair_plan']} if isinstance(details.get('repair_plan'),dict) else {}),
            **({'previous_failed_round':details['prior_failed_round'],'strategy':'上一轮已尝试当前问题，请按实际反例改变取数、规则责任或具体表达式，不仅改名或重抄候选。'} if details.get('prior_failed_round') else {})}


def semantic_failure_identity(diagnostic):
    """Identity of the observed problem, not a sampled candidate's wording.

    Do not let changing an arbitrary metric name, attempt number or JSON
    formatting reset a repeated actual source/object counterexample.
    """
    d=diagnostic.get('details') or {};code=failure_code(diagnostic)
    keys={k:diagnostic.get(k) for k in ('owner','dataset','key','location')}
    keys.update(code=code,rules=sorted(str(x) for x in (diagnostic.get('rules') or [])),
                match_values=d.get('match_values'),empty_reason=d.get('empty_reason'))
    if not keys['rules'] and not keys['key'] and not keys['location']:keys['metric']=diagnostic.get('metric')
    if code=='check_failed':
        # Distinct assertions on the same object/rule are distinct progress.
        # Stable actual labels and values survive mere model identifier changes.
        refs=d.get('referenced_metrics') or {}
        def semantic_expr(expr):
            if isinstance(expr,dict):
                if set(expr)=={'ref'} and isinstance(expr['ref'],str) and expr['ref'] in refs:
                    row=refs[expr['ref']]
                    return {'ref_label':row.get('label',expr['ref']),'value':row.get('value')}
                return {k:semantic_expr(v) for k,v in expr.items()}
            if isinstance(expr,list):return list(map(semantic_expr,expr))
            return expr
        if d.get('check_expression') is not None:keys['actual_check']=semantic_expr(d['check_expression'])
        else:keys.update(actual_check=diagnostic.get('identified'),metric=diagnostic.get('metric'))
    elif code in ('lookup_empty','lookup_duplicate','lookup_value_null','lookup_key_null'):
        keys['observations']={k:d[k] for k in ('source_row_count','matched_before_filter','selected_row_count','usable_value_count','null_value_count','values','conflict_examples','reference_exclusion_evidence') if k in d}
        if d.get('reference_key_evidence'):
            keys['observations']['reference_key_evidence']=[
                {k:e[k] for k in ('sheet','selected','selected_rows','primary_keys','columns','matching_on_failed_object') if k in e}
                for e in d['reference_key_evidence'] if isinstance(e,dict)]
    elif code=='review_disagreement':
        keys['counterexample']=d.get('counterexample')
    elif code in ('primary_grain_evidence','rule_assignment_protocol','group_aggregation_grain','relationship_scope','direct_primary_population','direct_primary_funding','endpoint_policy_conflict','endpoint_policy_binding'):
        # Distinguish different concrete span, grain or funding failures;
        # the repeated-message breaker must not conflate all errors in a
        # newly introduced semantic contract.
        keys['observations']={k:d[k] for k in ('unit','span','quote','actual_spans','received','received_phase','required_group_fields','actual_primary_keys','actual_query','actual_quotes','conflicting_quotes','source_rows','population_rows','calculated_people','required_subject','funding_role','actual_funding','actual_axis','actual_table','actual_includes','required_includes') if k in d}
    elif code in ('numeric_null','numeric_type','raw_required_null','raw_type','zero_denominator','tier_below_first','negative_base_policy','funding_balance'):
        keys['observations']={k:d[k] for k in ('actual_value','actual_type','numerator','denominator','first_boundary','negative_policy','below_policy','total','payable','difference') if k in d}
        if not keys['observations']:keys['actual_error']=diagnostic.get('identified','')
    elif code!='review_protocol':
        # For technical failures such as two different missing fields, avoid
        # claiming semantic identity solely from the phase and rule number.
        keys['actual_error']=diagnostic.get('identified','')
    return keys
