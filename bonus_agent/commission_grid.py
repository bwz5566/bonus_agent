"""Source driven monthly sales ledger for the four-key commission scheme.

No plan or amounts are imported from completed cases. Selection is structural:
one supported physical role per input, complete month coverage, and a separate
business review of the evidence. Other structures use the adaptive compiler.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import copy, deepcopy
from decimal import Decimal as D, localcontext
import re

from openpyxl.utils import get_column_letter as column
from bonus_agent.commission_sources import month, string, population, pivot_label
from bonus_agent.commission_calculation import (ROLES, KEY, SCOPE_FIELDS, REF_FIELDS, _business_family,
    compile_project_policy, compile_coefficient_policy, compile_hold_policy, compile_roster,
    calculate_basis, calculate_settlement)
from bonus_agent.commission_revision import period_months
from bonus_agent.recovery import fingerprint
from bonus_agent.source_months import month_heading
from bonus_core.engine.commission import rounded, ZERO
from bonus_core.engine.intervals import parse_interval, ordered_intervals

VERSION = 'monthly-commission-grid/1'


class Unsupported(ValueError):
    """Return to the general compiler when the evidence does not fit this scheme."""


class SourceOutsideGrid(Unsupported):
    """A different draft cannot supply missing or conflicting source evidence."""


def require(test, detail):
    if not test:
        raise Unsupported(detail)


def one(values, label):
    values = list(values)
    require(len(values) == 1, f'{label}需要唯一来源，当前有{len(values)}个')
    return values[0]


def norm(x):
    return re.sub(r'\s+', '', string(x)).replace('（', '(').replace('）', ')').casefold()


def header_row(sheet):
    """Skip a blank prefix or a single title, never an ambiguous data section."""
    title_seen = False
    for n, row in enumerate(sheet.rows, 1):
        values = [v for v in row if v is not None and str(v).strip()]
        if not values:
            continue
        if (not title_seen and len(values)==1 and isinstance(values[0],str)
                and re.search(r'表|清单|明细|名单|预算|数据',values[0])
                and not re.search(r'剔除|不计|例外|合计|封顶|条件|备注|规则|仅限',values[0])):
            title_seen = True
            continue
        return n
    return 1


def heads(sheet):
    return [norm(v) for v in sheet.rows[header_row(sheet)-1]] if sheet.rows else []


def cols(headers, *labels):
    names = {norm(label) for label in labels}
    return [column(i) for i,v in enumerate(headers, 1) if v in names]


ALIASES = {
    'month': ('月份', '日期', '销售月份', '年月'), 'code': ('客户编码', '客户代码'),
    'customer': ('客户简称2', '客户简称'), 'product': ('产品型号',), 'region': ('区域', '销售区域'),
    'currency': ('结算币别', '结算币', '币种'), 'fx': ('汇率',), 'series': ('产品系列',),
    'amount': ('销售金额(本位币)', '销售金额'), 'first_date': ('首发日期', '首次出货日期'),
    'margin': ('毛利率',), 'status': ('未回款', '欠款状态'), 'exclude': ('判断', '剔除')
}


def matches(headers, fields):
    return all(cols(headers, *ALIASES[key]) for key in fields)


def bind(s, fields, **aliases):
    h = heads(s)
    mapping = {}
    for key in fields:
        candidates = cols(h, *aliases.get(key, ALIASES.get(key, ())))
        if key == 'customer' and cols(h, '客户简称2'):
            candidates = cols(h, '客户简称2')
        mapping[key] = one(candidates, s.file + '/' + s.name + ' ' + key)
    return {'sheet':s.id, 'header_row':header_row(s), 'columns':mapping}


def unique_rows(catalog, predicate, label):
    return one((s for s in catalog.sheets.values() if predicate(heads(s))), label)


def budget_source(catalog, kind, periods):
    key = 'region' if kind == 'region_budget' else 'customer'
    keys = ('区域', '销售区域') if key == 'region' else ('客户名称', '客户简称2')
    def candidate(h):
        return (len(cols(h,*keys)) == 1 and not cols(h,'产品型号','物料编号','业务员')
                and (cols(h,'预算收入','预算额','预算金额') or any(month_heading(v) for v in h)))
    s = unique_rows(catalog, candidate, kind)
    h = heads(s)
    if cols(h, *ALIASES['month']):
        spec = bind(s, (key,'month','amount'), **{key:keys, 'amount':('预算收入','预算额','预算金额')})
        return {p:deepcopy(spec) for p in periods}
    require(len({p[:4] for p in periods}) == 1, '跨年宽表需要明确年份')
    result = {}
    for p in periods:
        options = []
        for i,title in enumerate(h, 1):
            parsed = month_heading(title)
            if parsed and parsed.value(p) == p:
                options.append(column(i))
        spec = bind(s, (key,), **{key:keys})
        spec['columns']['amount'] = one(options, s.file + ' ' + p + ' 预算列')
        result[p] = spec
    return result


def source_index(catalog, period):
    periods = list(period_months(period))
    require(periods and len({p[:4] for p in periods})==1, '按单个会计年度处理')
    launch = unique_rows(catalog, lambda h: matches(h,SCOPE_FIELDS['launch']) and not cols(h,'区域','本次出货时间'), '项目首发')
    margin = unique_rows(catalog, lambda h: matches(h,SCOPE_FIELDS['gross']), '项目毛利')
    unpaid = unique_rows(catalog, lambda h: matches(h,SCOPE_FIELDS['unpaid']) and not cols(h,'订单号','物料编号'), '冻结清单')
    roster = unique_rows(catalog, lambda h: matches(h,KEY) and cols(h,'角色分配比例') and cols(h,'销售负责人','销售执行人'), '分配名单')
    stock = unique_rows(catalog, lambda h: cols(h,'客户简称','客户简称2') and cols(h,'求和项:金额','呆滞库存金额','库存金额'), '库存')
    overdue = unique_rows(catalog, lambda h: cols(h,'客户简称','客户简称2') and cols(h,'到期欠款金额(RMB)','逾期应收款金额','到期欠款金额'), '逾期')
    refs = {'stock':bind(stock,REF_FIELDS['stock'],amount=('求和项:金额','呆滞库存金额','库存金额')),
            'overdue':bind(overdue,REF_FIELDS['overdue'],amount=('到期欠款金额(RMB)','逾期应收款金额','到期欠款金额'))}
    for s in (stock,overdue):
        require(not cols(heads(s), *ALIASES['month']), '库存或逾期带有单独月份，需要核验快照适用范围')
    for key in ('region_budget','customer_budget'):
        refs[key] = budget_source(catalog, key, periods)
    sales = []
    for s in catalog.sheets.values():
        h = heads(s)
        if not matches(h,SCOPE_FIELDS['sales']) or not cols(h,'订单号','物料编号'):
            continue
        item = bind(s, tuple(k for k in SCOPE_FIELDS['sales'] if k!='customer')+('exclude',))
        candidates = cols(h,'客户简称2') or cols(h,'客户简称')
        require(bool(candidates), '销售单缺少客户简称')
        item['customer_choices'] = candidates
        sales.append(item)
    require(sales, '缺少本期销售明细')
    history = [s for s in catalog.sheets.values() if cols(heads(s),'客户简称2') and
               cols(heads(s),'本次出货时间') and cols(heads(s),'求和项:销售金额(本位币)')]
    if periods[0][4:] != '01':
        refs['history'] = bind(one(history, '年初至本月的历史出货'),REF_FIELDS['history'],amount=('求和项:销售金额(本位币)',))
    source = {'sales':sales, 'launch':bind(launch,SCOPE_FIELDS['launch']), 'gross':bind(margin,SCOPE_FIELDS['gross']),
              'unpaid':bind(unpaid,SCOPE_FIELDS['unpaid'])}
    return {'periods':periods, 'source':source, 'references':refs, 'roster':bind(roster,KEY)}


def rule(catalog, *patterns):
    for pattern in patterns:
        for uid,r in catalog.blocks.items():
            if re.search(pattern, r['text']):
                return {'id':uid, 'quote':r['text']}
    raise SourceOutsideGrid('按月计算未找到能直接核对的原文，需要按本期材料重新编制。查找条件为 ' + patterns[0])


def source_text(catalog):
    return '\n'.join(b['text'] for b in catalog.blocks.values())


def split_roster_answers(catalog, state=None):
    """Separate scoped personnel decisions from project evidence, never the source files.

    The general compiler must still see the original catalogue on fallback.
    A free-form correction, cross-stage change or unverified answer is not
    authority to keep a previous calculation. The owner and scope must agree
    with the current question and its attached authority on replay as well.
    """
    scope=getattr(catalog,'quality_scope',None)
    questions=getattr(catalog,'quality_questions',())
    if state is None:
        state={'question_scope':scope,'questions':questions}
    records={q.get('id'):q for q in questions}
    answers={}
    for q in state.get('questions',()):
        if not q.get('answer') or q.get('withdrawn') or q.get('decision_type')=='source_quality':
            continue
        if any(e.get('image_digest') for e in q.get('evidence',()) if isinstance(e,dict)):
            continue
        qid=q.get('id')
        require(bool(qid) and qid not in answers and records.get(qid)==q and scope
                and scope==q.get('scope_fingerprint')==state.get('question_scope')
                and q.get('related')==q.get('decision_owner')=='roster'
                and state.get('question_owner_overrides',{}).get(qid,'roster')=='roster'
                and q.get('decision_type')=='policy' and q.get('decision_key')
                and q.get('answered_by') and q.get('answered_at'),'答复未限定在本期人员口径，交由通用编制')
        block=catalog.blocks.get('Rans_'+qid,{})
        authority=block.get('authority',{})
        answer=str(q['answer']).strip()
        require(block.get('phase')==authority.get('owner')=='roster'
                and authority.get('kind')=='question_answer' and authority.get('id')==qid
                and authority.get('scope')==scope and authority.get('decision_key')==q['decision_key']
                and authority.get('statement')==block.get('text')==answer
                and authority.get('question')==q['text']
                and any(e.get('ok') for e in q.get('evidence',()) if isinstance(e,dict)),
                '没有可核对的本期人员答复原文')
        chosen=answer.split('；补充说明：',1)[0]
        # Only a positive choice to retain roster attribution can stay in
        # this operator. Other choices may require an entirely new formula.
        require(chosen in (q.get('options') or []) and listed_role_confirmation(chosen,answer),
                '补充答复需要重新核对适用范围')
        answers[qid]=deepcopy(authority)
    if not answers:
        return catalog,answers
    view=copy(catalog)
    owned={'Rans_'+k for k in answers}
    view.blocks={uid:block for uid,block in catalog.blocks.items() if uid not in owned}
    return view,answers


def listed_role_confirmation(choice,answer):
    if not re.search(r'^(?:按|依|沿用|保留|维持|遵循|使用).*(?:名单|分列|分别列示|分开列示)',choice):
        return False
    # Additional terms, amounts, transfers and cross-stage corrections
    # must not disappear behind a choice that starts with "按名单".
    remaining=re.sub(r'不(?:做|进行)?(?:跨人)?转移|不合并|无例外','',answer)
    return not re.search(r'[0-9%％元]|修改|更正|替换|调整|改为|除外|例外|但|合并|转移|转给|转入|归给|调给|改给|新增|指定|'
                         r'项目编号|项目范围|项目金额|销售金额|基数|毛利|预算|达成率|阶梯|首发|汇率|冻结|暂扣|库存|欠款|限额|封顶|保底|核算期间',remaining)


def require_roster_effects(proposal, answers):
    """This operator aggregates by person but never transfers one person's share to another."""
    effects=proposal.get('answer_effects',{})
    require(effects=={qid:'as_listed' for qid in answers},
            '逐条判断本批答复。仅按原名单分角色计算、按人汇总时，answer_effects 对应值才为 as_listed。需要改变归属时返回 UNSUPPORTED。')


