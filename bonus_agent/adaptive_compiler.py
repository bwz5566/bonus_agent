"""Node-scoped compilation and replay of adaptive commission contracts.

The runner supplies the existing checkpointed Flash/Pro node interface. Each
rule chunk, dataset binding, metric group and role phase gets an independent
candidate/validation/review, rather than one enormous conversation. Frozen
contracts can be recompiled model-free before approval and export.
"""
from __future__ import annotations

from copy import deepcopy
from collections import defaultdict,Counter
from calendar import monthrange
import json
import re

from openpyxl.utils import get_column_letter,column_index_from_string

from bonus_agent.adaptive_rules import (PHASES,LEVELS,OPERATIONS,coverage,rule_units,source_index,unit_chunks,source_lines,
    validate_clause_chunk,validate_source_inventory,validate_numeric_literals,verify_parameter_usage,normalized,primary_population_invariants,parse_literal_formula,
    explicit_person_rounding_clause,explicit_role_amount_clause,explicit_pending_conservation_clause,explicit_pending_assignment_clause,explicit_unfilled_role_destination,
    explicit_closed_debt_membership,explicit_primary_reference_authority,explicit_reference_coefficient_selection,explicit_primary_month_partitions,
    conditional_literal_definition,compile_conditional_literal,conditional_binding_symbols,annotate_named_formula_dependencies,explicit_eligibility_zero_definition,
    explicit_named_report_output,explicit_person_award_action)
from bonus_agent.adaptive_sources import compile_inputs,read_datasets,read_parameters,read_schedules,convert_value,normalize_dataset_source_identities
from bonus_agent.adaptive_funding import recognize_residual_funding,build_residual_funding,replay_residual_funding,recognize_project_rounding,validate_funding_rounding,materialize_literal_single_offset
from bonus_agent.adaptive_role_matrix import (recognize_role_matrix,category_domains,compile_matrix_binding,
    validate_matrix_scope,normalize_matrix_scope,contingent_candidate,infer_matrix_binding,recognize_native_recipients,infer_person_rounding,proven_existing_native_roster,prove_current_native_roster_grains)
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import (CalculationProgram,Inputs,ProgramError,contract,names,OPERATORS,
    apply_person_program,CONTRIBUTION_DATASET,CONTRIBUTION_FIELDS,canonical_program,canonical_roster,canonical_expression,Context,Record,enforce_population_period)
from bonus_core.dsl.models import to_decimal
from bonus_core.engine.intervals import parse_interval
from bonus_core.data.period import Period, parse_declared_period


MODE='sales_commission_v2'
BASIS_PHASES=PHASES[:5]
METRIC_PHASES=PHASES[2:5]
FRAGMENT_FIELDS=('metrics','parameters','schedules','checks','formula_bindings')


EXPRESSION_HELP='''表达式是JSON数据，禁止生成Python。形式：数字/文字/bool/null，{"key":"项目键字段"}、{"ref":"已有指标ID"}、{"field":"当前明细行字段"}、{"param":"真实参数ID"}、{"period":"month/start/end/year_start/month_number/year"}；{"op":"mul","args":[{"ref":"x"},{"param":"r"}]}。
聚合：{"query":{"dataset":"实际数据集ID或$project(本项目明细)/$population(已筛选本期全集)","aggregate":"sum/avg/count/count_distinct/unique/min/max/exists","match":{"该数据集字段":{"key":"项目键"}},"where":{"op":"eq","args":[{"field":"month"},{"key":"实际月份键"}]},"value":{"field":"金额字段"},"empty":"error/null/zero","nulls":"error/ignore","duplicates":"error/identical（仅unique必填）"}}。match={}代表显式全表范围，不能把全表当项目。where可省；count/exists不用value。字段作用域仅query/主集合where内；指标引用用ref。if条件只选一支，coalesce区分空与零。
期间语义：period.month是整个核算区间的结束月（YYYYMM），不是每个主对象自己的月份。month类型字段也是YYYYMM；month运算只返回月序号，year运算返回年序。跨期若实际规则要求按对象所属月份匹配预算、名单、首发日期、累计历史等，应使用真实对象月份key或已编译的对象日期指标；只有全期统一时点的规则才能引用全局period值。count_distinct必须提供value用于定义去重字段，只有count/exists不需要。原件不存在月份键时不得发明该键。
阶梯：{"tier":{"schedule":"已编译阶梯ID","value":{"ref":"基数"},"output":"amount/rate"}}。参数仅指向真实格或原文：{"source":{"table":"T编号","row":2,"column":3},"kind":"number/ratio/text/date/month/bool/id/money","unit":"raw/percent/permille/wan/yi","rules":["条款ID"]}；也可source={"sheet":"S编号","row":2,"column":"B"}或{"block":"实际原文单元ID","quote":"原文","value":"确在引文中的单值"}。
阶梯定义：{"bands":[{"label":实际格坐标,"rate":实际格坐标}],"bound_unit":"raw/percent/permille/wan/yi","rate_unit":"raw/percent/permille","method":"whole/progressive","negative":"signed/zero/error","below":"first/zero/error","includes":[从低到高逐档布尔值],"rules":[条款ID]}；原文为纯数值下限表才可设 interpretation="thresholds"。
所有业务运算必须有所在阶段条款ID。未知算子不得省略；用questions说明确切缺口及影响。'''
EXPRESSION_HELP+='\n支持的op及实参数量：'+', '.join(f'{name}({lo}{"+" if hi is None else "" if hi==lo else "–"+str(hi)})' for name,(lo,hi) in OPERATORS.items())
EXPRESSION_HELP+='\nin_period严格只接收一个日期或年月表达式，例如 {"op":"in_period","args":[{"field":"实际日期字段"}]}；程序自动使用所选核算期，绝不追加"month"、起止日期或period参数。$project只包含主集合自身的真实行，不含关联明细；例如主集合为员工档案时，工单、质检等必须按已绑定实际明细数据集及人员键match查询。明细行中计算的系数、积分、扣减应在query.value内使用真实field、param、if或tier组合后聚合，不能虚构原始列、把每条记录的不同系数定义成一个员工标量。'
EXPRESSION_HELP+='\n成员资格写 {"op":"in","args":[待判断值,"类别A","类别B"]}，等价于第二项为成员列表的写法。months_between参数严格为[起始实际日期/年月,结束实际日期/年月]，返回结束减起始的月数，例如202411到202601为14个月。month()只返回1–12；需完整年月用year_month()或指标type="month"（YYYYMM），日期可直接进入months_between。'
EXPRESSION_HELP+='\n显式日期常量：{"op":"date","args":["YYYY-MM-DD"]}仅接受一个真实原文的完整合法日期字符串，返回date类型，用于ge/le等日期比较；不能直接拿普通字符串、concat、数字或YYYYMM与date字段比较。若原文期间就是当前完整核算期，可用in_period或{"period":"start"}/{"period":"end"}，不得改变真实日期端点。'
EXPRESSION_HELP+='\n同一物理阶梯表可用紧凑 layout 替代 bands：纵向 {"orientation":"rows","table":"T编号","rows":[实际行号],"band_column":实际区间列整数,"rate_column":实际费率列整数}；横向 {"orientation":"columns","table":"T编号","columns":[实际列号],"band_row":实际行号,"rate_row":实际行号}。也可用sheet与实际列字母。不能省略真实档位。'

EXPRESSION_HELP+='\n按类别选择不同制度阶梯：{"tier":{"selectors":[{"ref":"已编译实际类别指标"},{"ref":"另一类别指标"}],"cases":[{"values":["实际源类别值","实际另一类别值"],"schedule":"实际阶梯ID"}],"value":{"ref":"计算基数"},"output":"amount/rate"}}。每个实际取值组合必须精确命中一项；禁止默认阶梯。制度标题与实际源类别不是同一字段，须用actual_categories的实际值和原文适用范围逐项对应；不可用标题猜源表值。使用原文归类时须直接复用已经从物理字段及原字面值编译的source_category指标，不能用近似文字重新归类；按原类别计算的其他指标仍遵守其原文适用范围。actual_categories是当前对象的观测域而非全制度定义：本期没有对象不等于有原文依据的政策分支无效；不得仅为消除观测域外的分支而重复取值或遗漏原文要求的阶梯表。'
EXPRESSION_HELP+='\n如果available_metrics有source_elapsed_category，这是从明确原文、实际完整项目关联和月差界限编译的类别，选择对应新/旧等实际类别费率时直接引用它。不可重新按不完整键查日期、颠倒months_between或另外发明“月差非负”的业务限制；原文否则分支保留其完整取值域。'

DATASET_HELP='''数据集合同：datasets={"语义ID":{"label":"用途","fields":{"语义字段":{"kind":"id/text/number/money/ratio/month/date/bool","nullable":false,"unit":"raw/percent/permille/wan/yi（可省默认raw）","normalize":"trim/casefold（可省）","minimum":明确下界（可省）, "maximum":明确上界（可省）, "allowed":[明确允许原值]（可省）, "rules":[字段校验条款ID]（可省）}},"sources":[{"sheet":"实际S编号","header_row":实际行号,"columns":{"语义字段":"列字母"},"start_row":首数据行（可省）, "end_row":末行（可省）, "skip":[{"column":"实际判断列","values":[实际排除原值],"reason":"排除理由","rules":[条款ID]}]（可省）}],"grain":{"kind":"detail/unique","keys":[行身份字段，如预算唯一对象或明细单号；明细无唯一号可空],"duplicates":"error/identical","rules":[条款ID]},"relationships":[{"fields":[外键字段],"target":"已定义的目标数据集ID","target_fields":[真实目标键],"cardinality":"exactly_one/at_least_one/optional_unique","rules":[条款ID]}]（可省）,"rules":[条款ID]}}。
同一语义数据集可绑定多源，每个来源单独列位置/表头；多层表头用header_rows:[真实从上到下的行号]，header_row为最后一层。宽表可声明unpivot:{"columns":["真实值列",...],"label":"由实际表头生成的字段ID","value":"实际格值字段ID"}，可选label_row指定表头层、columns单列可带unit；只对真实列生成逻辑记录，标签/value不用再放columns。真实纵向合并区域的身份/日期字段由实际锚格继承，金额不自动重复。若原文明示来源只取当前期或历史窗口，可用row_scope:{"field":"实际日期/月字段","window":"period/year_to_date/to_date","rules":["实际适用条款ID"]}，先核验日期再读本范围数值；无原文不得缩小历史。不同来源单位时 columns字段值可为{"column":"实际列","unit":"raw/percent/permille/wan/yi"}。实际标题提供月度的宽表可用 constants:{"月份字段":{"period":"month"}}；不能把不知月份的表当本月。同一语义列恰有一个来源；缺值保持null，0不是缺失。先明确原始明细还是已汇总唯一对象，再定义去重/加总；不要根据金额猜。'''
DATASET_HELP+='\n若实际表存在不参与的非空物理行段，必须注明 excluded_ranges:[{"start":实际行,"end":实际行,"reason":"为何不参与","rules":[实际条款ID]}]，不能截断未解释的物理行。制度表若当参数查找数据集使用，dataset.purpose="lookup"；不可由它创建项目主集合。实际原始外键须用relationships校验全表，不只验证有计算结果的匹配行。'
DATASET_HELP+='\n多来源的同一语义字段若在某一真实来源完全没有列，必须 fields 中声明 nullable:true，且该来源使用 absent_fields:{"该语义字段":{"reason":"实际表头缺少此字段的证据","rules":[相关原文条款ID]}}；程序填真实缺失null并保留缺列来源，不得绑定不相关列、填0或假设业务状态。非空字段与粒度键不能声明缺列；每个来源的columns/constants/absent_fields合计应恰好覆盖语义字段。'
DATASET_HELP+='\n【物理来源ID】合同中的sources[].sheet与工作表参数坐标的sheet只能填physical_sheets中的id/contract_sheet_value。例如输入{id:"S4",file:"订单.xlsx",physical_sheet_name:"Sheet1"}，合同必须返回sheet:"S4"。physical_sheet_name仅是该工作簿原名，不是唯一来源ID；多个文件可以都有Sheet1。遇到来源ID反例时按真实id修复，不改原工作表名或大小写。'
DATASET_HELP+='\n数据集只读真实物理字段或有明确来源的常量。求和、计数、是否满足出货/资格条件等派生指标应在后续公式节点编译，不能声明成所有来源均absent_fields的原始字段。原始明细可有多个相同项目键；population.keys定义主对象分组，不要把同一批明细重新声明为已经汇总的唯一项目数据集。'
DATASET_HELP+='\nrelationships匹配数量还支持optional_many：若原文允许参考表存在主明细没有的对象，参考表到主明细的关联可匹配0行或多行并记录实际数量，不是必存在外键。真实要求每条业务记录都匹配目标时仍用exactly_one/at_least_one。'
DATASET_HELP+='\n若实际原文明示只有本期记录必须匹配身份/关联目标，relationships可附scope:{"field":"这个关联的实际月/日期字段","window":"period","rules":[明确限定该关联校验期间的原文ID]}。只限定这条关系校验，不删除历史明细，不把本期真实孤儿记录变为可选匹配。'
DATASET_HELP+='\ngrain.kind、实际keys、duplicates均必须明确并经全表校验。grain.rules仅为已有真实条款的引用元数据，未有对应条款可省或为空；不能因此推断或降低粒度、重复检查，也不能用空引用满足已有制度覆盖。'
DATASET_HELP+='\n主键唯一、空值、原始键匹配由真实grain/fields/relationships自动检查，不要在checks里重复写count/distinct/tuple/all/in_range/matched等伪SQL运算。确有单独字段范围规则时绑定原始字段minimum/maximum；否则保留已验证粒度及关联，不新增无意义检查。'
DATASET_HELP+='\ntext/id字段读取原始字符串，也能保留数字和文字混合的实际状态值（例如原始0保留为"0"，不等于已付款或缺失）；列名不同或单元格内容类型混合不构成物理缺列。只有实际没有对应列才允许absent_fields，原材料明确提供的原始列不得因复核改名而丢失，可另绑定真实原始字段。'
DATASET_HELP+='\n材料预览若显示“公式值待核验”或“Excel错误值”，它不是原始空值、比例或字符字段。先根据真实表头/制度选择确需的列，程序仅核验实际依赖；不把未用公式当成材料缺失，不要求用户把整本文件改为数值版。'


def _empty_fragment():return {'metrics':{},'parameters':{},'schedules':{},'checks':[],'formula_bindings':{}}


def reviewed_rule_batches(units,compile_chunk,event,*,state=None):
    """Bounded actual-source subdivision after rule response failures.

    Smaller source groups are a new route, not another identical full
    prompt. No previously accepted unit is recompiled, no malformed
    candidate is accepted, and a single irreducible unit still surfaces
    its real error. Transport uncertainty/budget/business questions are
    not treated as permission to issue more requests.
    """
    from bonus_agent.llm import LLMError
    from bonus_agent import adaptive_recovery as repairs
    if state is not None:
        from bonus_agent.commission_chain import source_binding_epoch
        epoch=source_binding_epoch(state);profile=state.get('profile')
        round_number=max((e.get('round',0) for e in state.get('events',[])),default=0)
    pending=list(unit_chunks(units))
    while pending:
        chunk=pending.pop(0)
        if state is not None:
            blocked=next((t for t in repairs.source_semantic_context(state,chunk,epoch=epoch,profile=profile) if t['status']=='BLOCKED'),None)
            if blocked:
                event('adaptive/rules/semantic_repair_blocked',False,{'ticket_id':blocked['id'],'actual_sources':blocked['source_witnesses'],
                    'reason':'同一原件及权威合同的实际语义反例未改变；无需再次发送原文小组'})
                raise repairs.source_semantic_block(blocked)
        try:result=compile_chunk(chunk)
        except (LLMError,ProgramError) as exc:
            failure=repairs.packet_failure_kind(exc)
            if failure not in ('capacity','output_protocol'):
                if state is not None and isinstance(exc,ProgramError) and exc.details.get('local_attempts_exhausted') and (
                        failure=='semantic' or exc.details.get('effective_repair_exhausted')):
                    ticket=repairs.record_source_semantic_failure(state,chunk,exc.diagnostic(),epoch=epoch,profile=profile,round_number=round_number)
                    exc.details.update(source_semantic_ticket_id=ticket['id'],actual_attempts=len(ticket['attempts']))
                    if ticket['status']=='BLOCKED':exc.details['blocked_without_request']=True
                    event('adaptive/rules/semantic_repair_handoff',False,{'ticket_id':ticket['id'],'status':ticket['status'],
                        'actual_sources':ticket['source_witnesses'],'diagnostic':exc.diagnostic(),
                        'action':'实际语义问题交给责任合同纠错，不把语义失败当作响应长度失败拆片'})
                raise
            if len(chunk)<=1:raise
            members=list(chunk.items());mid=len(members)//2
            left,right=dict(members[:mid]),dict(members[mid:])
            event('adaptive/rules/source_batch_split',True,{'actual_units':list(chunk),'new_batches':[list(left),list(right)],
                'identified':str(exc),'failure_kind':failure,'reason':'已证实输入/输出协议容量失败，按真实原文单元拆小；每个子组重新独立复核，不接受截断响应'})
            pending[:0]=[left,right];continue
        if state is not None and isinstance(result,tuple) and len(result)==2:
            repairs.resolve_source_semantic(state,chunk,*result,epoch=epoch,profile=profile,round_number=round_number)
        yield chunk,result


def reviewed_inventory(catalog,index,request,event,period,instructions):
    """Split a source inventory on proven context/response protocol failure.

    All sheets are still classified exactly once and the combined manifest is
    validated against the original catalog. Transport uncertainty, budget
    stops and unresolved business questions never authorize another request.
    """
    from bonus_agent.llm import LLMError
    from bonus_agent.adaptive_recovery import packet_failure_kind
    def splittable(exc):
        return packet_failure_kind(exc) in ('capacity','output_protocol')
    def ask(name,sheets,documents,images):
        return request(name,'scope_mapping',{'period':period,'sheets':sheets,'documents':documents},instructions,
            lambda v:validate_source_inventory(catalog,v,sheet_ids=[s['id'] for s in sheets],include_images=images))
    try:
        result=ask('adaptive/source_inventory',index['sheets'],index['documents'],True)
    except (ProgramError,LLMError) as exc:
        if not splittable(exc):raise
        result={'sheets':{},'unreadable':{}}
        # A manifest packet does not need all document preview text. The
        # original document units remain in Catalog for the next node.
        pending=[(index['sheets'],True)]
        while pending:
            group,images=pending.pop(0)
            docs={name:{'text_unit_count':d.get('text_unit_count',0),'table_count':len(d.get('tables',[])),
                        **({'unreadable':d['unreadable']} if images and d.get('unreadable') else {})}
                  for name,d in index['documents'].items() if images or name in {s['file'] for s in group}}
            name='adaptive/source_inventory/'+fingerprint(([s['id'] for s in group],images))[:16]
            try:part=ask(name,group,docs,images)
            except (ProgramError,LLMError) as failure:
                if not splittable(failure) or len(group)<2:raise
                mid=len(group)//2
                pending[:0]=[(group[:mid],images),(group[mid:],False)]
                event('adaptive/source_inventory_split',True,{'actual_sheets':[s['id'] for s in group],
                    'new_groups':[[s['id'] for s in g] for g,_ in pending[:2]],'reason':str(failure)})
                continue
            if set(result['sheets']) & set(part['sheets']):raise ProgramError('来源分片重复分类同一表',owner='scope_mapping')
            result['sheets'].update(part['sheets']);result['unreadable'].update(part['unreadable'])
    return validate_source_inventory(catalog,result)


def native_interval_layouts(catalog):
    """Discover unambiguous native interval axes; retain actual coordinates.

    No rate or boundary value is manufactured from a model response. The
    model subsequently resolves only the financial method/endpoint policy.
    """
    result={}
    def intervals(labels,axis):
        if len(labels)<2:return False
        from bonus_agent.adaptive_role_units import heading_unit
        declared=heading_unit(axis)
        percent=declared in ('percent','permille') or any(re.search(r'[%‰]',normalized(x)) for x in labels)
        unit='‰' if declared=='permille' or (any('‰' in normalized(x) for x in labels) and not any('%' in normalized(x) for x in labels)) else '%' if percent else '万' if '万' in str(axis) else '元'
        try:
            parsed=[parse_interval(x,percent=percent,unit=unit) for x in labels]
            if len({v.symbol for v in parsed if v.symbol is not None})>1:return False
        except (ValueError,TypeError):return False
        return True
    def numeric(values):
        if not values:return False
        try:return all(v is not None and str(v).strip() and to_decimal(v) is not None for v in values)
        except (ValueError,TypeError):return False
    for tid,t in catalog.tables.items():
        if t.sheet_name or len(t.rows)<2 or len(t.rows[0])<2:continue
        rows=t.rows;forms=[]
        labels=[r[0] if r else '' for r in rows[1:]]
        if intervals(labels,rows[0][0]):
            for col in range(2,len(rows[0])+1):
                values=[r[col-1] if col<=len(r) else None for r in rows[1:]]
                if numeric(values):forms.append({'id':f'interval_{tid}_c{col}','layout':{'table':tid,'orientation':'rows','rows':list(range(2,len(rows)+1)),'band_column':1,'rate_column':col},'axis':rows[0][0],'rate_label':rows[0][col-1],'labels':labels,'rates':values})
        horizontal=[];labels=rows[0][1:]
        if intervals(labels,rows[0][0]):
            for row in range(2,len(rows)+1):
                values=rows[row-1][1:1+len(labels)]
                if len(values)==len(labels) and numeric(values):horizontal.append({'id':f'interval_{tid}_r{row}','layout':{'table':tid,'orientation':'columns','columns':list(range(2,len(rows[0])+1)),'band_row':1,'rate_row':row},'axis':rows[0][0],'rate_label':rows[row-1][0],'labels':labels,'rates':values})
        # Ambiguous layouts stay in the normal model compilation path.
        if bool(forms)==bool(horizontal):continue
        forms=forms or horizontal
        result[tid]={'table':tid,'title':t.title,'forms':forms,'percent_axis':any(re.search(r'[%‰]',normalized(x)) for x in forms[0]['labels'])}
    return result


def native_interval_form_rules(table,phase_rules,units):
    # Native vertical forms share the actual band rows but use different
    # rate columns; horizontal forms share the band row but own their own
    # physical rate row. A row's source obligation cannot be copied to its
    # sibling rate form merely because they are on the same page.
    tid=table['table'];forms={f['id']:f['layout'] for f in table['forms']}
    assigned={name:[] for name in forms}
    table_rules=[]
    for rid,r in phase_rules.items():
        unit=units[r['unit']]
        if unit.get('table')!=tid:continue
        table_rules.append(rid);row=unit.get('row')
        if type(row) is not int:continue
        for name,layout in forms.items():
            physical_rows=set(layout.get('rows',[]))
            if layout.get('orientation')=='columns':
                physical_rows.update(x for x in (layout.get('rate_row'),layout.get('band_row')) if type(x) is int)
            # Actual row contracts independently record which physical
            # layouts contain the original native rate row.
            proof=unit.get('native_interval_row_contract')
            verified=bool(proof and proof.get('table')==tid and proof.get('physical_row')==row
                          and proof.get('source_digest')==fingerprint(unit['text']))
            if row not in physical_rows:continue
            if verified and layout not in proof['layouts'] and row!=layout.get('band_row'):continue
            assigned[name].append(rid)
    # An operative native note outside the physical rate cells remains a
    # separate rule for the later group compiler; it is never hidden by a
    # blanket table-level link.
    return table_rules,assigned


def normalize_calculation_phases(catalog,units,obligations,*,legacy_role_units=False):
    """Route explicit calculation subjects after the actual table is known."""
    tables=native_interval_layouts(catalog)
    reference_axis_titles=native_reference_axis_titles(catalog,units,obligations,tables=tables)
    reference_subjects={_source_term(d[2]).removesuffix('金额') for r in obligations.values()
                        if (d:=_reference_amount_definition(r['quote']))}
    linked_history_constraints=_linked_history_window_constraints(obligations)
    project_rounding=recognize_project_rounding(obligations) or {}
    from bonus_agent.adaptive_source_semantics import verified_reference_project_rounding_contracts
    reference_rounding=verified_reference_project_rounding_contracts(units)
    # A complete physical role allocation matrix (including conditional
    # rate cells) proves the recipient grain independently of an LLM's
    # description of a single row. Require actual person/allocation purpose
    # AND a complete 100%-conserving native matrix before rerouting.
    role_tables=set()
    from bonus_agent.adaptive_role_units import role_rule_policy,table_policies
    if legacy_role_units:
        default_context={r:v for r,v in obligations.items() if not units[v['unit']].get('table') and re.search(r'角色|分成|份额|比例',v['quote'])
                         and re.search(r'未标|未注明|无单位|裸数|默认',v['quote']) and re.search(r'百分数|百分比|%',v['quote'])}
    else:
        default_context={r:v for r,v in obligations.items() if not units[v['unit']].get('table') and (role_rule_policy(v) or (not v.get('formula') and v.get('source_effect')=='role_table_unit_descriptor'))}
    for tid,t in catalog.tables.items():
        if tid in tables or len(t.rows)<3:continue
        role_context=normalized(t.title+' '+str(t.rows[0]))
        role_labels=' '.join(str(r[0]) for r in t.rows[1:] if r)
        scoped=not legacy_role_units and table_policies(t,default_context)
        if not scoped:
            if not re.search(r'角色|人[员員]|岗位|崗位|分成比例|分配比例|role|allocation',role_context,re.I):continue
            if not re.search(r'负责人|負責人|执行人|執行人|经理|經理|主管|代表|专员|專員|人[员員]|员工|員工|岗位|role|manager|owner|agent|rep',role_labels,re.I):continue
        selected={rid:r for rid,r in obligations.items() if units[r['unit']].get('table')==tid}
        if selected and recognize_role_matrix(catalog,units,{**default_context,**selected},legacy=legacy_role_units):role_tables.add(tid)
    for rid,rule in obligations.items():
        source=units[rule['unit']]
        if source.get('authority'):
            from bonus_agent.adaptive_questions import answer_route_flexible
            if not answer_route_flexible(source):continue
        if not rule.get('formula') and explicit_named_report_output(rule['quote'],source):
            rule.update(phase='export',level='report',operation='report',kind='output');continue
        from bonus_agent.adaptive_primary import DIRECT
        if (not rule.get('formula') and rule.get('kind')!='output' and source.get('primary_grain')!=DIRECT
                and (action:=explicit_person_award_action(rule['quote']))):
            rule.update(phase=action['phase'],level=action['level'],operation=action['operation']);continue
        if (reference:=reference_rounding.get(rule['unit'])) and not rule.get('formula') and normalized(rule['quote']).strip('-*。.;；')==normalized(reference['actual_quote']).strip('-*。.;；'):
            rule.update(phase='hold_policy',level='primary',operation='funding');continue
        # The effect is witnessed by the actual clause, not by a predicted
        # stage or its position in the document. In particular a category
        # transition and an auxiliary reshape must never become a sale filter.
        from bonus_agent.adaptive_rules import explicit_rule_effect
        if not rule.get('formula') and rule.get('kind')!='output' and (effect:=explicit_rule_effect(rule['quote'],source)):
            rule.update(phase=effect['phase'],level=effect['level'],operation=effect['operation']);continue
        if source.get('table') in role_tables and source.get('row',0)>1:
            rule.update(phase='roster',level='person',operation='parameter');continue
        quote=rule['quote']
        if rid in reference_axis_titles:
            # A witnessed native percentage-axis title names the same
            # grouped reference ratio and its factor, not an independent
            # project calculation or an extra mandatory presence check.
            rule.update(phase='coefficient_policy',level='primary',operation='adjustment');continue
        if rid in project_rounding.get('rules',[]):
            # Precision and its reconciliation are consumers of the actual
            # post-hold funding balance, never upstream coefficients.
            rule.update(phase='hold_policy',level='primary',operation='funding');continue
        if rid in linked_history_constraints:
            # A relative prohibition in the same original paragraph is a
            # constraint on its actual history operator, not a second metric.
            rule.update(phase='coefficient_policy',level='primary',operation='validation');continue
        if not rule.get('formula') and rule.get('kind')!='output' and _reference_snapshot_subjects(quote,reference_subjects):
            # A named auxiliary snapshot applies to the reference lookup for
            # each object, not to the set of sales entering the calculation.
            # Preserve the original obligation until those lookups are proven.
            rule.update(phase='coefficient_policy',level='primary',operation='adjustment');continue
        if explicit_primary_reference_authority(quote):
            rule.update(phase='reference_mapping',level='source',operation='binding');continue
        if explicit_reference_coefficient_selection(quote):
            rule.update(phase='coefficient_policy',level='primary',operation='adjustment');continue
        if explicit_closed_debt_membership(quote,source.get('active_text',source['text'])):
            rule.update(phase='coefficient_policy',level='primary',operation='adjustment');continue
        if explicit_role_amount_clause(quote):
            rule.update(phase='roster',level='person',operation='calculation');continue
        if explicit_pending_conservation_clause(quote):
            rule.update(phase='roster',level='person',operation='validation');continue
        if explicit_pending_assignment_clause(quote) or explicit_unfilled_role_destination(quote):
            rule.update(phase='roster',level='person',operation='assignment');continue
        if not rule.get('formula') and explicit_person_rounding_clause(quote):
            rule.update(phase='roster',level='person',operation='calculation');continue
        if not rule.get('formula') and re.fullmatch(r'(?:其余|其他)(?:暂扣|扣减|冻结)(?:仍|继续)?按(?:现行|原有|原)(?:的)?规则(?:执行|计算)?[。.]?',normalized(quote)):
            rule.update(phase='hold_policy',level='primary',operation='funding');continue
        if (not rule.get('formula') and re.search(r'(?:欠款|未回款|未付款).{0,30}(?:匹配|对应).{0,35}(?:标记[^。；]{0,10}(?:不发|冻结)|标识[^。；]{0,10}(?:不发|冻结))',quote)):
            rule.update(phase='coefficient_policy',level='primary',operation='calculation');continue
        if not rule.get('formula') and _elapsed_category_clause(quote):
            rule.update(phase='project_policy',level='primary',operation='calculation');continue
        if rule['phase']=='project_policy' and rule.get('level')=='primary' and conditional_literal_definition(rule):
            # An explicitly defined numeric RHS with an alternative branch
            # is a calculation, not a source validation or parameter row.
            rule.update(operation='calculation');continue
        # An explicit role remainder is a destination inside person/role
        # settlement, not a second project-level withholding. A named
        # pending bucket also has that meaning when its quoted label repeats
        # the exact named part being left unassigned.
        pending_named=re.search(r'(?:^|[。；;\n])\s*[-*]?\s*([^\s，,。；;：:]{1,30})\s*(?:部分|角色)[^。；;]{0,50}记为[“「"]([^”」"]+)未分配[”」"][^。；;]{0,20}(?:挂着|待分配|单独保留)',quote)
        if ((re.search(r'角色.{0,25}(?:没分完|未分完|未分配|分配剩余)',quote) and re.search(r'算进|归入|记为|保留|单独列出',quote)) or
            (pending_named and normalized(pending_named[1])==normalized(pending_named[2]))):
            rule.update(phase='roster',level='person',operation='assignment');continue
        # A field list or report requirement cannot become a new financial
        # indicator just because it contains a coefficient name.
        if rule['phase']=='export' or rule.get('level')=='report':continue
        text=source['text'];subject=normalized(text.split('|',1)[0]) if '|' in text else normalized(quote)
        if re.search(r'计算基数|计提基数|阶梯基数',quote) and re.search(r'负数|负基数|负的提成',quote) and re.search(r'阶梯|累进',quote) and not re.search(r'个人|人员|员工|每人',quote):
            rule.update(phase='project_policy',level='primary',operation='calculation');continue
        # Classification must precede the financial schedule it selects.
        if (re.search(r'当.+(?:等于|[=＝]).+归类.+为.+',quote) or (re.search(r'阶梯提成率|阶梯费率',quote) and re.search(r'(?:用|采用|取自).{0,20}(?:表|费率)',quote))) and not re.search(r'个人|人员|员工|每人',quote):
            rule.update(phase='project_policy',level='primary',operation='calculation');continue
        # Primary-object coefficient fallback and funding rules sometimes
        # arrive with an erroneous person-level interpretation. Use the
        # actual subject and operand names, not that inferred level.
        if not re.search(r'个人|人员|员工|每人|角色|分成',quote):
            if re.search(r'毛利率|毛利系数|达成率|达成比例',subject) and re.search(r'系数|最低档|低于最低',quote):
                rule.update(phase='coefficient_policy',level='primary',operation='adjustment');continue
            if re.search(r'每个项目|项目都先算',quote) and re.search(r'暂扣|冻结',quote) and re.search(r'提成总额|提成总金额',quote):
                rule.update(phase='hold_policy',level='primary',operation='funding');continue
        if rule['phase'] in ('scope_mapping','reference_mapping','export','roster'):continue
        if re.search(r'汇总每(?:个|位|名)?(?:人|员工|人员)|按(?:人员|员工|个人)(?:身份)?汇总',quote):
            rule.update(phase='roster',level='person',operation='calculation');continue
        if re.fullmatch(r'汇总(?:各项目)?(?:提成|奖金)(?:总)?金额[。.]?',normalized(quote)):
            rule.update(phase='hold_policy',level='primary',operation='funding');continue
        if re.search(r'月平均出货|月均出货|月平均金额',quote) and re.search(r'月份数|实际有出货|本年|当年',quote):
            rule.update(phase='coefficient_policy',level='primary',operation='calculation');continue
        if ((re.search(r'暂扣|冻结|可分配|正常分配|应发',subject) and re.search(r'提成|奖金|金额|资金|分配',quote)) or
            (re.search(r'提成总金额|提成总额|奖金总额',subject) and re.search(r'系数',quote)) or
            (re.search(r'项目',quote) and re.search(r'分配提成金额|正常可分配金额',quote) and re.search(r'保留到分|四舍五入|ROUND',quote,re.I))):
            rule.update(phase='hold_policy',level='primary',operation='funding');continue
        table=tables.get(source.get('table'))
        if table:
            context=table['title']+' '+''.join(str(f['axis'])+' '+str(f['rate_label']) for f in table['forms'])
            if table['percent_axis'] and re.search(r'系数|系數|达成|達成|库存|庫存|毛利|逾期',context):
                rule.update(phase='coefficient_policy',level='primary',operation='parameter');continue
        if (re.search(r'达成比例|达成率|達成率|毛利率|库存比例|庫存比例|逾期应收(?:款)?比例|系数|系數',subject)
                and re.search(r'系数|系數|比例|毛利率|达成率|達成率',quote)):
            rule.update(phase='coefficient_policy',level='primary',operation='adjustment')
    # A quoted composite amount name is a symbol, even when it contains an
    # arithmetic glyph. Its defining expression must precede consumers.
    from bonus_agent.adaptive_rules import compound_formula_dependencies
    for rid, dependencies in compound_formula_dependencies(obligations).items():
        obligations[rid]['defined_formula_symbols'] = dependencies
    annotate_named_formula_dependencies(obligations)
    return obligations


def _age_label_matches(label,physical):
    """An explicit old/previous category can be labeled 老 or 旧 in a table."""
    name=normalized(label);raw=normalized(physical)
    aliases={name}
    if name and name[0] in '老旧舊':aliases.update(prefix+name[1:] for prefix in '老旧舊')
    return any(x and x in raw for x in aliases)


def _native_age_axes(metrics,tables,table_ids):
    result={}
    for mid,m in metrics.items():
        expr=m.get('expr',{})
        if not mid.startswith('source_elapsed_category:') or not isinstance(expr,dict) or expr.get('op')!='if':continue
        labels=expr['args'][1:]
        if len(labels)!=2 or not all(isinstance(x,str) for x in labels):continue
        for tid in set(table_ids)&set(tables):
            axes={label:{fingerprint(form['layout']) for form in tables[tid]['forms']
                         if _age_label_matches(label,form['rate_label'])} for label in labels}
            first,second=axes.values()
            if first and second and not first&second:result.setdefault(mid,{})[tid]=axes
    return result


def verify_progressive_amounts(metrics,schedules,obligations,*,required_ids=None,financial_ids=None,owner='project_policy',catalog=None):
    """An explicit marginal-tier rule must reach an actual tier amount."""
    wanted=set(obligations) if required_ids is None else set(required_ids)
    explicit=[rid for rid in wanted if rid in obligations and re.search(r'超额累进|超額累進|累进阶梯',obligations[rid]['quote'])]
    if not explicit:return
    def tier_amount_nodes(expr,seen):
        if isinstance(expr,dict):
            if set(expr)=={'tier'}:
                t=expr['tier'];ids={t['schedule']} if 'schedule' in t else {c.get('schedule') for c in t.get('cases',[]) if isinstance(c,dict)}
                ids={sid for sid in ids if schedules.get(sid,{}).get('method')=='progressive'}
                if t.get('output')=='amount' and ids:return [(t,ids)]
            if set(expr)=={'ref'}:
                mid=expr['ref']
                if mid in seen or mid not in metrics:return []
                return tier_amount_nodes(metrics[mid]['expr'],seen|{mid})
            return [n for v in expr.values() for n in tier_amount_nodes(v,seen)]
        if isinstance(expr,list):return [n for v in expr for n in tier_amount_nodes(v,seen)]
        return []
    available=set(metrics) if financial_ids is None else set(financial_ids)
    native_tables=native_interval_layouts(catalog) if catalog is not None else {}
    for rid in explicit:
        found=False;dispatch_ok=False;dispatch_evidence=[]
        linked_tables={s.get('layout',{}).get('table') for s in schedules.values() if s.get('method')=='progressive' and rid in s.get('rules',[])}-{None}
        requires_dispatch=len(linked_tables)>1 and bool(re.search(r'按.{0,8}(?:区域|地区|类别|类型).{0,12}(?:对应|分别|适用).{0,16}(?:阶梯|累进)',obligations[rid]['quote']))
        regional_recoded={mid for mid,m in metrics.items() if mid.startswith('source_category:') and m['label'].split('（',1)[0] in obligations[rid]['quote']}
        recoded=set(regional_recoded)
        age_axes=_native_age_axes(metrics,native_tables,linked_tables)
        # Actual physical rate columns may split on a previously compiled
        # elapsed-month category, even when the prose names only the region.
        if age_axes:recoded.update(age_axes);requires_dispatch=True
        def depends(expr,seen=None):
            seen=set() if seen is None else seen
            refs=_metric_refs(expr)-seen
            return refs|set().union(*(depends(metrics[x]['expr'],seen|refs) for x in refs if x in metrics))
        def identity_ref(expr,mid,seen=()):
            if expr=={'ref':mid}:return True
            if isinstance(expr,dict) and set(expr)=={'ref'} and expr['ref'] in metrics and expr['ref'] not in seen:
                return identity_ref(metrics[expr['ref']]['expr'],mid,(*seen,expr['ref']))
            return False
        for mid in sorted(available):
            m=metrics[mid];nodes=tier_amount_nodes(m['expr'],{mid});used=set().union(*(ids for _,ids in nodes))
            if used and (rid in m['rules'] or any(rid in schedules[s].get('rules',[]) for s in used)):
                found=True
                tables={schedules[s].get('layout',{}).get('table') for s in used}-{None}
                explicit_selectors=all('selectors' in t and 'cases' in t for t,_ in nodes)
                missing_categories=set().union(*(regional_recoded-depends(t.get('selectors',[])) for t,_ in nodes))
                wrong_axes=[]
                for t,ids in nodes:
                    actual_tables={schedules[s].get('layout',{}).get('table') for s in ids}
                    for category,table_axes in age_axes.items():
                        if not actual_tables&set(table_axes):continue
                        positions=[i for i,s in enumerate(t.get('selectors',[])) if identity_ref(s,category)]
                        if len(positions)!=1:
                            missing_categories.add(category);continue
                        ix=positions[0]
                        for case in t.get('cases',[]):
                            layout=schedules.get(case.get('schedule'),{}).get('layout',{})
                            table=layout.get('table');values=case.get('values',[])
                            if table not in table_axes or ix>=len(values):continue
                            registered=next((layouts for label,layouts in table_axes[table].items() if values[ix]==label),set())
                            if fingerprint(layout) not in registered:
                                wrong_axes.append({'category_metric':category,'actual_value':values[ix],
                                    'selected_schedule':case.get('schedule'),'physical_table':table,
                                    'actual_rate_labels':{label:[f['rate_label'] for f in native_tables[table]['forms'] if fingerprint(f['layout']) in layouts]
                                                          for label,layouts in table_axes[table].items()}})
                evidence={'metric':mid,'selected_tables':sorted(tables),
                    'missing_tables':sorted(linked_tables-tables),'explicit_selectors':explicit_selectors,
                    'missing_classification_metrics':sorted(missing_categories)}
                if wrong_axes:evidence['incorrect_physical_rate_columns']=wrong_axes
                dispatch_evidence.append(evidence)
                if linked_tables<=tables and explicit_selectors and not missing_categories and not wrong_axes:dispatch_ok=True
                if not requires_dispatch or dispatch_ok:break
        if not found:raise ProgramError('原文明确超额累进阶梯金额；实际可达金额指标未使用method=progressive的tier output=amount，不能仅取整档费率乘全部基数',owner=owner,kind='coverage',rules=[rid],details={'actual_rule':obligations[rid]['quote']})
        if requires_dispatch and not dispatch_ok:
            raise ProgramError('原文要求按实际类别对应多张阶梯表；显式分类阶梯的实际选择器、制度表或原文归类指标覆盖不足。请核对dispatch_evidence的缺项，保留有制度证据的分支，不得用重复类别或默认阶梯代替。',owner=owner,kind='coverage',rules=[rid],
                details={'actual_rule':obligations[rid]['quote'],'required_tables':sorted(linked_tables),'required_classification_metrics':sorted(recoded),
                         'dispatch_evidence':dispatch_evidence})


def progressive_binding_families(phase_rules,units,schedules):
    """Recognize one original progressive amount and its companion policies.

    A source row can name the amount in its first cell and put the method
    in the second. Later prose may name that same amount and specify its
    base or table applicability. These are one executable obligation, not
    separate category-only and amount-only output contracts.
    """
    candidates={}
    for rid,r in phase_rules.items():
        if r.get('formula') or not re.search(r'超额累进|超額累進|累进阶梯',r['quote']):continue
        linked=tuple(sorted(sid for sid,s in schedules.items() if s.get('method')=='progressive' and
                            rid in s.get('rules',[]) and s.get('layout',{}).get('table')))
        source=units.get(r.get('unit'),{}).get('text','')
        cells=re.split(r'\s+\|\s+',source.strip())
        subject=cells[0].strip() if len(cells)==2 else ''
        if not linked or not (2<=len(subject)<=35) or re.search(r'[\d=+*/。；，]',subject) or normalized(subject) in ('规则','说明','计算规则','政策'):continue
        key=(normalized(subject),linked)
        family=candidates.setdefault(key,{'subject':subject,'rules':set(),'schedule_ids':list(linked)})
        family['rules'].add(rid)
    result=[]
    for family in candidates.values():
        target=normalized(family['subject'])
        table_ids={schedules[sid]['layout']['table'] for sid in family['schedule_ids']}
        def physical_page(unit):
            where=str(unit.get('where',''))
            found=re.search(r'第\s*(\d+)\s*页|(?:^|[/\\])P(\d+)(?:\.|/)',where,re.I)
            return (unit.get('file'),int(found[1] or found[2])) if found and unit.get('file') else None
        table_pages={physical_page(u) for u in units.values() if u.get('table') in table_ids}-{None}
        for rid,r in phase_rules.items():
            q=normalized(r['quote'])
            if not r.get('formula') and target in q and re.search(r'按|采用|使用|用|取自|以',q) and re.search(r'算|比例|费率|表|阶梯',q):
                family['rules'].add(rid)
            if not r.get('formula') and re.search(r'负(?:数|基数).{0,35}(?:照算|按阶梯|按原)|负的提成',r['quote']) and all(rid in schedules[sid].get('rules',[]) for sid in family['schedule_ids']):
                family['rules'].add(rid)
            # A note on the actual table page applying a new/old rate
            # category and its elapsed boundary is a table-selection
            # obligation. Review it with that table's real category binding,
            # not as a second standalone age calculation.
            if (not r.get('formula') and physical_page(units.get(r.get('unit'),{})) in table_pages
                and re.search(r'(?:新|老|旧|舊)(?:项目|項目|客户|客戶|产品|產品)(?:的)?(?:奖励|獎勵|提成|计奖)(?:标准|標準|费率|費率)',q)
                and re.search(r'首次.{0,12}(?:发货|發貨|交付|出货|出貨)|首发|首發',q)
                and re.search(r'\d+个?月.{0,15}(?:界限|标准|界線|为界|為界)',q)):
                family['rules'].add(rid)
        family['rules']=[rid for rid in phase_rules if rid in family['rules']]
        result.append(family)
    # Overlapping semantic families are ambiguous. Keep those obligations
    # in the general compiler rather than inventing a relationship.
    return [f for f in result if not any(f is not g and set(f['rules'])&set(g['rules']) for g in result)]


def regroup_progressive_outline(outline,families):
    """Repair an advisory decomposition before it can constrain arithmetic."""
    groups=deepcopy(outline['groups']);bindings={};changes=[]
    for family in families:
        required=set(family['rules'])
        indexes=[i for i,g in enumerate(groups) if required&set(g['rules'])]
        if not indexes or set().union(*(set(groups[i]['rules']) for i in indexes))&required!=required:continue
        gid=('reference_factor_' if family.get('kind')=='reference_factor' else 'progressive_')+fingerprint(sorted(required))[:14]
        rebuilt=[]
        for i,g in enumerate(groups):
            if i in indexes:
                rest=[rid for rid in g['rules'] if rid not in required]
                if rest:
                    # The old output IDs may have described removed rules.
                    # New outputs are determined from the remaining evidence.
                    rebuilt.append({'id':'remaining_'+fingerprint({'group':g['id'],'rules':rest})[:14],
                        'purpose':'原组剩余独立义务；已经迁移同一阶梯金额的适用范围和基数规则','rules':rest,'metrics':{}})
                if i==indexes[-1]:
                    rebuilt.append({'id':gid,'purpose':family['subject']+'：同一原文指标、真实制度表及输入值绑定',
                        'rules':family['rules'],'metrics':{}})
            else:rebuilt.append(g)
        changes.append({'new_group':gid,'old_groups':[groups[i]['id'] for i in indexes],
                        'preserved_rules':family['rules'],'physical_schedules':family['schedule_ids']})
        groups=rebuilt;bindings[gid]=family
    return {'groups':groups},bindings,changes


def validate_metric_outline(outline,remaining,obligations,*,owner,locked_rules=(),existing_metrics=(),reused_tasks=(),existing_schedules=None):
    """Validate an advisory plan against the actual unfulfilled obligations.

    A model can repeat an already proven dependency as if it were new work.
    Only precisely identified, already compiled same-stage obligations can
    be removed from the *plan*. Unfulfilled rules and their original source
    evidence are never removed. An unknown or cross-stage ID is a concrete
    counterexample, not permission to move a business rule.
    """
    contract(outline,required=('groups',),label='指标分组',owner=owner)
    if not isinstance(outline['groups'],list):raise ProgramError('指标分组须列表',owner=owner)
    allowed=set(remaining);locked={rid for rid in locked_rules if rid not in allowed and rid in obligations and obligations[rid]['phase']==owner}
    existing=set(existing_metrics);declared=set();covered=set();ids=set();formula_groups={};groups=[];changes=[];renames={}
    schedules=existing_schedules or {};schedule_rules=defaultdict(set)
    for sid,s in schedules.items():
        for rid in s.get('rules',[]):schedule_rules[rid].add(sid)
    def schedule_ref(value):
        if value in schedules:return value
        matches=schedule_rules.get(value,set())
        return next(iter(matches)) if len(matches)==1 else None
    for original in outline['groups']:
        contract(original,required=('id','purpose','rules','metrics'),optional=('depends_on','existing_metric_refs','existing_schedule_refs'),label='局部指标组',owner=owner)
        group=deepcopy(original);gid=group['id']
        if not isinstance(gid,str) or not re.fullmatch(r'[A-Za-z0-9_\-]+',gid) or gid in ids:raise ProgramError('指标组ID无效/重复',owner=owner)
        ids.add(gid);r=names(group['rules'],'指标组条款',owner,nonempty=False)
        invalid=sorted(set(r)-allowed-locked)
        if invalid:
            actual={rid:{'status':'其他阶段' if obligations[rid]['phase']!=owner else '非本次待编译义务',
                         'actual_owner':obligations[rid]['phase'],'quote':obligations[rid]['quote']} if rid in obligations else {'status':'原文中不存在该条款ID'} for rid in invalid}
            raise ProgramError(f'指标组 {gid} 引用了不属于本次待编译任务的条款 {invalid}；实际剩余条款为 {sorted(allowed)}',
                owner=owner,kind='coverage',rules=invalid,details={'group_id':gid,'invalid_rule_ids':actual,'remaining_rule_ids':sorted(allowed),'already_compiled_rule_ids':sorted(locked)})
        metrics=group['metrics']
        if not isinstance(metrics,dict):raise ProgramError('指标组需要名称/用途映射',owner=owner)
        removed=[rid for rid in r if rid in locked];r=[rid for rid in r if rid in allowed]
        prior_refs=names(group.get('existing_metric_refs',[]),'已有指标引用',owner,nonempty=False)
        known_metrics=sorted((set(metrics)&existing)|set(prior_refs));metrics={k:v for k,v in metrics.items() if k not in existing}
        if removed:
            # The old advisory output IDs may describe already calculated
            # work. Open the actual remaining outputs instead of copying them.
            metrics={}
            changes.append({'group':gid,'already_compiled_rules':removed,'remaining_rules':r,'action':'只保留真实未完成义务并重新确定执行指标' if r else '移除重复规划，保留既有计算及实际覆盖凭据'})
        if not r:
            if metrics:raise ProgramError(f'指标组 {gid} 声明新指标 {sorted(metrics)}，却未引用任何本次待编译原文条款',owner=owner,kind='coverage',
                details={'group_id':gid,'proposed_metric_ids':sorted(metrics),'remaining_rule_ids':sorted(allowed),'available_metric_ids':sorted(existing)})
            if known_metrics and not removed:changes.append({'group':gid,'existing_metric_refs':known_metrics,'action':'已核验依赖直接引用，不重复编译'})
            continue
        for rid in r:
            rule=remaining[rid]
            if rule.get('formula') or re.search(r'超额累进|超額累進|累进阶梯',rule['quote']):
                if rid in formula_groups:raise ProgramError(f'同一金额算式条款 {rid} 必须在一个实际计算组实现，不重复分组',owner=owner,kind='coverage',rules=[rid],details={'groups':[formula_groups[rid],gid]})
                formula_groups[rid]=gid
        if duplicate:=declared&set(metrics):raise ProgramError(f'不同未编译组重复声明新的指标：{sorted(duplicate)}',owner=owner,kind='contract',details={'group_id':gid,'duplicate_metric_ids':sorted(duplicate)})
        declared.update(metrics);covered.update(r);group.update(rules=r,metrics=metrics)
        if known_metrics:group['existing_metric_refs']=known_metrics
        if f'adaptive/{owner}/group/{gid}' in reused_tasks:
            new_id='remaining_'+fingerprint({'completed_group':gid,'remaining_rules':sorted(r)})[:14]
            renames[gid]=new_id;group['id']=new_id
            changes.append({'group':gid,'remaining_group':new_id,'action':'保留真实新义务，用新编制任务ID区分已经通过的旧组，不重用旧审批或公式'})
        groups.append(group)
    if covered!=allowed:
        missing=sorted(allowed-covered)
        raise ProgramError(f'指标组漏掉实际待编译规则：{missing}',owner=owner,kind='coverage',rules=missing,
            details={'missing':missing,'remaining_rule_ids':sorted(allowed),'planned_rule_ids':sorted(covered)})
    # A planner may use an "existing" role to name an output that becomes
    # available after another real group. Resolve the actual producer from
    # the normalized graph, rather than repeatedly rejecting the wording.
    # A name absent from both the current graph and actual planned outputs
    # remains a concrete technical counterexample.
    metric_owners={mid:g['id'] for g in groups for mid in g['metrics']}
    for group in groups:
        refs=set(group.get('existing_metric_refs',[]));unknown=refs-existing-set(metric_owners)
        # A precompiled physical rate table is an available parameter, not a
        # per-object metric. Models sometimes cite its original row rule IDs
        # as if they were metric IDs. Correct only exact, uniquely evidenced
        # associations with a real already-compiled schedule; preserve every
        # actual missing metric and substantive remaining rule.
        resolved={ref:schedule_ref(ref) for ref in unknown if schedule_ref(ref)}
        schedule_refs=names(group.get('existing_schedule_refs',[]),'已编译实际参数表引用',owner,nonempty=False)
        explicit={ref:schedule_ref(ref) for ref in schedule_refs}
        invalid_schedules=sorted(ref for ref,sid in explicit.items() if sid is None)
        if invalid_schedules:raise ProgramError(f'分组 {group["id"]} 引用了不存在或不唯一的已编译参数表 {invalid_schedules}',owner=owner,kind='contract',rules=group['rules'],details={'group_id':group['id'],'unknown_schedule_refs':invalid_schedules,'available_schedules':sorted(schedules)})
        if resolved or explicit:
            refs-=set(resolved);unknown-=set(resolved);group['existing_metric_refs']=sorted(refs)
            group['existing_schedule_refs']=sorted(set(resolved.values())|set(explicit.values()))
            if resolved:changes.append({'group':group['id'],'actual_schedule_refs':resolved,'action':'已独立编译的参数表及其原文编号不是指标；保留其真实表引用，后续公式使用实际schedule，不重新编制参数或移除义务'})
        if unknown:raise ProgramError(f'分组 {group["id"]} 引用了当前既没有已核验结果、也没有实际编制组的指标 {sorted(unknown)}',owner=owner,kind='contract',rules=group['rules'],details={'group_id':group['id'],'unknown_refs':sorted(unknown),'available_metrics':sorted(existing),'planned_metric_owners':metric_owners})
        future={mid:metric_owners[mid] for mid in refs-existing if metric_owners[mid]!=group['id']}
        own=refs&set(group['metrics'])
        if own:group['existing_metric_refs']=sorted(refs-own)
        if 'depends_on' in group or future:
            deps=names(group.get('depends_on',[]),'指标组依赖ID',owner,nonempty=False)
            group['depends_on']=list(dict.fromkeys([*(renames.get(x,x) for x in deps),*future.values()]))
        if future:changes.append({'group':group['id'],'actual_forward_refs':future,'action':'先执行实际计划中的生产组，再引用通过的指标；不重新造参数或公式'})
    ids.update(renames.values())
    if any('depends_on' in g for g in groups):
        active={g['id'] for g in groups};pending=[]
        for group in groups:
            deps=names(group.get('depends_on',[]),'指标组依赖ID',owner,nonempty=False)
            unknown=set(deps)-ids
            resolved={ref:schedule_ref(ref) for ref in unknown if schedule_ref(ref)}
            if resolved:
                group['existing_schedule_refs']=sorted(set(group.get('existing_schedule_refs',[]))|set(resolved.values()))
                deps=[ref for ref in deps if ref not in resolved];group['depends_on']=deps;unknown-=set(resolved)
                changes.append({'group':group['id'],'actual_schedule_dependencies':resolved,'action':'实际参数表已编译，不再等待不存在的指标组；保留真实参数依赖'})
            if unknown or group['id'] in deps:
                raise ProgramError(f'指标组 {group["id"]} 的依赖不存在或依赖自身：{sorted(unknown or {group["id"]})}',owner=owner,kind='contract',details={'group_id':group['id'],'declared_dependencies':deps,'actual_group_ids':sorted(ids)})
            group['depends_on']=[x for x in deps if x in active];pending.append(group)
        ordered=[];done=set()
        while pending:
            next_group=next((g for g in pending if set(g['depends_on'])<=done),None)
            if not next_group:
                raise ProgramError('实际指标分组形成循环依赖；应合并同一行级计算/汇总的义务或重新按基础指标、参数和下游公式规划，不能猜测中间值',owner=owner,kind='contract',details={'group_dependencies':{g['id']:g['depends_on'] for g in pending}})
            pending.remove(next_group);ordered.append(next_group);done.add(next_group['id'])
        if [g['id'] for g in ordered]!=[g['id'] for g in groups]:changes.append({'dependency_order':[g['id'] for g in ordered],'action':'按实际声明的DAG先编译前置组'})
        groups=ordered
    outline['groups']=groups
    return changes


def _unscoped_expression_refs(expr,kind):
    """References outside a query's own value/where record scope."""
    if isinstance(expr,dict):
        if set(expr)=={kind} and isinstance(expr[kind],str):return {expr[kind]}
        if set(expr)=={'query'} and isinstance(expr['query'],dict):return _unscoped_expression_refs(expr['query'].get('match',{}),kind)
        return set().union(*(_unscoped_expression_refs(x,kind) for x in expr.values()))
    if isinstance(expr,list):return set().union(*(_unscoped_expression_refs(x,kind) for x in expr))
    return set()


def inline_actual_row_metrics(fragment,datasets,primary,primary_outputs,obligations):
    """Inline real candidate row helpers only into their actual record queries.

    Models naturally name intermediate row calculations. Such a name does
    not imply a fictitious physical column or a primary scalar. Preserve
    its exact expression, source rules and literal factor path when every
    consumer has the same proven physical row context. No guessed business
    expression, aggregation, record, or source value is introduced.
    """
    if not isinstance(fragment.get('formula_bindings'),dict):return []
    metrics=fragment['metrics'];main=set(datasets.get(primary,{}).get('fields',{}));row_defs={}
    for mid,m in metrics.items():
        fields=_unscoped_expression_refs(m.get('expr'),'field')
        if not fields-main:continue
        matches=[name for name,ds in datasets.items() if name!=primary and fields<=set(ds.get('fields',{}))]
        if len(matches)!=1:return []
        row_defs[mid]=matches[0]
    if not row_defs:return []
    while True:
        added=False
        for mid,m in metrics.items():
            if mid in row_defs:continue
            deps=_unscoped_expression_refs(m.get('expr'),'ref')&set(row_defs)
            if deps:
                sources={row_defs[d] for d in deps}
                if len(sources)!=1:return []
                row_defs[mid]=next(iter(sources));added=True
        if not added:break
    if set(primary_outputs)&set(row_defs):return []  # the advisory plan needs row regrouping first
    candidate=deepcopy(fragment);expanded={};expanded_rules={}
    class UnprovenScope(Exception):pass
    def expand(mid,stack=()):
        if mid in expanded:return expanded[mid]
        if mid in stack:raise UnprovenScope()
        used={mid}
        def walk(x):
            if isinstance(x,dict):
                if set(x)=={'query'}:raise UnprovenScope()  # a nested query has different scope
                if set(x)=={'ref'} and x['ref'] in row_defs:
                    dep=x['ref']
                    if row_defs[dep]!=row_defs[mid]:raise UnprovenScope()
                    value=expand(dep,(*stack,mid));used.update(expanded_rules[dep]);return deepcopy(value)
                return {k:walk(v) for k,v in x.items()}
            if isinstance(x,list):return [walk(v) for v in x]
            return x
        value=walk(candidate['metrics'][mid]['expr']);expanded[mid]=value;expanded_rules[mid]=used;return value
    hits=defaultdict(lambda:defaultdict(list));used_all=set()
    def rewrite(node,consumer,used,path=(),scope=None):
        if isinstance(node,dict):
            if set(node)=={'ref'} and node['ref'] in row_defs:
                mid=node['ref']
                if scope!=row_defs[mid]:raise UnprovenScope()
                value=expand(mid);used.update(expanded_rules[mid]);hits[consumer][mid].append(list(path));return deepcopy(value)
            # Models may repeat the exact row predicate directly inside a
            # query instead of using its helper name. This is the same real
            # row expression, not a new scalar output. Transfer its source
            # obligations only for an exact AST in the proven physical scope.
            identical=[mid for mid,source in row_defs.items() if scope==source and node==expand(mid)]
            if identical:
                for mid in identical:used.update(expanded_rules[mid]);hits[consumer][mid].append(list(path))
                return deepcopy(node)
            if set(node)=={'query'} and isinstance(node['query'],dict):
                q=node['query'];ds=q.get('dataset');row_source=primary if ds in ('$project','$population') else ds
                return {'query':{k:rewrite(v,consumer,used,(*path,'query',k),row_source if k in ('value','where') else scope) for k,v in q.items()}}
            return {k:rewrite(v,consumer,used,(*path,k),scope) for k,v in node.items()}
        if isinstance(node,list):return [rewrite(v,consumer,used,(*path,i),scope) for i,v in enumerate(node)]
        return node
    try:
        for mid,m in candidate['metrics'].items():
            if mid in row_defs:continue
            used=set();m['expr']=rewrite(m['expr'],mid,used);used_all.update(used)
            if used:m['rules']=list(dict.fromkeys([*m['rules'],*(r for k in sorted(used) for r in metrics[k]['rules'])]))
        for i,check in enumerate(candidate['checks']):
            used=set();check['expr']=rewrite(check['expr'],f'@check:{i}',used);used_all.update(used)
            if used:check['rules']=list(dict.fromkeys([*check['rules'],*(r for k in sorted(used) for r in metrics[k]['rules'])]))
        if used_all!=set(row_defs):raise UnprovenScope()
        for rid,binding in candidate['formula_bindings'].items():
            if not obligations.get(rid,{}).get('formula'):continue
            target=binding.get('target');symbols=binding.get('symbols',{})
            if target in row_defs:raise UnprovenScope()  # require an explicit aggregate formula target
            selected={sym:expr['ref'] for sym,expr in symbols.items() if isinstance(expr,dict) and set(expr)=={'ref'} and expr['ref'] in row_defs}
            if not selected:continue
            base=binding.get('path',[])
            if not base:
                prefixes=set()
                for mid in selected.values():
                    for path in hits[target][mid]:
                        matches=[tuple(path[:i+2]) for i in range(len(path)-1) if path[i:i+2]==['query','value']]
                        if matches:prefixes.add(matches[-1])
                if len(prefixes)!=1:raise UnprovenScope()
                base=list(next(iter(prefixes)));binding['path']=base
            for sym,mid in selected.items():
                actual=[path[len(base):] for path in hits[target][mid] if len(path)>len(base) and path[:len(base)]==base]
                if not actual:raise UnprovenScope()
                symbols[sym]={'path':actual[0]}
        candidate['metrics']={k:m for k,m in candidate['metrics'].items() if k not in row_defs}
    except (UnprovenScope,KeyError,TypeError,ValueError):return []
    fragment.update(candidate)
    return [{'actual_row_metric':mid,'dataset':row_defs[mid],'consuming_queries':{k:v[mid] for k,v in hits.items() if mid in v},'source_rules':metrics[mid]['rules']} for mid in sorted(row_defs)]


def inherit_explicit_same_record_membership(fragment,available,obligations,datasets):
    """An explicitly same-set mean must sum and count the very same rows.

    Copy only proven missing conjuncts from an already validated count
    query, when the actual source defines both named symbols on the same
    qualified record set. Never assume every sum/count quotient has the
    same population, or discard a different explicit condition.
    """
    result=[];all_metrics={**available.get('metrics',{}),**fragment['metrics']}
    qualified=r'(?:有效|合格|已复核|已确认|已审核|符合条件的)(?:工单|订单|质检(?:记录|事件)?|业务明细|记录|事件|明细|交易|任务|单据|样本)'
    def predicates(expr):
        if expr is True or expr is None:return set()
        if isinstance(expr,dict) and expr.get('op')=='and':return set().union(*(predicates(x) for x in expr['args']))
        return {fingerprint(expr)}
    for rid,b in fragment['formula_bindings'].items():
        rule=obligations.get(rid,{})
        if not rule.get('formula') or not isinstance(b,dict):continue
        symbols=b.get('symbols',{})
        try:expr=parse_literal_formula(rule['formula'],symbols)
        except ProgramError:continue
        if expr.get('op')!='div' or len(expr.get('args',[]))!=2 or any(not isinstance(a,dict) or set(a)!={'ref'} for a in expr['args']):continue
        numerator,denominator=(a['ref'] for a in expr['args'])
        if numerator not in fragment['metrics'] or denominator not in available.get('metrics',{}):continue
        symbolic={str(v['ref']):normalized(k) for k,v in symbols.items() if isinstance(v,dict) and set(v)=={'ref'}}
        original=normalized(rule['quote']);sets=[]
        for mid in (numerator,denominator):
            if mid not in symbolic:break
            hit=re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbolic[mid])+r'(?:为|=)([^,;。]+)',original)
            label=re.search(qualified,hit[1]) if hit else None
            if not label:break
            sets.append(label[0])
        if len(sets)!=2 or sets[0]!=sets[1]:continue
        nq=fragment['metrics'][numerator]['expr'].get('query') if isinstance(fragment['metrics'][numerator]['expr'],dict) else None
        dq=all_metrics[denominator]['expr'].get('query') if isinstance(all_metrics[denominator]['expr'],dict) else None
        if not isinstance(nq,dict) or not isinstance(dq,dict) or nq.get('dataset')!=dq.get('dataset') or nq.get('aggregate')!='sum' or dq.get('aggregate') not in ('count','count_distinct'):continue
        if dq['aggregate']=='count_distinct':
            grain=datasets.get(dq['dataset'],{}).get('grain',{});value=dq.get('value',{})
            if grain.get('kind')!='unique' or not isinstance(value,dict) or set(value)!={'field'} or grain.get('keys')!=[value['field']] or grain.get('duplicates')!='error':continue
        before={'match':deepcopy(nq.get('match',{})),'where':deepcopy(nq.get('where',True))}
        after={'match':deepcopy(dq.get('match',{})),'where':deepcopy(dq.get('where',True))}
        if before==after:continue
        if not all(k in after['match'] and after['match'][k]==x for k,x in before['match'].items()) or not predicates(before['where'])<=predicates(after['where']):
            raise ProgramError('原文明确平均数的分子、分母来自同一个有效记录集合；当前实际查询有不同筛选，不能自行增删业务条件',owner=rule['phase'],kind='coverage',rules=[rid],details={'actual_record_set':sets[0],'sum_metric':numerator,'count_metric':denominator,'actual_sum_selection':before,'verified_count_selection':after})
        nq['match']=after['match']
        if 'where' in dq:nq['where']=after['where']
        else:nq.pop('where',None)
        result.append({'rule':rid,'actual_record_set':sets[0],'sum_metric':numerator,'verified_count_metric':denominator,'before':before,'after':after,'original_quote':rule['quote']})
    return result


def bind_existing_count_definitions(fragment,available,group_rules,obligations):
    """Keep an actual naming definition connected to an existing count.

    Source statements such as `N = 合格记录数量` often arrive after the
    exact count has already been independently compiled. The original
    definition is executed through its real downstream reference, not a
    second count or an unrelated check solely to obtain another rule ID.
    """
    result=[];bindings=fragment.get('formula_bindings',{});existing=available.get('metrics',{})
    for rid in group_rules:
        r=obligations[rid]
        if r.get('formula'):continue
        quote=normalized(r['quote']).rstrip('。')
        m=re.fullmatch(r'(?P<lhs>[^=;。]+)=(?P<label>(?:有效|合格|已复核|已确认|已审核)(?:工单|订单|质检(?:事件|记录)?|记录|事件|明细|交易|任务|单据|样本))(?:数量|总数|数|条数|笔数|件数|次数)',quote)
        if not m:continue
        symbol=re.search(r'([A-Za-z][A-Za-z0-9_]*)$',m['lhs']);targets=set()
        b=bindings.get(rid,{})
        if isinstance(b,dict) and isinstance(b.get('target'),str) and b['target'] in existing:targets.add(b['target'])
        if symbol:
            for binding in bindings.values():
                if not isinstance(binding,dict):continue
                for label,expr in binding.get('symbols',{}).items():
                    if normalized(label)==symbol[1] and isinstance(expr,dict) and set(expr)=={'ref'} and expr['ref'] in existing:targets.add(expr['ref'])
        if len(targets)!=1:continue
        target=next(iter(targets));metric=existing[target];expr=metric.get('expr',{})
        query=expr.get('query') if isinstance(expr,dict) else None
        if not isinstance(query,dict) or query.get('aggregate') not in ('count','count_distinct') or m['label'] not in normalized(metric.get('label','')):continue
        consumers=[]
        for mid,item in fragment['metrics'].items():
            if target in _metric_refs(item['expr']):
                if rid not in item['rules']:item['rules'].append(rid)
                consumers.append(mid)
        if consumers:result.append({'rule':rid,'actual_count_metric':target,'actual_query':query,'consuming_metrics':consumers,'original_quote':r['quote']})
    return result


def _record_only_label(value):
    """A row attribute is not an aggregate merely because its label mentions rows."""
    label=str(value.get('label','') if isinstance(value,dict) else value)
    return bool(re.search(r'(?:每|逐)(?:条|笔|行|张|单)|单(?:条|笔|行|张)',label)
                and not re.search(r'合计|汇总|总额|总数|数量|计数|平均|求和|累计|\bsum\b|\bcount\b',label,re.I))


def _actual_record_field_rules(catalog,datasets,primary,group,obligations):
    """Locate explicitly independent, record-local physical fields in a plan.

    A source saying two fields are independent is not a request for a scalar
    lookup. Require the real column heading, the source's explicit prohibition
    of inference/rewriting, and the plan's record-level (not aggregate) label.
    This is deliberately not a name-based inference about the business domain.
    """
    if group.get('record_scope'):return []
    found=[]
    for mid,value in group.get('metrics',{}).items():
        if not _record_only_label(value):continue
        label=normalized(value.get('label','') if isinstance(value,dict) else value)
        matches=[]
        for ds,data in datasets.items():
            if ds==primary or not data.get('grain',{}).get('keys'):continue
            for field,headings in _physical_field_names(catalog,data).items():
                for heading in sorted(headings):
                    if not heading or heading not in label:continue
                    rules=[]
                    for rid in group['rules']:
                        quote=normalized(obligations.get(rid,{}).get('quote',''))
                        if not re.search(r'独立字段|字段(?:相互|彼此)?独立',quote):continue
                        # The preserved field must be the actual subject of the
                        # prohibition, not merely another field in the sentence.
                        restriction=re.search(r'(?:不能|不得|不可|禁止|不应)([^。；;]+)',quote)
                        if restriction and heading in restriction[1] and re.search(r'推断|推定|反推|推算|改写|替代',restriction[1]):rules.append(rid)
                    if rules:matches.append({'metric':mid,'dataset':ds,'field':field,'heading':heading,'source_rules':rules})
        if len(matches)==1:found.append(matches[0])
    return found


def bind_actual_record_field_consumers(fragment,group,*,owner='project_policy'):
    """Carry raw-field authority into the real row calculation, not a fake scalar.

    The only automatic augmentation here is a source-rule link on an already
    executable consuming query. No calculation, field value or aggregation is
    manufactured. Every candidate still goes through independent review.
    """
    proof=group.get('record_scope',{});bindings=proof.get('field_preservation',[])
    if not bindings:return []
    metrics=fragment['metrics'];changes=[]
    def queries(value):
        if isinstance(value,dict):
            if set(value)=={'query'} and isinstance(value['query'],dict):yield value['query']
            for child in value.values():yield from queries(child)
        elif isinstance(value,list):
            for child in value:yield from queries(child)
    for binding in bindings:
        ds=binding['dataset'];field=binding['field'];mid=binding['metric'];rules=binding['source_rules']
        consumers=[]
        for name,metric in metrics.items():
            if name==mid or not set(metric['rules'])&set(binding['consumer_rules']):continue
            if any(q.get('dataset')==ds and q.get('aggregate') not in (None,'unique') and field in (
                    _unscoped_expression_refs(q.get('value'),'field')|_unscoped_expression_refs(q.get('where'),'field'))
                   for q in queries(metric['expr'])):consumers.append(name)
        if not consumers:
            raise ProgramError(f'原文要求保留每条记录的实际「{binding["heading"]}」，但当前负责计算的汇总指标没有在实际明细查询中使用该字段。不能把多条记录压成主对象唯一值，也不能用另一个字段推断',
                owner=owner,kind='coverage',rules=rules,dataset=ds,metric=mid,
                details={'actual_record_field':binding,'required_action':'在同一实际记录查询的value/where引用原始字段，再按已核验的实际记录集合汇总'})
        if mid in metrics:
            # A redundant advisory scalar can be removed only when the real
            # consuming calculation already uses the physical field and no
            # executable expression or original formula binding depends on it.
            refs=set().union(*(_metric_refs(m['expr']) for name,m in metrics.items() if name!=mid),
                             *(_metric_refs(c['expr']) for c in fragment['checks']),_metric_refs(fragment['formula_bindings']))
            target=any(b.get('target')==mid for b in fragment['formula_bindings'].values())
            q=metrics[mid].get('expr',{}).get('query',{})
            if mid in refs or target or q.get('dataset')!=ds or q.get('aggregate')!='unique' or q.get('value')!={'field':field} or set(metrics[mid]['rules'])-set(rules)-set(group['rules']):
                raise ProgramError(f'逐条字段「{binding["heading"]}」仍被错误地声明为主对象标量；应在实际明细查询内保留原值后汇总',
                    owner=owner,kind='contract',rules=rules,dataset=ds,metric=mid,details={'actual_record_field':binding})
            # Do not discard otherwise unrepresented source obligations.
            other_rules=set().union(*(set(m['rules']) for name,m in metrics.items() if name!=mid),*(set(c['rules']) for c in fragment['checks']))
            if set(metrics[mid]['rules'])-set(rules)-other_rules:
                raise ProgramError('逐条字段的错误标量仍承担其他实际规则；需把这些规则落实到真正的行级计算中，不能直接删除',owner=owner,kind='coverage',rules=metrics[mid]['rules'])
            del metrics[mid]
        for rid in rules:
            if not any(rid in metrics[name]['rules'] for name in consumers):
                if len(consumers)!=1:raise ProgramError('多个真实计算使用该逐条字段，需明确原文责任，不自动选择一个',owner=owner,kind='coverage',rules=[rid])
                metrics[consumers[0]]['rules'].append(rid)
        changes.append({'actual_record_field':binding,'consuming_metrics':consumers,'removed_scalar':mid not in metrics})
    return changes


class MetricDependencyQueue:
    """Schedule actual uncompiled groups, including dependencies found in DSL.

    An outline is advisory. A real forward reference to another planned
    metric is not missing business data, and cannot be fixed by inventing a
    constant or repeatedly asking the model to compile the wrong group.
    """
    def __init__(self,groups,owner):
        self.pending=list(groups);self.owner=owner
        self.dependencies={g['id']:set(g.get('depends_on',[])) for g in groups}

    def next(self):
        active={g['id'] for g in self.pending}
        ready=next((g for g in self.pending if not (self.dependencies[g['id']]&active)),None)
        if ready is None:
            raise ProgramError('实际指标分组存在循环依赖，不能用默认值或重复请求绕过；需合并互相依赖的实际计算或重编真实依赖图',owner=self.owner,kind='contract',
                details={'group_dependencies':{g['id']:sorted(self.dependencies[g['id']]&active) for g in self.pending},'local_attempts_exhausted':True})
        self.pending.remove(ready);return ready

    def missing_dependencies(self,fragment,available):
        owners={mid:g['id'] for g in self.pending for mid in g.get('metrics',{})}
        # A candidate may also prematurely define a metric owned by another
        # planned group, using an out-of-scope or invented parameter. It is
        # still that group's real dependency; do not let a local helper name
        # erase the already planned ownership.
        known=set(available.get('metrics',{}))
        refs=set().union(*(_metric_refs(m.get('expr')) for m in fragment.get('metrics',{}).values()),
                        *(_metric_refs(c.get('expr')) for c in fragment.get('checks',[])))
        return {mid:owners[mid] for mid in sorted(refs-known) if mid in owners}

    def defer(self,group,missing):
        active={g['id'] for g in self.pending};needed=set(missing.values())
        if not needed or not needed<=active or not (needed-self.dependencies[group['id']]):
            raise ProgramError('当前实际依赖已无法继续重排；不能重复提交同一个未解决的前置指标',owner=self.owner,kind='contract',
                details={'group':group['id'],'missing_dependencies':missing,'actual_pending_groups':sorted(active),'local_attempts_exhausted':True})
        self.dependencies[group['id']].update(needed)
        # Prioritize the actual blocker and its declared prerequisite chain,
        # not every unrelated ready group. Resume the deferred group next.
        closure=set(needed);todo=list(needed)
        while todo:
            more=(self.dependencies[todo.pop()]&active)-closure
            closure.update(more);todo.extend(more)
        self.pending=[g for g in self.pending if g['id'] in closure]+[group]+[g for g in self.pending if g['id'] not in closure]

    def record_scope_conflict(self,group,fragment,datasets,primary):
        """Detect an actual record-local factor wrongly planned as a scalar.

        Only real unscoped field references and a unique actual child dataset
        with one declared consuming group authorize automatic coalescence.
        A legitimate primary lookup or ambiguous owner is not rewritten.
        """
        primary_fields=set(datasets.get(primary,{}).get('fields',{}));affected={}
        for mid,m in fragment.get('metrics',{}).items():
            fields=_unscoped_expression_refs(m.get('expr'),'field')
            if fields-primary_fields:affected[mid]=sorted(fields)
        if not affected:return None
        # One group may already contain genuine per-object aggregates and
        # incorrectly advertise several separate child-row predicates as
        # primary scalars. This is not a missing cross-group dependency.
        # Reopen only the invalid advisory outputs from the actual candidate;
        # retain all substantive rules, all genuine aggregate outputs, and
        # the exact child expressions as a scoped replan proof.
        row_sources={mid:[ds for ds,data in datasets.items() if ds!=primary and set(fs)<=set(data.get('fields',{}))] for mid,fs in affected.items()}
        expressions=fragment.get('metrics',{});planned=set(group.get('metrics',{}))
        def reads_child(expr):
            if isinstance(expr,dict):
                if set(expr)=={'query'} and expr['query'].get('dataset') in {v[0] for v in row_sources.values() if len(v)==1}:return True
                return any(reads_child(v) for v in expr.values())
            if isinstance(expr,list):return any(reads_child(v) for v in expr)
            return False
        if (planned&set(affected) and all(len(ds)==1 for ds in row_sources.values()) and
                any(mid not in affected and mid in planned and reads_child(m.get('expr')) for mid,m in expressions.items())):
            actual={mid:{'dataset':row_sources[mid][0],'fields':fs,'expression':deepcopy(expressions[mid]['expr']),'rules':list(expressions[mid].get('rules',[]))} for mid,fs in affected.items()}
            return {'dataset':','.join(sorted({v['dataset'] for v in actual.values()})),'row_metrics':affected,
                    'producer':group['id'],'consumer':group['id'],'actual_fields':sorted({f for fs in affected.values() for f in fs}),
                    'actual_row_helpers':actual,'replan_reason':'当前组已含真实主对象汇总；这些实际子记录表达式不能作为独立主对象标量，保留各自真实数据集和原文义务，在其查询中实现。'}
        fields=set().union(*(set(x) for x in affected.values()))
        candidates=[name for name,ds in datasets.items() if name!=primary and fields<=set(ds.get('fields',{}))]
        origin=group.get('plan_origin',group['id']);consumers=[g for g in self.pending if origin in self.dependencies[g['id']]]
        if len(candidates)!=1 or len(consumers)!=1:return None
        return {'dataset':candidates[0],'row_metrics':affected,'producer':origin,'consumer':consumers[0]['id'],'actual_fields':sorted(fields)}

    def planned_record_field_conflict(self,group,catalog,datasets,primary,obligations):
        """Replan a proven row-field preservation obligation before model calls."""
        bindings=_actual_record_field_rules(catalog,datasets,primary,group,obligations)
        if not bindings:return None
        sources=set(b['dataset'] for b in bindings);origin=group['id'];consumers=set()
        if len(sources)!=1:return None
        for binding in bindings:
            matches=[]
            for other in [group,*self.pending]:
                if other['id']!=origin and origin not in self.dependencies[other['id']]:continue
                # Identify the actual consuming source rule, rather than
                # assuming all downstream count/average groups consume it.
                rules=[rid for rid in other['rules'] if rid not in binding['source_rules'] and binding['heading'] in normalized(obligations.get(rid,{}).get('quote',''))
                       and re.search(r'计算|确定|扣|取值|查表|汇总|合计|计入|累计|求和',obligations.get(rid,{}).get('quote',''))]
                if rules:matches.append((other['id'],rules))
            if len(matches)!=1:return None
            consumer,rules=matches[0];consumers.add(consumer);binding['consumer_rules']=rules
        if len(consumers)!=1:return None
        return {'dataset':next(iter(sources)),'row_metrics':{b['metric']:[b['field']] for b in bindings},'producer':origin,
                'consumer':next(iter(consumers)),'actual_fields':sorted({b['field'] for b in bindings}),
                'field_preservation':bindings}

    def merge_record_scope(self,group,proof):
        producer=group['id']
        same_group=proof['consumer']==producer
        consumer=group if same_group else next((g for g in self.pending if g['id']==proof['consumer']),None)
        if not consumer or proof['producer']!=producer or (not same_group and producer not in self.dependencies.get(consumer['id'],set())):
            raise ProgramError('实际记录级计算与汇总组依赖已变化，不能猜测新的指标作用域',owner=self.owner,kind='contract',details={'record_scope_evidence':proof})
        old={producer,consumer['id']};deps=(self.dependencies[producer]|self.dependencies[consumer['id']])-old
        metrics={**group.get('metrics',{}),**consumer.get('metrics',{})}
        row_only=set(proof['row_metrics'])|{mid for mid,label in metrics.items() if _record_only_label(label)}
        metrics={mid:label for mid,label in metrics.items() if mid not in row_only}
        merged={'id':'row_merge_'+fingerprint({'groups':sorted(old),'source':proof['dataset']})[:14],
                'purpose':group['purpose']+('；'+consumer['purpose'] if not same_group else '')+'；按实际明细行执行参数及公式后再汇总到主对象',
                'rules':list(dict.fromkeys(group['rules']+consumer['rules'])),'metrics':metrics,'depends_on':sorted(deps),
                'record_scope':{**proof,'removed_scalar_outputs':sorted(row_only),'required_primary_outputs':list(metrics)}}
        if not same_group:self.pending.remove(consumer)
        for gid,required in self.dependencies.items():
            if gid not in old and required&old:required.difference_update(old);required.add(merged['id'])
        for gid in old:self.dependencies.pop(gid,None)
        self.dependencies[merged['id']]=deps
        self.pending.insert(0,merged)
        return merged


def native_progressive_contract(catalog,family,available,obligations):
    """A small binding schema; the program, not the model, builds tier DSL."""
    selected={sid:available['schedules'][sid] for sid in family['schedule_ids'] if sid in available['schedules']}
    if len(selected)!=len(family['schedule_ids']):return None
    numeric={mid:m['label'] for mid,m in available['metrics'].items() if m.get('type')=='number'}
    if not numeric:return None
    tables={s['layout']['table'] for s in selected.values()}
    actual=native_interval_layouts(catalog)
    if not tables<=set(actual):return None
    rate_sources={}
    for sid,s in selected.items():
        table=s['layout']['table']
        form=next((f for f in actual[table]['forms'] if f['layout']==s['layout']),None)
        if not form:return None
        rate_sources[sid]={'table':table,'title':actual[table]['title'],'rate_label':form['rate_label'],'axis':form['axis']}
    if family.get('kind')=='reference_factor':
        raw=family['value_metric']
        if raw not in numeric:return None
        return {'mode':'schedule_cases','schedules':rate_sources,'base_candidates':[raw],'required_base':raw,
                'output':'rate','fallback':family['fallback']}
    mentions={term for rid in family['rules'] for term in ('计算基数','计提基数','阶梯基数','计奖基数','计佣基数','奖金基数') if term in normalized(obligations[rid]['quote'])}
    base_candidates=[mid for mid,label in numeric.items() if any(term in normalized(label) for term in mentions)]
    if mentions and not base_candidates:
        # A named calculation base cannot be replaced by any convenient raw
        # numeric field just because its prerequisite has not been compiled.
        return None
    # A real rate-axis category can be expanded by the compiler. Do not
    # duplicate both columns in the model's region/table binding.
    options=[]
    for mid,table_axes in _native_age_axes(available['metrics'],actual,tables).items():
        if set(table_axes)!=tables:continue
        mapping={}
        for tid,axes in table_axes.items():
            branches={}
            for label,layouts in axes.items():
                ids=[sid for sid,s in selected.items() if s['layout']['table']==tid and fingerprint(s['layout']) in layouts]
                if len(ids)!=1:break
                branches[label]=ids[0]
            if len(branches)!=len(axes):break
            mapping[tid]=branches
        if set(mapping)==tables and {sid for branches in mapping.values() for sid in branches.values()}==set(selected):
            options.append((mid,mapping))
    direct={'mode':'schedule_cases','schedules':rate_sources,'base_candidates':base_candidates or list(numeric),
            'required_base':base_candidates[0] if len(base_candidates)==1 else None}
    if len(options)==1:
        mid,mapping=options[0]
        direct.update(mode='table_age',age_metric=mid,rate_columns=mapping)
    return direct


def build_native_progressive_fragment(family,binding,available,domains,proof,*,owner):
    contract(binding,required=('base_metric','selectors','cases'),label='原生累进金额来源绑定',owner=owner)
    base=binding['base_metric']
    if base not in proof['base_candidates'] or proof.get('required_base') and base!=proof['required_base']:
        raise ProgramError('累进基数必须引用实际已有并符合原文的数值指标',owner=owner,kind='binding',
            details={'received':base,'actual_base_candidates':proof['base_candidates'],'source_required_base':proof.get('required_base')})
    selectors=names(binding['selectors'],'类别选择器',owner,nonempty=False)
    if any(s not in domains or s==proof.get('age_metric') for s in selectors):
        raise ProgramError('选择器必须引用实际观测域ID，不得重复绑定程序已证明的费率类别轴',owner=owner,kind='binding',
                           details={'actual_categories':list(domains),'automatic_axis':proof.get('age_metric')})
    exprs=[{'key':s[4:]} if s.startswith('key:') else {'ref':s} for s in selectors]
    table_mode=proof['mode']=='table_age';target_field='table' if table_mode else 'schedule'
    targets=set(proof['rate_columns'] if table_mode else proof['schedules'])
    cases=binding['cases']
    if not isinstance(cases,list) or not cases:raise ProgramError('必须列出非空实际类别到制度表的绑定',owner=owner,kind='coverage')
    selected=set();seen=set();expanded=[]
    for case in cases:
        contract(case,required=('values',target_field),label='实际类别费率绑定',owner=owner)
        values=case['values'];target=case[target_field]
        if not isinstance(values,list) or len(values)!=len(selectors) or any(isinstance(x,(list,dict)) for x in values) or target not in targets:
            raise ProgramError('类别绑定值、维度数或实际制度表ID不符',owner=owner,kind='coverage',details={'case':case,'actual_targets':sorted(targets),'selectors':selectors})
        ident=fingerprint(values)
        if ident in seen:raise ProgramError('同一个实际类别组合不得重复指定制度表',owner=owner,kind='coverage',details={'values':values})
        seen.add(ident);selected.add(target)
        if table_mode:expanded.extend({'values':[*values,label],'schedule':sid} for label,sid in proof['rate_columns'][target].items())
        else:expanded.append({'values':values,'schedule':target})
    if targets!=selected:raise ProgramError('原文所需制度表分支尚未完整绑定；未匹配当前对象的真实制度分支也不能无证据删除',owner=owner,kind='coverage',
        details={'missing_targets':sorted(targets-selected),'actual_targets':sorted(targets)})
    if table_mode:exprs.append({'ref':proof['age_metric']})
    tier={'value':{'ref':base},'output':proof.get('output','amount')}
    if exprs:tier.update(selectors=exprs,cases=expanded)
    elif len(expanded)==1:tier['schedule']=expanded[0]['schedule']
    else:raise ProgramError('多张制度表需要真实类别选择器，不能默认取一张表',owner=owner,kind='coverage')
    is_factor=family.get('kind')=='reference_factor'
    ident=('source_project_factor:' if is_factor else 'source_progressive_amount:')+fingerprint({'rules':sorted(family['rules']),'schedules':family['schedule_ids']})[:14]
    result=_empty_fragment()
    expr={'op':'if','args':[{'op':'is_missing','args':[{'ref':base}]},{'num':proof['fallback']},{'tier':tier}]} if is_factor else {'tier':tier}
    result['metrics'][ident]={'label':family['subject']+('（原文缺值及分类整档系数）' if is_factor else '（原文超额累进）'),
                              'expr':expr,'type':'number','rules':family['rules'],'owner':owner}
    return result


def _merge_map(target,incoming,label,owner):
    if not isinstance(incoming,dict):raise ProgramError(f'{label} 需对象',owner=owner)
    clash=set(target)&set(incoming)
    if clash:raise ProgramError(f'{label} 重复声明：{sorted(clash)}',owner=owner)
    target.update(deepcopy(incoming))


def _validate_fragment(fragment,owner,*,funding=False,period=None):
    contract(fragment,required=FRAGMENT_FIELDS+ (('funding',) if funding else ()),label=f'{owner} 计算片段',owner=owner)
    if not isinstance(fragment['checks'],list):raise ProgramError('检查项必须为列表',owner=owner)
    for k in ('metrics','parameters','schedules','formula_bindings'):
        if not isinstance(fragment[k],dict):raise ProgramError(f'{owner}/{k} 必须为对象',owner=owner)
    canonical_program(fragment,period)
    for metric in fragment['metrics'].values():
        if not isinstance(metric,dict):raise ProgramError('指标必须为对象',owner=owner)
        if metric.get('owner',owner)!=owner:raise ProgramError('指标不能改变责任节点',owner=owner)
        metric['owner']=owner
    for check in fragment['checks']:
        if not isinstance(check,dict):raise ProgramError('检查项必须为对象',owner=owner)
        if check.get('owner',owner)!=owner:raise ProgramError('检查不能改变责任节点',owner=owner)
        check['owner']=owner
    return fragment


def _merge_fragment(target,incoming,owner):
    for k in ('metrics','parameters','schedules','formula_bindings'):_merge_map(target[k],incoming[k],k,owner)
    target['checks'].extend(deepcopy(incoming['checks']))
    return target


def _clauses_for(obligations,phase):return {k:v for k,v in obligations.items() if v['phase']==phase}


def _compact(rules):return {k:{'meaning':v['meaning'],'kind':v['kind'],'phase':v['phase'],**({'binding_assertions':v['binding_assertions']} if v.get('binding_assertions') else {}),**({'defined_formula_symbols':v['defined_formula_symbols']} if v.get('defined_formula_symbols') else {}),**({'named_intermediate':v['named_intermediate']} if v.get('named_intermediate') else {})} for k,v in rules.items()}


def _source_column_exceptions(sheet, profile, limit=12):
    """Bounded physical examples under a possible header, never row exclusions."""
    from decimal import Decimal
    from openpyxl.utils import get_column_letter
    from bonus_agent.source_workbook import unresolved
    heads=profile.get('header_candidates') or []
    if not heads or not limit:
        return []
    h=heads[0]['row']
    # Avoid inferring blanks in sparse rows or inheriting merged/absent cells.
    samples={}
    for n in range(h+1,len(sheet.rows)+1):
        row=sheet.rows[n-1]
        if not any(x is not None and x!='' for x in row):
            continue
        for j,x in enumerate(row[:len(sheet.rows[h-1])],1):
            if sheet.rows[h-1][j-1] in ('',None) or unresolved(x):
                continue
            if x is None or isinstance(x,str) and not x.strip():
                kind='blank'
            elif isinstance(x,(int,float,Decimal)) and not isinstance(x,bool):
                kind='number'
            elif isinstance(x,str) and re.search(r'[^\d\s,.+%￥$()\-]',x):
                kind='text'
            elif isinstance(x,str):
                kind='numeric_text'
            else:
                continue
            record=samples.setdefault(j,{})
            if kind in record or sheet.merge_anchor(n,j)!=(n,j):
                continue
            record[kind]=n
    result=[]
    for j,record in samples.items():
        mixed='text' in record and 'number' in record
        if not mixed and not ('blank' in record and len(record)>1):
            continue
        col=get_column_letter(j)
        result.append({'column':col,**{k:col+str(record[k]) for k in sorted(record)}})
    result.sort(key=lambda item:('number' not in item or 'text' not in item,item['column']))
    return result[:limit]


def _formula_header_hints(profiles, rules):
    """Show coordinates of matching formula terms, without inferring a binding."""
    available = {}
    for profile in profiles:
        if profile['material_kind'] not in ('data', 'mixed'):
            continue
        for row in profile.get('header_candidates', [])[:1]:
            for col, header in row['cells'].items():
                name = normalized(header)
                if 2 <= len(name) <= 48 and not name.isnumeric():
                    available.setdefault(name, []).append((profile, col + str(row['row'])))
    remaining = 32
    for rid, rule in rules.items():
        if rule.get('phase') not in METRIC_PHASES or not isinstance(rule.get('formula'), str):
            continue
        formula = normalized(rule['formula'])
        quote = normalized(rule.get('quote', ''))
        if not formula or formula not in quote:
            continue
        operands = set(re.split(r'[+*/(),=<>|\-]', formula))
        # Inspect a condition before its formula, never treat the output
        # label on the left of the assignment as a new primary data field.
        before = quote.partition(formula)[0].rpartition('=')[0]
        conditions = set(re.findall(r'(?<!\w)([^\W\d]\w{1,47}?)(?=属于|等于|不等于|为|[<>=≤≥])', before))
        matches = [pair for term in sorted(operands | conditions) for pair in available.get(term, [])]
        if not matches or len(matches) > min(12, remaining):
            continue
        # Show every competing position for a rule or none of them.
        from openpyxl.utils import column_index_from_string
        for profile, address in sorted(matches, key=lambda x: column_index_from_string(x[1].rstrip('0123456789'))):
            profile.setdefault('formula_header_hints', {}).setdefault(rid, []).append(address)
        remaining -= len(matches)
    for profile in profiles:
        if profile.get('formula_header_hints'):
            profile['formula_hint_note'] = (
                '按原文公式变量或条件找到的候选表头坐标。核实表头和粒度，绑定本阶段确需的原件字段。'
                '同名时逐列核对。不自动选列，不把逐行值设成常量，未绑定不等于原件没有。'
            )
            break


def _binding_context(catalog,inventory,stage,*,rules=None):
    # Provide actual header/coordinate candidates for every data or mixed
    # source. Names and language do not decide whether it is visible.
    result=[]
    remaining=48
    for sid,s in catalog.sheets.items():
        if inventory['sheets'][sid]['kind'] not in ('data','mixed','rule'):continue
        profile=s.profile(1,compact=True)
        if remaining and inventory['sheets'][sid]['kind'] in ('data','mixed'):
            if samples:=_source_column_exceptions(s,profile,min(12,remaining)):
                profile['column_observations']=samples
                remaining-=len(samples)
        # Do not expose an overloaded "sheet": "Sheet1" next to the
        # executable contract's identically named field. Only id is a
        # binding value; the original name remains visible as evidence.
        profile['physical_sheet_name']=profile.pop('sheet');profile['contract_sheet_value']=sid
        result.append(dict(profile,material_kind=inventory['sheets'][sid]['kind'],
            **({'formula_or_error_columns':s.unresolved_columns[:32],'formula_or_error_column_count':len(s.unresolved_columns)} if s.unresolved_columns else {})))
    if rules and stage == 'basis':
        _formula_header_hints(result, rules)
    return result


def _schema_summary(data,*,physical=False):
    summary={k:{'label':v['label'],'fields':v['fields'],'grain':v['grain']['keys'],'sources':[s['sheet'] for s in v['sources']]} for k,v in data.items()}
    if physical:
        for k,v in data.items():summary[k].update(physical_bindings=v['sources'],grain_contract=v['grain'],relationships=v.get('relationships',[]),rules=v['rules'],purpose=v.get('purpose','business'))
    return summary


def _metric_summary(metrics):return {k:{'label':v['label'],'type':v.get('type'),'owner':v.get('owner')} for k,v in metrics.items()}


def compact_review_coverage(records,*,nested=False,source_files=None):
    """Keep every real rule ID and quote; summarize redundant component paths."""
    result={}
    for rid,item in records.items():
        clause=item['clause'];links=item.get('components',[])
        phases=sorted({str(link.get('phase')) for link in links})
        # Literal money definitions retain a direct execution path. For the
        # rest, the original quote and verified component count/phases are
        # sufficient in this final review; the full graph addresses remain
        # in the immutable actual financial contract and workbook.
        selected=links[:1] if clause.get('formula') else []
        source={k:clause[k] for k in ('quote','source','phase') if k in clause}
        if source_files is not None and isinstance(source.get('source'),dict):
            location=source['source'];file=location.get('file');where=location.get('where','')
            if file:
                code=source_files.setdefault(file,'D'+str(len(source_files)+1))
                if isinstance(where,str) and where.startswith(file+'/'):where=where[len(file)+1:]
                source['source']={'file':code,'where':where}
        evidence={'component_count':len(links)}
        if selected:evidence['components']=selected
        if phases and phases!=[clause.get('phase')]:evidence['component_phases']=phases
        result[rid]={'clause':source,**evidence} if nested else {**source,**evidence}
        if item.get('applicability'):result[rid]['applicability']=item['applicability']
        actual=item.get('execution_evidence',{})
        if actual.get('kind')=='reference_key_comparison':
            result[rid]['actual_source_evidence']={k:actual[k] for k in ('selected_column','actual_key_counts','different_rows','references')}
        elif actual.get('kind')=='policy_source_index':
            result[rid]['actual_source_evidence']={k:actual[k] for k in ('entries','usage_pending','actual_dispatch') if k in actual}
    return result


def compact_settlement_review_sources(basis,settlement,identity_rules):
    """One actual source directory for the presented upstream and roster rules."""
    file_index={}
    coverage=compact_review_coverage(settlement['rule_coverage'],nested=True,source_files=file_index)
    upstream={rid:v for rid,v in basis.get('rule_coverage',{}).items()
              if v['clause'].get('phase') in ('scope_mapping','reference_mapping','hold_policy') or rid in identity_rules}
    rule_coverage=compact_review_coverage(upstream,source_files=file_index)
    # A declared department/age rate route is NOT evidence that any current
    # project used it. The basis review already distinguishes the two from
    # all actual traces. Preserve that narrowly scoped evidence (including
    # real notes on the same policy page) in the personnel audit as well.
    # Never reopen the whole project contract because a future category may
    # trigger a different rule; never hide a currently triggered exception.
    from bonus_agent.adaptive_reference_evidence import current_policy_index_review
    policy_indexes={rid:p for rid,p in basis.get('source_assertion_proofs',{}).items() if rid in rule_coverage and p.get('kind')=='policy_source_index'}
    if isinstance(basis.get('projects'),dict):
        for rid,p in current_policy_index_review(policy_indexes,basis['projects'],basis.get('rule_coverage',{})).items():
            if p.get('dispatch_semantics'):
                rule_coverage[rid]['actual_source_evidence']={k:p[k] for k in ('kind','entries','usage_pending','actual_dispatch','dispatch_semantics') if k in p}
    return {'coverage':coverage,'rule_coverage':rule_coverage,'source_files':{code:file for file,code in file_index.items()}}


def compact_review_checks(checks):
    return {k:({'count':len(v),'source_examples':v[:3],'full_rows_retained_locally':True}
               if isinstance(v,list) and len(v)>8 else v) for k,v in checks.items()}


def compact_review_role_proof(proof):
    if not isinstance(proof,dict):return proof
    result={'binding':proof.get('binding')}
    result['vectors']={k:{f:v[f] for f in ('table','title','column','category','branch','values') if f in v} for k,v in proof.get('vectors',{}).items()}
    result['role_rows']={k:{f:v[f] for f in ('source_label','label','rules','row') if f in v} for k,v in proof.get('role_rows',{}).items()}
    result['recipient_sources']=proof.get('recipient_sources')
    if proof.get('unit_evidence'):result['unit_evidence']=proof['unit_evidence']
    if proof.get('category_alias_proofs'):result['category_alias_proofs']=proof['category_alias_proofs']
    if proof.get('existing_mapping_proof'):result['existing_mapping_proof']=proof['existing_mapping_proof']
    return result


def recipient_pair_projection_review_bundle(basis,settlement,coverage):
    """An additive physical-source projection is NOT the whole roster.

    Preserve the original proof as owned review evidence, and include the
    complete actual role-source identities, executed project coverage and
    their literal missing-share/person rules. A reviewer must never infer
    an omitted role or an unpaid share merely from a supplemental column's
    null count or from partitioning the actual evidence into smaller packets.
    """
    projections=settlement.get('source_pair_projection_proof')
    if not projections:return None
    native=(settlement.get('native_role_proof') or {}).get('recipient_sources') or {}
    if not native:raise ProgramError('独立人员列投影缺少完整实际角色来源证明',owner='roster',kind='coverage')
    from decimal import Decimal
    rows=defaultdict(list)
    for r in settlement['rows']:rows[r['role_id']].append(r)
    physical_by_role={p['role']:{'dataset':name,'matched_source_row_once_for_projects':witness['matched_exactly_once'],
                         'actual_input_source_rows':witness['actual_source_rows'],'actual_complete_physical_key_columns':witness['actual_key_columns'],
                         'physical_file':witness['physical_file'],'physical_sheet':witness['physical_sheet'],'input_row_uniqueness_proved':True}
                      for name,witness in projections.items() for p in witness['actual_role_pairs']}
    all_rules=set();complete={}
    for rid,role in native.items():
        rec=role['recipients'];refs=rec.get('rules',[]);all_rules.update(refs);actual=rows[rid]
        per_project=defaultdict(list)
        for row in actual:per_project[row['project']].append(row)
        patterns=Counter();examples={};display_complete=0;multiple_named=0;named_with_remainders=0;pending_only=0
        for key,contributions in per_project.items():
            named=[r for r in contributions if r['destination']=='person'];pending=[r for r in contributions if r['destination']=='pending']
            multiple_named+=len(named)>1;named_with_remainders+=bool(named and pending);pending_only+=bool(pending and not named)
            total_share=sum((Decimal(str(r['share'])) for r in contributions),Decimal(0))
            display_complete+=total_share==1
            shape=(len(named),len(pending));patterns[shape]+=1
            if shape not in examples:
                examples[shape]={'project':key,'actual_project_key':basis['projects'][key].get('key_values',{}),'displayed_share_sum':total_share,
                    'actual_contribution_rows':[{'destination':r['destination'],'person_id':r.get('person_id'),'share':r['share'],
                        'role_rate':r.get('role_rate'),'raw_amount':r.get('raw'),'source':r.get('source')} for r in contributions[:8]],
                    'all_contribution_rows_in_example':len(contributions)<=8}
        # Source-lookup row and generated contribution row have different
        # grains. An input matching exactly once can legitimately yield a
        # real named contribution and a separate unallocated remainder.
        contribution_proof={'actual_contribution_record_count':len(actual),'actual_project_role_groups':len(per_project),
            'projects_with_multiple_contribution_records':sum(len(v)>1 for v in per_project.values()),
            'projects_with_multiple_named_recipients':multiple_named,'projects_with_named_and_pending_contributions':named_with_remainders,
            'projects_with_pending_only':pending_only,'project_groups_with_displayed_shares_exactly_one':display_complete,
            'actual_record_shapes':[{'named_records':k[0],'pending_records':k[1],'projects':v} for k,v in sorted(patterns.items())],
            'representative_actual_project_role_examples':[examples[k] for k in sorted(examples,key=lambda x:(-(x[0]>0 and x[1]>0),-sum(x),x))[:4]],
            'meaning':'这些是引擎分给实际人和未分配去向的贡献记录，不是Excel输入记录数。一个唯一匹配名单行可以生成多条独立份额；按项目+角色的全部实际贡献份额闭合100%，不得去重生成的待分配余量。duplicates是原始名单匹配/人员身份的重复政策，不是禁止一个项目角色包含多条真实贡献。'}
        complete[rid]={'label':role['label'],'kind':rec['kind'],'dataset':rec.get('dataset'),
                       'exact_project_match':rec.get('match'),'name_share_pairs':rec.get('pairs',[]),
                       'text_share_field':rec.get('text_share'),'missing_share_policy':rec.get('missing_share'),'explicit_default_share':rec.get('default_share'),
                       'missing_recipient_destination':rec.get('missing'),'input_recipient_duplicates_policy':rec.get('duplicates'),'rule_ids':refs,
                       'physical_sources':[{k:s[k] for k in ('sheet','header_row','names','share') if k in s} for s in role.get('sources',[])],
                       'actual_projects_with_role':len(per_project),'actual_contribution_grain_proof':contribution_proof,
                       **({'actual_unique_input_source_proof':physical_by_role[rid]} if rid in physical_by_role else {})}
    for source in projections.values():
        for pair in source['actual_role_pairs']:all_rules.update(pair['rules'])
    original_rules={rid:coverage[rid] for rid in sorted(all_rules) if rid in coverage}
    if set(original_rules)!=all_rules:raise ProgramError('补齐人员份额列的实际原文未完整进入人员审核材料',owner='roster',kind='coverage',rules=sorted(all_rules-set(original_rules)))
    if set(rows)!=set(complete) or any(v['actual_projects_with_role']!=len(basis['projects']) for v in complete.values()):
        raise ProgramError('实际人员来源和已执行全部项目角色覆盖不一致',owner='roster',kind='coverage')
    context={'kind':'complete_actual_roster_context_for_supplemental_sources','actual_project_count':len(basis['projects']),
             'actual_total_generated_contribution_records':len(settlement['rows']),'actual_complete_roles':complete,'actual_recipient_rule_sources':original_rules,
             'actual_program_checks':settlement['checks'],
             'meaning':'完整角色来源含既有绑定和补齐的独立读取。supplemental_projections只列上游原名单中缺少绑定的相邻姓名/份额列；它不是完整名单、不是全部角色，也不声称空比例为缺失人员。已有其他角色必须在actual_complete_roles核对；真实空比例按该角色实际明确缺值规则执行，实际非空比例照读。每个真实项目角色可由一个唯一匹配输入行生成实名和未分配余量等不同贡献记录，不能把生成记录数当成来源行数或按项目键去重真实贡献。按实际项目角色例子核对份额及去向；程序对全部项目完成角色费率、人员份额及资金守恒的双路径校验。只有指出具体实际项目、角色、原文或源值违反当前合同才构成财务反例。'}
    return {'kind':'supplemental_missing_roster_columns_not_full_roster','supplemental_projections':deepcopy(projections),'complete_context':context}


def source_attributes(scope,program=None):
    """Expose scalar raw attributes backed by true per-object uniqueness.

    A detail ledger can still have a project-level currency, category or
    exchange rate if every real included row of each project agrees. This
    proof is not a substitute for aggregating monetary detail fields.
    """
    pop=scope['population'];ds=scope['datasets'].get(pop['dataset'])
    if not ds:return {}
    grain=ds['grain']
    unique=grain['kind']=='unique' and grain['keys'] and set(grain['keys'])<=set(pop['keys'])
    if not unique and program is None:return {}
    groups=program.prepare_population()[0] if not unique else {}
    result={}
    for field,spec in ds['fields'].items():
        if field in pop['keys']:continue
        if not unique:
            if spec['kind']=='money' or any(any(row.values[field]!=rows[0].values[field] for row in rows[1:]) for rows in groups.values()):continue
        ident=f'source:{pop["dataset"]}:{field}'
        query={'dataset':'$project','aggregate':'unique','match':{},'value':{'field':field},
               'empty':'null' if spec['nullable'] else 'error','nulls':'ignore' if spec['nullable'] else 'error','duplicates':'error' if unique else 'identical'}
        result[ident]={'label':spec.get('label',field) if unique else f'{spec.get("label",field)}（实际项目内恒定属性，非金额合计）','expr':{'query':query},'type':{'money':'number','ratio':'number','number':'number','date':'date','bool':'bool'}.get(spec['kind'],'text'),
                       'rules':list(dict.fromkeys(spec.get('rules') or ds.get('rules') or pop['rules'])),'owner':'scope_mapping'}
    return result


def _explicit_rule_texts(quote):
    """Candidates for literal grammars without changing the source citation.

    Verified rule quotes may cite either the operative cell or the complete
    two-cell row ("label | rule"). Ignore descriptions of example/obsolete
    rules and do not interpret ambiguous multi-cell rows as one instruction.
    """
    raw=quote.strip()
    candidates=[raw]
    cells=re.split(r'\s+\|\s+',raw)
    if len(cells)==2:
        label,body=cells
        if (label.strip() and len(label)<=80 and not re.search(r'[。；;！？!?\n]|示例|例如|举例|废止|作废|旧规则|草案|暂不适用',label)):
            candidates.append(body.strip())
    return [text for text in candidates if not re.search(r'\s+\|\s+',text)]


def _literal_category_clause(quote):
    """Recognize a complete explicit reassignment with exact source values."""
    for text in _explicit_rule_texts(quote):
        text=re.sub(r'^\d+[.．、)]\s*','',text)
        if matched:=re.fullmatch(r'当\s*(.+?)[,，、;；]\s*(?:将)?归类\s*(.+?)\s*为\s*(.+?)[。.]?',text):
            return matched.groups()
    return None


def literal_category_rules(catalog,scope,obligations,attributes):
    """Compile only explicit, fully bound text-category reassignment rules.

    Example grammar: 当部门=甲、客户不等于乙，归类部门为丙.
    Physical column headings prove the actual fields, and the unchanged
    branch retains the original value. No business names are built in.
    """
    pop=scope['population'];ds=scope['datasets'][pop['dataset']];aliases=defaultdict(set)
    for src in ds['sources']:
        sheet=catalog.sheet(src);header=[normalized(x) if x is not None else '' for x in sheet.header_values(src)]
        for field,binding in src['columns'].items():
            if ds['fields'][field]['kind'] not in ('text','id'):continue
            col=binding['column'] if isinstance(binding,dict) else binding;i=column_index_from_string(col)-1;label=header[i]
            if label:aliases[label+str(header[:i+1].count(label)) if header.count(label)>1 else label].add(field)
    def resolve(label):
        matches=aliases.get(normalized(label),set())
        if len(matches)!=1:return None
        field=next(iter(matches));ident=f'source:{pop["dataset"]}:{field}'
        return {'key':field} if field in pop['keys'] else {'ref':ident} if ident in attributes else None
    candidates=defaultdict(list)
    for rid,r in obligations.items():
        if r['phase']!='project_policy':continue
        found=_literal_category_clause(r['quote'])
        if not found:continue
        condition,target,value=found;dest=resolve(target)
        if dest is None or not value.strip() or re.search(r'[，,；;]',value):continue
        predicates=[]
        for item in re.split(r'[,，、]|且|并且',condition):
            term=re.fullmatch(r'\s*(.+?)\s*(不等于|不为|!=|≠|等于|[=＝]|为)\s*(.+?)\s*',item)
            if not term or (operand:=resolve(term[1])) is None:break
            literal=term[3].strip().strip('「」“”"')
            if not literal or re.search(r'否则|或者|或是|并非',literal):break
            predicates.append({'op':'ne' if term[2] in ('不等于','不为','!=','≠') else 'eq','args':[operand,literal]})
        else:
            if not predicates:continue
            condition=predicates[0] if len(predicates)==1 else {'op':'and','args':predicates}
            field=dest.get('key') or dest['ref'].rsplit(':',1)[1];ident=f'source_category:{pop["dataset"]}:{field}'
            candidates[ident].append((rid,{'label':f'{target}（原文明确条件归类，其他取原值）','expr':{'op':'if','args':[condition,value.strip().strip('「」“”"'),dest]},'type':'text','rules':[rid],'owner':'project_policy'}))
    # Competing rules for the same output need an explicit precedence from
    # the normal compiler instead of silently depending on enumeration order.
    metrics={ident:items[0][1] for ident,items in candidates.items() if len(items)==1}
    covered={rid for m in metrics.values() for rid in m['rules']}
    return metrics,covered


def _elapsed_category_clause(quote):
    """Only a complete source-defined signed month-boundary classification."""
    comparators={'大于等于':'ge','不小于':'ge','至少':'ge','>=':'ge','≥':'ge',
                 '大于':'gt','超过':'gt','>':'gt','小于等于':'le','不大于':'le','至多':'le','<=':'le','≤':'le',
                 '小于':'lt','低于':'lt','<':'lt'}
    ops='|'.join(re.escape(x) for x in sorted(comparators,key=len,reverse=True))
    pattern=(r'(?:(?P<label>[^。；，,：:]{1,25})[：:]\s*)?'
             r'(?P<current>[^。；，,：:]{0,48}?(?:月份|年月|月))\s*(?:与|和|同)\s*(?P<start>[^。；，,：:]{1,45}?)\s*(?:的)?(?:月份|年月)'
             r'\s*(?:进行)?(?:对比|比较)[，,、]\s*(?:相差|相隔|间隔|经过|差值)?\s*(?:月数|月份数|月份差|月差)\s*'
             r'(?P<comparison>'+ops+r')\s*(?P<limit>\d+)\s*个?月[，,]?\s*'
             r'(?:判定|判断|归类|认定|视|划分)?为\s*(?P<yes>[^。；;，,]+)[，,；;]\s*否则'
             r'(?:判定|判断|归类|认定|视)?为\s*(?P<no>[^。；;，,]+?)[。.]?')
    for text in _explicit_rule_texts(quote):
        text=re.sub(r'^\d+[.．、)]\s*','',text)
        match=re.fullmatch(pattern,text)
        if not match:continue
        d=match.groupdict()
        if d['label'] and re.search(r'示例|举例|旧规则|废止|作废|草案',d['label']):continue
        d['yes']=d['yes'].strip().strip('「」“”"');d['no']=d['no'].strip().strip('「」“”"')
        if not d['yes'] or not d['no'] or d['yes']==d['no'] or re.search(r'如果|并且|同时|另行|例外',d['yes']+d['no']):continue
        return {**d,'op':comparators[d['comparison']],'limit':int(d['limit'])}
    return None


def _physical_field_names(catalog,data):
    """Actual header names, with a suffix for genuinely repeated columns."""
    from bonus_agent.adaptive_sources import physical_field_columns
    result=defaultdict(set)
    for src in data.get('sources',[]):
        sheet=catalog.sheet(src);head=[normalized(v) if v is not None else '' for v in sheet.header_values(src)]
        for field in data.get('fields',{}):
            for col in physical_field_columns(src,field):
                i=column_index_from_string(col)-1;label=head[i]
                if label:result[field].add(label+str(head[:i+1].count(label)) if head.count(label)>1 else label)
    return result


def source_conditional_formulas(catalog,scope,obligations,available):
    """Materialize exact conditional source formulas from proven operands.

    Only actual, unambiguous physical headings and existing project-level
    source operands are eligible. In particular a monetary detail field must
    have a proven summation (or an actually unique source row), and a scalar
    category/exchange value must have true per-object attribute uniqueness.
    No default value is inferred for missing or conflicting data.
    """
    pop=scope['population'];main=pop['dataset'];ds=scope['datasets'][main]
    physical=_physical_field_names(catalog,ds);aliases=defaultdict(dict)
    for field,labels in physical.items():
        info=ds['fields'][field];s=f'source_sum:{main}:{field}';a=f'source:{main}:{field}'
        if field in pop['keys']:operand={'key':field}
        elif s in available:operand={'ref':s}
        elif a in available:operand={'ref':a}
        else:operand=None
        kind=info['kind']
        for label in labels:
            choices={label}
            if kind in ('money','number','ratio'):
                choices.add(re.sub(r'\((?:人民币|RMB|CNY|USD|本位币|记账本位币|原币|本币|元|万元|亿元|%)\)$','',label,flags=re.I))
            elif kind in ('text','id'):
                # A qualified currency heading can end in 币/币别/币种.
                # Retain the qualifier (结算/交易/本位 etc.); multiple
                # physical matches still make automatic binding ineligible.
                choices.add(re.sub(r'(币)(?:别|种)$',r'\1',label))
            for x in choices:
                if x:aliases[x][field]=(operand,kind)
    def operand_names(expression):
        number=r'(?:\d+(?:\.\d+)?|\.\d+)(?:%|万元|亿元|万|亿|元)?'
        name=r'[A-Za-z_\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff]*'
        result=set()
        for token in re.finditer(number+'|'+name,expression):
            value=token[0]
            if re.fullmatch(number,value):continue
            if value.upper() in ('ROUND','MIN','MAX','ABS','IF') and expression[token.end():].startswith('('):continue
            result.add(value)
        return result
    proposed=defaultdict(list)
    for rid,rule in obligations.items():
        if rule['phase']!='project_policy' or rule.get('operation') not in ('calculation','adjustment'):continue
        definition=conditional_literal_definition(rule)
        if not definition:continue
        proposed[definition['target']].append((rid,definition,rule))
    fragment=_empty_fragment();proof={}
    for target,items in proposed.items():
        # The ordinary planner must resolve multiple competing definitions,
        # rather than depending on document traversal order.
        if len({fingerprint(d) for _,d,_ in items})!=1:continue
        rid,definition,rule=items[0]
        operands=operand_names(definition['formula'])|operand_names(definition['alternative'])
        selector=definition['selector'];symbols={}
        for name in sorted(operands|{selector}):
            matches=aliases.get(name,{})
            if len(matches)!=1:break
            operand,kind=next(iter(matches.values()))
            if operand is None:break
            if name==selector and kind not in ('text','id'):break
            if name in operands and kind not in ('money','number','ratio'):break
            symbols[name]=operand
        else:
            try:expr=compile_conditional_literal(definition,symbols)
            except ProgramError:continue
            rule_ids=[r for r,_,_ in items]
            mid='source_conditional:'+fingerprint({'target':target,'definition':definition,'symbols':symbols})[:20]
            fragment['metrics'][mid]={'label':target+'（完整原文条件公式）','expr':expr,'type':'number',
                'rules':rule_ids,'owner':'project_policy'}
            for r,_,source_rule in items:
                fragment['formula_bindings'][r]={'target':mid,'symbols':deepcopy(symbols)}
                proof[r]={'quote':source_rule['quote'],'definition':definition,'symbols':deepcopy(symbols),
                          'metric':mid,'physical_fields':{name:next(iter(aliases[name])) for name in symbols}}
    return fragment,proof


def literal_elapsed_categories(catalog,scope,datasets,obligations,attributes):
    """Bind an explicit month comparison to one real, uniquely related date.

    The threshold, comparator, names of both categories and the date source
    are read from the actual rule/physical columns. The complete reviewed
    object identity is retained. In particular the literal 'otherwise'
    includes signed negative intervals unless an actual further rule says
    otherwise; no invented chronology check changes the source definition.
    """
    pop=scope['population'];main=pop['dataset'];data=datasets[main];keys=pop['keys']
    current=[k for k in keys if data['fields'][k]['kind']=='month']
    if len(current)!=1:return {},set()
    current=current[0];main_names=_physical_field_names(catalog,data)
    def matching_kind(a,b):
        return a==b or {a,b}<={'text','id'}
    def current_matches(label):
        n=normalized(label)
        return n in main_names[current] or bool(re.fullmatch(
            r'(?:销售单|订单|项目|合同|交易|业务|核算|对象|主对象|本期|当前|当期|出货|销售|结算)(?:的)?(?:月份|月|年月)',n))
    def complete_match(name,ds,names_):
        grain=ds.get('grain',{});rk=grain.get('keys',[])
        if grain.get('kind')!='unique' or len(rk)!=len(keys):return None
        declared=[r for r in ds.get('relationships',[]) if r['target']==main]
        if declared:
            matches=[]
            for rel in declared:
                if set(rel['fields'])!=set(rk) or set(rel['target_fields'])!=set(keys):continue
                if all(matching_kind(ds['fields'][a]['kind'],data['fields'][b]['kind']) for a,b in zip(rel['fields'],rel['target_fields'])):
                    matches.append(dict(zip(rel['fields'],rel['target_fields'])))
            return matches[0] if len(matches)==1 else None
        pairs={}
        for f in rk:
            kind=ds['fields'][f]['kind']
            possible={k for k in keys if matching_kind(kind,data['fields'][k]['kind']) and names_[f]&main_names[k]}
            if not possible and kind=='month':possible={current}
            if len(possible)!=1:return None
            pairs[f]=next(iter(possible))
        return pairs if set(pairs.values())==set(keys) else None
    sources=[]
    for name,ds in datasets.items():
        physical=_physical_field_names(catalog,ds)
        for field,info in ds['fields'].items():
            if info['kind'] not in ('date','month') or (name==main and field==current):continue
            if name==main:
                mid=f'source:{main}:{field}'
                expr={'key':field} if field in keys else {'ref':mid} if mid in attributes else None
            else:
                match=complete_match(name,ds,physical)
                expr={'query':{'dataset':name,'aggregate':'unique','match':{f:{'key':k} for f,k in match.items()},
                               'value':{'field':field},'empty':'error','nulls':'error','duplicates':'error'}} if match else None
            if expr is not None:sources.append((name,field,info['kind'],physical[field],expr))
    found=defaultdict(list)
    for rid,r in obligations.items():
        if r['phase']!='project_policy' or r.get('formula'):continue
        parsed=_elapsed_category_clause(r['quote'])
        if not parsed or not current_matches(parsed['current']):continue
        start=normalized(parsed['start'])
        viable=[s for s in sources if start in s[3]]
        if len(viable)!=1:continue
        source=viable[0];found[source[:2]].append((rid,parsed,source))
    result={};covered=set()
    for (dataset,field),entries in found.items():
        specs={(p['op'],p['limit'],p['yes'],p['no']) for _,p,_ in entries}
        # Conflicting actual categories or boundaries are genuine semantics,
        # not a reason to silently choose the first source instruction.
        if len(specs)!=1:continue
        ids=[rid for rid,_,_ in entries];parsed=entries[0][1];source=entries[0][2]
        compare,threshold,yes,no=next(iter(specs));suffix=f'{main}:{dataset}:{field}'
        start_id,age_id,category_id=[f'source_elapsed_{name}:{suffix}' for name in ('start','months','category')]
        supporting=[]
        for rid,r in obligations.items():
            if rid in ids or r['phase']!='project_policy' or r.get('formula'):continue
            # A standalone transition note with the same exact threshold and
            # both category names is accounted for by the explicit detailed
            # comparator. Other new-customer/role/exception rules stay live.
            q=normalized(r['quote']).translate(str.maketrans('','','“”「」"'))
            if compare in ('gt','ge') and re.fullmatch(
                    r'(?:量产后|投产后|首次[发發][货貨]后|首次交付后)(?:[^()\d。；]{0,10}[(])?'+str(threshold)+
                    r'(?:个)?月[)]?(?:的)?'+re.escape(normalized(no))+r'(?:会|则)?转为'+re.escape(normalized(yes))+r'[。.]?',q):
                supporting.append(rid)
        rules=[*ids,*supporting]
        def metric(label,expr,kind,rs):return {'label':label,'expr':expr,'type':kind,'rules':rs,'owner':'project_policy'}
        result[start_id]=metric(parsed['start']+'（实际完整关联唯一取值）',source[4],source[2],ids)
        result[age_id]=metric(parsed['current']+'与'+parsed['start']+'的原文月差',
            {'op':'months_between','args':[{'ref':start_id},{'key':current}]},'number',ids)
        result[category_id]=metric((parsed['label'] or yes+'/'+no)+'（实际原文月差分类）',
            {'op':'if','args':[{'op':compare,'args':[{'ref':age_id},threshold]},yes,no]},'text',rules)
        covered.update(rules)
    return result,covered


def category_evidence(program):
    from bonus_agent.adaptive_category_evidence import joint_categories
    domains=observed_category_domains(program)
    return domains,joint_categories(program,domains)


def observed_category_domains(program,*,limit=24):
    """Small exact, counted domains from the evaluated actual population.

    Do not sample arbitrary titles or use expected result data. High-cardinality
    identity fields are omitted, while every value of a small domain is shown.
    """
    counts=defaultdict(Counter)
    categorical={mid for mid,m in program.metrics.items() if m.get('type') in ('text','bool')}
    key_fields={k for k in program.keys if program.sales.fields[k]['kind'] in ('text','id','month','bool')}
    for ctx,_ in program._contexts.values():
        for ident,value in [(f'key:{k}',v) for k,v in ctx.keys.items() if k in key_fields]+[(k,v) for k,v in ctx.metrics.items() if k in categorical]:
            if value is None or isinstance(value,(str,bool)):
                counts[ident][value]+=1
    return {ident:[{'value':value,'objects':count} for value,count in c.items()] for ident,c in counts.items() if 0<len(c)<=limit}


def source_aggregates(catalog,scope,obligations):
    """Compile exact original per-object monetary summation directives."""
    pop=scope['population'];ds=scope['datasets'][pop['dataset']];aliases=defaultdict(set)
    for src in ds['sources']:
        sheet=catalog.sheet(src);h=src['header_row'];head=[normalized(v) if v is not None else '' for v in sheet.header_values(src)]
        for field,binding in src['columns'].items():
            if ds['fields'][field]['kind']!='money':continue
            col=binding['column'] if isinstance(binding,dict) else binding;i=column_index_from_string(col)-1;label=head[i]
            if not label:continue
            if head.count(label)>1:label+=str(head[:i+1].count(label))
            base=re.sub(r'\([^)]*\)$','',label);aliases[field].update((label,base,base.replace('金额','额')))
    result={}
    for field,labels in aliases.items():
        rids=[]
        for rid,r in obligations.items():
            if r['phase'] not in ('scope_mapping','project_policy'):continue
            quote=r['quote'];n=normalized(quote)
            if re.search(r'合计|汇总|求和|相加',quote) and re.search(r'每个(?:项目|合同|订单|对象)|每笔(?:订单|交易|合同)|按(?:项目|订单|合同|主对象)|逐(?:项目|订单|合同)',quote) and any(x and x in n for x in labels):rids.append(rid)
        if rids:
            result[f'source_sum:{pop["dataset"]}:{field}']={'label':f'{field}（原文明示的主对象明细合计）',
                'expr':{'query':{'dataset':'$project','aggregate':'sum','match':{},'value':{'field':field},'empty':'zero','nulls':'error'}},
                'type':'number','rules':rids,'owner':'scope_mapping'}
    return result


def source_primary_aggregate_contract(catalog,scope,obligations,available):
    """Account for pure grouping/summation obligations without a new formula.

    An existing source_sum metric already computes the actual selected rows
    of every real main object. A second model-generated aggregation adds
    neither a new business value nor stronger validation. Match the original
    amount subject and, for monthly sales basis statements, the actual
    customer/product/month identity. Additional conditions remain live.
    """
    pop=scope['population'];main=pop['dataset'];ds=scope['datasets'][main]
    physical=_physical_field_names(catalog,ds);amounts={}
    for mid,m in available.items():
        if not mid.startswith(f'source_sum:{main}:'):continue
        q=m.get('expr',{}).get('query',{});field=q.get('value',{}).get('field')
        if q.get('dataset')!='$project' or q.get('aggregate')!='sum' or field not in physical:continue
        labels=set()
        for h in physical[field]:
            base=re.sub(r'\([^)]*\)$','',h);labels.update((h,base,base.replace('金额','额')))
        amounts[mid]=(m,field,labels)
    if not amounts:return {},{}
    def quoted_body(q):
        return re.sub(r'^[-*]|^\d+[.、)]','',normalized(q)).rstrip('。')
    pattern=r'(?:先)?(?:合计|汇总|求和|相加)(?:每个|每一|逐个|逐|按)?(?:项目|合同|订单|对象|主对象|交易)(?:的)?(?P<amount>[^,;。()]+?)(?:\((?P<name>[^()]+)\))?'
    rules=defaultdict(list);names_by_metric=defaultdict(set)
    for rid,r in obligations.items():
        if r['phase']!='project_policy' or r.get('formula'):continue
        q=quoted_body(r['quote'])
        from bonus_agent.adaptive_rules import explicit_primary_sum_sequence
        q=explicit_primary_sum_sequence(r['quote']) or q
        match=re.fullmatch(pattern,q)
        if not match:continue
        subject=match['amount']
        eligible=[mid for mid,(m,_,labels) in amounts.items() if rid in m['rules'] and subject in labels]
        if len(eligible)==1:
            mid=eligible[0];rules[mid].append(rid)
            if match['name']:names_by_metric[mid].add(match['name'])
    # The actual selected project identity must be at the stated monthly
    # customer/product grain, not an order, person or region-level grain.
    month=[k for k in pop['keys'] if ds['fields'][k]['kind']=='month']
    customers={k for k in pop['keys'] if any(re.match(r'客户|客戶|买方|買方',h) for h in physical[k])}
    products={k for k in pop['keys'] if any(re.match(r'产品|產品|商品|货品|貨品',h) for h in physical[k])}
    monthly=len(month)==1 and bool(customers) and bool(products) and set(month)|customers|products==set(pop['keys'])
    if monthly:
        sales=[mid for mid,(_,_,labels) in amounts.items() if labels&{'销售额','销售金额','銷售額','銷售金額'}]
        if len(sales)==1:
            for rid,r in obligations.items():
                if r['phase']!='project_policy' or r.get('formula'):continue
                q=quoted_body(r['quote'])
                if re.fullmatch(r'(?:所有|全部)?(?:奖励点数|奖励|提成|佣金|奖金)(?:的)?(?:确认|计算|核算)?[,]?(?:均|都)?以(?:产品|商品)在单个客户产生的月(?:销售额|销售金额)为(?:计算|核算)?依据[。.]?',q):
                    if rid not in rules[sales[0]]:rules[sales[0]].append(rid)
    metrics={};proof={}
    # A separately defined adjusted base owns its exact name. The source
    # sum remains an unadjusted amount, not a competing tier-base choice.
    adjusted={d['target'] for r in obligations.values() if r['phase']=='project_policy' and (d:=conditional_literal_definition(r))}
    for source_mid,rids in rules.items():
        _,field,labels=amounts[source_mid];ident='source_primary_sum:'+fingerprint({'source':source_mid,'rules':sorted(rids)})[:20]
        raw_name=next(iter(sorted(labels,key=lambda x:(len(x),x))))
        named=sorted(names_by_metric[source_mid]-adjusted)
        label=(named[0] if len(named)==1 else raw_name)+'（真实主对象原始明细合计）'
        metrics[ident]={'label':label,'expr':{'ref':source_mid},'type':'number','rules':rids,'owner':'project_policy'}
        for rid in rids:proof[rid]={'metric':ident,'actual_sum':source_mid,'source_field':field,'actual_keys':list(pop['keys']),'quote':obligations[rid]['quote']}
    return metrics,proof


def normalize_unbacked_sign_checks(fragment,obligations,*,available_metrics=None):
    """Reject a model's added positivity policy when the source has none.

    Real explicit checks, ratio bounds, conditions and data constraints are
    untouched. A simple sign comparison (also under a proven boolean guard)
    whose cited/target original clauses contain no sign/limit/validation
    declaration is discarded. Never discard a combined independent check. The
    source rules still need actual coverage; deleting invented prose is not
    permission to discard an actual business requirement.
    """
    removed=[];remaining=[];metrics=fragment.get('metrics',{});maybe_unused=set()
    known={**(available_metrics or {}),**metrics}
    def explicit_sign(text):
        n=normalized(text)
        # Explicit prohibitions on a negative outcome are actual bounds,
        # even without the shorthand “非负”. Do not discard a source-backed
        # check merely because the original describes the payment in words.
        if re.search(r'(?:不(?:产生|出现|允许|应有|可有)|不得(?:产生|出现|有)?|禁止(?:产生|出现)?)(?:任何)?负(?:的)?(?:实发|应发|金额|奖金|结果|数|值|余额|支付)|non[- ]?negative|mustnotbenegative',n,re.I):return True
        if re.search(r'(?:负数|负值|负基数|负的|为负|小于零|低于零).{0,40}(?:照算|同一公式|保留符号|保留负|不记为0|不归零|允许|参与计算)',n):
            # A separate explicit upper/lower restriction still needs review.
            return bool(re.search(r'(?:非负|不允许为负|不得为负|必须为正|不小于0|大于等于0|>=0|>0|至少为0|不低于0|上限|下限)',n))
        return bool(re.search(r'非负|正数|负数|正值|负值|正整数|为正|为负|零值|[大小]于|[高低]于|[上下]限|[<>≤≥]|不超过|至少|至多|介于|范围|校验|核验|验证|检查|不得|必须|不允许|限定|限制',n))
    def zero(v):
        try:
            return not isinstance(v,bool) and to_decimal(v['num'] if isinstance(v,dict) and set(v)=={'num'} else v)==0
        except (TypeError,ValueError,ArithmeticError):return False
    def boolean_guard(expr):
        if type(expr) is bool:return True
        if not isinstance(expr,dict):return False
        if set(expr)=={'ref'} and isinstance(expr['ref'],str):return known.get(expr['ref'],{}).get('type')=='bool'
        return set(expr)=={'op','args'} and expr['op']=='not' and isinstance(expr['args'],list) and len(expr['args'])==1 and boolean_guard(expr['args'][0])
    def sign_predicate(expr):
        if not isinstance(expr,dict) or set(expr)!={'op','args'} or not isinstance(expr['args'],list):return None
        args=expr['args'];op=expr['op']
        if op in ('ge','gt','le','lt') and len(args)==2 and sum(zero(a) for a in args)==1:
            return expr
        # These are only implications: when the boolean branch is excluded,
        # the check is automatically true. Do not flatten AND/other real
        # assertions or remove an unidentified condition.
        if op=='or' and len(args)==2:
            for i in (0,1):
                other=args[1-i];part=args[i]
                if boolean_guard(other) and isinstance(part,dict) and part.get('op') in ('ge','gt','le','lt'):
                    return sign_predicate(part)
        if op=='if' and len(args)==3 and boolean_guard(args[0]):
            if args[1] is True:return sign_predicate(args[2]) if isinstance(args[2],dict) and args[2].get('op') in ('ge','gt','le','lt') else None
            if args[2] is True:return sign_predicate(args[1]) if isinstance(args[1],dict) and args[1].get('op') in ('ge','gt','le','lt') else None
        return None
    for check in fragment.get('checks',[]):
        if not isinstance(check,dict):remaining.append(check);continue
        expr=check.get('expr');helper=None
        if isinstance(expr,dict) and set(expr)=={'ref'} and isinstance(expr['ref'],str) and expr['ref'] in metrics:
            helper=expr['ref'];expr=metrics[helper].get('expr')
        sign=sign_predicate(expr)
        refs=check.get('rules')
        if sign is None or not isinstance(refs,list) or not refs or any(not isinstance(r,str) or r not in obligations for r in refs):
            remaining.append(check);continue
        if helper:
            refs=list(dict.fromkeys([*refs,*metrics[helper].get('rules',[])]))
        # Even if the sampled check cites the wrong rule, a genuine sign
        # constraint of the actual target metric must survive. Do not mistake
        # evidence for the separate boolean applicability guard as a bound.
        target_metrics={mid:known[mid] for mid in _metric_refs(sign) if mid in known}
        target_rules={rid for m in target_metrics.values() for rid in m.get('rules',[])}
        labels={normalized(m.get('label','')) for m in target_metrics.values()}-{''}
        actual_refs=set(refs)|target_rules|{rid for rid,r in obligations.items() if any(label in normalized(r['quote']) for label in labels) and explicit_sign(r['quote'])}
        if any(r not in obligations or explicit_sign(obligations[r]['quote']) for r in actual_refs):
            remaining.append(check);continue
        # This is only an additional check. No value, actual parameter, row
        # inclusion, query, or financial operation is modified.
        removed.append({'id':check.get('id'),'expression':expr,'sign_predicate':sign,'rules':refs,
            'actual_source_quotes':{r:obligations[r]['quote'] for r in refs},
            'reason':'原文没有该正负号限制；额外检查不能把来源真实负值当成计算错误'})
        if helper:maybe_unused.add(helper)
    fragment['checks']=remaining
    for mid in maybe_unused:
        if mid in _metric_refs({k:v for k,v in metrics.items() if k!=mid}) or mid in _metric_refs(remaining) or mid in _metric_refs(fragment.get('formula_bindings',{})):continue
        if any(b.get('target')==mid for b in fragment.get('formula_bindings',{}).values() if isinstance(b,dict)):continue
        metrics.pop(mid,None)
    return removed,maybe_unused-set(metrics)


def source_reference_selection_checks(scope,datasets,obligations,metrics):
    """Prove a general per-object reference-factor obligation on the DAG.

    Specific factor values/thresholds remain individually compiled and
    reviewed. This source declaration is not a second coefficient; it links
    the actual reference-derived factors and verifies that every applicable
    object has a resolved value (including an explicitly sourced fallback).
    """
    rules=[rid for rid,r in obligations.items() if r['phase']=='coefficient_policy' and
           explicit_reference_coefficient_selection(r['quote'])]
    if not rules:return [],{}
    main=scope['population']['dataset'];known=set(datasets)-{main}
    def sources(expr,seen):
        if isinstance(expr,dict):
            if set(expr)=={'ref'}:
                mid=expr['ref']
                return sources(metrics[mid]['expr'],seen|{mid}) if isinstance(mid,str) and mid in metrics and mid not in seen else set()
            result=set()
            if isinstance(expr.get('query'),dict):
                q=expr['query'];name=q.get('dataset')
                if isinstance(name,str) and name in known and isinstance(q.get('match'),dict):result.add(name)
            for v in expr.values():result.update(sources(v,seen))
            return result
        if isinstance(expr,list):return set().union(*(sources(v,seen) for v in expr))
        return set()
    actual={}
    for mid,m in metrics.items():
        if m.get('owner')!='coefficient_policy' or m.get('type') not in ('number',None):continue
        if not (mid.startswith(('source_group_factor:','source_reference_factor:','source_project_factor:')) or
            re.search(r'系数|系數|係数|係數|factor|coefficient',m.get('label',''),re.I)):continue
        if origin:=sources(m['expr'],{mid}):actual[mid]={'datasets':sorted(origin),'rules':list(m.get('rules',[]))}
    if not actual:return [],{}
    predicates=[{'op':'not','args':[{'op':'is_missing','args':[{'ref':mid}]}]} for mid in sorted(actual)]
    check={'id':'source_reference_selection:'+fingerprint({'rules':sorted(rules),'factors':sorted(actual)})[:20],
        'expr':predicates[0] if len(predicates)==1 else {'op':'and','args':predicates},
        'message':'原文要求逐实际对象取得相应参考系数；已执行的真实参考系数缺少对应取值或明示兜底',
        'rules':rules,'owner':'coefficient_policy'}
    return [check],{'rules':rules,'actual_factors':actual,'check':check}


def _year_to_object_average(quote):
    return bool(re.search(r'月平均|月均',quote) and re.search(r'本年|当年',quote) and
                re.search(r'1\s*月|一月',quote) and re.search(r'本月|(?:项目|订单|合同|对象)月|所属月份|所属月',quote) and
                re.search(r'实际有出货.{0,20}月份数',quote))


def _linked_history_window_constraints(obligations):
    """Keep a split prohibition bound to the unique explicit definition in
    its own original source unit. A different source, ambiguous definition,
    or other type of comparison is not inferred to have the same meaning.
    """
    definitions=defaultdict(list)
    for rid,r in obligations.items():
        if r.get('unit') and not r.get('formula') and r.get('kind')!='output' and _year_to_object_average(r['quote']):
            definitions[r['unit']].append(rid)
    result={}
    for rid,r in obligations.items():
        matches=definitions.get(r.get('unit'),[])
        if len(matches)!=1 or rid in matches or r.get('formula') or r.get('kind')=='output':continue
        if _history_window_prohibition(r['quote']):
            result[rid]=matches[0]
    return result


def _history_window_prohibition(quote):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。;；.')
    return bool(re.fullmatch(r'(?:不得|不能|不允许|严禁)(?:用|以|采用)(?:整个(?:\d{4}年)?\d{1,2}(?:[-~至到]\d{1,2})?月|整段期间|全期|全年|整个核算期间)(?:月)?平均(?:出货|金额|值)?(?:替代|代替)(?:各)?(?:项目|订单|合同|主对象|对象)(?:所属)?(?:月份|月)(?:的?(?:月)?平均(?:出货|金额|值)?)?',q))


def _standalone_year_to_object_average(quote):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。;；.')
    parts=[x for x in re.split(r'[。;；]+',q) if x]
    # A reviewed proposal may preserve the definition and its prohibition in
    # one clause. Both are satisfied by the same actual as-of-month query.
    # An additional unrelated policy is not swept into that proof.
    return bool(parts and re.fullmatch(r'(?:该)?(?:客户|门店|对象)?月平均出货(?:按(?:现行|本次|本批|原有|原)?规则)?从(?:本年|当年)(?:1|一)月累计(?:至|到)(?:各|每个)?(?:项目|订单|合同|主对象|对象)(?:所属)?(?:月份|月)[,，](?:再)?除(?:以)?(?:该)?(?:客户|门店|对象)?实际有出货(?:的)?月份数',parts[0])
                and all(_history_window_prohibition(x) for x in parts[1:]))


def source_period_averages(catalog,scope,obligations,period,program,*,history_period=None,history_binding=None):
    """Compile explicit year-to-object-month averages at the actual grain.

    Only an original definition with a real distinct-activity-month
    denominator, one unambiguous physical amount/group/month field and a
    complete year-start scope can be materialized without a model formula.
    Partial historical inputs or ambiguous dimensions stay on the normal
    binding/clarification path.
    """
    if history_binding:
        from bonus_agent.adaptive_history import history_axes
        axes=history_axes(catalog,scope,obligations)
        if not axes or history_binding.get('axes')!=axes:
            raise ProgramError('实际历史来源合同与当前原文月份、分组或销售金额字段不一致',owner='reference_mapping',kind='binding',details={'failure_code':'source_history_coverage'})
        month,group,amount=axes['month'],axes['group'],axes['amount']
        definitions={rid:obligations[rid] for rid in axes['definition_rules']}
        conditions=[{'op':'eq','args':[{'op':'year','args':[{'field':month}]},{'op':'year','args':[{'key':month}]}]},
                    {'op':'le','args':[{'field':month},{'key':month}]},
                    {'op':'ne','args':[{'field':amount},0]}]
        if history_binding['where'] is not True:conditions.insert(0,history_binding['where'])
        shared={'dataset':history_binding['dataset'],'match':{group:{'key':group}},'where':{'op':'and','args':conditions},'empty':'zero','nulls':'error'}
        expr={'op':'div','args':[{'query':{**shared,'aggregate':'sum','value':{'field':amount}}},
                                {'query':{**shared,'aggregate':'count_distinct','value':{'field':month}}}]}
        ident=f'source_period_average:{scope["population"]["dataset"]}:{group}:{month}:{amount}'
        linked={rid for rid,definition in _linked_history_window_constraints(obligations).items() if definition in definitions and obligations[rid]['phase']=='coefficient_policy'}
        pure={rid for rid,r in definitions.items() if any(re.match(r'^(?:\d+[.、]\s*)?月平均出货',text) for text in _explicit_rule_texts(r['quote'])) and not re.search(r'快照|暂扣|冻结',r['quote'])}
        pure.update(rid for rid,r in definitions.items() if _standalone_year_to_object_average(r['quote']))
        owner=axes.get('answer_binding',{}).get('owner','coefficient_policy')
        if axes.get('answer_binding'):
            pure.update(definitions)
            linked={rid for rid in linked if obligations[rid]['phase']==owner}
        return {ident:{'label':f'{group} 本年累计至对象月的实际出货月份平均金额','expr':expr,'type':'number','rules':list(definitions)+sorted(linked),'owner':owner}},pure|linked
    window=Period.parse(history_period or period);pop=scope['population'];ds=scope['datasets'][pop['dataset']]
    if window is None or (window.start.month,window.start.day)!=(1,1) or window.end.day!=monthrange(window.end.year,window.end.month)[1]:return {},set()
    months=[k for k in pop['keys'] if ds['fields'][k]['kind']=='month']
    if len(months)!=1:return {},set()
    month=months[0]
    observed={str(r.values[month]) for r in program.sales.rows if r.values.get(month) is not None}
    expected={f'{y:04d}{m:02d}' for y in range(window.start.year,window.end.year+1) for m in range(1,13)
              if (y,m)<=(window.end.year,window.end.month)}
    if not expected<=observed:return {},set()
    definitions={rid:r for rid,r in obligations.items() if r['phase']=='coefficient_policy' and _year_to_object_average(r['quote'])}
    if not definitions:return {},set()
    sums=source_aggregates(catalog,scope,obligations)
    fields={x['expr']['query']['value']['field'] for x in sums.values()}
    if len(fields)!=1:return {},set()
    amount=next(iter(fields));aliases=defaultdict(set)
    for src in ds['sources']:
        sheet=catalog.sheet(src);head=[normalized(x) if x is not None else '' for x in sheet.header_values(src)]
        for field in pop['keys']:
            if field==month or field not in src['columns']:continue
            col=src['columns'][field];col=col['column'] if isinstance(col,dict) else col;i=column_index_from_string(col)-1;label=head[i]
            if label:aliases[field].add(label+str(head[:i+1].count(label)) if head.count(label)>1 else label)
    groups={field for field,labels in aliases.items() if any(re.search(r'月平均|月均',r['quote']) and
            any(label and label in normalized(r['quote']) for label in labels) for r in obligations.values() if r['phase']=='coefficient_policy')}
    if len(groups)!=1:return {},set()
    group=next(iter(groups));conditions=[
        {'op':'eq','args':[{'op':'year','args':[{'field':month}]},{'op':'year','args':[{'key':month}]}]},
        {'op':'le','args':[{'field':month},{'key':month}]}]
    dataset='$population'
    if history_period:
        # An effective-rule segment is not the accounting history. Read the
        # actual full raw relation with its same real eligibility exclusions,
        # plus the rule's own year and cutoff at the object's month. The
        # parent independently checks identical source/eligibility across all
        # actual intervals before any aggregate can be approved.
        own=Period.parse(period)
        if own is None or not window.start<=own.start<=own.end<=window.end:return {},set()
        from bonus_agent.commission_segments import partition_history_where
        eligibility=partition_history_where(pop,ds['fields'],period)
        if eligibility is None:return {},set()
        if eligibility is not True:conditions.insert(0,eligibility)
        dataset=pop['dataset']
    where={'op':'and','args':conditions}
    shared={'dataset':dataset,'match':{group:{'key':group}},'where':where,'empty':'zero','nulls':'error'}
    expr={'op':'div','args':[{'query':{**shared,'aggregate':'sum','value':{'field':amount}}},
                            {'query':{**shared,'aggregate':'count_distinct','value':{'field':month}}}]}
    ident=f'source_period_average:{pop["dataset"]}:{group}:{month}:{amount}'
    # Only after the complete actual history window and group are proven can
    # the compiled as-of-object-month query satisfy the linked prohibition.
    # Do not assert that two numerically equal averages must differ: at the
    # final month (or with equal monthly amounts) that would reject valid data.
    linked={rid for rid,definition in _linked_history_window_constraints(obligations).items()
            if definition in definitions and obligations[rid]['phase']=='coefficient_policy'}
    result={ident:{'label':f'{group} 本年累计至对象月的实际出货月份平均金额','expr':expr,'type':'number','rules':list(definitions)+sorted(linked),'owner':'coefficient_policy'}}
    pure={rid for rid,r in definitions.items() if any(re.match(r'^(?:\d+[.、]\s*)?月平均出货',text) for text in _explicit_rule_texts(r['quote'])) and not re.search(r'快照|暂扣|冻结',r['quote'])}
    pure.update(rid for rid,r in definitions.items() if _standalone_year_to_object_average(r['quote']))
    return result,pure|linked


def _group_budget_definition(quote):
    pattern=r'对应(.+?)[,，、](?:求和|汇总|合计)([^/,，]+)/([^,，]+)[,，]查不到(.+?)时[,，]匹配系数指定(?:为)?([+-]?\d+(?:\.\d+)?)[。.]?'
    for text in _explicit_rule_texts(quote):
        if (m:=re.fullmatch(pattern,normalized(text))) and '预算' in m[3] and '预算' in m[4]:return m
    return None


def _normalized_monthly_budget_source(catalog,data,amounts):
    """Prove the same physical budget month axis after an approved unpivot.

    The source may have been bound at an earlier stage for a separate
    material requirement. Do not require a redundant ratio rule citation,
    and do not trust the model's logical dataset name or result amount.
    """
    from bonus_agent.adaptive_sources import source_unpivot_columns
    from bonus_agent.source_months import month_heading
    if len(amounts)!=1:return None
    amount=amounts[0];keys=data.get('grain',{}).get('keys',[])
    months=[f for f in keys if data['fields'][f].get('kind')=='month']
    if len(months)!=1:return None
    month=months[0];proof=[]
    unrelated=r'实际|實際|实绩|實績|成交|实收|實收|回款|对比|對比|比较|比較|差额|差額|达成|達成|完成率|actual|variance|comparison'
    def budget_only(name):return bool(re.search(r'预算|預算|budget',name,re.I) and not re.search(unrelated,name,re.I))
    for src in data.get('sources',[]):
        u=src.get('unpivot')
        if not isinstance(u,dict) or u.get('label')!=month or u.get('value')!=amount:return None
        sheet=catalog.sheet(src)
        # The actual file/sheet identifies this budget view, not a label
        # invented for a table containing actual income or comparisons.
        if not (budget_only(sheet.name) or budget_only(sheet.file) and not re.search(unrelated,sheet.name,re.I)):return None
        columns=source_unpivot_columns(src);headers=sheet.header_values(src);seen=set();axis=[]
        if not columns:return None
        for col in columns:
            i=column_index_from_string(col)-1
            if i>=len(headers):return None
            label=headers[i];heading=month_heading(label)
            if not heading or heading.ambiguous or heading.month is None or re.search(unrelated,str(label),re.I):return None
            identity=(heading.year,heading.month)
            if identity in seen:return None
            seen.add(identity);axis.append({'column':col,'actual_header':str(label),'year':heading.year,'month':heading.month})
        proof.append({'file':sheet.file,'sheet':sheet.name,'physical_sheet_id':src['sheet'],'header_row':src.get('header_row',1),
                      'month_field':month,'amount_field':amount,'month_columns':columns,'actual_axis':axis})
    return proof or None


def _explicit_group_budget_relation(catalog,scope,data,dimensions,rid,*,wide_months=None,normalized_month_axis=False):
    """Derive a witnessed optional budget lookup from actual column pairs.

    A model may cite only a general reference rule, or attach the legal
    name instead of the expressly specified short name. The verified
    physical dimension wording and unique reference grain determine the
    forward lookup; lack of a redundant rule ID is not missing evidence.
    """
    pop=scope['population'];main=scope['datasets'][pop['dataset']]
    grain=data.get('grain',{});keys=grain.get('keys',[])
    if grain.get('kind')!='unique':return None
    ref_names=_physical_field_names(catalog,data);main_names=_physical_field_names(catalog,main)
    amounts=[f for f,v in data['fields'].items() if v['kind']=='money']
    if len(amounts)!=1 and not wide_months:return None
    cited=rid in set(data.get('rules',[])+grain.get('rules',[])+[r for rel in data.get('relationships',[]) for r in rel.get('rules',[])])
    physical_budget=any('预算' in x or 'budget' in x.casefold() for f in amounts for x in ref_names[f])
    if wide_months:
        physical_budget=physical_budget or any(re.search(r'预算|budget',catalog.sheet(src).file+' '+catalog.sheet(src).name,re.I) for src in data.get('sources',[]))
    normalized_budget=None
    if not cited and not physical_budget and normalized_month_axis:
        normalized_budget=_normalized_monthly_budget_source(catalog,data,amounts)
        physical_budget=bool(normalized_budget)
    # Purpose and logical label are LLM annotations. The actual unique
    # budget field, literal source dimensions and real physical headings
    # are sufficient even if the LLM incorrectly labeled it "business".
    if not cited and not physical_budget:return None
    month_keys=[k for k in pop['keys'] if main['fields'][k]['kind']=='month']
    def main_field(label):
        names={f for f,labels in main_names.items() if normalized(label) in labels}
        if not names and normalized(label) in ('月','月份','所属月份','核算月份','当月') and len(month_keys)==1:names=set(month_keys)
        return next(iter(names)) if len(names)==1 else None
    def ref_fields(label):
        names={f for f in keys if normalized(label) in ref_names[f]}
        if not names and normalized(label) in ('月','月份','所属月份','核算月份','当月'):
            names={f for f in keys if data['fields'][f]['kind']=='month'}
        return names
    def compatible(reference,source):
        a=data['fields'][reference]['kind'];b=main['fields'][source]['kind']
        return a==b or {a,b}<={'text','id'}
    pairs=[]
    for clause in re.split(r'[,，、]',dimensions):
        labels=re.split(r'与|及|和',clause)
        # A physical wide month axis is a period dimension even though the
        # unique row key contains only the other group fields. Its month is
        # selected from real column headings, not a guessed fixed column.
        if wide_months and len(labels)==1 and len(month_keys)==1 and main_field(labels[0])==month_keys[0] and not ref_fields(labels[0]):continue
        if len(labels)==1:directions=[(labels[0],labels[0])]
        elif len(labels)==2:directions=[(labels[0],labels[1]),(labels[1],labels[0])]
        else:return None
        choices={(reference,source) for slabel,rlabel in directions if (source:=main_field(slabel)) is not None
                 for reference in ref_fields(rlabel) if compatible(reference,source)}
        if len(choices)!=1:return None
        pairs.append(next(iter(choices)))
    mapping=dict(pairs)
    if len(mapping)!=len(pairs) or set(mapping)!=set(keys) or len(set(mapping.values()))!=len(pairs):return None
    return {'fields':list(keys),'target':pop['dataset'],'target_fields':[mapping[k] for k in keys],
            'cardinality':'optional_many','rules':[rid],'derived_from_explicit_dimensions':True,
            **({'actual_normalized_month_budget_source':normalized_budget} if normalized_budget else {})}


def _wide_budget_month_fields(catalog,data,period):
    """Map actual independent month headings to already bound money fields."""
    from bonus_agent.source_months import month_heading
    from bonus_core.data.period import Period
    selected=Period.parse(period)
    if selected is None or any(data['fields'][f].get('kind')=='month' for f in data.get('grain',{}).get('keys',[])):return {}
    headings=_physical_field_names(catalog,data);by_month={}
    for f,v in data['fields'].items():
        if v.get('kind')!='money':continue
        actual=set()
        for label in headings[f]:
            found=month_heading(label)
            if found is None:return {}
            try:actual.add(found.value(selected))
            except ValueError:return {}
        if len(actual)!=1:return {}
        month=actual.pop()
        if month in by_month:return {}
        by_month[month]=f
    required={f'{year:04d}{month:02d}' for year in range(selected.start.year,selected.end.year+1) for month in range(1,13)
              if selected.start.year*12+selected.start.month<=year*12+month<=selected.end.year*12+selected.end.month}
    return {m:by_month[m] for m in sorted(required)} if required and required<=set(by_month) else {}


def _pivot_sum_budget_field(catalog, data, requested):
    """Prove a direct SUM numerator, without changing global field aliases.

    Check unbound columns too. A second amount with a different currency or
    scale makes the short name insufficient, even if only one was projected.
    """
    wanted = normalized(requested)
    if not wanted or not data.get('sources'):
        return None
    evidence = []
    amount = None
    for src in data['sources']:
        if src.get('unpivot') or src.get('constants'):
            return None
        sheet = catalog.sheet(src)
        matches = []
        for index, value in enumerate(sheet.header_values(src), 1):
            label = normalized(value) if value is not None else ''
            measure = re.sub(r'^求和[项項]:', '', label)
            base = re.sub(r'\([^()]*\)$', '', measure)
            if wanted in (measure, base, base.replace('金额', '额')):
                matches.append((index, label, measure, base))
        if len(matches) != 1:
            return None
        index, label, measure, base = matches[0]
        if (measure == label or not base or measure not in (base, base + '(本位币)')
                or normalized(sheet.header_label(src, index, verify=True)) != label):
            return None
        col = get_column_letter(index)
        fields = [name for name, binding in src['columns'].items()
                  if (binding.get('column') if isinstance(binding, dict) else binding) == col]
        if len(fields) != 1 or (amount is not None and amount != fields[0]):
            return None
        amount = fields[0]
        spec = data['fields'][amount]
        if (src['columns'][amount] != col or spec['kind'] != 'money'
                or spec.get('unit', 'raw') != 'raw'):
            return None
        evidence.append({'sheet': src['sheet'], 'column': col, 'label': label})
    if len({item['label'] for item in evidence}) != 1:
        return None
    return amount, evidence


def source_group_budget_coefficients(catalog,scope,datasets,units,obligations,attributes,schedules,period,program=None,*,wide=False,normalized_month_axis=True,pivot_sum_headers=True):
    """Compile an explicit grouped-actual / uniquely bound budget definition.

    This recognises a source grammar, not a business dataset or set of
    expected amounts. Both the numerator dimensions and the denominator
    join are proven by physical headers and the reviewed reference relation.
    Ambiguous columns, table axes or policies remain model tasks.
    """
    pop=scope['population'];ds=scope['datasets'][pop['dataset']]
    def physical_aliases(data):
        result=defaultdict(set)
        for field,labels in _physical_field_names(catalog,data).items():
            for label in labels:
                result[label].add(field)
                if data['fields'][field]['kind']=='money':
                    base=re.sub(r'\([^)]*\)$','',label);result[base].add(field);result[base.replace('金额','额')].add(field)
        return result
    aliases=physical_aliases(ds)
    month_keys=[k for k in pop['keys'] if ds['fields'][k]['kind']=='month']
    def raw_field(text,*,money=False):
        fields=aliases.get(normalized(text),set())
        if not fields and not money and normalized(text) in ('月','月份','所属月份','核算月份','当月') and len(month_keys)==1:return month_keys[0]
        if len(fields)!=1:return None
        field=next(iter(fields))
        if money:return field if ds['fields'][field]['kind']=='money' else None
        ident=f'source:{pop["dataset"]}:{field}'
        return field if field in pop['keys'] or ident in attributes else None
    def operand(field):return {'key':field} if field in pop['keys'] else {'ref':f'source:{pop["dataset"]}:{field}'}
    def dimensions(text,data,relation):
        # “对应 A 与 B” can be two names of the *same joined dimension*.
        # Resolve that pair through the already reviewed actual relationship
        # (e.g. source short name -> reference full-name column), not by
        # treating every noun in the sentence as a new source grouping key.
        ref_aliases=physical_aliases(data);join=dict(zip(relation['fields'],relation['target_fields']));result=[]
        for clause in re.split(r'[,，、]',text):
            names_=re.split(r'与|及|和',clause);resolved=[raw_field(x) for x in names_]
            if len(names_)==2:
                pairs={field for i,field in enumerate(resolved) if field is not None and any(join.get(f)==field for f in ref_aliases.get(normalized(names_[1-i]),set()))}
                if len(pairs)==1:resolved=list(pairs)
            if None in resolved:return None
            result.extend(resolved)
        return result if len(result)==len(set(result)) and set(relation['target_fields'])<=set(result) else None
    def node(label,expr,rids):return {'label':label,'expr':expr,'type':'number','rules':list(dict.fromkeys(rids)),'owner':'coefficient_policy'}
    def ref(mid):return {'ref':mid}
    def operation(op,*args):return {'op':op,'args':list(args)}
    source_rows=None
    def lookup_casefold(name,data,relation,match):
        nonlocal source_rows
        fields=relation['fields'];targets=relation['target_fields']
        indexes=[i for i,(f,t) in enumerate(zip(fields,targets)) if data['fields'][f]['kind']=='text' and ds['fields'][t]['kind']=='text']
        if not indexes:return match,None,[]
        if source_rows is None:
            probe=program or _compile_prefix(catalog,scope['datasets'],pop,_empty_fragment(),period,calculate=False,allow_unbound=True)
            groups,_=probe.prepare_population();source_rows=[row for rows in groups.values() for row in rows]
        reference=read_datasets(catalog,{name:data},period=period,owner='coefficient_policy')[0][name].rows
        def folded(key):return tuple(v.casefold() if i in indexes and isinstance(v,str) else v for i,v in enumerate(key))
        source_keys={tuple(r.values[t] for t in targets) for r in source_rows};ref_keys={tuple(r.values[f] for f in fields) for r in reference}
        ref_fold=defaultdict(set);source_fold=defaultdict(set)
        for k in ref_keys:ref_fold[folded(k)].add(k)
        for k in source_keys:source_fold[folded(k)].add(k)
        candidates=[k for k in source_keys-ref_keys if folded(k) in ref_fold]
        if not candidates:return match,None,[]
        # Only case-equivalent text across an exact reviewed relation is
        # normalized. Distinct real identities in either source must not be
        # merged or arbitrarily chosen, even when their amounts happen to agree.
        relevant={folded(k) for k in source_keys}
        conflicts=[k for k in relevant if len(ref_fold.get(k,()))>1 or len(source_fold[k])>1]
        if conflicts:
            k=conflicts[0];raise ProgramError('同名大小写归一化后出现不同实际关联键，无法唯一匹配预算',owner='coefficient_policy',kind='binding',dataset=name,details={'source_keys':list(source_fold[k]),'reference_keys':list(ref_fold.get(k,())),'relationship':relation})
        where=[];remaining=dict(match)
        for i in indexes:
            f=fields[i];v=remaining.pop(f)
            where.append(operation('eq',operation('casefold',{'field':f}),operation('casefold',v)))
        examples=[{'source':list(k),'reference':list(next(iter(ref_fold[folded(k)])))} for k in sorted(candidates,key=repr)]
        return remaining,where[0] if len(where)==1 else operation('and',*where),examples
    layouts=native_interval_layouts(catalog);axes={}
    for sid,s in schedules.items():
        layout=s.get('layout',{});table=layouts.get(layout.get('table'))
        if not table or not table['percent_axis'] or s.get('method')!='whole':continue
        form=next((f for f in table['forms'] if f['layout']==layout),None)
        if form and '预算' in normalized(table['title']+' '+str(form['axis'])):axes[sid]=form['rate_label']
    from bonus_agent.budget_policy import budget_zero_authority
    definitions={};common_zero={}
    for rid,r in obligations.items():
        if r['phase']!='coefficient_policy' or r.get('formula'):continue
        quote=normalized(r['quote'])
        m=_group_budget_definition(r['quote'])
        if m:definitions[rid]=m
        if explicit:=budget_zero_authority(quote):
            common_zero[rid]=explicit
    metrics={};compiled={};covered=set()
    for rid,m in definitions.items():
        amount=raw_field(m[2],money=True)
        pivot_evidence=None
        if pivot_sum_headers and not amount and not aliases.get(normalized(m[2])):
            if pivot:=_pivot_sum_budget_field(catalog,ds,m[2]):
                amount,pivot_evidence=pivot
        if not amount:continue
        source=units[obligations[rid]['unit']]['text'];subject=normalized(source.split('|',1)[0]);prefix=re.split(r'达成(?:率|比例)?',subject,maxsplit=1)[0]
        if not prefix or prefix==subject:continue
        candidates=[]
        for name,data in datasets.items():
            if name==pop['dataset'] or data['grain']['kind']!='unique':continue
            values=[k for k,v in data['fields'].items() if v['kind']=='money']
            month_fields=_wide_budget_month_fields(catalog,data,period) if wide else {}
            if len(values)!=1 and not month_fields:continue
            relationships=[rel for rel in data.get('relationships',[]) if rel['target']==pop['dataset']]
            if derived:=_explicit_group_budget_relation(catalog,scope,data,m[1],rid,wide_months=month_fields,normalized_month_axis=normalized_month_axis):
                actual_map=dict(zip(derived['fields'],derived['target_fields']))
                exact=[rel for rel in relationships if dict(zip(rel['fields'],rel['target_fields']))==actual_map and rid in rel.get('rules',[])]
                relationships=exact if len(exact)==1 else [derived]
            for relation in relationships:
                if relation['target']!=pop['dataset'] or rid not in relation.get('rules',[]) or set(relation['fields'])!=set(data['grain']['keys']):continue
                dims=dimensions(m[1],data,relation)
                if not dims or not any(ds['fields'][x]['kind']=='month' for x in dims):continue
                # All named non-month grouping dimensions must participate
                # in the reference relation. A wide month axis is the only
                # explicitly proven exception to the row-key mapping.
                if month_fields:
                    axis=[x for x in dims if ds['fields'][x]['kind']=='month']
                    if len(axis)!=1 or set(relation['target_fields'])!=set(dims)-set(axis):continue
                    value=None
                    for month,field in reversed(list(month_fields.items())):
                        value=operation('if',operation('eq',operand(axis[0]),month),{'field':field},value)
                    if len(month_fields)==1:value={'field':next(iter(month_fields.values()))}
                else:value={'field':values[0]}
                candidates.append((name,value,dict(zip(relation['fields'],map(operand,relation['target_fields']))),dims,relation,month_fields))
        applicable=[sid for sid,label in axes.items() if prefix in normalized(label)]
        if len(candidates)!=1 or len(applicable)!=1:continue
        name,value,match,dims,relation,month_fields=candidates[0]
        sid=applicable[0]
        fallback=to_decimal(m[5])
        applicable_zero={k:v for k,(target,v) in common_zero.items() if target in ('',prefix)}
        if any(v!=fallback for v in applicable_zero.values()):
            continue
        zero=list(applicable_zero)
        original_match=deepcopy(match);match,where,casefold_evidence=lookup_casefold(name,datasets[name],relation,match)
        suffix=':'.join([pop['dataset'],*dims,name]);total,denom,ratio,factor=[f'source_group_{kind}:{suffix}' for kind in ('sum','budget','ratio','factor')]
        metrics[total]=node(f'{prefix}实际销售额（原文分组明细合计，不使用项目计算基数）',{'query':{'dataset':'$population','aggregate':'sum','match':{f:operand(f) for f in dims},'value':{'field':amount},'empty':'zero','nulls':'error'}},[rid])
        budget_query={'dataset':name,'aggregate':'unique','match':match,'value':value,'empty':'null','nulls':'ignore','duplicates':'error'}
        if where:budget_query['where']=where
        metrics[denom]=node(f'{prefix}对应预算（实际唯一关联）',{'query':budget_query},[rid])
        missing=operation('is_missing',ref(denom))
        if zero:missing=operation('or',missing,operation('eq',ref(denom),0))
        metrics[ratio]=node(subject,operation('if',missing,None,operation('div',ref(total),ref(denom))),[rid,*zero])
        metrics[factor]=node(f'{prefix}达成系数',operation('if',operation('is_missing',ref(ratio)),{'num':str(fallback)},{'tier':{'schedule':sid,'value':ref(ratio),'output':'rate'}}),[rid,*zero,*schedules[sid].get('rules',[])])
        compiled[rid]={'prefix':prefix,'metrics':(total,denom,ratio,factor),'fallback':fallback,'schedule':sid,'dimensions':dims,'budget_dataset':name,'budget_match':original_match,'casefold_evidence':casefold_evidence,'amount_field':amount}
        if pivot_evidence:compiled[rid]['pivot_sum_source']=pivot_evidence
        if month_fields:compiled[rid]['actual_wide_month_fields']=month_fields
        if relation.get('derived_from_explicit_dimensions'):compiled[rid]['derived_reference_relation']=relation
        covered.add(rid)
    # Shared definitions are covered only when all of their explicit grouped
    # ratio implementations have been materialized. Do not silently consume
    # a partially implemented policy.
    if compiled and set(compiled)==set(definitions):
        for rid,(target,value) in common_zero.items():
            applicable_targets=[v for v in compiled.values() if target in ('',v['prefix'])]
            if applicable_targets and all(v['fallback']==value for v in applicable_targets):
                covered.add(rid)
        for rid,r in obligations.items():
            if r['phase']!='coefficient_policy' or rid in covered or r.get('formula'):continue
            quote=normalized(r['quote'])
            if re.search(r'达成率.*当月实际.+(?:合计|汇总)/当月预算',quote) and all(v['prefix']+'达成' in quote for v in compiled.values()):
                for v in compiled.values():
                    for mid in (v['metrics'][0],v['metrics'][2]):metrics[mid]['rules'].append(rid)
                covered.add(rid)
            for v in compiled.values():
                fallback=re.search(r'系数(?:固定|指定|取)(?:为)?[“”"]*([+-]?\d+(?:\.\d+)?)',quote)
                if '不在' in quote and '预算内' in quote and normalized(axes[v['schedule']]).removeprefix('该') in quote and fallback and to_decimal(fallback[1])==v['fallback']:
                    if rid not in metrics[v['metrics'][3]]['rules']:metrics[v['metrics'][3]]['rules'].append(rid)
                    covered.add(rid)
    return metrics,covered,{rid:{**v,'fallback':str(v['fallback'])} for rid,v in compiled.items()}


def verify_explicit_group_scope(catalog,scope,obligations,metrics,financial_ids,*,pivot_sum_headers=True):
    """Reject a project-only total masquerading as a real group amount.

    Even when an ambiguous reference table prevents the deterministic
    grouped-budget shortcut, an explicit source grouping cannot be silently
    implemented as the narrower project sum. No comparison with an answer
    or numeric threshold is used here.
    """
    pop=scope['population'];main=scope['datasets'][pop['dataset']];physical=_physical_field_names(catalog,main)
    month=[k for k in pop['keys'] if main['fields'][k]['kind']=='month']
    for rid,r in obligations.items():
        if r['phase']!='coefficient_policy' or r.get('formula') or not (definition:=_group_budget_definition(r['quote'])):continue
        dims=[]
        for group in re.split(r'[,，、]',definition[1]):
            labels=re.split(r'与|及|和',group)
            fields={f for f,names in physical.items() if any(normalized(label) in names for label in labels)}
            if not fields and len(month)==1 and any(normalized(label) in ('月','月份','所属月份','核算月份','当月') for label in labels):fields=set(month)
            if len(fields)!=1:break
            dims.append(next(iter(fields)))
        else:
            if set(dims)==set(pop['keys']):continue
            raw={f for f,names in physical.items() if main['fields'][f]['kind']=='money' and any(normalized(definition[2]) in (label,re.sub(r'\([^)]*\)$','',label),re.sub(r'\([^)]*\)$','',label).replace('金额','额')) for label in names)}
            if pivot_sum_headers and not raw and (pivot:=_pivot_sum_budget_field(catalog,main,definition[2])):
                raw.add(pivot[0])
            for mid,m in metrics.items():
                q=m.get('expr',{}).get('query',{}) if isinstance(m.get('expr'),dict) else {}
                if mid not in financial_ids or rid not in m.get('rules',[]) or q.get('dataset')!='$project' or q.get('aggregate')!='sum' or not isinstance(q.get('value'),dict) or q['value'].get('field') not in raw:continue
                raise ProgramError('原文要求按指定分组汇总全部实际记录，却把单个核算对象的金额当作分组金额。多个对象属于同一组时，分组金额必须包含所有符合条件的对象。',owner='coefficient_policy',kind='coverage',metric=mid,rules=[rid],details={'failure_code':'group_aggregation_grain','actual_quote':r['quote'],'required_group_fields':dims,'actual_primary_keys':pop['keys'],'actual_query':q,'required_dataset':'$population','example':'同一组有60和40两笔对象时，分组基数为100，不是各用60和40除以同一预算。'})


def _source_term(value):
    """Only for finding semantic column/table labels, never business IDs."""
    return normalized(value).translate(str.maketrans({'滯':'滞','庫':'库','應':'应','額':'额','係':'系','數':'数','項':'项','發':'发','凍':'冻'})).replace('的','').replace('款','')


def _dataset_source_context(catalog,data):
    return _source_term(' '.join([data.get('label',''),*[catalog.sheet(src).file+' '+catalog.sheet(src).name for src in data.get('sources',[])]]))


def _complete_object_match(catalog,scope,data):
    pop=scope['population'];main=scope['datasets'][pop['dataset']];keys=pop['keys'];grain=data.get('grain',{})
    ownkeys=grain.get('keys',[])
    if grain.get('kind')!='unique' or len(ownkeys)!=len(keys):return None
    left=_physical_field_names(catalog,data);right=_physical_field_names(catalog,main);pairs={}
    for f in ownkeys:
        kind=data['fields'][f]['kind']
        candidates={k for k in keys if (kind==main['fields'][k]['kind'] or {kind,main['fields'][k]['kind']}<={'text','id'})
                    and left[f]&right[k]}
        if not candidates and kind=='month':candidates={k for k in keys if main['fields'][k]['kind']=='month'}
        if len(candidates)!=1:return None
        pairs[f]=next(iter(candidates))
    return {f:{'key':k} for f,k in pairs.items()} if set(pairs.values())==set(keys) else None


def _reference_amount_definition(quote):
    for text in _explicit_rule_texts(quote):
        m=re.fullmatch(r'对应([^,，]+)[,，]([^/,，]+金额)/([^,，]+月平均(?:出货)?金额)[,，]查不到([^,，]+金额)时[,，]匹配系数指定(?:为)?([+-]?\d+(?:\.\d+)?)[。.]?',normalized(text))
        if m and _source_term(m[2])==_source_term(m[4]):return m
    return None


def native_reference_axis_titles(catalog,units,obligations,*,tables=None):
    """Link literal amount-vs-monthly-average titles to their real rate axis.

    A standalone slide caption, its physical native percentage table, and
    a unique complete original numerator/group/denominator/fallback rule
    must all agree. No extra formula, missing-data restriction or business
    choice is invented. Unmatched or compound instructions remain separate.
    """
    tables=native_interval_layouts(catalog) if tables is None else tables
    definitions={rid:(_source_term(m[2]).removesuffix('金额'),_source_term(m[1])) for rid,r in obligations.items()
                 if not r.get('formula') and (m:=_reference_amount_definition(r['quote']))}
    found={}
    for rid,r in obligations.items():
        source=units.get(r.get('unit'),{});quote=r['quote']
        if source.get('authority') or source.get('table') or r.get('formula') or r.get('kind')=='output':continue
        if normalized(quote)!=normalized(source.get('active_text',source.get('text',''))):continue
        if proof:=_native_reference_title_binding(catalog,source,quote,definitions,tables):found[rid]=proof
    return found


def _native_reference_title_binding(catalog,source,quote,definitions,tables):
    page=re.fullmatch(r'第(\d+)页',source.get('where',''))
    if not page:return None
    title=_source_term(quote)
    hit=re.fullmatch(r'(?P<subject>[\u4e00-\u9fff]{2,36})金额(?:vs|/)(?P<group>[\u4e00-\u9fff]{1,20})月(?:平均|均)(?:出货|发货|销售)?金额',title,re.I)
    if not hit:return None
    group=re.sub(r'^(?:该|本|同一|对应)','',hit['group'])
    candidates=[definition for definition,(subject,dimension) in definitions.items()
                if subject.endswith(hit['subject']) and group and dimension.startswith(group)]
    physical=[tid for tid,t in tables.items() if t['percent_axis'] and len(t['forms'])==1 and
              catalog.tables[tid].file==source.get('file') and catalog.tables[tid].page==int(page[1]) and
              title in {_source_term(part) for part in t['title'].split('|')}]
    if len(candidates)==len(physical)==1:return {'definition':candidates[0],'table':physical[0],'quote':quote}
    return None


def annotate_native_reference_axis_contracts(catalog,units):
    """Derive a complete comparison-caption contract from original sources.

    A model can split a native percentage-axis title into its numerator and
    denominator. That must not create two impossible raw-field obligations.
    Require its physical same-page table plus a unique complete actual ratio
    definition elsewhere in the current original materials, not an LLM label.
    """
    tables=native_interval_layouts(catalog);definitions={}
    for uid,u in units.items():
        u.pop('native_reference_axis_contract',None)
        if any(u.get(k) for k in ('superseded_entirely','structural_header','administrative_preamble')):continue
        if m:=_reference_amount_definition(u.get('active_text',u['text'])):
            definitions[uid]=(_source_term(m[2]).removesuffix('金额'),_source_term(m[1]))
    for uid,u in units.items():
        if any(u.get(k) for k in ('authority','table','superseded_entirely','structural_header','administrative_preamble')):continue
        quote=u.get('active_text',u['text'])
        if proof:=_native_reference_title_binding(catalog,u,quote,definitions,tables):
            actual=units[proof['definition']]
            u['native_reference_axis_contract']={**proof,'definition_source':{'file':actual['file'],'where':actual['where'],
                'quote':actual.get('active_text',actual['text']),'digest':fingerprint(actual.get('active_text',actual['text']))}}
    # Actual native rows are also independent of model enum choices. An
    # unlabeled percentage-axis coefficient table can derive its role from
    # the complete physical caption/ratio proof above (not a guessed label).
    from bonus_agent.adaptive_rules import _native_parameter_row,_native_parameter_owner
    ratio_tables={u['native_reference_axis_contract']['table'] for u in units.values() if u.get('native_reference_axis_contract')}
    for uid,u in units.items():
        u.pop('native_interval_row_contract',None)
        tid=u.get('table');t=tables.get(tid)
        if not t or any(u.get(k) for k in ('authority','superseded_entirely','structural_header','administrative_preamble')) or not _native_parameter_row(u):continue
        row=u.get('row');forms=[f['layout'] for f in t['forms'] if row in f['layout'].get('rows',[]) or row==f['layout'].get('rate_row')]
        if not forms:continue
        owner=_native_parameter_owner(u)
        if tid in ratio_tables:
            if owner not in (None,'coefficient_policy'):continue
            owner='coefficient_policy'
        if owner not in ('project_policy','coefficient_policy'):continue
        u['native_interval_row_contract']={'phase':owner,'table':tid,'physical_row':row,'layouts':forms,'source_digest':fingerprint(u['text'])}


def native_factor_unit_proofs(catalog,units,obligations,*,tables=None):
    """Prove the value is a coefficient from its actual consuming definition.

    The percentage axis is only a lookup input. A naked value in a proved
    coefficient row is a multiplier; explicit value-cell/header units still
    outrank this fallback. No model paraphrase, amount or department name is
    used as unit evidence.
    """
    tables=native_interval_layouts(catalog) if tables is None else tables
    matches=defaultdict(list);ratio_definitions={}
    for rid,rule in obligations.items():
        unit=units.get(rule.get('unit'),{});raw=unit.get('active_text',unit.get('text',''));quote=rule.get('quote','')
        if unit.get('superseded_entirely') or unit.get('table') or rule.get('formula') or not normalized(quote) or normalized(quote) not in normalized(raw):continue
        if m:=_reference_amount_definition(quote):ratio_definitions[rid]=(_source_term(m[2]).removesuffix('金额'),_source_term(m[1]))
        if not _group_budget_definition(quote):continue
        subject=normalized(raw.split('|',1)[0]);group=re.fullmatch(r'(.{1,30})达成(?:率|比例)',subject)
        if not group:continue
        candidates=[(tid,f) for tid,t in tables.items() if t['percent_axis'] and '预算' in normalized(t['title'])
                    for f in t['forms'] if group[1] in normalized(f['rate_label'])]
        if len(candidates)==1:
            tid,f=candidates[0];matches[f['id']].append({'kind':'actual_group_budget_coefficient_unit','definition_rule':rid,
                'definition_quote':quote,'definition_source':{'file':unit.get('file'),'where':unit.get('where')},
                'table':tid,'actual_table_title':tables[tid]['title'],'actual_rate_label':f['rate_label'],'actual_layout':deepcopy(f['layout'])})
    for uid,unit in units.items():
        if any(unit.get(k) for k in ('superseded_entirely','table','authority','structural_header','administrative_preamble')):continue
        raw=unit.get('active_text',unit.get('text',''))
        if proof:=_native_reference_title_binding(catalog,unit,raw,ratio_definitions,tables):
            tid=proof['table'];f,=tables[tid]['forms'];rid=proof['definition'];rule=obligations[rid];definition=units[rule['unit']]
            matches[f['id']].append({'kind':'actual_reference_ratio_coefficient_unit','definition_rule':rid,
                'definition_quote':rule['quote'],'definition_source':{'file':definition.get('file'),'where':definition.get('where')},
                'table':tid,'actual_table_title':tables[tid]['title'],'actual_rate_label':f['rate_label'],'actual_layout':deepcopy(f['layout']),
                'actual_caption':{'unit':uid,'file':unit.get('file'),'where':unit.get('where'),'quote':raw}})
    # A common rule may be quoted twice; only one actual definition and
    # one physical form justify this automatic fallback. Ambiguous sources
    # stay in normal independent model/business review.
    result={}
    for name,proofs in matches.items():
        distinct={fingerprint(p):p for p in proofs}
        if len(distinct)==1:result[name]={**next(iter(distinct.values())),'unmarked_value_unit':'raw','explicit_value_unit_precedence':True}
    return result


def verify_native_factor_schedule_units(catalog,units,obligations,schedules,*,owner='coefficient_policy'):
    """Recheck persisted/program-executed rates from current physical evidence."""
    from bonus_agent.adaptive_interval_evidence import determined_native_rate_unit
    from bonus_agent.adaptive_sources import convert_value
    tables=native_interval_layouts(catalog);proofs=native_factor_unit_proofs(catalog,units,obligations,tables=tables)
    forms={f['id']:f for t in tables.values() for f in t['forms']}
    by_layout={fingerprint(p['actual_layout']):(forms[name],p) for name,p in proofs.items()}
    for sid,s in schedules.items():
        if not isinstance(s,dict) or not s.get('layout'):continue
        form,proof=by_layout.get(fingerprint(s['layout']),(None,None))
        if not proof:continue
        wanted=determined_native_rate_unit(form,raw_factor=True);actual=s.get('rate_unit')
        if not wanted or wanted==actual:continue
        for i,value in enumerate(form['rates']):
            correct=convert_value(value,{'kind':'number','unit':wanted,'nullable':False},location=str(proof['actual_layout']))
            got=convert_value(value,{'kind':'number','unit':actual,'nullable':False},location=str(proof['actual_layout']))
            if correct!=got:
                layout=form['layout'];table=catalog.tables[proof['table']];row=layout['rows'][i] if layout['orientation']=='rows' else layout['rate_row'];col=layout['rate_column'] if layout['orientation']=='rows' else layout['columns'][i]
                loc=f'{table.file}/{table.title} 第{row}行第{col}列'
                raise ProgramError(f'{loc} 的实际系数 {value} 被选档合同按错误单位换算成 {got}；原文证明该值应为 {correct}。',owner=owner,kind='binding',metric=sid,location=loc,
                    rules=[proof['definition_rule']],details={'failure_code':'physical_rate_unit','actual_raw':str(value),'actual_heading':form['rate_label'],
                    'required_unit':wanted,'actual_unit':actual,'required_value':str(correct),'actual_value':str(got),'actual_factor_source_proof':proof})


def _reference_snapshot_subjects(quote,known,*,period=None,require_period=False):
    """Recognize a complete, explicit shared reference snapshot obligation.

    All named subjects must already have real reference-amount definitions.
    Do not treat a primary ledger, unknown auxiliary source, exception, or
    hypothetical example as an authorization to use an undated snapshot.
    """
    text=re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(quote)).rstrip('。;；')
    span=r'(?:(?:\d{4}年)?\d{1,2}月?(?:[-~至到](?:\d{4}年)?\d{1,2})?月|\d{4}-\d{1,2}(?:~\d{4}-\d{1,2})?)'
    match=re.fullmatch(r'(?:本批|本次|本期)?(?P<batch>'+span+r')?(?:现有|当前|已有|同一份?)?(?P<subjects>[^;；。]+?)快照(?:均|统一)?(?:用于|适用于)(?P<applies>'+span+r'|本批|本次|本期)?(?:全部|所有)(?:项目|订单|合同|主对象|对象)',text)
    if not match:return set()
    subjects={_source_term(x).removesuffix('金额') for x in re.split(r'以及|和|及|与|、',match['subjects'])}
    if not subjects or not subjects<=known:return set()
    if require_period and (match['batch'] or re.search(r'\d',match['applies'] or '')):
        batch=parse_declared_period(match['batch']) if match['batch'] else None
        applies=match['applies'] or ''
        if applies and re.search(r'\d',applies):
            if not re.search(r'\d{4}',applies) and batch and batch.start.year==batch.end.year:
                applies=f'{batch.start.year}年'+applies
            actual=parse_declared_period(applies)
        else:actual=batch
        window=Period.parse(period)
        if not actual or not window or not (actual.start<=window.start<=window.end<=actual.end):return set()
        if batch and not (batch.start<=window.start<=window.end<=batch.end):return set()
    return subjects


def _distinct_detail_snapshot_proof(catalog,name,data,group,value,subject,period):
    """A current monetary detail snapshot can contain several real accounts
    for one lookup group. Prove distinct physical rows before summing them.

    Existing actual detail mappings are not changed to artificial unique
    customer tables. An absent identifier, repeated account identity,
    unrelated file/worksheet, transformed period, or duplicate source view
    cannot establish this shortcut.
    """
    from bonus_agent.adaptive_sources import read_datasets
    if not period or data.get('grain',{}).get('kind')!='detail' or len(data.get('sources',[]))!=1:return None
    if any(v['kind'] in ('month','date') for v in data['fields'].values()):return None
    physical_source=data['sources'][0];sheet=catalog.sheet(physical_source)
    if subject not in _source_term(sheet.file+' '+sheet.name) or any(physical_source.get(k) for k in ('unpivot','row_scope','skip','excluded_ranges')):return None
    headings=[normalized(v) for v in sheet.header_values(physical_source) if v is not None]
    if any(re.search(r'^(?:快照日期|快照月份|统计日期|统计月份|月份|年月|核算月|核算月份|snapshotdate|snapshotmonth|month)$',h,re.I) for h in headings):return None
    heads=_physical_field_names(catalog,data)
    if not heads[group] or not heads[value]:return None
    dimensions=[group,*[k for k,v in data['fields'].items() if k!=group and heads[k] and
        v['kind'] in ('id','text') and any(re.search(r'编号|编码|单号|账号|账户|事业部|部门|区域|组织|分公司|(?:id|code|account|number|department|region|unit)$',h,re.I) for h in heads[k])]]
    try:actual,diagnostic=read_datasets(catalog,{name:deepcopy(data)},period=period,owner='coefficient_policy');rows=actual[name].rows
    except ProgramError:return None
    if diagnostic[name]['excluded']:return None
    if not rows or len({r.source for r in rows})!=len(rows):return None
    keys=[tuple(r.values[k] for k in dimensions) for r in rows]
    if any(any(v is None or isinstance(v,str) and not v.strip() for v in row) for row in keys) or len(set(keys))!=len(rows):return None
    groups=Counter(r.values[group] for r in rows)
    return {'kind':'actual_distinct_detail_snapshot','physical_file':sheet.file,'physical_sheet':sheet.name,'group_field':group,'amount_field':value,
        'physical_identity_fields':dimensions,'physical_identity_headers':{f:sorted(heads[f]) for f in dimensions},
        'actual_rows':len(rows),'actual_distinct_identities':len(set(keys)),'actual_groups':len(groups),
        'actual_groups_with_multiple_distinct_records':sum(n>1 for n in groups.values()),
        'actual_identity_digest':fingerprint(sorted(keys,key=str)),
        'meaning':'原文按真实分组取本期无期间金额；实际已审核明细物理行及独立身份唯一，完整客户/对象分组金额取这些不同记录之和，不去重或假设其他快照。'}


def _reference_amount_binding(catalog,scope,datasets,definition,*,detail_proof=None,period=None):
    pop=scope['population'];main=scope['datasets'][pop['dataset']];main_names=_physical_field_names(catalog,main)
    group_title,numerator,denominator,_,_=definition.groups()
    groups=[k for k in pop['keys'] if normalized(group_title) in main_names[k]]
    if len(groups)!=1 or normalized(group_title) not in denominator:return None
    subject=_source_term(numerator).removesuffix('金额')
    if len(subject)<2:return None
    matched=[]
    for name,data in datasets.items():
        if name==pop['dataset'] or subject not in _dataset_source_context(catalog,data):continue
        grain=data.get('grain',{});keynames=grain.get('keys',[])
        # The requested group need not be a reference-row unique key. A
        # complete current snapshot may have multiple distinct account keys
        # for one group; the literal amount is their monetary aggregate.
        if grain.get('kind')!='unique' and not (detail_proof is not None and grain.get('kind')=='detail'):continue
        if any(data['fields'][k]['kind'] in ('month','date') for k in keynames):continue
        names_=_physical_field_names(catalog,data)
        fields=[f for f,v in data['fields'].items() if v['kind'] in ('text','id') and
                (normalized(group_title) in names_[f] or re.sub(r'\d+$','',normalized(group_title)) in names_[f])]
        vals=[f for f,v in data['fields'].items() if v['kind']=='money']
        if len(vals)>1:vals=[f for f in vals if any(_source_term(numerator) in _source_term(x) for x in names_[f])]
        if len(fields)!=1 or len(vals)!=1:continue
        actual=None
        if grain.get('kind')=='detail':
            actual=_distinct_detail_snapshot_proof(catalog,name,data,fields[0],vals[0],subject,period)
            if actual is None:continue
        matched.append(((name,fields[0],vals[0]),actual))
    if len(matched)!=1:return None
    match,actual=matched[0]
    if actual is not None:detail_proof.update(actual)
    return groups[0],subject,*match


def apply_actual_source_rule_links(catalog,scope,target_datasets,obligations):
    """Record executable physical-source evidence in whichever node bound it.

    The same source rule must not become 'missing' merely because the
    reference dataset was already bound during population compilation.
    """
    from bonus_agent.adaptive_binding_evidence import bind_source_evidence
    # Prove complete source-origin, key and null obligations from the real
    # physical producer, before treating a citation as coverage.  A passed
    # producer is not silently edited by a consumer.
    typed=bind_source_evidence(catalog,scope,target_datasets,obligations,complete=target_datasets is not scope['datasets'])
    all_data={**scope['datasets'],**target_datasets};main_id=scope['population']['dataset']
    main=scope['datasets'][main_id];names_=_physical_field_names(catalog,main);changes=[]
    changes.extend({'rule':rid,'physical_binding_evidence':proof} for rid,proof in typed.items())
    def cite(obj,rid):
        old=obj.get('rules',[])
        if rid not in old:obj['rules']=[*old,rid];return True
        return False
    # A DOCX/PDF table can appear both as an exact markdown row and as a
    # native table row. Share an existing executable physical-schema receipt
    # only for the identical actual source file, row and bound sheet. Never
    # link distinct conditions merely because their numbers/labels coincide.
    schema_aliases=defaultdict(set)
    for rid,r in obligations.items():
        if r['phase'] not in ('scope_mapping','reference_mapping') or r.get('operation') not in ('binding','validation'):continue
        q=normalized(r['quote']).strip('|');cells=q.split('|');file=r.get('source',{}).get('file')
        if file and len(cells)>=2 and cells[0] and re.search(r'唯一|主键|外键|关联|匹配',q):
            schema_aliases[(file,q)].add(rid)
    def linked_components(obj):
        if isinstance(obj,dict):
            if isinstance(obj.get('rules'),list):yield obj
            for key,value in obj.items():
                if key!='rules':yield from linked_components(value)
        elif isinstance(obj,list):
            for value in obj:yield from linked_components(value)
    for name,data in target_datasets.items():
        if not isinstance(data,dict):continue
        sheets={normalized(catalog.sheets[src['sheet']].name) for src in data.get('sources',[]) if isinstance(src,dict) and src.get('sheet') in catalog.sheets}
        for (file,q),ids in schema_aliases.items():
            if len(ids)<2 or q.split('|',1)[0] not in sheets:continue
            added=set()
            for item in linked_components(data):
                if not any(isinstance(x,str) and x in ids for x in item['rules']):continue
                for rid in sorted(ids):
                    if cite(item,rid):added.add(rid)
            if added:changes.append({'dataset':name,'equivalent_physical_schema_rules':sorted(ids),'added':sorted(added),'actual_sheet':q.split('|',1)[0],'source_file':file})
    # An explicit no-deletion/no-fabrication rule is proven by importing
    # the entire real data range, without prefiltering or deduplicating rows.
    # The ordinary compiler subsequently reads those cells and validates
    # their actual physical identities and all relationships. No constant
    # `true` check, invented row, or change to the source workbook is used.
    def complete_raw_binding(data):
        if not isinstance(data,dict) or not isinstance(data.get('grain'),dict) or data['grain'].get('duplicates')=='identical' or not data.get('sources'):return False
        for src in data['sources']:
            if not isinstance(src,dict) or src.get('sheet') not in catalog.sheets:return False
            sheet=catalog.sheets[src['sheet']];h=src.get('header_row')
            if type(h) is not int or not 1<=h<=len(sheet.rows):return False
            if (src.get('start_row',h+1)!=h+1 or src.get('end_row',len(sheet.rows))!=len(sheet.rows)
                    or src.get('skip') or src.get('excluded_ranges')):return False
        return True
    if all_data and all(complete_raw_binding(d) for d in all_data.values()):
        for rid,r in obligations.items():
            if r['phase'] not in ('scope_mapping','reference_mapping'):continue
            q=normalized(r['quote'])
            if not re.search(r'原始(?:数据|记录|明细)[^。；;]{0,20}(?:不得|不应|不能|不可)[^。；;]{0,8}(?:删除|删减)[^。；;]{0,16}(?:补造|伪造|捏造)',q):continue
            for name,data in target_datasets.items():
                if cite(data,rid):changes.append({'dataset':name,'rule':rid,'actual_full_raw_ranges':[[src['sheet'],src['header_row']+1,len(catalog.sheet(src).rows)] for src in data['sources']]})
    for rid,r in obligations.items():
        if r['phase'] not in ('scope_mapping','reference_mapping'):continue
        if r.get('source_effect')=='primary_grouping' and main_id in target_datasets:
            from bonus_agent.adaptive_source_semantics import grouping_fields
            declared=grouping_fields(r['quote']);actual_keys=list(scope['population']['keys'])
            matches={}
            for label in declared:
                fields=[f for f,headings in names_.items() if label in headings]
                if not fields and label in ('月份','年月','月度'):
                    fields=[f for f,headings in names_.items() if main['fields'][f]['kind']=='month'
                            and headings&{'日期','年月','月份','月度'}]
                matches[label]=fields
            if not declared or any(len(v)!=1 for v in matches.values()) or {v[0] for v in matches.values()}!=set(actual_keys):
                raise ProgramError('原文明示的分组字段与当前实际主键绑定不一致；尚未证明同一项目的行会正确合并',owner='scope_mapping',kind='binding',rules=[rid],dataset=main_id,
                    details={'failure_code':'primary_grouping_fields','actual_source':r['quote'],'declared_fields':declared,'physical_matches':matches,'actual_primary_keys':actual_keys})
            if cite(scope['population'],rid):changes.append({'rule':rid,'actual_primary_grouping':{k:v[0] for k,v in matches.items()},'actual_keys':actual_keys})
        authority=explicit_primary_reference_authority(r['quote'])
        if authority and main_id in target_datasets:
            actual_context=_dataset_source_context(catalog,main)
            actual_headers=' '.join(h for headings in names_.values() for h in headings)
            source_matches=(bool(re.search(r'主表|主数据|主业务|业务明细',authority)) or
                (bool(re.search(r'销售|订单',authority)) and bool(re.search(r'销售|订单|交易',actual_context+' '+actual_headers))))
            if source_matches and main.get('purpose')!='lookup':
                if cite(main,rid):changes.append({'rule':rid,'dataset':main_id,'actual_population_authority':authority,
                    'actual_keys':list(scope['population']['keys']),'source_context':actual_context})
        # Literal primary-source attribute, with a physical column heading.
        hit=re.search(r'按(?:当月|本月|本期|所属月份|项目月)?(?:销售单|订单|交易明细|主表|原始明细)(?:的)?[「“"]([^」”"]+)[」”"]列取',r['quote'])
        if hit and main_id in target_datasets:
            fields=[f for f,labels in names_.items() if normalized(hit[1]) in labels]
            if len(fields)==1:
                f=fields[0]
                if cite(main['fields'][f],rid):changes.append({'rule':rid,'dataset':main_id,'field':f,'physical_header':hit[1]})
        # An explicit list matching rule is satisfied by the actual
        # complete unique object key, independently of which binding node
        # imported that reference. It is not a population exclusion.
        q=normalized(r['quote'])
        if re.search(r'(?:匹配|关联)(?:欠款|未回款|未付款)(?:清单|名单)',q):
            # The physical heading may be 日期 while the reviewed field
            # type and actual object key are YYYYMM. In that case the source
            # says 月份/年月, not another date field. A unique typed month is
            # required before using this lexical equivalence.
            object_keys=scope['population']['keys'];month_keys=[k for k in object_keys if main['fields'][k]['kind']=='month']
            key_text=q.rstrip('。').rsplit('。',1)[-1]
            explicit=all(any(h in key_text for h in names_[k]) or
                (month_keys==[k] and re.search(r'月份|年月|月度',key_text)) for k in object_keys)
            if explicit:
                candidates=[(name,match) for name,d in all_data.items() if name!=main_id
                    and re.search(r'欠|未回|未付',_dataset_source_context(catalog,d))
                    and re.search(r'清单|名单',_dataset_source_context(catalog,d))
                    and (match:=_complete_object_match(catalog,scope,d))]
                if len(candidates)==1 and candidates[0][0] in target_datasets:
                    name,match=candidates[0];data=target_datasets[name]
                    if cite(data,rid):changes.append({'rule':rid,'dataset':name,'actual_complete_match':match})
                    cite(data['grain'],rid)
                    for field in match:cite(data['fields'][field],rid)
    closure=primary_population_invariants(obligations)
    for rid,rule in obligations.items():
        if rule['phase']!='coefficient_policy' or not (definition:=_reference_amount_definition(rule['quote'])):continue
        if not (bound:=_reference_amount_binding(catalog,scope,all_data,definition)):continue
        group,subject,name,field,value=bound
        if name not in target_datasets:continue
        data=target_datasets[name];headers=_physical_field_names(catalog,data)[field]
        source_group=re.sub(r'\d+$','',normalized(definition[1]))
        rules=[r for r,q in obligations.items() if q['phase'] in ('scope_mapping','reference_mapping') and
               subject in _source_term(q['quote']) and re.search(r'匹配|关联|对应',q['quote']) and
               re.search(r'销售单|订单|主集合|主对象|原始数据|明细',q['quote']) and
               any(h in normalized(q['quote']) for h in headers) and source_group in normalized(q['quote'])]
        if not rules:continue
        if not closure:continue  # Do not invent optional reverse FK authority.
        data['purpose']='lookup'
        rels=data.setdefault('relationships',[])
        same=[rel for rel in rels if rel.get('target')==main_id and rel.get('fields')==[field]]
        if len(same)>1:raise ProgramError('同一实际参考分组字段已有多个互相冲突的来源关联',owner='reference_mapping',kind='binding',dataset=name,rules=rules)
        if same:
            relation=same[0]
            existing_quotes=[obligations[r]['quote'] for r in relation.get('rules',[]) if r in obligations]
            if any(re.search(r'(?:每条|每行|每个|所有|全部).{0,40}(?:必须|均须|都须|不得缺少).{0,35}(?:匹配|关联|对应)',q) for q in existing_quotes):
                continue
            if relation['target_fields']!=[group]:
                relation['target_fields']=[group]
                changes.append({'dataset':name,'field':field,'actual_target':group,'rules':rules})
            relation['cardinality']='optional_many'
        else:
            relation={'fields':[field],'target':main_id,'target_fields':[group],'cardinality':'optional_many','rules':[]}
            rels.append(relation);changes.append({'dataset':name,'field':field,'actual_target':group,'rules':rules})
        for source_rule in [*rules,rid]:
            if cite(relation,source_rule):changes.append({'dataset':name,'rule':source_rule,'actual_field':field,'actual_target':group})
            cite(data['fields'][field],source_rule)
    # Explicit reference-only graph: no physical reference-to-reference join.
    for rid,r in obligations.items():
        if r['phase'] not in ('scope_mapping','reference_mapping') or not (re.search(r'参考(?:数据|表|材料).{0,100}只跟(?:销售单|订单|主集合|原始数据)',r['quote']) and
               re.search(r'参考表之间不(?:互相)?(?:匹配|关联)',r['quote'])):continue
        for name,data in target_datasets.items():
            if name==main_id:continue
            if data.get('purpose')!='lookup' and not any(rel.get('target')==main_id for rel in data.get('relationships',[])):continue
            bad=[rel for rel in data.get('relationships',[]) if rel.get('target')!=main_id]
            if bad:raise ProgramError('原文明确参考表只与主业务数据匹配；实际关系存在参考表之间关联',owner='reference_mapping',kind='coverage',dataset=name,rules=[rid],details={'relationships':bad})
            if cite(data,rid):changes.append({'dataset':name,'rule':rid,'actual_reference_graph':'only primary targets'})
    return changes


def bind_actual_parameter_provenance(catalog,fragment,requirements):
    """Link actual policy-source requirements only to used source parameters.

    The ensuing normal program compile reads every referenced source cell
    and validates its type. A check on an unrelated status or a constant
    assertion can never discharge this source obligation.
    """
    used_params=set();used_schedules=set()
    def visit(expr):
        if isinstance(expr,dict):
            if set(expr)=={'param'} and isinstance(expr['param'],str):used_params.add(expr['param'])
            if set(expr)=={'tier'} and isinstance(expr['tier'],dict):
                t=expr['tier']
                if isinstance(t.get('schedule'),str):used_schedules.add(t['schedule'])
                for case in t.get('cases',[]):
                    if isinstance(case,dict) and isinstance(case.get('schedule'),str):used_schedules.add(case['schedule'])
            for value in expr.values():visit(value)
        elif isinstance(expr,list):
            for value in expr:visit(value)
    visit(fragment.get('metrics',{}));visit(fragment.get('checks',[]))
    def locations(spec):
        if isinstance(spec,dict):
            if isinstance(spec.get('table'),str) and spec['table'] in catalog.tables:
                table=catalog.tables[spec['table']];yield (table.file,table.page)
            if isinstance(spec.get('sheet'),str) and spec['sheet'] in catalog.sheets:
                yield (catalog.sheets[spec['sheet']].file,None)
            if isinstance(spec.get('block'),str) and spec['block'] in catalog.blocks:
                block=catalog.blocks[spec['block']];hit=re.search(r'第(\d+)页',str(block.get('where','')));yield (block['file'],int(hit[1]) if hit else None)
            for value in spec.values():yield from locations(value)
        elif isinstance(spec,list):
            for value in spec:yield from locations(value)
    proof={}
    for rid,rule in requirements.items():
        source=rule['source'];quote=rule['quote'];page=re.search(r'第(\d+)页',str(source.get('where',''))) if '本页' in quote else None
        def matches(file,p):
            if file==source['file']:return not page or p==int(page[1])
            if page:return False
            suffix=str(file).lower().rsplit('.',1)[-1]
            return bool((suffix in ('ppt','pptx') and re.search(r'PPT',quote,re.I)) or (suffix=='pdf' and re.search(r'PDF',quote,re.I)) or (suffix in ('doc','docx') and re.search(r'WORD',quote,re.I)))
        receipt=[]
        for section,used in (('parameters',used_params),('schedules',used_schedules)):
            for name,spec in fragment.get(section,{}).items():
                if name not in used:continue
                actual=sorted({(f,p) for f,p in locations(spec) if matches(f,p)},key=str)
                if not actual:continue
                spec['rules']=list(dict.fromkeys([*spec.get('rules',[]),rid]));receipt.append({'section':section,'id':name,'actual_sources':actual})
        if not receipt:
            raise ProgramError('原文要求制度参数取自真实原件、不得从业务数据猜测；当前没有与该来源匹配并在实际公式中使用的参数/阶梯。不能用其他字段的校验代替。',owner=rule['phase'],kind='coverage',rules=[rid],location=source['file'],details={'actual_rule':quote,'used_parameters':sorted(used_params),'used_schedules':sorted(used_schedules)})
        proof[rid]=receipt
    return proof


def _reference_amount_schedule(subject,schedules,tables):
    # A policy table may use the shorter original noun. Only a unique,
    # longest physical amount-name suffix with the same unit is accepted.
    for i in range(len(subject)-1):
        fragment=subject[i:]
        found=[sid for sid,s in schedules.items() if s.get('method')=='whole' and
               (table:=tables.get(s.get('layout',{}).get('table'))) and table['percent_axis'] and
               fragment+'金额' in _source_term(table['title'])]
        if found:return found[0] if len(found)==1 else None
    return None


def reference_amount_factor_requirements(catalog,obligations,schedules,scope,datasets,history):
    """An actual complete amount/average rule must produce a RATE consumer,
    not merely the ratio or a parameter table that is never used."""
    tables=native_interval_layouts(catalog);result={}
    for rid,r in obligations.items():
        if r.get('phase')!='coefficient_policy' or r.get('formula') or not (definition:=_reference_amount_definition(r['quote'])):continue
        group,numerator,denominator,_,fallback=definition.groups();subject=_source_term(numerator).removesuffix('金额')
        if not (sid:=_reference_amount_schedule(subject,schedules,tables)):continue
        table=tables[schedules[sid]['layout']['table']];pop=scope['population']
        main_names=_physical_field_names(catalog,scope['datasets'][pop['dataset']]);group_label=normalized(group)
        group_keys=[k for k in pop['keys'] if group_label in main_names[k]]
        if len(group_keys)!=1:continue
        main_key=group_keys[0];sources={}
        for name,data in datasets.items():
            if name==pop['dataset']:continue
            headers=_physical_field_names(catalog,data)
            if not (any(subject in _source_term(catalog.sheet(src).file+' '+catalog.sheet(src).name) for src in data['sources']) or
                    any(_source_term(numerator) in _source_term(h) for field,hs in headers.items() if data['fields'][field]['kind']=='money' for h in hs)):continue
            group_fields=[f for f,v in data['fields'].items() if v['kind'] in ('text','id') and
                (group_label in headers[f] or re.sub(r'\d+$','',group_label) in headers[f])]
            amount_fields=[f for f,v in data['fields'].items() if v['kind']=='money']
            if len(amount_fields)>1:amount_fields=[f for f in amount_fields if any(_source_term(numerator) in _source_term(x) for x in headers[f])]
            if group_fields and amount_fields:sources[name]={'group_fields':group_fields,'amount_fields':amount_fields}
        if not sources:continue
        denom=[mid for mid,v in history.items() if mid.startswith('source_period_average:') and
               any(q.get('query',{}).get('match')=={main_key:{'key':main_key}} for q in v['expr'].get('args',[]) if isinstance(q,dict))]
        result[rid]={'rule':rid,'quote':r['quote'],'group':group,'numerator':numerator,'denominator':denominator,'fallback':fallback,
             'schedule':sid,'table':table,'actual_schedule':schedules[sid],'subject':subject,'main_key':main_key,
             'reference_sources':sources,'actual_history_metrics':denom}
    return result


def reference_amount_factor_outputs(requirement,metrics):
    """Prove a real numeric tier-rate output and the written missing branch.

    Only actual aliases, a rate lookup on the required physical schedule,
    and a real missing-value guard are accepted. A ratio numerator itself,
    an unconsumed table, or a similarly named multiplier is not the output.
    """
    rid=requirement['rule'];sid=requirement['schedule']
    from bonus_core.dsl.models import to_decimal
    try:fallback=to_decimal(requirement['fallback'])
    except (TypeError,ValueError,ArithmeticError):return {}
    def numeric(e):
        if isinstance(e,dict) and set(e)=={'num'}:e=e['num']
        if isinstance(e,bool) or isinstance(e,dict):return None
        try:return to_decimal(e)
        except (TypeError,ValueError,ArithmeticError):return None
    def resolve(e,seen=frozenset()):
        if isinstance(e,dict) and set(e)=={'ref'} and isinstance(mid:=e['ref'],str) and mid in metrics and mid not in seen:
            return resolve(metrics[mid]['expr'],seen|{mid})
        return e
    def rate(e):
        x=resolve(e)
        if isinstance(x,dict) and set(x)=={'tier'} and isinstance(x['tier'],dict) and x['tier'].get('schedule')==sid and x['tier'].get('output')=='rate':return x['tier']
        return None
    def missing_guard(x):
        x=resolve(x)
        if isinstance(x,dict) and x.get('op')=='is_missing' and len(x.get('args',[]))==1:return x['args'][0]
        return None
    def actual_rule_and_queries(mid,seen):
        if mid not in metrics or mid in seen:return set(),set()
        m=metrics[mid];rules=set(m.get('rules',[]));queries=set()
        def visit(e):
            if isinstance(e,dict):
                if isinstance(q:=e.get('query'),dict) and isinstance(q.get('dataset'),str):queries.add(q['dataset'])
                if set(e)=={'ref'} and isinstance(e['ref'],str):
                    rr,qq=actual_rule_and_queries(e['ref'],seen|{mid});rules.update(rr);queries.update(qq)
                else:
                    for v in e.values():visit(v)
            elif isinstance(e,list):
                for v in e:visit(v)
        visit(m['expr']);return rules,queries
    result={}
    for mid,m in metrics.items():
        if m.get('owner')!='coefficient_policy' or m.get('type')!='number':continue
        e=resolve(m.get('expr'));guard=None;lookup=None
        if isinstance(e,dict) and e.get('op')=='if' and len(e.get('args',[]))==3:
            pred,a,b=e['args']
            if numeric(a)==fallback and (lookup:=rate(b)):guard=missing_guard(pred)
            elif numeric(b)==fallback and (lookup:=rate(a)) and isinstance(pred,dict) and pred.get('op')=='not' and len(pred.get('args',[]))==1:guard=missing_guard(pred['args'][0])
        if guard is None:continue
        # Require the missing branch and the rate's input to be the SAME
        # real numerator/ratio, not an unrelated query with a shared citation.
        ratio=resolve(lookup.get('value'));ratio_guard=None
        if isinstance(ratio,dict) and ratio.get('op')=='if' and len(ratio.get('args',[]))==3 and ratio['args'][1] is None:
            ratio_guard=missing_guard(ratio['args'][0]);ratio=resolve(ratio['args'][2])
            if ratio_guard is None:continue
        if not isinstance(ratio,dict) or ratio.get('op')!='div' or len(ratio.get('args',[]))!=2:continue
        numerator,denominator=ratio['args'];amount=resolve(numerator)
        if resolve(guard) not in (amount,resolve(lookup.get('value'))):continue
        if ratio_guard is not None and resolve(ratio_guard)!=amount:continue
        if not isinstance(amount,dict) or not isinstance(q:=amount.get('query'),dict):continue
        if not isinstance(q.get('dataset'),str) or not isinstance(q.get('match'),dict):continue
        actual_source=requirement['reference_sources'].get(q['dataset'])
        if not actual_source or q.get('aggregate') not in ('sum','unique') or q.get('empty')!='null':continue
        if not any(q.get('match',{}).get(f)=={'key':requirement['main_key']} for f in actual_source['group_fields']):continue
        if not any(q.get('value')=={'field':f} for f in actual_source['amount_fields']):continue
        histories=requirement['actual_history_metrics']
        if len(histories)==1 and resolve(denominator)!=resolve({'ref':histories[0]}):continue
        rr,qq=actual_rule_and_queries(mid,set())
        if rid not in rr or not (qq-{'$project','$population'}):continue
        result[mid]={'actual_rule':rid,'actual_schedule':sid,'actual_expression':e,'actual_missing_source':guard,'actual_query_datasets':sorted(qq)}
    return result


def source_reference_adjustments(catalog,scope,datasets,units,obligations,history,schedules,*,period=None,registered_list_membership=False,distinct_detail_snapshots=False,reconcile_status=False):
    """Compile only complete literal source-ratio and list-membership rules.

    The current snapshot's additive monetary rows, original group column,
    independently compiled historical denominator and actual coefficient
    table prove the ratio. No missing amount is converted into zero.
    """
    pop=scope['population'];main=scope['datasets'][pop['dataset']];main_names=_physical_field_names(catalog,main)
    result={};covered=set();proof={};tables=native_interval_layouts(catalog)
    axis_titles=native_reference_axis_titles(catalog,units,obligations,tables=tables)
    def metric(label,expr,kind,rs):return {'label':label,'expr':expr,'type':kind,'rules':list(dict.fromkeys(rs)),'owner':'coefficient_policy'}
    def ref(mid):return {'ref':mid}
    def op(name,*args):return {'op':name,'args':list(args)}
    defs={}
    for rid,r in obligations.items():
        if r['phase']!='coefficient_policy' or r.get('formula'):continue
        if m:=_reference_amount_definition(r['quote']):defs[rid]=m
    for rid,m in defs.items():
        group_title,numerator,denominator,_,fallback=m.groups()
        detail={} if distinct_detail_snapshots else None
        if not (bound:=_reference_amount_binding(catalog,scope,datasets,m,detail_proof=detail,period=period)):continue
        group,subject,name,field,value=bound
        denom=[mid for mid,v in history.items() if mid.startswith('source_period_average:') and
               any(q.get('query',{}).get('match')=={group:{'key':group}} for q in v['expr'].get('args',[]) if isinstance(q,dict))]
        if len(denom)!=1:continue
        if not (sid:=_reference_amount_schedule(subject,schedules,tables)):continue
        suffix=f'{pop["dataset"]}:{name}:{group}'
        amount,ratio,factor=[f'source_reference_{kind}:{suffix}' for kind in ('amount','ratio','factor')]
        result[amount]=metric(numerator+'（实际当前参考金额合计，缺失为空）',{'query':{'dataset':name,'aggregate':'sum','match':{field:{'key':group}},
            'value':{'field':value},'empty':'null','nulls':'ignore'}},'number',[rid])
        result[ratio]=metric(units[rules_unit]['text'].split('|',1)[0].strip() if (rules_unit:=obligations[rid]['unit']) in units else numerator+'比例',
            op('if',op('is_missing',ref(amount)),None,op('div',ref(amount),ref(denom[0]))),'number',[rid,*history[denom[0]]['rules']])
        result[factor]=metric(numerator.removesuffix('金额')+'系数',op('if',op('is_missing',ref(amount)),{'num':fallback},
            {'tier':{'schedule':sid,'value':ref(ratio),'output':'rate'}}),'number',[rid,*schedules[sid].get('rules',[])])
        covered.add(rid);proof[rid]={'subject':subject,'metrics':[amount,ratio,factor],'source':name,'group':group,'denominator':denom[0],'schedule':sid,'fallback':fallback}
        if detail:proof[rid]['distinct_detail_snapshot']=detail
        linked={title:record for title,record in axis_titles.items() if record['definition']==rid and
                record['table']==schedules[sid].get('layout',{}).get('table') and obligations[title]['phase']=='coefficient_policy'}
        if linked:
            for mid in (ratio,factor):result[mid]['rules']=list(dict.fromkeys([*result[mid]['rules'],*linked]))
            covered.update(linked);proof[rid]['axis_titles']=linked
    # The applicability statement may have been extracted as a separate
    # clause, rather than sharing an ID with the historical average. Link it
    # to its actual undated reference queries, NOT to the primary population.
    known={_source_term(d[2]).removesuffix('金额') for d in defs.values()}
    for rid,r in obligations.items():
        if r['phase']!='coefficient_policy' or r.get('formula'):continue
        subjects=_reference_snapshot_subjects(r['quote'],known,period=period,require_period=True)
        if not subjects:continue
        actual=[p for p in proof.values() if p['subject'] in subjects]
        if len(actual)!=len(subjects) or {p['subject'] for p in actual}!=subjects:continue
        if any(any(f['kind'] in ('month','date') for f in datasets[p['source']]['fields'].values()) for p in actual):continue
        for p in actual:
            for mid in p['metrics']:
                if rid not in result[mid]['rules']:result[mid]['rules'].append(rid)
        covered.add(rid)
    # A current snapshot used across all object months is implemented by the
    # non-periodic reference query plus the already proven per-period average.
    if proof and set(proof)==set(defs):
        hist_rules={r for m in history.values() for r in m['rules']}
        for rid,r in obligations.items():
            q=_source_term(r['quote'])
            if rid in hist_rules and re.search(r'快照.{0,35}(?:用于|适用于).{0,35}(?:全部|所有)项目',q) and all(p['subject'] in q for p in proof.values()):
                for item in result.values():
                    if rid not in item['rules']:item['rules'].append(rid)
                covered.add(rid)
    flags=[rid for rid,r in obligations.items() if r['phase']=='coefficient_policy' and
           re.search(r'(?:欠款|未回款|未付款).{0,30}(?:匹配|对应).{0,35}(?:标记[^。；]{0,10}(?:不发|冻结)|标识[^。；]{0,10}(?:不发|冻结))',r['quote'])]
    membership=[rid for rid,r in obligations.items()
                if explicit_closed_debt_membership(r['quote'],units.get(r.get('unit'),{}).get('text',''))]
    possible_exception=any(rid not in membership and re.search(r'欠款|未回款|未付款|尾款|清单',r['quote']) and
                           re.search(r'不冻结|不暂扣|照常发|仍发放|豁免',r['quote']) and
                           not re.search(r'未列.{0,12}不冻结|不在.{0,12}清单',r['quote']) for rid,r in obligations.items())
    if membership and not possible_exception:
        candidates=[(name,match) for name,d in datasets.items() if name!=pop['dataset'] and
                    re.search(r'欠|未回|未付',_dataset_source_context(catalog,d)) and re.search(r'清单|名单',_dataset_source_context(catalog,d))
                    and (match:=_complete_object_match(catalog,scope,d))]
        if len(candidates)==1:
            name,match=candidates[0];mid=f'source_freeze_list:{pop["dataset"]}:{name}'
            result[mid]=metric('欠款清单实际完整项目键冻结标记',
                op('gt',{'query':{'dataset':name,'aggregate':'count','match':match,'empty':'zero','nulls':'ignore'}},0),'bool',[*flags,*membership])
            covered.update(rid for rid in [*flags,*membership] if obligations[rid]['phase']=='coefficient_policy')
            proof['membership']={'metric':mid,'dataset':name,'match':match,'rules':[*flags,*membership]}
    # Some current, verified batch decisions expressly say to freeze the
    # debt list and include its actual status labels without separately
    # spelling out "未列不冻结". Recheck the registered original, complete
    # key and all present rows. An absent row is not an unknown status.
    if registered_list_membership and period and not possible_exception and 'membership' not in proof and getattr(catalog,'registered_confirmation_proofs',None):
        from bonus_agent.adaptive_debt_list import registered_list_membership_contract
        probe=_compile_prefix(catalog,datasets,pop,_empty_fragment(),period,calculate=False,allow_unbound=True)
        if actual:=registered_list_membership_contract(catalog,scope,datasets,obligations,probe):
            name=actual['dataset'];match=actual['complete_physical_match'];rs=[*flags,*actual['authority_rules']]
            mid=f'source_freeze_list:{pop["dataset"]}:{name}'
            result[mid]=metric('欠款清单实际完整项目键冻结标记',
                op('gt',{'query':{'dataset':name,'aggregate':'count','match':match,'empty':'zero','nulls':'ignore'}},0),'bool',rs)
            covered.update(rid for rid in rs if obligations[rid]['phase']=='coefficient_policy')
            proof['membership']={'metric':mid,'dataset':name,'match':match,'rules':rs,'registered_list_membership':actual}
    # A printed list by itself cannot prove the status of an absent object.
    if (reconcile_status and period and not membership and not possible_exception and 'membership' not in proof
            and any(r.get('paired_formula') and r.get('phase')=='hold_policy' for r in obligations.values())):
        from bonus_agent.reconciled_status import reconciled_condition
        probe=_compile_prefix(catalog,datasets,pop,_empty_fragment(),period,calculate=False,allow_unbound=True)
        if confirmed:=reconciled_condition(catalog,scope,datasets,obligations,probe):
            mid,flag,witness=confirmed
            result[mid]=flag
            proof['reconciled_order_status']=witness
    # Exact unique project ratio lookup is an upstream value, not yet the
    # complete categorized coefficient. Leave its rule live for factor selection.
    for rid,r in obligations.items():
        if r['phase']!='coefficient_policy' or r.get('formula'):continue
        hit=None
        for text in _explicit_rule_texts(r['quote']):
            hit=re.fullmatch(r'按(?:项目|订单|合同)(?:准确|精确|唯一)?匹配([^,，]+率)[,，]查不到([^,，]+率)时[,，]匹配系数指定(?:为)?([+-]?\d+(?:\.\d+)?)[。.]?',normalized(text))
            if hit:break
        if not hit or _source_term(hit[1])!=_source_term(hit[2]):continue
        label=_source_term(hit[1]);choices=[]
        for name,d in datasets.items():
            if name==pop['dataset'] or label not in _dataset_source_context(catalog,d) or not (match:=_complete_object_match(catalog,scope,d)):continue
            fs=[f for f,s in d['fields'].items() if s['kind']=='ratio' and any(label in _source_term(h) for h in _physical_field_names(catalog,d)[f])]
            if len(fs)==1:choices.append((name,fs[0],match))
        if len(choices)!=1:continue
        name,value,match=choices[0];mid=f'source_project_ratio:{pop["dataset"]}:{name}:{value}'
        result[mid]=metric(hit[1]+'（实际完整唯一项目匹配，缺失或空单元格保留为空）',
            {'query':{'dataset':name,'aggregate':'unique','match':match,'value':{'field':value},'empty':'null','nulls':'ignore','duplicates':'error'}},'number',[rid])
        proof['project_ratio:'+rid]={'metric':mid,'dataset':name,'match':match,'fallback':hit[3],'subject':hit[1]}
    return result,covered,proof


def reference_ratio_families(catalog,phase_rules,adjustment_proof,schedules,*,datasets=None):
    """A known actual ratio plus its own categorized rate tables."""
    tables=native_interval_layouts(catalog);result=[]
    for name,p in adjustment_proof.items():
        if not name.startswith('project_ratio:'):continue
        rid=name[len('project_ratio:'):]
        if rid not in phase_rules:continue
        label=_source_term(p['subject'])
        selected=[]
        for sid,s in schedules.items():
            table=tables.get(s.get('layout',{}).get('table'))
            if s.get('method')!='whole' or not table or not table['percent_axis']:continue
            form=next((f for f in table['forms'] if f['layout']==s['layout']),None)
            if form and label in _source_term(table['title']+' '+str(form['axis'])):selected.append(sid)
        if not selected:continue
        # A measured ratio and the coefficient selected from its actual
        # table are commonly referred to by different suffixes (质量率 /
        # 质量系数). Keep an explicit table-applicability note with the
        # same factor; do not ask for a second duplicate calculation.
        topic=re.sub(r'(?:率|比例)$','',label)
        factor_names={label+'系数',topic+'系数'}-{ '系数' }
        def same_factor(v):
            if v.get('formula'):return False
            if answer:=v.get('actual_answer_consumer'):
                # These clauses may be the row identity, source-value
                # provenance or missing-value part of the SAME answer. Do
                # not leave its identity sentence in a separate formula
                # group or calculate the coefficient twice. The proof must
                # point to the actual same source and selected native tables.
                actual_tables={schedules[sid]['layout']['table'] for sid in selected}
                source=(datasets or {}).get(p['dataset'],{})
                physical_sheet=answer.get('physical_header',{}).get('sheet')
                if (_source_term(answer.get('physical_field',''))==label
                        and actual_tables=={t['table'] for t in answer.get('actual_native_intervals',[])}
                        and any(s.get('sheet')==physical_sheet for s in source.get('sources',[]))):
                    return True
            q=_source_term(v['quote'])
            return bool(label in q and re.search(r'查不到|空值|为空|最低档|系数|係数|係數|适用',v['quote'])
                or any(x in q for x in factor_names) and re.search(r'采用|使用|用|适用|对应|按',q) and '表' in q)
        actual=[r for r,v in phase_rules.items() if r==rid or same_factor(v)]
        result.append({'kind':'reference_factor','subject':p['subject']+'系数','value_metric':p['metric'],
                       'fallback':p['fallback'],'rules':actual,'schedule_ids':sorted(selected)})
    return [f for f in result if not any(f is not g and set(f['rules'])&set(g['rules']) for g in result)]


def _project_source_expr(expr,scope,attributes,*,row=False):
    """A project field isn't a row field unless the grain/key proves its value."""
    if not isinstance(expr,dict):return expr
    pop=scope['population'];by_field={m['expr']['query']['value']['field']:key for key,m in attributes.items()}
    if set(expr)=={'ref'} and not row and isinstance(expr['ref'],str):
        prefix=f'source:{pop["dataset"]}:'
        if expr['ref'].startswith(prefix) and expr['ref'][len(prefix):] in pop['keys']:
            return {'key':expr['ref'][len(prefix):]}
    if set(expr)=={'field'} and not row:
        f=expr['field']
        if f in pop['keys']:return {'key':f}
        if f in by_field:return {'ref':by_field[f]}
    if set(expr)=={'key'} and expr['key'] not in pop['keys']:
        ident=f'source:{pop["dataset"]}:{expr["key"]}'
        if ident in attributes:return {'ref':ident}
    if set(expr)=={'op','args'} and isinstance(expr['args'],list):return {'op':expr['op'],'args':[_project_source_expr(x,scope,attributes,row=row) for x in expr['args']]}
    if set(expr)=={'tier'} and isinstance(expr['tier'],dict) and 'value' in expr['tier']:
        t={**expr['tier'],'value':_project_source_expr(expr['tier']['value'],scope,attributes,row=row)}
        if isinstance(t.get('selectors'),list):t['selectors']=[_project_source_expr(s,scope,attributes,row=row) for s in t['selectors']]
        return {'tier':t}
    if set(expr)=={'query'} and isinstance(expr['query'],dict):
        q=expr['query'];f=q.get('value',{}).get('field') if isinstance(q.get('value'),dict) and set(q['value'])=={'field'} else None
        same_object=(q.get('dataset')=='$project' and q.get('match')=={} or
                     q.get('dataset')==pop['dataset'] and q.get('match')=={k:{'key':k} for k in pop['keys']})
        if not row and f in by_field and same_object and 'where' not in q and q.get('aggregate') in ('unique','min','max'):
            # A max/min of a proven singleton non-null row is the same raw
            # field. Preserve null semantics on nullable attributes.
            target=attributes[by_field[f]]['expr']['query'];nullable=scope['datasets'][pop['dataset']]['fields'][f]['nullable']
            if not nullable and q.get('empty')=='error' and q.get('nulls')=='error' or q==target:return {'ref':by_field[f]}
        q=dict(q)
        if isinstance(q.get('match'),dict):q['match']={k:_project_source_expr(x,scope,attributes,row=row) for k,x in q['match'].items()}
        for k in ('where','value'):
            if k in q:q[k]=_project_source_expr(q[k],scope,attributes,row=True)
        return {'query':q}
    return expr


def _replace_formula_atom(expr,atom,ref):
    """Replace a real project-level operand, never a row-dependent query subtree."""
    if expr==atom:return ref,1
    if isinstance(expr,dict) and set(expr)=={'op','args'} and isinstance(expr['args'],list):
        args=[];n=0
        for item in expr['args']:
            out,count=_replace_formula_atom(item,atom,ref);args.append(out);n+=count
        return {'op':expr['op'],'args':args},n
    return expr,0


def validate_elapsed_month_direction(catalog,scope,datasets,metrics,available,obligations,*,owner):
    """Verify explicit source-defined elapsed-month direction using bindings.

    A valid numerical DAG can still subtract the project's month from its
    starting date. Only when actual original prose and the two physical
    date operands prove their roles do we enforce start -> current object.
    Ambiguous date pairs remain normal independent-review questions.
    """
    main=scope['population']['dataset'];all_metrics={**available,**metrics}
    date_kinds=('month','date')
    date_keys={k for k in scope['population']['keys'] if datasets[main]['fields'].get(k,{}).get('kind') in date_kinds}
    start_pat=r'首[发發]|首次(?:[发發][货貨]|交付|签约|簽約|投[产產]|量[产產])|首批(?:交付|出货|出貨)|量[产產]日期|投[产產]日期|生效日期|起始日期|开始日期|開始日期'
    def origin(expr,seen=()):
        if not isinstance(expr,dict):return None
        if set(expr)=={'ref'} and expr['ref'] in all_metrics and expr['ref'] not in seen:
            return origin(all_metrics[expr['ref']]['expr'],(*seen,expr['ref']))
        if set(expr)=={'key'} and expr['key'] in date_keys:return (main,expr['key'])
        if expr.get('op') in ('month','year_month') and isinstance(expr.get('args'),list) and len(expr['args'])==1:
            return origin(expr['args'][0],seen)
        q=expr.get('query')
        if isinstance(q,dict) and q.get('aggregate') in ('unique','min','max') and isinstance(q.get('value'),dict) and set(q['value'])=={'field'}:
            ds=main if q.get('dataset')=='$project' else q.get('dataset');f=q['value']['field']
            if ds in datasets and datasets[ds]['fields'].get(f,{}).get('kind') in date_kinds:return (ds,f)
        return None
    def headers(operand):
        if not operand:return []
        ds,field=operand;result=[]
        for src in datasets[ds].get('sources',[]):
            col=src.get('columns',{}).get(field)
            if isinstance(col,dict):col=col.get('column')
            if not isinstance(col,str):continue
            try:
                sheet=catalog.sheet(src);name=normalized(sheet.header_label(src,column_index_from_string(col),verify=True))
                if name:result.append(name)
            except (ValueError,TypeError,KeyError,IndexError):continue
        return result
    def elapsed_nodes(expr):
        if isinstance(expr,dict):
            if expr.get('op')=='months_between' and isinstance(expr.get('args'),list) and len(expr['args'])==2:yield expr
            for value in expr.values():yield from elapsed_nodes(value)
        elif isinstance(expr,list):
            for value in expr:yield from elapsed_nodes(value)
    for mid,m in metrics.items():
        related={rid:obligations[rid]['quote'] for rid in m.get('rules',[]) if rid in obligations}
        witnesses={rid:q for rid,q in related.items() if re.search(start_pat,q) and
                   re.search(r'相差.{0,12}月|月(?:数|數|份).{0,12}(?:差|间隔|間隔)|月龄|月齡|经过.{0,12}月|經過.{0,12}月|时间差|時間差',q)}
        if not witnesses:continue
        tokens={normalized(t) for q in witnesses.values() for t in re.findall(start_pat,q)}
        for expr in elapsed_nodes(m.get('expr')):
            args=expr['args'];operands=[origin(a) for a in args]
            if any(x is None for x in operands):continue
            labels=[headers(o) for o in operands]
            roles=[]
            for operand,names_ in zip(operands,labels):
                if any(t in h for t in tokens for h in names_):roles.append('start')
                elif operand[0]==main and operand[1] in date_keys and len(date_keys)==1:roles.append('current')
                else:roles.append(None)
            if roles==['current','start']:
                raise ProgramError(f'{mid} 的原文明确计算自起始日期至本对象月份经过的月数；months_between必须起始日期在前、对象月份在后，反向将颠倒新老/月龄判断。',
                                   owner=owner,kind='coverage',metric=mid,rules=list(witnesses),
                                   details={'actual_expression':expr,'expected_direction':{'op':'months_between','args':[args[1],args[0]]},
                                            'actual_physical_headers':labels,'original_rules':witnesses})
            if roles==['start','current'] and any(isinstance(a,dict) and a.get('op')=='month' for a in args):
                raise ProgramError(f'{mid} 的month()只返回1–12，不能作为跨年月龄的日期；请用实际日期/完整YYYYMM或year_month()。',
                                   owner=owner,kind='contract',metric=mid,rules=list(witnesses),details={'actual_expression':expr,'original_rules':witnesses})


def bind_formula_atoms(fragment,available,scope,obligations,phase,period,*,catalog=None):
    """Materialize actual model-selected source operands as named DAG metrics.

    No formula or aggregation choice is invented. The identical query/tier
    subtree already present in the candidate is lifted verbatim, and the
    original literal formula is still compared to the resulting expression.
    """
    prefixes=(f'source:{scope["population"]["dataset"]}:',f'source_sum:{scope["population"]["dataset"]}:')
    attrs={**source_attributes(scope),**{k:v for k,v in available.items() if k.startswith(prefixes)}};metrics=fragment['metrics']
    source_repairs=_canonical_parameter_sources(fragment.get('parameters',{}),obligations,catalog=catalog)
    for m in metrics.values():m['expr']=_project_source_expr(m['expr'],scope,attrs)
    for c in fragment['checks']:c['expr']=_project_source_expr(c['expr'],scope,attrs)
    for rid,binding in list(fragment['formula_bindings'].items()):
        if rid not in obligations:raise ProgramError(f'公式绑定引用不存在的原文条款 {rid}',owner=phase,kind='coverage')
        literal=obligations[rid].get('formula')
        if not literal:
            # Prose still has an operative rule receipt; it is not a literal
            # formula and must not invent a second symbolic contract.
            fragment['formula_bindings'].pop(rid);continue
        if not isinstance(binding,dict) or not isinstance(binding.get('symbols'),dict) or binding.get('target') not in metrics:continue
        target=metrics[binding['target']];symbols=binding['symbols']
        binding_path=binding.get('path',[])
        row_scope=isinstance(binding_path,list) and any(binding_path[i:i+2]==['query','value'] for i in range(len(binding_path)-1))
        for symbol,raw in list(symbols.items()):
            expr=_project_source_expr(canonical_expression(raw,period),scope,attrs);name=normalized(symbol)
            if re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:%|万元|亿元|万|亿|元)?',name) and re.search(r'(?<![\d.])'+re.escape(name)+r'(?![\d.%％万亿元])',normalized(literal)):
                # A number in an original formula is never a variable. Its
                # actual AST still checks the numeric leaf (including a
                # sourced parameter) against the original, exact number.
                symbols.pop(symbol);continue
            symbols[symbol]=expr
            if row_scope:
                # Never promote a row-dependent lookup/field expression to
                # a primary metric: that would discard its actual row
                # context. A uniquely identified existing proper subtree
                # can instead use the explicit row formula path protocol.
                if isinstance(expr,dict) and set(expr) not in ({'ref'},{'param'},{'key'},{'path'}):
                    actual=target['expr']
                    try:
                        for part in binding_path:actual=actual[part]
                    except (KeyError,IndexError,TypeError):continue
                    def paths(node,path=()):
                        if path and node==expr:yield list(path)
                        if isinstance(node,dict):
                            for k,v in node.items():yield from paths(v,(*path,k))
                        elif isinstance(node,list):
                            for i,v in enumerate(node):yield from paths(v,(*path,i))
                    hits=list(paths(actual))
                    if len(hits)==1:symbols[symbol]={'path':hits[0]}
                continue
            if not isinstance(expr,dict) or set(expr) not in ({'query'},{'tier'}):continue
            existing=next((k for k,v in {**available,**metrics}.items() if v.get('expr')==expr),None)
            helper=existing or 'source_read:'+fingerprint({'symbol':symbol,'expr':expr})[:20]
            if helper==binding['target']:continue
            original=target['expr'];subtree=original
            path=binding.get('path',[])
            try:
                for part in path:subtree=subtree[part]
            except (KeyError,TypeError,IndexError):continue
            replacement,count=_replace_formula_atom(subtree,expr,{'ref':helper})
            if not count:continue
            if not existing:
                if helper in metrics or helper in available:raise ProgramError('源读取辅助指标ID冲突',owner=phase)
                metrics[helper]={'label':symbol,'expr':expr,'rules':[rid],'owner':phase}
            if path:
                parent=original
                for part in path[:-1]:parent=parent[part]
                parent[path[-1]]=replacement
            else:target['expr']=replacement
            symbols[symbol]={'ref':helper}
    if catalog is not None and any(isinstance(p,dict) and isinstance(src:=p.get('source'),dict) and (not any(k in src for k in ('table','sheet','block')) or 'block' in src and src['block'] not in catalog.blocks) for p in fragment.get('parameters',{}).values()):
        literal_citations=literal_parameter_citations(fragment,obligations)
        source_repairs.extend(_canonical_parameter_sources(fragment.get('parameters',{}),obligations,catalog=catalog,literal_citations=literal_citations))
    return source_repairs


def _metric_refs(expr):
    if isinstance(expr,dict):
        if set(expr)=={'ref'} and isinstance(expr['ref'],str):return {expr['ref']}
        return set().union(*(_metric_refs(v) for v in expr.values()))
    if isinstance(expr,list):return set().union(*(_metric_refs(v) for v in expr))
    return set()


def explicit_existing_output_symbol(metric,obligations):
    """A real model label must agree with an original named result."""
    if metric.get('type')!='number' or not isinstance(metric.get('expr'),dict) or set(metric['expr']) in ({'ref'},{'param'},{'num'},{'key'}):return None
    subject=re.split(r'[:：=（(]',str(metric.get('label','')),1)[0].strip()
    token=re.search(r'(?<![A-Za-z0-9_])([A-Z][A-Za-z0-9_]{0,12})$',subject)
    if not token:return None
    symbol=token[1];sources=[rid for rid in metric['rules'] if obligations.get(rid,{}).get('operation') in ('calculation','adjustment','funding')
        and re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbol)+r'(?![A-Za-z0-9_])',normalized(obligations[rid]['quote']))]
    return (symbol,sources) if sources else None


def existing_metric_source_contract(group,compiled,obligations):
    """A restated source obligation can corroborate an already reviewed DAG.

    The advisory planner or explicit source outcome must identify actual IDs,
    and every root must have a formula binding or exact original named numeric
    output evidence. Expose only their
    transitive executable dependencies; do not submit a second calculation
    or unrelated completed stages to the reviewer.
    """
    refs=sorted(set(group.get('existing_metric_refs',[])));metrics=compiled['metrics']
    if group.get('metrics') or not refs or not set(refs)<=set(metrics):return None
    if any(obligations.get(rid,{}).get('formula') for rid in group['rules']):return None
    if all(obligations.get(rid,{}).get('kind')=='validation' or obligations.get(rid,{}).get('operation')=='validation' for rid in group['rules']):return None
    roots={mid:sorted(rid for rid,b in compiled['formula_bindings'].items() if b.get('target')==mid and obligations.get(rid,{}).get('formula')) for mid in refs}
    named={mid:explicit_existing_output_symbol(metrics[mid],obligations) for mid in refs};named={mid:x for mid,x in named.items() if x}
    support={mid:sorted(set(roots[mid])|set(named.get(mid,('',[]))[1])) for mid in refs if roots[mid] or mid in named}
    if not support:return None
    graph={};by_target={};dependencies={}
    for mid in support:
        seen=set();todo=[mid]
        while todo:
            name=todo.pop()
            if name in seen:continue
            if name not in metrics:return None
            seen.add(name);graph[name]=metrics[name];todo.extend(_metric_refs(metrics[name]['expr'])-seen)
        by_target[mid]=sorted({r for name in seen for r in metrics[name]['rules'] if r in obligations})
        dependencies[mid]=seen-{mid}
    # The model may list both the intended already-computed output and all
    # its inputs. Only maximal actual formula roots are candidates for the
    # restated outcome; the inputs stay in the transitive evidence graph.
    targets=sorted(set(support)-set().union(*dependencies.values()))
    if not targets:return None
    roots={mid:roots[mid] for mid in targets};by_target={mid:by_target[mid] for mid in targets};support={mid:support[mid] for mid in targets}
    def ids(node,kind):
        if isinstance(node,dict):
            if set(node)=={kind} and isinstance(node[kind],str):return {node[kind]}
            return set().union(*(ids(x,kind) for x in node.values()))
        if isinstance(node,list):return set().union(*(ids(x,kind) for x in node))
        return set()
    param_ids=ids(graph,'param');parameters={k:v for k,v in compiled['parameters'].items() if k in param_ids}
    actual_formulae={rid:b for rid,b in compiled['formula_bindings'].items() if b.get('target') in graph}
    source_ids=set().union(*(set(x) for x in by_target.values()),set(actual_formulae),*(set(p['rules']) for p in parameters.values()))
    return {'targets':targets,'root_formulas':roots,'root_source_rules':support,'root_symbols':{mid:named[mid][0] for mid in targets if mid in named},'target_rule_ids':by_target,'existing_metrics':deepcopy(graph),
            'existing_parameters':deepcopy(parameters),'existing_formula_bindings':deepcopy(actual_formulae),
            'actual_prior_rules':{rid:{'quote':obligations[rid]['quote'],'formula':obligations[rid].get('formula')} for rid in sorted(source_ids) if rid in obligations}}


def source_binding_components(binding):
    return binding.get('components',[binding]) if isinstance(binding,dict) else []


def actual_summary_source_groups(rules,compiled,obligations):
    """Only explicit restated outcomes already present in the actual graph.

    The model still must prove every mentioned output and the full procedure;
    no formula amount or guessed synonym is used to identify these groups.
    """
    symbols=defaultdict(list)
    for mid,m in compiled['metrics'].items():
        if actual:=explicit_existing_output_symbol(m,obligations):symbols[actual[0]].append(mid)
    grouped={}
    for rid,r in rules.items():
        text=normalized(r['quote']);shape=re.sub(r'^\|?\d+\|','',text).rstrip('|')
        if r.get('formula') or r.get('operation') not in ('calculation','adjustment') or not re.search(r'得到|得出|计算出',shape):continue
        actual=[mid for symbol,ids in symbols.items() if len(ids)==1 and re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbol)+r'(?![A-Za-z0-9_])',shape) for mid in ids]
        if not actual:continue
        key=(shape,tuple(sorted(actual)));grouped.setdefault(key,[]).append(rid)
    return [{'rules':rids,'metrics':{},'existing_metric_refs':list(key[1])} for key,rids in grouped.items()]


def existing_full_precision_tier_evidence(rules,compiled,obligations):
    """Prove a pure repeated full-precision band-selection obligation.

    An already reviewed tier and its actual value dependency graph are the
    check. Do not invent a second lookup or a test against arbitrary numbers.
    Multiple possible axes or any rounding in the value graph leave the rule
    unresolved for normal compilation.
    """
    def tiers(value):
        if isinstance(value,dict):
            if set(value)=={'tier'} and isinstance(value['tier'],dict):yield value['tier']
            for child in value.values():yield from tiers(child)
        elif isinstance(value,list):
            for child in value:yield from tiers(child)
    def exact(value,seen):
        if isinstance(value,dict):
            if value.get('op') in ('round','floor','ceil','truncate','trunc','int'):return False
            if set(value)=={'ref'}:
                mid=value['ref'];m=compiled['metrics'].get(mid)
                if mid in seen or not m:return False
                return exact(m['expr'],seen|{mid})
            return all(exact(v,seen) for v in value.values())
        if isinstance(value,list):return all(exact(v,seen) for v in value)
        return True
    candidates={}
    for mid,m in compiled['metrics'].items():
        source_ids=[rid for rid in m['rules'] if rid in obligations and re.search(r'完整(?:精度|计算值)',normalized(obligations[rid]['quote'])) and re.search(r'判档|判檔|查表|查.{0,20}系数',normalized(obligations[rid]['quote']))]
        if not source_ids:continue
        actual=list(tiers(m['expr']))
        if actual and all(t.get('schedule') in compiled['schedules'] and exact(t.get('value'),set()) for t in actual):
            candidates[mid]={'metric':mid,'prior_precision_rules':source_ids,'actual_tiers':actual,'source_expression':m['expr']}
    if len(candidates)!=1:return {}
    proof=next(iter(candidates.values()))
    return {rid:proof for rid,r in rules.items() if not r.get('formula') and re.fullmatch(r'(?:实际)?判档(?:仍)?(?:应|须)?使用完整(?:精度|计算值)[。.]?',normalized(r['quote']))}


def validate_existing_metric_source_bindings(reply,group,proof,obligations,*,owner):
    contract(reply,required=('bindings','remaining'),label='已有计算的原文复核',owner=owner)
    bindings,remaining=reply['bindings'],reply['remaining'];required=set(group['rules'])
    if not isinstance(bindings,dict) or not isinstance(remaining,dict) or set(bindings)&set(remaining) or set(bindings)|set(remaining)!=required:
        raise ProgramError('已有计算的来源复核必须逐一交代全部新原文：已经由真实公式落实，还是仍缺少具体计算/检查',owner=owner,kind='coverage',rules=sorted(required))
    for rid,b in bindings.items():
        if isinstance(b,dict) and 'components' in b:contract(b,required=('components',),label=f'{rid} 多指标来源关联',owner=owner)
        components=source_binding_components(b);selected=set()
        if not isinstance(components,list) or not components:raise ProgramError('来源关联缺少实际指标组件',owner=owner,kind='coverage',rules=[rid])
        for component in components:
            contract(component,required=('target','subject_quote','prior_rules','reason'),label=f'{rid} 实际来源关联',owner=owner)
            target=component['target']
            if target not in proof['targets'] or target in selected:raise ProgramError('不能将新原文绑定到未核验、重复或未规划的其他指标',owner=owner,kind='coverage',rules=[rid])
            selected.add(target);prior=names(component['prior_rules'],'实际已有计算条款',owner)
            allowed=set(proof['target_rule_ids'][target]);extra=set(prior)-allowed
            # In a multi-result description the model sometimes repeats
            # another component's actual proof. Remove that redundant
            # attribution only if the other real component itself cites it.
            # Never erase an unknown or genuinely unsupported source claim.
            if extra:
                elsewhere=set().union(*(set(c.get('prior_rules',[]))&set(proof['target_rule_ids'].get(c.get('target'),[]))
                    for c in components if isinstance(c,dict) and c is not component))
                if extra<=elsewhere:
                    prior=[r for r in prior if r in allowed];component['prior_rules']=prior
            if not set(prior)<=allowed or not set(prior)&set(proof['root_source_rules'][target]):
                raise ProgramError('来源复核缺少该已完成指标的真实原始公式或依赖条款，不能只凭名称相同认定已覆盖',owner=owner,kind='coverage',rules=[rid])
            subject=normalized(component['subject_quote']) if isinstance(component['subject_quote'],str) else ''
            actual_quote=normalized(obligations[rid]['quote']);actual_label=normalized(proof['existing_metrics'][target]['label']);symbol=proof['root_symbols'].get(target)
            if not subject or subject not in actual_quote or subject not in actual_label:
                # Repair a quotation locator, not a business decision. All
                # three already name the same exact supported source symbol.
                if symbol and all(re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbol)+r'(?![A-Za-z0-9_])',x) for x in (subject,actual_quote,actual_label)):
                    subject=symbol;component['subject_quote']=symbol
            if (len(subject)<2 and subject!=symbol) or not subject or subject not in actual_quote or subject not in actual_label:
                raise ProgramError('新原文与已完成指标缺少可逐字核对的共同实际对象名称',owner=owner,kind='coverage',rules=[rid])
            if not isinstance(component['reason'],str) or not component['reason'].strip():raise ProgramError('来源复核须具体说明原有表达式、取数条件及顺序如何完整满足新原文',owner=owner,kind='coverage',rules=[rid])
        required_targets={mid for mid,symbol in proof['root_symbols'].items() if re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbol)+r'(?![A-Za-z0-9_])',normalized(obligations[rid]['quote']))}
        if not required_targets<=selected:raise ProgramError('同一原文明示多个已计算结果，来源复核不能只引用其中一个',owner=owner,kind='coverage',rules=[rid],details={'missing_targets':sorted(required_targets-selected)})
    for rid,reason in remaining.items():
        if not isinstance(reason,str) or not reason.strip():raise ProgramError('仍需计算的原文须说明真实缺少的条件或计算',owner=owner,kind='coverage',rules=[rid])
    return reply


def single_literal_definition(group,obligations):
    """A standalone unconditional source equation is an arithmetic task.

    Conditions, exceptions and validation clauses need their own contracts;
    they cannot be inferred from the meaning of a money-field name.
    """
    if len(group['rules'])!=1:return None
    rid=group['rules'][0];r=obligations[rid]
    if r.get('paired_formula'):return None
    if not r.get('formula') or r.get('operation') not in ('calculation','funding','adjustment') or r.get('kind') in ('validation','output'):return None
    if conditional_literal_definition(r):return rid
    if re.search(r'如果|否则|若|仅当|仅对|当[^月年日].{0,40}时|情况下|未回款|已回款|没有欠款的|有欠款的|前提|满足.{0,30}时|不得|必须|不低于|不高于|非负|封顶|保底|舍入|取整|校验|核验',r['quote']):return None
    # Require the quote to be the entire formula definition, not a formula
    # excerpt accompanied by additional prose that the compiler might erase.
    q=normalized(r['quote']).rstrip('。');literal=normalized(r['formula']).rstrip('。')
    if q!=literal:
        sep='|' if '|' in q else '=' if '=' in q else None
        if sep is None:return None
        lhs,rhs=q.split(sep,1)
        if not lhs or rhs!=literal or re.search(r'[,，;；:：]|至少|至多|超过|不足|为零',lhs):return None
    return rid


def metric_group_formula_domain(group,obligations):
    """Exact lexical formula-binding eligibility, not business completeness."""
    literal={rid:{'quote':obligations[rid]['quote'],'formula':obligations[rid]['formula']} for rid in group['rules'] if obligations[rid].get('formula')}
    prose={rid:obligations[rid]['quote'] for rid in group['rules'] if not obligations[rid].get('formula')}
    proof={'actual_literal_rules':literal,'actual_prose_rules':prose,
           'meaning':'仅actual_literal_rules的独立原文字面算式可登记formula_bindings；自然语言说明（含说明性除号、分组口径、例外）仍须实现和审核真实指标图、来源、粒度与条件，不能用虚构字面符号覆盖。'}
    fields=[] if literal else [{'path':['formula_bindings'],'value':{},'source':{'kind':'actual_group_literal_formula_domain','actual_formula_domain':proof}}]
    return proof,fields


def materialize_literal_group(fragment,group,obligations,units):
    """Compile actual symbol bindings into the exact original arithmetic.

    A formula-only group cannot add sign restrictions, payment conditions,
    rounding, or unrelated checks. Their actual rules belong to later nodes.
    The independent model still reviews the resulting executable contract.
    """
    rid=single_literal_definition(group,obligations)
    if rid is None:return None
    b=fragment['formula_bindings'].get(rid)
    if not isinstance(b,dict) or not isinstance(b.get('symbols'),dict) or b.get('target') not in fragment['metrics']:return None
    path=b.get('path',[])
    if isinstance(path,list) and any(path[i:i+2]==['query','value'] for i in range(len(path)-1)):
        return None  # actual row calculation is structurally checked in coverage()
    target=b['target']
    if group['metrics'] and set(group['metrics'])!={target}:return None
    try:
        conditional=conditional_literal_definition(obligations[rid])
        if conditional:
            b['symbols']=conditional_binding_symbols(conditional,b,fragment['metrics'][target]['expr'])
            exact=compile_conditional_literal(conditional,b['symbols'])
        else:exact=parse_literal_formula(obligations[rid]['formula'],b['symbols'])
    except ProgramError as exc:raise ProgramError(f'原文算式符号绑定未通过：{exc}',owner=obligations[rid]['phase'],kind='coverage',metric=target,rules=[rid]) from exc
    m=fragment['metrics'][target];m['expr']=exact;m['rules']=[rid]
    source=units[obligations[rid]['unit']]['text'];parts=source.split('|')
    if len(parts)==2 and parts[0].strip():m['label']=parts[0].strip()
    if 'path' in b:b['path']=[]
    # Keep only the actual operands needed to execute this original formula.
    # These include query/tier helpers that bind_formula_atoms just created.
    needed={target};todo=[target]
    while todo:
        mid=todo.pop()
        for dep in _metric_refs(fragment['metrics'][mid]['expr'])&set(fragment['metrics']):
            if dep not in needed:needed.add(dep);todo.append(dep)
    fragment['metrics']={k:v for k,v in fragment['metrics'].items() if k in needed}
    fragment['checks']=[]
    fragment['formula_bindings']={rid:b}
    # Complete literal definitions have no extra fallback/deduction policy.
    # Keep only parameters and schedules actually used by the exact compiled
    # expression and its real source-read helpers. Do not validate or persist
    # invented unused defaults generated during a model repair.
    def named(expr,kind):
        if isinstance(expr,dict):
            found={expr[kind]} if isinstance(expr.get(kind),str) else set()
            return found.union(*(named(v,kind) for v in expr.values()))
        if isinstance(expr,list):return set().union(*(named(v,kind) for v in expr))
        return set()
    for key,kind in [('parameters','param'),('schedules','schedule')]:
        used=named(fragment['metrics'],kind)
        fragment[key]={k:v for k,v in fragment[key].items() if k in used}
    return target


def native_eligible_final_source(rules):
    """Recognize a complete direct-payout formula and its explicit zero case."""
    from bonus_agent.adaptive_primary import _final_money
    formulas={rid:r for rid,r in rules.items() if r.get('formula')}
    if not formulas or any(not explicit_eligibility_zero_definition(r) or not _final_money(r['quote'].split('=',1)[0]) for r in formulas.values()):return None
    literals={normalized(r['formula']) for r in formulas.values()}
    if len(literals)!=1:return None
    literal=next(iter(literals));ids=list(formulas);return {'rules':ids,'literal':literal,'target':'native_final_'+fingerprint({'rules':ids,'literal':literal})[:14],
        'label':'原文最终应发金额（完整资格及原文算式）'}


def build_native_eligible_final(source,binding,available,obligations,*,owner='hold_policy'):
    """Bind source symbols; the program builds the entire arithmetic tree.

    Literal zero and precision digits are read from the original formula,
    not a model-created parameter or a text cell pretending to be numeric.
    """
    contract(binding,required=('symbols','eligibility'),label='明确最终金额的来源符号绑定',owner=owner)
    elig=binding['eligibility']
    if isinstance(elig,dict) and set(elig)=={'ref'}:elig=elig['ref'];binding['eligibility']=elig
    metric=available['metrics'].get(elig,{}) if isinstance(elig,str) else {}
    if metric.get('type')!='bool' or not any('资格' in obligations.get(rid,{}).get('quote','') for rid in metric.get('rules',[])):
        raise ProgramError('最终应发的资格必须引用已经核验、对应实际资格原文的布尔指标',owner=owner,kind='coverage',rules=source['rules'])
    symbols=binding['symbols']
    if not isinstance(symbols,dict):raise ProgramError('最终金额符号绑定必须为对象',owner=owner,kind='contract',rules=source['rules'])
    # Numeric tokens are explicitly part of the actual formula. They do not
    # request a new parameter; normalize redundant model numeric-key bindings
    # only when the exact literal token really occurs in original arithmetic.
    for key in list(symbols):
        token=normalized(key)
        if re.fullmatch(r'[+-]?\d+(?:\.\d+)?',token) and re.search(r'(?<![\d.])'+re.escape(token)+r'(?![\d.])',source['literal']):symbols.pop(key)
    money=parse_literal_formula(source['literal'],symbols)
    result=_empty_fragment();target=source['target']
    result['metrics'][target]={'label':source['label'],'type':'number','expr':{'op':'if','args':[{'ref':elig},money,{'num':'0'}]},'rules':source['rules'],'owner':owner}
    result['formula_bindings']={rid:{'target':target,'symbols':deepcopy(symbols),'path':[]} for rid in source['rules']}
    return result


def native_final_policy_evidence(source,compiled,program,rules,obligations,direct_proof,*,catalog=None):
    """Prove explicit terminal policies against the actual executed graph.

    Validation-only source obligations need real arithmetic/record evidence,
    not another model-generated payout, a tautological check or a guessed
    numeric parameter. Unrecognized or unsupported clauses remain pending.
    """
    from bonus_agent.adaptive_rules import explicit_rounding_precisions
    from bonus_agent.adaptive_primary import direct_scope_check
    from bonus_agent.adaptive_record_detail import validate_primary_record_obligations
    target=source['target'];metrics=compiled['metrics'];basis=program._basis;params=program.inputs.parameters
    if target not in metrics or not basis:return {}
    def number(expr):
        if isinstance(expr,bool):return None
        if isinstance(expr,dict):
            if set(expr)=={'num'}:expr=expr['num']
            elif set(expr)=={'param'}:expr=params.get(expr['param'])
            else:return None
        try:return to_decimal(expr) if expr is not None else None
        except (ValueError,TypeError):return None
    def walk(value):
        if isinstance(value,dict):
            yield value
            for child in value.values():yield from walk(child)
        elif isinstance(value,list):
            for child in value:yield from walk(child)
    def args(value,op,n):return value['args'] if isinstance(value,dict) and value.get('op')==op and isinstance(value.get('args'),list) and len(value['args'])==n else None
    root=args(metrics[target]['expr'],'if',3);rounding=args(root[1],'round',2) if root else None
    cap_shape=None
    if rounding and (minimum:=args(rounding[0],'min',2)):
        for i in (0,1):
            floor=args(minimum[i],'max',2)
            if not floor:continue
            zeros=[j for j in (0,1) if number(floor[j])==0]
            if len(zeros)!=1:continue
            y,cap=floor[1-zeros[0]],minimum[1-i]
            if isinstance(y,dict) and set(y)=={'ref'} and isinstance(cap,dict) and set(cap)=={'ref'} and y['ref'] in metrics and cap['ref'] in metrics:
                cap_shape={'intermediate':y['ref'],'cap':cap['ref'],'digits':number(rounding[1]),'actual_formula':metrics[target]['expr']};break
    graph={};todo=[target]
    while todo:
        mid=todo.pop()
        if mid in graph or mid not in metrics:continue
        graph[mid]=metrics[mid]['expr'];todo.extend(_metric_refs(graph[mid])-set(graph))
    rounds={mid:[number(x['args'][1]) for x in walk(expr) if args(x,'round',2)] for mid,expr in graph.items()};rounds={k:v for k,v in rounds.items() if v}
    named={r['named_intermediate']['symbol']:compiled['formula_bindings'][rid]['target'] for rid,r in obligations.items() if r.get('named_intermediate') and rid in compiled['formula_bindings']}
    precision=existing_full_precision_tier_evidence(obligations,compiled,obligations)
    checks=basis['checks'];count=checks['projects'];all_objects=bool(count and checks['arithmetic_checks']==count*len(program.metrics))
    output={}
    for rid,r in rules.items():
        if r.get('formula'):continue
        text=normalized(r['quote']);proof=None
        if any(text and text in normalized(x['quote']) for x in direct_proof.get('no_pool',[])):
            proof={'kind':'direct_funding_source','actual_no_pool_source':direct_proof['no_pool'],'requires_actual_direct_funding':True}
        elif cap_shape and re.search(r'上限.{0,12}作用于.{0,35}最终(?:金额|应发|实发|奖金|提成)',text) and re.search(r'不.{0,30}(?:再次)?折算上限',text):
            cap=metrics[cap_shape['cap']]
            cap_sources=[];numeric_parameters=[]
            for atom in walk(cap['expr']):
                if set(atom)!={'param'}:continue
                pid=atom['param'];spec=compiled['parameters'].get(pid,{});src=spec.get('source',{})
                if spec.get('kind') not in ('money','number','ratio'):continue
                numeric_parameters.append(pid);heading=''
                if catalog and 'table' in src and isinstance(src.get('column'),int):
                    table=catalog.table(src['table']);heading=str(table.cell(1,src['column']))
                elif 'block' in src:heading=str(src.get('quote',''))
                if re.search(r'上限|\bcap\b',heading,re.I):cap_sources.append({'parameter':pid,'actual_heading':heading,'source':src})
            rooted=any('上限' in obligations.get(x,{}).get('quote','') for x in cap['rules']) or bool(numeric_parameters and len(cap_sources)==len(numeric_parameters))
            if rooted and not any(x.get('op') in ('mul','div','round') for x in walk(cap['expr'])):
                proof={'kind':'terminal_cap','formula':cap_shape,'actual_cap_source':cap['rules'],'actual_cap_parameter_columns':cap_sources,'cap_is_not_prorated':True,'direct_identity':True}
        elif (places:=re.search(r'只在(.*?)最终(?:应发|实发|金额|奖金)([一二三四五六七八九\d]+)?处(?:保留|舍入)',text)) and 'ROUND_HALF_UP' in text and re.search(r'其余.{0,45}不提前舍入',text):
            symbols=re.findall(r'[A-Z][A-Za-z0-9_]*',places[1]);residual=re.sub(r'[A-Z][A-Za-z0-9_]*|[、,和及与]','',places[1]);digits=explicit_rounding_precisions(text)
            count_text=places[2];declared={'一':1,'二':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9}.get(count_text,int(count_text) if count_text and count_text.isdigit() else None)
            if not residual and set(symbols)<=set(named) and len(set(digits))==1:
                allowed={target,*(named[s] for s in symbols)};digit=next(iter(digits))
                if (declared is None or declared==len(allowed)) and set(rounds)==allowed and all(v==[digit] for v in rounds.values()):
                    proof={'kind':'only_original_rounding_points','actual_rounds':rounds,'allowed_formula_targets':sorted(allowed),'digits':digit,'engine_rounding':'ROUND_HALF_UP'}
        elif cap_shape and re.search(r'归零.{0,12}封顶.{0,30}(?:最后|再).{0,16}(?:保留|舍入|四舍五入)',text) and '完整精度' in text:
            y=cap_shape['intermediate'];subject=[symbol for symbol,mid in named.items() if mid==y and re.search(r'(?<![A-Za-z0-9_])'+re.escape(symbol)+r'(?![A-Za-z0-9_])',text)]
            if subject and not any(x.get('op') in ('round','min','max') for x in walk(metrics[y]['expr'])) and ('判档' not in text or precision):
                proof={'kind':'terminal_order_full_precision','actual_formula':cap_shape,'exact_intermediate':metrics[y]['expr'],'actual_tier_precision':precision}
        elif r.get('operation')=='validation' and all_objects:
            if re.fullmatch(r'不(?:允许|得|能)仅凭(?:整批|整体|总额|合计).{0,16}(?:相等|一致).{0,8}(?:判定)?通过[。.]?',text):
                proof={'kind':'all_object_dual_path_validation','objects':count,'arithmetic_checks':checks['arithmetic_checks'],'metric_count':len(program.metrics)}
            elif (verify:=re.fullmatch(r'(?:验收)?按.{1,16}逐人核对最终(?:金额|应发)至(0\.0*1)元[,，]同时核对有效记录集合与中间指标[。.]?',text)):
                unit=to_decimal(verify[1]);actual=[v['metrics'][target] for v in basis['projects'].values()]
                if all(number(v) is not None and number(v)%unit==0 for v in actual):
                    direct_scope_check(direct_proof,program,basis);validate_primary_record_obligations(program,obligations)
                    proof={'kind':'individual_precision_and_record_validation','objects':count,'amount_unit':str(unit),'arithmetic_checks':checks['arithmetic_checks'],'actual_query_traces':len(basis.get('trace_pool',{})),'record_output_gate':'实际记录视图完整回读仍是交付前硬性验证'}
        if proof:output[rid]={'rule':r['quote'],'proof':proof}
    return output


def native_direct_final_funding(source,combined,phase_rules,direct_proof):
    """A proven direct final payout has no second allocation calculation."""
    target=source['target'];m=combined['metrics'].get(target)
    if not m or not direct_proof or not set(phase_rules)<=set(m['rules']) or any(combined['formula_bindings'].get(rid,{}).get('target')!=target for rid in source['rules']):return None
    root=m['expr'];args=root.get('args',[]) if isinstance(root,dict) and root.get('op')=='if' else [];branch=args[1] if len(args)==3 else {}
    if not isinstance(branch,dict) or branch.get('op')!='round' or len(branch.get('args',[]))!=2:return None
    raw=branch['args'][1];raw=raw.get('num') if isinstance(raw,dict) and set(raw)=={'num'} else raw
    try:digits=to_decimal(raw)
    except (TypeError,ValueError):return None
    if digits is None or digits!=int(digits) or not 0<=digits<=8:return None
    funding={'total':target,'payable':target,'alloc':target,'destinations':{},'labels':{'total':'本批最终应发合计','alloc':'逐人最终应发（直接归属本人）'},'summary_digits':int(digits),'rules':list(dict.fromkeys(m['rules']))}
    return funding,{'actual_direct_source':direct_proof,'actual_final_source':source,'actual_formula':m['expr'],'summary_digits_from_actual_formula':int(digits)}


def _component_rule_ids(value):
    if isinstance(value,dict):
        local=set(value.get('rules',[])) if isinstance(value.get('rules'),list) and all(isinstance(r,str) for r in value['rules']) else set()
        return local|set().union(*(_component_rule_ids(v) for k,v in value.items() if k!='rules'))
    if isinstance(value,list):return set().union(*(_component_rule_ids(x) for x in value))
    return set()


def retained_metric_groups(state,phase,rules,all_rules=None):
    """Only actual accepted contracts from this exact financial revision.

    Derive node identities from executed metrics, not a newly generated
    outline. Each candidate still needs current source/DSL/coverage replay.
    """
    from bonus_agent.commission_chain import source_binding_epoch
    prefix=f'adaptive/{phase}/group/'
    if feedback:=state.get('feedback',{}).get(phase):
        try:details=(json.loads(feedback) if isinstance(feedback,str) else feedback).get('details',{})
        except (ValueError,TypeError,AttributeError):details={}
        # Exact review tickets invalidate only their real component receipts.
        # Other groups revalidate their current dependencies on replay.
        tasks=details.get('repair_tasks') or []
        if not tasks or phase in tasks:return []
    retained={}
    if state.get('prior_binding_epoch')==source_binding_epoch(state):retained.update(state.get('prior_accepted_specs',{}))
    for task,spec in state.get('specs',{}).items():
        if task.startswith(prefix):retained[task]={'spec':spec,'receipt':state.get('receipts',{}).get(task,{})}
    result=[]
    for task,record in retained.items():
        if not task.startswith(prefix) or state.get('feedback',{}).get(task):continue
        proof=record.get('receipt',{});spec=record.get('spec')
        if proof.get('status')!='PASS' or not proof.get('reviewer') or not isinstance(spec,dict) or proof.get('output')!=fingerprint(spec):continue
        if not isinstance(spec.get('metrics'),dict):continue
        candidate=deepcopy(spec);removed={}
        if all_rules:
            def moved_only(component):
                ids=component.get('rules',[])
                return bool(ids and all(all_rules.get(rid,{}).get('phase') in METRIC_PHASES and all_rules[rid]['phase']!=phase for rid in ids))
            def mixed_future(component):
                actual={all_rules.get(rid,{}).get('phase') for rid in component.get('rules',[])}&set(METRIC_PHASES)
                return phase in actual and any(METRIC_PHASES.index(p)>METRIC_PHASES.index(phase) for p in actual)
            # One accepted producer can cite both a retained intermediate
            # and an obligation now owned downstream. That old evidence is
            # not a proof that the upstream product remains appropriate.
            # Recompile this mixed group, while keeping unrelated groups.
            if any(mixed_future(v) for v in candidate['metrics'].values()):continue
            for section in ('metrics','parameters','schedules'):
                doomed=[k for k,v in candidate[section].items() if moved_only(v)]
                if doomed:removed[section]=doomed;candidate[section]={k:v for k,v in candidate[section].items() if k not in doomed}
            rejected=[c['id'] for c in candidate['checks'] if moved_only(c)]
            if rejected:removed['checks']=rejected;candidate['checks']=[c for c in candidate['checks'] if not moved_only(c)]
            dropped=[rid for rid,b in candidate['formula_bindings'].items() if all_rules.get(rid,{}).get('phase') in METRIC_PHASES and all_rules[rid]['phase']!=phase or b.get('target') in removed.get('metrics',[])]
            if dropped:removed['formula_bindings']=dropped;candidate['formula_bindings']={rid:b for rid,b in candidate['formula_bindings'].items() if rid not in dropped}
            def dangling(value):
                if isinstance(value,dict):
                    if any(isinstance(value.get(k),str) and value[k] in removed.get(section,[]) for k,section in [('ref','metrics'),('param','parameters'),('schedule','schedules')]):return True
                    return any(dangling(v) for v in value.values())
                if isinstance(value,list):return any(dangling(v) for v in value)
                return False
            if dangling(candidate):continue  # actual remaining formula needs a fresh contract
        cited=_component_rule_ids(candidate);cited.update(candidate.get('formula_bindings',{}))
        bound=sorted(cited&set(rules))
        # A genuine validation-only group may retain its real tested checks.
        # A calculation/source-summary clause cannot be "completed" by an
        # unrelated status check merely because a reviewer accepted the ID.
        if not bound or not candidate['metrics'] and not (candidate.get('checks') and all(rules[r].get('kind')=='validation' or rules[r].get('operation')=='validation' for r in bound)):continue
        result.append((task,{'id':task[len(prefix):],'purpose':'同材料和财务版本下原已独立复核的实际指标组','rules':bound,'metrics':{k:v['label'] for k,v in candidate['metrics'].items()},**({'reassigned_components':removed} if removed else {})},candidate,deepcopy(proof)))
    return result


def recoverable_metric_drafts(state,phase,rules):
    """Actual same-source unaccepted drafts with their real recorded plan.

    A program repair can make an earlier model response executable. Reuse
    it only after full current local validation and a new independent
    review; never inherit the rejected verdict, old amount, or approval.
    """
    from bonus_agent.commission_chain import source_binding_epoch
    if state.get('prior_binding_epoch')!=source_binding_epoch(state) or phase in state.get('revision_owners',[]):return []
    archive=state.get('candidate_archive',[]);prefix=f'adaptive/{phase}/';plans={}
    for e in archive:
        if not e.get('node','').startswith(prefix) or e.get('status')!='PASS' or not isinstance(e.get('result'),dict):continue
        v=e['result'];groups=[]
        if e['node'].endswith('/outline/解析'):groups=v.get('groups',[])
        elif e['node'].endswith('/outline/local_replan') and isinstance(v.get('revised_group'),dict):groups=[v['revised_group']]
        elif e['node'].endswith('/outline/record_scope_replan') and isinstance(v.get('merged_group'),dict):groups=[v['merged_group']]
        for g in groups:
            if isinstance(g,dict) and isinstance(g.get('id'),str) and isinstance(g.get('rules'),list) and isinstance(g.get('metrics'),dict):plans[g['id']]=g
    result=[];seen=set()
    for e in reversed(archive):
        task=e.get('node','');v=e.get('result')
        if not task.startswith(prefix+'group/') or not task.endswith('/解析') or e.get('status')!='PASS' or not isinstance(v,dict) or v.get('questions'):continue
        gid=task[len(prefix+'group/'):-len('/解析')];group=plans.get(gid)
        if not group or not group['rules'] or not set(group['rules'])<=set(rules):continue
        digest=fingerprint(v)
        if digest in seen:continue
        seen.add(digest)
        result.append((deepcopy(group),deepcopy(v),{'node':task,'digest':digest,'round':e.get('round'),'source_epoch':state['prior_binding_epoch']}))
        if len(result)>=16:break
    return result


def revalidated_case_draft(state,task,owner,validate):
    """Select an actual same-case raw provider response by current execution.

    Used at non-metric phases too. An earlier rejection is never a PASS;
    the runner checks the archived bytes and obtains new independent review.
    """
    from bonus_agent.commission_chain import source_binding_epoch
    epoch=source_binding_epoch(state)
    if state.get('prior_binding_epoch')!=epoch or owner in state.get('revision_owners',[]):return None
    seen=set()
    for e in reversed(state.get('candidate_archive',[])):
        reply=e.get('result')
        if e.get('node')!=task+'/解析' or e.get('status')!='PASS' or not isinstance(reply,dict) or reply.get('questions'):continue
        digest=fingerprint(reply)
        if digest in seen:continue
        seen.add(digest)
        candidate=deepcopy(reply);candidate.pop('questions',None)
        if candidate.get('type')=='json_object':candidate.pop('type')
        try:validate(candidate)
        except (ProgramError,ValueError,TypeError,KeyError,IndexError):
            if len(seen)>=8:break
            continue
        return {'node':e['node'],'digest':digest,'round':e.get('round'),'source_epoch':epoch}
    return None


def _typed_formula_bindings(value,obligations,owner):
    """Normalize a model's list only when the actual rule IDs are explicit."""
    if isinstance(value,dict):return value
    if not isinstance(value,list):raise ProgramError('公式符号绑定须为条款ID到合同的映射',owner=owner)
    result={}
    for item in value:
        if not isinstance(item,dict) or not isinstance(item.get('rules'),list) or any(rid not in obligations for rid in item['rules']):
            raise ProgramError('公式列表缺真实原文条款ID',owner=owner,kind='coverage')
        actual=[rid for rid in item['rules'] if obligations[rid].get('formula')]
        if not actual:continue  # actual nonliteral rules retain their normal coverage
        if len(actual)!=1 or actual[0] in result or not {'target','symbols'}<=set(item):raise ProgramError('每个原文明确公式需要单独符号绑定',owner=owner,kind='coverage')
        result[actual[0]]={k:item[k] for k in ('target','symbols','path') if k in item}
    return result


def literal_parameter_citations(fragment,obligations):
    """Prove a candidate's numeric parameter occupies a real literal leaf.

    Compare the entire actual formula tree before and after replacing that
    parameter by its proposed value. A named business symbol or a coincident
    amount elsewhere cannot supply this missing source locator.
    """
    from bonus_agent.adaptive_rules import _same_literal_tree
    values={};proof=defaultdict(list)
    for name,p in fragment.get('parameters',{}).items():
        if not isinstance(p,dict) or not isinstance(p.get('source'),dict):continue
        raw=p['source'].get('value',p.get('value'))
        if raw is None or p.get('kind') not in ('number','money','ratio'):continue
        try:values[name]=convert_value(raw,{'kind':p['kind'],'unit':p.get('unit','raw'),'nullable':False},location='原文字面量候选')
        except (ProgramError,ValueError,TypeError,ArithmeticError):continue
    if not values:return {}
    def replaced(expr,name,value):
        if isinstance(expr,dict):
            if expr=={'param':name}:return {'num':str(value)},1
            result={};count=0
            for k,v in expr.items():result[k],n=replaced(v,name,value);count+=n
            return result,count
        if isinstance(expr,list):
            parts=[replaced(x,name,value) for x in expr];return [x for x,_ in parts],sum(n for _,n in parts)
        return expr,0
    for rid,b in fragment.get('formula_bindings',{}).items():
        r=obligations.get(rid,{});target=b.get('target') if isinstance(b,dict) else None
        if not r.get('formula') or target not in fragment['metrics'] or not isinstance(b.get('symbols'),dict):continue
        try:
            actual=fragment['metrics'][target]['expr']
            for part in b.get('path',[]):actual=actual[part]
            expected=parse_literal_formula(r['formula'],b['symbols'])
            if not _same_literal_tree(actual,expected,values):continue
            for name,value in values.items():
                new,count=replaced(actual,name,value)
                if count and _same_literal_tree(new,expected,values):proof[name].append(rid)
        except (ProgramError,ValueError,TypeError,KeyError,IndexError,ArithmeticError):continue
    return dict(proof)


def _canonical_parameter_sources(parameters,obligations,*,catalog=None,literal_citations=None):
    """Repair locator/envelope spellings only with verified original evidence.

    Models commonly put a value next to source or cite file/where instead
    of block. Preserve the proposed value and exact real clause/coordinate;
    do not accept a guessed value, a conflicting locator, or choose between
    indistinguishable real policies by matching their numbers.
    """
    if not isinstance(parameters,dict):return []
    changes=[];literal_citations=literal_citations or {}
    from bonus_agent.adaptive_sources import read_literal,convert_value
    for name,p in parameters.items():
        if not isinstance(p,dict) or not isinstance(p.get('source'),dict):continue
        if 'type' in p and ('kind' not in p or p['kind']==p['type']):
            p['kind']=p.pop('type')
        src=p['source'];rid=src.get('block')
        # A model may quote the actual clause ID it was shown rather than
        # the document-unit ID. Only map a real ledger clause to its exact
        # original source; the source reader still verifies the quotation.
        if isinstance(rid,str) and rid in obligations:src['block']=obligations[rid]['unit']
        if catalog is None:continue
        before=deepcopy(p);outer=p.get('value');inner=src.get('value');value=inner if inner is not None else outer
        if outer is not None and inner is not None and normalized(outer)!=normalized(inner):
            try:consistent=to_decimal(outer)==to_decimal(inner)
            except (ValueError,TypeError,ArithmeticError):consistent=False
            if not consistent:continue
        opts={'kind':p.get('kind'),'unit':p.get('unit'),'nullable':False}
        if 'table' in src or 'sheet' in src:
            if value is None:continue
            proposed={k:v for k,v in src.items() if k!='value'}
            try:
                actual,loc=read_literal(catalog,proposed)
                if convert_value(actual,opts,location=loc)!=convert_value(value,opts,location=loc):continue
            except (ProgramError,ValueError,TypeError):continue
            p['source']=proposed;p.pop('value',None)
        elif value is not None:
            # Only use the user's actual cited rule/physical file location.
            # An invalid explicit block is not silently replaced by a
            # different source that happens to contain the same number.
            invalid_block=bool(src.get('block') and src['block'] not in catalog.blocks)
            exact_literals=[obligations[r] for r in literal_citations.get(name,[]) if r in obligations]
            if invalid_block and not exact_literals:continue
            cited=[obligations[r] for r in p.get('rules',[]) if r in obligations]
            if exact_literals:
                cited.extend(x for x in exact_literals if x not in cited)
            if invalid_block and exact_literals:
                # A source ID echoed from the parameter name is not an
                # actual locator. The exact ORIGINAL formula that uses this
                # literal is evidence; don't search unrelated numeric rows.
                cited=exact_literals
            ids={c['unit'] for c in cited if c['unit'] in catalog.blocks}
            if src.get('block') and not invalid_block:ids={src['block']}
            elif src.get('file') and src.get('where') is not None:
                located={sid for sid,x in catalog.blocks.items() if normalized(x['file'])==normalized(src['file']) and str(x['where'])==str(src['where'])}
                ids=ids&located if ids else located
            candidates=[]
            for sid in sorted(ids):
                raw=catalog.blocks[sid]
                if src.get('file') and normalized(src['file'])!=normalized(raw['file']) or src.get('where') is not None and str(src['where'])!=str(raw['where']):continue
                quotes=[src['quote']] if isinstance(src.get('quote'),str) and src['quote'].strip() else []
                # Recover the actual cited clause if the model echoed a
                # paraphrased locator or a phrase without the literal token.
                quotes.extend(c['quote'] for c in cited if c['unit']==sid)
                for quote in dict.fromkeys(quotes):
                    candidate={'block':sid,'quote':quote,'value':value}
                    try:read_literal(catalog,candidate)
                    except (ProgramError,ValueError,TypeError):continue
                    candidates.append(candidate);break
            if len(candidates)!=1 and not (invalid_block and exact_literals and candidates):continue
            p['source']=candidates[0];p.pop('value',None)
            if exact_literals:p['rules']=list(dict.fromkeys(p.get('rules',[])+literal_citations[name]))
        if before!=p:changes.append({'parameter':name,'from':before['source'],'to':p['source'],'value_preserved':True})
    return changes


def namespace_local_parameter_collisions(fragment,available):
    """Names are per candidate, actual sources are not interchangeable.

    A model can call an unrelated original parameter 'p_zero' or 'rate'
    in several groups. Preserve the chosen local declaration and all its
    source evidence, give it a deterministic unique ID, and rewrite only
    its actual local references. Never merge parameters just because
    today's numeric values coincide, or modify an approved dependency.
    """
    maps={};changes=[]
    for section in ('parameters','schedules'):
        local=fragment.get(section,{});existing=available.get(section,{})
        if not isinstance(local,dict) or not isinstance(existing,dict):continue
        used=set(local)|set(existing);renamed={}
        for name in sorted(set(local)&set(existing)):
            spec=local[name];new=f'{name}__{fingerprint({"section":section,"name":name,"source_contract":spec})[:12]}'
            while new in used:new+='_'
            used.add(new);renamed[name]=new;local[new]=local.pop(name)
            changes.append({'section':section,'local_id':name,'actual_scoped_id':new,'source_preserved':spec.get('source',spec.get('layout')) if isinstance(spec,dict) else None})
        maps[section]=renamed
    if not changes:return []
    def rewrite(x):
        if isinstance(x,dict):
            if set(x)=={'param'} and isinstance(x['param'],str):return {'param':maps['parameters'].get(x['param'],x['param'])}
            if set(x)=={'tier'} and isinstance(x['tier'],dict):
                t={k:rewrite(v) for k,v in x['tier'].items()}
                if isinstance(t.get('schedule'),str):t['schedule']=maps['schedules'].get(t['schedule'],t['schedule'])
                for case in t.get('cases',[]):
                    if isinstance(case,dict) and isinstance(case.get('schedule'),str):case['schedule']=maps['schedules'].get(case['schedule'],case['schedule'])
                return {'tier':t}
            return {k:rewrite(v) for k,v in x.items()}
        if isinstance(x,list):return [rewrite(v) for v in x]
        return x
    # Parameter scope is not a project-group-only feature. Roster role
    # expressions and a nested independent employee DAG use the identical
    # naming contract, including actual formula bindings and checks.
    for key in ('metrics','checks','formula_bindings','roles','program'):
        if key in fragment:fragment[key]=rewrite(fragment[key])
    return changes


def canonical_person_candidate(v,data,obligations,period,*,catalog=None):
    """Use the same exact expression/source protocol in the personnel DAG."""
    contract(v,required=('program','identity_key','name_metric','attributed_metric','contribution_amount','rules','parameters','schedules','formula_bindings'),label='人员层指标',owner='roster')
    canonical_program(v['program'],period)
    v['formula_bindings']=_typed_formula_bindings(v['formula_bindings'],obligations,'roster')
    _canonical_parameter_sources(v['parameters'],obligations,catalog=catalog)
    program=v['program'];pscope={'datasets':data,'population':program['population']};attrs=source_attributes(pscope)
    bindings=deepcopy(v['formula_bindings'])
    for b in bindings.values():
        if isinstance(b,dict) and isinstance(b.get('target'),str) and b['target'].startswith('person:'):b['target']=b['target'][7:]
    local={'metrics':program['metrics'],'checks':program.get('checks',[]),'formula_bindings':bindings,'parameters':v['parameters']}
    for ident in set(attrs)&set(local['metrics']):
        expr=local['metrics'][ident].get('expr')
        if expr!=attrs[ident]['expr'] and _project_source_expr(expr,pscope,attrs)!={'ref':ident}:raise ProgramError('人员指标ID与程序保留的实际底层属性冲突',owner='roster')
        local['metrics'].pop(ident)
    bind_formula_atoms(local,attrs,pscope,obligations,'roster',period,catalog=catalog)
    used=_metric_refs([m['expr'] for m in local['metrics'].values()]+[c['expr'] for c in local['checks']])
    used.update([v['name_metric'],v['attributed_metric'],*(program['funding'][k] for k in ('total','payable','alloc')),*program['funding']['destinations']])
    for ident in sorted(used&set(attrs)):
        m=deepcopy(attrs[ident]);m['owner']='roster';m['label']='原始字段：'+m['label'];local['metrics'][ident]=m
    for b in bindings.values():
        if isinstance(b,dict) and isinstance(b.get('target'),str) and b['target'] in local['metrics']:b['target']='person:'+b['target']
    v['formula_bindings']=bindings
    for m in program['metrics'].values():m['owner']='roster'
    for check in program.get('checks',[]):check['owner']='roster'
    return v


def direct_funding_contract(phase_rules,obligations,combined):
    """Resolve a proven one-owner, no-pool handoff without inventing deductions.

    This optimization is deliberately narrow: an explicitly direct assignment,
    no primary deduction policy, exactly one terminal literal money formula,
    and no unconnected primary numeric metric. Otherwise the normal model
    selection/review is required. Personnel arithmetic still awaits approval.
    """
    if phase_rules:return None
    primary={rid:r for rid,r in obligations.items() if r['phase'] in METRIC_PHASES}
    if any(re.search(r'暂扣|扣减|冻结|抵扣|预发|留存|扣款|计税',r['quote']) for r in primary.values()):return None
    assignment={rid:r for rid,r in obligations.items() if r['phase']=='roster' and r.get('operation')=='assignment'}
    direct=[]
    for rid,r in assignment.items():
        quote=normalized(r['quote'])
        single=re.search(r'每(?:笔|个|项|单|件|张)?[^,，。；;]{0,16}?(?:仅|只)(?:归属于?|对应|分配给)(?:一名|一个|一位|单一|唯一)(?:员工|人员|收款人|业务员|销售员|责任人)',quote)
        no_pool=re.search(r'不(?:设|设置|使用|进行|采用)[^,，。；;]{0,20}(?:奖金池|奖励池|权重分配|人员分摊|角色分配)',quote)
        if single and no_pool:direct.append(rid)
    if not direct:return None
    metrics=combined['metrics'];bindings={rid:b for rid,b in combined['formula_bindings'].items() if rid in primary and primary[rid].get('formula') and b.get('target') in metrics}
    targets={b['target'] for b in bindings.values()}
    def dependencies(mid):
        found=set();todo=[mid]
        while todo:
            m=todo.pop()
            if m in found or m not in metrics:continue
            found.add(m);todo.extend(_metric_refs(metrics[m]['expr']))
        return found
    terminal=[m for m in targets if not any(m in dependencies(other) for other in targets if other!=m)]
    if len(terminal)!=1:return None
    metric=terminal[0];deps=dependencies(metric)
    if any(k not in deps and v.get('owner') in METRIC_PHASES and v.get('type') not in ('text','date','bool') for k,v in metrics.items()):return None
    formula_rules=[rid for rid,b in bindings.items() if b['target']==metric]
    lhs=[]
    for rid in formula_rules:
        left=normalized(primary[rid]['quote']).split('=',1)[0]
        label=re.split(r'[。；;，,|：:]',left)[-1]
        if re.search(r'奖金|提成|佣金|奖励金额|报酬|应发金额|结算金额',label):lhs.append(label)
    if not lhs or len(set(lhs))!=1:return None
    expr=metrics[metric]['expr'];digits=None
    if isinstance(expr,dict) and expr.get('op')=='round' and isinstance(expr.get('args'),list) and len(expr['args'])==2:
        raw=expr['args'][1]
        if isinstance(raw,dict) and set(raw)=={'num'}:raw=raw['num']
        try:
            value=to_decimal(raw)
            if value==int(value) and 0<=int(value)<=8:digits=int(value)
        except (ValueError,TypeError,ArithmeticError):pass
    if digits is None:return None
    # Explicit final-display precision is separate from the primary formula.
    display=[];cn={'零':0,'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8}
    for rid,r in obligations.items():
        for hit in re.finditer(r'(?:最终|汇总|合计)金额(?:统一)?(?:显示|保留)([0-8零一二两三四五六七八])位小数',normalized(r['quote'])):
            display.append((rid,cn[hit[1]] if hit[1] in cn else int(hit[1])))
    if display and len({n for _,n in display})!=1:return None
    if display:digits=display[0][1]
    ids=list(dict.fromkeys([*formula_rules,*direct,*(rid for rid,_ in display)]));label=lhs[0]
    funding={'total':metric,'payable':metric,'alloc':metric,'destinations':{},'labels':{'total':label+'总额','alloc':label+'待归属金额'},'summary_digits':digits,'rules':ids}
    return funding,{'terminal_formula':metric,'dependencies':sorted(deps),'direct_assignment_rules':direct,'formula_rules':formula_rules,'source_quotes':{rid:obligations[rid]['quote'] for rid in ids}}


def source_direct_attribution(catalog,saved,obligations,units):
    """Prove a one-row, one-recipient handoff independently of clause splits.

    A funding compiler receipt is not evidence that an employee owns an
    order. Require the actual single-recipient/no-weight source statement,
    actual identity heading, and a uniquely keyed physical primary dataset.
    Other attribution situations retain the normal model binding path.
    """
    assignment={rid:r for rid,r in obligations.items() if r['phase']=='roster' and r.get('operation')=='assignment'}
    if not assignment or len({r['unit'] for r in assignment.values()})!=1:return None
    uid=next(iter(assignment.values()))['unit'];unit=units[uid];q=normalized(unit.get('active_text',unit['text']))
    if unit.get('superseded_entirely') or re.search(r'例外|除外|特殊.{0,12}(?:分配|归属)|未确定|是否',q):return None
    person=r'(?:员工|人员|个人|收款人|业务员|销售员|责任人)'
    single=re.search(r'(?:^|[。；;,])(?P<text>每(?:笔|个|项|单|件)(?:订单|项目|合同|交易|工单|记录)(?:只|仅)(?:归属于?|对应|分配给)(?:一名|一个|一位|单一|唯一)'+person+r')(?=[。；;,]|$)',q)
    no_weight=re.search(r'(?:^|[。；;,])(?P<text>不(?:设|设置|使用|进行|采用)(?:项目|订单|合同|交易|人员之间的|员工之间的|人员间的|员工间的)?(?:奖金池|奖励池|权重分配|人员分摊|角色分配))(?=[。；;,]|$)',q)
    identity=re.search(r'(?:^|[。；;,])(?P<text>(?:再)?按(?P<field>[\u3400-\u9fffA-Za-z_]{1,24}(?:编号|编码|ID|工号))汇总到(?:人员|员工|个人)层(?:发放|核算|计算|结算))(?=[。；;,]|$)',q)
    if not single or not no_weight or not identity:return None
    # Every actual assignment clause must describe this same direct handoff;
    # never discard an additional role, recipient exception or formula.
    allowed_spans=[single['text'],no_weight['text']]
    no_weights=re.findall(r'(?:^|[。；;,])(?:不(?:设|设置|使用|进行|采用)(?:项目|订单|合同|交易|人员之间的|员工之间的|人员间的|员工间的)?(?:奖金池|奖励池|权重分配|人员分摊|角色分配))(?=[。；;,]|$)',q)
    allowed_spans.extend(x.strip('。；;,') for x in no_weights)
    allowed_spans.append(identity['text'])
    for r in assignment.values():
        fragments=[x for x in re.split(r'[。；;,]',normalized(r['quote'])) if x]
        if not fragments or not all(x in allowed_spans for x in fragments):return None
    # Keep all three actual directives in the current executable source.
    unit_obligations={rid:r for rid,r in obligations.items() if r['unit']==uid}
    for span in (single['text'],no_weight['text'],identity['text']):
        if not any(span in normalized(r['quote']) for r in unit_obligations.values()):return None
    source=saved['parts']['scope_mapping'];pop=source['population'];did=pop['dataset'];ds=source['datasets'][did]
    if ds['grain']['kind']!='unique' or set(ds['grain']['keys'])!=set(pop['keys']) or ds['grain']['duplicates']!='error':return None
    choices={};heading=identity['field']
    for field,spec in ds['fields'].items():
        if spec['kind'] not in ('id','text') or spec['nullable']:continue
        actual=[]
        for src in ds['sources']:
            col=src['columns'].get(field)
            if isinstance(col,dict):col=col['column']
            if not col:break
            sh=catalog.sheets[src['sheet']];h=src['header_row'];label=normalized(sh.header_label(src,column_index_from_string(col),verify=True))
            if label!=heading:break
            actual.append({'sheet':sh.id,'file':sh.file,'name':sh.name,'column':col,'header_row':h,'heading':label})
        if len(actual)==len(ds['sources']):choices[field]=actual
    if len(choices)!=1:return None
    field,physical=next(iter(choices.items()))
    return {'unit':uid,'source':{'file':unit['file'],'where':unit['where']},'single_recipient':single['text'],'no_weight':no_weight['text'],
        'identity_statement':identity['text'],'identity_heading':heading,'dataset':did,'identity_field':field,'physical_columns':physical,
        'primary_keys':pop['keys'],'assignment_rules':list(assignment)}


def proven_direct_roster(proof,basis):
    ids=proof['assignment_rules'];identity=proof['identity_field']
    role={'label':'直接归属','rate':1,'rules':ids,'recipients':{'kind':'columns','dataset':proof['dataset'],
        'match':{k:{'key':k} for k in proof['primary_keys']},'pairs':[{'name':identity,'id':identity}],
        'missing_share':'single','default_share':1,'missing':'error','duplicates':'error','rules':ids}}
    return {'roles':{'source_direct_recipient':role},'rounding':{'when':'none','digits':basis['funding']['summary_digits'],'rules':[]},
        'rules':ids,'parameters':{},'schedules':{},'formula_bindings':{},'distribution_kind':'direct','person_program_required':True}


def _source_context(catalog,units,clauses):
    selected={v['unit']:units[v['unit']] for v in clauses.values()}
    tids={u['table'] for u in selected.values() if 'table' in u}
    # The exact text unit/page that defines a rate may be next to the native
    # table. Retrieve all referenced page tables, not a fixed title keyword.
    for u in selected.values():
        hit=re.search(r'第(\d+)页',u['where'])
        if hit:tids.update(t.id for t in catalog.tables.values() if t.file==u['file'] and t.page==int(hit[1]))
    cells=[]
    for uid,u in selected.items():
        m=re.fullmatch(r'(S\d+)R(\d+)',uid)
        if m:
            s=catalog.sheets[m[1]];row=int(m[2]);cells.append({'sheet':s.id,'row':row,'cells':{get_column_letter(i):str(s.preview_cell(row,i)) if s.preview_cell(row,i) is not None else '' for i in range(1,len(s.rows[row-1])+1)}})
            tids.update(t.id for t in catalog.tables.values() if t.file==s.file and t.sheet_name==s.name)
    return {'rules':clauses,'original_units':selected,'parameter_tables':[catalog.table(t).profile() for t in sorted(tids)],'rule_sheet_cells':cells}


def _probe_plan(population,fragment):
    # Only a local, unpublished probe to validate the completed metric prefix.
    # The actual final funding contract is never supplied by this placeholder.
    from bonus_core.engine.adaptive import validation_program_plan
    return validation_program_plan(population,fragment['metrics'],fragment['checks'])


def _compile_prefix(catalog,datasets,population,fragment,period,*,calculate=True,allow_unbound=False,owner='scope_mapping'):
    inputs=compile_inputs(catalog,datasets,fragment['parameters'],fragment['schedules'],period=period,allow_unbound=allow_unbound,owner=owner)
    program=CalculationProgram(inputs,_probe_plan(population,fragment),period)
    if calculate:program.basis()
    return program


def apply_literal_source_exclusions(catalog,scope,rules):
    """Compile explicit quoted column/value exclusions from actual rules.

    The scope compiler owns physical row selection; a model cannot turn an
    exact text marker into an inferred numeric status or omit a confirmed
    exclusion on one of several sources.
    """
    pop=scope['population'];ds=scope['datasets'].get(pop['dataset'],{})
    applied=[]
    pattern=r'「([^」]+)」列(?:值)?(?:为|等于|标记为)「([^」]+)」[^。；;]{0,80}?(?:不参与(?:核算|计算|统计)|不纳入(?:核算|计算|统计)|均排除|全部排除)'
    for rid,rule in rules.items():
        quote=rule['quote']
        if rule.get('phase')!='scope_mapping' or re.search(r'例如|示例|是否|待确认',quote):continue
        for m in re.finditer(pattern,quote):
            heading,value=m[1].strip(),m[2].strip();found=[]
            for src in ds.get('sources',[]):
                sheet=catalog.sheet(src);h=src['header_row']
                if type(h) is not int or not 1<=h<=len(sheet.rows):continue
                cols=[get_column_letter(i) for i,v in enumerate(sheet.header_values(src),1) if v is not None and normalized(v)==normalized(heading)]
                for col in cols:
                    found.append(f'{sheet.id}!{col}{h}')
                    skips=src.setdefault('skip',[])
                    old=next((item for item in skips if item.get('column')==col and value in item.get('values',[])),None)
                    if old is None:skips.append({'column':col,'values':[value],'reason':quote,'rules':[rid]})
                    else:old['rules']=list(dict.fromkeys(old.get('rules',[])+[rid]))
            if not found:raise ProgramError(f'原文明确要求按「{heading}」列的「{value}」标记排除，但主数据源没有实际同名物理列',owner='scope_mapping',kind='binding',rules=[rid],details={'actual_rule':quote})
            applied.append(rid)
    pop['rules']=list(dict.fromkeys(pop['rules']+applied))
    return applied


def validate_primary_source_month_partitions(catalog,scope,obligations):
    """Check literal source-file month partitions on all actual physical rows.

    The check is on source provenance, not a project-level field expression.
    Legitimate population markers still exclude rows later; those raw rows
    also participate in checking the original files' declared month ranges.
    """
    rules={rid:p for rid,r in obligations.items() if (p:=explicit_primary_month_partitions(r['quote'])) and not r.get('formula')}
    if not rules:return {}
    pop=scope['population'];name=pop['dataset'];ds=scope['datasets'][name]
    months=[k for k in pop.get('keys',[]) if ds['fields'].get(k,{}).get('kind')=='month']
    if not months:months=[k for k,v in ds['fields'].items() if v.get('kind')=='month']
    if len(months)!=1:raise ProgramError('原文明确文件月段互斥，需要一个实际物理月份字段；不能用项目金额或文件名代替',owner='scope_mapping',kind='binding',rules=list(rules))
    field=months[0];by_sheet=defaultdict(list)
    for src in ds['sources']:by_sheet[src['sheet']].append(src)
    files=defaultdict(lambda:{'months':set(),'rows':0,'sheets':[]})
    for sid,sources in by_sheet.items():
        sheet=catalog.sheets[sid];columns={v if isinstance(v,str) else v.get('column') if isinstance(v,dict) else None for src in sources for v in [src.get('columns',{}).get(field)]}
        if len(columns)!=1 or None in columns:raise ProgramError(f'{sheet.file}/{sheet.name} 的实际月份列未唯一绑定，无法验证明示的文件月段',owner='scope_mapping',kind='binding',dataset=name,rules=list(rules))
        col=column_index_from_string(next(iter(columns)));headers={src['header_row'] for src in sources};actual=files[sheet.file];actual['sheets'].append(sid)
        for n in range(min(headers)+1,len(sheet.rows)+1):
            if n in headers or all(v in (None,'') for v in sheet.rows[n-1]):continue
            where=f'{sheet.file}/{sheet.name}!{get_column_letter(col)}{n}'
            value=convert_value(sheet.literal(n,col),ds['fields'][field],location=where)
            if not isinstance(value,str) or not re.fullmatch(r'\d{4}(?:0[1-9]|1[0-2])',value):raise ProgramError('文件月段检查需要真实年月值',owner='scope_mapping',kind='data',location=where,rules=list(rules))
            actual['months'].add(value);actual['rows']+=1
    result={}
    for rid,declared in rules.items():
        assignments={};observed={};used=set()
        for file,actual in files.items():
            values=actual['months'];numbers={int(v[-2:]) for v in values};matches=[i for i,p in enumerate(declared) if numbers and numbers<=set(p)]
            overlaps={v:observed[v] for v in values if v in observed}
            if len(matches)!=1 or matches[0] in used or overlaps:
                raise ProgramError(f'{file} 实际月份 {sorted(values)} 不满足原文明示互斥文件月段 {declared}',owner='scope_mapping',kind='data',dataset=name,rules=[rid],details={'file':file,'actual_months':sorted(values),'matching_partitions':matches,'actual_overlaps':overlaps,'declared_partitions':declared})
            used.add(matches[0]);observed.update({v:file for v in values});assignments[file]={'months':sorted(values),'raw_rows':actual['rows'],'sheets':actual['sheets'],'declared_months':declared[matches[0]]}
        if len(used)!=len(declared):raise ProgramError('原文明示的文件月段没有全部物理来源对应',owner='scope_mapping',kind='coverage',dataset=name,rules=[rid],details={'declared_partitions':declared,'actual_files':assignments})
        result[rid]={'field':field,'dataset':name,'declared_partitions':declared,'actual_files':assignments,'quote':obligations[rid]['quote']}
    return result


def normalize_full_period_population(scope,rules,period):
    """A selected multi-month period is not an alias for its final month.

    Repair only the exact wrong relative-month comparison on the physical
    primary month, with an actual full-period source witness. Never widen a
    real 'last month only' business filter or guess a missing time policy.
    """
    window=Period.parse(period);population=scope['population']
    if window is None or window.months<=1:return []
    if not isinstance(population,dict) or 'where' not in population or not isinstance(population.get('keys'),list):return []
    fields=scope['datasets'].get(population.get('dataset'),{}).get('fields',{})
    month_keys=[k for k in population['keys'] if fields.get(k,{}).get('kind')=='month']
    if len(month_keys)!=1:return []
    field=month_keys[0];old={'op':'eq','args':[{'field':field},{'period':'month'}]};guard={'op':'in_period','args':[{'field':field}]}
    reverse={'op':'eq','args':list(reversed(old['args']))}
    def wrong_terms(node):
        if node==old or node==reverse:return True
        return isinstance(node,dict) and node.get('op')=='and' and isinstance(node.get('args'),list) and any(wrong_terms(x) for x in node['args'])
    if not wrong_terms(population['where']):return []
    full={};last={}
    for rid,r in rules.items():
        quote=r.get('quote','');q=normalized(quote)
        if (re.search(r'(?:仅|只)(?:在)?(?:本|本次|当前|所选|整个)核算(?:期间|期)(?:内|的)?[^。；;]{0,25}(?:交易|订单|项目|记录|明细|业务)[^。；;]{0,20}(?:参与|纳入|计入|核算)',q)
                or re.search(r'(?:本次|整个|所选|完整)核算(?:期间|期)(?:内|的)?(?:全部|所有|全量)[^。；;]{0,22}(?:交易|订单|项目|记录|明细|业务)',q)):
            full[rid]=quote
        if re.search(r'(?:仅|只)(?:计入|核算|纳入|保留|计算|取)?(?:核算期间的?|本期的?)?(?:最后(?:一个)?月|末月|期末月份|核算期末月)',q):last[rid]=quote
    if last and not full:return []
    if not full or last:
        raise ProgramError(f'本案实际选择多个核算月份 {window.label}，但主集合按最后一个月 {window.end:%Y%m} 过滤，其他月份会被遗漏。需要用实际制度确认是完整所选期间还是明确只计算末月。',owner='scope_mapping',kind='coverage',rules=list(full)+list(last),
            details={'failure_code':'population_period_scope','actual_period':window.label,'last_month':window.end.strftime('%Y%m'),'actual_expression':population['where'],
                     'required_full_period_witness':full,'explicit_last_month_witness':last,'month_field':field})
    def replace(node):
        if node==old or node==reverse:return deepcopy(guard)
        if isinstance(node,dict) and node.get('op')=='and' and isinstance(node.get('args'),list):
            args=[]
            for v in node['args']:
                item=replace(v)
                if item not in args:args.append(item)
            return args[0] if len(args)==1 else {'op':'and','args':args}
        return node
    population['where']=replace(population['where'])
    population['rules']=list(dict.fromkeys(population['rules']+list(full)))
    return [{'actual_period':window.label,'old_predicate':old,'correct_predicate':guard,'source_rules':full}]


def validate_explicit_zero_exclusion(catalog,scope,rules,program):
    """Check explicit zero-only exclusions using source labels and actual DSL.

    A sign-sensitive expression (e.g. x != abs(x)) is not equivalent to the
    literal instruction x != 0. Other actual source restrictions remain
    permitted; only isolated predicates on the stated field are probed.
    """
    pop=scope['population'];ds=scope['datasets'][pop['dataset']]
    labels=defaultdict(set)
    for src in ds['sources']:
        sheet=catalog.sheet(src);h=src['header_row']
        for field,binding in src['columns'].items():
            if ds['fields'][field]['kind'] not in ('number','money','ratio'):continue
            col=binding['column'] if isinstance(binding,dict) else binding
            heading=normalized(sheet.header_label(src,column_index_from_string(col),verify=True))
            labels[field].update([heading,re.sub(r'\([^)]*\)$','',heading)])
    def field_refs(expr):
        if isinstance(expr,dict):
            if set(expr)=={'field'}:return {expr['field']}
            return set().union(*(field_refs(x) for x in expr.values()))
        if isinstance(expr,list):return set().union(*(field_refs(x) for x in expr))
        return set()
    def conjuncts(expr):
        if isinstance(expr,dict) and expr.get('op')=='and':return [x for a in expr.get('args',[]) for x in conjuncts(a)]
        return [expr]
    for field,headings in labels.items():
        zero_rules=[]
        for rid,r in rules.items():
            raw=normalized(r['quote'])
            if any(h and re.search(re.escape(h)+r'(?:为|等于|=)0(?:元)?[^。；;]{0,80}(?:不计算|不参与|不计入|不纳入|排除|剔除)',raw) for h in headings):zero_rules.append(rid)
        if not zero_rules:continue
        selected=program._population_rows
        bad=next((row for row in selected if row.values.get(field)==0),None)
        if bad:raise ProgramError(f'原文明确零值不参与，但实际主集合保留 {field}=0',owner='scope_mapping',kind='coverage',location=bad.source,rules=zero_rules)
        # If another original rule explicitly restricts the same amount's
        # sign or threshold, do not equate the entire amount filter to !=0.
        more=any(any(h and h in normalized(r['quote']) for h in headings) and re.search(r'大于|小于|超过|少于|正数|负数|正值|负值|为正|为负|[<>≥≤]',r['quote']) and re.search(r'只|仅|排除|不参与|不计算|剔除',r['quote']) for r in rules.values())
        isolated=[x for x in conjuncts(pop['where']) if field_refs(x)=={field}]
        if not isolated or more:continue
        probes=[-1,0,1]
        for value in probes:
            actual=all(program._bool(program.eval(x,Context(row=Record({field:to_decimal(value)},'原文零值规则反例')))) for x in isolated)
            if actual!=(value!=0):
                raise ProgramError(f'原文该字段仅明确排除0，但当前独立字段筛选在 {field}={value} 时结果为 {actual}，不等价于非零；其他条件应按各自真实条款另行筛选',owner='scope_mapping',kind='coverage',rules=zero_rules,details={'field':field,'test_value':value,'expected':value!=0,'actual':actual,'actual_predicates':isolated})


def normalize_primary_key_occurrences(catalog,scope,obligations):
    """Apply an explicit source declaration of which repeated header is used.

    A numbered business alias alone does NOT authorize a physical occurrence.
    Require both the actual primary-key rule and an unambiguous original
    declaration of its first/last/nth column. Preserve the other physical
    column rather than letting a review silently exchange its meaning.
    """
    pop=scope.get('population',{});data=scope.get('datasets',{}).get(pop.get('dataset'),{});keys=pop.get('keys',[])
    fields=data.get('fields',{});changes=[]
    if not isinstance(keys,list) or not isinstance(fields,dict) or not isinstance(data.get('sources'),list):return changes
    key_rules={rid:normalized(r['quote']) for rid,r in obligations.items() if r['phase'] in PHASES[:2] and
               re.search(r'主键|唯一键|组合键|项目编号|组合绑定|归类项目|归为(?:一个|同一)(?:项目|订单|合同|对象)|(?:字段|列)条件相同.{0,15}项目',r['quote'])}
    if not key_rules:return changes
    quotes={rid:normalized(r['quote']) for rid,r in obligations.items() if r.get('kind')!='output'}
    def column(binding):return binding.get('column') if isinstance(binding,dict) else binding
    def replace(binding,physical):return {**binding,'column':physical} if isinstance(binding,dict) else physical
    for src in data.get('sources',[]):
        if not isinstance(src,dict) or not isinstance(src.get('columns'),dict):continue
        sheet=catalog.sheet(src);h=src.get('header_row')
        if type(h) is not int or not 1<=h<=len(sheet.rows):continue
        head=[normalized(x) if x is not None else '' for x in sheet.header_values(src)]
        for label in sorted(set(head)-{''}):
            actual=[get_column_letter(i+1) for i,x in enumerate(head) if x==label]
            if len(actual)<2:continue
            declared=[]
            for no in range(1,len(actual)+1):
                alias=label+str(no);key_ids=[rid for rid,q in key_rules.items() if re.search(re.escape(alias)+r'(?!\d)',q)]
                if not key_ids:continue
                positions=defaultdict(list)
                for rid,q in quotes.items():
                    for segment in re.split(r'[。；;,，]',q):
                        if re.search(r'示例|例如|假设|不得|不应|未确认',segment):continue
                        m=re.search(re.escape(alias)+r'[」”"』]?(?:对应|指|取|采用|使用)(后一个|最后一个|前一个|第([1-9]\d*|[一二三四五六七八九])个?)[^。；;,，]{0,18}列',segment)
                        if not m:continue
                        ordinal=m[1];pos=None
                        if ordinal=='最后一个' or ordinal=='后一个' and len(actual)==2:pos=len(actual)
                        elif ordinal=='前一个' and len(actual)==2:pos=1
                        elif m[2]:pos=int(m[2]) if m[2].isdigit() else '一二三四五六七八九'.index(m[2])+1
                        if pos is not None:positions[pos].append(rid)
                if len(positions)==1:
                    pos,ids=next(iter(positions.items()))
                    if 1<=pos<=len(actual):declared.append((alias,actual[pos-1],key_ids+ids))
            if len(declared)!=1:continue  # Multiple key occurrences need explicit separate semantic bindings.
            alias,expected,rids=declared[0];cols=src['columns']
            targets=[f for f in keys if f in cols and column(cols[f]) in actual]
            if len(targets)!=1:continue
            target=targets[0];old=column(cols[target])
            if old==expected:continue
            other=[f for f,v in cols.items() if f not in keys and column(v)==expected]
            location=f'{sheet.file}/{sheet.name}!{expected}{h}'
            if len(other)!=1 or fields.get(target,{}).get('kind') not in ('text','id') or fields.get(other[0],{}).get('kind') not in ('text','id'):
                raise ProgramError(f'原文明确主键「{alias}」应对应实际 {expected} 列，而当前用了 {old} 列；须按原文绑定并保留两列实际内容',owner='scope_mapping',kind='binding',location=location,rules=list(dict.fromkeys(rids)))
            spare=other[0];cols[target]=replace(cols[target],expected);cols[spare]=replace(cols[spare],old)
            changes.append({'field':target,'preserved_field':spare,'old_column':old,'new_column':expected,'location':location,'rules':list(dict.fromkeys(rids))})
    return changes


def explicit_reference_pairs(catalog,scope,reference,obligations):
    """Resolve literal A-with-B joins against actual physical header aliases.

    Duplicate headings retain their physical occurrence number; an original
    rule referring to a second occurrence does not mean a similarly named
    legal-name field. No semantic field name invented by a model is evidence.
    """
    def aliases(ds):
        result=defaultdict(set)
        for src in ds.get('sources',[]):
            sheet=catalog.sheet(src);h=src['header_row']
            headings=[normalized(x) if x is not None else '' for x in sheet.header_values(src)]
            for field,binding in src['columns'].items():
                col=binding['column'] if isinstance(binding,dict) else binding
                i=column_index_from_string(col)-1
                if i>=len(headings):
                    raise ProgramError(f'{sheet.id}.{field}：{col}{h} 超出实际表头范围，请从原表核对列号。',owner='reference_mapping',kind='binding',location=f'{sheet.file}/{sheet.name}!{col}{h}')
                label=headings[i]
                if not label:continue
                result[field].add(label+str(headings[:i+1].count(label)) if headings.count(label)>1 else label)
        return result
    main=scope['population']['dataset'];target_aliases=aliases(scope['datasets'][main]);found={}
    for name,ds in reference['datasets'].items():
        own=aliases(ds)
        for i,rel in enumerate(ds.get('relationships',[])):
            if rel.get('target')!=main:continue
            for field in rel['fields']:
                matches=defaultdict(list)
                for rid in rel.get('rules',[]):
                    if rid not in obligations:continue
                    quote=obligations[rid]['quote'];text=normalized(quote)
                    if not re.search(r'对应|匹配|关联',quote):continue
                    for a in own.get(field,[]):
                        for target,labels in target_aliases.items():
                            for b in labels:
                                if a==b:continue
                                if any(a+j+b in text or b+j+a in text for j in ('与','和','匹配','对应')):
                                    matches[target].append({'rule':rid,'quote':quote,'source_heading':a,'target_heading':b})
                if len(matches)>1:raise ProgramError(f'{name}.{field} 的原文精确配对指向多个真实主字段，需核对实际规则',owner='reference_mapping',kind='binding',dataset=name,details={'candidates':dict(matches)})
                if matches:
                    target,evidence=next(iter(matches.items()));found[(name,i,field)]={'target_field':target,'evidence':evidence}
    return found


def normalize_reference_relationships(scope,reference,obligations,*,catalog=None):
    """Keep real association keys without inventing mandatory reverse FKs.

    A policy explicitly permitting reference-only records means a lookup
    record may match zero or many original detail rows. Forward integrity
    checks for actual business objects, and explicit required FKs, are not
    relaxed. The downstream per-object metric still performs its own lookup.
    """
    closure=primary_population_invariants(obligations)
    main=scope['population']['dataset'];changes=[]
    pairs=explicit_reference_pairs(catalog,scope,reference,obligations) if catalog is not None else {}
    if catalog is not None:
        for rid,r in obligations.items():
            if r.get('phase')!='coefficient_policy' or r.get('formula') or not (definition:=_group_budget_definition(r['quote'])):continue
            supported=[(name,ds,derived) for name,ds in reference['datasets'].items()
                       if (derived:=_explicit_group_budget_relation(catalog,scope,ds,definition[1],rid))]
            if len(supported)!=1:continue  # Multiple real sources require a genuine binding decision.
            name,ds,derived=supported[0];mapping=dict(zip(derived['fields'],derived['target_fields']))
            if ds.get('purpose')!='lookup':
                changes.append({'dataset':name,'rule':rid,'old_purpose':ds.get('purpose'),'new_purpose':'lookup','actual_rule':r['quote']})
                ds['purpose']='lookup'
            existing=[(i,rel) for i,rel in enumerate(ds.get('relationships',[])) if rel.get('target')==main and set(rel['fields'])==set(mapping)]
            if len(existing)!=1:continue  # No reverse relation is required to compile the explicit forward lookup.
            i,rel=existing[0]
            for field in rel['fields']:
                exact=pairs.get((name,i,field))
                if exact and exact['target_field']!=mapping[field]:
                    raise ProgramError('两条实际原文对同一预算键给出了不同主字段，需明确适用范围，不可任意覆盖',
                        owner='reference_mapping',kind='binding',dataset=name,rules=[rid],
                        details={'field':field,'previous_explicit_pair':exact,'current_explicit_rule':r['quote'],'current_target':mapping[field]})
            wanted=[mapping[field] for field in rel['fields']]
            if wanted!=rel['target_fields'] or rid not in rel.get('rules',[]):
                changes.append({'dataset':name,'rule':rid,'actual_rule':r['quote'],'old_target_fields':list(rel['target_fields']),
                                'new_target_fields':wanted,'reason':'原文完整预算维度与实际物理唯一键证明正确关联'})
                rel['target_fields']=wanted
                rel['rules']=list(dict.fromkeys([*rel.get('rules',[]),rid]))
    for name,ds in reference['datasets'].items():
        for i,rel in enumerate(ds.get('relationships',[])):
            for n,field in enumerate(rel['fields']):
                exact=pairs.get((name,i,field))
                if exact and rel['target_fields'][n]!=exact['target_field']:
                    changes.append({'dataset':name,'field':field,'old_target':rel['target_fields'][n],**exact})
                    rel['target_fields'][n]=exact['target_field']
            explicit=[obligations[r]['quote'] for r in dict.fromkeys(rel.get('rules',[])+ds.get('rules',[])) if r in obligations]
            mandatory=any(re.search(r'(?:每条|每行|每笔|每个|所有|全部).{0,60}(?:必须|必須|均须|均須|都须|都須|不得缺少).{0,35}(?:匹配|对应|對應|关联|關聯|存在)|(?:每条|每行|所有|全部)(?:参考|辅助|补充).{0,60}(?:必须|均须|都须|不得缺少)',q) for q in explicit)
            # A roster/auxiliary source may be legitimate business data at
            # its own layer while still being a reference *to* the primary
            # population. The model's incidental purpose label cannot turn
            # an explicitly optional reverse match into a mandatory FK.
            cited_reference=any(re.search(r'(?:参考|參考|辅助|輔助|补充|補充)(?:数据|數據|表|资料|資料)',q)
                                and re.search(r'匹配|对应|對應|关联|關聯',q) for q in explicit)
            allowed=bool(closure and (ds.get('purpose')=='lookup' or cited_reference) and rel.get('target')==main and not mandatory)
            if rel.get('cardinality')=='optional_many':
                if not allowed:raise ProgramError(f'{name} 的optional_many关联缺少明确允许参考表存在主对象外记录的原文；不能用可选关联代替必须存在的真实外键',owner='reference_mapping',kind='coverage',rules=rel.get('rules',[]))
                continue
            if not allowed:continue
            changes.append({'dataset':name,'target':main,'old':rel.get('cardinality'),'new':'optional_many','source_rules':closure})
            rel['cardinality']='optional_many'
    return changes


def normalize_unbacked_reference_domains(scope,reference,obligations,*,catalog=None):
    """A typed source field is not an authorization for a guessed domain.

    E.g. a ratio may be negative or greater than 100%. Remove a proposed
    numeric bound ONLY when it is a simple constraint on an identified raw
    field and no applicable original source clause states a numeric limit.
    This is not coverage of an actual business rule: the original binding,
    null policy and downstream calculation must still pass their checks.
    """
    datasets={**scope['datasets'],**reference['datasets']};changes=[]
    def actual_bound(text):
        q=normalized(text)
        return bool(re.search(r'非负|正整数|(?:不得|不允许|禁止|必须|应当|应)(?:为|是)?(?:负数|负值|正数|正值|非负|大于|小于|超过|高于|低于|介于)|'
            r'(?:取值|有效值|合法值|数值|金额|比例|比率|数据)?(?:范围|区间|值域|上限|下限|限值|介于)[^。；;]{0,30}(?:\d|零|百分|负|正|%|[<>])|'
            r'(?:至少|至多|不超过|不得超过|不低于|不高于|不得低于|大于等于|小于等于|大于|小于|必须在|只能在)[^。；;]{0,12}(?:\d|零|百分|%|[<>])|[<>≤≥]=?[-+]?\d',q))
    def field_headers(name,field):
        ds=datasets[name];spec=ds['fields'][field];labels={normalized(field),normalized(spec.get('label',''))}-{''}
        if catalog is not None:labels.update(_physical_field_names(catalog,ds).get(field,[]))
        return labels
    def has_evidence(name,field,extra):
        ds=datasets[name];spec=ds['fields'][field];cited=set(extra)|set(ds.get('rules',[]))|set(ds.get('grain',{}).get('rules',[]))|set(spec.get('rules',[]));labels=field_headers(name,field)
        for rid,r in obligations.items():
            q=r.get('quote','')
            if not actual_bound(q):continue
            if rid in cited:return True
            if r.get('phase') in PHASES[:2] and (any(label and label in normalized(q) for label in labels) or
                re.search(r'(?:所有|全部|各)(?:输入|原始|业务|数据|金额|比例|比率|数值|字段)',q)):return True
        return False
    # These optional typed limits are also model proposals, not inherent
    # semantics of money/ratio types. Keep a source-backed bound intact.
    for name,ds in reference['datasets'].items():
        for field,spec in ds.get('fields',{}).items():
            if spec.get('kind') not in ('number','money','ratio'):continue
            limits={k:spec[k] for k in ('minimum','maximum') if k in spec}
            if limits and not has_evidence(name,field,[]):
                for k in limits:spec.pop(k)
                changes.append({'kind':'unbacked_field_bounds','dataset':name,'field':field,'removed':limits,'reason':'原文没有该原始字段的数值区间；保留实际类型、单位、空值和原值'})
    def target(x):
        if not isinstance(x,dict) or set(x) not in ({'field'},{'dataset','field'}):return None
        name=x.get('dataset');field=x.get('field')
        if set(x)=={'field'} and isinstance(field,str):
            if '.' in field:name,field=field.rsplit('.',1)
            else:
                matches=[n for n,ds in datasets.items() if field in ds.get('fields',{})]
                name=matches[0] if len(matches)==1 else None
        if isinstance(name,str) and isinstance(field,str) and datasets.get(name,{}).get('fields',{}).get(field,{}).get('kind') in ('money','ratio','number'):return name,field
        return None
    def literal(x):
        if isinstance(x,dict) and len(x)==1 and next(iter(x)) in ('num','const','value'):x=next(iter(x.values()))
        if isinstance(x,bool) or not isinstance(x,(str,int,float)):return False
        try:return to_decimal(x).is_finite()
        except (TypeError,ValueError,ArithmeticError):return False
    def bounded_field(expr):
        if not isinstance(expr,dict) or not isinstance(expr.get('args'),list):return None
        op=expr.get('op');a=expr['args']
        if op in ('all','forall') and len(a)==1:return bounded_field(a[0])
        if op=='and' and a:
            fields={bounded_field(v) for v in a}
            return next(iter(fields)) if len(fields)==1 and None not in fields else None
        if op not in ('lt','le','lte','gt','ge','gte') or len(a)!=2:return None
        return target(a[0]) if literal(a[1]) and target(a[0]) else target(a[1]) if literal(a[0]) and target(a[1]) else None
    keep=[]
    for check in reference.get('checks',[]):
        refs=check.get('rules') if isinstance(check,dict) else None
        field=bounded_field(check.get('expr')) if isinstance(check,dict) else None
        if field and isinstance(refs,list) and refs and all(r in obligations for r in refs) and not has_evidence(*field,refs):
            changes.append({'kind':'unbacked_numeric_check','dataset':field[0],'field':field[1],'check':deepcopy(check),
                'reason':'原文仅规定真实字段、匹配或缺值处理，没有该数值上下限；不将猜测的合理区间当作数据错误'})
        else:keep.append(check)
    reference['checks']=keep
    return changes


def normalize_reference_checks(scope,reference,obligations,*,catalog=None):
    """Replace only provably redundant structural checks with typed evidence.

    Models sometimes express a uniqueness/foreign-key audit using pseudo SQL
    operators. Do not add an unbounded SQL interpreter, or accept a tautology.
    The existing physical grain/relationship/null-preservation contracts run
    over the actual data and are the execution proof for those exact checks.
    Retain the original draft check and the replacement evidence for replay.
    """
    datasets={**scope['datasets'],**reference['datasets']}
    literal_pairs=explicit_reference_pairs(catalog,scope,reference,obligations) if catalog is not None else {}
    partitions=validate_primary_source_month_partitions(catalog,scope,obligations) if catalog is not None else {}
    raw=list(reference['checks'])
    existing=reference.get('structural_checks',[])
    if not isinstance(existing,list):raise ProgramError('结构检查证据必须为列表',owner='reference_mapping',kind='contract')
    for item in existing:
        if not isinstance(item,dict) or not isinstance(item.get('check'),dict):raise ProgramError('结构检查证据缺原始候选',owner='reference_mapping',kind='contract')
        raw.append(item['check'])
    def args(x,op,n=None):
        if isinstance(x,dict) and x.get('op')==op and isinstance(x.get('args'),list) and (n is None or len(x['args'])==n):return x['args']
        return None
    def dsid(x):return x.get('dataset') if isinstance(x,dict) else None
    def fields_of(x):
        if isinstance(x,dict) and set(x)=={'field'}:return [x['field']]
        a=args(x,'tuple')
        if a is not None and all(isinstance(y,dict) and set(y)=={'field'} for y in a):return [y['field'] for y in a]
        return None
    def proof(c):
        required=set(c.get('rules',[]))
        if any(r not in obligations for r in required):return None
        if required and required<=set(partitions):
            return {'kind':'physical_source_month_partitions','actual_partitions':{rid:partitions[rid] for rid in sorted(required)},'rules':sorted(required),
                    'reason':'实际源文件完整月份及物理行校验承担原文义务，不执行伪造的项目级count/all或额外业务键唯一性检查'}
        # An explicit dataset/field reference is a structural assertion, not
        # a project-level expression. Match the actual typed source contract
        # before accepting common declarative spellings of the same audit.
        def field_target(x):
            if not isinstance(x,dict):return None
            name=x.get('dataset');field=x.get('field')
            if set(x)=={'field'} and isinstance(field,str) and '.' in field:name,field=field.rsplit('.',1)
            if isinstance(name,str) and isinstance(field,str) and field in datasets.get(name,{}).get('fields',{}):return name,field
            return None
        def nonnull_terms(expr):
            if (terms:=args(expr,'and')) is not None:
                nested=[nonnull_terms(t) for t in terms]
                return [x for group in nested for x in group] if terms and all(nested) else None
            unary=args(expr,'not_null',1) or args(expr,'is_not_null',1)
            if unary is None:
                neg=args(expr,'not',1);unary=args(neg[0],'is_missing',1) if neg else None
            target=field_target(unary[0]) if unary else None
            return [target] if target else None
        nonnull=nonnull_terms(c.get('expr'))
        if nonnull:
            actual=[];cited=set()
            for name,field in nonnull:
                ds=datasets[name];spec=ds['fields'][field];grain=ds['grain']
                if spec.get('nullable') is not False and field not in grain.get('keys',[]):break
                actual.append({'dataset':name,'field':field,'nullable':spec.get('nullable'),'grain_key':field in grain.get('keys',[])})
                cited.update(ds.get('rules',[])+grain.get('rules',[])+spec.get('rules',[]))
            else:
                if required<=cited:return {'kind':'physical_required_fields','fields':actual,'rules':sorted(required)}
        unique=args(c.get('expr'),'unique',1) or args(c.get('expr'),'is_unique',1)
        if unique and isinstance(unique[0],dict):
            name=unique[0].get('dataset');keys=unique[0].get('fields',unique[0].get('keys'))
            if 'fields' in unique[0] and 'keys' in unique[0] and unique[0]['fields']!=unique[0]['keys']:return None
            if isinstance(name,str) and isinstance(keys,list) and all(isinstance(k,str) for k in keys) and name in datasets:
                ds=datasets[name];grain=ds['grain']
                cited=set(ds.get('rules',[])+grain.get('rules',[]))|{r for k in keys for r in ds['fields'].get(k,{}).get('rules',[])}
                if grain.get('kind')=='unique' and grain.get('duplicates')=='error' and set(keys)==set(grain.get('keys',[])) and len(keys)==len(set(keys)) and required<=cited:
                    return {'kind':'physical_unique_grain','dataset':name,'keys':keys,'rules':sorted(required)}
        # count(matched rows) >= 0 is not an independent check. It can be
        # removed only when every claimed rule is already checked by an
        # actual typed relationship; the proof is that relationship, not
        # the tautological inequality.
        nonnegative=args(c.get('expr'),'ge',2) or args(c.get('expr'),'gte',2)
        if nonnegative and (nonnegative[1]==0 or nonnegative[1]=={'num':'0'} or nonnegative[1]=={'num':0} or nonnegative[1]=={'const':0}):
            counted=args(nonnegative[0],'count',1)
            matched=args(counted[0],'matched',1) if counted else None
            name=dsid(matched[0]) if matched else None
            ds=datasets.get(name,{})
            proven=[r for r in ds.get('relationships',[]) if r.get('target') in datasets and required and required<=set(r.get('rules',[]))]
            if proven:
                return {'kind':'physical_relationship_supersedes_nonnegative_count','dataset':name,
                        'relationships':deepcopy(proven),'rules':sorted(required)}
        eq=args(c.get('expr'),'eq',2)
        if eq is None:return None
        for left,right in (eq,eq[::-1]):
            ca=args(left,'count',1)
            if ca is None:continue
            distinct=args(ca[0],'distinct',1)
            if distinct is not None and args(right,'count',0)==[]:
                keys=fields_of(distinct[0])
                matches=[(name,ds) for name,ds in datasets.items() if keys and ds.get('grain',{}).get('kind')=='unique' and ds['grain'].get('duplicates')=='error'
                         and set(ds['grain'].get('keys',[]))==set(keys) and required<=set(ds.get('rules',[])+ds['grain'].get('rules',[]))]
                if matches:return {'kind':'physical_unique_grain','datasets':[x[0] for x in matches],'keys':keys,'rules':sorted(required)}
            filt=args(ca[0],'filter',2)
            if filt is None:continue
            name=dsid(filt[0]);ds=datasets.get(name)
            if not ds:continue
            # Exact shape: count(all rows in source with no matching target).
            negate=args(filt[1],'not',1)
            exists=args(negate[0],'exists') if negate is not None else None
            if exists and (right==0 or right=={'num':'0'}):
                target=dsid(exists[0]);where=exists[0].get('where') if isinstance(exists[0],dict) else None
                if where is None and len(exists)==2 and isinstance(exists[1],dict):where=exists[1].get('where')
                predicates=args(where,'and') or [where]
                pairs=set()
                for p in predicates:
                    pair=args(p,'eq',2)
                    if not pair or not all(isinstance(x,dict) and set(x)=={'field'} for x in pair):break
                    a,b=[x['field'] for x in pair];prefix=str(name)+'.';other=str(target)+'.'
                    if a.startswith(other) and b.startswith(prefix):a,b=b,a
                    if not a.startswith(prefix) or not b.startswith(other):break
                    pairs.add((a[len(prefix):],b[len(other):]))
                else:
                    for i,rel in enumerate(ds.get('relationships',[])):
                        if rel['target']!=target or not required<=set(rel.get('rules',[])):continue
                        actual=set(zip(rel['fields'],rel['target_fields']));overrides=[]
                        if pairs!=actual:
                            if {a for a,b in pairs}!={a for a,b in actual}:continue
                            for a,b in sorted(actual-pairs):
                                exact=literal_pairs.get((name,i,a))
                                if not exact or exact['target_field']!=b:break
                                overrides.append(exact)
                            else:
                                if not overrides:continue
                                # Original pseudo-check used a different
                                # target label; actual literal evidence owns
                                # the corrected physical relationship.
                                pass
                            if len(overrides)!=len(actual-pairs):continue
                        if rel['cardinality'] in ('exactly_one','at_least_one') or rel['cardinality']=='optional_many' and primary_population_invariants(obligations):
                            return {'kind':'physical_relationship','dataset':name,'target':target,'cardinality':rel['cardinality'],'field_pairs':[list(p) for p in sorted(actual)],'original_field_pairs':[list(p) for p in sorted(pairs)],'literal_overrides':overrides,'rules':sorted(required)}
            # A model's count(null)==count(null) is not an independent check.
            # Only replace it when actual source rules and typed readers prove
            # the exact field is read unchanged and its nulls are preserved.
            missing=args(filt[1],'is_missing',1)
            if left==right and missing and isinstance(missing[0],dict) and set(missing[0])=={'field'}:
                field=missing[0]['field'];spec=ds.get('fields',{}).get(field,{})
                if spec.get('nullable') and required<=set(spec.get('rules',[])) and all(field not in src.get('constants',{}) and (field in src.get('columns',{}) or field in src.get('absent_fields',{})) for src in ds['sources']):
                    if any(re.search(r'空值.{0,15}(?:保留|保持)|不.{0,12}(?:替换|填充).{0,6}(?:零|0)',obligations[r]['quote']) for r in required if r in obligations):
                        return {'kind':'physical_null_preservation','dataset':name,'field':field,'rules':sorted(required)}
        return None
    keep=[];replaced=[];seen={}
    for c in raw:
        contract(c,required=('id','expr','message','rules'),optional=('owner',),label='参考数据检查',owner='reference_mapping')
        if c['id'] in seen:
            if seen[c['id']]!=c:raise ProgramError(f'参考检查 {c["id"]} 重复且合同不一致',owner='reference_mapping',kind='contract')
            continue
        seen[c['id']]=c
        evidence=proof(c)
        if evidence:replaced.append({'check':deepcopy(c),'proof':evidence})
        else:keep.append(c)
    reference['checks']=keep
    if replaced:reference['structural_checks']=replaced
    else:reference.pop('structural_checks',None)
    return replaced


def _financial_metrics(program):
    f=program.funding;todo=[f['total'],f['payable'],f['alloc'],*f['destinations']];found=set()
    while todo:
        x=todo.pop()
        if x in found:continue
        found.add(x);todo.extend(program.deps[x])
    return found


def _validate_data_use(inventory,datasets,*,complete=False,context_sources=()):
    used={s['sheet'] for d in datasets.values() for s in d['sources']}
    for dataset,d in datasets.items():
        for source in d['sources']:
            sid=source['sheet'];kind=inventory['sheets'].get(sid,{}).get('kind')
            if sid not in inventory['sheets']:
                raise ProgramError(f'{dataset} 的source.sheet={sid!r} 不是实际S编号。必须保留physical_sheets中的真实ID，不能改用工作表名称或猜测位置。',owner='scope_mapping',kind='binding',dataset=dataset,details={'invalid_sheet_id':sid,'actual_sheet_ids':list(inventory['sheets'])})
            if kind not in ('data','mixed') and not (kind=='rule' and d.get('purpose')=='lookup'):
                raise ProgramError(f'数据集错误使用非数据材料 {sid}；制度表仅可明示为lookup参数关联源',owner='scope_mapping',kind='coverage')
    if complete:
        missing={sid for sid,v in inventory['sheets'].items() if v['kind'] in ('data','mixed')}-used-set(context_sources)
        if missing:raise ProgramError(f'已识别业务数据表尚未绑定：{sorted(missing)}；需核对是否遗漏指标/人员，或提交有原文及实际生产者证明的辅助材料用途供独立复核',owner='reference_mapping',kind='coverage',details={'failure_code':'source_disposition','missing_sheets':sorted(missing),'actual_bound_sheets':sorted(used)})


def _validate_global_bindings(catalog,inventory,obligations,datasets,*,owner,complete=False):
    """Global physical directives must hold on actual source contracts.

    When the source explicitly governs all input tables, binding the personnel
    master before approval is a data-quality check, not calculating any person's
    payout. Existing datasets can be reused by the later attribution program.
    """
    from bonus_agent.adaptive_sources import validate_row_scope_authority
    validate_row_scope_authority(datasets,obligations,owner=owner)
    requirements=[(rid,a) for rid,c in obligations.items() for a in c.get('binding_assertions',[])]
    if not requirements:return {}
    receipts=defaultdict(lambda:{'paths':[],'verified':[]})
    if complete:_validate_data_use(inventory,datasets,complete=True)
    for name,ds in datasets.items():
        for source_index,src in enumerate(ds['sources']):
            sheet=catalog.sheets[src['sheet']]
            if inventory['sheets'][sheet.id]['kind']=='rule':continue
            location=f'{sheet.file}/{sheet.name}'
            for rid,a in requirements:
                kind=a['kind'];expected=a['value'];h=src['header_row']
                if kind in ('header_row','data_start'):
                    actual=h if kind=='header_row' else src.get('start_row',h+1)
                    if actual!=expected:
                        raise ProgramError(f'{location} 实际绑定第{actual}行与制度物理绑定「{a["source"]}」不符',owner=owner,kind='binding',dataset=name,location=location,rules=[rid],details={'expected':expected,'candidate':actual})
                    receipts[rid]['paths'].append(['datasets',name,'sources',source_index,'header_row' if kind=='header_row' or 'start_row' not in src else 'start_row'])
                    receipts[rid]['verified'].append({'file':location,'kind':kind,'actual':actual,'expected':expected})
                elif kind=='money_unit':
                    bindings=[(f,c,['columns',f]) for f,c in src['columns'].items()]
                    if u:=src.get('unpivot'):
                        bindings.extend((u['value'],c,['unpivot','columns',i]) for i,c in enumerate(u['columns']))
                    for f,column,field_path in bindings:
                        field=ds['fields'][f];col=column['column'] if isinstance(column,dict) else column
                        unit=column.get('unit',field.get('unit','raw')) if isinstance(column,dict) else field.get('unit','raw')
                        header=sheet.header_label(src,column_index_from_string(col),verify=True)
                        # A generic number field with a monetary source label
                        # also cannot bypass an explicit amount-unit rule.
                        money=field['kind']=='money' or field['kind']=='number' and bool(re.search(r'(?:金额|额|amount)(?:\s*[（(][^）)]*[）)])?$',str(header),re.I))
                        if money and unit!=expected:
                            where=f'{location}!{col}{h}';label=field.get('label',f)
                            raise ProgramError(f'{where} 金额字段「{label}」单位 {unit} 与制度金额单位「{a["source"]}」不符',owner=owner,kind='binding',dataset=name,metric=f,location=where,rules=[rid],details={'candidate_unit':unit,'expected_unit':expected})
                        if money:
                            receipts[rid]['paths'].append(['datasets',name,'sources',source_index,*field_path]);receipts[rid]['verified'].append({'file':location,'column':col,'heading':str(header),'kind':kind,'actual':unit,'expected':expected})
    return dict(receipts)


def prepared_rule_units(catalog,inventory,period,*,registration_proofs=None,semantic_version=None):
    """One current-source context for initial proofs and exact resume proofs.

    All annotations are reconstructed from actual sources, never inherited
    from an old model candidate. Source-unit hashes must use the same view.
    """
    units=rule_units(catalog,inventory);confirmed={}
    if period is not None:
        from bonus_agent.adaptive_questions import attach_confirmed_marker_notes
        confirmed=attach_confirmed_marker_notes(catalog,units,period)
    annotate_native_reference_axis_contracts(catalog,units)
    from bonus_agent.adaptive_role_units import annotate_role_table_unit_descriptors
    annotate_role_table_unit_descriptors(catalog,units,confirm_category_aliases=semantic_version in (None,'actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'))
    for u in units.values():
        u.pop('question_execution_route_version',None);u.pop('reference_coefficient_answer_consumer',None);u.pop('readonly_report_answer',None)
    if semantic_version in (None,'actual_source_effects_v17','actual_source_effects_v18'):
        from bonus_agent.adaptive_questions import annotate_reference_coefficient_answers
        annotate_reference_coefficient_answers(catalog,units,native_interval_layouts(catalog))
        for u in units.values():
            if u.get('authority',{}).get('kind')=='question_answer':u['question_execution_route_version']='reviewed_answer_clause_v1'
    if semantic_version in (None,'actual_source_effects_v18'):
        from bonus_agent.adaptive_questions import annotate_readonly_report_answers
        annotate_readonly_report_answers(units)
    from bonus_agent.adaptive_rules import annotate_role_remainder_routes,annotate_explicit_recipient_report_routes
    annotate_role_remainder_routes(units)
    annotate_explicit_recipient_report_routes(units)
    from bonus_agent.adaptive_questions import annotate_recipient_share_branch_proofs
    annotate_recipient_share_branch_proofs(catalog,units,period)
    from bonus_agent.adaptive_authority import self_document_registered_scope_limit
    if registration_proofs is None:registration_proofs=getattr(catalog,'registered_confirmation_proofs',{})
    for unit in units.values():
        unit.pop('registered_confirmation_proof',None)
        if unit.get('file') in registration_proofs and self_document_registered_scope_limit(unit.get('active_text',unit['text'])):
            unit['registered_confirmation_proof']=deepcopy(registration_proofs[unit['file']])
    return units,confirmed


def _restore_obligations(catalog,saved,period=None):
    from bonus_agent.source_integrity import verify_saved_material_proof
    verify_saved_material_proof(catalog,saved)
    if saved.get('source_semantic_version'):
        from bonus_agent.adaptive_source_semantics import SUPPORTED_SEMANTIC_VERSIONS
        from bonus_agent.award_scope import restore_catalog,apply_scope,calculation_units,finalize_scope
        restore_catalog(catalog)
        from bonus_agent.registered_confirmations import restore_registrations
        registration=restore_registrations(catalog,saved,period)
        if registration:catalog.registered_confirmation_proofs=registration
        units,_=prepared_rule_units(catalog,saved['inventory'],period,registration_proofs=registration,semantic_version=saved['source_semantic_version'])
        if scope:=saved.get('award_scope_contract'):
            units=apply_scope(catalog,units,scope)
        from bonus_agent.source_lists import annotate_acquisitions
        annotate_acquisitions(calculation_units(catalog,units),period)
        if 'primary_grain_contract' in saved:
            from bonus_agent.adaptive_primary import apply_primary_contract
            apply_primary_contract(calculation_units(catalog,units),saved['primary_grain_contract'])
        if 'rule_scope_links' in saved:
            from bonus_agent.rule_scope import bind_rule_scope
            if bind_rule_scope(calculation_units(catalog,units),scope)!=saved['rule_scope_links']:
                raise ProgramError('本批核算范围或关联的原文证据已变更，须重新核对相关条款。',owner='scope_mapping',kind='coverage')
        if saved.get('native_renderings'):
            from bonus_agent.source_review import native_renderings
            actual=native_renderings(catalog,units,saved.get('award_scope_contract'))
            for uid,proof in saved['native_renderings'].items():
                if actual.get(uid,{}).get('digest')!=proof or saved['clause_proposals'].get(uid)!=actual[uid]['proposal']:
                    raise ProgramError('Word 整表文字和原始表格无法逐行对应，请重新核对原表。',owner='scope_mapping',kind='coverage',rules=[uid])
        if saved.get('local_date_bindings'):
            from bonus_agent.source_review import date_bindings,verify_local_bindings
            rebuilt=date_bindings(catalog,saved['inventory'],units,calculation_units(catalog,units))
            keys=saved['local_date_bindings']
            if any(uid not in rebuilt or fingerprint(rebuilt[uid])!=digest for uid,digest in keys.items()):
                raise ProgramError('日期来源或物理列位置已变化，请重新绑定原表。',owner='scope_mapping',kind='coverage')
            verify_local_bindings({uid:rebuilt[uid] for uid in keys},saved['clause_proposals'])
        witness={}
        if saved['source_semantic_version'] not in SUPPORTED_SEMANTIC_VERSIONS:
            raise ProgramError('原文语义合同版本已更新，须按实际原件重新验证该合同',owner='scope_mapping',kind='coverage')
        canonical,obligations,decisions=canonicalize_reviewed_rule_proposals(catalog,units,saved['clause_proposals'],semantic_witness=witness,semantic_version=saved['source_semantic_version'])
        if witness['digest']!=saved.get('source_semantic_digest') or fingerprint(canonical)!=fingerprint(saved['clause_proposals']):
            raise ProgramError('已保存实际原文义务与当前可证明语义不一致，不能沿用旧计算合同',owner='scope_mapping',kind='coverage',
                details={'failure_code':'source_semantic_coverage','saved_source_semantics':saved.get('source_semantic_digest'),'actual_source_semantics':witness['digest']})
        finalize_scope(catalog,obligations)
        return units,obligations,decisions
    # A legacy frozen contract predates the semantic annotations; preserve
    # its exact historical interpretation while still checking real sources.
    units=rule_units(catalog,saved['inventory'])
    if period is not None:
        from bonus_agent.adaptive_questions import attach_confirmed_marker_notes
        attach_confirmed_marker_notes(catalog,units,period)
    obligations,decisions=validate_clause_chunk(units,{'units':saved['clause_proposals']})
    normalize_calculation_phases(catalog,units,obligations,legacy_role_units=True)
    normalize_direct_primary_phases(units,obligations)
    return units,obligations,decisions


def normalize_direct_primary_phases(units,obligations):
    from bonus_agent.adaptive_primary import direct_phase
    for r in obligations.values():
        phase,level,operation=direct_phase(r,units[r['unit']],r['phase'],r['level'],r['operation'],r.get('formula'))
        r.update(phase=phase,level=level,operation=operation)


def source_semantic_recognizers(version=None):
    from bonus_agent.adaptive_source_semantics import LEGACY_SEMANTIC_VERSIONS,LEGACY_ROLE_UNIT_VERSIONS
    from bonus_agent.adaptive_binding_evidence import source_binding_demand
    from bonus_agent.adaptive_rounding_contract import shared_rounding_spans
    from bonus_agent.adaptive_source_assertions import assertion_spans
    from bonus_agent.adaptive_role_units import role_unit_policy_spans,role_product_policy
    return {**({} if version=='actual_source_effects_v3' else {'physical_binding':source_binding_demand}),
            **({} if version in ('actual_source_effects_v3','actual_source_effects_v4') else {'shared_rounding':shared_rounding_spans}),
             **({} if version in ('actual_source_effects_v3','actual_source_effects_v4','actual_source_effects_v5') else {'source_assertions':lambda raw,unit=None:assertion_spans(raw,unit=unit,include_schema_lookup=version!='actual_source_effects_v6',include_reference_evidence=version not in LEGACY_SEMANTIC_VERSIONS)}),
             **({} if version in LEGACY_ROLE_UNIT_VERSIONS else {'role_units':role_unit_policy_spans}),
             **({'self_document_scope':True} if version in (None,'actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18') else {}),
             **({'self_document_nonreplacement':True} if version in (None,'actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18') else {}),
             **({'role_table_unit_descriptor':True} if version in (None,'actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18') else {}),
             **({'self_document_registered_scope':True} if version in (None,'actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18') else {}),
             **({'role_category_alias_answer':True} if version in (None,'actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18') else {}),
             **({'role_product':role_product_policy} if version in (None,'actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18') else {}),
             'group_budget':_group_budget_definition,'reference_ratio':_reference_amount_definition,
            'history_average':_standalone_year_to_object_average,'history_constraint':_history_window_prohibition,
            'literal_category':_literal_category_clause,'elapsed_category':_elapsed_category_clause}


def preflight_rule_candidate(units,proposal):
    from bonus_agent.adaptive_source_semantics import preflight_source_candidate
    return preflight_source_candidate(units,proposal,source_semantic_recognizers())


def canonicalize_reviewed_rule_proposals(catalog,units,proposals,*,semantic_witness=None,semantic_version=None):
    """Derive actual source effects independently of model split/merge forms."""
    from bonus_agent.adaptive_source_semantics import canonicalize_source_units,apply_source_effects,SOURCE_SEMANTIC_VERSION,LEGACY_ROLE_UNIT_VERSIONS
    from bonus_agent.award_scope import calculation_units,validate_scope_obligations
    executable=calculation_units(catalog,units)
    annotate_native_reference_axis_contracts(catalog,executable)
    reviewed=deepcopy(proposals)
    # First corroborate actual model evidence, then normalise in a separate
    # executable contract. The original independently reviewed extraction
    # stays unchanged for source/answer reuse and audit.
    reviewed_obligations,_=validate_clause_chunk(units,{'units':reviewed})
    validate_scope_obligations(catalog,reviewed_obligations)
    version=semantic_version or SOURCE_SEMANTIC_VERSION
    recognizers=source_semantic_recognizers(version)
    canonical,witness=canonicalize_source_units(units,reviewed,recognizers,version=version)
    if version in ('actual_source_effects_v17','actual_source_effects_v18'):
        from bonus_agent.adaptive_questions import proven_reference_coefficient_answer
        answer_proofs={uid:p for uid,u in units.items() if (p:=proven_reference_coefficient_answer(u))}
        if answer_proofs:
            witness['answer_consumer_proofs']=answer_proofs
            witness['digest']=fingerprint({'units':witness['units'],'answer_consumers':answer_proofs})
    if version=='actual_source_effects_v18':
        from bonus_agent.adaptive_questions import proven_readonly_report_answer
        report_answers={uid:p for uid,u in units.items() if (p:=proven_readonly_report_answer(u))}
        if report_answers:
            witness['readonly_report_answer_proofs']=report_answers
            witness['digest']=fingerprint({'units':witness['units'],'answer_consumers':witness.get('answer_consumer_proofs',{}),'readonly_report_answers':report_answers})
    obligations,decisions=validate_clause_chunk(units,{'units':canonical})
    validate_scope_obligations(catalog,obligations)
    # The actual scoped default unit is needed when proving the native role
    # matrix, before classifying its numeric rows. Old frozen contracts never
    # acquire a new policy; their exact semantic version controls this proof.
    descriptor_witness={uid:part for uid,part in witness['units'].items() if any(e['effect'] in ('role_table_unit_descriptor','recipient_role_product_policy') for e in part['effects'])}
    if descriptor_witness:apply_source_effects(obligations,{'units':descriptor_witness})
    normalize_calculation_phases(catalog,executable,obligations,legacy_role_units=version in LEGACY_ROLE_UNIT_VERSIONS)
    normalize_direct_primary_phases(units,obligations)
    apply_source_effects(obligations,witness)
    # Native physical table effects classify the table, not the calculation
    # grain. For a separately reviewed direct-recipient contract, apply its
    # dependency routing AFTER those table effects too. Otherwise a factor
    # table can be moved behind the formula that needs it.
    if any('primary_grain_roles' in u for u in units.values()):normalize_direct_primary_phases(units,obligations)
    if version in ('actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'):
        from bonus_agent.adaptive_rules import literal_branch_pair
        for r in obligations.values():
            if r.get('formula') and (pair:=literal_branch_pair(r['quote'])):r['paired_formula']=pair
    for rid,rule in obligations.items():
        uid=rule['unit'];index=int(rid.rsplit(':',1)[1])-1
        canonical[uid]['clauses'][index].update(phase=rule['phase'],level=rule['level'],operation=rule['operation'])
    if semantic_witness is not None:semantic_witness.clear();semantic_witness.update(deepcopy(witness))
    return canonical,obligations,decisions


def answer_owner_overrides(questions,rules):
    """Deliver an actual recorded answer to the current owner of its rule.

    Only explicit, unambiguous real clause references allow redirection;
    preserve the historical question, answer, author and timestamps.
    """
    result={}
    def evidence_text(value):return re.sub(r'[\s“”‘’「」『』"\'。；;，,：:（）()]','',normalized(value))
    for q in questions:
        if q.get('related') not in PHASES or not q.get('answer') or q.get('withdrawn') or not q.get('id'):continue
        # The compiled answer unit is an exact, current-batch source. When
        # all of its retained clauses have one consumer, route the complete
        # answer there without rediscovering the question's historical node.
        actual_answer=[r for r in rules.values() if r.get('unit')=='Rans_'+q['id']
            and r.get('source',{}).get('where')==q['id']
            and normalized(r.get('quote','')) in normalized(q['answer'])]
        if actual_answer and len({r['phase'] for r in actual_answer})==1:
            phase=actual_answer[0]['phase']
            if phase!=q['related']:result[q['id']]=phase
            continue
        consumers=[r for r in rules.values() if (r.get('actual_answer_consumer') or {}).get('question_id')==q['id']
                    and (r.get('actual_answer_consumer') or {}).get('answer_digest')==fingerprint(q['answer'])]
        if consumers and len({r['phase'] for r in consumers})==1:
            phase=consumers[0]['phase']
            if phase!=q['related']:result[q['id']]=phase
            continue
        proved=[r for r in rules.values() if r.get('source_effect')=='role_category_alias_answer'
            and (r.get('role_category_alias_authority') or {}).get('question_id')==q['id']
            and (r.get('role_category_alias_authority') or {}).get('answer_digest')==fingerprint(q['answer'])]
        if len(proved)==1 and proved[0]['phase']!=q['related']:
            result[q['id']]=proved[0]['phase'];continue
        text=str(q.get('text',''))
        matched=[r for rid,r in rules.items() if re.search(r'(?<![A-Za-z0-9_:])'+re.escape(rid)+r'(?![A-Za-z0-9_:])',text)]
        owners={r['phase'] for r in matched}
        if len(owners)==1:
            owner=next(iter(owners))
            witnessed=evidence_text(text)+''.join(evidence_text(e.get('quote','')) for e in q.get('evidence',[]) if isinstance(e,dict) and e.get('ok'))
            # Unit numbers are not enduring financial identities across
            # material revisions; require the actual current quoted duty too.
            if owner in PHASES and owner!=q['related'] and all(evidence_text(r.get('quote','')) and evidence_text(r['quote']) in witnessed for r in matched):
                result[q['id']]=owner
    return result


def saved_plan_kind(saved):
    """Route calculation and reporting by the same saved operator version."""
    version=saved.get('native')
    if version is None:return 'adaptive'
    from bonus_agent.award_planner import VERSION as award_version
    from bonus_agent.commission_grid import VERSION as grid_version
    if version==award_version:return 'award'
    if version==grid_version:return 'grid'
    raise ProgramError('无法识别本案保存的核算方式或版本。请核对原核算记录，不能改用其他奖项的规则。',owner='scope_mapping')


def replay_basis(catalog,saved,period):
    """Recompile only original, current-version bindings and actual rule units."""
    kind=saved_plan_kind(saved)
    if kind=='award':
        from bonus_agent.award_planner import replay_basis as replay_award
        return replay_award(catalog,saved,period)
    if kind=='grid':
        from bonus_agent.commission_grid_review import replay_basis as replay_grid
        return replay_grid(catalog,saved,period)
    paired_authority_version=saved.get('paired_source_authority_version')
    if paired_authority_version not in (None,'physical_member_metric_link_v1'):
        raise ProgramError('已保存的完整键成员条件证据版本不可识别',owner='hold_policy',kind='coverage')
    linked_metric_authority=paired_authority_version=='physical_member_metric_link_v1'
    from bonus_agent.adaptive_debt_list import VERSION as debt_list_version
    registered_list_version=saved.get('registered_list_membership_version')
    if registered_list_version not in (None,debt_list_version):
        raise ProgramError('已保存的登记名单成员证据版本不可识别',owner='coefficient_policy',kind='coverage')
    registered_list_enabled=registered_list_version==debt_list_version
    amount_source_version=saved.get('reference_amount_source_version')
    if amount_source_version not in (None,'actual_distinct_detail_snapshot_v1'):
        raise ProgramError('已保存参考金额明细及系数闭环版本不可识别',owner='coefficient_policy',kind='coverage')
    amount_closure_enabled=amount_source_version=='actual_distinct_detail_snapshot_v1'
    units,obligations,decisions=_restore_obligations(catalog,saved,period)
    parts=saved['parts'];scope=parts['scope_mapping'];reference=parts['reference_mapping']
    for phase in ('project_policy','coefficient_policy','hold_policy'):
        verify_native_factor_schedule_units(catalog,units,obligations,parts.get(phase,{}).get('schedules',{}),owner=phase)
    scope_rules=_clauses_for(obligations,'scope_mapping');rechecked=deepcopy(scope)
    from bonus_agent.adaptive_scope import normalize_primary_projection,normalize_exact_numeric_predicates
    normalize_primary_projection(rechecked,obligations)
    from bonus_agent.adaptive_rules import attach_empty_population_policy
    attach_empty_population_policy(rechecked['population'],scope_rules)
    normalize_primary_key_occurrences(catalog,rechecked,obligations)
    normalize_full_period_population(rechecked,scope_rules,period)
    apply_literal_source_exclusions(catalog,rechecked,scope_rules)
    p=rechecked['population'];p['where'],_=normalize_exact_numeric_predicates(p['where'],rechecked['datasets'][p['dataset']]['fields'])
    from bonus_agent.explicit_source_binding import verify_physical_answer_evidence
    verify_physical_answer_evidence(catalog,rechecked,obligations,saved)
    scope_links=apply_actual_source_rule_links(catalog,rechecked,rechecked['datasets'],obligations)
    from bonus_agent.adaptive_source_assertions import apply_quality_contracts,source_assertion_receipts,validate_reference_lookup_usage
    apply_quality_contracts(catalog,rechecked['datasets'],obligations,owner='scope_mapping')
    from bonus_agent.adaptive_object_plan import verify_source_plan
    verify_source_plan(catalog,saved['inventory'],obligations,rechecked)
    partition_proof=validate_primary_source_month_partitions(catalog,rechecked,obligations)
    rechecked['population']['rules']=list(dict.fromkeys(rechecked['population']['rules']+primary_population_invariants(scope_rules)+list(partition_proof)))
    if rechecked!=scope:raise ProgramError('已保存主集合的物理筛选或真实来源字段/参考关联未满足当前明示原文，需要重新绑定',owner='scope_mapping',kind='coverage')
    ref_rechecked=deepcopy(reference)
    from bonus_agent.adaptive_reference_evidence import prepare_authoritative_key_views,verify_policy_index_usage
    prepare_authoritative_key_views(catalog,scope,ref_rechecked,obligations)
    if saved.get('source_semantic_version') in ('actual_source_effects_v9','actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'):
        from bonus_agent.adaptive_history import prepare_history_contract
        if saved.get('answer_history_version') not in (None,'physical_nonzero_v1'):
            raise ProgramError('保存的历史出货答复版本无法识别，请重新核对来源。',owner='reference_mapping',kind='coverage')
        prepare_history_contract(catalog,saved['inventory'],obligations,period,scope,ref_rechecked,parent_period=saved.get('partition_parent_period'),
            allow_answer_history=saved.get('answer_history_version')=='physical_nonzero_v1')
    reference_links=apply_actual_source_rule_links(catalog,scope,ref_rechecked['datasets'],obligations)
    normalize_reference_relationships(scope,ref_rechecked,obligations,catalog=catalog);normalize_unbacked_reference_domains(scope,ref_rechecked,obligations,catalog=catalog);normalize_unbacked_sign_checks(ref_rechecked,obligations);normalize_reference_checks(scope,ref_rechecked,obligations,catalog=catalog)
    apply_quality_contracts(catalog,ref_rechecked['datasets'],obligations,owner='reference_mapping')
    from bonus_agent.adaptive_authority import source_authority_proofs
    actual_authority=source_authority_proofs(units,obligations,period)
    ref_rechecked.pop('authority_proofs',None)
    if actual_authority:ref_rechecked['authority_proofs']=actual_authority
    if ref_rechecked!=reference:raise ProgramError('已保存参考关联、字段规则或结构校验与当前明示原文不一致，需要重新绑定',owner='reference_mapping',kind='coverage')
    datasets=deepcopy(scope['datasets']);_merge_map(datasets,reference['datasets'],'数据集','reference_mapping')
    _validate_data_use(saved['inventory'],datasets)
    global_layout_receipts=_validate_global_bindings(catalog,saved['inventory'],obligations,datasets,owner='reference_mapping',complete=True)
    quality_data=deepcopy(datasets);quality_receipts=apply_quality_contracts(catalog,quality_data,obligations,owner='reference_mapping',complete=True)
    if quality_data!=datasets:
        changed=next(k for k in datasets if datasets[k]!=quality_data[k]);raise ProgramError('原文全局数据校验尚未进入实际绑定合同，需要由其真实生产节点补正',owner='scope_mapping' if changed in scope['datasets'] else 'reference_mapping',kind='coverage',dataset=changed)
    fragment=_empty_fragment();scope_probe=_compile_prefix(catalog,scope['datasets'],scope['population'],_empty_fragment(),period,calculate=False,allow_unbound=True)
    attrs={**source_attributes(scope,scope_probe),**source_aggregates(catalog,scope,obligations)}
    aggregate_metrics,aggregate_proof=source_primary_aggregate_contract(catalog,scope,obligations,attrs)
    current_project_metrics=parts['project_policy']['metrics']
    for rid,witness in aggregate_proof.items():
        expected=aggregate_metrics[witness['metric']]
        actual=current_project_metrics.get(witness['metric'])
        if actual is not None:
            if actual!=expected:raise ProgramError('已保存源汇总回执与真实主对象明细、引用或规则不一致',owner='project_policy',kind='coverage',rules=[rid])
            continue
        # A correctly reviewed historical contract may have used the exact
        # same physical sum directly instead of the newer named receipt.
        source=attrs[witness['actual_sum']]['expr']['query']
        def same_sum(m):
            if rid not in m.get('rules',[]):return False
            if m.get('expr')=={'ref':witness['actual_sum']}:return True
            q=m.get('expr',{}).get('query') if isinstance(m.get('expr'),dict) else None
            return bool(isinstance(q,dict) and q.get('dataset')=='$project' and q.get('aggregate')=='sum'
                and q.get('value')==source['value'] and not q.get('match') and 'where' not in q)
        if not any(same_sum(m) for m in current_project_metrics.values()):
            raise ProgramError('主对象原文汇总未链接实际物理金额，需要重新编译基础指标',owner='project_policy',kind='coverage',rules=[rid])
    expected_conditional,conditional_proof=source_conditional_formulas(catalog,scope,obligations,attrs)
    for rid,source_proof in conditional_proof.items():
        expected=expected_conditional['formula_bindings'][rid]
        binding=parts['project_policy']['formula_bindings'].get(rid,{})
        target=parts['project_policy']['metrics'].get(binding.get('target'),{})
        try:actual_symbols=conditional_binding_symbols(source_proof['definition'],binding,target.get('expr'))
        except (ProgramError,KeyError,TypeError) as exc:
            raise ProgramError('已保存条件公式缺当前完整实际字段绑定，需要重新编译',owner='project_policy',kind='coverage',rules=[rid]) from exc
        if {normalized(k):v for k,v in actual_symbols.items()}!=expected['symbols']:
            raise ProgramError('已保存条件公式的实际字段、金额合计或项目属性与原文不一致，需要在阶梯选择前重新编译',
                owner='project_policy',kind='coverage',rules=[rid])
    expected_categories,_=literal_category_rules(catalog,scope,obligations,attrs)
    if any(parts['project_policy']['metrics'].get(k)!=v for k,v in expected_categories.items()):
        raise ProgramError('已保存项目类别未执行原文明示的来源字段条件归类，需要从阶梯选择前重新编译',owner='project_policy',kind='coverage')
    expected_elapsed,_=literal_elapsed_categories(catalog,scope,datasets,obligations,attrs)
    if any(parts['project_policy']['metrics'].get(k)!=v for k,v in expected_elapsed.items()):
        raise ProgramError('已保存日期分类未采用当前真实唯一完整键、原文月差方向与阈值，需要在阶梯选择前重编译',owner='project_policy',kind='coverage')
    expected_history,_=source_period_averages(catalog,scope,obligations,period,scope_probe,history_period=saved.get('partition_parent_period'),history_binding=reference.get('history_contract'))
    for k,v in expected_history.items():
        if parts[v['owner']]['metrics'].get(k)!=v:
            raise ProgramError('已保存客户/主对象历史平均指标与实际原文明示窗口、金额及活动月份定义不一致',owner=v['owner'],kind='coverage')
    budget_source_version=saved.get('group_budget_source_version')
    if budget_source_version not in (None,'actual_normalized_month_budget_v1','actual_pivot_sum_budget_v2'):
        raise ProgramError('已保存月度预算来源证据版本不可识别',owner='coefficient_policy',kind='coverage')
    grouped,_,grouped_proof=source_group_budget_coefficients(catalog,scope,datasets,units,obligations,attrs,parts['coefficient_policy']['schedules'],period,scope_probe,wide=saved.get('source_semantic_version') in ('actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'),normalized_month_axis=budget_source_version is not None,pivot_sum_headers=budget_source_version=='actual_pivot_sum_budget_v2')
    if any(parts['coefficient_policy']['metrics'].get(k)!=v for k,v in grouped.items()):
        raise ProgramError('已保存分组销售及预算系数未使用实际原文分组和唯一参考关系',owner='coefficient_policy',kind='coverage')
    from bonus_agent.reconciled_status import verify_saved
    adjustments,_,actual_adjustments=source_reference_adjustments(catalog,scope,datasets,units,obligations,expected_history,parts['coefficient_policy']['schedules'],period=period,registered_list_membership=registered_list_enabled,distinct_detail_snapshots=amount_closure_enabled,
        reconcile_status='reconciled_order_status' in saved)
    verify_saved(saved,parts['coefficient_policy']['metrics'],adjustments,actual_adjustments.get('reconciled_order_status'))
    if any(parts['coefficient_policy']['metrics'].get(k)!=v for k,v in adjustments.items()):
        raise ProgramError('已保存参考系数或冻结标记未执行真实原文匹配、当前快照金额及明确缺值口径，需要重新编译',owner='coefficient_policy',kind='coverage')
    if 'source_attributes' in parts and parts['source_attributes'].get('metrics')!=attrs:
        raise ProgramError('底层原始属性与实际唯一粒度合同不一致',owner='scope_mapping',kind='binding')
    fragment['metrics'].update(attrs);source_plan=None;required_reference_factors={}
    if 'source_condition_projections' in parts and (saved.get('residual_condition_evidence_version')!='actual_paired_source_v1' or not str(parts['hold_policy']['funding']['total']).startswith('source_funding:')):
        raise ProgramError('已保存名单分类条件没有对应的原文资金分支，必须重新核验',owner='hold_policy',kind='coverage')
    for phase in METRIC_PHASES:
        if phase=='hold_policy' and str(parts[phase]['funding']['total']).startswith('source_funding:'):
            source_plan=recognize_residual_funding(_clauses_for(obligations,phase))
            if source_plan is None and saved.get('source_semantic_version') in ('actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'):
                from bonus_agent.adaptive_funding import complete_residual_companions
                source_plan=recognize_residual_funding(_clauses_for(obligations,phase),extended=True,allow_partial=True)
                if source_plan and source_plan.get('unclassified_rules'):
                    source_plan=complete_residual_companions(source_plan,obligations,saved.get('residual_companion_contract'))
            if source_plan is None:raise ProgramError('当前原文不再支持已保存的剩余余额暂扣资金图',owner=phase,kind='coverage')
            physical_condition=None
            if saved.get('residual_condition_evidence_version') is not None:
                if saved['residual_condition_evidence_version']!='actual_paired_source_v1':raise ProgramError('已保存资金条件证据版本不可识别',owner=phase,kind='coverage')
                from bonus_agent.adaptive_paired_category import actual_paired_source_contracts,reviewed_membership_projections
                legacy=source_plan['legacy'];pair=obligations[legacy].get('paired_formula')
                condition_probe=_compile_prefix(catalog,datasets,scope['population'],_empty_fragment(),period,calculate=False,allow_unbound=True)
                if 'source_condition_projections' in parts:
                    actual=reviewed_membership_projections(catalog,scope,datasets,fragment['metrics'],{legacy:pair} if pair else {},obligations,condition_probe,include_linked_metric_authority=linked_metric_authority,registered_list_membership=registered_list_enabled)
                    if actual is None or actual!=parts['source_condition_projections']:
                        raise ProgramError('已保存分类条件无法从本批原文、实际完整键名单及上游已审核指标重现，必须返回真实条件绑定',owner=phase,kind='coverage',rules=[legacy])
                    _merge_map(fragment['metrics'],actual['metrics'],'原件名单分类布尔条件',phase)
                physical_condition=actual_paired_source_contracts(catalog,scope,datasets,fragment['metrics'],{legacy:pair} if pair else {},obligations,condition_probe,include_linked_metric_authority=linked_metric_authority,registered_list_membership=registered_list_enabled).get(legacy)
                if not physical_condition:raise ProgramError('已保存资金条件的当前实际物理来源证明不能重现，需要返回实际条件绑定节点',owner=phase,kind='coverage',rules=[legacy])
            replay_residual_funding(source_plan,obligations,fragment,parts[phase],physical_condition=physical_condition)
        candidate=_validate_fragment(deepcopy(parts[phase]),phase,funding=phase=='hold_policy',period=period)
        discarded,_=normalize_unbacked_sign_checks(candidate,obligations,available_metrics=fragment['metrics'])
        if discarded:raise ProgramError('已保存的额外正负值检查没有原文依据，需要重新审核该责任节点',owner=phase,kind='coverage',details={'unbacked_checks':discarded})
        _merge_fragment(fragment,candidate,phase)
        if phase=='coefficient_policy' and amount_closure_enabled:
            for rid,requirement in reference_amount_factor_requirements(catalog,obligations,candidate['schedules'],scope,datasets,expected_history).items():
                actual=reference_amount_factor_outputs(requirement,fragment['metrics'])
                if not actual:raise ProgramError('原文要求从参考金额比例取得扣减系数，而已保存合同只有金额/比例或没有正确的系数及缺值分支；需回到系数生产节点。',owner=phase,kind='coverage',rules=[rid],details={'failure_code':'reference_factor_missing','actual_requirement':requirement})
                required_reference_factors[rid]=actual
    if 'report_query_contract' in saved or 'report_metrics' in parts:
        from bonus_agent.adaptive_report_counts import compile_report_record_counts,literal_shared_record_count_bindings
        if 'report_query_literal_proof' in saved:
            actual=literal_shared_record_count_bindings(obligations,fragment['metrics'],direct_primary=any(u.get('primary_grain') for u in units.values()))
            if actual is None or actual[1]!=saved['report_query_literal_proof'] or actual[0]['bindings']!=saved.get('report_query_contract',{}).get('bindings'):
                raise ProgramError('输出记录数的实际同一记录集合证据已变化，须重新绑定审查',owner='hold_policy',kind='coverage',details={'failure_code':'report_record_count'})
        expected=compile_report_record_counts(obligations,fragment['metrics'],saved.get('report_query_contract'),direct_primary=any(u.get('primary_grain') for u in units.values()))
        if parts.get('report_metrics',{}).get('metrics')!=expected:
            raise ProgramError('已保存输出记录数没有复用当前实际已审核的记录集合，需重新绑定并核验',owner='hold_policy',kind='coverage',details={'failure_code':'report_record_count'})
        _merge_map(fragment['metrics'],expected,'已核验输出记录数','hold_policy')
    validate_elapsed_month_direction(catalog,scope,datasets,fragment['metrics'],{},obligations,owner='project_policy')
    fragment['checks'][:0]=deepcopy(reference.get('checks',[]))
    from bonus_agent.adaptive_funding_equivalence import funding_equivalences
    funding_witnesses,reconciliation_checks=funding_equivalences(fragment['metrics'],fragment['formula_bindings'],obligations,parts['hold_policy']['funding'],fragment['checks'])
    fragment['checks'].extend(reconciliation_checks)
    plan={'population':scope['population'],'metrics':fragment['metrics'],'checks':fragment['checks'],'funding':parts['hold_policy']['funding']}
    if saved.get('partition_parent_period'):
        from bonus_agent.commission_segments import validate_segment_metrics
        validate_segment_metrics(scope,period,fragment['metrics'],owner='project_policy')
    owners={'datasets':{**{k:'scope_mapping' for k in scope['datasets']},**{k:'reference_mapping' for k in reference['datasets']}},
        'parameters':{k:ph for ph in METRIC_PHASES for k in parts[ph]['parameters']},'schedules':{k:ph for ph in METRIC_PHASES for k in parts[ph]['schedules']}}
    inputs=compile_inputs(catalog,datasets,fragment['parameters'],fragment['schedules'],period=period,owners=owners)
    p=CalculationProgram(inputs,plan,period)
    if saved.get('source_semantic_version') in ('actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'):
        from bonus_agent.endpoint_policy import verify_endpoint_usage
        layouts=native_interval_layouts(catalog)
        for phase in ('project_policy','coefficient_policy'):
            verify_endpoint_usage(_clauses_for(obligations,phase),units,layouts,parts[phase]['schedules'],owner=phase)
    source_checks,source_proof=source_reference_selection_checks(scope,datasets,obligations,fragment['metrics'])
    if any(check not in parts['coefficient_policy']['checks'] for check in source_checks):
        raise ProgramError('逐对象参考系数的原文依据未链接当前实际参考系数及可执行覆盖检查，需要重新编译系数阶段',
            owner='coefficient_policy',kind='coverage',rules=source_proof.get('rules',[]))
    for m in p.metrics.values():validate_numeric_literals(m['expr'],m['rules'],obligations,owner=m.get('owner','project_policy'))
    verify_parameter_usage(fragment['parameters'],fragment['schedules'],{'metrics':p.metrics,'population':p.population,'checks':p.checks},obligations,owner='hold_policy')
    financial_ids=_financial_metrics(p)
    missing_factors={rid:sorted(ids) for rid,ids in required_reference_factors.items() if not set(ids)&financial_ids}
    if missing_factors:
        raise ProgramError('参考比例已产生正确系数，但没有进入最终资金公式，不能用原始比例代替扣减系数。',owner='hold_policy',kind='coverage',rules=sorted(missing_factors),details={'failure_code':'reference_factor_unused','actual_factor_ids':missing_factors})
    if saved.get('source_semantic_version') in ('actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'):
        verify_explicit_group_scope(catalog,scope,obligations,p.metrics,financial_ids,pivot_sum_headers=budget_source_version=='actual_pivot_sum_budget_v2')
    verify_progressive_amounts(p.metrics,fragment['schedules'],obligations,financial_ids=financial_ids,catalog=catalog)
    unused=[v['metrics'][3] for v in grouped_proof.values() if v['metrics'][3] not in financial_ids]
    if unused:raise ProgramError(f'原文明示的分组达成系数未进入实际资金计算：{unused}',owner='hold_policy',kind='coverage')
    required_adjustments=[mid for mid in adjustments if mid.startswith(('source_project_ratio:','source_reference_factor:','source_freeze_list:'))]
    missing_adjustments=[mid for mid in required_adjustments if mid not in financial_ids]
    if missing_adjustments:
        coefficient_refs=_metric_refs({k:m['expr'] for k,m in parts['coefficient_policy']['metrics'].items()})
        binding_owner='coefficient_policy' if any(mid.startswith('source_project_ratio:') and mid not in coefficient_refs for mid in missing_adjustments) else 'hold_policy'
        raise ProgramError('原文明示的参考值、系数或冻结标记未进入实际资金计算',owner=binding_owner,kind='coverage',
            rules=sorted({rid for mid in missing_adjustments for rid in adjustments[mid]['rules']}),
            details={'unused_actual_metrics':missing_adjustments})
    unused_native=[mid for mid in p.metrics if mid.startswith(('source_progressive_amount:','source_project_factor:')) and mid not in financial_ids]
    if unused_native:raise ProgramError('已独立绑定且由程序生成的实际金额/分类系数未进入最终资金图，不能改用重复替代指标',
        owner='hold_policy',kind='coverage',details={'unused_actual_metrics':unused_native})
    assertion_receipts=source_assertion_receipts(catalog,saved['inventory'],obligations,datasets,inputs,global_layout_receipts,quality_receipts,population=scope['population'],period=period,source_checks=reference.get('source_checks'),workflow_overview=bool(reference.get('workflow_overview_proofs')))
    overview={rid:p for rid,p in assertion_receipts.items() if p['execution_evidence']['kind']=='processing_overview'}
    if overview!=reference.get('workflow_overview_proofs',{}):
        raise ProgramError('已保存的流程性来源证明无法按当前实际数据及现行核算义务重新验证',owner='reference_mapping',kind='coverage',rules=sorted(overview))
    actual_typed={rid:assertion_receipts[rid] for rid in reference.get('source_checks',{})}
    if actual_typed!=reference.get('source_check_proofs',{}):
        raise ProgramError('已保存结构化来源检查与当前真实取数证明不一致，必须重新绑定及独立核验',owner='reference_mapping',kind='coverage',details={'failure_code':'structured_source_proof_changed','actual_rules':sorted(actual_typed)})
    validate_reference_lookup_usage(p,obligations,fragment['formula_bindings'],assertion_receipts)
    verify_policy_index_usage(assertion_receipts,p.metrics,fragment['schedules'],financial_ids,fragment['parameters'])
    from bonus_agent.adaptive_paired_category import actual_paired_source_contracts
    paired_sources=actual_paired_source_contracts(catalog,scope,datasets,fragment['metrics'],
        {rid:r['paired_formula'] for rid,r in obligations.items() if r.get('paired_formula')},obligations,p,include_linked_metric_authority=linked_metric_authority,registered_list_membership=registered_list_enabled)
    funding_coverage={rid:{'components':[{'phase':'hold_policy','path':['program_funding_reconciliation',rid]}],'execution_evidence':w}
                      for rid,w in funding_witnesses.items()}
    proof=coverage(obligations,{ph:parts[ph] for ph in BASIS_PHASES},phases=BASIS_PHASES,
                   formula_bindings=fragment['formula_bindings'],metrics=fragment['metrics'],parameters=inputs.parameters,
                   keys=p.keys,financial_metrics=_financial_metrics(p)|{w['target'] for w in funding_witnesses.values()},
                   program_evidence={**assertion_receipts,**funding_coverage},paired_category_evidence=paired_sources)
    for item in [*scope_links,*reference_links]:
        if item.get('physical_binding_evidence') and item['rule'] in proof:
            proof[item['rule']]['execution_evidence']=item['physical_binding_evidence']
    from bonus_agent.withheld_branches import verify_withheld_branches
    verify_withheld_branches(saved,fragment['metrics'],fragment['formula_bindings'],obligations,parts['hold_policy']['funding'])
    validate_funding_rounding(p,obligations,formula_bindings=fragment['formula_bindings'])
    from bonus_agent.adaptive_rounding_contract import validate_shared_rounding,shared_rounding_coverage
    shared_rounding=validate_shared_rounding(p,obligations,fragment['formula_bindings'])
    proof.update(shared_rounding_coverage(obligations,shared_rounding,'hold_policy'))
    if source_plan:
        for rule in source_plan.get('release_conditions',[]):
            rid=rule['rule']
            proof[rid]['applicability']={'kind':rule['kind'],'actual_rule':obligations[rid]['quote'],
                'current_scope':'仅计算当前主对象及两个已明确的暂扣去向；往期补发须按另期实际触发凭证核算'}
    basis=p.basis();validate_explicit_zero_exclusion(catalog,scope,scope_rules,p)
    from bonus_agent.adaptive_population_closure import verify_primary_population_membership
    verify_primary_population_membership(catalog,scope,obligations,period,p,partition_proof)
    from bonus_agent.adaptive_primary import direct_witness,apply_primary_contract,direct_scope_check,direct_funding_check
    direct_grain=apply_primary_contract(units,saved['primary_grain_contract']) if 'primary_grain_contract' in saved else direct_witness(units)
    if direct_grain:
        if (native_source:=native_eligible_final_source(_clauses_for(obligations,'hold_policy'))) and native_source['target'] in parts['hold_policy']['metrics']:
            terminal_evidence=native_final_policy_evidence(native_source,fragment,p,_clauses_for(obligations,'hold_policy'),obligations,direct_grain,catalog=catalog)
            claims=set(parts['hold_policy']['metrics'][native_source['target']]['rules'])-set(native_source['rules'])
            if not claims<=set(terminal_evidence):raise ProgramError('最终金额所引用的独立程序核对义务未按当前真实公式、来源和逐对象检查全部重验',owner='hold_policy',kind='coverage',rules=sorted(claims-set(terminal_evidence)))
            for rid in claims:proof[rid]['execution_evidence']=terminal_evidence[rid]
        direct_scope_check(direct_grain,p,basis)
        direct_rounding_proofs=direct_funding_check(direct_grain,p,obligations,fragment['formula_bindings'])
        for rid,witness in direct_rounding_proofs.items():
            proof[rid]['execution_evidence']=witness
        from bonus_agent.adaptive_record_detail import validate_primary_record_obligations
        validate_primary_record_obligations(p,obligations)
        basis['primary_grain_proof']=direct_grain
    basis['rule_coverage']=proof;basis['data_bindings']=inputs.diagnostics
    if funding_witnesses:basis['actual_funding_reconciliation_proofs']=funding_witnesses
    if assertion_receipts:basis['source_assertion_proofs']={rid:r['execution_evidence'] for rid,r in assertion_receipts.items()}
    if shared_rounding:basis['shared_rounding_proof']=shared_rounding
    if 'report_query_literal_proof' in saved:
        basis['report_count_proof']={'actual_source':saved['report_query_literal_proof'],'compiled_counts':saved['report_query_contract']['compiled_counts']}
    # Roster/output rule decisions are not part of the monetary basis. They
    # are still retained in the full manifest and exported at finalization.
    basis_units={v['unit'] for rid,v in obligations.items() if v['phase'] in BASIS_PHASES or rid in shared_rounding}
    basis['rule_unit_decisions']={k:{'disposition':v['disposition'],'reason':v['reason'],'file':v['source']['file'],'where':v['source']['where']} for k,v in decisions.items() if k in basis_units}
    if 'source_quality' in parts:
        from bonus_agent.source_quality import review_program
        review_program(catalog,p,basis,saved=parts['source_quality'])
    return p,basis,obligations,datasets,fragment


def replay_settlement(catalog,saved,roster,period,*,basis=None,overrides=(),attribution_only=False,prepared=None,exact_records=False):
    kind=saved_plan_kind(saved)
    if kind=='award':
        from bonus_agent.award_planner import replay_settlement as replay_award
        return replay_award(catalog,saved,roster,period,basis=basis,overrides=overrides)
    if kind=='grid':
        from bonus_agent.commission_grid_review import replay_settlement as replay_grid_people
        return replay_grid_people(catalog,saved,roster,period,basis=basis,overrides=overrides)
    # A prepared context exists only inside the same formal run, immediately
    # after complete fresh source/DSL/dual-path basis verification. Do not
    # recompute millions of identical trace rows for every roster candidate.
    if prepared is None:p,current,obligations,datasets,fragment=replay_basis(catalog,saved,period)
    else:
        p,current,obligations,base_datasets,fragment=prepared;datasets=deepcopy(base_datasets)
        if getattr(p,'_basis',None) is not current:raise ProgramError('人员续算上下文不是当前完整核验的项目快照',owner='roster')
    if basis is not None and basis is not current and fingerprint(basis)!=fingerprint(current):raise ProgramError('分配前项目金额、规则及来源回执发生变化',owner='roster')
    if projection_proof:=roster.get('source_pair_projection_proof'):
        from bonus_agent.adaptive_role_matrix import complete_physical_single_role_pairs
        native_rules=_clauses_for(obligations,'roster');native_matrix=recognize_role_matrix(catalog,rule_units(catalog,saved['inventory']),native_rules)
        expected,actual=complete_physical_single_role_pairs(catalog,native_matrix,native_rules,datasets,current,period=period)
        if actual!=projection_proof or any(roster['datasets'].get(k)!=v for k,v in expected.items()):
            raise ProgramError('已保存人员独立投影不能按本批实际名单的完整键、相邻姓名/比例列和实际单位重现；须重新绑定人员来源，不重算已确认项目。',owner='roster',kind='binding',details={'failure_code':'native_roster_pair_projection'})
        for name,witness in actual.items():
            for pair in witness['actual_role_pairs']:
                rec=roster['roles'].get(pair['role'],{}).get('recipients',{})
                if rec.get('dataset')!=name or not any(p.get('name')==pair['name_field'] and p.get('share')==pair['share_field'] for p in rec.get('pairs',[])):
                    raise ProgramError('真实名单中的角色比例列已补齐，但人员公式没有使用这对实际姓名/份额字段；例如非空50%不能被空白默认100%代替。',owner='roster',kind='coverage',rules=pair['rules'],details={'failure_code':'native_roster_pair_unused','actual_pair':pair,'actual_recipient':rec})
    _merge_map(datasets,roster['datasets'],'名单数据集','roster')
    from bonus_agent.adaptive_material_disposition import validate_context_sources
    context_proof=validate_context_sources(catalog,saved['inventory'],datasets,obligations,roster.get('context_sources',{}))
    _validate_data_use(saved['inventory'],datasets,complete=True,context_sources=context_proof)
    from bonus_agent.adaptive_sources import validate_row_scope_authority
    validate_row_scope_authority(datasets,obligations,owner='roster')
    from bonus_agent.adaptive_source_semantics import LEGACY_ROLE_UNIT_VERSIONS
    matrix=None;native=roster.get('native_matrix');historical_units=saved.get('source_semantic_version') in ({None}|LEGACY_ROLE_UNIT_VERSIONS) and not (native or {}).get('unit_contract_version')
    if native:=roster.get('native_matrix'):
        native_rules=_clauses_for(obligations,'roster');matrix=recognize_role_matrix(catalog,rule_units(catalog,saved['inventory']),native_rules,legacy=historical_units)
        if matrix is None:raise ProgramError('当前制度原件不再支持已保存的完整角色比例矩阵',owner='roster',kind='coverage')
        deferred=validate_matrix_scope(matrix,native_rules,datasets,native['scope'])
        rates,source_parameters=compile_matrix_binding(matrix,current,native['binding'])
        explicit_rounding=infer_person_rounding(native_rules)
        if explicit_rounding and any(roster['rounding'][k]!=explicit_rounding[k] for k in ('when','digits')):
            raise ProgramError('人员舍入时点或位数与实际明确原文不一致',owner='roster',kind='coverage',rules=explicit_rounding['rules'])
        if (roster.get('deferred_rules')!=deferred or set(roster['roles'])!=set(rates)
                or any(roster['roles'][k]['rate']!=v['rate'] for k,v in rates.items())
                or any(roster['parameters'].get(k)!=v for k,v in source_parameters.items())):
            raise ProgramError('已保存人员合同与真实制度矩阵、类别或另期条件规则不一致',owner='roster',kind='coverage')
        if native.get('recipient_sources') is not None:
            # Legacy unique-grain contracts retain their frozen evidence.
            # New observed detail grain or multi-name priority clauses must
            # be independently re-proved against current physical sources.
            equivalence=any(any(src.get('actual_text_equivalence') for src in v['sources']) for v in native['recipient_sources'].values())
            observed=any(v.get('actual_wide_key_uniqueness') or any(src.get('actual_text_priority_rules') for src in v['sources'])
                         for v in native['recipient_sources'].values())
            recognized=recognize_native_recipients(catalog,matrix,native_rules,datasets,current,period=period if observed or equivalence else None,allow_current_text_equivalence=equivalence)
            if recognized!=native['recipient_sources'] or any(roster['roles'][k]['label']!=v['label'] or roster['roles'][k]['recipients']!=v['recipients'] for k,v in (recognized or {}).items()):
                raise ProgramError('当前物理名单表头/相邻份额列不再支持已保存的人员来源合同',owner='roster',kind='binding')
        if existing:=native.get('existing_mapping_proof'):
            actual=proven_existing_native_roster(catalog,matrix,native_rules,datasets,current,saved['inventory'],period=period)
            if roster['datasets'] or actual!=existing:raise ProgramError('已保存人员来源复用证据与当前真实完整名单字段或项目键不一致',owner='roster',kind='coverage')
    alias_rules={rid:r for rid,r in obligations.items() if r.get('source_effect')=='role_category_alias_answer'}
    alias_proofs=(matrix or {}).get('category_alias_proofs',{})
    if set(alias_rules)!=set(alias_proofs):
        raise ProgramError('实际类别列答复尚未连接到对应完整角色比例表，须绑定实际适用类别、物理列和角色费率；不能仅登记答复ID',owner='roster',kind='coverage',
            rules=sorted(set(alias_rules)-set(alias_proofs)),details={'failure_code':'role_category_alias_unbound','actual_answers':{k:v.get('role_category_alias_authority') for k,v in alias_rules.items()}})
    parameters=deepcopy(fragment['parameters']);schedules=deepcopy(fragment['schedules'])
    _merge_map(parameters,roster['parameters'],'人员参数','roster');_merge_map(schedules,roster['schedules'],'人员阶梯','roster')
    # The approved basis snapshot must stay unchanged when roster inputs are
    # added. The calculation program's original basis contexts are preserved.
    p.inputs=compile_inputs(catalog,datasets,parameters,schedules,period=period,owner='roster')
    p._index.clear();p._query_cache.clear()
    unit_proofs={}
    if not historical_units:
        from bonus_agent.adaptive_role_units import verify_role_unit_consumers
        unit_proofs=verify_role_unit_consumers(catalog,obligations,roster,matrix)
    roster_plan=canonical_roster({k:roster[k] for k in ('roles','rounding','rules')},period)
    if saved.get('source_semantic_version') in ('actual_source_effects_v9','actual_source_effects_v10','actual_source_effects_v11','actual_source_effects_v12','actual_source_effects_v13','actual_source_effects_v14','actual_source_effects_v15','actual_source_effects_v16','actual_source_effects_v17','actual_source_effects_v18'):
        from bonus_agent.adaptive_reference_evidence import validate_named_recipient_contract
        validate_named_recipient_contract(catalog,obligations,datasets,roster_plan['roles'])
    if stated:=roster.get('source_direct_attribution'):
        actual=source_direct_attribution(catalog,saved,obligations,rule_units(catalog,saved['inventory']))
        if actual!=stated or any(roster[k]!=v for k,v in proven_direct_roster(stated,current).items() if k in ('roles','rounding','rules','distribution_kind','person_program_required')):
            raise ProgramError('直接人员归属合同与当前实际原文、唯一主键或物理身份列不一致',owner='roster',kind='coverage',rules=stated['assignment_rules'])
    if stated:=roster.get('source_primary_attribution'):
        from bonus_agent.adaptive_primary import direct_primary_recipient_contract
        actual=direct_primary_recipient_contract(catalog,saved,current,obligations,datasets)
        if actual is None or actual['proof']!=stated or any(roster.get(k)!=v for k,v in actual['roster'].items()):
            raise ProgramError('已独立计奖员工的直接归属与当前真实姓名、人员主键或本人归属原文不一致',owner='roster',kind='coverage',
                rules=list(stated.get('handoff_rules',{})),details={'failure_code':'direct_primary_identity'})
    p.validate_roster(roster_plan)
    from bonus_agent.adaptive_rounding_contract import validate_shared_attribution
    validate_shared_attribution(current,roster_plan,roster.get('person_program_required'))
    if saved.get('partition_parent_period'):
        from bonus_agent.commission_segments import validate_partition_attribution
        from bonus_agent.commission_revision import period_months
        validate_partition_attribution({'period':period,'months':period_months(period)},
            {'adaptive_basis_contract':saved,'adaptive_roster_contract':roster},current)
    if not roster.get('person_program_required',False):
        explicit_rounding=infer_person_rounding(_clauses_for(obligations,'roster'))
        if explicit_rounding and any(roster_plan['rounding'][k]!=explicit_rounding[k] for k in ('when','digits')):
            raise ProgramError('实际人员归属合同没有落实原文明确的人员舍入时点或位数',owner='roster',kind='coverage',rules=explicit_rounding['rules'],
                details={'failure_code':'funding_rounding_source','actual_rounding':roster_plan['rounding'],'required_rounding':explicit_rounding})
    for r in roster['roles'].values():validate_numeric_literals(r['rate'],r['rules'],obligations,owner='roster')
    # Preserve the real rational contributions across a distinct employee
    # calculation. Reconstructing exact inputs from their Decimal display
    # can move a half-cent across its rounding boundary in both evaluators.
    exact_attribution=exact_records or bool(roster.get('person_plan') or roster.get('person_program_required'))
    settlement=p.settlement(roster_plan,current,overrides=overrides,exact_records=exact_attribution)
    if current.get('primary_grain_proof'):
        from bonus_agent.adaptive_primary import direct_settlement_check
        direct_settlement_check(current['primary_grain_proof'],p,current,settlement,roster)
    if roster.get('distribution_kind')=='direct':
        if len(roster['roles'])!=1 or any(r['destination']!='person' or r['share']!=1 or r['role_rate']!=1 for r in settlement['rows']) or len(settlement['rows'])!=len(current['projects']):
            raise ProgramError('直接归属模式要求每个项目/订单仅一个真实人员，全部归属、不使用权重分配',owner='roster',kind='contract')
    if not attribution_only:
        person_plan=roster.get('person_plan')
        if roster.get('person_program_required',False) and not person_plan:raise ProgramError('人员层有效计算未编译，不能把基础归属金额当最终实发',owner='roster',kind='coverage')
        pm={};pk=[];shared_rounding={}
        if person_plan:
            canonical_program(person_plan['program'],period)
            pm=person_plan['program']['metrics'];pk=person_plan['program']['population']['keys']
            for m in pm.values():validate_numeric_literals(m['expr'],m['rules'],obligations,owner='roster')
            from bonus_agent.adaptive_rounding_contract import validate_shared_rounding,shared_rounding_coverage
            def validate_person(person):
                validate_funding_rounding(person,obligations,phase='roster',formula_bindings=roster['formula_bindings'])
                shared_rounding.update(validate_shared_rounding(person,obligations,roster['formula_bindings'],person=True,attribution=roster_plan['rounding']))
            settlement=apply_person_program(p.inputs,current,settlement,person_plan,period,program_validator=validate_person)
            all_people=[rid for rid,r in obligations.items() if r['phase'] in ('roster','export') and re.search(r'(?:人员|员工|个人)(?:主)?表[^。；;]{0,40}(?:全部输出|全员输出|所有人员|零奖金|无订单|无项目)|(?:所有|全体|全部)人员[^。；;]{0,30}(?:输出|发放)',r['quote'])]
            if all_people:
                population=person_plan['program']['population'];master=p.inputs.datasets.get(population['dataset'])
                actual=sum(x['destination']=='person' for x in settlement['people'])
                if master is None or actual!=len(master.rows):
                    raise ProgramError('实际原文要求完整人员主表含零金额对象；人员核算全集不能只用有归属记录的员工或过滤原始主表',owner='roster',kind='coverage',rules=all_people,
                                       details={'population_dataset':population['dataset'],'source_rows':len(master.rows) if master else None,'actual_people':actual})
        verify_parameter_usage(roster['parameters'],roster['schedules'],{'roles':roster['roles'],'person':person_plan},obligations,owner='roster')
        worked={}
        if 'worked_examples' in roster:
            from bonus_agent.adaptive_role_matrix import recipient_worked_examples
            worked=recipient_worked_examples(obligations)
            if worked!=roster['worked_examples']:
                raise ProgramError('实际原文的角色份额示例证明已变化，不能继续沿用旧例或把示例金额当成本期金额',owner='roster',kind='coverage',
                    rules=list(worked),details={'failure_code':'recipient_worked_example'})
        components={'roster':{k:v for k,v in roster.items() if k!='native_matrix'}}
        proof=coverage(obligations,components,phases=['roster'],formula_bindings=roster['formula_bindings'],metrics=p.metrics,
                   parameters=p.inputs.parameters,keys=p.keys,roles=roster['roles'],person_metrics=pm,person_keys=pk,
                   required_ids=set(obligations)-set(shared_rounding)-set(worked) if shared_rounding or worked else None)
        if worked:
            # The real policy still has to be attached to an actual roster
            # component. Only the explicitly illustrative numeric equality
            # is a validation proof rather than a production formula.
            examples=coverage(obligations,components,phases=['roster'],required_ids=set(worked),validate_literals=False)
            for rid,witness in worked.items():examples[rid]['execution_evidence']=witness
            proof.update(examples);settlement['recipient_worked_examples']=deepcopy(worked)
        if shared_rounding:
            proof.update(shared_rounding_coverage(obligations,shared_rounding,'roster'))
            settlement['shared_rounding_proof']=shared_rounding
        if unit_proofs:
            settlement['role_unit_proofs']=unit_proofs
            for rid in {rid for v in unit_proofs.values() for rid in v['policy_rules']}:
                if rid in proof:proof[rid]['execution_evidence']={'kind':'actual_role_unit_consumers','parameters':{k:v for k,v in unit_proofs.items() if rid in v['policy_rules']}}
        for rid,witness in alias_proofs.items():
            if rid in proof:proof[rid]['execution_evidence']={'kind':'actual_native_role_category_consumer',
                'source':witness,'actual_matrix_binding':native['binding'],
                'active_parameters':sorted(k for k,v in source_parameters.items() if rid in v['rules'])}
        for deferred in roster.get('deferred_rules',[]):
            for rid in deferred['rules']:proof[rid]['applicability']=deferred
        settlement['rule_coverage']=proof
        if roster.get('source_direct_attribution'):settlement['source_direct_attribution']=deepcopy(roster['source_direct_attribution'])
        if roster.get('source_primary_attribution'):settlement['source_primary_attribution']=deepcopy(roster['source_primary_attribution'])
        settlement['deferred_rules']=deepcopy(roster.get('deferred_rules',[]))
        if native:
            settlement['native_role_proof']={'binding':native['binding'],'vectors':matrix['vectors'],'role_rows':matrix['rows'],
                'recipient_sources':native.get('recipient_sources'),**({'unit_evidence':matrix['unit_evidence']} if 'unit_evidence' in matrix else {}),
                **({'category_alias_proofs':alias_proofs} if alias_proofs else {}),
                **({'existing_mapping_proof':native['existing_mapping_proof']} if native.get('existing_mapping_proof') else {})}
    settlement['input_parameter_evidence']={k:v for k,v in p.inputs.parameter_evidence.items() if k not in current['parameter_evidence']}
    if context_proof:settlement['source_dispositions']=context_proof
    if projection_proof:settlement['source_pair_projection_proof']=deepcopy(projection_proof)
    return p,current,settlement,obligations


def replay_output_evidence(catalog,program,basis,settlement,obligations,state):
    """Verify report-only evidence against the same fresh frozen calculation.

    Called by formal acceptance and segmented consolidation, not model input.
    No old report amount or record flag can become the recomputation source.
    """
    from bonus_agent.adaptive_record_detail import record_output_rules,ordinary_output_rules,build_record_details
    from bonus_agent.adaptive_outcome import requested_outcome_fields,build_outcome_explanations
    from bonus_agent.adaptive_export import validate_layout,verify_explicit_output_fields
    from bonus_agent.adaptive_report_contract import derive_report_requirements,enforce_report_requirements,report_context
    rules=_clauses_for(obligations,'export');layout=deepcopy(state.get('adaptive_output_contract') or {});record_rules=record_output_rules(rules);result={}
    if record_rules or layout.get('record_views'):
        details=build_record_details(program,basis,layout.get('record_views'),record_rules,catalog=catalog)
        if details['digest']!=(state.get('adaptive_record_detail_proof') or {}).get('digest'):
            raise ProgramError('逐条记录报表的完整物理源及查询重放与正式回执不一致',owner='export',kind='arithmetic',details={'failure_code':'record_detail_arithmetic'})
        result['record_details']=details
    fields=requested_outcome_fields(ordinary_output_rules(rules,record_rules)) if basis.get('primary_grain_proof') else []
    if fields or state.get('adaptive_outcome_proof'):
        details=build_outcome_explanations(program,basis,fields)
        if not details or details['digest']!=(state.get('adaptive_outcome_proof') or {}).get('digest'):
            raise ProgramError('员工结果说明的真实执行分支重放与正式回执不一致',owner='export',kind='arithmetic',details={'failure_code':'outcome_explanation'})
        result['outcome_explanations']=details
    if layout:
        metrics,scope=report_context(state)
        current_projection=bool((layout.get('report_requirements') or {}).get('source_projections'))
        values={}
        requirements=derive_report_requirements(obligations,basis,settlement,metrics,scope,state['period'],
            program=program if current_projection else None,catalog=catalog if current_projection else None,projection_values=values)
        enforce_report_requirements(layout,basis,settlement,requirements,metrics,repair=False)
        validate_layout(layout,basis,settlement,result.get('record_details'),result.get('outcome_explanations'),source_projections=requirements.get('source_projections',[]))
        if values:result['source_projections']=values
        verify_explicit_output_fields(layout,basis,settlement,obligations)
    return result


def validate_scope_contract(cat,inventory,rules,period,v,*,parent_period=None,event=None,direct_proof=None):
    """The real primary binding gate, shared by compilation and replay tests."""
    event=event or (lambda *args,**kwargs:None);scope_rules=_clauses_for(rules,'scope_mapping')
    contract(v,required=('datasets','population'),label='项目范围绑定',owner='scope_mapping')
    from bonus_agent.adaptive_sources import validate_unpivot_shapes,validate_dataset_container_shapes
    validate_dataset_container_shapes(v['datasets'],owner='scope_mapping')
    validate_unpivot_shapes(v['datasets'],owner='scope_mapping')
    scope_proofs=[]
    # A legacy draft may cite a document's own applicability note as a
    # population filter. The current semantic contract owns it separately.
    if isinstance(v.get('population'),dict) and isinstance(v['population'].get('rules'),list):
        removed=[rid for rid in v['population']['rules'] if rules.get(rid,{}).get('source_effect') in ('self_document_scope_limit','self_document_registered_scope_limit')]
        if removed:
            v['population']['rules']=[rid for rid in v['population']['rules'] if rid not in removed]
            proof={'kind':'document_scope_not_population_filter','actual_rules':{rid:rules[rid]['quote'] for rid in removed},'responsible_phase':'reference_mapping'}
            scope_proofs.append(proof);event('scope_mapping/document_scope_reference_removed',True,proof)
    if identities:=normalize_dataset_source_identities(cat,v['datasets'],owner='scope_mapping'):
        proof={'kind':'physical_sheet_identities','resolved_sources':identities,'reason':'真实来源ID与工作簿名、表名及物理列位置唯一对应；未修改任何列映射、规则或金额。'}
        scope_proofs.append(proof);event('scope_mapping/physical_sheet_identities',True,proof)
    canonical_program(v,period)
    from bonus_agent.adaptive_scope import normalize_primary_projection,normalize_exact_numeric_predicates
    if projection:=normalize_primary_projection(v,rules):
        scope_proofs.append(projection);event('scope_mapping/physical_primary_projection',True,projection)
    if changes:=normalize_primary_key_occurrences(cat,v,rules):
        event('scope_mapping/explicit_column_occurrence',True,{'changes':changes,'reason':'原文明示主键字段的实际列次序；保留两个物理原值，纠正跨来源绑定，不改业务身份或金额规则'})
    from bonus_agent.explicit_source_binding import attach_explicit_bindings
    if bindings:=attach_explicit_bindings(cat,v,rules):
        event('scope_mapping/explicit_source_bindings',True,{'changes':bindings,
            'reason':'本批有效答复逐列指明了主表取数位置，与当前原件的表头和已绑定字段一致。仅补充引用，不改变取数范围和金额。'})
    links=apply_actual_source_rule_links(cat,v,v['datasets'],rules)
    if physical:={x['rule']:x['physical_binding_evidence'] for x in links if x.get('physical_binding_evidence')}:
        event('scope_mapping/physical_binding_evidence',True,{'proofs':physical,'reason':'实际原文共享真实物理绑定，不依赖模型是否重复写规则ID'})
    _validate_data_use(inventory,v['datasets'])
    _validate_global_bindings(cat,inventory,rules,v['datasets'],owner='scope_mapping')
    from bonus_agent.adaptive_source_assertions import apply_quality_contracts
    if quality:=apply_quality_contracts(cat,v['datasets'],rules,owner='scope_mapping'):
        event('scope_mapping/global_input_quality',True,{'proofs':quality,'reason':'实际原文全局数据校验作用于全部匹配物理列，不依赖模型在每列手写相同规则'})
    from bonus_agent.adaptive_object_plan import verify_source_plan
    if plan:=verify_source_plan(cat,inventory,rules,v):
        if plan.get('exact_primary_object') or plan.get('declared_physical_schemas') or plan.get('primary_reference_lookups'):
            scope_proofs.append({'kind':'cross_phase_source_plan','proof':plan})
            event('scope_mapping/actual_object_plan_verified',True,{'actual_population':v['population'],'proof':plan})
    main=v['datasets'].get(v['population'].get('dataset'),{})
    if main.get('purpose')=='lookup' or any(inventory['sheets'][s['sheet']]['kind']=='rule' for s in main.get('sources',[])):
        raise ProgramError('实际项目主集合不能由制度/费率参数表生成',owner='scope_mapping',kind='coverage')
    if repaired:=normalize_full_period_population(v,scope_rules,period):
        event('scope_mapping/selected_period_normalization',True,{'changes':repaired,'reason':'实际原文明示完整所选核算期交易参与；纠正误把期间结束月当全期的筛选，保留其他业务排除条件'})
    enforce_population_period(v['population'],main.get('fields',{}))
    if parent_period:
        from bonus_agent.commission_segments import validate_segment_metrics
        validate_segment_metrics(v,period,{},owner='scope_mapping')
    apply_literal_source_exclusions(cat,v,scope_rules)
    v['population']['where'],equivalence=normalize_exact_numeric_predicates(v['population']['where'],main.get('fields',{}))
    if equivalence:scope_proofs.append(equivalence);event('scope_mapping/exact_predicate_normalization',True,equivalence)
    from bonus_agent.adaptive_rules import attach_empty_population_policy
    attach_empty_population_policy(v['population'],scope_rules)
    from bonus_agent.adaptive_sources import normalize_relationship_scopes,validate_row_scope_authority
    if changes:=normalize_relationship_scopes(v['datasets'],rules,owner='scope_mapping'):
        event('scope_mapping/relationship_period',True,{'proofs':changes,'action':'只限定原文明示的关联校验期间，保留真实历史明细与本期完整性检查'})
    validate_row_scope_authority(v['datasets'],rules,owner='scope_mapping')
    p=_compile_prefix(cat,v['datasets'],v['population'],_empty_fragment(),period,allow_unbound=True)
    if direct_proof:
        from bonus_agent.adaptive_primary import direct_scope_check
        direct_scope_check(direct_proof,p,p._basis)
    validate_explicit_zero_exclusion(cat,v,scope_rules,p)
    partition_proof=validate_primary_source_month_partitions(cat,v,rules)
    v['population']['rules']=list(dict.fromkeys(v['population']['rules']+primary_population_invariants(scope_rules)+list(partition_proof)))
    if partition_proof:event('scope_mapping/source_month_partitions',True,{'proof':partition_proof,'reason':'原文月段、实际源文件和所有物理行已核对，不需要模型生成SQL式月份检查'})
    from bonus_agent.adaptive_population_closure import verify_primary_population_membership
    if membership:=verify_primary_population_membership(cat,v,rules,period,p,partition_proof,allow_repair=True):
        if membership.get('normalized_month_predicate'):
            p=_compile_prefix(cat,v['datasets'],v['population'],_empty_fragment(),period,allow_unbound=True)
            actual=verify_primary_population_membership(cat,v,rules,period,p,partition_proof)
            if actual is None:raise ProgramError('自动修复后无法重新证明实际主集合完整性',owner='scope_mapping',kind='coverage')
            membership['actual_recompiled_membership']=actual
            validate_explicit_zero_exclusion(cat,v,scope_rules,p)
            if direct_proof:
                from bonus_agent.adaptive_primary import direct_scope_check
                direct_scope_check(direct_proof,p,p._basis)
        scope_proofs.append(membership);event('scope_mapping/actual_population_membership',True,membership)
    try:
        coverage(rules,{'scope_mapping':v},phases=['scope_mapping'],keys=p.keys)
    except ProgramError as exc:
        if exc.kind=='coverage' and exc.details.get('missing'):
            primary=v['datasets'][v['population']['dataset']]
            primary_sheets={s['sheet'] for s in primary['sources']}
            # Real physical sources let the responsibility reviewer separate
            # a local reference-table exclusion from a primary-record filter.
            exc.details['actual_primary_sources']=[{'file':cat.sheet(s).file,'sheet':cat.sheet(s).name,'id':s['sheet']} for s in primary['sources']]
            exc.details['named_source_targets']={rid:[{'file':sh.file,'sheet':sh.name,'id':sid,'is_primary':sid in primary_sheets} for sid,sh in cat.sheets.items()
                if any(normalized(name)==normalized(sh.file) for name in re.findall(r'《([^》]+)》',rules[rid]['quote']))]
                for rid in exc.details['missing'] if rid in rules}
        raise
    return p,scope_proofs


def validate_reference_contract(cat,inventory,rules,period,scope,v,*,authority_proofs=None,event=None,parent_period=None,review_observations=None,review_key_observations=None):
    """Real reference binding gate, including executable source authority evidence."""
    event=event or (lambda *args,**kwargs:None);datasets=deepcopy(scope['datasets'])
    contract(v,required=('datasets','checks'),optional=('structural_checks','authority_proofs','history_contract','source_checks','source_check_proofs','workflow_overview_proofs'),label='参考源绑定',owner='reference_mapping')
    from bonus_agent.adaptive_sources import validate_unpivot_shapes,validate_dataset_container_shapes
    # Never allow an empty object/string or malformed item to become an
    # empty list while preparing optional reference evidence.
    if not isinstance(v['checks'],list) or any(not isinstance(c,dict) for c in v['checks']):
        raise ProgramError('检查项 checks 必须是检查对象列表；没有检查项时请提交 []。',owner='reference_mapping',kind='contract')
    validate_dataset_container_shapes(v['datasets'],owner='reference_mapping')
    validate_unpivot_shapes(v['datasets'],owner='reference_mapping')
    if identities:=normalize_dataset_source_identities(cat,v['datasets'],owner='reference_mapping'):
        event('reference_mapping/physical_sheet_identities',True,{'resolved_sources':identities,'reason':'由实际原件的唯一来源身份恢复合同S编号，不改变列映射或规则。'})
    from bonus_agent.adaptive_reference_evidence import prepare_authoritative_key_views,explicit_recipient_sources,attach_confirmed_existing_relationships
    absent=[a for a in explicit_recipient_sources(cat,rules) if not a['source_present']]
    if absent:
        raise ProgramError('本批实际人员规则指定的名单原件没有出现在当前材料中，不能改用旧底稿的金额或名单',owner='reference_mapping',kind='material',rules=[a['rule'] for a in absent],details={'failure_code':'recipient_source_authority','actual_material_conflict':True,'required_file':absent[0]['file'],'missing_sources':absent})
    if projected:=prepare_authoritative_key_views(cat,scope,v,rules):
        event('reference_mapping/authoritative_key_projection',True,{'proofs':projected,'action':'根据实际人员来源原文修正参考键视图；未编制个人份额或金额，完整当前合同仍需独立复核'})
    if confirmations:=attach_confirmed_existing_relationships(cat,scope,v,rules):
        event('reference_mapping/confirmed_existing_relationship_authority',True,{'proofs':confirmations,
            'action':'真实答复确认了当前候选已经存在的原件物理关联，补齐新答复的执行引用；完整合同仍需当前程序校验及新的独立审核。'})
    from bonus_agent.snapshot_identity import attach_snapshot_identities
    if identified:=attach_snapshot_identities(cat,scope,v,rules,period):
        event('reference_mapping/snapshot_identity',True,{'proofs':identified,
            'action':'原表同一名称下有多笔金额，已补读唯一且完整的同类编码列以核对明细。保留全部行，仍按原规则分组，提交完整候选独立复核。'})
    from bonus_agent.adaptive_history import prepare_history_contract
    history_normalization={}
    if history:=prepare_history_contract(cat,inventory,rules,period,scope,v,parent_period=parent_period,normalized_projection=history_normalization):
        event('reference_mapping/actual_history_coverage',True,{'proof':history,'action':'独立核对历史原件真实月份、当期分组销售和必要字段；后续按每个实际对象月执行累计与实际活动月份分母'})
    if history_normalization:event('reference_mapping/generated_history_projection_ownership',True,{'proof':history_normalization,
        'action':'实际累计历史为仅含月份、分组和金额的专用明细投影；重新从实际原件校验，不强加项目唯一性，不改变真实行或金额；其他规则所需字段另行绑定。'})
    links=apply_actual_source_rule_links(cat,scope,v['datasets'],rules)
    if physical:={x['rule']:x['physical_binding_evidence'] for x in links if x.get('physical_binding_evidence')}:
        event('reference_mapping/physical_binding_evidence',True,{'proofs':physical,'reason':'已核验全部实际来源、物理列、键和原始空值策略；同一绑定可证明多条规则'})
    normalize_reference_relationships(scope,v,rules,catalog=cat)
    if changes:=normalize_unbacked_reference_domains(scope,v,rules,catalog=cat):
        event('reference_mapping/source_domain_normalization',True,{'changes':changes,'reason':'原始字段类型不代表任意上/下限；保留实际来源及原文义务，不增加未经授权的数据值限制'})
    from bonus_agent.adaptive_source_assertions import apply_quality_contracts,source_assertion_receipts
    apply_quality_contracts(cat,v['datasets'],rules,owner='reference_mapping')
    from bonus_agent.adaptive_sources import normalize_relationship_scopes
    if changes:=normalize_relationship_scopes(v['datasets'],rules,owner='reference_mapping'):
        event('reference_mapping/relationship_period',True,{'proofs':changes,'action':'原文限定的是身份校验期间，不删除历史原件或改变本期必需关联'})
    data=deepcopy(datasets);_merge_map(data,v['datasets'],'数据集','reference_mapping');_validate_data_use(inventory,data)
    layout_receipts=_validate_global_bindings(cat,inventory,rules,data,owner='reference_mapping',complete=True)
    checked=deepcopy(data);quality=apply_quality_contracts(cat,checked,rules,owner='reference_mapping',complete=True)
    if checked!=data:
        changed=next(k for k in data if data[k]!=checked[k]);raise ProgramError('全局数据校验尚未进入实际绑定合同，应返回真实源生产节点补正',owner='scope_mapping' if changed in scope['datasets'] else 'reference_mapping',kind='coverage',dataset=changed)
    from bonus_agent.reference_comparison import compile_comparisons
    comparisons=compile_comparisons(cat,scope,data,rules,v['checks'])
    removed,_=normalize_unbacked_sign_checks(v,rules)
    if removed:event('reference_mapping/source_check_normalization',True,{'removed_unbacked_checks':removed,'action':'保留已有真实粒度、字段、参考关联及全部原文校验义务；不增加无来源正负限制'})
    normalize_reference_checks(scope,v,rules,catalog=cat)
    canonical_program(v,period)
    normalize_reference_checks(scope,v,rules,catalog=cat)
    if comparisons:
        if any(sum(isinstance(c,dict) and c.get('id')==ident for c in v['checks'])!=1 for ident in comparisons):
            raise ProgramError('跨表核对未保留在实际可执行检查中',owner='reference_mapping',kind='coverage')
        event('reference_mapping/compare_by_key',True,{'compiled_checks':comparisons,
            'action':'已按完整对象键生成属性检查，接下来对全部入选对象执行并独立审核。'})
    for check in v['checks']:
        contract(check,required=('id','expr','message','rules'),optional=('owner',),label='补充源真实校验',owner='reference_mapping')
        if not isinstance(check['expr'],dict):raise ProgramError(f'{check["id"]} 必须为可执行布尔表达式 JSON，不能用文字或常量伪造检查；已有实际relationships无需重复检查',owner='reference_mapping',kind='contract',rules=check['rules'])
        def unknown_ops(expr):
            if isinstance(expr,dict):
                here={str(expr['op'])} if 'op' in expr and (not isinstance(expr['op'],str) or expr['op'] not in OPERATORS) else set()
                return here.union(*(unknown_ops(x) for x in expr.values()))
            if isinstance(expr,list):return set().union(*(unknown_ops(x) for x in expr))
            return set()
        if bad:=unknown_ops(check['expr']):
            raise ProgramError(f'参考检查 {check["id"]} 使用未支持的运算 {sorted(bad)}；请核对该检查对应的原文义务，已有真实grain、fields或relationships验证的约束无需伪造第二次运算。仍存在实际独立义务时，用受支持表达式或真实字段约束实现。',
                               owner='reference_mapping',kind='contract',rules=check['rules'],details={'check':check,'supported_ops':list(OPERATORS)})
        check['owner']='reference_mapping'
    # The program owns actual authority proof; a model cannot declare it
    # passed or substitute a made-up proof. The underlying financial clauses
    # remain in their real calculation phases and require full coverage.
    v.pop('authority_proofs',None)
    if authority_proofs:v['authority_proofs']=deepcopy(authority_proofs)
    # Compile the actual merged data now: all explicit foreign-key
    # targets and cardinalities must work before formula requests.
    if v['checks']:
        probe=_empty_fragment();probe['checks']=v['checks']
        from bonus_agent.reference_keys import reference_key_evidence
        compiled=_compile_prefix(cat,data,scope['population'],probe,period,calculate=False,owner='reference_mapping')
        try:
            compiled.basis()
        except ProgramError as exc:
            if exc.details.get('failure_code') in ('lookup_empty','lookup_duplicate'):
                if observed:=reference_key_evidence(cat,data,compiled,exc):
                    exc.details['reference_key_evidence']=observed
            if exc.details.get('conflict_examples'):
                from bonus_agent.reference_conflicts import exclusion_evidence
                evidence=exclusion_evidence(cat,data,rules,exc)
                if evidence:
                    exc.details['reference_exclusion_evidence']=evidence
            raise
        if review_key_observations is not None:
            review_key_observations.extend(reference_key_evidence(cat,data,compiled))
        inputs=compiled.inputs
    else:inputs=compile_inputs(cat,data,{}, {},period=period,owner='reference_mapping')
    v.pop('source_check_proofs',None)  # a proposed receipt is never authority
    v.pop('workflow_overview_proofs',None)
    duplicates={}
    receipts=source_assertion_receipts(cat,inventory,rules,data,inputs,layout_receipts,quality,population=scope['population'],period=period,source_checks=v.get('source_checks'),redundant_checks=duplicates,workflow_overview=True)
    if overview:={rid:p for rid,p in receipts.items() if p['execution_evidence']['kind']=='processing_overview'}:
        v['workflow_overview_proofs']=overview
    if duplicates:
        for rid in duplicates:v['source_checks'].pop(rid)
        if not v['source_checks']:v.pop('source_checks')
        event('reference_mapping/verified_source_check_ownership',True,{'duplicates':duplicates,
            'action':'同一完整原文已由程序使用实际原件证明；删除模型的重复证明声明，不删除来源义务、实际字段、数据集或后续资金依赖。独立审核按实际程序回执核对。'})
    if v.get('source_checks'):v['source_check_proofs']={rid:receipts[rid] for rid in v['source_checks']}
    if receipts:event('reference_mapping/source_assertion_receipts',True,{'proofs':receipts,'reason':'使用实际全量数据和当前程序验证回执，既不复制绑定也不造恒真检查'})
    coverage(rules,{'scope_mapping':scope,'reference_mapping':v},phases=['reference_mapping'],program_evidence=receipts)
    if review_observations is not None:
        from bonus_agent.source_proofs import duplicate_key_observations
        measured = duplicate_key_observations(cat,data,inputs,scope['population'],period)
        if measured:
            review_observations.extend(measured)
            event('reference_mapping/duplicate_key_measurements',True,{'comparisons':measured,
                'action':'只对同一批入选明细逐列比较各表真实命中情况，供独立复核。未变更取数、规则或金额。'})
    return receipts


class AdaptiveCompiler:
    def __init__(self,catalog,period,request,event,state,*,memory=None):
        self.catalog=catalog;self.period=period;self.request=request;self.event=event;self.state=state
        self.memory=memory

    def ask(self,name,owner,data,prompt,validate,**options):
        if name.startswith('adaptive/award_scope/') and getattr(self,'scope_evidence',None):
            options['scope_evidence']=self.scope_evidence
        if scope:=self.state.get('business_scope'):
            from bonus_agent.scenarios.scope import scope_note
            data={**data,'business_scope':deepcopy(scope)}
            guidance=scope_note(scope);prompt+='\n'+guidance
            if options.get('review_instructions') is not None:options={**options,'review_instructions':options['review_instructions']+'\n'+guidance}
        return self.request(name,data,prompt,validate,owner=owner,**options)

    def preflight_residual_funding_boundary(self,rules,witness):
        """A complete known funding core must not silently degrade because
        an additional original clause has a possibly different owner.

        Independently reassess only those unclassified clauses, once for
        the actual input/rule/answer version. A genuine extra funding rule
        remains in the generic contract; it is never discarded.
        """
        missing=witness.get('unclassified_rules',[])
        if not witness.get('core_complete') or not missing:return
        signature=fingerprint({'identity':self.state.get('identity'),'rules':rules,
            'revision':self.state.get('revision_id',''),'active_rules':self.state.get('active_rules',[]),
            'answers':[(q.get('id'),q.get('answer'),q.get('withdrawn')) for q in self.state.get('questions',[]) if q.get('answer')]})
        reviewed=self.state.setdefault('funding_preflight_reviews',{})
        if signature in reviewed:return
        diagnostic=ProgramError('原文已经证明完整项目资金计算结构，但另有条款尚未确定是否属于项目资金阶段',
            owner='hold_policy',kind='coverage',rules=missing,details={'missing':missing,'preflight_residual_funding':witness,
                'failure_code':'rule_ownership','action':'先核对实际额外条款责任，不退回整段金额公式重新编制'})
        moved=self.repair_rule_ownership(diagnostic)
        reviewed[signature]={'rules':list(missing),'status':'MOVED' if moved else 'RETAINED','moved':deepcopy(moved)}
        self.event('adaptive/hold_policy/residual_preflight',True,{'witness':witness,'review':reviewed[signature],
            'action':'保留全部原文，重验受影响责任节点' if moved else '真实额外资金义务保留在当前阶段，按受支持通用合同完整验证，不重复进行同一责任审查'})
        if moved:
            diagnostic.details['preflight_moved']=moved
            raise diagnostic

    @staticmethod
    def _ownership_clause_identity(clause):
        # An ownership correction is not permission to change the actual
        # wording, quantity, formula, or business meaning of a source rule.
        return fingerprint({k:clause.get(k) for k in ('quote','meaning','kind','formula')})

    def _apply_rule_ownership_overrides(self,units,proposals,answer_key):
        result=deepcopy(proposals)
        from bonus_agent.commission_chain import ownership_route_epoch,ownership_route_material_epoch
        from bonus_agent.adaptive_audit import deep_receipt
        inherited=self.state.get('prior_rule_route_overrides',{});epoch=ownership_route_epoch(self.state)
        same_material=inherited.get('material_epoch')==ownership_route_material_epoch(self.state)
        prior=inherited.get('records',{}) if inherited.get('epoch')==epoch or same_material else {}
        routes={rid:(p.get('record',{}),p.get('spec',{}),p.get('receipt',{}),True,
                    same_material and p.get('origin_epoch',inherited.get('epoch'))!=epoch) for rid,p in prior.items()}
        routes.update({rid:(record,self.state.get('specs',{}).get(record.get('task'),{}),self.state.get('receipts',{}).get(record.get('task'),{}),False,False)
                       for rid,record in self.state.get('adaptive_rule_route_overrides',{}).items()})
        for rid,(record,actual,receipt,archived,later_answer) in routes.items():
            uid,_,ordinal=rid.rpartition(':')
            unit=units.get(uid);selected=result.get(uid)
            from bonus_agent.adaptive_questions import answer_route_flexible
            if not unit or unit.get('authority') and not answer_route_flexible(unit) or not selected or not ordinal.isdigit():continue
            if (not archived and record.get('identity')!=self.state.get('identity')) or (record.get('answer_key')!=answer_key and not later_answer) or record.get('source_digest')!=fingerprint(unit):continue
            if archived and not deep_receipt(receipt):continue
            assignment=actual.get('assignments',{}).get(rid) if isinstance(actual,dict) else None
            if receipt.get('status')!='PASS' or receipt.get('reviewer') in (None,'程序') or receipt.get('output')!=fingerprint(actual) or assignment!=record.get('assignment'):continue
            index=int(ordinal)-1
            clauses=selected.get('clauses',[])
            if not 0<=index<len(clauses) or self._ownership_clause_identity(clauses[index])!=record.get('clause_digest'):continue
            clauses[index].update(level=assignment['level'],operation=assignment['operation'])
            clauses[index].pop('phase',None)
            if archived and rid not in self.state.setdefault('adaptive_revalidated_routes',{}):
                proof={'original_task':record.get('task'),'actual_source_digest':record['source_digest'],'actual_review_digest':fingerprint(receipt),
                    'old_phase':record['old_phase'],'new_phase':record['new_phase'],'same_original_clause':True,'new_answer_epoch':later_answer,'action':'同组织、材料、实际规则版本及逐条原文义务；仅重验原真实独立责任分配，不继承金额、审批或跳过当前完整覆盖和复核'}
                self.state['adaptive_revalidated_routes'][rid]=proof
                self.event('adaptive/rules/previous_route_revalidated',True,{'rule':rid,**proof})
        return result

    def repair_rule_ownership(self,exc):
        """A missing execution link can reveal an upstream ownership error.

        The normal node repair cannot fix a calculation assigned to physical
        binding. Revisit only the actual missing rules, obtain independent
        source-backed routing decisions, and preserve every original clause.
        This is an automatic case-local technical repair, not a financial
        revision, inferred formula, bypass of coverage, or human approval.
        """
        context=getattr(self,'_rule_ownership_context',None)
        if exc.owner not in BASIS_PHASES or context is None:return {}
        missing=exc.details.get('missing') if exc.kind=='coverage' else None
        if not missing and exc.kind in ('contract','coverage','binding') and exc.details.get('local_attempts_exhausted'):
            missing=exc.details.get('ownership_candidates')
        if not isinstance(missing,list) or not missing:return {}
        units,proposals,obligations,answer_key=context
        source_effects=self.state.get('adaptive_source_semantics',{}).get('units',{})
        fixed={(uid,normalized(e['quote'])) for uid,unit in source_effects.items() for e in unit.get('effects',[])}
        from bonus_agent.adaptive_questions import answer_route_flexible
        targets={rid:obligations[rid] for rid in missing if rid in obligations and obligations[rid]['phase']==exc.owner
                 and (not units[obligations[rid]['unit']].get('authority') or answer_route_flexible(units[obligations[rid]['unit']]))
                 and (obligations[rid]['unit'],normalized(obligations[rid]['quote'])) not in fixed}
        if not targets:return {}
        history=self.state.setdefault('adaptive_rule_route_attempts',[])
        signature=fingerprint({'phase':exc.owner,'rules':targets,'sources':{r:fingerprint(units[x['unit']]) for r,x in targets.items()},'answers':answer_key})
        previous=next((x for x in history if x['signature']==signature),None)
        if previous and previous.get('status')!='REVIEWING':return {}
        # A clause may be independently re-routed at most twice; never chase
        # the same obligation around stages to make a coverage error vanish.
        if any(sum(rid in x.get('moved',{}) for x in history)>=2 for rid in targets):return {}
        task='adaptive/rule_ownership/'+signature[:16]
        attempt=previous or {'signature':signature,'task':task,'failed_phase':exc.owner,'missing':list(targets),'status':'REVIEWING'}
        if not previous:history.append(attempt)
        def explicitly_physical(r):
            q=r['quote']
            return bool(r.get('binding_assertions') or r['operation'] in ('binding','validation') and
                        (re.search(r'表头|列名|字段名|外键|主键|关联键|唯一键|物理列|原始列|第\d+列',q) or
                         re.search(r'匹配|关联',q) and re.search(r'按.{0,40}(?:键|编码|编号|字段|列)',q)))
        from bonus_agent.adaptive_primary import DIRECT
        personal={rid:p for rid,r in targets.items() if not r.get('formula') and units[r['unit']].get('primary_grain')!=DIRECT
                  and (p:=explicit_person_award_action(r['quote']))}
        def reassign(v):
            contract(v,required=('assignments',),label='缺失规则实际责任复核',owner='scope_mapping')
            if not isinstance(v['assignments'],dict) or set(v['assignments'])!=set(targets):
                raise ProgramError('规则责任复核必须逐一覆盖本次真实缺失条款ID，不得新增或删除',owner='scope_mapping',kind='coverage',details={'expected':list(targets)})
            revised=deepcopy(proposals)
            for rid,a in v['assignments'].items():
                from bonus_agent.adaptive_rules import canonical_rule_route
                contract(a,required=('reason',),optional=('level','operation','effect','phase'),label=f'{rid} 责任归属',owner='scope_mapping')
                if not isinstance(a['reason'],str) or not a['reason'].strip():
                    raise ProgramError(f'{rid} 责任归属缺少原文依据',owner='scope_mapping',kind='contract',rules=[rid],details={'failure_code':'rule_assignment_protocol','field':'reason','received':a.get('reason')})
                level,operation=canonical_rule_route(a.get('level'),a.get('operation'),effect=a.get('effect'),rule_id=rid)
                if 'phase' in a and a['phase'] not in PHASES:
                    raise ProgramError('责任复核返回的阶段名称不在实际执行协议中',owner='scope_mapping',kind='contract',rules=[rid],details={'failure_code':'rule_assignment_protocol','received_phase':a['phase'],'allowed_phases':list(PHASES)})
                # A redundant known phase is advisory only. The executable
                # phase is always derived from actual source/level/action.
                a.pop('phase',None)
                if level=='person' and rid in personal:operation=personal[rid]['operation']
                # The reviewer edits this assignment, while the executable
                # clause below only consumes level and operation. Retain the
                # validated effect in the assignment for the next review.
                a.update(level=level,operation=operation)
                rule=targets[rid];uid=rule['unit'];index=int(rid.rsplit(':',1)[1])-1
                clause=revised[uid]['clauses'][index]
                clause.update(level=a['level'],operation=a['operation']);clause.pop('phase',None)
            canonical,new_rules,_=canonicalize_reviewed_rule_proposals(self.catalog,units,revised)
            if set(new_rules)!=set(obligations):raise ProgramError('责任修订必须保留全部原始业务义务，不允许把未执行规则变成背景',owner='scope_mapping',kind='coverage')
            moved={}
            for rid,before in obligations.items():
                after=new_rules[rid]
                if self._ownership_clause_identity(before)!=self._ownership_clause_identity(after):
                    raise ProgramError(f'{rid} 责任修订改变了真实原文或计算口径',owner='scope_mapping',kind='coverage')
                if before['phase']==after['phase']:continue
                if rid not in targets:raise ProgramError(f'{rid} 不属于当前缺失规则，不能一并改写',owner='scope_mapping',kind='coverage')
                if explicitly_physical(before) and after['phase'] not in PHASES[:2]:
                    raise ProgramError(f'{rid} 实际物理字段/外键义务不能通过移到金额阶段来规避',owner='scope_mapping',kind='coverage',rules=[rid])
                quote=before['quote']
                if after['phase']=='export' and before['kind']!='output' and (before.get('formula') or not re.search(r'输出|报表|展示|列示',quote)):
                    raise ProgramError(f'{rid} 实际计算/绑定不能改成仅报表展示',owner='scope_mapping',kind='coverage',rules=[rid])
                if after['phase']=='roster' and before['level']!='person' and rid not in personal and not re.search(r'人[员員]|[员員]工|个人|個人|角色|份[额額]|人名|名单|岗位|负责人|收款人',quote):
                    raise ProgramError(f'{rid} 缺少实际人员归属依据，不能跨越总额确认边界',owner='scope_mapping',kind='coverage',rules=[rid])
                moved[rid]={'old_phase':before['phase'],'new_phase':after['phase']}
            return canonical,new_rules,moved
        from bonus_agent.adaptive_rules import RULE_EFFECT_BOUNDARIES
        data={'failed_phase':exc.owner,'concrete_failure':exc.diagnostic(),
              'missing_rules':{rid:{**r,'actual_source_unit':units[r['unit']]} for rid,r in targets.items()},
              'phase_boundaries':RULE_EFFECT_BOUNDARIES}
        if personal:data['actual_recipient_action_proofs']=personal
        try:
            response=self.ask(task,'scope_mapping',data,
                '当前节点缺失下列真实条款覆盖，或同一指标组已经用不同可执行路线仍无法完成；必须依据concrete_failure和原文本身检查实际影响类型。先判断是否改变参加核算的原始记录集合、仅计算对象分类/标准、绑定辅助表形状与关联、计算指标、项目资金闭合、实际人员份额或只展示。新老/档次/类别的判断不是删除原始记录，辅助表整理不是业务主集合，角色份额不是项目暂扣。只独立确认每条原文究竟属于哪个真实层级和动作；如果实际仍是当前节点义务，应保留原归属，不得为了通过而迁移。不能改原文、公式、业务含义、费率、分配对象，不能删条款或标背景。'
                '每条实际ID优先返回 assignments:{ID:{"effect":"phase_boundaries中一个实际键","operation":"该effect登记的真实具体动作","reason":"按原文实际核对的责任依据"}}；亦可返回phase_boundaries中明确的level、operation组合。effect是语义效果，level只能使用其登记的实际层级；不要发明新的枚举。recipient包括具体人员归属以及对本人奖金的调整，不能将扣个人奖金一律改成assignment。actual_recipient_action_proofs是当前原文明确的自然人奖惩对象/动作，只证明责任，不证明实际触发、金额或人员名单，尚未到实际归属时不要求先造名单。concrete_failure若有actual_primary_sources和named_source_targets，必须区分真实主表与仅在参考表内的规则。程序决定阶段、核验所有原文并重新编译。仅财务实际疑义返回questions。',
                lambda v:reassign(v))
        except ProgramError:
            attempt['status']='FAILED'
            raise
        _,new_rules,moved=reassign(response)
        if not moved:
            attempt['status']='NO_CHANGE'
            self.event(task+'/outcome',False,{'identified':'独立责任审查没有改变真实责任阶段','missing':list(targets),'impact':'不能通过迁移条款规避当前覆盖错误'})
            return {}
        stores=self.state.setdefault('adaptive_rule_route_overrides',{})
        for rid,move in moved.items():
            rule=targets[rid];uid=rule['unit'];index=int(rid.rsplit(':',1)[1])-1
            stores[rid]={**move,'task':task,'assignment':deepcopy(response['assignments'][rid]),'identity':self.state.get('identity'),
                         'answer_key':answer_key,'source_digest':fingerprint(units[uid]),
                         'clause_digest':self._ownership_clause_identity(proposals[uid]['clauses'][index])}
        attempt['status']='MOVED';attempt['moved']=deepcopy(moved)
        self.event(task+'/outcome',True,{'moved':moved,'reason':'保留全部实际原文及规则值，只修复真实责任阶段；将重新编译并检查每条规则覆盖'})
        return moved

    def _compile_native_schedules(self,phase,phase_rules,units):
        fragment=_empty_fragment();covered=set()
        if phase not in ('project_policy','coefficient_policy'):return fragment,covered
        from bonus_agent.adaptive_role_units import heading_unit
        from bonus_agent.endpoint_policy import endpoint_contracts,possible_endpoint_obligation,enforce_endpoint_schedule
        from bonus_agent.adaptive_interval_evidence import (determined_native_bound_unit,determined_native_rate_unit,native_boundary_evidence,
            verify_native_boundary_execution,native_rate_floor_evidence,verify_native_rate_floor_execution)
        from bonus_core.engine.intervals import resolve_inclusions
        tables=native_interval_layouts(self.catalog)
        factor_proofs=native_factor_unit_proofs(self.catalog,units,phase_rules,tables=tables)
        endpoints=endpoint_contracts(phase_rules,units,tables)
        owned_endpoint_rules={rid for p in endpoints.values() for rid in p['rules']}
        unresolved_endpoints={rid:r for rid,r in phase_rules.items() if rid not in owned_endpoint_rules and not units[r['unit']].get('table') and not r.get('formula') and possible_endpoint_obligation(r['quote'])}
        policy={rid:r for rid,r in phase_rules.items() if not units[r['unit']].get('table') and
                re.search(r'阶梯|累进|端点|边界|负数|负基数|最低档|低于|系数|系數',r['quote'])}
        for tid,table in tables.items():
            rids,physical_form_rules=native_interval_form_rules(table,phase_rules,units)
            actual_native_ids={rid for ids in physical_form_rules.values() for rid in ids}
            if not actual_native_ids:continue
            # One physical table, one concise metadata contract. Its actual
            # rows and rate columns are compiled by the program, never copied
            # by Flash or the independent review.
            forms={f['id']:f for f in table['forms']}
            percent_axis=table['percent_axis'] or any(heading_unit(f['axis']) in ('percent','permille') for f in forms.values())
            # A phase can contain both progressive award amounts and a
            # separately selected coefficient (especially when the primary
            # object is an employee). An unrelated progressive rule must not
            # turn a score-to-factor table into an accumulated money table.
            factor_axes=all(re.search(r'系数|係数|coefficient|factor',str(f['rate_label']),re.I) for f in forms.values())
            explicit_factor_lookup=factor_axes and bool(re.search(r'判档|判檔|查表|按.{0,24}(?:档|檔)(?:取|确定)|按.{0,24}(?:确定|選取|选取).{0,12}(?:系数|係数)',table['title']))
            positive_method=('whole' if explicit_factor_lookup or phase=='coefficient_policy' and percent_axis else
                'progressive' if not factor_axes and not percent_axis and any(re.search(r'超额累进|超額累進|累进阶梯',r['quote']) for r in policy.values()) else None)
            signed=positive_method=='progressive' and any(re.search(r'负(?:数|基数).{0,30}(?:照算|按阶梯|按原)|负的提成',r['quote']) for r in policy.values())
            method_rules=[rid for rid,r in policy.items() if positive_method=='progressive' and re.search(r'超额累进|超額累進|累进阶梯',r['quote']) or signed and re.search(r'负(?:数|基数).{0,30}(?:照算|按阶梯|按原)|负的提成',r['quote'])]
            physical_topic=_source_term(table['title']+' '+' '.join(str(f['axis']) for f in forms.values()))
            low_rules=[rid for rid,r in policy.items() if positive_method=='whole' and re.search(r'低于最低档.{0,40}(?:取|采用)(?:最低档|第一档)',r['quote'])
                       and (topic:=re.match(r'\s*(?:\d+[.、]\s*)?([^，。；:：]{2,20})[：:]',r['quote'])) and _source_term(topic[1]) in physical_topic]
            method_rules=list(dict.fromkeys([*method_rules,*low_rules]))
            physical_boundary_proofs={}
            for name,f in forms.items():
                if (bound:=determined_native_bound_unit(f,percent_axis)) and (w:=native_boundary_evidence(f,bound,endpoint=endpoints.get(name),
                    continuous_amount=positive_method=='progressive' and not unresolved_endpoints)):
                    physical_boundary_proofs[name]=w
            # Executor-owned values and their actual obligations are not
            # editable guesses. An omitted key means undetermined, null is
            # never an executable schedule enum. Negative monetary amounts
            # and negative observations used for rate lookup are distinct.
            floor_proofs={name:p for name,w in physical_boundary_proofs.items() if factor_axes and positive_method=='whole' and
                (p:=native_rate_floor_evidence(w,{rid:policy[rid]['quote'] for rid in low_rules}))}
            known_fields={};required_rule_prefixes={};field_proofs=[]
            for name,f in forms.items():
                fixed={};def_proof={'kind':'actual_native_schedule_metadata','physical_table':tid,'axis':f['axis'],'rate_label':f['rate_label'],
                    'method_rule_quotes':{rid:policy[rid]['quote'] for rid in method_rules},'table_title':table['title']}
                if x:=determined_native_bound_unit(f,percent_axis):fixed['bound_unit']=x
                raw_factor=bool(name in factor_proofs or re.search(r'系数|係数|系數|coefficient|factor',str(f['rate_label']),re.I)
                    or phase=='coefficient_policy' and percent_axis and any(re.search(r'系数|系數|係数',phase_rules[rid]['quote']) for rid in physical_form_rules[name]))
                if x:=determined_native_rate_unit(f,raw_factor=raw_factor):fixed['rate_unit']=x
                if positive_method:fixed['method']=positive_method
                if signed:fixed['negative']='signed'
                if name in floor_proofs:fixed['negative']='error'
                if low_rules or (name in physical_boundary_proofs and physical_boundary_proofs[name]['rows'][0]['lower'] is None):fixed['below']='first'
                if name in endpoints:fixed['endpoint_policy']={'default_shared':endpoints[name]['default_shared'],'rule_ids':list(endpoints[name]['rules'])}
                known_fields[name]=fixed
                for field,value in fixed.items():
                    actual_source=deepcopy(def_proof)
                    if field=='negative' and name in floor_proofs:actual_source.update(kind='actual_rate_lookup_floor',**floor_proofs[name])
                    if field=='below' and name in physical_boundary_proofs:actual_source['first_actual_row']=physical_boundary_proofs[name]['rows'][0]
                    if field=='rate_unit':
                        actual_source['raw_actual_values']=list(f['rates'])
                        if name in factor_proofs:actual_source['actual_factor_source_proof']=factor_proofs[name]
                    if field=='bound_unit':actual_source['raw_actual_labels']=list(f['labels'])
                    if field=='method':actual_source['native_rule_quotes']={rid:phase_rules[rid]['quote'] for rid in physical_form_rules[name]}
                    if field=='endpoint_policy':actual_source['actual_endpoint_authority']=endpoints[name]
                    field_proofs.append({'path':['schedules',name,field],'value':value,'source':actual_source})
                prefix=list(dict.fromkeys([*physical_form_rules[name],*method_rules,*endpoints.get(name,{}).get('rules',[])]))
                required_rule_prefixes[name]=prefix
                if prefix:field_proofs.append({'path':['schedules',name,'rules'],'value':prefix,'mode':'required_prefix',
                    'source':{'kind':'actual_native_and_method_rule_obligations','physical_table':tid,'native_form_rules':physical_form_rules[name],
                        'method_rules':method_rules,'endpoint_rules':endpoints.get(name,{}).get('rules',[]),
                        'actual_quotes':{rid:phase_rules[rid]['quote'] for rid in prefix},
                        'meaning':'本表实际原生行和明确影响执行口径的原文均为必需证据；同一混合规则还可在后续指标计算实施缺失值兜底。后续不因同一ID已作本表证据而省略其实际义务。'}})
            def validate(v,forms=forms,rids=rids,known_fields=known_fields,required_rule_prefixes=required_rule_prefixes,physical_boundary_proofs=physical_boundary_proofs,floor_proofs=floor_proofs):
                contract(v,required=('schedules',),label='独立物理阶梯表元数据',owner=phase)
                if not isinstance(v['schedules'],dict) or set(v['schedules'])!=set(forms):
                    raise ProgramError(f'必须为每个实际费率轴提供独立阶梯元数据，实际需要 {sorted(forms)}',owner=phase,kind='coverage')
                for name,s in v['schedules'].items():
                    contract(s,required=('bound_unit','rate_unit','method','negative','below','includes'),optional=('rules','layout','endpoint_policy'),label=f'{name} 阶梯元数据',owner=phase)
                    form=forms[name];s['layout']=deepcopy(form['layout'])
                    # The axis's percent unit never supplies the coefficient
                    # value's unit. Explicit physical VALUE header wins over
                    # the unmarked-factor fallback, and each cell can still
                    # carry its own explicit suffix.
                    s.update(known_fields[name])
                    endpoint=endpoints.get(name)
                    if endpoint is None and s.get('endpoint_policy') is not None:
                        e=s['endpoint_policy'];contract(e,required=('default_shared','rule_ids'),label=f'{name} 实际端点约定',owner=phase)
                        ids=names(e['rule_ids'],f'{name} 端点原文',phase)
                        if type(e['default_shared']) is not bool or not set(ids)<=set(unresolved_endpoints):
                            raise ProgramError('结构化端点约定必须选择本阶段真实尚未绑定的端点原文；不能替代其他业务义务',owner=phase,kind='coverage',metric=name,rules=ids)
                        endpoint={'default_shared':e['default_shared'],'rules':ids,'labels':form['labels']}
                    unit_labels={'raw':'元','wan':'万','yi':'亿','percent':'%','permille':'‰'}
                    if s['bound_unit'] in unit_labels:
                        iv=[parse_interval(x,percent=s['bound_unit'] in ('percent','permille'),unit=unit_labels[s['bound_unit']]) for x in form['labels']]
                        iv.sort(key=lambda x:(x.lower is not None,x.lower or to_decimal(0)))
                        proposed=list(s['includes']) if isinstance(s['includes'],list) and len(s['includes'])==len(iv) else [None]*len(iv)
                        if iv[0].lower is None:
                            # An unbounded first band is always the first
                            # actual result below the calculation origin.
                            proposed[0]=True;s['below']='first'
                        if proof:=physical_boundary_proofs.get(name):
                            for i,flag in enumerate(proof['fixed_lower_inclusions']):
                                if type(flag) is bool:proposed[i]=flag
                        try:s['includes']=resolve_inclusions(iv,proposed,default_shared=endpoint.get('default_shared') if endpoint else None,continuous_amount=s['method']=='progressive' and not unresolved_endpoints)
                        except ValueError as exc:raise ProgramError(str(exc),owner=phase,kind='material' if '冲突' in str(exc) else 'coverage',metric=name) from exc
                    selected=names(s.get('rules',[]),f'{name} 规则证据',phase,nonempty=False)
                    if not set(selected)<=set(phase_rules):raise ProgramError(f'{name} 阶梯元数据引用非本阶段规则',owner=phase,kind='coverage')
                    foreign=[rid for rid in selected if units[phase_rules[rid]['unit']].get('table') and units[phase_rules[rid]['unit']].get('table')!=form['layout']['table']]
                    if foreign:raise ProgramError('该费率轴引用了其他实际制度表的原生行，不能用别表费率原文证明本表数值；分类派发在后续实际指标绑定',owner=phase,kind='coverage',metric=name,rules=foreign,
                        details={'failure_code':'native_form_rule_ownership','actual_layout':form['layout'],'actual_form_rules':own})
                    nonnative=[rid for rid in selected if rid not in rids]
                    s['rules']=list(dict.fromkeys([*required_rule_prefixes[name],*nonnative]))
                    if endpoint:enforce_endpoint_schedule(s,endpoint,owner=phase,schedule_id=name)
                compiled,_=read_schedules(self.catalog,v['schedules'],owner=phase)
                for name,w in physical_boundary_proofs.items():verify_native_boundary_execution(compiled[name],w,owner=phase,schedule_id=name)
                for name,w in floor_proofs.items():verify_native_rate_floor_execution(compiled[name],w,owner=phase,schedule_id=name)
            task=f'adaptive/{phase}/schedule/{tid}'
            explicit_progressive=bool(not unresolved_endpoints and positive_method=='progressive' and signed and all(
                all(re.search(r'万|亿|元|萬|億',str(x)) for x in f['labels']) and all('%' in normalized(x) for x in f['rates']) and
                any(parse_interval(x,unit='元').lower in (None,to_decimal(0)) for x in f['labels']) for f in forms.values()))
            if explicit_progressive:
                # Every value/axis/unit and the progressive/negative policy
                # is already independently reviewed source evidence. A
                # shared unmarked endpoint cannot change a progressive
                # amount; choose the uniform lower-inclusive convention,
                # respecting all explicit original markers.
                reply={'schedules':{name:{'bound_unit':'raw','rate_unit':'percent','method':'progressive','negative':'signed','below':'first','includes':[True]*len(f['labels']),'rules':[]} for name,f in forms.items()}}
                validate(reply)
                proof={'table':tid,'actual_layouts':{name:f['layout'] for name,f in forms.items()},'table_rules':rids,'method_rules':method_rules,
                       'actual_endpoint_policies':{name:endpoints[name] for name in forms if name in endpoints},
                       'endpoint_convention':'明确物理端点优先；本期有明确默认的使用其实际归属；仅完全无口径且连续累进金额相等时选确定性约定'}
                receipt={'status':'PASS','inputs':fingerprint(proof),'output':fingerprint(reply),'reviewer':'程序','review':'真实已审核原文确定超额累进和负基数，物理单元格完整重读并通过连续区间校验','confidence':'deterministic_native_progressive_layout'}
                self.state.setdefault('specs',{})[task]=deepcopy(reply);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            else:reply=self.ask(task,phase,
                {'period':self.period,'actual_table':table,'required_schedule_ids':list(forms),'table_rules':_compact({r:phase_rules[r] for r in rids}),
                 'method_evidence':{rid:{'quote':r['quote'],'meaning':r['meaning']} for rid,r in policy.items()},'unresolved_endpoint_rules':_compact(unresolved_endpoints),'program_contract':{
                    **({'method':positive_method} if positive_method else {}),**({'negative':'signed'} if signed else {'negative':'error'} if len(floor_proofs)==len(forms) else {}),
                    **({'below':'first'} if low_rules else {}),'actual_endpoint_policies':{name:endpoints[name] for name in forms if name in endpoints},
                    'actual_form_rule_ownership':physical_form_rules,'actual_interval_lower_bound_evidence':physical_boundary_proofs,
                    'actual_determined_schedule_metadata':known_fields,'actual_required_rule_prefixes':required_rule_prefixes,'actual_rate_lookup_floor_evidence':floor_proofs,
                    'enum_semantics':'未列入actual_determined_schedule_metadata的字段未由程序确定，必须按原件填写合法枚举，不能填null。output=rate查系数只由below控制低于首档的观测，negative仅用于output=amount负金额算术，两者不可混用。'}},
                '只处理当前一张原生制度区间表的计算口径，不生成奖金公式，不复制任何档位数值或坐标。程序已确定各费率轴和完整原始单元格。'
                '每个required_schedule_id返回 {"bound_unit":"raw/percent/permille/wan/yi","rate_unit":"raw/percent/permille","method":"whole/progressive","negative":"signed/zero/error","below":"first/zero/error","includes":[按区间下界从低到高的布尔值，只表示本档是否含下界，绝非上界],"rules":[实际口径条款ID，可空]}。若unresolved_endpoint_rules的实际原文明示适用于本表的未标注共享端点口径，可附加endpoint_policy:{"default_shared":下档包含端点为true、上档包含为false,"rule_ids":[实际原文ID]}；程序按真实物理区间重算并核验，不需要生成恒真指标。独立复核必须核对该原文是否适用于此表，不能因金额连续就丢掉实际端点。'
                'program_contract.actual_form_rule_ownership是按当前原生表实际行列生成的物理原文归属；actual_required_rule_prefixes还包含适用于当前费率轴的真实方法、最低档或端点原文。程序固定保留该必需前缀，并允许真实相关补充规则。横向不同费率行不互相串绑。缺失值等复杂业务兜底仍须在后续实际公式执行，同一混合规则可提供本表最低档证据又在公式实施缺失值。'
                'actual_determined_schedule_metadata只列已确定合法值，未列字段不是null。negative仅影响output=amount负金额；output=rate使用below选择系数。不得把查负观测最低档误认为负金额归零或null。'
                '原始区间明确包含/不含端点时必须遵照实际文字。程序明确的端点归属和超额累进统一共享端点约定由程序负责，无需重复争论。程序确定method或negative时不得另改；区间为百分数时bound_unit=percent。累进金额和整档系数是不同模式。若实际规则确有影响金额而原件未明确的端点/算法，请提供具体业务问题和例子。'
                '输出 {"schedules":{"实际schedule ID":上述元数据}}。不要输出bands、费率数组、坐标或新增指标。',validate,
                review_instructions='独立核对本张真实制度区间表的可编辑元数据及与程序已证实字段的业务一致性。program_owned_candidate_fields中的布局、已确定单位、查表方式及端点为程序按当前原件重建的只读证据；不应删除或补写。实际费率数值、物理档位由actual_table.forms与布局证明。actual_form_rule_ownership只列物理表的原生行，不是完整规则清单；actual_required_rule_prefixes也包含当前实际适用方法、最低档、端点原文，必须保留此前缀。混合规则可在此证明最低档并在后续公式处理缺失/零预算；其存在不等于已执行所有义务，不能因后续执行而删除本表证据。negative仅控制output=amount负金额算术；output=rate查系数只看below并按实际区间选档。actual_rate_lookup_floor_evidence证明首档及实际负观测查表，negative=error的含义是本表不用它授权负金额算术，绝不表示负观测查系数出错。未确定字段必须选择合法枚举、不能使用null。每个includes索引只表示本档下界，不是上界；actual_interval_lower_bound_evidence逐项给出真实端点选档，程序已逐边界试算。只有尚未证明的真实口径可以提问或修订可编辑字段，补充规则可增删但程序必需前缀不可删除。无实际差异明确PASS。',
                review_readonly_fields=[{'path':['schedules',name,'layout'],'value':deepcopy(f['layout']),
                    'source':{'kind':'actual_native_interval_layout','physical_table':tid,'actual_layout':deepcopy(f['layout']),'axis':f['axis'],'rate_label':f['rate_label']}} for name,f in forms.items()]+
                    [{'path':['schedules',name,'includes'],'value':w['fixed_lower_inclusions'],
                      'source':{'kind':'program_verified_actual_interval_lower_endpoints','physical_table':tid,**w}}
                      for name,w in physical_boundary_proofs.items() if w['all_lower_flags_determined']]+field_proofs)
            _merge_map(fragment['schedules'],reply['schedules'],'阶梯表',phase);covered.update(actual_native_ids)
            covered.update(rid for s in reply['schedules'].values() for rid in s.get('endpoint_policy',{}).get('rule_ids',[]))
        return fragment,covered

    def _schedule_sources(self,schedules):
        layouts=native_interval_layouts(self.catalog);result={}
        for sid,s in schedules.items():
            layout=s.get('layout',{});t=layouts.get(layout.get('table'))
            if not t:continue
            actual=next((f for f in t['forms'] if f['layout']==layout),None)
            if actual:result[sid]={'table':t['table'],'title':t['title'],'axis':actual['axis'],'rate_label':actual['rate_label'],'method':s['method'],'rules':s['rules']}
        return result

    def build_basis(self):
        cat=self.catalog;period=self.period
        from bonus_agent.award_scope import restore_catalog,compile_scope,calculation_units,finalize_scope
        from bonus_agent.source_integrity import material_source_proof
        restore_catalog(cat)
        material_proof=material_source_proof(cat)
        unsupported=[f'{x["file"]}/{x["where"]}' for x in cat.unreadable_blocks if not any(f'{x["file"]}/{x["where"]}' in v['sources'] for v in cat.authorized_image_exclusions.values())]
        if unsupported:raise ProgramError('图像型材料缺少可读取规则或真实排除授权',owner='scope_mapping',kind='material',details={'sources':unsupported})
        idx=source_index(cat)
        inventory=reviewed_inventory(cat,idx,self.ask,self.event,period,
            '盘点材料作用，不编制公式。每张真实S表必须给出 {"kind":"data/rule/mixed/output/context","reason":"真实性质及用途","rule_ranges":[]或实际物理行范围数组[[起行,末行]],"rule_cells":[]或实际单元格坐标数组}。'
            '业务数据及名单为data；规则/数据混合才mixed；不按文件名字面排除未知资料。制度表/输出要求不得用作销售数据。所有文档文字和原生表后续逐条覆盖。'
            '完整制度规则表使用kind=rule、rule_ranges=[]、rule_cells=[]；程序覆盖所有物理行，表头是否为背景在条款层处理。all_rows若存在表示该短表所有物理行，不要猜测未展示内容。混合表中若说明只在某个侧栏或表头单元格，必须使用rule_cells（例如["L1"]），rule_ranges留空；只有实际整行属于规则才标rule_ranges。sparse_columns列出该列全部实际非空坐标和值，严禁将孤立说明推断为整列或后续数据行。产品组合编码、拼接主键和状态明细仍是数据，不因含有+-/而变成公式。逐张核对真实坐标。'
            '输出{"sheets":{"S编号":上述对象},"unreadable":{}}。无法读取的图像需要真实确认非业务规则或补材料，不能猜。'
            )
        units,confirmed=prepared_rule_units(cat,inventory,period);proposals={};rules={};award_scope=None
        if target:=self.state.get('award_target'):
            units,award_scope=compile_scope(self,units,target)
        from bonus_agent.source_lists import annotate_acquisitions
        annotate_acquisitions(calculation_units(cat,units),period)
        # Source locations must be available even if the first semantic
        # grain review itself fails. Do not make early errors anonymous.
        self.state['adaptive_rule_sources']={k:{'file':v['file'],'where':v['where'],'text':v['text']} for k,v in units.items()}
        from bonus_agent.adaptive_questions import (source_unit_answer_ids,source_unit_answer_key,
            compatible_source_answer_proof,SOURCE_ANSWER_SCOPE_VERSION)
        if confirmed:
            self.event('adaptive/rules/confirmed_source_decisions',True,{'actual_confirmations':confirmed,'reason':'当期原件已提供与待确认说明对应的真实财务口径；保留原文，提供明确权威证据，不生成或猜测财务答复'})
        from bonus_agent.adaptive_primary import direct_witness,primary_contract_context,validate_primary_contract,apply_primary_contract,DIRECT
        grain_units=calculation_units(cat,units)
        direct_grain=direct_witness(grain_units);primary_decision=None
        if grain_sources:=primary_contract_context(grain_units):
            # This is a separate semantic decision, before rule ownership.
            # Do not let a missed synonym force employee-base formulas into
            # a fictitious post-approval person-allocation program.
            def validate_grain(v):
                proof=validate_primary_contract(grain_units,v)
                if proof['mode']!=DIRECT and direct_witness(grain_units):
                    raise ProgramError('核算粒度选择与本次实际独立人员计奖原文冲突',owner='scope_mapping',kind='coverage')
            primary_decision=self.ask('adaptive/primary_grain','scope_mapping',{'period':period,'actual_declarations':grain_sources,
                'physical_sheets':[{'id':s['id'],'file':s['file'],'sheet':s.get('sheet',s.get('name'))} for s in idx['sheets']]},
                '仅确定本次真正独立计奖对象及人员归属方式，不生成任何公式、数据绑定、金额、费率。员工自己就是计奖主对象，还是订单/项目/任务/团队先独立核算再分配给员工？同一材料有人名或按人汇总不证明员工一定是计奖主对象。'
                '只有真实原文能证明员工各自独立计奖、没有跨人共享分池、计算金额直接归属本人且有实际最终应发定义时，才选direct_recipient_primary；原文不需要使用固定词语。否则选object_primary（按真实主业务对象计算，实际人员归属另处理）。'
                '返回{"mode":"direct_recipient_primary/object_primary","reason":"结合本批实际规则说明","evidence":{"independent":[{"unit":"真实R编号","span":实际整数段号}],"no_pool":[...],"handoff":[...],"include_all":[...],"final_payable":[...]}}。每项只选择actual_declarations的spans中真实unit和span坐标，由程序从原件直接读取连续文字，不复制、不拼接引文。independent为独立核算对象实际定义；no_pool为不在员工之间重新分配的真实规定（有实际扣抵/已预发不等于共享奖金池）；handoff为实际本人归属（不是姓名字段或外键关联）；include_all为保留本期零额等人群的真实要求；final_payable为最终实发真实公式/定义，不是未舍入中间余额。'
                '直接计奖模式：no_pool、handoff、final_payable各仅选一处最直接实际定义；其余可多选，include_all可空。object_primary模式只输出evidence={}并在reason中说明实际原文，不填写上述独立人员证据类别。不要把不同义务归为同一证据。若原文自身冲突、确实影响后续核算对象，提出具体问题，勿猜测。',validate_grain)
            direct_grain=apply_primary_contract(grain_units,primary_decision)
        if direct_grain:self.state['adaptive_primary_grain']=direct_grain
        else:self.state.pop('adaptive_primary_grain',None)
        from bonus_agent.adaptive_recovery import pending_source_rechecks,mark_source_rechecked
        from bonus_agent.adaptive_audit import retainable_source_review,deep_receipt
        source_rechecks=pending_source_rechecks(self.state,units)
        from bonus_agent.adaptive_rules import verified_recipient_destination_routes,verified_recipient_route_conflict_error,verified_closed_debt_membership_routes,verified_primary_funding_action_routes,verified_derived_classification_routes,verified_recipient_composition_routes
        from bonus_agent.commission_chain import source_binding_epoch
        # An irreducible semantic route conflict belongs to the actual source
        # clause, not to the hash of whatever batch happened to contain it.
        # Resume cannot evade it by re-chunking or by salvaging a REVISE event.
        # A changed source/financial answer or executable profile permits new
        # evidence; this check never applies a historical rejection to it.
        for task,record in self.state.get('adaptive_review_pending',{}).items():
            if not record.get('route_reconciliation_exhausted') or record.get('epoch')!=source_binding_epoch(self.state) or record.get('digest')!=fingerprint(record.get('candidate')):continue
            prior=record.get('route_reconciliation',[])
            actual_units={u:units[u] for u in {x['unit'] for x in prior} if u in units and u not in source_rechecks}
            current=verified_recipient_destination_routes(actual_units)
            for uid,routes in verified_derived_classification_routes(actual_units).items():current.setdefault(uid,[]).extend(routes)
            for uid,routes in verified_recipient_composition_routes(actual_units,record.get('candidate')).items():current.setdefault(uid,[]).extend(routes)
            for uid,routes in verified_closed_debt_membership_routes(actual_units).items():current.setdefault(uid,[]).extend(routes)
            for uid,routes in verified_primary_funding_action_routes(actual_units).items():current.setdefault(uid,[]).extend(routes)
            for uid,routes in verified_primary_funding_action_routes(actual_units,record.get('candidate')).items():
                for route in routes:
                    if route not in current.setdefault(uid,[]):current[uid].append(route)
            exact=[x for x in prior if x.get('proof') in current.get(x['unit'],[])]
            if exact:raise verified_recipient_route_conflict_error(task,exact,record['plan'])
        pending={};proofs=self.state.setdefault('adaptive_rule_unit_proofs',{})
        from bonus_agent.source_review import (date_bindings,link_review_sources,verify_local_bindings,
                                                physical_answer_links,empty_form_prompts,native_renderings,scoped_review_blocks)
        executable=calculation_units(cat,units)
        link_review_sources(executable,self.state.get('questions',[]),self.state.get('question_scope'),form_units=units)
        from bonus_agent.rule_scope import bind_rule_scope
        rule_links=bind_rule_scope(executable,award_scope)
        cat._review_source_units=executable
        # Local binding describes physical fields only. The inventory and
        # award scope have already been checked. Date policy, population,
        # joins and amounts still require independent review.
        rows=date_bindings(cat,inventory,units,executable) if award_scope else {}
        empty_prompts=empty_form_prompts(units,executable) if award_scope else set()
        local={}
        answer_key=fingerprint([(q.get('id'),q.get('answer')) for q in self.state.get('questions',[]) if q.get('related')=='scope_mapping' and q.get('answer') and not q.get('withdrawn')])
        questions=self.state.get('questions',[]);unit_answer_keys={uid:source_unit_answer_key(unit,questions) for uid,unit in units.items()}
        unit_answer_ids={uid:source_unit_answer_ids(unit,questions) for uid,unit in units.items()};scoped_reused=[]
        feedback=self.state.get('feedback',{})
        affected=scoped_review_blocks(feedback,units)
        empty_prompts.difference_update(scoped_review_blocks(feedback,units,verified_blanks=True))
        required_sources={d['unit']:d for d in (award_scope or {}).get('applied_scope_choices',{}).values()
                          if 'target' in d['relations']}
        blocked=set(source_rechecks) | affected | {uid for uid,ids in unit_answer_ids.items() if ids}
        mirrors=native_renderings(cat,units,award_scope,blocked=blocked)
        if mirrors:
            self.event('adaptive/rules/native_renderings',True,{'duplicate_views':{k:v['table'] for k,v in mirrors.items()},
                'action':'已逐行核对同一张表的两种读取结果，原表留作审核，整表文字不再重复计算。'})
        linked_rows=physical_answer_links(executable,rows,unit_answer_ids,questions,self.state.get('question_scope'))
        for uid,unit in units.items():
            if uid in rows and (unit_answer_ids[uid] or uid in source_rechecks):
                unit['physical_cells']=rows[uid]['clauses'][0]['meaning']
            if uid in mirrors:
                proposals[uid]=deepcopy(mirrors[uid]['proposal'])
                proofs.pop(uid,None)
            elif uid in empty_prompts and uid not in source_rechecks and not unit_answer_ids[uid]:
                proposals[uid]={'disposition':'context','reason':'原表空白提示已核对，保留实际填答和附件的独立审核。','clauses':[]}
                proofs.pop(uid,None)
            elif (uid in rows and uid not in source_rechecks and (not unit_answer_ids[uid] or uid in linked_rows)
                    and not unit.get('structural_header') and uid not in affected):
                local[uid]=rows[uid]
                proposals[uid]=deepcopy(rows[uid])
                proofs.pop(uid,None)
            elif unit.get('superseded_entirely'):
                proposals[uid]={'disposition':'context','reason':'已由真实财务规则版本替代：'+','.join(unit['superseded_by']),'clauses':[]}
            elif unit.get('structural_header'):
                proposals[uid]={'disposition':'context','reason':'原件文档标题；保留实际来源，不作为单独运算义务' if unit.get('document_title') else '原生表结构标题；保留实际列名和单元格，不作为单独运算义务','clauses':[]}
            elif unit.get('administrative_preamble'):
                from bonus_agent.adaptive_rules import administrative_context_reason
                proposals[uid]={'disposition':'context','reason':administrative_context_reason(unit),'clauses':[]}
            elif uid not in source_rechecks and uid in proofs and proofs[uid].get('digest')==fingerprint(unit) and compatible_source_answer_proof(proofs[uid],unit_answer_keys[uid],answer_key) and retainable_source_review(proofs[uid].get('receipt',{})) and (candidate:=self.state['specs'].get(proofs[uid].get('task'),{})) and fingerprint(candidate)==proofs[uid]['receipt'].get('output') and candidate.get('units',{}).get(uid)==proofs[uid]['proposal']:
                proposals[uid]=deepcopy(proofs[uid]['proposal'])
                if proofs[uid].get('answer_key')!=answer_key:scoped_reused.append(uid)
            else:pending[uid]=unit
        retained=self.state.get('unchanged_rule_candidates',{});revalidated=[]
        for uid,unit in list(pending.items()):
            if uid in source_rechecks:continue
            digest=fingerprint(unit);old=retained.get(digest)
            authority=unit.get('authority')
            source_identity=fingerprint(authority) if authority else self.state.get('files',{}).get(unit.get('file'))
            if not old or not retainable_source_review(old.get('review_receipt',{})) or not compatible_source_answer_proof(old,unit_answer_keys[uid],answer_key) or old.get('file')!=unit.get('file') or old.get('sha256')!=source_identity:continue
            if authority and old.get('authority_id')!=str(authority.get('id')):continue
            actual={'units':{uid:deepcopy(old['proposal'])}}
            try:validate_clause_chunk({uid:unit},actual)
            except ProgramError:continue
            task='adaptive/recovered_rule/'+uid;proof={'status':'PASS','output':fingerprint(actual),'reviewer':old['reviewer'],'review':old['review_receipt'].get('review',''),
                'confidence':'unchanged_original_source_real_review_revalidated','historical_task':old['historical_task'],'historical_unit':old['historical_unit'],
                'historical_receipt':fingerprint(old['review_receipt']),'source_sha256':old['sha256'],'recovered':True}
            if deep_receipt(old['review_receipt']):proof['semantic_review']=deepcopy(old['review_receipt']['semantic_review'])
            self.state['specs'][task]=actual;self.state['receipts'][task]=proof;self.state.setdefault('task_owners',{})[task]='scope_mapping'
            proposals[uid]=actual['units'][uid];proofs[uid]={'digest':digest,'answer_key':old['answer_key'],'task':task,'proposal':deepcopy(proposals[uid]),'receipt':proof,
                **({'answer_scope_version':old['answer_scope_version'],'answer_ids':old.get('answer_ids',[])} if old.get('answer_scope_version') else {})}
            pending.pop(uid);revalidated.append(uid)
        if revalidated:self.event('adaptive/rules/材料更正后原文重验',True,{'reused_units':revalidated,'note':'来源文件哈希及原文单元一致，真实旧独立复核已重新校验；本次数据绑定、金额及审批均重新执行'})
        # Recover only a candidate with an actual exact-version independent
        # PASS. A REVISE response or its locally valid replacement is a draft,
        # not an independently accepted source obligation. In particular,
        # resume must not promote a failed normalization conflict to PASS.
        if pending and answer_key==fingerprint([]) and 'scope_mapping' not in self.state.get('revision_owners',[]) and not self.state.get('feedback',{}).get('scope_mapping'):
            from bonus_agent.adaptive_audit import review_evidence
            drafts={};reviewed=[]
            for ev in self.state.get('candidate_archive',[]):
                name=ev.get('node','')
                if not name.startswith('adaptive/rules/'):continue
                if name.endswith('/解析') and ev.get('status')=='PASS':drafts[name.removesuffix('/解析')]=ev.get('result')
                elif name.endswith('/独立复核') and isinstance(ev.get('result'),dict):
                    task=name.removesuffix('/独立复核');review=ev['result'];selected=deepcopy(drafts.get(task))
                    if review.get('status')!='PASS' or not isinstance(selected,dict) or not isinstance(selected.get('units'),dict) or selected.get('questions') or review.get('questions'):continue
                    if not set(selected['units'])<=set(units):continue
                    # An old review without these source dependencies cannot
                    # establish the applicability of this batch's formula.
                    if any(uid in rule_links for uid in selected['units']):continue
                    try:preflight_rule_candidate({u:units[u] for u in selected['units']},selected)
                    except (ProgramError,KeyError,TypeError,ValueError):continue
                    semantic_proof=review_evidence([ev],task,review,candidate=selected)
                    if semantic_proof:reviewed.append((task,ev,selected,semantic_proof))
            for old_task,ev,candidate,semantic_proof in reversed(reviewed):
                for uid in list(pending):
                    if uid in source_rechecks:continue
                    if uid not in candidate['units']:continue
                    actual={'units':{uid:deepcopy(candidate['units'][uid])}}
                    try:validate_clause_chunk({uid:pending[uid]},actual)
                    except ProgramError:continue
                    task='adaptive/recovered_rule/'+uid;proof={'status':'PASS','output':fingerprint(actual),'reviewer':ev.get('model'),'review':ev['result'].get('reason',''),
                        'confidence':'same_source_exact_deep_pass_revalidated','historical_response':fingerprint(ev),'historical_task':old_task,
                        'semantic_review':semantic_proof,'recovered':True}
                    self.state['specs'][task]=actual;self.state['receipts'][task]=proof;self.state.setdefault('task_owners',{})[task]='scope_mapping'
                    proposals[uid]=actual['units'][uid];proofs[uid]={'digest':fingerprint(pending.pop(uid)),'answer_key':answer_key,'task':task,'proposal':deepcopy(proposals[uid]),'receipt':proof}
            if recovered:= [k for k in proposals if k in proofs and proofs[k].get('receipt',{}).get('recovered')]:
                self.event('adaptive/rules/历史原文逐条重验',True,{'reused_units':recovered,'note':'仅复用同源、实际候选指纹及深度PASS均可证明的条款；REVISE和未核验替换稿只可重新编制及审核'})
        from bonus_agent.endpoint_policy import verified_endpoint_source_policies,verified_progressive_amount_endpoints,verified_explicit_native_endpoints
        actual_calculation_units=calculation_units(cat,units)
        endpoint_source_policies=verified_endpoint_source_policies(cat,period,units=actual_calculation_units)
        continuous_amount_policies=verified_progressive_amount_endpoints(cat,period,units=actual_calculation_units)
        actual_endpoint_tables={u['table'] for u in actual_calculation_units.values() if u.get('table')}
        changed_native_tables={u['table'] for u in units.values() if u.get('table') and (u.get('superseded_entirely') or normalized(u.get('active_text',u['text']))!=normalized(u['text']))}
        explicit_native_endpoints=verified_explicit_native_endpoints(cat,table_ids=actual_endpoint_tables-changed_native_tables)
        self.state['adaptive_endpoint_source_policies']=deepcopy(endpoint_source_policies)
        self.state['adaptive_continuous_amount_policies']=deepcopy(continuous_amount_policies)
        self.state['adaptive_explicit_endpoint_source_policies']=deepcopy(explicit_native_endpoints)
        # An earlier context-only extraction cannot settle a newly confirmed
        # rule. Repair the individual unit before assembling the full contract.
        for uid in required_sources:
            if uid in proposals and not proposals[uid].get('clauses'):
                pending[uid]=units[uid]
                proposals.pop(uid)
                proofs.pop(uid,None)
                if uid in scoped_reused:scoped_reused.remove(uid)
        def compile_rule_chunk(chunk):
            task='adaptive/rules/'+fingerprint(chunk)[:16]
            from bonus_agent.adaptive_source_semantics import source_rule_review_projection,native_source_context_links,native_table_row_scope
            # Only current accepted source candidates whose actual input,
            # answer scope and independent receipt survived the checks above
            # may be described as already reviewed in a linked-source proof.
            accepted_proofs={sid:p for sid,p in proofs.items() if sid in proposals and proposals[sid]==p.get('proposal')}
            visible,report_context_links=source_rule_review_projection(units,chunk,accepted_proofs)
            visible={uid:{**value,**({'source_lines':source_lines(chunk[uid])} if len(source_lines(chunk[uid]))>1 else {})} for uid,value in visible.items()}
            ids=set().union(*(unit_answer_ids[uid] for uid in chunk));options={'answer_ids':ids};data={'period':period,'units':visible}
            if self.state.get('award_target'):
                data['award_target']=self.state['award_target']
            if report_context_links:data['program_verified_report_field_contexts']=report_context_links
            from bonus_agent.adaptive_rules import verified_report_field_requirements
            if requirements:=verified_report_field_requirements(chunk,all_units=units):
                data['program_verified_report_field_requirements']=requirements
            table_titles={tid:t.title_sources for tid,t in cat.tables.items() if t.title_sources}
            if native_context:=native_source_context_links(units,chunk,accepted_proofs,title_sources=table_titles):
                data['program_verified_native_source_contexts']=native_context
            if native_rows:=native_table_row_scope(units,chunk,accepted_proofs,tables=cat.tables):
                data['program_verified_native_table_row_scope']=native_rows
            from bonus_agent.adaptive_recovery import source_semantic_context
            from bonus_agent.commission_chain import source_binding_epoch
            if failures:=source_semantic_context(self.state,chunk,epoch=source_binding_epoch(self.state),profile=self.state.get('profile')):
                data['prior_actual_source_failures']=[{'ticket':t['id'],'actual_sources':t['source_witnesses'],'diagnostic':t['diagnostic']}
                    for t in failures if t['status']=='OPEN'][:3]
            if rechecks:={u:source_rechecks[u]['diagnostic'] for u in chunk if u in source_rechecks}:
                data['actual_source_rechecks']=rechecks
            from bonus_agent.adaptive_source_semantics import (actual_source_effect_witness,verified_nonexecuting_source_links,
                verified_reference_formula_notations,verified_recipient_roster_collections,verified_report_formula_contexts,verified_reference_project_rounding_contracts,
                source_effect_review_witness,complete_source_assignment_evidence,source_rule_review_instructions,SOURCE_SEMANTIC_VERSION)
            if source_effects:=actual_source_effect_witness(chunk,source_semantic_recognizers()):
                links=verified_nonexecuting_source_links(chunk,source_effects)
                if links:data['program_verified_nonexecuting_source_links']={'version':'source_review_links_v1','units':links}
                executable={u:v for u,v in source_effects.items() if u not in links}
                if executable:data['program_verified_source_effects']={'version':SOURCE_SEMANTIC_VERSION,'units':source_effect_review_witness(executable)}
            if assignments:=complete_source_assignment_evidence(chunk):
                data['program_verified_complete_formula_sources']=assignments
            if notations:=verified_reference_formula_notations(chunk):
                data['program_verified_formula_notations']={'version':'source_review_notations_v1','units':notations}
            if rounding_notations:=verified_reference_project_rounding_contracts(chunk):
                data['program_verified_project_rounding_notations']=rounding_notations
            if collections:=verified_recipient_roster_collections(chunk):
                data['program_verified_recipient_roster_collections']={'version':'source_review_roster_collection_v1','units':collections}
            if report_formulas:=verified_report_formula_contexts(chunk):
                data['program_verified_report_formula_contexts']={'version':'source_review_report_formulas_v1','units':report_formulas}
            table_ids={u.get('table') for u in chunk.values() if u.get('table')}
            if policies:={t:endpoint_source_policies[t] for t in sorted(table_ids) if t in endpoint_source_policies}:
                data['program_verified_endpoint_policies']=policies
            if continuous:={t:continuous_amount_policies[t] for t in sorted(table_ids) if t in continuous_amount_policies}:
                data['program_verified_continuous_amount_endpoints']=continuous
            if explicit:={t:explicit_native_endpoints[t] for t in sorted(table_ids) if t in explicit_native_endpoints}:
                data['program_verified_explicit_native_endpoints']=explicit
            if recipient_routes:=verified_recipient_destination_routes(chunk):
                data['program_verified_recipient_destinations']=recipient_routes
            if classification_routes:=verified_derived_classification_routes(chunk):
                data['program_verified_classification_routes']=classification_routes
            if recipient_compositions:=verified_recipient_composition_routes(chunk):
                data['program_verified_recipient_compositions']=recipient_compositions
            if funding_conditions:=verified_closed_debt_membership_routes(chunk):
                data['program_verified_funding_conditions']=funding_conditions
            if funding_actions:=verified_primary_funding_action_routes(chunk):
                data['program_verified_primary_funding_actions']=funding_actions
            # Even where a formula's ultimate responsibility needs semantic
            # review, its actual complete arithmetic text is not a guess.
            from bonus_agent.adaptive_rules import explicit_formulas
            actual_literals={uid:f for uid,unit in chunk.items() if not any(unit.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely'))
                and (f:=explicit_formulas(unit.get('active_text',unit['text'])))}
            if actual_literals:data['program_observed_literal_formulas']=actual_literals
            if self.memory is not None:
                remembered,proof=self.memory.source_candidates({u:v for u,v in chunk.items() if u not in source_rechecks},self.state.get('files',{}))
                if remembered and set(remembered)==set(chunk):
                    options.update(initial_candidate={'units':remembered},memory_proof=proof)
                elif remembered:
                    data['current_source_memory_hints']={'units':remembered,'note':'仅为同一实际原件的历史候选规则；必须依据本期资料及独立复核重验，不是授权口径或金额'}
            def validate_chunk(v):
                proof=preflight_rule_candidate(chunk,v)
                for uid in chunk.keys() & required_sources.keys():
                    if not v['units'][uid]['clauses']:
                        d=required_sources[uid]
                        raise ProgramError(f'《{d["location"]}》已确认适用，请核对这条原文中的执行条件，不能只登记为背景。',
                            owner='scope_mapping',kind='coverage',rules=[uid],
                            details={'source_unit':uid,'confirmed_scope':d})
                return proof
            reply=self.ask(task,'scope_mapping',data,source_rule_review_instructions(data),validate_chunk,**options)
            validate_chunk(reply)
            return task,reply
        if scoped_reused:self.event('adaptive/rules/unchanged_source_answer_scope',True,{'reused_units':scoped_reused,'reason':'已答复内容与这些实际原文单元没有证据关联；不重复读取未变化原件，财务答复仍由单独权威单元进入有效规则'})
        # Do not put unrelated answers in one extraction packet: every unit
        # in a batch must see exactly the same actual answer dependencies.
        scoped_pending=defaultdict(dict)
        for uid,unit in pending.items():scoped_pending[(unit_answer_keys[uid],uid if uid in source_rechecks else None)][uid]=unit
        self.event('adaptive/rules/plan',True,{'batches':sum(1 for g in scoped_pending.values() for _ in unit_chunks(g)),
            'local_rows':len(local),'retained':sum(uid in proofs for uid in proposals),'pending_units':len(pending)})
        for _,group in scoped_pending.items():
            for chunk,(task,reply) in reviewed_rule_batches(group,compile_rule_chunk,self.event,state=self.state):
                proposals.update(reply['units'])
                for uid,unit in chunk.items():proofs[uid]={'digest':fingerprint(unit),'answer_key':unit_answer_keys[uid],'answer_scope_version':SOURCE_ANSWER_SCOPE_VERSION,
                    'answer_ids':sorted(unit_answer_ids[uid]),'task':task,'proposal':deepcopy(reply['units'][uid]),'receipt':deepcopy(self.state['receipts'][task])}
                for uid in chunk:
                    if uid in source_rechecks:mark_source_rechecked(self.state,uid,self.state['receipts'][task])
        # Save the program's canonical responsibility mapping separately
        # from the independently reviewed original proposals/proof digests.
        proposals=self._apply_rule_ownership_overrides(units,proposals,answer_key)
        semantic_witness={}
        proposals,rules,decisions=canonicalize_reviewed_rule_proposals(cat,units,proposals,semantic_witness=semantic_witness)
        # Legacy responsibility corrections refer to raw clauses. A new
        # correction of an unresolved residual instead references the
        # canonical source span. Accept both exact identities; actual known
        # source effects still decide their own phase in the final pass.
        adjusted=self._apply_rule_ownership_overrides(units,proposals,answer_key)
        if adjusted!=proposals:proposals,rules,decisions=canonicalize_reviewed_rule_proposals(cat,units,adjusted,semantic_witness=semantic_witness)
        verify_local_bindings(local,proposals)
        changed=[uid for uid,view in mirrors.items() if proposals.get(uid)!=view['proposal']]
        if changed:
            raise ProgramError('整表文本和原表行的审核结论不一致，需要核对是否重复计算。',owner='scope_mapping',kind='coverage',rules=changed)
        finalize_scope(cat,rules)
        from bonus_agent.adaptive_debt_list import VERSION as debt_list_version
        semantic_meta={'source_semantic_version':semantic_witness['version'],'source_semantic_digest':semantic_witness['digest'],
                       **({'rule_scope_links':rule_links} if rule_links else {}),
                       **({'native_renderings':{k:v['digest'] for k,v in mirrors.items()}} if mirrors else {}),
                       **({'local_date_bindings':{k:fingerprint(v) for k,v in local.items()}} if local else {}),
                       'paired_source_authority_version':'physical_member_metric_link_v1',
                       'group_budget_source_version':'actual_normalized_month_budget_v1',
                       'registered_list_membership_version':debt_list_version,
                       'reference_amount_source_version':'actual_distinct_detail_snapshot_v1',
                       'source_reader_version':cat.reader_version,'material_source_proof':material_proof,
                       **({'primary_grain_contract':primary_decision} if primary_decision is not None else {}),**({'award_scope_contract':award_scope} if award_scope else {})}
        if self.state.get('partition_parent_period'):semantic_meta['partition_parent_period']=self.state['partition_parent_period']
        if registered:=getattr(cat,'registered_confirmation_proofs',{}):
            semantic_meta['registered_confirmation_proofs']=deepcopy(registered)
        self.state['adaptive_source_semantics']=deepcopy(semantic_witness)
        self.event('adaptive/rules/source_semantic_contracts',True,{'version':semantic_witness['version'],'digest':semantic_witness['digest'],
            'actual_units':len(semantic_witness['units']),'changes':semantic_witness['changes'],
            'action':'原文完整语义单元决定职责及来源证据，不依赖模型恰好如何拆句；保留原始独立审核回执'})
        from bonus_agent.adaptive_rules import explicit_rule_effect
        self.state['adaptive_rule_effects']={rid:effect for rid,r in rules.items() if not units[r['unit']].get('authority') and not r.get('formula') and r.get('kind')!='output'
            and (effect:=explicit_rule_effect(r['quote'],units[r['unit']])) and effect['phase']==r['phase']}
        self._rule_ownership_context=(units,deepcopy(proposals),deepcopy(rules),answer_key)
        routed=answer_owner_overrides(self.state.get('questions',[]),rules)
        if routed!=self.state.get('question_owner_overrides',{}):
            self.state['question_owner_overrides']=routed
            if routed:self.event('adaptive/answer_routing',True,{'owners':routed,'reason':'已保存财务答复跟随原文责任修正；历史问题及答复不改写'})
        self.state['adaptive_rule_decisions']={k:{'disposition':v['disposition'],'reason':v['reason'],'file':v['source']['file'],'where':v['source']['where']} for k,v in decisions.items()}
        self.state['adaptive_rule_obligation_index']={rid:{'unit':r['unit'],'quote':r['quote'],'source':r['source'],'phase':r['phase']} for rid,r in rules.items()}
        # Document applicability is a source authority obligation, not the
        # selected primary population. Prove it before any data binding so
        # an expired supplemental rule cannot become an accidental filter.
        from bonus_agent.adaptive_authority import source_authority_proofs
        authority_proofs=source_authority_proofs(units,rules,period)
        missing_registration={rid:r for rid,r in rules.items() if r.get('source_effect')=='self_document_registered_scope_limit' and rid not in authority_proofs}
        if missing_registration:
            from bonus_agent.adaptive_authority import self_document_registered_scope_limit
            rid,r=next(iter(missing_registration.items()));origin=units[r['unit']];limit=self_document_registered_scope_limit(r['quote'])
            raise ProgramError(f'《{origin["file"]}》{origin["where"]}要求只能用于已登记组织、期间和原件指纹一致的批次，但当前实际登记凭证缺失或不符合这份文件的限定；不能直接复用旧财务答复。',
                owner='reference_mapping',kind='material',rules=[rid],location=f'{origin["file"]}/{origin["where"]}',
                details={'failure_code':'registered_confirmation_scope_missing','actual_material_conflict':True,'current_period':period,
                    'declared_scope':limit,'actual_registered_proof':origin.get('registered_confirmation_proof'),
                    'actual_source':{'unit':r['unit'],'file':origin['file'],'where':origin['where'],'quote':r['quote']}})
        unresolved_doc_scopes={rid:r for rid,r in rules.items() if r.get('source_effect')=='self_document_scope_limit' and rid not in authority_proofs}
        if unresolved_doc_scopes:
            rid,r=next(iter(unresolved_doc_scopes.items()));origin=units[r['unit']]
            raise ProgramError(f'《{origin["file"]}》{origin["where"]}明确限定本说明的原适用期间，但当前案卷是{period}；材料没有可核验的本批适用依据。不能把原说明的期间当成整个主集合期间，也不能擅自延伸该说明中的规则。',
                owner='reference_mapping',kind='material',rules=[rid],location=f'{origin["file"]}/{origin["where"]}',
                details={'failure_code':'document_scope_authority_missing','actual_material_conflict':True,'current_period':period,
                    'actual_source':{'unit':r['unit'],'file':origin['file'],'where':origin['where'],'quote':r['quote']}})
        profiles=_binding_context(cat,inventory,'basis',rules=rules);parts={}
        if any(p.get('column_observations') for p in profiles):
            # One shared explanation, without copying row contents or defaults.
            for profile in profiles:
                if profile.get('column_observations'):
                    profile['observation_note']='原件示例坐标，表头以下可能含合计或注释。按实际范围核验空值和混合类型，不擅自填零、改键或删行。'
                    break
        from bonus_agent.source_address_hints import REFERENCE_QUERY_HELP, SCOPE_ADVICE, addressed_rules
        source_requirements={k:{'quote':v['quote'],'meaning':v['meaning']} for k,v in rules.items()
            if k not in authority_proofs and v['phase']=='reference_mapping' and (v['level']=='source' or re.search(r'物理|列取|匹配|关联|对应',v['quote']))}
        scope_help=SCOPE_ADVICE if addressed_rules(source_requirements) else ''
        scope_rules=_clauses_for(rules,'scope_mapping')
        from bonus_agent.adaptive_object_plan import source_plan
        object_plan=source_plan(cat,inventory,rules)
        if object_plan:
            self.state['adaptive_object_plan']=object_plan
            self.event('adaptive/object_plan',True,{'proof':object_plan,'reason':'跨阶段顺序、实际主对象、物理唯一键及辅助查询约束供范围和独立审核使用；原有执行责任不变。'})
        else:self.state.pop('adaptive_object_plan',None)
        def validate_scope(v):
            _,scope_proofs=validate_scope_contract(cat,inventory,rules,period,v,parent_period=self.state.get('partition_parent_period'),event=self.event,direct_proof=direct_grain)
            if scope_proofs:self.state['adaptive_scope_normalization_proofs']={'candidate_digest':fingerprint(v),'proofs':scope_proofs}
        scope=self.ask('scope_mapping','scope_mapping',{'period':period,'physical_sheets':profiles,'rules':scope_rules,
                **({'actual_primary_grain':direct_grain} if direct_grain else {}),
                **({'actual_object_plan':object_plan} if object_plan else {}),
                'source_binding_requirements':source_requirements},
            '只建立真实项目主集合和项目级原始数据绑定，不预制派生数据表。项目键由本次制度指定，不预设月份/客户/产品。项目主集合来自真实业务明细；参考表不擅自新增项目。暂扣、欠款清单冻结和不发放属于后续实际资金去向，绝不等同于删除业务项目；除非原文明示该记录不参与核算或应排除。主集合where为逐明细布尔筛选：例如原文明确仅排除零值，应使用字段!=0，不能使用字段!=abs(字段)或只保留正数。'
            '【跨节点的实际业务方向】actual_object_plan为本批原文顺序及物理来源证据，不是当前额外执行规则。先核对哪个对象独立计算，然后才建立population；最终输出粒度或辅助明细的过滤条件不能替代基础计算对象。exact_primary_object若存在须使用所证实物理表和原文唯一键。辅助明细上的审批、期间等条件若属于按对象求和，应留于该对象内部查询，不能用辅助明细作为population从而排除无匹配对象。独立审核也必须先核对本版完整对象方向。'
            +DATASET_HELP+'\n'+EXPRESSION_HELP+'\n输出{"datasets":{...},"population":{"dataset":"主数据集ID","keys":[由原文决定的任意组合键字段],"where":真实明细筛选表达式（无则true）, "rules":[条款ID]}}。'
            '程序会将主对象唯一的真实月份键限制在案卷所选核算期间；不要把历史月份纳入本期主集合，原始历史数据仍保留供累计/平均等指标按原文查询。'
            '先覆盖范围、主对象属性和后续计算所需的真实主字段。真实原始记录可以有相同项目键，由引擎分组；不从同一原始明细另造只含项目键的project_master并声明原件唯一。where的所有字段来自实际population.dataset同一行。分类、档次、项目新老等不等于原始行排除。若actual_primary_grain明确本期人员全员（含0金额）均需保留，where不能用资格/是否有奖励记录筛掉在册员工，资格属于后续金额条件。参考/历史及其他粒度源可留给下一绑定节点；人员主表若是主对象外键目标、参数来源或全表校验对象，也必须在总额确认前绑定并核查实际数据。'+scope_help,validate_scope)
        from bonus_agent.explicit_source_binding import physical_answer_evidence
        if binding_evidence:=physical_answer_evidence(cat,scope,rules):
            semantic_meta['physical_answer_evidence']=binding_evidence
        parts['scope_mapping']=scope;datasets=deepcopy(scope['datasets'])
        ref_rules=_clauses_for(rules,'reference_mapping')
        from bonus_agent.adaptive_source_assertions import EFFECTS as source_assertion_effects,processing_overview_rule
        owned_assertions={rid:r['quote'] for rid,r in ref_rules.items() if r.get('source_effect') in source_assertion_effects or processing_overview_rule(r)}
        if authority_proofs:
            self.state['adaptive_source_authority_proofs']=deepcopy(authority_proofs)
            self.event('reference_mapping/authority_evidence',True,{'proofs':authority_proofs,'action':'只用实际当期授权证明程序性来源约束；真实业务决定保留在各自计算节点，不构造恒真检查'})
        ref_rules={rid:r for rid,r in ref_rules.items() if rid not in authority_proofs and rid not in owned_assertions}
        from bonus_agent.adaptive_reference_evidence import explicit_recipient_sources
        from bonus_agent.adaptive_history import history_axes,history_months
        recipient_authorities=explicit_recipient_sources(cat,rules)
        historical_axes=history_axes(cat,scope,rules)
        def validate_ref(v):
            observations=[];reference_keys=[]
            receipts=validate_reference_contract(cat,inventory,rules,period,scope,v,authority_proofs=authority_proofs,event=self.event,parent_period=self.state.get('partition_parent_period'),review_observations=observations,review_key_observations=reference_keys)
            self.state['adaptive_reference_source_receipts']={'candidate_digest':fingerprint(v),'receipts':deepcopy({rid:receipts[rid] for rid in owned_assertions if rid in receipts}),
                'duplicate_key_observations':observations,'reference_key_evidence':reference_keys}
        from bonus_agent.reference_comparison import comparison_help
        reference=self.ask('reference_mapping','reference_mapping',{'period':period,'physical_sheets':profiles,'rules':ref_rules,
                **({'actual_object_plan':object_plan} if object_plan else {}),
                'global_binding_assertions':{k:v['binding_assertions'] for k,v in rules.items() if v.get('binding_assertions')},
                'required_basis_metrics':_compact({k:v for k,v in rules.items() if v['phase'] in METRIC_PHASES and re.search(r'表|明细|清单|资料|数据|匹配|关联|查询|取值',v['quote'])}), 'already_bound':_schema_summary(datasets,physical=True),'population':scope['population'],
                'actual_population_boundary':{rid:rules[rid]['quote'] for rid in primary_population_invariants(rules)},
                'program_owned_source_checks':validate_primary_source_month_partitions(cat,scope,rules),
                'program_verified_authority_requirements':authority_proofs,
                'actual_policy_table_index':[{'id':tid,'title':t.title,'file':t.file,'page':t.page,'sheet':t.sheet_name or None} for tid,t in cat.tables.items()],
                **({'actual_recipient_source_authorities':recipient_authorities} if recipient_authorities else {}),
                **({'actual_history_requirement':{'axes':historical_axes,'required_months':sorted(history_months(period)),'note':'程序按实际历史表与当前销售逐组勾稽；只核算当期不等于仅需当期历史'}} if historical_axes else {}),
                **({'program_owned_source_assertions':owned_assertions} if owned_assertions else {})},
            '只绑定补充、历史、预算、考核等真实参考数据。已有主数据集不要重复声明。按当前规则确定期段、单位、粒度、重复记录含义；历史和当期来源不能混淆。所有已声明原始外键的真实目标表均需在本节点完成绑定及实际校验；有适用于全部业务表的明确布局/单位约束时，把全部业务表（含后续人员主表与人员层参数原表）预先绑定并校验，不执行人员金额。'
            '逐项核对实际所需字段：每个非键取数都应对应当前真实指标、全局数据质量或明确归属义务，fields.rules写实际依据。不要复制整张原表的金额、备注、历史结果和匹配列。只有键核对需要时先绑定真正名单的键视图，人员姓名、份额在归属节点单独读取，不能把历史底稿金额当作本期计算输入。formula_or_error_columns只是原件结构观察，明确必要的公式才实际求值；无对应实际义务的字段不要绑定。存在多个候选源时按真实原文指定的文件和用途选择，不能从标题或历史金额猜测。'
            +DATASET_HELP+'\n原始材料字段绑定不编辑单元格值；财务已更正的材料以当前物理原件为准。含姓名及比例的复合文字字段仍为text，后续人员节点依据实际规则解析；单一数值比例才为ratio。已有already_bound含实际字段、粒度、物理绑定、规则引用和relationships；程序直接执行这些已登记的关系、字段约束、表头及单位检查。actual_population_boundary中的原文是本版真实授权主集合边界：允许仅存在于参考数据的记录不参与本次核算，不能把反向可选关联改为每个参考源行必须有销售单。program_owned_source_checks已完成的实际文件月份及物理范围不重新构造检查。'
            '\nprogram_verified_authority_requirements中的明确当期授权范围和来源证明由程序独立重验，仅作只读证据；不用将其编成数据字段、公式、恒真检查或authority_proofs修改。实际业务决定仍在其责任计算节点执行。'
            '程序根据实际来源自动生成的history_contract及source_history:数据集仅用于已核验的月份/分组/金额累计明细；无需在其上增加项目键、唯一性、其他字段或重写来源。若独立规则需要额外的真实字段或粒度，另行绑定数据集；若历史原件、范围或勾稽有真实差异，提供具体反例。'
            'program_owned_source_assertions列出的实际规则ID已分配给程序执行全量来源证明（包括实际参考键比较、实际制度索引、表清单、数量、布局、字段约束及纯流程性指标总说明）。纯流程总说明的具体指标仍按后续各真实原文执行并独立审核，不需制造额外检查。绑定所需真实数据集与字段即可，不为这些ID提交source_checks、恒真检查或伪造回执；独立复核读取program_verified_reference_source_receipts中的同一原文及实际证据。索引定位不代替后续资金公式。'
            '字段kind=ratio不等于0–100%或±100%的业务限值；原文规定保留空值、缺值兜底或按档位取值时，不添加未经授权的minimum/maximum或数值合理范围。唯一性和外键由grain/relationships执行，不需要重复count/distinct_count/unique/all检查。仅当原文存在尚未被上述真实合同实现的独立校验义务时才输出checks，否则明确checks=[]。'
            '\n独立的真实来源核对规则可提交source_checks（可选），不要求原文符合某种固定句式。键比较写 {"实际条款ID":{"kind":"key_coverage_comparison","quote":"该实际条款的完整原文","key_field":"已绑定主对象键字段","alternatives":{"候选名称":{"0":"实际备用列","1":"第二个真实主来源视图的备用列"}},"references":[{"dataset":"实际绑定参考表","key_map":{"主键字段":"参考字段"}}]}}。alternatives必须按实际主数据源顺序从0开始覆盖每个来源视图，key_map必须包含全部真实主键；程序重算每个候选真实匹配，不使用历史数量作目标。制度索引写 {"实际条款ID":{"kind":"policy_table_index","quote":"完整原文","entries":[{"table":"真实表ID","file":"实际文件名","label":"原文类别","page":实际页码,"sheet":实际工作表或null}],"usage":"tier或parameters"}}。页码/工作表必须与actual_policy_table_index一致；最终资金图必须真实使用这些表。仅对真实来源/绑定校验且无金额公式的条款采用这两种合同，不能代替其他规则。source_check_proofs由程序生成，独立复核必须核对该原文是否真的要求所提交的完整操作。'
            '\n输出{"datasets":{...},"checks":[{"id":"检查ID","expr":真实布尔表达式JSON对象,"message":"不符时的具体含义","rules":[条款ID]}],"source_checks":{可选实际来源核对}}。已有关系完整且无新增需求时明确输出{"datasets":{},"checks":[]}。禁止将SQL/集合符号/自然语言/常量true当成可执行表达式；仅本层数据检查，依赖未来指标的检查留后续计算节点。'+REFERENCE_QUERY_HELP+comparison_help(ref_rules),validate_ref,archive_epoch='physical-binding-evidence-v3')
        if reference.get('history_contract',{}).get('axes',{}).get('answer_binding'):
            semantic_meta['answer_history_version']='physical_nonzero_v1'
        parts['reference_mapping']=reference;_merge_map(datasets,reference['datasets'],'数据集','reference_mapping')
        aggregate=_empty_fragment();aggregate['checks']=deepcopy(reference['checks'])
        scope_probe=_compile_prefix(cat,scope['datasets'],scope['population'],_empty_fragment(),period,calculate=False,allow_unbound=True)
        attrs={**source_attributes(scope,scope_probe),**source_aggregates(cat,scope,rules)}
        from bonus_agent.adaptive_symbols import build_symbol_contract
        self._symbol_contract=build_symbol_contract(scope,scope_probe,attrs)
        self.state['adaptive_symbol_contract']=deepcopy(self._symbol_contract)
        if attrs:
            parts['source_attributes']={'metrics':attrs};aggregate['metrics'].update(deepcopy(attrs))
            self.event('adaptive/source_attributes',True,{'metrics':list(attrs),'reason':'实际主集合粒度保证每对象唯一源行，保留原始字段及其真实查询'})
        validated_basis=None
        for phase in METRIC_PHASES:
            phase_rules=_clauses_for(rules,phase)
            from bonus_agent.adaptive_primary import direct_funding_binding_rules
            binding_only=direct_funding_binding_rules(direct_grain,phase_rules) if phase=='hold_policy' else set()
            funding_witness={}
            source_funding=recognize_residual_funding(phase_rules,diagnostic=funding_witness) if phase=='hold_policy' else None
            if phase=='hold_policy' and source_funding is None:
                from bonus_agent.adaptive_funding import (complete_residual_companions,signed_value_policy_proof,
                    proved_signed_companion_assignments,normalize_proved_signed_companions)
                source_funding=recognize_residual_funding(phase_rules,diagnostic=funding_witness,extended=True,allow_partial=True)
                if source_funding and source_funding.get('unclassified_rules'):
                    pending=source_funding;additional=pending['unclassified_rules']
                    signed_proved=proved_signed_companion_assignments(phase_rules,additional)
                    def valid_companions(v):
                        normalize_proved_signed_companions(v,signed_proved)
                        return complete_residual_companions(pending,phase_rules,v)
                    signed_readonly=[{'path':['assignments',rid],'value':p['assignment'],'source':p['source']} for rid,p in signed_proved.items()]
                    decision=self.ask('adaptive/hold_policy/residual_companions',phase,
                        {'verified_topology':{k:v for k,v in pending.items() if k!='rules'},
                         'actual_original_core':{rid:phase_rules[rid]['quote'] for rid in phase_rules if rid not in additional},
                         'additional_original_clauses':{rid:{'quote':phase_rules[rid]['quote'],'formula':phase_rules[rid].get('formula')} for rid in additional},
                         'actual_signed_value_policy_proofs':{rid:p for rid in additional if not phase_rules[rid].get('formula') and (p:=signed_value_policy_proof(phase_rules[rid]['quote']))},
                         'program_proved_signed_assignments':signed_proved},
                        '当前资金图的真实原文已经证明无条件扣减、条件暂扣余额、正常归属和舍入的共同结构。只核对未分类的真实补充原文，不能创造数值、改写条件或根据计算结果倒推。'
                        '逐条分配责任：same_risk_formula=重复声明同一实际扣减的完整字面公式，其余文字仅确认现有加法、余额条件、闭合；confirmed_same_graph=明确引用并沿用已展示的现行分类规则，不另增条件；signed_values=明确负值也按同一算式保留符号；separate=有新的独立扣减、条件、金额、舍入等，现有资金图不足。真实不同义务必须选separate，不能为求通过而丢弃。'
                        'actual_signed_value_policy_proofs含程序从完整原文核对的有符号算式和禁止擅自归零等保护语句；禁止归零不是另一个归零公式。该原文仍是实际资金和人员后续复算的义务。若还有真实独立动作，指出完整原文，不新增未写明的动作或字段。'
                        '返回{"assignments":{"每个additional_original_clauses实际ID":{"quote":"完整真实原文","effect":"上述枚举","reason":"为何是同一原文义务或不同计算"}}}。独立复核逐条核对，不接受遗漏。重复字面公式随后还须通过程序实际结构等价验证。'
                        'program_proved_signed_assignments是程序已按完整原文证明的有符号运算责任，保留在完整合同；无需自行添加formula、actual_signed_value_policy_proofs或新增字段。',
                        valid_companions,
                        **({'review_readonly_fields':signed_readonly,
                            'review_instructions':'核对剩余真实补充义务是否另有金额动作、例外或实际不同算式。program_owned_candidate_fields保留程序从完整原文逐段核验的同一有符号算式责任，完整合同已包含它；不可将禁止归零编成归零公式，也不用补写程序内部证明字段。人员汇总是否保留负号还会在真实人员计算中独立核验；本审核只核对资金补充原文责任。若实际原文明确另有义务，须指出对应真实条款和反例；否则无差异明确PASS。'} if signed_readonly else {}))
                    source_funding=complete_residual_companions(pending,phase_rules,decision)
                    if source_funding is not None:semantic_meta['residual_companion_contract']=decision
            if phase=='hold_policy' and source_funding is None:self.preflight_residual_funding_boundary(phase_rules,funding_witness)
            if source_funding is not None:
                # The original policy proves a complete residual-withholding
                # topology. Do not ask a model to generate several mutually
                # dependent arithmetic groups or a second funding selection.
                compiled={};physical_condition=None
                legacy=source_funding['legacy']
                if pair:=rules[legacy].get('paired_formula'):
                    from bonus_agent.adaptive_paired_category import actual_paired_source_contracts,reviewed_membership_projections
                    condition_probe=_compile_prefix(cat,datasets,scope['population'],_empty_fragment(),period,calculate=False,allow_unbound=True)
                    projection=reviewed_membership_projections(cat,scope,datasets,aggregate['metrics'],{legacy:pair},rules,condition_probe,include_linked_metric_authority=True,registered_list_membership=True)
                    if projection:
                        parts['source_condition_projections']=deepcopy(projection)
                        _merge_map(aggregate['metrics'],projection['metrics'],'原件名单分类布尔条件',phase)
                        self.event('adaptive/hold_policy/actual_membership_condition',True,{'actual_proof':projection,'action':'保留原文字标记；复用当前原件完整项目键匹配的真实IF判断，不以文字、金额或默认值猜测资金条件。'})
                    physical_condition=actual_paired_source_contracts(cat,scope,datasets,aggregate['metrics'],{legacy:pair},rules,condition_probe,include_linked_metric_authority=True,registered_list_membership=True).get(legacy)
                    if physical_condition:semantic_meta['residual_condition_evidence_version']='actual_paired_source_v1'
                from bonus_agent.adaptive_funding import (required_membership_binding,normalize_required_membership_binding,
                    residual_operand_contract,normalize_residual_operand_binding,residual_operand_review_fields)
                required_flag=required_membership_binding(physical_condition)
                actual_operands=residual_operand_contract(source_funding,rules,aggregate)
                readonly=residual_operand_review_fields(actual_operands)
                if required_flag is not None:
                    readonly.append({'path':['freeze_flag'],'value':required_flag,'source':{'kind':'unique_actual_authoritative_complete_membership',
                        'actual_paired_source_contract':physical_condition,**({'upstream_categorical_projection':parts['source_condition_projections']['proofs'][legacy]} if 'source_condition_projections' in parts else {})}})
                if actual_operands:
                    self.event('adaptive/hold_policy/actual_operand_source_contract',True,{'actual_formula_operands':actual_operands,
                        'action':'按每条实际原文算式分别核验操作数，唯一可证明的上游指标由程序保留；有歧义的指标仍独立绑定，不把金额结果当作自己的输入。'})
                def valid_binding(v):
                    normalize_residual_operand_binding(v,actual_operands)
                    normalize_required_membership_binding(v,physical_condition)
                    sig=fingerprint(v)
                    if sig in compiled:return
                    candidate=build_residual_funding(source_funding,rules,aggregate,v,physical_condition=physical_condition)
                    proof_contract={'inventory':inventory,'clause_proposals':proposals,'parts':{**parts,phase:candidate},**semantic_meta}
                    result=replay_basis(cat,proof_contract,period)
                    compiled.clear();compiled[sig]=(candidate,fingerprint(proof_contract),result)
                binding=self.ask('adaptive/hold_policy/residual_bindings',phase,
                    {'period':period,'source_structure':source_funding,'gross_formula':rules[source_funding['gross']]['formula'],
                     'actual_funding_rules':{rid:phase_rules[rid]['quote'] for rid in source_funding['rules']},
                     'unconditional_hold_formula':rules[source_funding['risk']]['formula'],
                     'verified_metrics':{k:{'label':m['label'],'type':m.get('type'),'rules':m['rules'],'expr':m['expr']} for k,m in aggregate['metrics'].items() if m.get('type') in ('number','bool')},
                     **({'actual_formula_operand_contracts':actual_operands} if actual_operands else {}),
                     **({'actual_paired_source_contracts':{legacy:physical_condition}} if physical_condition else {}),
                     **({'program_required_freeze_flag':required_flag} if required_flag is not None else {}),
                     **_source_context(cat,units,phase_rules)},
                    '仅绑定真实原文两个金额算式的完整符号，以及已核验的冻结条件布尔指标。程序已从原文证明总额、每项目无条件暂扣、命中冻结条件时的剩余余额、资金守恒及项目舍入的明确拓扑。'
                    '不要编制额外金额公式、检查、参数或分支；冻结影响发放而非提成总额，正负全部按原文照算。'
                    'gross_symbols中每个原文非数字符号指向verified_metrics的实际数值ID；risk_symbols中的总额符号必须引用source_structure.ids.gross，其余为已核验实际系数。freeze_flag引用真实条件布尔指标。'
                    '输出{"gross_symbols":{"原文符号":{"ref":"实际指标ID"}},"risk_symbols":{"原文符号":{"ref":"实际指标ID"}},"freeze_flag":"实际布尔指标ID"}。独立复核只核对实际来源和符号绑定，不将总额改成应发金额。'
                    +(' actual_formula_operand_contracts分别由gross_formula和unconditional_hold_formula的实际语法生成required_names，结果列名不在其自身公式的操作数中。gross_symbols绝不能引用尚未生成的source_structure.ids.gross；risk_symbols仅实际总额操作数可以使用该ID。fixed是实际来源和已执行指标表达式唯一证明的绑定，程序自动保留；对应项允许省略。仅填写未唯一证明的required_names，不能以另一条公式的操作数覆盖当前公式。' if actual_operands else '')
                    +(' actual_paired_source_contracts是真实当前完整键名单/物理状态证明；若membership.authority_proved=true，使用其实际metric_candidates中的完整键成员布尔指标，不以明细状态名字或金额相似替换；原文两个资金分支均须保留。' if physical_condition else '')
                    +(' program_required_freeze_flag是本批原件唯一已证明的名单输入条件，程序自动安装；允许省略该字段，只需编制两个金额符号。source_structure.ids是资金输出而不是冻结输入。独立审核应核对只读条件的实际来源，不用输出金额替代名单成员判断。' if required_flag is not None else ''),valid_binding,
                    **({'review_readonly_fields':readonly,'review_instructions':'独立核对当前真实资金算式的各自操作数与真实已有指标。program_owned_candidate_fields保留程序由实际原文语法、真实已审核的唯一上游指标和完整物理条件证明的只读绑定；这些字段可能不在可编辑candidate中，但都在完整合同中。不得把gross公式的输出ID当作自身操作数，也不得把risk公式实际总额操作数或完整名单布尔条件改成别的金额/状态。对任何确有原文冲突或未证明的可编辑金额符号，应给出具体实际来源反例；无差异明确PASS。'} if readonly else {}))
                valid_binding(binding)
                merged,validated_digest,validated_result=compiled[fingerprint(binding)]
                validated_basis=(validated_digest,validated_result)
                task='adaptive/hold_policy/funding';proof={'source_structure':source_funding,'actual_symbol_binding':binding,'funding':merged['funding']}
                receipt={'status':'PASS','inputs':fingerprint(proof),'output':fingerprint(merged['funding']),'reviewer':'程序','review':'原文资金结构已证明，真实模型符号绑定独立复核，逐对象完整资金去向与两条运算路径一致','confidence':'deterministic_residual_funding'}
                self.state.setdefault('specs',{})[task]=deepcopy(merged['funding']);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            else:
                if binding_only:self.event('adaptive/hold_policy/direct_funding_summary_requirements',True,{'actual_rules':{rid:phase_rules[rid]['quote'] for rid in binding_only},'action':'全批总额、资金闭合及明确唯一末端舍入由实际资金图和引擎验证，不在每名员工的计算组重复声明终点或整批合计'})
                merged=self._compile_phase(phase,{rid:r for rid,r in phase_rules.items() if rid not in binding_only},rules,units,datasets,scope,aggregate)
            if phase=='coefficient_policy':
                # Keep unaffected and historical contracts on their original evidence rules.
                from bonus_agent.reconciled_status import PREFIX as status_prefix
                if any(mid.startswith(status_prefix) for mid in merged['metrics']):
                    source=self.state.get('specs',{}).get('adaptive/coefficient_policy/source_reference_adjustments',{})
                    actual=source.get('actual_source_proof',{}).get('reconciled_order_status')
                    if not actual:
                        raise ProgramError('冻结标记缺少原单核对证据，请重新核对明细与清单。',owner=phase,kind='coverage')
                    semantic_meta['reconciled_order_status']=deepcopy(actual)
                budget=self.state.get('specs',{}).get('adaptive/coefficient_policy/source_group_budget',{})
                if any(b.get('pivot_sum_source') and b['metrics'][0] in merged['metrics']
                       for b in budget.get('bindings',{}).values()):
                    semantic_meta['group_budget_source_version']='actual_pivot_sum_budget_v2'
            if phase=='hold_policy' and source_funding is None:
                combined=deepcopy(aggregate);_merge_fragment(combined,merged,phase)
                from bonus_agent.withheld_branches import project_withheld_branches,witnessed_bindings
                checked_bindings=witnessed_bindings(cat,scope,datasets,combined,rules,period)
                def complete_funding(v):
                    part=deepcopy(merged);part['funding']=deepcopy(v);plan={'funding':part['funding'],'metrics':deepcopy(combined['metrics'])}
                    if binding_only and isinstance(part['funding'].get('rules'),list):
                        part['funding']['rules']=list(dict.fromkeys([*part['funding']['rules'],*(rid for rid in phase_rules if rid in binding_only)]))
                    witness=materialize_literal_single_offset(plan,combined['formula_bindings'],rules,phase=phase,local_metrics=part['metrics'])
                    branches=project_withheld_branches(plan,checked_bindings,rules,part['metrics']) if not witness else None
                    return part,witness,branches
                def valid_funding(v):
                    from bonus_agent.adaptive_funding_equivalence import normalize_equivalent_rounding_source
                    if equivalent:=normalize_equivalent_rounding_source(combined['metrics'],v):
                        self.event('adaptive/hold_policy/funding_equivalent_rounding_source',True,{'actual_proof':equivalent,'action':'按实际ROUND输入统一未舍入余额ID；所有布尔分支金额严格相等，其他原文保留为实际对账，不增加或删除金额'})
                    part,_,branches=complete_funding(v);probe_parts={**parts,phase:part}
                    replay_basis(cat,{'inventory':inventory,'clause_proposals':proposals,'parts':probe_parts,**semantic_meta,
                        **({'withheld_branch_projection':branches} if branches else {}),
                        **({'partition_parent_period':self.state['partition_parent_period']} if self.state.get('partition_parent_period') else {})},period)
                source_formulae={rid:{'quote':rules[rid]['quote'],'target':b['target'],'symbols':b['symbols']} for rid,b in combined['formula_bindings'].items() if rid in rules and rules[rid].get('formula')}
                handoff={rid:{'quote':r['quote'],'meaning':r['meaning']} for rid,r in rules.items() if r['phase']=='roster' and (r.get('operation') in ('assignment','funding') or re.search(r'舍入|四舍五入|不设|不计算',r['quote']))}
                # The legacy shortcut is a final-only (no other real funding
                # destinations) topology, not a universal rule for personal
                # calculation. A newly reviewed grain goes through the same
                # explicit, checked funding contract as other objects.
                native_source=native_eligible_final_source(phase_rules) if direct_grain and not direct_grain.get('contract_version') else None
                direct=native_direct_final_funding(native_source,combined,phase_rules,direct_grain) if native_source else None
                if direct is None:direct=direct_funding_contract(phase_rules,rules,combined)
                if direct:
                    funding,proof=direct;valid_funding(funding)
                    task='adaptive/hold_policy/funding';receipt={'status':'PASS','inputs':fingerprint(proof),'output':fingerprint(funding),'reviewer':'程序','review':'实际单一归属原文与唯一终点公式可完全证明，无需创造项目暂扣阶段；后续总额仍进行独立模型复核','confidence':'deterministic_direct_funding'}
                    self.state['specs'][task]=deepcopy(funding);self.state['receipts'][task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                    self.event(task,True,{'receipt':receipt,'proof':proof})
                else:
                    from bonus_agent.adaptive_funding_equivalence import possible_funding_equivalences
                    equivalences=possible_funding_equivalences(combined['metrics'],combined['formula_bindings'],rules)
                    funding=self.ask('adaptive/hold_policy/funding',phase,{'period':period,'rules':phase_rules,'metrics':_metric_summary(combined['metrics']),
                           'compiled_original_formulas':source_formulae,'actual_handoff_rules':handoff,
                           'actual_symbolic_funding_equivalences':equivalences,
                           **({'source_withholding_instruction':'原文仅给出一个冻结金额时，destinations 只提交该完整条件金额。程序会按原文条件分别列示。另有明确分类或扣减顺序时按其依据办理。'} if checked_bindings is not combined['formula_bindings'] else {}),
                           **({'actual_funding_summary_requirements':{rid:phase_rules[rid]['quote'] for rid in binding_only}} if binding_only else {}),
                           **({'actual_primary_grain':direct_grain} if direct_grain else {}),
                           'stage_contract':{'scope':'primary objects before human total confirmation','allowed_metric_ids':list(combined['metrics']),'person_calculation_after_confirmation':not bool(direct_grain)},
                           'existing_expressions':{k:v['expr'] for k,v in combined['metrics'].items() if v.get('owner')=='hold_policy'}},
                        '只绑定总额确认前主对象层已经实际编译的资金指标，不再创造新公式。total/payable/alloc必须从stage_contract.allowed_metric_ids中选择。若actual_primary_grain明确员工本身就是计奖主对象，alloc就是已核算的个人最终实发；实际计奖总额、预发扣抵或其他明确资金去向、未舍入余额及舍入后的实发应按原文分别连接，不能因为没有共享奖金池而删除扣抵。若主对象非人员，则不得引用尚未编制的后置人员金额。核对compiled_original_formulas和actual_handoff_rules实际计算终点及归属方式。本阶段rules为空表示没有本阶段新增规则，不要求设置暂扣或奖励池；原文明确无主对象扣减时total/payable/alloc才可同指已计算金额。'
                        'actual_symbolic_funding_equivalences若证明原文另一个金额公式与某个已核验资金指标或多个实际去向之和在全部布尔分支严格相等，保留该原文义务，不能因为本资金映射不重复列出同一金额就删除它。程序在实际选中的资金图上重新证明并安装逐对象对账检查；不把等价原文另当一笔支付。payable应选alloc的实际ROUND未舍入输入；不同ID但分支恒等时程序统一到实际舍入输入，不应反复改写等价ID。不同或未知公式仍必须进入实际资金图。'
                        '输出{"total":"总额指标ID","payable":"未额外舍入的归属金额指标ID","alloc":"按本批舍入后的归属金额指标ID（若无项目舍入可同payable）","destinations":{"其他资金去向指标ID":"报表标签"},"labels":{"total":"总额名称","alloc":"实际归属金额名称"},"summary_digits":本批汇总位数,"rules":[实际条款ID]}。标签须唯一。每主对象总额=未额外舍入归属金额+所有暂扣/其他去向。确保所有影响金额的有效规则确实进入资金计算。',valid_funding)
                merged,bridge,branches=complete_funding(funding)
                if branches:
                    semantic_meta['withheld_branch_projection']=branches
                    self.event('adaptive/hold_policy/withheld_branches',True,{'proof':branches,
                        'action':'按原文两种互斥条件拆列已冻结金额。每个项目只列入实际命中的一类，不另扣或修改应发金额。'})
                if bridge:self.event('adaptive/hold_policy/literal_single_offset',True,{'proof':bridge,'action':'仅依据实际原文的单一扣减和零保底公式登记真实资金差额；逐项目守恒与独立总额复核照常执行'})
            parts[phase]=merged;_merge_fragment(aggregate,merged,phase)
            self.state['specs'][phase]=deepcopy(merged)
            self.event(phase,True,{'metrics':list(merged['metrics']),'rule_count':len(phase_rules),'groups_validated':True})
        # Actual required report record counts must be computed before the
        # first financial approval, not discovered after personnel payment.
        # Binding selects a verified membership; the program counts it.
        from bonus_agent.adaptive_report_counts import (missing_report_record_counts,report_count_candidates,compile_report_record_counts,
            literal_shared_record_count_bindings,compiled_count_evidence)
        if expected_counts:=missing_report_record_counts(rules,aggregate['metrics'],direct_primary=bool(direct_grain)):
            count_sources=report_count_candidates(aggregate['metrics'])
            if not count_sources:raise ProgramError('制度明确要求记录数，但当前没有已核验的实际记录集合可计数；须先编制真实记录关联与筛选',owner='project_policy',kind='coverage',rules=[x['rule'] for x in expected_counts],details={'failure_code':'report_record_count','requested_fields':[x['label'] for x in expected_counts]})
            def compile_counts(v):
                # compiled_counts is produced exclusively by the program;
                # the independent reviewer sees the real new COUNT query,
                # not merely the name of its existing SUM membership.
                clean={k:x for k,x in v.items() if k!='compiled_counts'} if isinstance(v,dict) else v
                result=compile_report_record_counts(rules,aggregate['metrics'],clean,direct_primary=bool(direct_grain))
                v['compiled_counts']=compiled_count_evidence(result);return result
            task='adaptive/report_requirements/record_counts'
            if literal:=literal_shared_record_count_bindings(rules,aggregate['metrics'],direct_primary=bool(direct_grain)):
                count_decision,witness=literal;compile_counts(count_decision)
                semantic_meta['report_query_literal_proof']=witness
                receipt={'status':'PASS','inputs':fingerprint(witness),'output':fingerprint(count_decision),'reviewer':'程序','review':'实际原文同一具名记录集合唯一对应；程序按真实数据集、匹配和筛选生成COUNT，完整结果继续独立总额复核','confidence':'literal_shared_record_membership'}
                self.state.setdefault('specs',{})[task]=deepcopy(count_decision);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]='hold_policy'
                self.event(task,True,{'receipt':receipt,'actual_source_proof':witness,'compiled_counts':count_decision['compiled_counts']})
            else:
                count_decision=self.ask(task,'hold_policy',
                    {'period':period,'required_output_fields':[{**x,'quote':rules[x['rule']]['quote']} for x in expected_counts],
                     'verified_record_sets':{mid:{**v,'actual_source_rules':{rid:rules[rid]['quote'] for rid in v['rules'] if rid in rules}} for mid,v in count_sources.items()}},
                    '只为原文明确要求、尚未生成的记录数输出字段指定真实已核验的同一记录集合。不编制奖金金额、不改变筛选、预算或任何资金公式。source_metric只定位真实记录集合，即使原指标为sum也不读金额结果。程序复用选中的dataset、match、where生成新COUNT，逐对象计数；独立复核只检查原文同一集合及程序生成的compiled_counts中的实际COUNT条件，不因原指标名为金额而要求一个不存在的新指标ID。'
                    '返回{"bindings":{"实际输出字段名称":{"source_metric":"verified_record_sets中的实际指标ID","reason":"按原文证明是同一批合格/有效记录"}}}。compiled_counts由程序生成，不要编造或修改。若确实缺少该记录集合的实际筛选证据，明确具体缺失来源/规则，不随意选择。',compile_counts)
            count_metrics=compile_counts(count_decision);parts['report_metrics']={'metrics':count_metrics};semantic_meta['report_query_contract']=count_decision
            self.event('adaptive/report_requirements/record_count_execution',True,{'actual_bindings':count_decision,'metrics':count_metrics,'action':'实际报表所需记录数在总额审批前编译，复用真实记录集合，不改变任何奖金金额'})
        saved={'inventory':inventory,'clause_proposals':proposals,'parts':parts,**semantic_meta,**({'partition_parent_period':self.state['partition_parent_period']} if self.state.get('partition_parent_period') else {})}
        # The identical source contract has already been fully evaluated
        # before independent review of its symbol mapping. Reuse that exact
        # proof within this build rather than performing the same large DAG
        # and trace replay a second time. The final file/authority fingerprint
        # check and confirmation-time replay are still required.
        p,basis,obligations,ds,fragment=validated_basis[1] if validated_basis and validated_basis[0]==fingerprint(saved) else replay_basis(cat,saved,period)
        self.state['adaptive_basis_contract']=saved
        return p,basis,obligations,ds,fragment

    def _prepare_reference_adjustments(self,scope,datasets,units,all_rules,history,prepared,*,only_reconciled=False):
        phase='coefficient_policy'
        adjustments,adjusted_covered,adjustment_proof=source_reference_adjustments(self.catalog,scope,datasets,units,all_rules,history,prepared['schedules'],period=self.period,registered_list_membership=True,distinct_detail_snapshots=True,reconcile_status=True)
        if only_reconciled and 'reconciled_order_status' not in adjustment_proof:
            return set(),{}
        if adjustments:
            _merge_map(prepared['metrics'],adjustments,'真实参考金额及冻结标记',phase)
            task='adaptive/coefficient_policy/source_reference_adjustments'
            proof={'metrics':adjustments,'actual_source_proof':adjustment_proof,'covered_rules':sorted(adjusted_covered)}
            receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'datasets':datasets,'history':history,'schedules':prepared['schedules'],'period':self.period,'rules':all_rules}),
                'output':fingerprint(proof),'reviewer':'程序','review':'原文明示参考源分组、完整项目键、实际快照金额、缺值及系数档位已经绑定；需要分类的参考比率保留后续实际系数任务',
                'confidence':'deterministic_source_reference_adjustments'}
            self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
            self.event(task,True,{'receipt':receipt,'proof':proof})
        return adjusted_covered,adjustment_proof

    def _compile_phase(self,phase,phase_rules,all_rules,units,datasets,scope,previous):
        # The lifecycle is fixed, the business stages are conditional. An
        # empty obligation set must not trigger an LLM to hallucinate rules
        # from other phases or invent a coefficient/deduction just to fill it.
        if not phase_rules:
            prepared=_empty_fragment()
            if phase=='coefficient_policy' and any(r.get('paired_formula') and r.get('phase')=='hold_policy' for r in all_rules.values()):
                self._prepare_reference_adjustments(scope,datasets,units,all_rules,{},prepared,only_reconciled=True)
            return prepared
        provenance_requirements={rid:r for rid,r in phase_rules.items() if r.get('parameter_provenance')}
        phase_rules={rid:r for rid,r in phase_rules.items() if rid not in provenance_requirements}
        phase_pairs={rid:r['paired_formula'] for rid,r in phase_rules.items() if r.get('paired_formula')}
        from bonus_agent.adaptive_paired_category import actual_paired_source_contracts,PAIRED_SOURCE_GUIDANCE
        paired_sources={}
        if phase_pairs:
            pair_probe=_compile_prefix(self.catalog,datasets,scope['population'],_empty_fragment(),self.period,calculate=False,allow_unbound=True)
            paired_sources=actual_paired_source_contracts(self.catalog,scope,datasets,previous['metrics'],phase_pairs,all_rules,pair_probe,include_linked_metric_authority=True,registered_list_membership=True)
        def enrich_paired_context(data,group,available):
            paired={rid:phase_pairs[rid] for rid in group['rules'] if rid in phase_pairs}
            if not paired:return False
            data['actual_paired_formula_contracts']=paired
            data['actual_boolean_condition_producers']={mid:{'label':m['label'],'expr':m['expr'],'source_rules':{r:all_rules[r]['quote'] for r in m.get('rules',[]) if r in all_rules}}
                for mid,m in available['metrics'].items() if m.get('type')=='bool'}
            data['actual_paired_source_contracts']={rid:paired_sources[rid] for rid in paired if rid in paired_sources}
            branch_ids={normalized(x) for pair in paired.values() for x in pair['expressions']}
            data['actual_existing_formula_dependencies']={rid:{'target':b['target'],'source_quote':all_rules[rid]['quote'],
                'actual_expr':available['metrics'][b['target']]['expr'],'actual_symbols':b['symbols']}
                for rid,b in available['formula_bindings'].items() if rid in all_rules and b.get('target') in available['metrics'] and
                (all_rules[rid]['phase']==phase or normalized(all_rules[rid].get('formula') or '') in branch_ids)}
            return True
        prepared,table_covered=self._compile_native_schedules(phase,phase_rules,units)
        if phase=='hold_policy' and self.state.get('adaptive_primary_grain') and not self.state['adaptive_primary_grain'].get('contract_version') and (source:=native_eligible_final_source(phase_rules)):
            available=deepcopy(previous);_merge_fragment(available,prepared,phase);compiled={}
            def validate_final(binding):
                fragment=build_native_eligible_final(source,binding,available,all_rules,owner=phase)
                combined=deepcopy(available);_merge_fragment(combined,fragment,phase)
                program=_compile_prefix(self.catalog,datasets,scope['population'],combined,self.period,owner=phase)
                coverage(all_rules,{phase:fragment},phases=[phase],required_ids=source['rules'],formula_bindings=combined['formula_bindings'],metrics=combined['metrics'],parameters=program.inputs.parameters,keys=scope['population']['keys'])
                compiled.clear();compiled.update(fragment);return program
            task='adaptive/hold_policy/native_eligible_final_binding';binding=self.ask(task,phase,
                {'period':self.period,'actual_final_source':source,'existing_metrics':_metric_summary(available['metrics']),
                 'verified_formula_outputs':{rid:b['target'] for rid,b in available['formula_bindings'].items()},
                 'actual_eligibility_candidates':{mid:{'label':m['label'],'rules':{r:all_rules[r]['quote'] for r in m['rules'] if r in all_rules and '资格' in all_rules[r]['quote']}}
                     for mid,m in available['metrics'].items() if m.get('type')=='bool' and any('资格' in all_rules.get(r,{}).get('quote','') for r in m['rules'])},
                 'available_parameters':list(available['parameters']),**_source_context(self.catalog,units,{rid:phase_rules[rid] for rid in source['rules']})},
                '实际原文完整定义了有资格者的最终应发公式和无资格者0分支。只绑定每个原文非数字符号以及实际已核验资格布尔指标。verified_formula_outputs给出了原文已定义中间量的真实目标，必须直接引用；不得选已经扣减、封顶或舍入过的替代中间量。'
                '所有数字、计算顺序、条件和重复原文绑定由程序按实际原文直接编译。不声明参数、数值、公式、总额、检查或新指标。输出{"symbols":{"原文非数字符号":{"ref":"实际数值指标ID"}或{"param":"实际参数ID"}},"eligibility":"实际已核验资格布尔指标ID"}。',validate_final)
            program=validate_final(binding)
            actual=deepcopy(available);_merge_fragment(actual,compiled,phase)
            policy_evidence=native_final_policy_evidence(source,actual,program,phase_rules,all_rules,self.state['adaptive_primary_grain'],catalog=self.catalog)
            compiled['metrics'][source['target']]['rules']=list(dict.fromkeys([*source['rules'],*policy_evidence]))
            _merge_fragment(prepared,compiled,phase);table_covered.update(source['rules']);table_covered.update(policy_evidence)
            self.event('adaptive/hold_policy/native_eligible_final_formula',True,{'actual_source':source,'actual_symbol_binding':binding,'formula':compiled['metrics'][source['target']]['expr'],
                'action':'已审核的真实原文完整生成资格、金额和零分支；数字与舍入精度直接来自原文，不允许再次抄写参数或中间封顶'})
            if policy_evidence:self.event('adaptive/hold_policy/native_final_policy_evidence',True,{'actual_rule_checks':policy_evidence,
                'action':'按实际已执行公式、精度和逐对象/逐记录证据落实终点规则；未证明的原文仍留下一节点，不用恒真检查或重复最终金额通过'})
        source_adjustment_families=[]
        if phase=='project_policy':
            conditional,condition_proof=source_conditional_formulas(self.catalog,scope,phase_rules,previous['metrics'])
            if condition_proof:
                _merge_fragment(prepared,conditional,phase)
                table_covered.update(condition_proof)
                # Validate actual field values and the complete original
                # conditional before saving a deterministic source receipt.
                check=deepcopy(previous);_merge_fragment(check,prepared,phase)
                computed=_compile_prefix(self.catalog,datasets,scope['population'],check,self.period,owner=phase)
                coverage(all_rules,{phase:conditional},phases=[phase],required_ids=condition_proof,
                    formula_bindings=conditional['formula_bindings'],metrics=check['metrics'],
                    parameters=computed.inputs.parameters,keys=scope['population']['keys'])
                task='adaptive/project_policy/source_conditional_formulas'
                proof={'fragment':conditional,'actual_source_proof':condition_proof}
                receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'rules':{r:all_rules[r] for r in condition_proof},'available':previous['metrics']}),
                    'output':fingerprint(proof),'reviewer':'程序','review':'原文完整条件、两条实际算式、真实物理字段及主对象唯一/合计粒度已确定，全对象执行通过；无未授权缺值默认值',
                    'confidence':'deterministic_source_conditional_formula'}
                self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            sums,sum_proof=source_primary_aggregate_contract(self.catalog,scope,phase_rules,previous['metrics'])
            if sum_proof:
                _merge_map(prepared['metrics'],sums,'实际原始汇总证据',phase)
                table_covered.update(sum_proof)
                task='adaptive/project_policy/source_primary_sums'
                proof={'metrics':sums,'actual_source_proof':sum_proof}
                receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'rules':{r:phase_rules[r] for r in sum_proof},'available':previous['metrics']}),
                    'output':fingerprint(proof),'reviewer':'程序','review':'原文明示主对象汇总，实际物理金额和月份/客户/产品粒度已绑定；直接引用已验证的原始合计，不生成第二个聚合或无来源正负检查',
                    'confidence':'deterministic_primary_sum'}
                self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            recoded,recoded_covered=literal_category_rules(self.catalog,scope,all_rules,previous['metrics'])
            if recoded:
                prepared['metrics'].update(recoded);table_covered.update(recoded_covered)
                task='adaptive/project_policy/source_categories'
                proof={'metrics':recoded,'rule_sources':{r:all_rules[r]['quote'] for r in recoded_covered}}
                receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'rules':proof['rule_sources']}),'output':fingerprint(proof),'reviewer':'程序','review':'原文逐字条件、实际物理字段、未命中原值和真实项目粒度已确定','confidence':'deterministic_literal_category'}
                self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            elapsed,elapsed_covered=literal_elapsed_categories(self.catalog,scope,datasets,all_rules,previous['metrics'])
            if elapsed:
                prepared['metrics'].update(elapsed);table_covered.update(elapsed_covered)
                task='adaptive/project_policy/source_elapsed_categories'
                proof={'metrics':elapsed,'rule_sources':{r:all_rules[r]['quote'] for r in elapsed_covered}}
                receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'datasets':datasets,'rules':proof['rule_sources']}),
                    'output':fingerprint(proof),'reviewer':'程序','review':'真实完整唯一关联、原文明示日期方向、阈值端点和否则分支已确定；不增加无来源非负限制',
                    'confidence':'deterministic_source_elapsed_category'}
                self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            # The first calculation prompt sees the actual small categorical
            # domains. Later groups reuse domains measured during validation.
            probe=deepcopy(previous);_merge_fragment(probe,prepared,phase)
            self._actual_categories,self._category_groups=category_evidence(_compile_prefix(self.catalog,datasets,scope['population'],probe,self.period,owner=phase))
        history_binding=self.state.get('specs',{}).get('reference_mapping',{}).get('history_contract')
        history_owner=(history_binding or {}).get('axes',{}).get('answer_binding',{}).get('owner','coefficient_policy')
        if phase in ('coefficient_policy',history_owner):
            scope_probe=_compile_prefix(self.catalog,scope['datasets'],scope['population'],_empty_fragment(),self.period,calculate=False,allow_unbound=True)
            history,history_covered=source_period_averages(self.catalog,scope,all_rules,self.period,scope_probe,history_period=self.state.get('partition_parent_period'),history_binding=history_binding)
            if phase!=history_owner and any(previous['metrics'].get(k)!=v for k,v in history.items()):
                raise ProgramError('前一步未按已核对的答复计算实际出货月均金额，请回到该指标核对。',owner=history_owner,kind='coverage')
            if history and phase==history_owner:
                _merge_map(prepared['metrics'],history,'实际出货月均金额',phase);table_covered.update(history_covered)
                task=f'adaptive/{phase}/source_period_average'
                proof={'metrics':history,'covered_pure_definitions':sorted(history_covered)}
                receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'rules':{r:all_rules[r] for m in history.values() for r in m['rules']}}),'output':fingerprint(proof),'reviewer':'程序','review':'原文明确本年累计至对象月、按实际活动月份数平均；实际主集合全期物理月份覆盖、群组及金额字段已核验','confidence':'deterministic_source_period_average'}
                self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
        if phase=='coefficient_policy':
            grouped,grouped_covered,bindings=source_group_budget_coefficients(self.catalog,scope,datasets,units,all_rules,previous['metrics'],prepared['schedules'],self.period,scope_probe,wide=True)
            if grouped:
                _merge_map(prepared['metrics'],grouped,'实际分组预算指标',phase);table_covered.update(grouped_covered)
                task='adaptive/coefficient_policy/source_group_budget'
                proof={'metrics':grouped,'bindings':bindings,'covered_rules':sorted(grouped_covered)}
                receipt={'status':'PASS','inputs':fingerprint({'scope':scope,'datasets':datasets,'rules':{r:all_rules[r] for r in grouped_covered},'schedules':prepared['schedules']}),'output':fingerprint(proof),'reviewer':'程序','review':'按实际物理字段、已审核唯一预算关联、原文分组/缺值口径和真实系数轴编译','confidence':'deterministic_group_budget'}
                self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'proof':proof})
            adjusted_covered,adjustment_proof=self._prepare_reference_adjustments(scope,datasets,units,all_rules,history,prepared)
            table_covered.update(adjusted_covered)
            source_adjustment_families=reference_ratio_families(self.catalog,{rid:r for rid,r in phase_rules.items() if rid not in table_covered},
                                                               adjustment_proof,prepared['schedules'],datasets=datasets)
        phase_rules={rid:r for rid,r in phase_rules.items() if rid not in table_covered}
        reference_declarations={}
        if phase=='coefficient_policy':
            general={rid:r for rid,r in phase_rules.items() if explicit_reference_coefficient_selection(r['quote'])}
            reference_declarations=general
            if general and (set(phase_rules)-set(general) or prepared['metrics']):
                phase_rules={rid:r for rid,r in phase_rules.items() if rid not in general}
        def finish_reference_basis(fragment):
            if provenance_requirements:
                proof=bind_actual_parameter_provenance(self.catalog,fragment,provenance_requirements)
                combined=deepcopy(previous);_merge_fragment(combined,fragment,phase)
                _compile_prefix(self.catalog,datasets,scope['population'],combined,self.period,owner=phase)
                coverage(all_rules,{phase:fragment},phases=[phase],required_ids=provenance_requirements,validate_literals=False)
                self.event(f'adaptive/{phase}/actual_parameter_provenance',True,{'proof':proof,'action':'实际原件参数及阶梯被真实表达式使用，已按本期材料重新读取；不以无关检查代替参数来源'})
            if phase=='coefficient_policy':
                combined=deepcopy(previous);_merge_fragment(combined,fragment,phase)
                requirements=reference_amount_factor_requirements(self.catalog,all_rules,fragment['schedules'],scope,datasets,history)
                completed={}
                for rid,requirement in requirements.items():
                    if not (actual:=reference_amount_factor_outputs(requirement,combined['metrics'])):
                        # Repair at the producer, rather than allowing a downstream
                        # funding task to guess a metric name or invent a multiplier.
                        available=combined['metrics'];relevant={k for k,m in available.items() if rid in m['rules']}|set(requirement['actual_history_metrics'])
                        pending=list(relevant)
                        while pending:
                            for dep in _metric_refs(available[pending.pop()]['expr'])&set(available)-relevant:
                                relevant.add(dep);pending.append(dep)
                        data={'period':self.period,'actual_missing_factor':requirement,
                              'actual_existing_metrics':{k:available[k] for k in sorted(relevant)},'reserved_metric_ids':sorted(available),
                              'data_contracts':_schema_summary({k:datasets[k] for k in requirement['reference_sources']},physical=True),
                              'project_keys':scope['population']['keys'],**_source_context(self.catalog,units,{rid:all_rules[rid]})}
                        task='adaptive/coefficient_policy/reference_factor_closure/'+fingerprint(data)[:14]
                        def valid_factor(v):
                            contract(v,required=('metrics',),label='缺失参考系数局部修复',owner=phase)
                            candidate=_empty_fragment();candidate['metrics']=deepcopy(v['metrics']);_validate_fragment(candidate,phase,period=self.period)
                            graph=deepcopy(combined);_merge_fragment(graph,candidate,phase)
                            _compile_prefix(self.catalog,datasets,scope['population'],graph,self.period,owner=phase)
                            for m in candidate['metrics'].values():validate_numeric_literals(m['expr'],m['rules'],all_rules,owner=phase)
                            if not reference_amount_factor_outputs(requirement,graph['metrics']):
                                raise ProgramError('这次仍未生成正确的参考系数：必须连接真实分组金额、明确的月平均分母、实际费率表、以及原文缺值分支。只输出比例、另一张表的系数或常量不足以修复。',owner=phase,kind='coverage',rules=[rid],details={'failure_code':'reference_factor_missing','actual_requirement':requirement})
                            v['metrics']=candidate['metrics']
                        reply=self.ask(task,phase,data,
                            '只修复这一个已定位的系数生产缺口，不能改动已核验指标、制度表、其他规则或期望总金额。按原文真实客户/对象分组取金额，除以已核验月平均金额，再按actual_schedule查整档费率。没有匹配金额时按原文回退，不能把真实0元当成缺失。'
                            '优先复用actual_existing_metrics实际ID；需要的新金额/比例辅助指标也可在本次声明。表达式使用现有DSL，例如{"ref":"实际ID"}、{"op":"div","args":[金额表达式,平均值表达式]}、{"op":"is_missing","args":[金额表达式]}、{"op":"if","args":[条件,缺值回退,实际费率]}、{"tier":{"schedule":"actual_schedule对应ID","value":比例表达式,"output":"rate"}}。真实缺失查询返回null；新指标不得重复reserved_metric_ids。'
                            '仅输出{"metrics":{"新指标ID":{"label":"人能看懂的名称","type":"number","expr":实际表达式,"rules":[真实条款ID],"owner":"coefficient_policy"}}}。没有新的业务口径需要决策时不要提问；若实际原件确实冲突，逐项指出来源与金额影响。',valid_factor)
                        candidate=_empty_fragment();candidate['metrics']=reply['metrics'];_validate_fragment(candidate,phase,period=self.period)
                        _merge_fragment(fragment,candidate,phase);_merge_fragment(combined,candidate,phase)
                        actual=reference_amount_factor_outputs(requirement,combined['metrics'])
                    completed[rid]=actual
                if completed:self.event('adaptive/coefficient_policy/reference_factor_closure',True,{'actual_producers':completed,'action':'实际参考金额、比例及下游需要的系数均有可执行生产者；资金节点仍须验证其进入实际公式，不以比例或规则编号代替系数。'})
            if not reference_declarations:return fragment
            combined=deepcopy(previous);_merge_fragment(combined,fragment,phase)
            checks,proof=source_reference_selection_checks(scope,datasets,reference_declarations,combined['metrics'])
            if not checks:
                raise ProgramError('原文要求按实际对象取参考系数，但当前系数合同没有连接任何可验证的实际参考查询；需要绑定真实参考来源',
                    owner=phase,kind='coverage',rules=list(reference_declarations))
            fragment['checks'].extend(checks);combined['checks'].extend(deepcopy(checks))
            _compile_prefix(self.catalog,datasets,scope['population'],combined,self.period,owner=phase)
            coverage(all_rules,{phase:fragment},phases=[phase],required_ids=reference_declarations,validate_literals=False)
            task='adaptive/coefficient_policy/source_reference_selection'
            receipt={'status':'PASS','inputs':fingerprint({'source':reference_declarations,'actual_factors':proof['actual_factors']}),
                'output':fingerprint(proof),'reviewer':'程序','review':'逐实际对象核对已编译的真实参考系数、查询来源和明确缺值口径；不另造金额或系数',
                'confidence':'deterministic_reference_selection_coverage'}
            self.state.setdefault('specs',{})[task]=deepcopy(proof);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
            self.event(task,True,{'receipt':receipt,'proof':proof})
            return fragment
        if phase=='hold_policy':
            # These source obligations refer to the global funding relation;
            # compiling a separate per-object "sum of everybody" metric is
            # neither necessary nor the same business grain.
            summary_rules={rid:r for rid,r in phase_rules.items() if not r.get('formula') and (re.fullmatch(r'汇总(?:各项目)?(?:提成|奖金)(?:总)?金额[。.]?',normalized(r['quote'])) or (r.get('kind')=='validation' and re.search(r'汇总.{0,20}[:：].+(?:暂扣|分配).+?=.+合计',normalized(r['quote']))))}
            if summary_rules:
                phase_rules={rid:r for rid,r in phase_rules.items() if rid not in summary_rules}
                self.event('adaptive/hold_policy/summary_contract',True,{'rules':list(summary_rules),'reason':'由最终资金映射、逐对象与整体资金守恒执行；必须在最终资金合同覆盖，不重复创造项目层汇总指标'})
        if not phase_rules:return finish_reference_basis(prepared)
        # An original sentence can govern more than one node (e.g. separate
        # tier and coefficient table families). Keep one canonical obligation
        # but retain its full meaning as read-only downstream context.
        shared={rid:r for rid,r in all_rules.items() if phase=='coefficient_policy' and r['phase']=='project_policy' and re.search(r'阶梯提成率|阶梯费率',r['quote']) and re.search(r'系数|系數|其他指标',r['quote'])}
        if phase=='hold_policy':shared.update({rid:r for rid,r in all_rules.items() if r['phase']=='project_policy' and re.search(r'负数|负基数|负的提成',r['quote']) and re.search(r'照算|按阶梯|不记为\s*0|负的提成',r['quote'])})
        merged=prepared;reserved_families=[];plan_queue=None
        def confirm_existing_sources(group,available):
            # Only a currently compiled metric owned by this phase can gain
            # additional source annotations here. A previous phase remains
            # immutable and any new calculation must retain its actual owner.
            proof=existing_metric_source_contract(group,available,all_rules)
            if proof is None or not set(proof['targets'])<=set(merged['metrics']):return {},{}
            task=f'adaptive/{phase}/source_confirmation/'+fingerprint({'rules':sorted(group['rules']),'targets':proof['targets']})[:14]
            data={'period':self.period,'existing_calculation':proof,'remaining_rule_ids':sorted(group['rules']),
                  **_source_context(self.catalog,units,{rid:all_rules[rid] for rid in sorted(group['rules'])})}
            def valid(v):validate_existing_metric_source_bindings(v,group,proof,all_rules,owner=phase)
            reply=self.ask(task,phase,data,
                '只核对本批这些重复描述是否已经由existing_calculation中的真实执行公式和上游规则完整实现。此节点绝不重写指标、参数、阶梯、金额、或产生新公式。逐条原文需要完整检查主体、取数范围、计算顺序、舍入和例外。'
                '若全部一致，在bindings中登记实际target、原文和已通过指标名称共有的连续subject_quote、真实prior_rules（必须包含root_source_rules中的实际结果依据）及具体reason。若一个原文描述多个独立实际结果，用components列出每一项及其独立来源证明；缺一项都不能通过。若新原文还有未实现的条件或计算，在remaining中说明缺哪一项。'
                '输出{"bindings":{"实际条款ID":{"components":[{"target":"已核验指标ID","subject_quote":"双方实际共同对象名称或原文符号","prior_rules":[真实已执行条款ID],"reason":"真实公式及依赖如何逐项满足"}]}},"remaining":{"仍需编制的实际条款ID":"具体未实现内容"}}。两部分互斥且覆盖全部remaining_rule_ids。',valid)
            for rid,binding in reply['bindings'].items():
                for component in source_binding_components(binding):
                    rule_ids=merged['metrics'][component['target']]['rules']
                    if rid not in rule_ids:rule_ids.append(rid)
            if reply['bindings']:self.event(task+'/applied',True,{'actual_bindings':reply['bindings'],'remaining':reply['remaining'],
                'action':'同一实际计算由更多真实原文共同佐证；独立复核后只增加来源证据，已通过公式、参数、金额和审批均不改动'})
            return reply['bindings'],reply['remaining']
        from bonus_agent.adaptive_recovery import ExactValidationMemo
        local_validation=ExactValidationMemo()
        def validate_group(v,available,group,*,all_group_rules=False,open_metrics=False):
            _validate_fragment(v,phase,period=self.period)
            from bonus_agent.adaptive_primary import validate_direct_stage_metrics
            validate_direct_stage_metrics(self.state.get('adaptive_primary_grain'),v['metrics'],phase)
            if provenance_requirements:
                # Historical/model candidates may try to satisfy a policy
                # source requirement with an unrelated check. Preserve all
                # actual check rules; the compiler separately verifies the
                # source requirement on the real used parameter components.
                retained_checks=[];removed=[]
                for check in v['checks']:
                    previous_rules=list(check['rules']);check['rules']=[rid for rid in previous_rules if rid not in provenance_requirements]
                    if previous_rules!=check['rules']:
                        removed.append({'check':check['id'],'source_requirement_ids':sorted(set(previous_rules)-set(check['rules']))})
                        if not check['rules']:continue
                    retained_checks.append(check)
                v['checks']=retained_checks
                if removed:self.event(f'adaptive/{phase}/parameter_provenance_normalization',True,{'checks':removed,'action':'真实参数来源另由编译器按实际参数组件核验；不把无关检查当成原文覆盖'})
            if inlined:=inline_actual_row_metrics(v,datasets,scope['population']['dataset'],set(group['metrics']),all_rules):
                self.event(f'adaptive/{phase}/record_local_expression_binding',True,{'actual_expressions':inlined,'action':'真实行内辅助计算仅在绑定的明细query中执行，保留实际公式和参数，不生成主对象唯一伪值'})
            if preserved:=bind_actual_record_field_consumers(v,group,owner=phase):
                self.event(f'adaptive/{phase}/actual_record_field_preservation',True,{'proof':preserved,'action':'原文明示独立字段必须由真实逐行查询使用，实际汇总负责规则覆盖；不生成每人唯一等级，不按另一字段反推'})
            if definitions:=bind_existing_count_definitions(v,available,group['rules'],all_rules):
                self.event(f'adaptive/{phase}/existing_count_definition',True,{'proof':definitions,'action':'原文明确既有计数变量的含义，实际下游表达式已引用该核验计数；不重复生成指标'})
            # A bounded remainder can declare its actual new metric IDs in
            # the executable candidate. A second model planning request is
            # not needed merely to name the same outputs.
            required=set(v['metrics']) if open_metrics else set(group['metrics'])
            if not required<=set(v['metrics']):raise ProgramError(f'指标组缺少规划指标：{sorted(required-set(v["metrics"]))}',owner=phase)
            if parameter_repairs:=bind_formula_atoms(v,available['metrics'],scope,all_rules,phase,self.period,catalog=self.catalog):
                self.event(f'adaptive/{phase}/parameter_source_normalization',True,{'repairs':parameter_repairs,'action':'原值不变，按实际文件、原文条款及精确数值重新绑定参数来源；仍核对原文完整公式与实际表达式'})
            if not any(all_rules[rid].get('formula') for rid in group['rules']) and v['formula_bindings']:
                raise ProgramError('本组没有独立字面算式，不能重复编制其他责任组的formula_bindings；原文计算说明仍须在本组实际指标图中完整实现',owner=phase,kind='coverage',rules=list(v['formula_bindings']))
            if scoped_parameters:=namespace_local_parameter_collisions(v,available):
                self.event(f'adaptive/{phase}/local_parameter_namespace',True,{'changes':scoped_parameters,'action':'局部参数重名仅属技术标识冲突；保留各自原件参数，给当前声明唯一ID，不按金额相等合并业务口径'})
            if membership:=inherit_explicit_same_record_membership(v,available,all_rules,datasets):
                self.event(f'adaptive/{phase}/same_record_membership',True,{'proof':membership,'action':'实际原文明示相同记录集合，复用已核验实际计数查询的完整筛选；不根据金额或期望结果反推条件'})
            if plan_queue is not None and (dependencies:=plan_queue.missing_dependencies(v,available)):
                raise ProgramError('候选引用了当前尚未编译、但实际计划已有责任组的前置指标；先执行对应依赖组，再复核本组',owner=phase,kind='contract',
                    details={'uncompiled_plan_dependencies':dependencies,'group_id':group['id'],'action':'程序按实际DSL前置引用自动重排，不需要补材料或重新猜测参数'})
            if plan_queue is not None and (row_proof:=plan_queue.record_scope_conflict(group,v,datasets,scope['population']['dataset'])):
                raise ProgramError('实际表达式引用子记录字段，却被规划为主对象唯一标量；必须在真实子记录行内计算后再汇总',owner=phase,kind='contract',dataset=row_proof['dataset'],
                    details={'record_scope_replan':row_proof,'action':'合并实际记录公式及其汇总责任组，不猜选一条记录或强行求平均'})
            from bonus_agent.adaptive_symbols import normalize_key_references
            if rebound:=normalize_key_references(v,getattr(self,'_symbol_contract',None),available['metrics'],owner=phase,rules=group['rules']):
                self.event(f'adaptive/{phase}/typed_scalar_binding',True,{'bindings':rebound,'action':'仅把已经通过真实主集合唯一性证明且实际可用的源属性改为ref；主对象键、原始行和金额口径不变'})
            target=materialize_literal_group(v,group,all_rules,units)
            discarded,unused=normalize_unbacked_sign_checks(v,all_rules,available_metrics=available['metrics'])
            required-=unused
            if discarded:self.event(f'adaptive/{phase}/source_check_normalization',True,{'group':group['id'],'removed_unbacked_checks':discarded,
                'action':'保留实际计算与规则覆盖，清除模型自行添加、原文未要求的正负值检查'})
            validate_elapsed_month_direction(self.catalog,scope,datasets,v['metrics'],available['metrics'],all_rules,owner=phase)
            def tiers(expr):
                if isinstance(expr,dict):
                    if set(expr)=={'tier'}:yield expr['tier']
                    for inner in expr.values():yield from tiers(inner)
                elif isinstance(expr,list):
                    for inner in expr:yield from tiers(inner)
            for mid,m in v['metrics'].items():
                for family in reserved_families:
                    outside=set(family['rules'])-set(group['rules'])
                    if not outside&set(m['rules']):continue
                    if any(({t['schedule']} if 'schedule' in t and isinstance(t['schedule'],str) else
                             {x.get('schedule') for x in t.get('cases',[]) if isinstance(x,dict)})&set(family['schedule_ids'])
                           for t in tiers(m['expr']) if isinstance(t,dict)):
                        raise ProgramError('本组提前重复计算了已保留给独立制度绑定组的金额或系数；请只生成本组真实前置指标',
                            owner=phase,kind='coverage',metric=mid,rules=sorted(outside&set(m['rules'])),
                            details={'reserved_actual_subject':family['subject'],'reserved_rules':family['rules'],'current_group_rules':group['rules']})
            if target is not None:required={target}
            # An actual executable check is a real consumer too, not an
            # unused calculation simply because it does not change money.
            checked_refs=set().union(*(_metric_refs(c['expr']) for c in v['checks']))&set(v['metrics'])
            used=set(required)|checked_refs;todo=list(used)
            while todo:
                mid=todo.pop()
                for dep in _metric_refs(v['metrics'][mid]['expr']) & set(v['metrics']):
                    if dep not in used:used.add(dep);todo.append(dep)
            extras=set(v['metrics'])-required
            if extras-used:raise ProgramError(f'新增辅助指标没有进入实际规划计算：{sorted(extras-used)}',owner=phase,kind='coverage')
            if any(not set(v['metrics'][k]['rules'])&set(group['rules']) for k in extras):raise ProgramError('新增辅助指标缺本组真实原文来源',owner=phase,kind='coverage')
            combined=deepcopy(available);_merge_fragment(combined,v,phase)
            for m in v['metrics'].values():validate_numeric_literals(m['expr'],m['rules'],all_rules,owner=phase)
            if self.state.get('partition_parent_period'):
                from bonus_agent.commission_segments import validate_segment_metrics
                validate_segment_metrics(scope,self.period,v['metrics'],owner=phase)
            # A correct earlier amount does not validate a different new
            # amount in the current group. Start at the actual candidate.
            verify_progressive_amounts(combined['metrics'],combined['schedules'],all_rules,required_ids=group['rules'],financial_ids=set(v['metrics']),owner=phase,catalog=self.catalog)
            # The same normalized full numeric prefix can be checked before
            # and after independent review. Avoid executing that identical
            # prefix twice inside this phase, but still run ALL current
            # structural, source and coverage validation on every call.
            context={'period':self.period,'phase':phase,'datasets':datasets,'population':scope['population']}
            verified=local_validation.restore(context,combined)
            if verified is None:
                probe_program=_compile_prefix(self.catalog,datasets,scope['population'],combined,self.period,owner=phase)
                parameters=probe_program.inputs.parameters
                categories,category_groups=category_evidence(probe_program)
            else:
                parameters,categories,category_groups=verified
                observed=self.state.setdefault('adaptive_local_validation_reuse',{});observed[phase]=observed.get(phase,0)+1
            formula_ids=set(group['rules']) if all_group_rules else {r for r in group['rules'] if all_rules[r].get('formula')}
            if formula_ids:
                coverage(all_rules,{phase:v},phases=[phase],required_ids=formula_ids,formula_bindings=combined['formula_bindings'],metrics=combined['metrics'],parameters=parameters,keys=scope['population']['keys'],paired_category_evidence=paired_sources)
            self._actual_categories,self._category_groups=categories,category_groups
            if verified is None:
                local_validation.remember(context,combined,(parameters,categories,category_groups))
        # Re-evaluate completed groups against the current dependency prefix
        # before asking for a new outline. An upgrade or an unrelated failed
        # group must not discard actual reviewed upstream calculations.
        waiting=retained_metric_groups(self.state,phase,phase_rules,all_rules);covered=set();reused_tasks=set()
        while waiting:
            progressed=False;deferred=[]
            for task,group,candidate,proof in waiting:
                if set(group['rules'])<=covered:continue
                available=deepcopy(previous);_merge_fragment(available,merged,phase)
                refs=_metric_refs(candidate)-set(candidate['metrics'])
                if refs-set(available['metrics']):deferred.append((task,group,candidate,proof));continue
                try:validate_group(candidate,available,group,all_group_rules=True)
                except (ProgramError,TypeError,ValueError,KeyError,IndexError) as exc:
                    self.state.setdefault('retained_group_rejections',{})[task]=str(exc)
                    continue
                _merge_fragment(merged,candidate,phase);covered.update(group['rules']);reused_tasks.add(task);progressed=True
                receipt={**proof,'output':fingerprint(candidate),'recovered':True,'confidence':'real_reviewed_metric_group_revalidated','previous_receipt':fingerprint(proof),'current_dependencies':fingerprint({'scope':scope,'datasets':datasets,'available':available})}
                self.state.setdefault('specs',{})[task]=deepcopy(candidate);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]=phase
                self.event(task,True,{'receipt':receipt,'recovered':'同一材料与财务版本：原真实模型指标组已按当前依赖、规则和求值全部重验；不再重新命名或生成',**({'reassigned_components':group['reassigned_components'],'action':'仅保留当前责任的真实指标；已移到其他实际计算节点的独立旧组件不再作为当前金额或记忆使用'} if group.get('reassigned_components') else {})})
            if not progressed:break
            waiting=deferred
        # Retain actual accepted source-link contracts across technical
        # upgrades, but validate the original current DAG and source again.
        # Never recover an amount, approval or cross-case historical hint.
        from bonus_agent.commission_chain import source_binding_epoch
        source_receipts={}
        if self.state.get('prior_binding_epoch')==source_binding_epoch(self.state):source_receipts.update(self.state.get('prior_accepted_specs',{}))
        source_receipts.update({task:{'spec':value,'receipt':self.state.get('receipts',{}).get(task,{})} for task,value in self.state.get('specs',{}).items() if '/source_confirmation/' in task})
        for task,record in source_receipts.items():
            if not isinstance(record,dict):continue
            reply=record.get('spec');receipt=record.get('receipt',{})
            if not task.startswith(f'adaptive/{phase}/source_confirmation/') or not isinstance(reply,dict) or not reply.get('bindings') or reply.get('remaining') or receipt.get('status')!='PASS' or receipt.get('output')!=fingerprint(reply):continue
            rids=sorted(reply['bindings']);targets=sorted({c['target'] for b in reply['bindings'].values() for c in source_binding_components(b)})
            if not set(rids)<=set(phase_rules)-covered:continue
            available=deepcopy(previous);_merge_fragment(available,merged,phase)
            bindings,_=confirm_existing_sources({'rules':rids,'metrics':{},'existing_metric_refs':targets},available)
            covered.update(bindings)
        available=deepcopy(previous);_merge_fragment(available,merged,phase)
        for group in actual_summary_source_groups({rid:r for rid,r in phase_rules.items() if rid not in covered},available,all_rules):
            bindings,_=confirm_existing_sources(group,available);covered.update(bindings)
            if bindings:available=deepcopy(previous);_merge_fragment(available,merged,phase)
        for rid,proof in existing_full_precision_tier_evidence({rid:r for rid,r in phase_rules.items() if rid not in covered},available,all_rules).items():
            mid=proof['metric']
            if mid not in merged['metrics']:continue
            merged['metrics'][mid]['rules']=list(dict.fromkeys([*merged['metrics'][mid]['rules'],rid]));covered.add(rid)
            self.event(f'adaptive/{phase}/existing_full_precision_tier',True,{'rule':rid,'actual_proof':proof,
                'action':'已独立审核的实际制度档位及完整精度取值链满足重复原文要求，不再生成无来源数值或重复阶梯'})
        phase_rules={rid:r for rid,r in phase_rules.items() if rid not in covered}
        if not phase_rules:return finish_reference_basis(merged)
        # A newly repaired compiler should first try a real same-case model
        # draft of the actual still-unfinished rule group. It is not scenario
        # memory: no downstream amounts, approvals, or other case data are
        # imported. Every locally executable draft receives NEW Pro review.
        for group,raw,proof in recoverable_metric_drafts(self.state,phase,phase_rules):
            if not set(group['rules'])<=set(phase_rules):continue
            available=deepcopy(previous);_merge_fragment(available,merged,phase);candidate=deepcopy(raw)
            if candidate.get('type')=='json_object':candidate.pop('type')
            candidate.pop('questions',None)
            open_outputs=not group['metrics']
            try:validate_group(candidate,available,group,all_group_rules=True,open_metrics=open_outputs)
            except (ProgramError,TypeError,ValueError,KeyError,IndexError):continue
            task=f'adaptive/{phase}/group/revalidated_'+fingerprint({'rules':group['rules'],'actual_draft':proof['digest']})[:14]
            data={'period':self.period,'group':group,'data_contracts':_schema_summary(datasets),'project_keys':scope['population']['keys'],
                  'available_metrics':_metric_summary(available['metrics']),'available_parameters':list(available['parameters']),'available_schedules':list(available['schedules']),
                  'actual_archived_draft':proof,'dependency_digest':fingerprint({'scope':scope,'available':available}),
                  **_source_context(self.catalog,units,{rid:phase_rules[rid] for rid in group['rules']})}
            paired_review=enrich_paired_context(data,group,available)
            def validate_recovered(v):validate_group(v,available,group,all_group_rules=True,open_metrics=open_outputs)
            reply=self.ask(task,phase,data,'本组是真实同案卷模型草稿，经当前程序完整执行与原文覆盖校验后重新提交独立审核。只核对当前实际表达式和来源，不沿用旧拒绝或金额。'
                '如需修订仍只修改本组，保留实际来源参数、完整记录成员筛选、行内公式、完整精度及原文条件。输出与候选同一metrics/parameters/schedules/checks/formula_bindings合同。'+(PAIRED_SOURCE_GUIDANCE if paired_review else '')+EXPRESSION_HELP,
                validate_recovered,case_archive_draft=proof)
            _merge_fragment(merged,reply,phase);covered.update(group['rules']);reused_tasks.add(task)
            phase_rules={rid:r for rid,r in phase_rules.items() if rid not in set(group['rules'])}
            if not phase_rules:return finish_reference_basis(merged)
            break
        # The outline carries only compact semantic obligations and existing
        # dependency names. Actual formulas and raw parameter cells are fetched
        # separately for each bounded group.
        progressive_families=progressive_binding_families(phase_rules,units,{**previous['schedules'],**merged['schedules']})
        progressive_families.extend(f for f in source_adjustment_families if set(f['rules'])<=set(phase_rules))
        reserved_families=progressive_families
        locked_rules=set(table_covered)|covered
        outline_data={'period':self.period,'phase':phase,'obligations':_compact(phase_rules),'available_metrics':_metric_summary({**previous['metrics'],**merged['metrics']}),
                      'available_schedule_sources':self._schedule_sources({**previous['schedules'],**merged['schedules']}),
                      'data_contracts':_schema_summary(datasets),'project_keys':scope['population']['keys'],
                      'actual_categories':getattr(self,'_actual_categories',{}),'shared_applicability_rules':{r:v['quote'] for r,v in shared.items()},
                      'remaining_rule_ids':list(phase_rules),'already_compiled_rule_ids':sorted(locked_rules),
                      'deferred_reference_checks':list(reference_declarations)}
        from bonus_agent.adaptive_symbols import compact_symbol_contract
        typed_symbols=compact_symbol_contract(self._symbol_contract) if getattr(self,'_symbol_contract',None) else {}
        if typed_symbols:outline_data['actual_symbol_scope']=typed_symbols
        if progressive_families:outline_data['source_progressive_families']=progressive_families
        outline_normalizations=[]
        def valid_outline(v):
            outline_normalizations.extend(validate_metric_outline(v,phase_rules,all_rules,owner=phase,locked_rules=locked_rules,
                existing_metrics=set(previous['metrics'])|set(merged['metrics']),reused_tasks=reused_tasks,existing_schedules=outline_data['available_schedule_sources']))
        # Only plan a large unresolved stage. A small residual after real
        # source compilation or accepted groups is already a bounded task.
        # The rule set, not a case name or metric name, determines its ID.
        family_rules=set().union(*(set(f['rules']) for f in progressive_families))
        all_native=bool(progressive_families and family_rules==set(phase_rules) and sum(len(f['rules']) for f in progressive_families)==len(family_rules))
        bounded=len(phase_rules)<=8 and len(str(_source_context(self.catalog,units,phase_rules)))<=16000
        def exact_remaining_outline(reason):
            gid='remaining_'+fingerprint(sorted(phase_rules))[:12]
            result={'groups':[{'id':gid,'purpose':'直接编译已核验依赖后的剩余实际规则','rules':list(phase_rules),'metrics':{}}]}
            valid_outline(result)
            self.event(f'adaptive/{phase}/remaining_contract',True,{'rules':list(phase_rules),'locked_metrics':list(outline_data['available_metrics']),'reason':reason})
            return result
        if all_native or (not progressive_families and (covered or table_covered) and bounded):
            outline=exact_remaining_outline('全部剩余义务已有真实制度绑定家族，直接编排原文义务；仍须独立核对实际绑定及逐对象执行' if all_native else
                '剩余原文规模有限，直接编译可执行合同并独立审核，不再次规划已通过指标')
        else:
            try:
                outline=self.ask(f'adaptive/{phase}/outline',phase,outline_data,
                    '只规划remaining_rule_ids列出的本次未完成义务和依赖顺序，不编制公式或复制参数。按先基础后依赖排组，每组只关注相关规则；将同一指标/费率表的规则放同组。'
                    'already_compiled_rule_ids及available_metrics是已经完成的只读依赖，deferred_reference_checks是程序负责的后验校验。不得为这些条款或依赖另建计算指标；若本次剩余原文只是再次描述已有公式的完整步骤，用单独组的existing_metric_refs列出实际已核验目标ID，metrics留空，由程序安排原文关联独立复核，不重算已有指标。若确有新计算则另编组。'
                    '新指标来自本次材料，不固定数量或名称。项目规则组负责基数及基本金额；系数组仅按材料需要编制调节指标；暂扣/总额组实现资金公式及舍入。available_schedule_sources中的每张真实阶梯表已独立编译，勿重复规划表格规则。实际阶梯表ID是参数引用，不是指标；把需要使用的真实表ID列到existing_schedule_refs，不能把表的原文规则ID放入existing_metric_refs或depends_on。'
                    'actual_categories来自实际已筛选对象的取值及数量；按区域/类别适用阶梯时需使用原文归类后的类别指标，且需要显式分类阶梯选择，不能以制度标题代替源表值。shared_applicability_rules仅保留确实跨节点的适用范围，不另外规划其上游金额。一个金额算式及其档位选择规则归于同一个实际计算组，不重复规划其原文条款。'
                    '若提供source_progressive_families，同一实际金额的原文义务由程序合并为独立制度绑定组；先规划其真实基数和其他依赖，不要把金额限定成文字类别指标。'
                    '规划前置依赖时，计奖资格或其他筛选依据必须先于引用它的明细数量、积分、扣减和金额；真实参数组先于使用该参数的组。明细每条不同的系数或积分不是主对象标量指标，应将逐条计算的规则和取值表与实际聚合放入同一组，或先编制参数组，再在聚合value内完成行内公式。不得规划原始资料中不存在的“已计算明细列”。依赖使用真实分组ID，不能循环。'
                    '输出{"groups":[{"id":"唯一英文ID","purpose":"用途","rules":[remaining_rule_ids中的实际条款ID],"depends_on":[必须先执行的本次组ID，没有则[]],"metrics":{"本组新增主对象指标ID":"指标名称/定义"},"existing_metric_refs":[仅复核已完成指标的实际ID，可空],"existing_schedule_refs":[已编译真实参数表ID，可空]}]}；剩余条款全部覆盖。费率/政策组可以没有新增指标；必须在后续实际表达式中使用。',valid_outline,structure_only=True)
            except ProgramError as exc:
                if exc.details.get('blocked_without_request'):raise
                # An outline is advisory. A bounded actual rule set should
                # not be stopped merely because that intermediate plan could
                # not be named. Preserve every remaining obligation and make
                # the actual executable candidate undergo the usual checks.
                if not bounded or exc.owner!=phase or exc.kind not in ('contract','coverage') or not exc.details.get('local_attempts_exhausted'):raise
                self.event(f'adaptive/{phase}/outline/local_replan',True,{'diagnostic':exc.diagnostic(),'rules':list(phase_rules),
                    'reason':'有限分组尝试未通过，改为程序编排精确剩余原文，不删除任何计算、证据或复核要求'})
                outline=exact_remaining_outline('分组技术故障后的有界剩余合同；实际执行仍须原文核验与独立复核')
        if outline_normalizations:self.event(f'adaptive/{phase}/outline/dependency_normalization',True,{'changes':outline_normalizations,
            'reason':'只消除已证明的重复规划，审计保留原始候选，所有实际待编译规则完整覆盖'})
        outline,native_groups,regrouped=regroup_progressive_outline(outline,progressive_families)
        if regrouped:self.event(f'adaptive/{phase}/outline/replan',True,{'changes':regrouped,
            'reason':'按原文同一实际金额及真实制度表重组，解除只允许文字类别等不完整规划输出；保留其他义务及已经核验的上游指标'})
        plan_queue=MetricDependencyQueue(outline['groups'],phase);deferred_bindings=set()
        def routing_counterexample(exc,failed_group):
            # When exact source obligations still cannot be compiled after
            # a local route change, retrying a different formula is not the
            # only available recovery. Reconsider just those actual rule
            # owners with independent review. Never treat real materials
            # or user confirmations as technical ownership failures.
            if exc.details.get('failure_code')=='typed_symbol_scope':return exc
            if exc.owner==phase and exc.kind in ('contract','coverage','binding') and exc.details.get('local_attempts_exhausted'):
                exc.details={**exc.details,'ownership_candidates':list(failed_group['rules']),
                    'failed_group':failed_group,'route_reassessment':'实际源条款及当前责任有可能不匹配；须独立核对，原文与计算口径不变'}
            return exc
        def defer_actual_dependency(exc,group):
            if proof:=exc.details.get('record_scope_replan'):
                merged_group=plan_queue.merge_record_scope(group,proof)
                self.event(f'adaptive/{phase}/outline/record_scope_replan',True,{'actual_record_scope':proof,'merged_group':merged_group,
                    'action':'真实逐记录因素与其主对象汇总作为同一可执行合同；不生成伪唯一值，保留全部原文义务'})
                return True
            if not exc.details.get('uncompiled_plan_dependencies'):return False
            dependencies=exc.details['uncompiled_plan_dependencies']
            plan_queue.defer(group,dependencies)
            self.event(f'adaptive/{phase}/outline/actual_dependency_replan',True,{'group':group['id'],'actual_missing_refs':dependencies,
                'action':'按真实候选表达式的前置指标移至其责任组之后；已通过组保留，无需业务确认'})
            return True
        while plan_queue.pending:
            group=plan_queue.next()
            if proof:=plan_queue.planned_record_field_conflict(group,self.catalog,datasets,scope['population']['dataset'],all_rules):
                merged_group=plan_queue.merge_record_scope(group,proof)
                self.event(f'adaptive/{phase}/outline/record_scope_replan',True,{'actual_record_scope':proof,'merged_group':merged_group,
                    'action':'原文和实际列名已证明逐条字段独立保留；按真实下游使用关系自动重组，应计算的合计/计数/平均保留，避免先编制不可能存在的唯一值'})
                continue
            gid=group['id'];clauses={r:phase_rules[r] for r in group['rules']}
            available=deepcopy(previous);_merge_fragment(available,merged,phase)
            if group.get('existing_metric_refs') and not group['metrics']:
                bindings,remaining=confirm_existing_sources(group,available)
                if bindings:
                    group={**group,'rules':[r for r in group['rules'] if r not in bindings]}
                    if not group['rules']:continue
                    clauses={r:phase_rules[r] for r in group['rules']}
                    available=deepcopy(previous);_merge_fragment(available,merged,phase)
                if remaining:group={**group,'actual_missing_calculation':remaining}
            context=_source_context(self.catalog,units,clauses)
            precompiled_tables={s.get('layout',{}).get('table') for s in available['schedules'].values()}
            context['parameter_tables']=[t for t in context['parameter_tables'] if t['id'] not in precompiled_tables]
            data={'period':self.period,'group':group,'data_contracts':_schema_summary(datasets),'project_keys':scope['population']['keys'],
                  'available_metrics':_metric_summary(available['metrics']),'available_parameters':list(available['parameters']),'available_schedules':list(available['schedules']),
                  'available_schedule_sources':self._schedule_sources(available['schedules']),
                  'verified_formula_outputs':{rid:b['target'] for rid,b in available['formula_bindings'].items()},
                  'actual_categories':getattr(self,'_actual_categories',{}),'shared_applicability_rules':{r:v['quote'] for r,v in shared.items()},
                  'dependency_digest':fingerprint({'datasets':datasets,'scope':scope,'available':available}),
                  **context}
            if typed_symbols:data['actual_symbol_scope']=typed_symbols
            paired_review=enrich_paired_context(data,group,available)
            reserved=[{'subject':f['subject'],'rules':f['rules']} for f in reserved_families if not set(f['rules'])<=set(group['rules'])]
            if reserved:data['reserved_native_bindings']=reserved
            formula_domain,formula_review_fields=metric_group_formula_domain(group,all_rules)
            data['actual_formula_binding_domain']=formula_domain
            formula_review_options=({'review_readonly_fields':formula_review_fields,
                'review_instructions':'本组实际原文没有独立字面算式，程序按同一原文解析器将完整执行合同的formula_bindings固定为空；审核每项真实原文说明在指标图中的实际算式、取数集合、粒度、查表、条件及缺值是否正确。任何确有表达式错误指出对应metrics真实路径和原文，不要求为prose额外创建虚构字面公式符号。'} if formula_review_fields else {})
            literal_rid=single_literal_definition(group,all_rules)
            if literal_rid:
                data['literal_definition_contract']={'rule':literal_rid,'formula':all_rules[literal_rid]['formula'],'policy':'程序根据实际符号声明编译完整原文算式；不增加未出现的分支、舍入、正负或校验约束'}
                if condition:=conditional_literal_definition(all_rules[literal_rid]):
                    data['literal_definition_contract']['actual_condition']=condition
                    data['literal_definition_contract']['policy']+='；完整绑定实际条件字段、原文两分支全部符号，不提供原文未规定的默认参数。'
            # Program-generated residual/native groups deliberately have no
            # advisory output names; the executable contract declares them.
            open_metrics=not group['metrics']
            native=native_groups.get(gid)
            native_proof=native_progressive_contract(self.catalog,native,available,all_rules) if native else None
            if native and native_proof is None and gid not in deferred_bindings and plan_queue.pending:
                deferred_bindings.add(gid);plan_queue.pending.append(group)
                self.event(f'adaptive/{phase}/outline/local_replan',True,{'group':gid,'rules':native['rules'],
                    'reason':'实际基数或制度绑定依赖尚未完整编译；先推进剩余独立组，本绑定只延后一次，不猜测基数'})
                continue
            if native and native_proof:
                binding_task=f'adaptive/{phase}/tier_binding/{gid}';group_task=f'adaptive/{phase}/group/{gid}'
                from bonus_agent.adaptive_category_evidence import confirmed_policy_sources,validate_actual_selectors
                domains=getattr(self,'_actual_categories',{});compiled={}
                joint=getattr(self,'_category_groups',None)
                checked_sources=self.state.get('specs',{}).get('reference_mapping',{}).get('source_check_proofs',{})
                answers=confirmed_policy_sources(native_proof,checked_sources,all_rules,units)
                selection_context={}
                if joint:
                    selection_context['actual_combinations']=joint
                if answers:
                    selection_context['confirmed_policy_sources']=answers
                def valid_native_binding(v):
                    candidate=build_native_progressive_fragment(native,v,available,domains,native_proof,owner=phase)
                    validate_actual_selectors(v,joint,phase)
                    validate_group(candidate,available,group,open_metrics=True,all_group_rules=True)
                    compiled[fingerprint(v)]=candidate
                try:
                    mode=native_proof['mode'];case_field='table' if mode=='table_age' else 'schedule'
                    is_factor=native.get('kind')=='reference_factor'
                    binding=self.ask(binding_task,phase,{'period':self.period,'actual_amount':native['subject'],
                        'rules':{rid:{'quote':r['quote'],'meaning':r['meaning'],'source':r.get('source',{})} for rid,r in clauses.items()},
                        'base_metrics':{mid:{**{k:available['metrics'][mid][k] for k in ('label','type','expr','rules')},
                            'rule_sources':{r:all_rules[r]['quote'] for r in available['metrics'][mid]['rules'] if r in all_rules}}
                            for mid in native_proof['base_candidates']},
                        'source_category_evidence':{mid:{'label':m['label'],'actual_rule_sources':{r:all_rules[r]['quote'] for r in m['rules'] if r in all_rules}}
                            for mid,m in available['metrics'].items() if mid in domains and mid.startswith(('source_category:','source_elapsed_category:'))},
                        'actual_categories':domains,'source_binding_proof':native_proof,**selection_context,
                        'shared_applicability_rules':{rid:r['quote'] for rid,r in shared.items()}},
                        ('只绑定此一个参考比率的分类整档系数。程序已证明原始比率、缺值回退和费率轴，不再编制这些算式。' if is_factor else
                         '只绑定此一个累进金额的真实基数和制度适用类别，不生成计算表达式、不复制费率、不改变原文。')+
                        'base_metric选actual base_metrics中的实际数值指标，source_binding_proof.required_base非空则必须使用它。'
                        'selectors为actual_categories中的实际类别ID，原文明确归类时必须直接使用source_category，不改字面值。'
                        +('actual_combinations 按列顺序列出本批实际共现的值和对象数，只核对所选维度，禁止拼凑组合。' if joint else '')
                        +('按 confirmed_policy_sources 的本案答复和实际表号核对条件、例外。未列组合实际出现且无法确定时才询问。' if answers else '')
                        +('程序已证明每张物理制度表的两类月龄费率列，自动展开age_metric；只绑定其余类别到表ID，禁止把age_metric再列为selector。' if mode=='table_age' else
                          '直接绑定真实类别组合到实际schedule ID，真实费率列和分类均须一致。')+
                        '\n输出{"base_metric":"实际基数ID","selectors":["实际类别ID"],"cases":[{"values":["实际类别值"],"'+case_field+'":"实际ID"}]}。逐个实际对象都须唯一命中；保留有原文依据的全部制度分支，不能设默认值。若原文或材料确实无法确定对应关系，用正式questions给出具体原文、实际类别及不同口径影响，请财务确认。',valid_native_binding)
                    candidate=compiled.get(fingerprint(binding))
                    if candidate is None:valid_native_binding(binding);candidate=compiled[fingerprint(binding)]
                    ap=self.state['receipts'][binding_task]
                    proof={'actual_binding':binding,'binding_review':ap,'physical_source_proof':native_proof,'rules':native['rules']}
                    receipt={'status':'PASS','inputs':fingerprint(proof),'output':fingerprint(candidate),'reviewer':'程序',
                        'review':'真实模型分类/来源绑定经独立复核；程序从物理费率列构建实际系数或金额并验证全部对象',
                        'confidence':'deterministic_native_reference_factor_binding' if is_factor else 'deterministic_native_progressive_binding'}
                    self.state.setdefault('specs',{})[group_task]=deepcopy(candidate);self.state.setdefault('receipts',{})[group_task]=receipt
                    self.state.setdefault('task_owners',{})[group_task]=phase
                    self.event(group_task,True,{'receipt':receipt,'proof':proof})
                    _merge_fragment(merged,candidate,phase);continue
                except ProgramError as exc:
                    if exc.details.get('blocked_without_request'):raise
                    if exc.owner!=phase or exc.kind not in ('contract','coverage','binding') or not exc.details.get('local_attempts_exhausted'):raise
                    data['replan_evidence']={'identified':exc.diagnostic(),'previous_route':'native_progressive_binding',
                        'action':'保留实际材料和规则，改用一个完整可执行金额合同；不能替换计算口径或省略规则'}
                    self.event(f'adaptive/{phase}/outline/local_replan',True,data['replan_evidence'])
            def validate(v,available=available,group=group,open_metrics=open_metrics):
                validate_group(v,available,group,open_metrics=open_metrics,all_group_rules=phase!='hold_policy')
            def instructions(open_metrics):
                return (
                '只编制本指标组。实际公式必须包含原文全部因子、顺序和例外。'+
                ('本节点负责真实总额/最终资金算式及其检查，可以计算本组原文明确的最终金额；不得重算已核验中间量。' if phase=='hold_policy' else
                 '本批主对象就是员工本人；当前组已明确的资格、实际折算、封顶及预发抵扣等中间指标按本组原文执行，最终实发和全批资金汇总留后续责任。' if self.state.get('adaptive_primary_grain',{}).get('contract_version') else
                 '本节点只做本组已明确的中间指标，扣减、封顶或最终舍入等下游责任不能提前执行。')+
                ('本组现无新增原文金额公式，所有实际最终金额及其依赖已经编译：仅核对现有完整公式和真实来源、补充实际要求的验证；禁止再次生成一个最终金额、逐人全批总额、或来源不明参数。' if phase=='hold_policy' and not any(all_rules[r].get('formula') for r in group['rules']) else '')+
                '先定义一次实际来源参数/阶梯，再以具名指标引用。'+EXPRESSION_HELP+
                '实际符号范围以actual_symbol_scope为准：key仅主对象真实键，ref为已验证指标。$project仅当前对象的有效原始行，$population才是全部有效原始行；跨表关联必须使用实际目标字段和正确的外层匹配表达式。不能把原始列直接声明为新主键或挑选一行冒充标量。'+
                ('\n'+PAIRED_SOURCE_GUIDANCE if paired_review else '')+
                '\n输出{"metrics":{"规划指标ID":{"label":"实际含义","expr":表达式,"type":"number/text/bool/date/month","rules":[对应条款ID]}},"parameters":{...},"schedules":{...},"checks":[{"id":"具名检查","expr":布尔表达式,"message":"不通过说明","rules":[条款ID]}],"formula_bindings":{"明示公式条款ID":{"target":"该公式真实指标ID","symbols":{"原文完整符号":{"ref":"指标ID"}或{"param":"参数ID"}或{"key":"项目键"}},"path":[]（可省，确为if分支时写实际args路径；完整互补条件公式必须整个IF）}}}。'
                '每个原文非数字符号都必须绑定，不能只引用算式而漏新因子。若原文明确是逐条明细算式而本指标为该算式的聚合，公式bindings的path可指向target实际query.value的原文算式子树（例如["query","value"]），各行内因子symbols可用{"path":["args",0]}、{"path":["args",1]}指向该算式的真实非空相对路径，由程序逐项核对，不能引用整条公式、假造字段或另一个人的行。主对象普通公式仍只绑定真实ref/param/key。直接复用available_metrics中已经由真实唯一源行产生的底层属性；数值字面量不用登记符号。'
                '若rules中的named_intermediate表明原文明确把该量定义为后续公式的独立符号，必须输出原文完整中间公式，不能在它外面增加封顶、归零、舍入或最终资格分支；原文明示该中间量自身条件时除外。重复的同一原文公式绑定同一目标。defined_formula_symbols必须指向verified_formula_outputs的真实既有定义目标。原文明确有资格者按公式、无资格者为0时，该实际金额必须有独立真实资格if及零分支，不能依赖上游偶然为0。'
                '若group.record_scope有真实子记录证明：只输出required_primary_outputs和真正需要的辅助量；已移除的逐条因子不是主对象标量。可在同一组定义真实行内helper，直接引用实际field与来源param；所有对该helper的ref必须只出现在同一实际明细数据集query.value或where内，程序内联其真实表达式并重验公式，不需手工重复长嵌套。保留原文明示同一有效集合的已验证计数查询完整match与where。文本类别参数表用实际单元格参数加if/eq匹配，if严格三个参数；含本行变量的比较边界用实际参数和le/lt等表达式，不得伪造静态数值阶梯或把文本类别当数值tier。'
                '已预编译的available_schedule_sources给出了真实制度表、轴和费率类别；按实际项目属性选择对应schedule ID，禁止重新抄写这些阶梯表或把累进金额改成整档费率乘基数。所有available_metrics是只读依赖，使用ref或key引用，禁止重复声明。'
                'actual_formula_binding_domain列明本组真正独立的字面算式与实际计算说明；formula_bindings只提交actual_literal_rules中的ID。actual_prose_rules必须通过实际指标表达式及原值、分组和条件完成，不能因说明中有除号就编造字面符号或跳过计算。'
                'source_project_ratio是实际完整项目键、保留空值的参考比率值；相应系数必须直接使用此值，查不到与真实0/负值区别处理，勿重新查表。'
                'reserved_native_bindings中的金额或系数由独立实际绑定组生成，本组不得提前复制相同阶梯金额/系数或重新声明制度表。'
                +('本组未预设指标ID；直接定义实现剩余全部原文所需的新指标、参数及公式。' if open_metrics else '必须保留所有本组规划的新指标。')+
                ('本组是单一原文无条件算式：只绑定其真实完整符号与目标；程序按原文重建算式，checks留空。不得把下游暂扣、发放、舍入提前到本指标；负值照原文算。' if literal_rid else '')+
                '可以增加被实际公式引用的、带本组证据的具名源查询辅助指标，并用ref绑定原文符号。不要额外创造未使用的指标。无法实现的业务语义给具体反例，不能改用旧公式。')
            try:reply=self.ask(f'adaptive/{phase}/group/{gid}',phase,data,instructions(open_metrics),validate,**formula_review_options)
            except ProgramError as exc:
                if defer_actual_dependency(exc,group):continue
                if exc.details.get('blocked_without_request'):raise
                if exc.details.get('failure_code')=='typed_symbol_scope':raise
                # The original outline is not business authority. When an
                # actual local contract cannot satisfy its advisory output
                # IDs, recompile ONLY its same original obligations with
                # open outputs and frozen dependencies, once. A real missing
                # material or user question is not treated as a plan error.
                if open_metrics or exc.owner!=phase or exc.kind not in ('contract','coverage','binding') or not exc.details.get('local_attempts_exhausted'):
                    raise routing_counterexample(exc,group)
                if exc.details.get('ownership_candidates'):
                    raise routing_counterexample(exc,group)
                revised={**group,'id':'replan_'+fingerprint({'group':gid,'rules':group['rules']})[:14],'metrics':{},'plan_origin':gid}
                evidence={'identified':exc.diagnostic(),'old_group':group,'revised_group':revised,
                    'action':'保留全部原文及已复核依赖，仅解除模型规划的输出名称限制，生成可执行合同并重新独立复核'}
                self.event(f'adaptive/{phase}/outline/local_replan',True,evidence)
                def valid_replan(v):validate_group(v,available,revised,open_metrics=True,all_group_rules=phase!='hold_policy')
                try:
                    reply=self.ask(f'adaptive/{phase}/group/{revised["id"]}',phase,{**data,'group':revised,'replan_evidence':evidence},
                        instructions(True),valid_replan,**formula_review_options)
                except ProgramError as failed:
                    if defer_actual_dependency(failed,group):continue
                    raise routing_counterexample(failed,revised)
            _merge_fragment(merged,reply,phase)
        return finish_reference_basis(merged)

    def build_roster(self,basis,obligations,datasets,fragment,*,overrides=(),prepared=None):
        saved=self.state['adaptive_basis_contract'];units=rule_units(self.catalog,saved['inventory']);rules=_clauses_for(obligations,'roster')
        direct_grain=basis.get('primary_grain_proof')
        # When upstream direct assignment and a separate employee computation
        # are explicit, the role prompt must not contain the employee payment
        # formulas. They are executed after the immutable contribution relation.
        direct_proof=self.state.get('receipts',{}).get('adaptive/hold_policy/funding',{}).get('confidence')=='deterministic_direct_funding'
        assignment_rules={rid:r for rid,r in rules.items() if r.get('operation')=='assignment'}
        personal_rules={rid:r for rid,r in rules.items() if rid not in assignment_rules}
        # A formal recipient-only revision may refer to a previously
        # approved role ID. Do not replace those identity locators with a
        # new canonical direct-role ID during an explicit override.
        source_direct=source_direct_attribution(self.catalog,saved,obligations,units) if not direct_grain and not overrides else None
        separate=bool((direct_proof or source_direct) and assignment_rules and any(r.get('formula') or r.get('operation')=='population' for r in personal_rules.values()))
        source_direct=source_direct if separate else None
        attribution_rules=assignment_rules if separate else rules
        profile=_binding_context(self.catalog,saved['inventory'],'roster')
        from bonus_agent.adaptive_material_disposition import (routed_rule_sheet_evidence,normalize_routed_rule_sheet_context_proposals,
            unused_data_sheets)
        rule_sheet_proof=routed_rule_sheet_evidence(self.catalog,saved['inventory'],units,saved['clause_proposals'],obligations)
        # The data-disposition domain and the rule-source domain are disjoint.
        # A real rule worksheet can still supply an explicitly required lookup,
        # but is not a missing data sheet just because it has no row dataset.
        data_profiles=[p for p in profile if p['material_kind'] in ('data','mixed')]
        rule_profiles=[p for p in profile if p['material_kind']=='rule']
        unbound_data=unused_data_sheets(saved['inventory'],datasets)
        context_domain=sorted(sid for sid in unbound_data if saved['inventory']['sheets'][sid]['kind']=='data')
        empty_context_fields=[{'path':['context_sources'],'value':{},'source':{'kind':'actual_empty_context_sheet_domain',
            'eligible_context_sheet_ids':context_domain,'actual_unbound_data_sheets':sorted(unbound_data),
            'already_routed_rule_sheet_ids':sorted(rule_sheet_proof),'meaning':'现有原件分类及数据绑定证明无合法辅助数据待登记；不能另建规则说明的辅助用途。'}}] if not context_domain else []
        matrix=recognize_role_matrix(self.catalog,units,attribution_rules) if not separate else None
        from bonus_agent.adaptive_role_matrix import complete_physical_single_role_pairs
        pair_projection,pair_proof=complete_physical_single_role_pairs(self.catalog,matrix,attribution_rules,datasets,basis,period=self.period) if not overrides and not direct_grain else ({},{})
        pair_readonly_fields=[{'path':['datasets',k],'value':deepcopy(v),'source':pair_proof[k]} for k,v in pair_projection.items()]
        mapping_proofs={}
        def valid_map(v,*,propose_context=False):
            # Non-executable explanatory text is not a new dataset field.
            if isinstance(v,dict) and isinstance(v.get('notes'),str):v.pop('notes')
            contract(v,required=('datasets',),optional=('context_sources',),label='人员源绑定',owner='roster')
            try:
                if not isinstance(v['datasets'],dict) or not isinstance(v.get('context_sources',{}),dict):
                    raise ProgramError('人员绑定的datasets和context_sources必须分别是对象：datasets登记实际人员数据集合同，context_sources仅允许尚未绑定的纯数据工作表ID；规则说明不是待补数据。',owner='roster',kind='contract',details={'failure_code':'roster_mapping_shape','eligible_context_sheet_ids':context_domain})
                for name,spec in pair_projection.items():
                    if name in v['datasets'] and v['datasets'][name]!=spec:
                        raise ProgramError('程序已从实际名单完整键与相邻比例列证明此独立人员投影；不能改写其物理字段或份额单位',owner='roster',kind='binding',dataset=name,details={'actual_projection':pair_proof[name]})
                    v['datasets'][name]=deepcopy(spec)
                from bonus_agent.adaptive_sources import validate_dataset_container_shapes
                validate_dataset_container_shapes(v['datasets'],owner='roster')
                if identities:=normalize_dataset_source_identities(self.catalog,v['datasets'],owner='roster'):
                    self.event('adaptive/roster/physical_sheet_identities',True,{'resolved_sources':identities,'reason':'仅恢复实际唯一来源ID，不修改人员、比例或金额。'})
                from bonus_agent.adaptive_material_disposition import (validate_context_sources,normalize_redundant_context_producers,
                    complete_unique_context_proposals,material_disposition_review_evidence)
                grain_proofs=prove_current_native_roster_grains(self.catalog,matrix,attribution_rules,datasets,v['datasets'],basis,period=self.period) if propose_context and not overrides else {}
                changes={k:p for k,p in grain_proofs.items() if p['before_grain']!=p['effective_grain']}
                if changes:self.event('adaptive/roster/actual_wide_grain_verified',True,{'actual_changes':changes,
                    'action':'按真实当前完整项目键严格读原件，所有项目恰好匹配一行后才将宽名单登记为unique/error；不猜测未来重复或改变人员份额。此候选仍须真实独立审核。'})
                # Parse the proposed datasets before any material-closure or
                # physical-producer traversal; malformed JSON must generate a
                # typed mapping diagnostic, never a low-level index error.
                actual_local_data,_=read_datasets(self.catalog,v['datasets'],period=self.period,owner='roster')
                data=deepcopy(datasets);_merge_map(data,v['datasets'],'人员数据集','roster')
                context=v.get('context_sources',{})
                if changes:=normalize_routed_rule_sheet_context_proposals(context,rule_sheet_proof):
                    self.event('adaptive/roster/already_routed_rule_sheet',True,{'actual_changes':changes,
                        'action':'按实际原件非空行和本版规则合同证明该工作表已纳入规则；只撤销错误的辅助数据登记，不改规则、数据集、财务金额或审批。'})
                    if not context:v.pop('context_sources',None)
                if changes:=normalize_redundant_context_producers(self.catalog,saved['inventory'],data,obligations,context):
                    self.event('adaptive/roster/context_source_evidence_normalized',True,{'actual_changes':changes,
                        'action':'只移除已有真实权威生产来源完全覆盖的无独立原文依据或同原件纯键投影重复证据引用；所有实际数据集、原件、规则和金额保留，辅助用途仍须独立审核。'})
                if propose_context and (changes:=complete_unique_context_proposals(self.catalog,saved['inventory'],data,obligations,context)):
                    v['context_sources']=context
                    self.event('adaptive/roster/complete_actual_material_proposals',True,{'actual_changes':changes,
                        'action':'当前唯一实际生产来源及直接原文证明。所有材料都必须登记；修复遗漏或错误引用仅为待独立审核的辅助用途候选，不改变数据集与真实份额。'})
                context_proof=validate_context_sources(self.catalog,saved['inventory'],data,obligations,context)
                _validate_data_use(saved['inventory'],data,complete=True,context_sources=context_proof)
                from bonus_agent.adaptive_sources import validate_row_scope_authority
                validate_row_scope_authority(data,obligations,owner='roster')
                if propose_context:
                    if empty_context_fields:v['context_sources']={}
                    proof=material_disposition_review_evidence(self.catalog,saved['inventory'],data,obligations,context)
                    from bonus_agent.adaptive_review_packets import actual_primary_relation_coverage
                    relation_proofs=actual_primary_relation_coverage(self.catalog,actual_local_data,v['datasets'],datasets,
                        saved['parts']['scope_mapping']['population'],basis,self.period)
                    mapping_proofs.clear();mapping_proofs[fingerprint(v)]={'candidate_digest':fingerprint(v),'complete_actual_material_disposition':proof,
                        'actual_rule_sources_already_routed':rule_sheet_proof,'eligible_context_sheet_ids':context_domain,'actual_missing_roster_pair_projections':pair_proof,
                        'actual_current_wide_roster_grains':grain_proofs,'actual_primary_key_relationships':relation_proofs,
                        'actual_source_validation_only':True,'independent_review_still_required':True}
            except ProgramError as exc:
                exc.owner='roster';raise
        # A reviewed person-primary graph has already computed the terminal
        # amount for each unique employee. If the actual source name and ID
        # columns and all material coverage are provable, there is no new
        # role share or person-program interpretation for a model to invent.
        # The normal full settlement replay and subsequent independent review
        # are mandatory; ambiguous/extra roster obligations stay on the
        # ordinary model-binding path.
        from bonus_agent.adaptive_primary import direct_primary_recipient_contract
        direct_source=direct_primary_recipient_contract(self.catalog,saved,basis,obligations,datasets) if direct_grain and not overrides else None
        if direct_source:
            mapping={'datasets':{}}
            try:valid_map(mapping)
            except ProgramError:direct_source=None  # unused physical source still needs actual semantic binding
        if direct_source:
            roster=direct_source['roster'];witness=direct_source['proof']
            full={**roster,'datasets':{},'source_primary_attribution':witness}
            p,b,s,_=replay_settlement(self.catalog,saved,full,self.period,basis=basis,overrides=overrides,prepared=prepared)
            for task,contract_value,reason in (
                ('adaptive/roster/mapping',mapping,'实际已核验的人员主表包含本人姓名和唯一编号，完整材料覆盖重新验证，无新增名单源'),
                ('roster',roster,'实际原文已证明人员本身是核算对象；按同一物理唯一编号归属已确认的本人实发100%，无第二次计奖或份额列')):
                receipt={'status':'PASS','inputs':fingerprint(witness),'output':fingerprint(contract_value),'reviewer':'程序',
                    'review':reason,'confidence':'deterministic_direct_primary_recipient'}
                self.state.setdefault('specs',{})[task]=deepcopy(contract_value);self.state.setdefault('receipts',{})[task]=receipt;self.state.setdefault('task_owners',{})[task]='roster'
                self.event(task,True,{'receipt':receipt,'actual_source_proof':witness,'action':'继续实际独立人员审核和最终Excel回读'})
            self.state['adaptive_roster_contract']=deepcopy(full)
            return p,b,s
        from bonus_agent.adaptive_material_disposition import context_source_options
        from bonus_agent.adaptive_reference_evidence import explicit_recipient_sources
        reuse=proven_existing_native_roster(self.catalog,matrix,attribution_rules,datasets,basis,saved['inventory'],period=self.period,
            actual_data=prepared[0].inputs.datasets if prepared else None) if not overrides and not direct_grain else None
        if pair_projection:reuse=None  # a real new recipient-only projection is not an unchanged existing mapping
        self.state.pop('adaptive_existing_roster_mapping_proof',None)
        context_options={sid:p for sid,p in context_source_options(self.catalog,saved['inventory'],datasets,obligations).items() if sid in context_domain}
        named_recipients=explicit_recipient_sources(self.catalog,obligations)
        if reuse:
            mapping={'datasets':{}};valid_map(mapping)
            task='adaptive/roster/mapping';receipt={'status':'PASS','inputs':fingerprint(reuse),'output':fingerprint(mapping),'reviewer':'程序',
                'review':'已经审核的实际原件宽表具有全部真实角色字段和完整项目键，当前每项目匹配一次，无新的未绑定数据表；不重复展开或新增来源常量。仅证明物理映射，后续独立审核实际归属规则及金额。','confidence':'deterministic_existing_roster_mapping'}
            self.state['specs'][task]=deepcopy(mapping);self.state['receipts'][task]=receipt;self.state.setdefault('task_owners',{})[task]='roster'
            self.state['adaptive_existing_roster_mapping_proof']=deepcopy(reuse)
            self.event(task+'/existing_physical_roster',True,{'receipt':receipt,'actual_proof':reuse,'action':'复用实际已审核原件字段，不改变已确认基数或人员业务规则；继续原生角色绑定及独立审核。'})
        else:mapping=self.ask('adaptive/roster/mapping','roster',{'period':self.period,'rules':_compact(rules),'physical_sheets':data_profiles,'physical_rule_lookup_sheets':rule_profiles,
            'actual_rule_sources_already_routed':rule_sheet_proof,'eligible_context_sheet_ids':context_domain,'unbound_actual_data_sheets':sorted(unbound_data),
            'program_verified_missing_pair_projections':{k:{'dataset_contract':v,'physical_proof':pair_proof[k]} for k,v in pair_projection.items()},
            'already_bound':_schema_summary(datasets),'project_keys':basis['key_fields'],
            **({'actual_recipient_source_authorities':named_recipients} if named_recipients else {}),**({'unbound_material_purpose_options':context_options} if context_options else {})},
            '只绑定尚未登记的人员及份额真实来源。总额已经确认，不修改项目规则或人员金额。已有数据集中实际人员主表、参数和身份字段应直接复用，不重复绑定。原先只有项目键视图时可建立同一实际原件的独立完整姓名/份额投影视图，不能使用历史底稿金额，也不要读取未使用的公式列。可按人员唯一ID或明确的姓名口径，支持长表、宽表、多个名单源和各角色不同粒度。'
            '若program_verified_missing_pair_projections非空，程序已证明同一原名单的实际完整键、缺失角色姓名与紧邻比例列，且实际非空比例都有明确单位；这些真实独立读取会自动加入本节点datasets，不需要重新声明或复制一套相同角色。既有基数合同不变。请只补其余真正缺少的来源。'
            '材料职责已经过本期审核。physical_rule_lookup_sheets是规则原件，不是待绑定数据；actual_rule_sources_already_routed中已逐行证明原文进入实际责任节点，不能另放context_sources，也不需将规则文字改造成无用数据集；其中真实人员规则继续执行，原文明示实际行级制度取值时才建立lookup。context_sources的键只能取eligible_context_sheet_ids（尚未绑定的纯数据工作表）；这个列表为空就省略context_sources。混合表、已使用的表、规则表、其他ID均不可登记辅助用途。'
            '对于该列表中尚未绑定且本期原文未要求直接读取、已有实际数据集完成对应取数的辅助数据表，可以提交context_sources:{实际S编号:{"reason":"核对实际原件和规则，具体解释为何只是辅助资料，不声明金额相等","covered_by":[真实已绑定数据集ID],"rule_ids":[对应真实取数条款ID]}}。covered_by仅列具有实际共同字段及直接原文依据的生产者；同原件纯键视图或只共享月收入等字段但没有对应授权的其他数据集不是额外辅助证据。程序归并这种证据引用不删除上游数据集、金额、原文或辅助原件；不能因相同表头推定单元格、份额或金额相同。程序检查所有真实表、原文、实际共同字段和数据集；独立审核须明确核对每个辅助用途，存在真正来源冲突时交财务或回责任节点修复，绝不能排除原文指定的表、全表质量义务或借此删减必要数据。'
            +DATASET_HELP+'\n输出{"datasets":{...},"context_sources":{...}}；没有辅助判定可省context_sources，已有全部所需数据或制度明确待分配，可返回空 datasets。',lambda v:valid_map(v,propose_context=True),
            candidate_evidence=lambda v:mapping_proofs.get(fingerprint(v)),review_readonly_fields=empty_context_fields+pair_readonly_fields,
            review_instructions='独立审核当前人员数据集、实际源身份、完整项目键、名单与比例字段、期间和辅助材料用途。program_verified_candidate_evidence是当前候选实际程序校验后的证据，不是旧金额或通过结论。eligible_context_sheet_ids是辅助数据登记唯一合法范围；actual_rule_sources_already_routed逐行证明这些规则已进入本版规则合同，不能要求加入context_sources或将文字规则重新建成业务数据集；人员规则仍须后续执行。只有原文明确实际制度行关联才绑定lookup。若规则原件确有未处理的实质条件，指出对应原文及责任节点，不要求伪造辅助表。actual_current_wide_roster_grains证明当前真实原件每项目恰好一行，不推断未来数据粒度。complete_actual_material_disposition列出所有必须登记的实际物理数据表及当前实际生产者、共同字段和直接原文授权；辅助表没有直接取数义务才可作为辅助，授权应指向实际生产者而非要求其直接指定辅助表。不能仅删除辅助用途而留下未登记真实数据表，不能用泛化项目匹配文字替代实际指定来源的原文；若发现辅助材料实际为必读、存在冲突或有未绑定必要字段，请指出具体原件、原文、实际字段并给出可验证替代绑定。程序的证明不替代独立业务判断，实际真实反例请继续修订。只核对本节点人员来源，不修改已确认项目金额。')
        data=deepcopy(datasets);_merge_map(data,mapping['datasets'],'人员数据集','roster')
        validated={}
        # A role list is dynamic. The policy phase needs its own complete
        # evidence, but never the entire project-computation history.
        def valid_roster(v):
            contract(v,required=('roles','rounding','rules','parameters','schedules','formula_bindings'),optional=('distribution_kind','person_program_required','native_matrix','deferred_rules','worked_examples'),label='人员归属计划',owner='roster')
            if source_direct:
                authoritative=proven_direct_roster(source_direct,basis)
                if v!=authoritative:
                    before=fingerprint(v);v.clear();v.update(deepcopy(authoritative))
                    self.event('adaptive/roster/actual_direct_attribution',True,{'original_candidate':before,'actual_source_proof':source_direct,'actual_contract':v,
                        'action':'真实原文明示每对象仅归一人、没有角色权重且按实际唯一编号汇总。程序按唯一主键逐单直接归属100%，保留身份原值，不提前计算人员公式；继续独立复核'})
            if direct_grain:
                if v.get('distribution_kind','direct')!='direct' or v.get('person_program_required',False):raise ProgramError('实际主对象已经是唯一员工、最终应发已确认，不允许创建第二次人员计算或权重分配',owner='roster',kind='coverage')
                v['distribution_kind']='direct';v['person_program_required']=False
            canonical_roster(v,self.period)
            v['formula_bindings']=_typed_formula_bindings(v['formula_bindings'],obligations,'roster')
            _canonical_parameter_sources(v['parameters'],obligations,catalog=self.catalog)
            if not v.get('native_matrix') and (renamed:=namespace_local_parameter_collisions(v,fragment)):
                self.event('adaptive/roster/local_parameter_namespace',True,{'changes':renamed,'action':'当前归属参数与已核验项目参数同名；保留本地实际原件及值，按作用域重命名，不修改上游金额'})
            if v.get('distribution_kind','roles') not in ('roles','direct') or type(v.get('person_program_required',False)) is not bool:raise ProgramError('人员归属模式或是否另行按人员核算未明确',owner='roster')
            if separate:
                if v.get('distribution_kind')!='direct' or v.get('person_program_required') is not True:raise ProgramError('实际原文证明单一归属及独立人员计算，必须保留对应阶段',owner='roster',kind='coverage',rules=list(attribution_rules))
                for role in v['roles'].values():
                    rec=role.get('recipients',{});pairs=rec.get('pairs',[])
                    for pair in pairs:
                        if 'name' not in pair and pair.get('id'):pair['name']=pair['id'] # identity-only technical contribution; master supplies final name
                    if len(pairs)==1 and not pairs[0].get('share') and rec.get('missing')=='error' and role.get('rate')==1:
                        rec['missing_share']='single';rec['default_share']=1
                coverage(obligations,{'roster':v},phases=['roster'],required_ids=set(attribution_rules),formula_bindings=v['formula_bindings'],roles=v['roles'],metrics=fragment['metrics'],parameters=fragment['parameters'],keys=basis['key_fields'])
            candidate={**v,'datasets':mapping['datasets'],**({'context_sources':mapping['context_sources']} if mapping.get('context_sources') else {}),**({'source_direct_attribution':source_direct} if source_direct else {}),**({'source_pair_projection_proof':pair_proof} if pair_proof else {})}
            result=replay_settlement(self.catalog,saved,candidate,self.period,basis=basis,overrides=overrides,attribution_only=v.get('person_program_required',False),prepared=prepared)
            if not v.get('person_program_required',False):validated.clear();validated[fingerprint(candidate)]=result
        role_context=_source_context(self.catalog,units,attribution_rules)
        if matrix is not None:
            roster=self._compile_native_matrix_roster(basis,attribution_rules,units,data,fragment,matrix,valid_roster,prepared=prepared)
        elif len(attribution_rules)>20 or len(str(role_context))>16000:
            roster=self._compile_role_groups(basis,attribution_rules,units,data,fragment,valid_roster,prepared=prepared)
        else:roster=self.ask('roster','roster',{'period':self.period,'project_keys':basis['key_fields'],'metrics':basis['metric_fields'],'data_contracts':_schema_summary(data),
                'existing_parameters':list(fragment['parameters']), 'existing_schedules':list(fragment['schedules']),
                'stage_contract':{'separate_direct_person_calculation':separate,'remaining_person_rules':len(personal_rules) if separate else None,'total_confirmed':True,
                    **({'program_proved_direct_attribution':source_direct} if source_direct else {}),
                    **({'actual_primary_grain':direct_grain,'instruction':'主对象已经是员工；必须按同一实际唯一编号归属本人，不能再编计奖算法或重分。'} if direct_grain else {})},**role_context},
            '总额冻结，按本次制度动态声明所有分配角色（不限名称和数目），不得重算项目。每个项目角色比例合计必须为100%。若规则明确每单仅归属一个员工而非奖金池权重分配，采用distribution_kind=direct，仅一个直接归属角色，rate=1、单一实际员工100%，禁止其他分拆。按已有项目键/指标关联实际名单。若汇总到员工后还需计奖系数、预发抵扣、个人发放等，person_program_required=true；本节点只做上游实际归属，后续另编人员层指标，不能把归属金额直接当作最终实发。'+EXPRESSION_HELP+
            '\n输出{"roles":{"角色ID":{"label":"角色名称","rate":真实角色系数表达式,"rules":[条款ID],"recipients":{"kind":"rows/columns","dataset":"实际名单数据集","match":{"名单字段":{"key":"项目键"}},"where":可选行条件,"pairs":[{"name":"姓名字段","id":"可选员工唯一ID字段","share":"可选个人比例字段"}],"text_share":"可选姓名加百分比优先文字字段","missing_share":"single/equal/remaining_equal/error","default_share":仅single必填的比例表达式,"missing":"pending/error","duplicates":"error/identical/sum","pending_label":"仅missing=pending时必填，实际待分配名称","rules":[条款ID]}}},"rounding":{"when":"after_sum/per_record/none","digits":整数,"rules":[条款ID]},"rules":[全局分配规则ID],"parameters":{...},"schedules":{...},"formula_bindings":{...}}。'
            '额外字段：distribution_kind="roles/direct"、person_program_required=true/false。归属阶段无独立舍入规则时rounding.when="none"。确无实名名单的角色可用 recipients={"kind":"pending","label":"实际待分配类别","rules":[条款ID]}。每个角色都要明确缺值和剩余份额，不能默认按旧名单。明示项目金额×角色率×个人比例的公式可绑定target="settlement_contribution"，symbols分别引用@alloc/@role_rate/@share。'
            '若stage_contract.separate_direct_person_calculation=true，只编制当前实际单一归属，distribution_kind=direct、person_program_required=true，禁止把后续人员公式或全员汇总写进本节点。若有program_proved_direct_attribution，程序已按真实原文及唯一物理对象证明直接归属合同；审查实际物理键和身份即可，不新增分配权重、人员公式或参数。若归属源只有员工唯一编号，可将真实编号字段同时用作当前贡献记录的name/id，后续人员主表提供真实姓名。每个主对象须按实际键精准匹配其本人，不把全表当名单。无明示归属算式时formula_bindings={}；不要把已确定的后续步骤当业务问题。',valid_roster,**({'archive_epoch':'direct-attribution-stage-v3' if source_direct else 'direct-attribution-stage-v2'} if separate else {}))
        full={**roster,'datasets':mapping['datasets'],**({'context_sources':mapping['context_sources']} if mapping.get('context_sources') else {}),**({'source_direct_attribution':source_direct} if source_direct else {}),**({'source_pair_projection_proof':pair_proof} if pair_proof else {})}
        if full.get('person_program_required'):
            _,_,attribution,_=replay_settlement(self.catalog,saved,full,self.period,basis=basis,overrides=overrides,attribution_only=True,prepared=prepared)
            def person_contract(v):
                return canonical_person_candidate(v,data,obligations,self.period,catalog=self.catalog)
            def merge_person(v):
                person_contract(v);candidate=deepcopy(full)
                if bridge:=materialize_literal_single_offset(v['program'],v['formula_bindings'],obligations,phase='roster'):
                    self.event('adaptive/roster/literal_single_offset',True,{'proof':bridge,'action':'实际已定义应得金额与零保底后的实发差为原文单一真实抵扣；只补足守恒去向，不改实际公式或源数据'})
                occupied={k:{**fragment[k],**full[k]} for k in ('parameters','schedules')}
                if renamed:=namespace_local_parameter_collisions(v,occupied):
                    self.event('adaptive/roster/person_parameter_namespace',True,{'changes':renamed,'action':'独立人员公式使用自己的真实参数来源；和已经确认的项目/归属参数同名时，统一改写人员DAG的局部引用，不合并参数或重算上游'})
                for k in ('parameters','schedules','formula_bindings'):_merge_map(candidate[k],v[k],f'人员层{k}','roster')
                candidate['person_plan']={k:deepcopy(v[k]) for k in ('program','identity_key','name_metric','attributed_metric','contribution_amount','rules')}
                return candidate
            def valid_person(v):
                candidate=merge_person(v);result=replay_settlement(self.catalog,saved,candidate,self.period,basis=basis,overrides=overrides,prepared=prepared)
                validated.clear();validated[fingerprint(candidate)]=result
            archived_person=revalidated_case_draft(self.state,'adaptive/roster/person_plan','roster',valid_person)
            reply=self.ask('adaptive/roster/person_plan','roster',{'period':self.period,'rules':personal_rules if separate else rules,'data_contracts':_schema_summary(data),
                'approved_contribution_relation':{'dataset':CONTRIBUTION_DATASET,'fields':CONTRIBUTION_FIELDS,'row_count':len(attribution['rows'])},
                'actual_person_population_requirements':{rid:r['quote'] for rid,r in obligations.items() if r['phase']=='export' and re.search(r'(?:人员|员工|个人)(?:主)?表[^。；;]{0,40}(?:全部输出|全员输出|所有人员|零奖金|无订单|无项目)',r['quote'])},
                'base_funding':basis['funding'],'existing_parameters':list(fragment['parameters'])+list(full['parameters'])},
                '独立编制人员层。使用实际人员主表建立人员全集，包括无项目人员（若制度要求），按照真实人员唯一编号关联程序生成的approved_contributions明细。它的raw为已确认项目实际归属原值，rounded_record仅在实际归属逐条舍入时是舍入值，否则等于raw；不要读取期望结果。'+EXPRESSION_HELP+
                '\n输出{"program":{"population":{"dataset":"真实人员主数据集","keys":[人员唯一编号字段],"where":真实筛选,"rules":[条款ID]},"metrics":{"指标ID":{"label":"名称","expr":表达式,"type":"number/text/bool/date/month","rules":[条款ID]}},"checks":[...],"funding":{"total":"实际人员应得指标","payable":"未最终舍入实发指标","alloc":"实际最终实发指标","destinations":{"从人员应得扣除的实际金额指标":"类别"},"labels":{"total":"应得总额","alloc":"本次实发"},"summary_digits":整数,"rules":[条款ID]}},"identity_key":"人员键","name_metric":"姓名指标","attributed_metric":"实际汇总上游归属金额指标","contribution_amount":"raw/rounded_record","rules":[条款ID],"parameters":{},"schedules":{},"formula_bindings":{"公式规则ID":{"target":"person:该实际人员指标ID","symbols":{原文符号:实际人员指标引用}}}}。'
                '按本次规则完成汇总、个人系数、扣减及发放；原归属金额与人员应得差异由程序单独对账。为原文每个非数字符号建立实际具名指标；不可直接引用未绑定的上一层字段。原文公式中的数字直接用数值字面量，不创建假原文块或把existing_parameters字符串当出处。若预发超出本次应得，先建立实际可抵扣金额和超预发指标，不将超发登记当回收款。资金去向必须闭合。',valid_person,archive_epoch='person-plan-source-proof-v1',**({'case_archive_draft':archived_person} if archived_person else {}))
            full=merge_person(reply)
        self.state['adaptive_roster_contract']=deepcopy(full)
        p,b,s,_=validated.get(fingerprint(full)) or replay_settlement(self.catalog,saved,full,self.period,basis=basis,overrides=overrides,prepared=prepared)
        return p,b,s

    def _compile_native_matrix_roster(self,basis,rules,units,datasets,fragment,matrix,validate_full,*,prepared=None):
        """Bind table applicability and recipient identities, never rates from
        a personal share column. Each role has a small independent request.
        """
        cat=self.catalog;saved=self.state['adaptive_basis_contract'];schema=_schema_summary(datasets,physical=True)
        scope_rules={rid:{'quote':v['clause']['quote'],'source':v['clause']['source']} for rid,v in basis.get('rule_coverage',{}).items()
                     if re.search(r'本批|本期|本次|累计回顾|累計回顧|仅按|只按',v['clause']['quote'])}
        from bonus_agent.adaptive_role_matrix import matrix_scope_review_fields
        actual_rounding=infer_person_rounding(rules)
        rounding_scope={rid:{'quote':r['quote'],'source':r.get('source',{})} for rid,r in rules.items()
                        if re.search(r'ROUND|舍入|四舍五入|保留.{0,8}分|汇总.{0,20}位',r['quote'],re.I)}
        scope=self.ask('adaptive/roster/native_scope','roster',{'period':self.period,'actual_role_rows':matrix['rows'],'matrix_rule_ids':matrix['rule_ids'],
                    'conditional_event_candidates':[rid for rid,r in rules.items() if contingent_candidate(r)],'data_contracts':schema,
                    **({'actual_existing_roster_mapping':self.state['adaptive_existing_roster_mapping_proof']} if self.state.get('adaptive_existing_roster_mapping_proof') else {}),
                     'actual_rounding_scope_evidence':rounding_scope,'explicit_person_rounding':actual_rounding,
                    'approved_current_scope':scope_rules,'rules':{rid:{'quote':r['quote'],'meaning':r['meaning'],'operation':r['operation'],'level':r['level']} for rid,r in rules.items()}},
            '制度真实矩阵每个向量已恰好覆盖100%，本期只能使用这些真实角色行，不得为后续补发、新人奖励、历史扣抵等另行造角色。'
            '若存在actual_existing_roster_mapping，它仅证明已审核的完整宽表物理字段与本期全部主对象对应，无需重复创建长表或常量；实际文字比例、姓名关系和金额仍在后续核验。'
            '只给出每一实际角色的原文名称；程序会自动构造当前全部角色、共享规则ID及来源，不要重抄规则ID列表。'
            'conditional_event_candidates 是明确另期条件/事件的候选，核对当前核算范围和实际材料：若属于以往暂扣的后续释放、人员更换、另行决策等、当前池没有独立触发事实，记录deferred，保留原文和缺少的实际事件凭证，不虚构本期金额。若当前业务明确要求该额外结算且缺证据，返回有例子的业务问题。'
            '人员累计后舍入属于正常分配，不是需要另编的人员计奖层；只有当前确有额外个人计奖/扣抵规则才person_program_required=true。'
             '程序校验后自动生成的global_rules只是本版原文覆盖索引，并不是把所有条款无条件应用到全部月份、部门或项目。已核验的角色空附加规则列表也是技术字段。真正的原文适用范围及当前舍入依照approved_current_scope和actual_rounding_scope_evidence：旧期间的示例/公式描述不能自动扩大，若本批有独立明确确认，应执行本批确认。确实缺少本批口径时提出具体业务问题，不能通过删除原文索引解决。'
            '输出{"roles":{"实际角色行ID":{"label":"真实制度角色名称"}},"deferred":{"实际条件规则ID":{"missing_fact":"未提供的独立触发事实","reason":"为何不属于本期已确认资金池"}},"person_program_required":false}。程序将按ID装入原文和实际材料范围；禁止添加新的角色ID。',
             lambda v:normalize_matrix_scope(matrix,rules,datasets,v,basis.get('rule_coverage',{})),archive_epoch='native-scope-reviewed-source-v1',
             candidate_readonly_fields=lambda v:matrix_scope_review_fields(matrix,rules,datasets,v),
             review_instructions='独立复核实际角色名称、各另期事件的真实触发事实及本期是否确有独立人员计奖/扣抵。program_owned_candidate_fields中的global_rules及空角色附加规则列表由程序按当前完整原文和deferred决定，已从可编辑候选分离；并非期间适用或资金计算，不能删除或要求再写。deferred、缺失触发事实和person_program_required等实际业务决定仍必须纠正真实反例，并由程序即时重建覆盖索引。结合本批真实期间授权和实际舍入原文，旧期间说明不能单独作为跨期规则；明确本批确认另有依据时按本批，确无依据且影响金额时指出原文和影响提出业务疑问。')
        deferred=validate_matrix_scope(matrix,rules,datasets,scope)
        domains=category_domains(basis)
        vectors={vid:{k:v[k] for k in ('table','title','column','category','branch','values')} for vid,v in matrix['vectors'].items()}
        alias_context={'confirmed_category_column_aliases':matrix['category_alias_proofs']} if matrix.get('category_alias_proofs') else {}
        def valid_selectors(v):
            contract(v,required=('selectors',),label='制度矩阵类别轴',owner='roster')
            ids=names(v['selectors'],'实际已核验类别轴','roster',nonempty=len(vectors)>1)
            if len(ids)>4 or any(k not in domains for k in ids):raise ProgramError('只能选用已经实际计算的类别轴，不得发明费率指标或个人份额字段',owner='roster',kind='binding')
        def program_receipt(task,output,proof,reason):
            receipt={'status':'PASS','inputs':fingerprint(proof),'output':fingerprint(output),'reviewer':'程序','review':reason,'confidence':'deterministic_native_roster_source'}
            self.state['specs'][task]=deepcopy(output);self.state['receipts'][task]=receipt;self.state.setdefault('task_owners',{})[task]='roster'
            self.event(task,True,{'receipt':receipt,'proof':proof})
        binding=infer_matrix_binding(matrix,basis)
        if binding is not None:
            rates,params=compile_matrix_binding(matrix,basis,binding);read_parameters(cat,params,owner='roster')
            program_receipt('adaptive/roster/native_matrix_binding',binding,{'vectors':vectors,'binding':binding,'projects':len(basis['projects']),**alias_context},
                '真实制度表标题、类别列及条件分支与全部实际项目类别唯一对应；程序重建完整路由，不采用缺少条件轴的旧模型合同')
        else:
            selected=self.ask('adaptive/roster/native_selectors','roster',{'period':self.period,'actual_categories':domains,'matrix_vectors':vectors,**alias_context},
                '只选择能区分真实制度表适用范围、项目类别列和单元格条件分支的最少实际类别轴；不要选择月份、姓名、份额或金额，除非确为制度轴。必须保留所有用于条件分支的真实类别字段，不能因为字段有多个区域值就删掉。输出{"selectors":[actual_categories的完整键]}，不可写表达式或新指标。',valid_selectors,archive_epoch='native-selectors:'+fingerprint({'vectors':vectors,'domains':domains}))
            exprs=[domains[s]['expression'] for s in selected['selectors']];combos=Counter(tuple(p['key_values' if 'key' in e else 'metrics'][next(iter(e.values()))] for e in exprs) for p in basis['projects'].values())
            def matrix_binding(v):return {**selected,**v}
            def valid_binding(v):
                contract(v,required=('cases',),label='制度矩阵实际类别路由',owner='roster')
                _,params=compile_matrix_binding(matrix,basis,matrix_binding(v));read_parameters(cat,params,owner='roster')
            routed=self.ask('adaptive/roster/native_matrix_binding','roster',{'selectors':selected['selectors'],'actual_combinations':[{'values':list(k),'projects':n} for k,n in combos.items()],
                        'matrix_vectors':vectors,'role_rows':matrix['rows'],**alias_context},
                '逐一将每个 actual_combinations 的真实值组合对应到一个完整原生制度向量。核对真实制度标题、项目类别列和条件分支；不要抄写或计算比例，程序直接读对应单元格。每组合恰一个vector，不可默认，不得虚构类别。输出{"cases":[{"values":[实际组合原值],"vector":"matrix_vectors真实ID"}]}。',valid_binding,archive_epoch='native-routing:'+fingerprint({'vectors':vectors,'selectors':selected['selectors'],'combos':[list(k) for k in combos]}))
            binding=matrix_binding(routed);rates,params=compile_matrix_binding(matrix,basis,binding)
        all_params=deepcopy(fragment['parameters']);_merge_map(all_params,params,'制度角色参数','roster')
        probe,_,_,_,_=prepared if prepared is not None else replay_basis(cat,saved,self.period)
        probe.inputs=compile_inputs(cat,datasets,all_params,fragment['schedules'],period=self.period,owner='roster')
        probe._index.clear();probe._query_cache.clear()
        profiles={}
        for dsid,ds in probe.inputs.datasets.items():
            if not set(basis['key_fields'])<=set(ds.fields):continue
            fields=[k for k,v in ds.fields.items() if k not in basis['key_fields'] and v['kind'] in ('text','id','ratio')]
            if not fields:continue
            count=Counter();examples={}
            for record in ds.rows:
                shape=tuple(k for k in fields if record.values.get(k) not in (None,''));count[shape]+=1
                if shape not in examples and len(examples)<8:examples[shape]={'source':record.source,'fields':{k:record.values.get(k) for k in fields}}
            profiles[dsid]={'actual_rows':len(ds.rows),'nonempty_patterns':[{'fields':list(k),'rows':v} for k,v in count.items()],'representative_rows':list(examples.values())}
        combined={'roles':{},'parameters':params,'schedules':{},'formula_bindings':{}}
        text_conflicts=[]
        native_recipients=recognize_native_recipients(cat,matrix,rules,datasets,basis,period=self.period,actual_data=probe.inputs.datasets,
            allow_current_text_equivalence=True,text_conflicts=text_conflicts)
        if text_conflicts:
            conflict=text_conflicts[0]
            raise ProgramError('实际同一角色的姓名列与姓名比例文字存在当前对象差异，原件没有明确的当前优先规则，不能猜测人员金额',
                owner='roster',kind='material',dataset=conflict['dataset'],location=f'{conflict["file"]}/{conflict["sheet"]}',rules=conflict['rules'],
                details={'failure_code':'recipient_text_priority_conflict','actual_material_conflict':True,'actual_recipient_conflict':conflict})
        for rid,rate in rates.items():
            role=scope['roles'][rid];chosen=set(role['rules'])|set(scope['global_rules'])|set(rate['rules'])
            role_rules={k:v for k,v in rules.items() if k in chosen}
            base_role={'label':native_recipients[rid]['label'] if native_recipients is not None else role['label'],'rate':rate['rate'],'rules':sorted(set(role['rules'])|set(rate['rules']))}
            def assembled(v):return {**base_role,'recipients':deepcopy(v['recipients'])}
            def valid_recipient(v):
                contract(v,required=('recipients',),label='单一角色实际名单绑定',owner='roster')
                rec=v['recipients']
                if isinstance(rec,dict) and rec.get('kind')=='rows/columns' and rec.get('dataset') in datasets:
                    ds=datasets[rec['dataset']];rec['kind']='columns' if ds['grain']['kind']=='unique' or len(rec.get('pairs',[]))>1 else 'rows'
                if isinstance(rec,dict) and isinstance(rec.get('match'),dict):
                    rec['match']={k:({'key':v} if isinstance(v,str) and v in basis['key_fields'] else v) for k,v in rec['match'].items()}
                item=assembled(v);canonical_roster({'roles':{rid:item}},self.period)
                probe.validate_roster({'roles':{rid:item},'rounding':{'when':'none','digits':2,'rules':[]},'rules':[]})
                for context,_ in probe._contexts.values():
                    value=probe._num(probe.eval(item['rate'],context))
                    if not 0<=value<=1:raise ProgramError('制度角色费率不在0至1',owner='roster')
                    probe._recipients(item['recipients'],context)
            if native_recipients is not None:
                recipient={'recipients':deepcopy(native_recipients[rid]['recipients'])};valid_recipient(recipient)
                combined['roles'][rid]=assembled(recipient);continue
            recipient=self.ask('adaptive/roster/recipient/'+rid,'roster',{'period':self.period,'role':{'id':rid,'label':role['label'],'actual_matrix_sources':matrix['rows'][rid]['sources']},
                    'project_keys':basis['key_fields'],'data_contracts':schema,'actual_roster_profiles':profiles,
                    'rules':{k:{'quote':v['quote'],'meaning':v['meaning']} for k,v in role_rules.items()}},
                '只编制这一个真实角色的人员名单和个人份额。制度角色费率已经由程序从真实矩阵冻结，不得返回rate、参数或换算分母。'
                '用实际项目键准确匹配名单，包括每个对象的所属月份（不是全期结束月）。比例型字段已经按其真实单位标准化。若同一角色有真实姓名+百分比文本，只有实际原文明确优先或当前实际对象的姓名与文字份额全部一致时，才可使用text_share优先；实际冲突需核对原件或向财务确认，不能套用旧批规则。文字为空时使用真实姓名/数值列。真实单人份额列即使被保守声明为text，纯数值也用pairs.share；同一单人份额列确实混有纯数值与姓名百分比时，可同时绑定该真实列为pairs.share和text_share。多人名单仅有一个纯数值时不要猜对应人。单一姓名缺比例按实际明确的100%规则处理。明确剩余/空名如何待分配，不能把缺名或NPD的份额丢掉。'
                '输出{"recipients":{"kind":"rows/columns","dataset":"实际名单ID","match":{"实际名单字段":{"key":"实际项目键"}},"pairs":[{"name":"真实姓名字段","id":"可选唯一身份字段","share":"可选个人份额字段"}],"text_share":"可选明确姓名加百分比字段","missing_share":"single/equal/remaining_equal/error","default_share":仅single时的真实数值,"missing":"pending/error","pending_label":"需要时的真实待分配类别","duplicates":"error/identical/sum","rules":[实际规则ID]}}。无实际名单的角色用{"recipients":{"kind":"pending","label":"真实待分配类别","rules":[实际规则ID]}}。不要编制费率表达式。',valid_recipient,archive_epoch='native-recipient:'+fingerprint({'role':base_role,'rules':role_rules,'schema':schema}))
            combined['roles'][rid]=assembled(recipient)
        if native_recipients is not None:
            program_receipt('adaptive/roster/native_recipient_sources',native_recipients,{'source_bindings':native_recipients,'projects':len(basis['projects'])},
                '实际同角色姓名表头及连续相邻份额列唯一确定；核对实际物理项目键、文字份额优先和缺值规则，逐对象归属验证通过')
        from bonus_agent.adaptive_role_matrix import recipient_worked_examples
        worked=recipient_worked_examples(rules)
        def final_contract(v):
            contract(v,required=('rounding','rules','formula_bindings'),label='角色归属全局规则',owner='roster')
            result=deepcopy(combined);result.update(rounding=v['rounding'],rules=sorted(set(v['rules'])|set(scope['global_rules'])),formula_bindings=v['formula_bindings'],
                distribution_kind='roles',person_program_required=scope['person_program_required'],native_matrix={'scope':scope,'binding':binding,'recipient_sources':native_recipients,'unit_contract_version':'role_units_v1',
                    **({'existing_mapping_proof':deepcopy(self.state['adaptive_existing_roster_mapping_proof'])} if self.state.get('adaptive_existing_roster_mapping_proof') else {})},deferred_rules=deferred)
            if worked:result['worked_examples']=deepcopy(worked)
            return result
        explicit_rounding=infer_person_rounding(rules)
        if explicit_rounding is not None and not scope['person_program_required'] and not any(r.get('formula') and rid not in worked for rid,r in rules.items()):
            final={'rounding':explicit_rounding,'rules':scope['global_rules'],'formula_bindings':{}}
            result=final_contract(final);validate_full(result)
            program_receipt('roster',final,{'rounding_rule_sources':{k:rules[k]['quote'] for k in explicit_rounding['rules']},'roles':list(combined['roles']),'projects':len(basis['projects']),**({'actual_worked_examples':worked} if worked else {})},
                '原文明确人员累计舍入时点及位数，真实矩阵/名单覆盖和全对象双路径分配已经核验；仍需独立人员复核')
            return result
        final=self.ask('roster','roster',{'period':self.period,'roles':{rid:v['label'] for rid,v in combined['roles'].items()},
                  'global_rules':{rid:rules[rid] for rid in scope['global_rules']},'other_current_formula_rules':{rid:r for rid,r in rules.items() if r.get('formula') and rid not in scope['deferred'] and rid not in worked},
                  **({'actual_worked_examples':worked} if worked else {}),
                  'separate_event_rules':deferred,'person_program_required':scope['person_program_required']},
            '所有制度费率及人员名单已逐角色通过全对象验证。只绑定当前全局分配、人员累计舍入及明示金额公式。不要重新定义角色、费率或新增另期事件人员。actual_worked_examples中的原文明确示例已经由程序复算，不是本期金额公式，不要为示例数字建立formula_bindings。输出{"rounding":{"when":"after_sum/per_record/none","digits":整数,"rules":[实际舍入条款ID]},"rules":[全局规则ID],"formula_bindings":{实际公式绑定（若无明示公式则{}）}}。如原文明确分配金额乘角色率乘个人份额，公式目标settlement_contribution，符号分别用ref @alloc/@role_rate/@share。',lambda v:validate_full(final_contract(v)))
        return final_contract(final)

    def _compile_role_groups(self,basis,rules,units,datasets,fragment,validate_full,*,prepared=None):
        """Large role policies use bounded role-specific requests.

        The threshold is a context budget, not a limit on business roles.
        Shared policy stays explicit and the final validator evaluates the
        complete role set once, including its actual 100% coverage.
        """
        cat=self.catalog;saved=self.state['adaptive_basis_contract']
        def validate_outline(v):
            contract(v,required=('groups','global_rules','distribution_kind','person_program_required'),label='角色组计划',owner='roster')
            if v['distribution_kind'] not in ('roles','direct') or type(v['person_program_required']) is not bool or not isinstance(v['groups'],list) or not v['groups']:
                raise ProgramError('角色组计划不完整',owner='roster')
            ids=set();roles=set();covered=set(names(v['global_rules'],'全局/人员层规则','roster',nonempty=False))
            for g in v['groups']:
                contract(g,required=('id','roles','rules','purpose'),label='角色组',owner='roster')
                if not isinstance(g['id'],str) or not re.fullmatch(r'[A-Za-z0-9_\-]+',g['id']) or g['id'] in ids or not isinstance(g['roles'],dict) or not g['roles'] or set(g['roles'])&roles:
                    raise ProgramError('角色组ID/角色声明不唯一',owner='roster')
                ids.add(g['id']);roles.update(g['roles']);covered.update(names(g['rules'],'角色组规则','roster',nonempty=False))
            if covered!=set(rules):raise ProgramError(f'角色组遗漏或虚构条款 {sorted(set(rules)^covered)}',owner='roster',kind='coverage')
            if v['distribution_kind']=='direct' and len(roles)!=1:raise ProgramError('直接归属只允许一个归属角色',owner='roster')
        outline=self.ask('adaptive/roster/outline','roster',{'period':self.period,'obligations':_compact(rules),'data_contracts':_schema_summary(datasets),'project_keys':basis['key_fields']},
            '只将当前制度的实际角色规则分成小组，避免一个请求编制所有角色。按真实角色和相关费率表归组；共享名单缺值/人员汇总舍入/人员层计奖规则放global_rules。'
            '输出{"groups":[{"id":"英文唯一ID","roles":{"真实角色ID":"角色名"},"rules":[相关规则ID],"purpose":"角色用途"}],"global_rules":[共享及人员层条款ID],"distribution_kind":"direct/roles","person_program_required":true或false}。不得漏条款。',validate_outline,structure_only=True)
        combined={'roles':{},'parameters':{},'schedules':{},'formula_bindings':{}}
        for group in outline['groups']:
            group_rules={k:rules[k] for k in group['rules']}
            shared={k:rules[k] for k in outline['global_rules'] if rules[k]['kind']!='formula'}
            def validate(v,group=group):
                contract(v,required=('roles','parameters','schedules','formula_bindings'),label='局部角色合同',owner='roster')
                canonical_roster(v,self.period)
                if set(v['roles'])!=set(group['roles']):raise ProgramError('未按局部角色组的全部角色编制',owner='roster')
                params=deepcopy(fragment['parameters']);schedules=deepcopy(fragment['schedules']);roles=deepcopy(combined['roles'])
                for k,old in [('parameters',params),('schedules',schedules),('roles',roles)]:
                    _merge_map(old,combined[k] if k!='roles' else {},k,'roster');_merge_map(old,v[k],k,'roster')
                program,_,_,_,_=prepared if prepared is not None else replay_basis(cat,saved,self.period)
                program.inputs=compile_inputs(cat,datasets,params,schedules,period=self.period,owner='roster')
                program._index.clear();program._query_cache.clear()
                program.validate_roster({'roles':roles,'rounding':{'when':'none','digits':2,'rules':[]},'rules':[]})
                # Validate actual identities and shares before moving to a
                # different role. Do not demand the partial role group total
                # equal 100% until all groups have been compiled.
                for context,_ in program._contexts.values():
                    for role in v['roles'].values():
                        rate=program._num(program.eval(role['rate'],context))
                        if not 0<=rate<=1:raise ProgramError('本角色比例超出0至1',owner='roster')
                        program._recipients(role['recipients'],context)
            v=self.ask('adaptive/roster/role_group/'+group['id'],'roster',{'period':self.period,'group':group,
                        'project_keys':basis['key_fields'],'metric_ids':basis['metric_fields'],'data_contracts':_schema_summary(datasets),
                        'shared_rules':_compact(shared),'existing_parameters':list(fragment['parameters'])+list(combined['parameters']),
                        **_source_context(cat,units,group_rules)},
                '只编制本组真实角色，不修改其它角色、人员汇总或项目金额。'+EXPRESSION_HELP+
                '\n输出{"roles":{"组内角色ID":{"label":"角色名称","rate":比例表达式,"rules":[条款ID],"recipients":{"kind":"rows/columns","dataset":"已绑定名单","match":{"名单字段":项目键/指标表达式},"pairs":[{"name":"姓名字段","id":"可选ID","share":"可选份额字段"}],"where":可选筛选,"text_share":"可选优先文字比例列","missing_share":"single/equal/remaining_equal/error","default_share":仅single必填,"missing":"pending/error","duplicates":"error/identical/sum","pending_label":"待分配名称","rules":[条款ID]}}},"parameters":{},"schedules":{},"formula_bindings":{}}。无实名角色使用 recipients={"kind":"pending","label":"实际待分配类别","rules":[条款ID]}。',validate)
            for k in combined:_merge_map(combined[k],v[k],k,'roster')
        def assembled(v):
            contract(v,required=('rounding','rules','formula_bindings'),label='角色全局合同',owner='roster')
            result=deepcopy(combined);_merge_map(result['formula_bindings'],v['formula_bindings'],'公式绑定','roster')
            result.update(rounding=v['rounding'],rules=v['rules'],distribution_kind=outline['distribution_kind'],person_program_required=outline['person_program_required'])
            return result
        final=self.ask('roster','roster',{'period':self.period,'roles':{k:v['label'] for k,v in combined['roles'].items()},
            'global_rules':{k:rules[k] for k in outline['global_rules']},'distribution_kind':outline['distribution_kind'],'person_program_required':outline['person_program_required']},
            '所有角色组已逐组核验。本节点只确定归属/人员汇总舍入时点和全局资金规则；需要后续人员计奖层的规则保留给下一节点。输出{"rounding":{"when":"after_sum/per_record/none","digits":整数,"rules":[条款ID]},"rules":[全局条款ID],"formula_bindings":{全局明示公式绑定}}。不能重写角色。',lambda v:validate_full(assembled(v)))
        return assembled(final)

    def basis_review(self,basis):
        saved=self.state['adaptive_basis_contract'];parts=saved['parts']
        # All executed expressions/coverage are already audited per group;
        # the final reviewer receives contract composition and actual funding
        # examples, not an accumulation of model reasoning history.
        projects=list(basis['projects'].values())
        metrics={}
        for part in parts.values():metrics.update(part.get('metrics',{}))
        f=basis['funding'];todo=[f[k] for k in ('total','payable','alloc')]+list(f['destinations']);needed=set()
        while todo:
            mid=todo.pop()
            if mid in needed or mid not in metrics:continue
            needed.add(mid);todo.extend(_metric_refs(metrics[mid]['expr']))
        # Actual monetary extrema and every observed withholding pattern are
        # more informative than the first/last rows of a large ledger.
        limit=6;examples=[];seen=set()
        def take(p):
            if p and p['key'] not in seen and len(examples)<limit:examples.append(p);seen.add(p['key'])
        if len(projects)<=limit:
            for p in projects:take(p)
        elif projects:
            take(min(projects,key=lambda p:p['total']));take(max(projects,key=lambda p:p['total']))
            for dest in f['destinations']:take(next((p for p in projects if p['destinations'].get(dest)),None))
            take(next((p for p in projects if not any(p['destinations'].values())),None))
            take(min(projects,key=lambda p:p['alloc']));take(max(projects,key=lambda p:p['alloc']))
            groups={}
            for p in projects:
                feature=(p['total']<0,p['alloc']==0,tuple(sorted(k for k,v in p['destinations'].items() if v)))
                groups.setdefault(feature,p)
            for p in groups.values():take(p)
        # Shared metric column IDs avoid repeating long DAG references for
        # every example; sample values remain exact and ordered.
        example_ids=[mid for mid in metrics if mid in needed]
        aliases={mid:'m'+str(i+1) for i,mid in enumerate(example_ids)}
        def short_refs(expr):
            if isinstance(expr,dict):
                if set(expr)=={'ref'} and isinstance(expr['ref'],str) and expr['ref'] in aliases:return {'ref':aliases[expr['ref']]}
                return {k:short_refs(v) for k,v in expr.items()}
            if isinstance(expr,list):return [short_refs(v) for v in expr]
            return expr
        ranked=sorted(basis.get('indicator_confidence',{}).items(),key=lambda x:(x[1]['min_score'],x[0]))
        confidence=[]
        for i,(mid,info) in enumerate(ranked):
            item={'metric':aliases.get(mid,mid),'min_score':info['min_score'],'risk_projects':info['risk_projects']}
            if i<12 and info.get('examples'):
                x=info['examples'][0];item['example']={k:x[k] for k in ('project','score','reasons') if k in x}
            confidence.append(item)
        if len(projects)>limit and ranked:
            low=next((x for _,v in ranked for x in v.get('examples',[]) if x.get('project') in basis['projects']),None)
            if low and low['project'] not in seen:
                p=basis['projects'][low['project']]
                if len(examples)==limit:examples[-1]=p
                else:take(p)
        handoff=[{'quote':c['quote'],'meaning':c['meaning']} for u in saved['clause_proposals'].values() for c in u.get('clauses',[]) if c.get('phase')=='roster' and c.get('operation')=='assignment']
        file_index={};review_rules=compact_review_coverage(basis['rule_coverage'],source_files=file_index)
        from bonus_agent.adaptive_reference_evidence import current_policy_index_review,current_full_key_reference_consumption
        source_assertions=current_policy_index_review(basis.get('source_assertion_proofs',{}),basis['projects'],basis['rule_coverage'])
        consumption=current_full_key_reference_consumption(basis)
        for rid,proof in source_assertions.items():
            if proof.get('dispatch_semantics') and rid in review_rules:
                review_rules[rid]['actual_source_evidence']={k:proof[k] for k in ('entries','usage_pending','actual_dispatch','dispatch_semantics') if k in proof}
        return {'funding':basis['funding'],'totals':basis['totals'],'funding_sums':basis['sums'],
                'checks':compact_review_checks(basis['checks']),'rule_coverage':review_rules,'source_files':{v:k for k,v in file_index.items()},
                'metric_directory':{short:mid for mid,short in aliases.items()},
                'funding_expressions':{aliases[k]:{a:(short_refs(metrics[k][a]) if a=='expr' else metrics[k][a]) for a in ('label','expr','rules','owner','type') if a in metrics[k]} for k in example_ids},'actual_handoff_rules':handoff,
                'source_counts':{k:{'included':v['included'],'grain':v['grain'],'relationships':v.get('relationships',[]),
                    **({'actual_complete_key_consumption':consumption[k]} if k in consumption else {})} for k,v in basis['data_bindings'].items()},
                **({'actual_source_assertions':source_assertions} if source_assertions else {}),
                **({'actual_funding_reconciliation_proofs':basis['actual_funding_reconciliation_proofs']} if basis.get('actual_funding_reconciliation_proofs') else {}),
                **({'actual_shared_rounding_proof':basis['shared_rounding_proof']} if basis.get('shared_rounding_proof') else {}),
                **({'actual_report_record_count_proof':basis['report_count_proof']} if basis.get('report_count_proof') else {}),
                'confidence_priority':confidence,'example_metric_ids':[aliases[mid] for mid in example_ids],
                'review_scope':{'full_project_population_in_payload':len(examples)==len(projects),'total_projects':len(projects),'included_projects':len(examples),
                    'all_objects_program_checked':True,'actual_rule_count':len(basis['rule_coverage']),
                    'note':'完整原文、公式、全部对象、物理查表记录及可信度明细留在本地；这里只传资金图的完整指标值与代表项目。'},
                'project_examples':[{'key':p['key'],'key_values':p['key_values'],'metric_values':{aliases[mid]:p['metrics'][mid] for mid in example_ids},
                    'total':p['total'],'payable':p['payable'],'alloc':p['alloc'],'destinations':p['destinations'],
                    'round_delta':p['round_delta'],'source_rows':len(p.get('sources',[])),'source_examples':p.get('sources',[])[:2]} for p in examples]},(
            '独立核对当前资金图、实际规则和全量程序校验。metric_directory把资金图短ID还原为真实指标ID；source_files还原真实文件名。每个project_examples.metric_values是实际指标短ID到该项目值的具名字典，直接按键读取，严禁数位置或假定相邻值。example_metric_ids只列实际存在的指标ID。'
            'review_scope若不是全体，代表项目涵盖金额极值、暂扣及低可信度证据；不能把样本之和当全体。totals及funding_sums是所有实际对象的程序双路径复算。规则组件只列代表路径与真实总数，未省略任何实际规则ID或原文。不要按期望答案重选规则。'
            '若有actual_source_assertions，核查已验证的原件结构、计数与全局输入质量约束及验收重点；仅审核当前基础金额相关事项，人员相关验收重点留下一阶段。source_counts.included是实际加载的源记录数，不是实际参与核算的项目数；actual_complete_key_consumption由本期全部实际对象查询轨迹重建，区分真实完整键选中的参考记录和未选记录。不要仅以全期参考表的加载行数大于本期项目数或relationships为空，误判参考表额外行参与核算；真实范围反例须指出当前实际错误的查询键、实际选入的记录或金额。若无完整查询证据，仍需独立核对真实查询。若有actual_shared_rounding_proof，按其实际指标和原文核查舍入及其他扣款是否有原文授权。若有actual_report_record_count_proof，核查真实同一记录集合的原文及新生成COUNT查询，而非使用原SUM金额作为数量。'
            '制度索引actual_dispatch是合同声明的费率/参数路线，不是已执行对象。current_execution是全部当前对象的真实执行轨迹统计。只有all_project_traces_available为true时，observed_projects为0才证明该具体分类路线本批未执行；不以样本缺失推断未命中。不把仅未来可能发生且本批无任何计算影响的未决分支当作本批金额反例，可在reason记录未来需确认的真实条款；这不授权未来的新材料。当前实际命中的规则冲突仍必须核实或提问。若页面备注是争议来源，使用entries.related_original_rules所列真实原文ID及连续原文，不用索引条款ID替代页面备注，也不要猜测原生表格单元格。'
            'actual_funding_reconciliation_proofs是同一真实资金的不同原文表达，程序在全部符号分支证明相等并对全部主对象执行真实检查，不另增加支付或暂扣。'
            '优先核查confidence_priority中的低证据分指标、实际缺失或同值记录；低分本身不是算错，必须用实际规则证据裁决。'
            '输出{"status":"PASS","reason":"实际核验依据及为什么成立"}或{"status":"REVISE","owner":"scope_mapping/reference_mapping/project_policy/coefficient_policy/hold_policy","reason":"实际证据","counterexample":{"rule_id":"实际条款ID","quote":"实际连续原文","object":"真实项目或全局合同","target":"实际指标/字段","actual":"当前值","expected":"按原文正确值"},"repair_advice":{"cause":"根因","change":"具体修改方案","checks":["实际复验条件"]}}或questions。')

    def settlement_review(self,basis,settlement):
        by_project=defaultdict(list)
        for row in settlement['rows']:by_project[row['project']].append(row)
        chosen={}
        for k,rows in by_project.items():
            p=basis['projects'][k];feature=(p['alloc']<0,tuple(sorted((r['role_id'],r['destination']) for r in rows)),any(r['share']!=1 for r in rows))
            chosen.setdefault(feature,k)
        # Give the reviewer a genuinely complete small batch. For large
        # batches explicitly distinguish representative complete groups from
        # the whole population, which the deterministic engine checks in full.
        complete=len(by_project)<=12 and len(settlement['rows'])<=120
        selected=list(by_project) if complete else list(chosen.values())[:8]
        identity_rules={rid:{'quote':v['clause']['quote'],'source':v['clause']['source']} for rid,v in basis.get('rule_coverage',{}).items()
                        if re.search(r'姓名|重名|人员编号|员工编号|唯一身份|唯一编号|身份键|同名|关联键',v['clause']['quote'])}
        named=[r for r in settlement['people'] if r['destination']=='person'];same_names=defaultdict(list)
        for row in named:same_names[row['name']].append(row['id'])
        duplicate_names={name:ids for name,ids in same_names.items() if len(ids)>1}
        person_summary=[{k:r[k] for k in ('id','name','destination','raw','amount','attributed','entitled','destinations') if k in r} for r in settlement['people']]
        role_fields=('role_id','role','person_id','name','destination','role_rate','share','raw','source')
        payload={'funding':basis['funding'],'rounding':settlement['rounding'],**compact_settlement_review_sources(basis,settlement,identity_rules),'checks':compact_review_checks(settlement['checks']),
                 'global_settlement_totals':{k:settlement[k] for k in ('allocated','pending','residual') if k in settlement},
                 'recipient_amount_examples':person_summary if len(person_summary)<=40 else person_summary[:12],
                 'separate_event_rules':settlement.get('deferred_rules',[]),
                 **({'actual_supporting_source_dispositions':settlement['source_dispositions']} if settlement.get('source_dispositions') else {}),
                 'native_role_source_proof':compact_review_role_proof(settlement.get('native_role_proof')),
                 'role_row_fields':list(role_fields),
                 'complete_projects':[{'key':k,'alloc':basis['projects'][k]['alloc'],'rows':[{f:row.get(f) for f in role_fields} for row in by_project[k]]} for k in selected],
                 'review_scope':{'full_project_population_in_payload':complete,'total_projects':len(by_project),'included_projects':len(selected),'total_role_rows':len(settlement['rows']),
                                 'included_role_rows':sum(len(by_project[k]) for k in selected),'all_objects_program_checked':True,
                                 'note':'此处每个项目的行完整。若full_project_population_in_payload=false，仅提供代表性分组，不能用样本和解释全体总额。'},
                 'identity_source_rules':identity_rules,'identity_checks':{'named_people':len(named),'unique_ids':len({r['id'] for r in named}),'same_display_name_distinct_ids':duplicate_names,
                    'identity_key':(settlement.get('person_plan') or {}).get('identity_key'),'person_master':(settlement.get('person_plan') or {}).get('program',{}).get('population',{}).get('dataset')}}
        # Do not merge every earlier prompt into personnel review. Provide
        # only the actual approved handoff's source rules and money views so
        # a real upstream discrepancy can be reported and precisely routed.
        # compact_settlement_review_sources also registers the actual handoff
        # and identity rule files, not just the downstream roster files.
        if checklists:={rid:r for rid,r in basis.get('source_assertion_proofs',{}).items() if r['kind']=='acceptance_checklist'}:
            payload['actual_acceptance_checklist']=checklists
        if settlement.get('shared_rounding_proof'):
            payload['actual_shared_rounding_proof']={'approved_primary':basis['shared_rounding_proof'],'person':settlement['shared_rounding_proof']}
        if settlement.get('source_direct_attribution'):payload['actual_direct_attribution_proof']=settlement['source_direct_attribution']
        if settlement.get('source_primary_attribution'):payload['actual_primary_identity_handoff']=settlement['source_primary_attribution']
        if pair_review:=recipient_pair_projection_review_bundle(basis,settlement,payload['coverage']):payload['actual_recipient_source_pair_projections']=pair_review
        if settlement.get('recipient_worked_examples'):payload['actual_recipient_worked_examples']=settlement['recipient_worked_examples']
        payload['approved_project_amounts']=[{'key':k,**{f:basis['projects'][k][f] for f in ('total','payable','alloc','destinations') if f in basis['projects'][k]}} for k in selected]
        if personal:=settlement.get('person_basis'):
            examples={}
            for row in settlement['people']:
                if row['destination']!='person':continue
                feature=(row['attributed']==0,row['entitled']!=row['attributed'],row['amount']==0,row['amount']!=row['entitled'],tuple(sorted(k for k,v in row['destinations'].items() if v)))
                examples.setdefault(feature,row)
            spec=settlement.get('person_plan') or {};pm=(spec.get('program') or {}).get('metrics',{});pf=personal['funding']
            complete_formula_evidence=bool(pm and isinstance(personal.get('projects'),dict) and all(r.get('person_project') in personal['projects'] for r in named))
            if not complete_formula_evidence:pm={}
            actual_bindings=self.state.get('adaptive_roster_contract',{}).get('formula_bindings',{})
            # Preserve the real personal arithmetic and all source inputs
            # that determine entitlement/payment. A recipient summary of
            # output amounts alone cannot justify importing another person's
            # assessment factor or assuming that attributed==entitled.
            roots=([pf[k] for k in ('total','payable','alloc')]+list(pf['destinations'])+[spec['attributed_metric'],spec['name_metric']]) if complete_formula_evidence else []
            roots.extend(b['target'].removeprefix('person:') for b in actual_bindings.values() if isinstance(b.get('target'),str) and b['target'].startswith('person:'))
            needed=set();todo=roots
            while todo:
                mid=todo.pop()
                if mid in needed or mid not in pm:continue
                needed.add(mid);todo.extend(_metric_refs(pm[mid]['expr']))
            ids=[mid for mid in pm if mid in needed];aliases={mid:'p'+str(i+1) for i,mid in enumerate(ids)}
            def parameter_refs(expr):
                if isinstance(expr,dict):return ({expr['param']} if isinstance(expr.get('param'),str) else set()).union(*(parameter_refs(v) for v in expr.values()))
                if isinstance(expr,list):return set().union(*(parameter_refs(v) for v in expr))
                return set()
            used_parameters=set().union(*(parameter_refs(pm[mid]['expr']) for mid in ids))
            def short(expr):
                if isinstance(expr,dict):
                    if set(expr)=={'ref'} and expr['ref'] in aliases:return {'ref':aliases[expr['ref']]}
                    return {k:short(v) for k,v in expr.items()}
                if isinstance(expr,list):return [short(v) for v in expr]
                return expr
            max_full=40 if len(ids)<=24 else max(4,min(24,960//max(1,len(ids))))
            personal_rows=named if len(named)<=max_full else list(examples.values())[:min(12,max_full)]
            person_examples=[];trace_pool=personal.get('trace_pool',{})
            for r in personal_rows:
                project=personal['projects'][r['person_project']] if complete_formula_evidence else {};sources=[]
                for mid in ids:
                    for t in project.get('traces',{}).get(mid,[]):
                        if t.get('kind')!='query_ref' or t.get('id') not in trace_pool:continue
                        q=trace_pool[t['id']];items=q.get('items',[])
                        sources.append({'metric':aliases[mid],'dataset':q.get('dataset'),'selected':q.get('selected'),'result':q.get('result'),
                            'actual_source_examples':[{k:(dict(list(item[k].items())[:8]) if k in ('cells','fields') and isinstance(item[k],dict) else item[k])
                                for k in ('source','value','cells','fields') if k in item} for item in items[:2]]})
                person_examples.append({**{k:r[k] for k in ('id','name','destination','raw','amount','attributed','entitled','destinations') if k in r},
                    'metric_values':{aliases[mid]:project['metrics'][mid] for mid in ids},'actual_source_rows':project.get('sources',[])[:2],
                    'actual_query_evidence':sources[:12]})
            payload.update(personal_funding=personal['funding'],personal_examples=person_examples,funding_bridge=settlement['funding_bridge'],
                personal_metric_directory={alias:mid for mid,alias in aliases.items()},personal_metric_ids=[aliases[mid] for mid in ids],
                personal_expressions={aliases[mid]:{k:short(pm[mid][k]) if k=='expr' else pm[mid][k] for k in ('label','expr','rules','type') if k in pm[mid]} for mid in ids},
                personal_parameter_evidence={k:v for k,v in personal.get('parameter_evidence',{}).items() if k in used_parameters})
            payload['review_scope'].update(full_person_population_in_payload=len(personal_rows)==len(named),total_people=len(named),included_people=len(personal_rows))
            if not complete_formula_evidence:payload['review_scope']['person_formula_evidence_complete']=False
        pair_note=('当前如有actual_recipient_source_pair_projections，它是仅补充以前遗漏相邻份额列的实际读取，绝不是全部角色名单。核对complete_recipient_projection_context（或完整bundle.complete_context）内既有与补齐的全部真实角色、逐项目覆盖、实际姓名与份额字段及明确缺值规则；不能把补充列数量或非空份额单元格数误当作角色数量/成功匹配项目数。若原文明确空值100%或待分配，需按该实际原文核对，不能要求全部比例单元格非空。明确区分actual_unique_input_source_proof的真实输入行及完整项目键唯一匹配，与actual_contribution_grain_proof的引擎生成贡献记录：真实一个项目角色的一条名单输入可生成实名份额和未分配余量两条不同记录，或多人实名记录；这不是输入重复。核对实际项目分组例子的各去向、person_id与share、每组份额完整闭合；不要以贡献记录数大于项目数就要求去重、合并或重算已核验金额。只有发现具体真实项目/角色的实际源值、归属或金额违反真实规则才提出反例，不使用局部材料摘要推断完整名册缺失。' if 'actual_recipient_source_pair_projections' in payload else '')
        return payload,(
            '独立核对实际角色比例、名单唯一身份、所有分配去向及舍入。complete_projects.rows的每行是role_id、person_id、role_rate、share、raw等显式具名字段的真实映射；role_row_fields仅列实际字段名，绝不是数组下标。source_files还原真实文件名。先看review_scope，若全体标志为false，complete_projects是有明确采样范围的完整项目例子，不可把样本之和与全体总额比较；程序已逐对象精确复核。若全体标志为true，逐项核对全部项目。'
            '必须按identity_source_rules实际原文和identity_checks的人员身份字段核对；若原文允许姓名重名，则同名但不同唯一编号的人员不是冲突，不能合并。每项目只归一人是按该项目的实际身份数判断，不是要求不同员工的姓名不同。若有actual_primary_identity_handoff，按实际物理姓名和唯一人员编号证明核算对象的已确认最终实发直接归本人，不再添加个人份额列或第二次人员计奖。'
            '若审核涉及已确认上游部门、地区或项目类别的制度索引，actual_dispatch是声明路线，current_execution才是全体本期项目的真实命中。仅当all_project_traces_available=true且observed_projects=0才证明本批未触发；不因可能的未来老项目等条件撤销本批已确认金额，也不把未触发分支当未来授权。实际命中且有原文冲突时，引用entries.related_original_rules中的真实条款ID、连续原文、实际命中的对象和责任节点核对或提出具体业务问题，不用索引条款代替页面备注。'
            '若有独立人员核算层，基础归属不是应得或最终实发；personal_metric_directory还原人员实际指标短ID，每个人的metric_values按具名ID读取实际值；personal_metric_ids仅列实际ID。actual_query_evidence给出本人的实际源值、坐标及查询结果。按该员工真实计奖系数及原文公式核验，绝不能用其他人的系数或假设系数为1。若要否定已双路径核对的字面公式结果，须说明哪个实际输入、关联、独立口径或原文绑定有错误，并指向那个真实字段/合同，而非将上游归属金额当最终应得。核对人员全集、汇总、计奖调整、实际抵扣及全过程资金去向。若有native_role_source_proof，重点独立核查物理制度表的类别列/条件分支、实际项目类别路由及同角色姓名与相邻份额字段；制度角色率和个人份额绝不可互换。核对separate_event_rules的实际条件证据；另期释放、赔付或单独决策政策不因存在文字就创造本期份额。若当前材料明确触发则给出实际来源反例。'
            '若有actual_acceptance_checklist或actual_shared_rounding_proof，必须核对当前人员相关验收事项及两层实际舍入，任何其他扣款均须有真实原文授权；不得将单纯展示或检查说明当新的计算规则。若有actual_recipient_worked_examples，核查写明的示例只证明共用金额乘积算子，真实本期金额仍来自实际已审批项目、真实角色表及名单份额，不能把示例数值原样用于本期。'
            +pair_note+'输出{"status":"PASS","reason":"具体来源、核验依据及为什么成立"}或{"status":"REVISE","owner":"roster（或以实际前置原文/合同反例证明的责任节点）","reason":"实际错误","counterexample":{"rule_id":"实际提供的条款ID","quote":"实际连续原文","object":"有错的实际项目或人员编号","target":"确有错误的指标/字段","actual":"当前事实","expected":"按原文正确事实"},"repair_advice":{"cause":"根因","change":"具体修改方案","checks":["实际复验条件"]}}或questions。')

    def build_report(self,basis,settlement,obligations,*,program=None):
        from bonus_agent.adaptive_export import default_layout,validate_layout,verify_explicit_output_fields
        from bonus_agent.adaptive_report_layout import report_plan,normalize_aliases,build_report_layout,alias_norm,verified_alias_review_fields
        from bonus_agent.adaptive_record_detail import record_output_rules,ordinary_output_rules,record_profiles,build_record_details,missing_record_query_error
        from bonus_agent.adaptive_outcome import requested_outcome_fields,build_outcome_explanations
        from bonus_agent.adaptive_report_contract import (derive_report_requirements,enforce_report_requirements,report_context)
        rules=_clauses_for(obligations,'export');saved=self.state['adaptive_basis_contract']
        self.record_details=None;self.outcome_details=None;self.source_projections={};self.state.pop('adaptive_record_detail_proof',None);self.state.pop('adaptive_outcome_proof',None);record_specs=[]
        if not rules:
            layout=default_layout();metrics,scope=report_context(self.state)
            layout['report_requirements']=derive_report_requirements(obligations,basis,settlement,metrics,scope,self.period)
            self.state['adaptive_output_contract']=layout;self.state['adaptive_output_coverage']={};return layout
        record_rules=record_output_rules(rules)
        if record_rules:
            if program is None:raise ProgramError('实际逐条记录输出要求缺少当前已核算计算上下文，不能由报表模型另算或伪造',owner='export',kind='coverage',rules=list(record_rules),details={'failure_code':'record_detail_missing_query'})
            profiles,required,_=record_profiles(program,record_rules);verified={}
            if required:
                for ds,rs in required.items():
                    if not profiles[ds]['queries']:raise missing_record_query_error(ds,rs,profiles[ds],obligations)
            # The request is limited to source relations involved in actual
            # record obligations. No prior conversation or reference amounts.
            candidates={ds:p for ds,p in profiles.items() if ds in required} if required and set().union(*(set(rs) for rs in required.values()))==set(record_rules) else profiles
            source_ids={rid for p in candidates.values() for q in p['queries'] for rid in q.get('rule_ids',[])}
            def valid_record_views(v):
                contract(v,required=('views',),label='逐条记录输出合同',owner='export')
                prior_anchors={}
                if isinstance(v['views'],list):
                    for item in v['views']:
                        if isinstance(item,dict) and isinstance(item.get('id'),str):
                            prior_anchors[item['id']]=deepcopy(item.get('anchor'))
                        if isinstance(item,dict) and isinstance(item.get('dataset'),str) and isinstance(item.get('rules'),list) and all(isinstance(x,str) for x in item['rules']):
                            # The actual same source table may repeat the
                            # rule in its native row and transcribed block.
                            # Attach those real source IDs, not guessed flags.
                            item['rules']=list(dict.fromkeys(item['rules']+required.get(item['dataset'],[])))
                digest=fingerprint(v)
                if digest not in verified:
                    actual=build_record_details(program,basis,v['views'],record_rules,catalog=self.catalog)
                    corrected=[{'view':item['id'],'before':prior_anchors.get(item['id']),'after':item['anchor']}
                               for item in v['views'] if prior_anchors.get(item['id'])!=item['anchor']]
                    if corrected:
                        self.event('adaptive/export/record_anchor_normalization',True,{'corrections':corrected,
                            'reason':'纯数据合法性检查的记录范围与实际计奖记录范围不同，改为与真实资金依赖的物理记录集合一致的已执行查询；未修改金额或新增计算规则。'})
                    verified.clear();verified[fingerprint(v)]=actual
            reply=self.ask('adaptive/export/record_views','export',{'rules':record_rules,'datasets':candidates,'mandatory_physical_source_rules':required,
                    'actual_calculation_rules':{rid:obligations[rid] for rid in sorted(source_ids) if rid in obligations},
                    'instruction':'此节点基于已经核算的实际查询，生成所有物理源记录，包括未计入的记录；金额及标记由程序复算。'},
                '只绑定逐条记录输出的真实数据集、实际唯一记录字段和已执行计算查询，不编制任何新公式或标记。mandatory_physical_source_rules中的每个实际记录集都必须覆盖。'
                'queries列出实际上层指标、关联match、where、求值及真实子表达式components，funding_dependency表示该指标确为资金计算依赖。选择与原文有效记录定义及实际计奖物理记录范围一致的anchor.query；优先使用真实资金依赖下的有效记录计数或筛选查询。不要把状态合法性、错误行数等纯诊断检查当成计入条件。如果实际金额依赖的不同查询有不同记录范围，应按原文明确实际视图范围，不猜选一个。mode="selected"表示实际查询使用的每一行计入（即使行金额为0），mode="one_value"只用于真实逐行0/1求和标记。'
                'columns将实际行指标的名称绑定到同一记录集真实query与component ID；value为该实际行的完整查询值，其他component是已有表达式子项，未执行分支程序留空。程序会自动保留原始全部绑定字段、真实所有物理行、所属实际主对象、是否计入、实际排除原因、各同粒度查询实际行贡献和精确复算回执。不从汇总金额反推单条结果。'
                '输出{"views":[{"id":"唯一英文ID","label":"实际明细名称","dataset":"已绑定数据集ID","record_keys":["真实记录唯一字段"],"anchor":{"query":"实际查询ID","mode":"selected/one_value"},"columns":[{"label":"真实行指标名称","query":"实际查询ID","component":"value或实际子表达式ID"}],"rules":[实际逐条输出规则ID]}]}。',valid_record_views)
            record_specs=deepcopy(reply['views']);self.record_details=verified.get(fingerprint(reply)) or build_record_details(program,basis,record_specs,record_rules,catalog=self.catalog)
            self.state['adaptive_record_detail_proof']={'digest':self.record_details['digest'],'contract_digest':self.record_details['contract_digest'],
                'views':[{'id':v['id'],'dataset':v['dataset'],'label':v['label'],'physical_records':v['checks']['physical_records'],'included':v['checks']['included'],'row_digest':v['checks']['row_digest']} for v in self.record_details['views']]}
        layout_rules=ordinary_output_rules(rules,record_rules)
        outcome_fields=requested_outcome_fields(layout_rules) if basis.get('primary_grain_proof') else []
        if outcome_fields:
            self.outcome_details=build_outcome_explanations(program,basis,outcome_fields)
            self.state['adaptive_outcome_proof']={'digest':self.outcome_details['digest'],'fields':outcome_fields,'objects':len(self.outcome_details['rows'])}
        fragment=_empty_fragment()
        fragment['metrics'].update(saved['parts'].get('source_attributes',{}).get('metrics',{}))
        for phase in METRIC_PHASES:_merge_fragment(fragment,saved['parts'][phase],phase)
        _merge_map(fragment['metrics'],saved['parts'].get('source_condition_projections',{}).get('metrics',{}),'已核验原件名单分类布尔条件','export')
        _merge_map(fragment['metrics'],saved['parts'].get('report_metrics',{}).get('metrics',{}),'已核验输出记录数','export')
        personal=settlement.get('person_basis') or {};person_plan=settlement.get('person_plan') or {};pm=person_plan.get('program',{}).get('metrics',{});pk=personal.get('key_fields',[])
        parameter_ids={**fragment['parameters'],**self.state['adaptive_roster_contract'].get('parameters',{})}
        requirements=derive_report_requirements(obligations,basis,settlement,fragment['metrics'],saved['parts']['scope_mapping'],self.period,program=program,catalog=self.catalog,projection_values=self.source_projections)
        def record_report_repairs(changes):
            if changes:self.event('adaptive/export/semantic_normalization',True,{'corrections':changes,
                'reason':'根据原输出列清单与已核验的实际指标及资金阶段关系修正报表绑定；不改变项目或人员金额。'})
        def validate(v):
            if not isinstance(v,dict) or not isinstance(v.get('columns'),list):raise ProgramError('报表字段定义必须为包含columns列表的对象',owner='export')
            if record_specs:
                if v.get('record_views') not in (None,record_specs):raise ProgramError('已核验逐条记录合同不能由汇总报表节点更改',owner='export',kind='coverage')
                v['record_views']=deepcopy(record_specs)
            if outcome_fields:
                for field in outcome_fields:
                    c=next((c for cols in (v['columns'],v.get('person_columns') if isinstance(v.get('person_columns'),list) else []) for c in cols if isinstance(c,dict) and c.get('label')==field['label']),None)
                    if c is None:
                        v['columns'].append({'label':field['label'],'source':{'explanation':'primary_outcome'},'rules':field['rules']})
                    else:
                        if not isinstance(c.get('rules',[]),list):raise ProgramError('实际结果说明的规则引用必须是列表',owner='export')
                        c['source']={'explanation':'primary_outcome'};c['rules']=list(dict.fromkeys(c.get('rules',[])+field['rules']))
            # Proof is always generated by the program, never supplied by a
            # model. Both fast aliases and general layouts use the same gate.
            v.pop('report_requirements',None)
            projections=requirements.get('source_projections',[])
            validate_layout(v,basis,settlement,self.record_details,self.outcome_details,source_projections=projections)
            record_report_repairs(enforce_report_requirements(v,basis,settlement,requirements,fragment['metrics'],repair=True))
            validate_layout(v,basis,settlement,self.record_details,self.outcome_details,source_projections=projections)
            verify_explicit_output_fields(v,basis,settlement,obligations)
            coverage(obligations,{'export':v},phases=['export'],formula_bindings=v['formula_bindings'],metrics=fragment['metrics'],
                     parameters=parameter_ids,keys=basis['key_fields'],person_metrics=pm,person_keys=pk)
        if not layout_rules:
            layout=default_layout();validate(layout);self.state['adaptive_output_contract']=layout
            self.state['adaptive_output_coverage']=coverage(obligations,{'export':layout},phases=['export'],formula_bindings=layout['formula_bindings'],metrics=fragment['metrics'],parameters=parameter_ids,keys=basis['key_fields'],person_metrics=pm,person_keys=pk)
            return layout
        if plan:=report_plan(layout_rules,direct_primary=bool(basis.get('primary_grain_proof')),automatic_labels=[f['label'] for f in outcome_fields],
                             verified_displays=requirements.get('display_subexpressions',[])+requirements.get('source_projections',[])):
            readonly_aliases=verified_alias_review_fields(plan,basis,requirements)
            fixed_alias_labels={v['path'][1] for v in readonly_aliases}
            editable_columns=[x for x in plan['base'] if x['label'] not in fixed_alias_labels]
            requested={alias_norm(x['label']):x['label'] for x in editable_columns};suggestions={}
            # Prior genuine model layout proposals can suggest display aliases.
            # They are not accepted outputs, and no role amount is taken from
            # those proposals. The new scoped reviewer checks just these names.
            for ev in reversed(self.state.get('candidate_archive',[])+self.state.get('events',[])):
                if ev.get('node')!='adaptive/export/layout/解析' or not isinstance(ev.get('result'),dict):continue
                for col in ev['result'].get('columns',[]):
                    label=requested.get(alias_norm(col.get('label','')));source=col.get('source')
                    if label and isinstance(source,dict) and len(source)==1:
                        kind,ident=next(iter(source.items()))
                        if (kind=='key' and ident in basis['key_fields']) or (kind=='ref' and ident in basis['metric_fields']):suggestions.setdefault(label,source)
            def scoped_layout(v):
                repairs=[]
                aliases=normalize_aliases(v,plan,basis,requirements=requirements,repairs=repairs)
                record_report_repairs(repairs)
                return build_report_layout(plan,layout_rules,aliases,basis,settlement)
            def valid_aliases(v):validate(scoped_layout(v))
            archived_aliases=revalidated_case_draft(self.state,'adaptive/export/column_aliases','export',valid_aliases)
            column_rules={v['rule'] for v in plan['columns']}
            reply=self.ask('adaptive/export/column_aliases','export',{'requested_columns':editable_columns,'all_actual_base_columns':plan['base'],'project_keys':basis['key_fields'],
                    'available_metrics':basis['metric_fields'],'actual_funding':basis['funding'],'previous_actual_model_suggestions':suggestions,
                    'actual_report_requirements':requirements,
                    'program_bound_aliases':{x['path'][1]:x['source'] for x in readonly_aliases},
                    'actual_non_column_report_rules':{rid:r['quote'] for rid,r in layout_rules.items() if rid not in column_rules},
                    'display_only_formulas':plan['derived'],'project_identity_columns':plan['identity'],
                    **({'verified_calculation_displays':plan['verified_displays']} if plan.get('verified_displays') else {}),
                    **({'actual_outcome_columns':outcome_fields} if outcome_fields else {}),
                    'automatic_sections':{'roles':list(self.state['adaptive_roster_contract']['roles']),'real_role_rows':len(settlement['rows']),
                        'named_and_pending_recipients':len(settlement['people']),'per_project_role_total_check':True}},
                '只把requested_columns中的真实基础展示名称逐项绑定到已计算的项目key或ref；只输出{"aliases":{"真实要求列名":{"key":"实际项目键"}或{"ref":"实际指标ID"}}}。project_keys为实际key值清单；available_metrics是实际ref ID到描述的字典，即使指标是文本、日期或布尔值也仍使用ref及完整字典键，不能将描述或简称当作新项目键。'
                'display_only_formulas由程序从原文及已核验数据生成，不要求模型创建指标。verified_calculation_displays中的display为已证明报表表达式，projection为真实入选源行的唯一原始属性，两者由程序生成且均不进入aliases；program_bound_aliases是source为已有key/ref的实际已证明绑定（包括可能已经是算完的中间余额），程序将其保留在完整aliases执行合同，模型可以省略。两者都已证明来源，但执行表示不同，不得把已有ref误当display或删除该列。project_identity_columns直接引用实际项目编号。actual_outcome_columns的原因来自实际已执行的资金公式分支、约束和舍入，由程序生成，不编造解释或别名。角色人名、角色金额及实名/待分配汇总、末列资金核对已由实际结算和导出器自动生成，不是缺字段，不要返回它们或虚构人员指标。'
                'actual_non_column_report_rules是原文的汇总、审计或章节要求，校验程序自动生成的实际汇总与追溯是否覆盖它们，不把这些句子拆成列。核对实际资金去向与原文语义，区别项目毛额、暂扣后余额、实际可分配和真实冻结/欠款金额。不要变更计算或重复输出规则ID、公式、章节、missing_fields。',valid_aliases,
                archive_epoch='report-aliases-v3:'+fingerprint({'plan':plan,'keys':basis['key_fields'],'metrics':basis['metric_fields'],'requirements':requirements}),
                **({'review_readonly_fields':readonly_aliases,
                    'review_instructions':'独立核验真正需要模型绑定的requested_columns及其实际源指标。program_owned_candidate_fields及program_bound_aliases表示原文与已批准实际计算图证明的已有key/ref字段，已保留在完整输出合同；editable_candidate可能隐藏这些值。它们不是source为display的报表专用计算表达式，不能要求删除或重复编制。所有真实输出列仍需保留；若已证明列的实际原文或资金阶段有具体矛盾，指出该真实原文和实际表达式反例，不用对只读别名提交补丁。'} if readonly_aliases else {}),
                **({'case_archive_draft':archived_aliases} if archived_aliases else {}))
            layout=scoped_layout(reply);validate(layout)
            self.state['adaptive_output_contract']=layout
            self.state['adaptive_output_coverage']=coverage(obligations,{'export':layout},phases=['export'],formula_bindings=layout['formula_bindings'],
                metrics=fragment['metrics'],parameters=parameter_ids,keys=basis['key_fields'],person_metrics=pm,person_keys=pk)
            return layout
        layout=self.ask('adaptive/export/layout','export',{'rules':layout_rules,'project_keys':basis['key_fields'],'available_metrics':basis['metric_fields'],
                'funding':basis['funding'],'roles':{k:v['label'] for k,v in self.state['adaptive_roster_contract']['roles'].items()},
                'actual_report_requirements':requirements,
                'person_keys':pk,'person_metrics':personal.get('metric_fields',{}),'person_funding':personal.get('funding'),
                **({'actual_record_views_already_verified':self.state['adaptive_record_detail_proof']['views']} if record_specs else {}),
                **({'actual_outcome_columns':outcome_fields} if outcome_fields else {})},
            '仅根据输出要求安排已经计算的表格，不改变规则或金额。全部项目键、所有已编制指标、实际角色明细及实名/待分配汇总都会保留。actual_report_requirements.display_subexpressions和source_projections是已证明且由程序自动生成的只读中间指标或原始字段，不需要另行绑定，不能把金额、系数当作币种、汇率或比例。'
            '为本次要求的列名称、顺序和分组指定实际来源；不要新造金额列。若已提供actual_record_views_already_verified，逐条实际物理记录明细已由独立节点处理，本节点不将其记录编号、标记或行内计算值误作项目/人员汇总字段。actual_outcome_columns的实际结果原因也由已执行公式生成，不需要再次编制。输出{"columns":[{"label":"报表字段名","source":{"ref":"真实指标ID"}或{"key":"真实项目键"},"rules":[对应输出条款ID]}],"sections":{"project/summary/roles/parameters/trace/coverage/approvals":{"rules":[对应输出条款ID]}},"groups":[{"label":"分组名","layer":"project或person","by":[{"key":"本层实际键"}或{"ref":"本层实际指标ID"}],"metrics":[本层汇总数值指标ID],"rules":[条款ID]}],"rules":[全局输出条款ID],"formula_bindings":{明示输出公式条款ID:{"target":"相同的已计算指标ID","symbols":{...}}}}。分组的键和指标必须来自同一实际计算层，不跨层混用。'
            '按要求增加project_totals:[{"metric":"实际项目金额指标ID","label":"汇总名称","rules":[条款ID]}]。如有独立人员层，可增加person_columns（同columns格式但引用实际person_keys/person_metrics）、person_totals（同project_totals格式但引用实际人员指标）、sections.person。需要汇总各金额列时，涵盖两层实际金额列，不把费率、比例、系数或编号当成金额加总。人员层公式目标用person:指标ID。明确输出要求无法由现有指标满足时，给出具体缺失字段及应返回补充的责任节点。',validate)
        validate(layout);self.state['adaptive_output_contract']=layout
        self.state['adaptive_output_coverage']=coverage(obligations,{'export':layout},phases=['export'],formula_bindings=layout['formula_bindings'],
             metrics=fragment['metrics'],parameters=parameter_ids,keys=basis['key_fields'],person_metrics=pm,person_keys=pk)
        return layout