def discover(catalog, period, state):
    scope = state.get('business_scope') or {}
    if (scope.get('organization')!='第三事业群' or scope.get('award')!='提成奖' or scope.get('mode')!='configured'
            or state.get('award_target') or state.get('partition_parent_period') or state.get('active_rules')
            or state.get('revision_id') or state.get('initial_instruction')):
        return None
    try:
        catalog,_=split_roster_answers(catalog,state)
        text = source_text(catalog)
        if not all(x in text for x in ('阶梯提成','毛利率','销售执行人','NPD','客户欠款暂扣','月平均出货','客户简称2','区域指定')):
            return None
        index = source_index(catalog,period)
        ensure_supported_sources(catalog,index)
        if len(index['periods'])>1:
            require(re.search(r'快照用于.+全部项目',text) and re.search(r'按实际人员身份汇总.*角色原值后四舍五入',text), '跨期快照或舍入依据不足')
        return index
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def ensure_supported_sources(catalog,index):
    """Do not silently drop a supplemental ledger or a new policy table."""
    def bound(obj):
        if isinstance(obj,dict):
            if 'sheet' in obj:yield obj['sheet']
            for v in obj.values():yield from bound(v)
        elif isinstance(obj,list):
            for v in obj:yield from bound(v)
    used=set(bound(index))
    known={catalog.sheets[sid].file for sid in used}
    documented={block['file'] for block in catalog.blocks.values()}
    for sid,s in catalog.sheets.items():
        if sid in used or not s.rows:continue
        is_rule_sheet=s.file in documented and any(re.search('规则|筛选原始数据',h) for h in heads(s))
        # Some original workbooks also contain supporting budget/region/name
        # pivots. Keep them visible to the reviewer, never treat them as sales.
        is_auxiliary=s.file in known and re.search('预算|区域|分配名单',s.name)
        require(is_rule_sheet or is_auxiliary,f'{s.file}/{s.name} 还有未识别的数据，需要通用编制')
    matched=set().union(*(set(grid_tables(catalog,k)) for k in ('project','factor','roster')))
    for tid,t in catalog.tables.items():
        if t.file.lower().endswith('.pptx') and t.rows:
            require(tid in matched,f'第{t.page}页表格{tid}未能纳入当前制度结构')


def monthly_scopes(catalog, index, policy):
    """Resolve the population against the actual first-shipment keys and written exclusions."""
    from bonus_agent.commission_sources import project_key
    source, periods = index['source'],index['periods']
    launch = source['launch']
    ids = set()
    for row,where,_ in catalog.sheet(launch).records(launch, KEY):
        if not pivot_label(row.get('month')) and month(row['month'], where) in periods:
            ids.add(project_key(row, where))
    scopes = {}
    for spec in source['sales']:
        sheet=catalog.sheet(spec)
        months = {month(row['month'],where) for row,where,_ in sheet.records(spec,('month',))
                  if not pivot_label(row.get('month'))}
        for p in sorted(months.intersection(periods)):
            require(p not in scopes, f'{p} 的销售来源重叠，须核对明细是否重复')
            valid = {}
            for col in spec['customer_choices']:
                candidate={'sheet':spec['sheet'],'header_row':spec['header_row'],'columns':dict(spec['columns'],customer=col)}
                rows,_=population(catalog,{'sales':candidate},p,policy)
                if all(r['key'] in ids for r in rows):
                    valid[col]=(candidate, [r['key'] for r in rows])
            require(valid, f'{sheet.file}/{sheet.name} 的 {p} 销售项目未能全部匹配首发日期')
            explicit = re.search('后一个简称列|后一个客户简称|最后一列客户简称',source_text(catalog))
            if len(valid)>1 and not explicit:
                require(len({fingerprint(v[1]) for v in valid.values()})==1, '同名简称列均能关联，但实际项目键不同')
            selected=spec['customer_choices'][-1] if explicit else next(iter(valid))
            require(selected in valid, f'{sheet.file} 的指定简称列无法对应首发日期')
            scopes[p]={**{k:v for k,v in source.items() if k!='sales'}, 'sales':valid[selected][0]}
    require(set(scopes)==set(periods), '缺少实际销售月份 '+str(sorted(set(periods)-set(scopes))))
    return scopes


def grid_filter_values(catalog,index,quote,zero_quote):
    """Use the one-column monthly operator only after proving equivalence.

    A note about flags among zero-value sales does not license filtering
    nonzero sales. A conjunction or sheet-dependent marker needs the full
    source compiler, including when a previously accepted plan is replayed.
    """
    from openpyxl.utils import column_index_from_string
    from bonus_agent.commission_sources import number
    from bonus_agent.rule_routing import literal_marker_groups,normalized
    from bonus_agent.adaptive_scope import _zero

    require(_zero(zero_quote,set())=='销售金额','销售金额的筛选条件不等价于只排除零值，需要按原文编制')
    periods=sorted(index['periods'])
    selected=periods[0]+'~'+periods[-1]
    groups=literal_marker_groups(quote,period=selected)
    # A second instruction can narrow or expand an earlier one. This
    # operator has only one value list, so never silently discard it.
    for block in catalog.blocks.values():
        text=block.get('active_text',block['text'])
        if block.get('superseded_entirely') or text==quote:continue
        if re.search(r'「[^」]+」列(?:值)?(?:为|等于|标记为)「',normalized(text)) and re.search(
                r'不参与|不纳入|排除|例外|豁免|除外',text):
            raise SourceOutsideGrid('还有另一条原文涉及标记筛选，需要逐条核对适用范围和组合条件。')
    by_heading=defaultdict(set)
    for tests,_ in groups:
        require(len(tests)==1,'按月筛选无法表达必须同时满足的多列条件，需要按原文编制')
        heading,value=tests[0]
        by_heading[normalized(heading)].add(value)
    zero_example=not groups
    if zero_example:
        example=re.search(r'包括([^"“「()]+)为["“「]([^"”」]+)["”」]的(?:行|记录)',normalized(quote))
        require(example and _zero(quote,{(example[1],example[2])})=='销售金额',
                '销售筛选含有附加条件或例外，不能只按一个标记排除')
        by_heading[example[1]].add(example[2])
    values=set().union(*by_heading.values())
    require(len(values)>0,'销售筛选没有明确的标记')
    for spec in index['source']['sales']:
        sheet=catalog.sheet(spec)
        col=column_index_from_string(spec['columns']['exclude'])
        heading=normalized(sheet.header_label(spec,col,verify=True))
        require(by_heading.get(heading)==values,
                f'{sheet.file}/{sheet.name} 的「{heading}」与筛选原文所指的列或标记不一致，须分别绑定')
        if zero_example:
            for row,where,_ in sheet.records(spec,('month','amount','exclude')):
                if (string(row.get('exclude')) in values and not pivot_label(row['month'])
                        and month(row['month'],where) in index['periods']):
                    require(number(row['amount'],where)==0,
                            f'{where} 金额不为零。原文只在零金额行中提到该标记，不能直接按标记筛选。')
    return values


def signals(catalog, index):
    # Filter and FX/tenure are source-checked again after the model's proposal.
    filter_rule=rule(catalog,'剔除.*不参与核算','不参与核算.*剔除')
    amounts=rule(catalog,'销售金额为\\s*0.*不计算')
    marks=grid_filter_values(catalog,index,filter_rule['quote'],amounts['quote'])
    evidence={'filter':filter_rule,'zero':amounts}
    policy={'filter':{'exclude_zero':True,'exclude_values':sorted(marks)}}
    scopes=monthly_scopes(catalog,index,policy)
    regions=set()
    for p, scope in scopes.items():
        rows,_=population(catalog,scope,p,policy)
        regions.update(v['region'] for v in rows)
    return scopes, sorted(regions), policy['filter'], evidence


def grid_tables(catalog, kind):
    for tid,t in catalog.tables.items():
        if not t.rows or not t.rows[0]:
            continue
        header='|'.join(t.rows[0])
        if kind=='project' and '销售额阶梯' in header:
            yield tid
        elif kind=='roster' and '分成比例' in t.title and '新项目' in header:
            yield tid
        elif kind=='factor' and ('毛利率范围' in header or '月平均出货金额' in str(t.rows[1:]) or '区域销售任务' in str(t.rows[1:])):
            yield tid


def age_columns(t):
    h=t.rows[0]
    return dict(header_row=1,new_col=one((i for i,v in enumerate(h,1) if '新' in v), '新项目列'),
                old_col=one((i for i,v in enumerate(h,1) if re.search(r'老|旧|舊',v)), '老项目列'))


def tier_evidence(catalog, decisions):
    """Match each independent tier option to declarations in the current case."""
    def pick(label, patterns, *, optional=False):
        found = {}
        for uid, block in catalog.blocks.items():
            text = re.sub(r'\s+', '', block['text'])
            for variant, pattern in patterns.items():
                match = re.search(pattern, text)
                if not match:
                    continue
                if re.search(r'(?:不|未|取消|废止|禁止|不得|不用|不再|并非)(?:按|用|采用|适用|执行|属于)?$', text[:match.start()]):
                    raise SourceOutsideGrid(f'{block["file"]} 第{block["where"]}处涉及否定或变更{label}，需重新核对「{block["text"][:120]}」。')
                found.setdefault(variant, (uid, block))
        if not found and optional:
            return None, None
        if len(found) != 1:
            locations = '、'.join(f'{b["file"]} 第{b["where"]}处「{b["text"][:100]}」' for _,b in found.values())
            raise SourceOutsideGrid(f'{label}没有唯一的原文依据。{locations}请核对本期适用口径。')
        variant, (uid, block) = next(iter(found.items()))
        return variant, {'id':uid, 'quote':block['text']}

    method, tier = pick('阶梯算法', {'progressive':'超额累进阶梯', 'whole':'全额阶梯'})
    negative, sign = pick('负基数处理', {
        'signed':r'计算基数为负数(?:时)?[，,：:]?(?:按阶梯)?照算',
        'zero':r'计算基数为负数(?:时)?[，,：:]?(?:阶梯)?(?:提成|提成金额)?(?:记为|按|取|计为|归)(?:0|零)(?:计算|计提)?(?:[。；;，,]|$)'})
    _, endpoint = pick('阶梯端点', {'upper':'等于上界归本档', 'lower':'等于下界归本档'},
                       optional=method=='progressive')
    # Progressive amounts are continuous at a boundary. Whole-amount
    # schedules instead need an explicit endpoint before using this route.
    require(decisions['method']==method, f'阶梯算法与原文不符「{tier["quote"]}」')
    require(decisions['negative']==negative, f'负基数处理与原文不符「{sign["quote"]}」')
    return {'tier':tier,'negative':sign,'endpoint':endpoint or deepcopy(tier)}


def project_policy(catalog, regions, filters, evidence, decisions):
    ev={**evidence,'age':rule(catalog,r'月数大于\s*\d+.*老项目'), 'currency':rule(catalog,'计算基数.*汇率.*汇率'),
        **tier_evidence(catalog,decisions), 'routing':rule(catalog,'区域指定.*归类区域')}
    age=decisions['age']
    currency=decisions['currency']
    rates=decisions['routes']
    require(set(rates)==set(regions),'实际销售区域与费率分组范围不一致')
    require(re.fullmatch('[A-Z]{3}',currency['code']) and currency['code'] in ev['currency']['quote'], '币种未匹配原文')
    require(re.search(r'汇率\s*[-−]\s*'+re.escape(str(currency['offset']))+r'(?![\d.])',ev['currency']['quote']), '汇率差额未匹配原文')
    require(type(age['months']) is int and age['old_if'] in ('gt','ge'), '新老月份或比较方式不完整')
    overrides=[]
    for o in decisions['overrides']:
        require(o['region'] in rates and o['customer_condition'] in ('in','not_in'), '区域例外条件错误')
        text=ev['routing']['quote']
        require(o['region'] in text and (o['customer_condition']=='not_in')==('不等于' in text), '区域例外与书面条件冲突')
        table=catalog.table(o['route'])
        require(_business_family(table.title) and _business_family(table.title) in text.split('归类区域')[-1], '例外目标与制度表不匹配')
        require(len(o['customers'])==1 and norm(o['customers'][0])==norm(re.split('不等于|等于',text)[-1].split('，')[0].split(',')[0]), '例外客户必须按原文完整书写')
        overrides.append({'region':o['region'],'customer_condition':o['customer_condition'],'route':o['route'],
                          'customers':o['customers'],'source':ev['routing']['id']})
    require(len(overrides)==1,'需要完整识别区域指定的例外条件')
    all_routes=set(rates.values())|{o['route'] for o in overrides}
    tables=set(grid_tables(catalog,'project'))
    require(all_routes<=tables,'区域路由仅能引用销售额阶梯表')
    for region,tid in rates.items():
        family=_business_family(region)
        require(not family or family==_business_family(catalog.table(tid).title),'实际区域与制度表所属事业部不符')
    p={'filter':filters,'currency':currency,'age':age,'tier':{'method':decisions['method'],'negative':decisions['negative'],
        'endpoint':'lower' if '等于下界归本档' in re.sub(r'\s+', '',ev['endpoint']['quote']) else 'upper'},
        'routes':rates,'overrides':overrides,'tier_tables':{k:{**age_columns(catalog.table(k)),'band_col':1} for k in sorted(all_routes)},
        'evidence':ev}
    compile_project_policy(catalog,p,regions,set(catalog.blocks))
    return p


def inclusion(labels):
    intervals = [parse_interval(v,percent=True) for v in labels]
    ordered=sorted(intervals,key=lambda it:(it.lower is not None,it.lower or ZERO))
    flags=[]
    for i,it in enumerate(ordered):
        prev=ordered[i-1].include_upper if i else None
        flag=it.include_lower
        if flag is None and prev is not None:
            flag=not prev
        require(flag is not None or not i, f'制度区间交界未说明是否包含 {it.label}')
        flags.append(True if flag is None else flag)
    ordered_intervals(intervals, flags)
    return flags


def coefficient_policy(catalog, project, decisions):
    require_routes(project['tier_tables'],decisions['gross'],'gross','毛利表号和系数列')
    evidence={'achievement':rule(catalog,'当月实际销售额.*当月预算'),
        'history':rule(catalog,'本年.*实际有出货的月份数','实际有出货的月份数'),
        'budget_default':rule(catalog,'预算为.*指定为'),
        'margin_default':rule(catalog,'毛利率.*查不到.*系数'), 'margin_low':rule(catalog,'低于最低档.*系数'),
        'stock_default':rule(catalog,'呆滞库存比例.*查不到.*指定'),
        'overdue_default':rule(catalog,'逾期应收款比例.*查不到.*指定'),
        'risk_aggregate':rule(catalog,'呆滞库存比例.*客户简称')}
    tables={}
    for key, (tid,row) in decisions['factors'].items():
        t=catalog.table(tid)
        require(tid in set(grid_tables(catalog,'factor')),f'{tid} 不是比例系数表')
        require(type(row) is int and 1<row<=len(t.rows), '系数行号错误')
        columns=list(range(2,len(t.rows[0])+1))
        if key in ('region','customer'):
            expected='区域' if key=='region' else '客户'
            require(expected+'销售任务' in t.cell(row,1), f'{key} 应选{expected}销售任务，实际第{row}行是 {t.cell(row,1)}')
        if key in ('stock','overdue'):
            require(('库存' if key=='stock' else '逾期') in t.title, f'{tid} 对应的风险类别不一致')
        tables[key]={'table':tid,'header_row':1,'value_row':row,'columns':columns,
                     'includes':inclusion([t.cell(1,c) for c in columns])}
    require(set(tables)=={'region','customer','stock','overdue'},'四个达成及风险系数必须分开')
    gross={}
    for route, (tid,col) in decisions['gross'].items():
        t=catalog.table(tid)
        require('毛利率' in t.cell(1,1) and type(col) is int and 1<col<=len(t.rows[0]),'毛利率参数需选择列')
        gross[route]={'table':tid,'header_row':1,'band_col':1,'value_col':col,
                      'includes':inclusion([t.cell(i,1) for i in range(2,len(t.rows)+1)])}
    c={'achievement_amount':decisions['achievement_amount'],'achievement_region':'raw','history_months':decisions['history_months'],
       'history_window':'year_to_date','budget_duplicates':'unique','risk_aggregate':'sum','missing_margin':'default',
       'below_margin':'first','defaults':decisions['defaults'],'tables':tables,'gross_routes':gross,'evidence':evidence}
    require(c['achievement_amount']=='actual' and c['history_months']=='nonzero','分子须取本位币实际销售额，历史分母须用有出货的月份')
    for key,ref in [('region','budget_default'),('customer','budget_default'),('gross','margin_default'),('stock','stock_default'),('overdue','overdue_default')]:
        text=evidence[ref]['quote']
        found=re.search(r'系数(?:指定为?|为)\s*([0-9]+(?:\.\d+)?)',text)
        require(found and D(str(c['defaults'][key]))==D(found[1]), f'{key} 缺失默认与原文 {text} 不一致')
    compile_coefficient_policy(catalog,c,project['tier_tables'],set(catalog.blocks))
    return c


def hold_policy(catalog, decisions):
    ev={'total':rule(catalog,r'提成总金额\s*\|\s*阶梯提成'),
        'hold':rule(catalog,'每个项目都先算.*库存系数.*逾期系数'),
        'freeze':rule(catalog,'清单.*冻结','欠款项目.*不发'),
        'project_round':rule(catalog,'项目.*分配.*保留到分','项目.*分配.*四舍五入到两位')}
    h={'hold_method':decisions['hold_method'],'freeze_source':decisions['freeze_source'],'freeze_statuses':[],
       'project_round_digits':decisions['project_round_digits'],'evidence':ev}
    require(h['hold_method']=='additive' and h['freeze_source']=='list' and h['project_round_digits']==2,'冻结清单、分别暂扣或项目舍入与口径不符')
    compile_hold_policy(catalog,h,set(catalog.blocks))
    if 'python' in decisions:
        from bonus_core.engine.agent_formula import commission_money_program
        commission_money_program(decisions['python'], h['hold_method'])
        h['python']=deepcopy(decisions['python'])
    return h


def require_routes(routes, assigned, field, label):
    expected=set(routes)
    actual=set(assigned) if isinstance(assigned,dict) else set()
    require(expected==actual,
            f'{field} 的键是销售阶梯路线编号，每个都要填写{label}。缺少 {sorted(expected-actual)}，'
            f'多出 {sorted(actual-expected)}。请逐个返回 {sorted(expected)}。')


def role_variants(table):
    """Use row labels from multiline rate cells, never project age headings."""
    labels=None
    for row in table.rows[1:]:
        for cell in row[1:]:
            lines=[s.strip() for s in string(cell).splitlines() if s.strip()]
            if len(lines)<2:
                continue
            entries=[re.fullmatch(r'[\d.]+\s*%?\s*([^\d.%\s].*)',line) for line in lines]
            require(all(entries),'分配表多行比例缺少明确的分区标签')
            current=[match[1].strip() for match in entries]
            require(len(set(current))==len(current),'分配表存在重复分区')
            require(labels is None or set(labels)==set(current),'分配表各行的分区不一致')
            if labels is None:labels=current
    return labels or ['']


def roster_policy(catalog,index,routes,decisions):
    require_routes(routes,decisions['routes'],'routes','分成表号及分区')
    roles={}
    s=catalog.sheet(index['roster'])
    h=heads(s)
    shares=cols(h,'角色分配比例')
    require(len(shares)==4,'需要逐角色份额列')
    for name in ROLES:
        if name=='NPD':
            roles[name]={'pending':True}
            continue
        names=cols(h,name+'1',name+'2') if name=='客户经理' else cols(h,name)
        require(len(names)==(2 if name=='客户经理' else 1),f'{name} 名单列有歧义')
        end=max(i for i in range(len(h)) if column(i+1) in names)
        require(column(end+2) in shares,f'{name} 旁边缺少比例列')
        roles[name]={'names':names,'share':column(end+2),'text_precedence':name=='客户经理'}
    ev={'default_share':rule(catalog,'名单分配比例为空值.*100%'), 'role_empty':rule(catalog,'角色为空时.*未分配'),
        'role_unit':rule(catalog,'角色份额.*百分数'), 'manager_priority':rule(catalog,r'[A-Z]+\s*有文字.*为空时按','比例.*为空时按','客户经理1.*客户经理2','客户经理.*按角色比例'),
        'rounding':rule(catalog,'按实际人员身份汇总.*原值后四舍五入','按人员汇总.*四舍五入到两位'),
        'npd':rule(catalog,'NPD.*单独.*待分配','NPD.*未分配'),
        'no_transfer':rule(catalog,'角色没分完.*未分配')}
    mapping={}
    translation=str.maketrans('負責執務經銷戶','负责执务经销户')
    for route,d in decisions['routes'].items():
        require(d['table'] in set(grid_tables(catalog,'roster')), '分配参数必须来自制度分成比例表')
        t=catalog.table(d['table'])
        rows={string(t.cell(r,1)).translate(translation):r for r in range(2,len(t.rows)+1)}
        variant=d.get('variant','') or ''
        labels=role_variants(t)
        require(variant in labels,
                f'{route} 对应表 {t.id} 的分区应从 {labels} 选择，收到 {variant!r}。新老项目由程序按项目月龄选列。')
        if '南方' in variant:
            require(('非南方' in variant)==('南方' not in catalog.table(route).title),'需区分南方和非南方的分成方式')
        mapping[route]={'table':t.id,'rows':rows,'variant':variant,**age_columns(t)}
    require(decisions['role_unit']=='percent' and decisions['person_rounding']=='after_sum' and
            decisions['person_round_digits']==2 and decisions['empty_role']=='pending' and
            decisions['manager_text_first'] is True and D(str(decisions['default_share']))==1,
            '实际名单、角色比例、空缺去向和人员舍入必须与本批依据相符')
    p={'roles':roles,'routes':mapping,'roster':index['roster'],'role_unit':decisions['role_unit'],'share_unit':'ratio',
       'person_rounding':decisions['person_rounding'],'person_round_digits':decisions['person_round_digits'],
       'empty_role':decisions['empty_role'],'default_share':decisions['default_share'],'evidence':ev}
    compile_roster(catalog,p,routes,set(catalog.blocks))
    if 'python' in decisions:
        from bonus_core.engine.agent_formula import contribution_program
        contribution_program(decisions['python'])
        p['python']=deepcopy(decisions['python'])
    return p


def bind_months(catalog, index, scopes, policies):
    ref=index['references']
    return {p:{**policies,'scope_mapping':scopes[p],
            'reference_mapping':{k:(v[p] if k.endswith('_budget') else v) for k,v in ref.items()}}
            for p in index['periods']}


def annual_ledger(catalog, monthly):
    if any('history' in s['reference_mapping'] for s in monthly.values()):
        return None
    return {p:population(catalog,s['scope_mapping'],p,s['project_policy'])[0] for p,s in monthly.items()}


def compute_grid(catalog, monthly):
    with localcontext() as ctx:
        ctx.prec=42
        ledger=annual_ledger(catalog,monthly)
        months={p:calculate_basis(catalog,s,p,annual_sales=ledger,context={'signed_age_branch':True}) for p,s in monthly.items()}
        first=next(iter(months.values()))
        sums={k:sum((b['sums'][k] for b in months.values()),ZERO) for k in first['sums']}
        projects={k:v for b in months.values() for k,v in b['projects'].items()}
        if ledger is not None:
            # Each prior line is already traceable through its own month's sales and
            # the reference worksheet. Avoid copying that whole list per project.
            for row in projects.values():
                row['sources']['history']=[f"历史出货月汇总 / {row['month']}|{row['customer'].casefold()}（逐笔见参考数据明细）"]
        require(sum(len(b['projects']) for b in months.values())==len(projects),'各月份的项目编号重复')
        totals={'正常核算分配提成奖':rounded(sums['alloc'],2),'客户欠款暂扣奖金':rounded(sums['debt'],2),
                '呆滞+逾期系数暂扣奖金':rounded(sums['hold'],2),'合计':rounded(sums['total'],2)}
        checks={k:sum(b['checks'][k] for b in months.values()) for k in
                ('sales_rows','projects','project_cross_checks','tier_boundary_checks')}
        checks['reference_ignored']={p:list(b['checks']['reference_ignored']) for p,b in months.items()}
        checks['monthly']={p:{k:v for k,v in b['checks'].items() if k!='reference_ignored'} for p,b in months.items()}
        return {'projects':projects,'objects':{k:v for b in months.values() for k,v in b['objects'].items()},
            'monthly_totals':{p:b['totals'] for p,b in months.items()},'totals':totals,'sums':sums,
            'pool':totals['正常核算分配提成奖'],'checks':checks,'parameter_evidence':first['parameter_evidence']}


def compute_people(catalog, p, basis, period, overrides=()):
    with localcontext() as ctx:
        ctx.prec=42
        settlement=calculate_settlement(catalog,p,basis,period,recipient_overrides=overrides,months=set(period_months(period)))
        for row in settlement['rows']:
            row.update(role_id=row['role'],person_id=row['name'])
        for person in settlement['people']:
            person['id']=person['name']
        require(sum((x['amount'] for x in settlement['people']),ZERO)+settlement['residual']==basis['sums']['alloc'],
                '人员、待分配和尾差未能对平')
        return settlement
