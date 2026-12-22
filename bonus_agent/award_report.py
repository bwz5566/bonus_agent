"""Settlement and read-back for a goal-directed award."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
import json
import re

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter
from openpyxl.utils.datetime import to_excel
import xlsxwriter

from bonus_agent.adaptive_export import FORMAT, _NotExcel, _ref, _range, excel_expr
from bonus_agent.adaptive_report_eval import ReportFormulaBook, check_written_formulas
from bonus_agent.recovery import fingerprint
from bonus_core.report.xlcalc import Unsupported, XlErr, decimal_range_formula
from bonus_core.engine.adaptive import Dataset, Record, ProgramError
from bonus_core.engine.award_plan import require


COMPONENT_ROUNDING='合计与分项分别舍入差额'
DIRECT_TOTALS={'个人归属合计':'allocated','待分配':'pending','未转加尾差':'residual'}


def _direct_totals(settlement):
    # A zero net balance can contain real, offsetting unassigned shares.
    if settlement is not None:
        if any(row['destination']=='pending' for row in settlement['people']):
            return DIRECT_TOTALS
        _checked(settlement['pending']==0,'待分配有金额却没有对应的归属记录。')
    return {label:key for label,key in DIRECT_TOTALS.items() if key!='pending'}


def _person_rounding(formula):
    return dict(when='after_sum',digits=formula['digits'],rules=list(formula.get('rounding_sources',[])))


def direct_population(program,basis,formula):
    """Count source coverage only. No per-person amounts or revisions before approval."""
    owner=formula['person']
    ids=set()
    nonzero=set()
    zero=0
    projects=basis['projects']
    for row,amount in zip(projects.values(),program.exact_allocations(basis),strict=True):
        pid=row['metrics'][owner]
        ids.add(pid)
        if amount==0:zero+=1
        else:nonzero.add(pid)
    return dict(objects=len(projects),distinct_ids=len(ids),zero_objects=zero,only_zero_ids=len(ids)-len(nonzero))


def direct_delivery(formula,*,source_population=None,settlement=None):
    """Describe the same post-approval rows the writer and verifier consume."""
    owner=formula['person']
    totals=_direct_totals(settlement)
    deductions=' - '.join(label for label,key in totals.items() if key!='residual')
    people=dict(group_by=owner,field=formula['metrics'][owner]['label'],rounding=_person_rounding(formula),
                expression=formula['metrics'][owner]['expr'],digits=formula['digits'],
                method='逐笔归属涉及的全部人员按文本标识分别累计原值，保留前导零。零金额、负金额、正负抵消及舍入为零的人员均保留。'
                       '累计后按规定精度对绝对值四舍五入再恢复符号。明细主键只用于核算对象。')
    if source_population is not None:
        people['source_population']=source_population
    if settlement is not None:
        amounts=[row['amount'] for row in settlement['people'] if row['destination']=='person']
        people['verified_people']=dict(count=len(amounts),zero=sum(v==0 for v in amounts),negative=sum(v<0 for v in amounts))
    return {
        '逐笔归属':'按计算明细中的人员标识直接归属，已登记的人员修订按本版记录执行。',
        '人员汇总':people,
        '核算汇总':dict(rows=list(totals),
                     reconciliation=f'未转加尾差 = 奖金合计 - {deductions}。仅在确认后单列，不分摊，不重复计奖。'
                                    '这些是程序生成的对账行，不需要从原表取数。')}


def amount_text(values, digits):
    """Format confirmed monetary fields only. Never round an error away."""
    result={}
    for key,value in values.items():
        require(isinstance(value,Decimal) and value.is_finite(),
                f'核对失败，{key} 没有有效的核算金额。',owner='settlement_review')
        text=format(value,f'.{digits}f')
        require(Decimal(text)==value,
                f'核对失败，{key} 的金额 {value} 超出约定的 {digits} 位精度。',owner='settlement_review')
        result[key]=text
    return result


def _checked(ok,reason):
    require(ok,'奖金核对失败。'+reason+' 已暂停输出，请核查本版明细和汇总。',owner='settlement_review')


def _approved_totals(state,basis):
    """Both award modes must refer to the independently reviewed, signed basis."""
    from bonus_agent.adaptive_audit import deep_receipt
    from bonus_agent.commission_revision import approval_matches
    parts=state['adaptive_basis_contract']['parts']
    plan=parts['formula']
    review=state['receipts'].get('basis_review',{})
    _checked(deep_receipt(review) and deep_receipt(state['receipts'].get('award/coverage'))
          and approval_matches(state) and state['basis_digest']==fingerprint(basis),
          '缺少匹配的独立复核或审批，或审批后明细有变动。')
    labels=[plan['metrics'][k]['label'] for k in plan['outputs']]
    totals=basis['totals']
    _checked(list(totals)==labels+['奖金合计'] and len(set(labels))==len(labels),
          '奖金组成项有重复、遗漏或缺少单独的合计。')
    components={k:totals[k] for k in labels}
    _checked(components==basis.get('components'),
          '报表分项与确认金额不一致。')
    verified=amount_text(totals,plan['digits'])
    grand=totals['奖金合计']
    try:reviewed=Decimal(str(review.get('verified_total','')))
    except InvalidOperation:reviewed=None
    _checked(reviewed is not None and reviewed.is_finite() and reviewed==grand==basis['pool'],
             '奖金池、合计与独立核算回执没有对齐。')
    difference=Fraction(grand)-sum(map(Fraction,components.values()))
    _checked(difference==basis['checks']['component_rounding'],
          '合计与分项之和的差额不符合本次舍入规则。')
    return verified


def reconcile_summary(state,basis,settlement):
    """No new allocation exists. Compare the actual delivery to the signed calculation."""
    verified=_approved_totals(state,basis)
    parts=state['adaptive_basis_contract']['parts']
    review=state['receipts']['basis_review']
    _checked(parts['goal']['mode']=='summary' and not parts['formula'].get('person')
          and settlement.get('summary_only') is True,'本次交付范围与汇总方式不符。')
    _checked(basis['components']==settlement.get('components')
          and basis['checks']['component_rounding']==settlement.get('residual'),
          '报表分项或舍入差额与确认金额不一致。')
    _checked(settlement.get('allocated')==settlement.get('pending')==0
          and settlement.get('rows')==settlement.get('people')==[]
          and settlement.get('checks')==dict(projects=len(basis['projects']),people=0,role_rows=0),
          '只应交付汇总，但出现了人员分配或核算对象数量不一致。')
    return dict(status='PASS',kind='summary_reconciliation',reviewer='程序逐项核对',
                review='仅交付汇总。已核对独立复核回执、审批版本、明细、各奖金包、单独合计及舍入差额。',
                inputs=fingerprint([state['basis_digest'],review,settlement]),
                verified_totals=verified,component_rounding=str(settlement['residual']))


def check_direct_allocations(program,basis,formula,settlement,overrides):
    """Trace every recipient to an approved object or a specific finance revision.

    Rebuild from the rational execution, without using the allocation lookup,
    the suggested recipients, or their rounded amounts as an answer key.
    """
    from bonus_core.engine.adaptive import exact_contribution, _round
    digits=formula['digits']
    rules=settlement.get('rounding',{})
    _checked(formula.get('person') and not settlement.get('summary_only')
             and rules.get('when')=='after_sum' and rules.get('digits')==digits,
             '本次直接归属应先按人累计原值，再按规定精度舍入。')
    if 'rounding_sources' in formula:
        _checked(rules==_person_rounding(formula),'人员舍入依据和总额确认前核对的版本不一致。')
    changes=program.recipient_revisions(basis,{'direct':{'label':'直接归属'}},overrides)
    expected={}
    owners={}
    gross=defaultdict(Fraction)
    exact_pool=Fraction(0)
    for (key,project),base in zip(basis['projects'].items(),program.exact_allocations(basis),strict=True):
        owner=project['metrics'][formula['person']]
        default=[(owner,owner,1,'person','\n'.join(project['sources']))]
        assignments=changes.get((key,'direct'),default)
        exact_pool+=base
        for pid,name,share,destination,source in assignments:
            ident=destination,pid
            raw=base*Fraction(share)
            _checked(owners.setdefault(ident,name)==name and (key,ident) not in expected,
                     f'对象 {key} 的人员标识 {pid} 重复或对应多个姓名。')
            expected[key,ident]=(name,share,source,raw)
            gross[ident]+=raw
    _checked(sum(gross.values())==exact_pool and _round(exact_pool,digits,True)==basis['pool'],
             '逐笔归属原值汇总与本版奖金总额不符。')
    for row in settlement['rows']:
        key=row['project']
        ident=row['destination'],row['person_id']
        expected_row=expected.pop((key,ident),None)
        _checked(expected_row is not None and row['role_id']=='direct' and row['role']=='直接归属' and row['role_rate']==1,
                 f'对象 {key} 的人员 {ident[1]} 重复或与原件、财务修订不符。')
        name,share,source,raw=expected_row
        _checked((row['name'],row['share'],row['source'])==(name,share,source)
                 and row.get('exact_raw') is not None and exact_contribution(row)==raw,
                 f'对象 {key} 的 {name} 应按 {source[:180]} 归属，当前姓名、份额、金额或来源不符。')
    if expected:
        key,(_,pid)=next(iter(expected))
        _checked(False,f'对象 {key} 缺少 {pid} 的逐笔归属。')
    amounts={'person':Fraction(0),'pending':Fraction(0)}
    with localcontext() as ctx:
        ctx.prec=40
        for item in settlement['people']:
            dest,pid=ident=item['destination'],item['id']
            value=gross.pop(ident,None)
            _checked(value is not None and item['name']==owners[ident],
                     f'人员汇总中的 {pid} 重复或与逐笔归属不符。')
            amount=_round(value,digits,True)
            _checked(item['amount']==amount and item['raw']==Decimal(value.numerator)/value.denominator,
                     f'{pid} 的累计原值或舍入金额不符合逐笔归属。')
            amounts[dest]+=amount
    if gross:
        _,missing=next(iter(gross))
        _checked(False,f'人员汇总缺少逐笔明细中已有的人员或待分配项 {missing}。')
    _checked(amounts['person']==settlement['allocated'] and amounts['pending']==settlement['pending']
             and Fraction(basis['pool'])-sum(amounts.values())==settlement['residual'],
             '个人合计、待分配和未转加尾差与已确认总额不符。')
    counts=dict(projects=len(basis['projects']),role_rows=len(settlement['rows']),
                people=sum(d=='person' for d,_ in owners),pending_categories=sum(d=='pending' for d,_ in owners))
    _checked(settlement.get('checks')==counts,'核算对象数、人员数或待分配类别数与归属明细不符。')
    return dict(checked_objects=counts['projects'],checked_recipients=len(owners),
                checked_rows=counts['role_rows'],revised_objects=len(changes),
                settlement_digest=fingerprint(settlement))


def reconcile_direct(state,program,basis,settlement):
    verified=_approved_totals(state,basis)
    parts=state['adaptive_basis_contract']['parts']
    _checked(parts['goal']['mode']=='direct','本次核算范围没有要求直接归属人员。')
    proof=check_direct_allocations(program,basis,parts['formula'],settlement,state.get('recipient_overrides',()))
    return dict(**proof,verified_totals=verified)


def settle(program,basis,formula,overrides):
    person=formula.get('person')
    if not person:
        require(not overrides,'当前仅核算合计，不能忽略已提交的个人修订。',owner='roster')
        return dict(summary_only=True,components=basis['components'],allocated=Decimal(0),pending=Decimal(0),
                    residual=basis['checks']['component_rounding'],rows=[],people=[],
                    checks={'projects':len(basis['projects']),'people':0,'role_rows':0})
    rules=formula['metrics'][person]['sources']
    # Reuse the existing exact roster engine and recipient revision ledger.
    # A recipient may occur in many objects. Keying the lookup by name
    # alone used to replace every source with their last matching row.
    records=[]
    for row in basis['projects'].values():
        source='\n'.join(row['sources'])
        records.append(Record({**row['key_values'],'recipient':row['metrics'][person]},source,{'recipient':source}))
    fields={k:program.sales.fields[k] for k in program.keys}
    fields['recipient']={'label':'直接归属人','kind':'text'}
    program.inputs.datasets['$direct']=Dataset(fields,tuple(records))
    spec=dict(kind='rows',dataset='$direct',match={k:{'key':k} for k in program.keys},
              pairs=[{'name':'recipient'}],missing_share='single',default_share=1,missing='error',
              duplicates='error',rules=rules)
    role=dict(label='直接归属',rate=1,recipients=spec,rules=rules)
    rounding=_person_rounding(formula)
    result=program.settlement(dict(roles={'direct':role},rounding=rounding,rules=rules),
                              basis=basis,overrides=overrides,exact_records=True)
    # Each recipient was rounded once from exact contributions. A difference
    # against the approved total stays separate and is never spread around.
    with localcontext() as ctx:
        ctx.prec=40
        result['residual']=basis['pool']-result['allocated']-result['pending']
    return result


def _source_index(basis):
    """Keep long groups readable and preserve every location beyond a cell's limits."""
    index=[['核算对象','组内序号','原件位置']]
    references={}
    for key,row in basis['projects'].items():
        sources=row['sources']
        if len(sources)<=8 and len('\n'.join(sources))<=512:
            continue
        start=len(index)+1
        index.extend([key,i,source] for i,source in enumerate(sources,1))
        references[key]=f'共 {len(sources)} 行，见“来源清单”第 {start}–{len(index)} 行'
    return references,index


def _display_source(item,references,basis):
    key=item['project']
    if key in references and item['source']=='\n'.join(basis['projects'][key]['sources']):
        return references[key]
    # An explicit correction has its own evidence, even for a large group.
    return item['source']


def detail_columns(parts,basis):
    """Project the same ordered columns for review, preview and final export."""
    keys=[]
    labels=[]
    if 'grouping' in parts:
        binding=parts['binding']
        keys=list(basis['key_fields'])
        physical=[binding['main']+'.'+k for k in keys]
        grouping=parts['grouping']
        require(keys==binding['keys'] and set(physical)==set(grouping),
                '计算明细的分组列与已核对的分组依据不一致。',owner='export')
        labels=[grouping[col]+' ('+col+')' for col in physical]
    fields=[k for k in basis['metric_fields'] if k!='_sum']
    metrics=[basis['metric_fields'][k]+' ('+k+')' for k in fields]
    return ['核算对象','主表来源',*labels,*metrics,'本行合计'],keys,fields


def tables(ev,state,basis,settlement):
    parts=state['adaptive_basis_contract']['parts']
    plan=parts['formula']
    digits=plan['digits']
    report=[['核算项目','金额或说明'],['奖项',ev.target],['期间',ev.period],
            ['状态','已确认总额，正式核算' if settlement is not None else '总额待确认'],
            ['交付范围','合计及奖金组成，不分配到个人' if parts['goal']['mode']=='summary' else '金额及人员归属'],
            ['本次依据',parts['goal']['reason']],['纳入明细数',basis['checks']['population_rows']],
            ['排除明细数',len(basis['checks']['excluded'])],['核算对象数',len(basis['projects'])],
            *[[name,value] for name,value in basis['totals'].items()],
            [COMPONENT_ROUNDING,basis['checks']['component_rounding']],['金额版本',state['basis_digest']]]
    if settlement and not settlement.get('summary_only'):
        report.extend([label,settlement[key]] for label,key in _direct_totals(settlement).items())
    report.extend([['如何复算','在“金额复算”查看差额。浅绿色为公式，核算记录保留原值。'],
                   ['复算范围','原件匹配、筛选和人员去向保持不变。材料或规则改变后，请重新核算。']])
    yield '核算汇总',report,digits
    header,keys,fields=detail_columns(parts,basis)
    references,index=_source_index(basis)
    detail=[header]
    for key,row in basis['projects'].items():
        source=references[key] if key in references else '\n'.join(row['sources'])
        detail.append([key,source,*[row['key_values'][k] for k in keys],
                       *[row['metrics'][k] for k in fields],row['alloc']])
    yield '计算明细',detail,None
    if references:
        yield '来源清单',index,None
    if settlement and not settlement.get('summary_only'):
        yield '人员汇总',[['人员标识','姓名','累计原值','归属金额','去向'],
            *[[p['id'],p['name'],p['raw'],p['amount'],p['destination']] for p in settlement['people']]],digits
        yield '逐笔归属',[['核算对象','人员标识','姓名','份额','原值','依据'],
            *[[r['project'],r['person_id'],r['name'],r['share'],r['raw'],_display_source(r,references,basis)]
              for r in settlement['rows']]],None
    rounding=[]
    if 'rounding_sources' in plan:
        stage='合计及人员各自累计后' if plan.get('person') else '分项及合计各自汇总后'
        rounding=[['rounding','汇总舍入',f'{stage}四舍五入至 {digits} 位小数',
                   ', '.join(plan['rounding_sources']) or '未单列原文依据']]
    yield '规则和公式',[['编号','名称','表达式','依据编号'],['where','纳入条件',plan['where'],', '.join(plan['sources'])],
        *rounding,
        *[[k,v['label'],v['expr'],', '.join(v['sources'])] for k,v in plan['metrics'].items()],
        *[['check',v['message'],v['expr'],', '.join(v['sources'])] for v in plan.get('checks',[])]],None
    sources=[['依据编号','文件与位置','实际内容']]
    for k in parts['refs']:
        if k in ev.answers:value=ev.answers[k]['question']+'\n'+ev.answers[k]['answer']
        elif k in ev.sources:value=ev.sources[k]
        elif k in ev.tables:value=json.dumps(ev.tables[k]['rows'],ensure_ascii=False)
        else:value=json.dumps(parts['binding']['bindings'][k],ensure_ascii=False)
        for start in range(0,len(value),16000):
            sources.append([k,ev.where[k],value[start:start+16000]])
    yield '原文和字段',sources,None
    from bonus_agent.source_quality import report_rows
    if quality:=report_rows(state):
        yield '材料核对',quality,None
    if basis['checks']['excluded']:
        removed=set(parts.get('source_quality',{}).get('excluded',()))
        yield '排除明细',[['原始位置','筛选条件'],*[[k,'按本批材料核对答复排除' if k in removed else plan['where']] for k in basis['checks']['excluded']]],None


def _cell(value):
    if isinstance(value,Decimal):
        # Never silently truncate high precision inputs in a spreadsheet.
        return float(value) if Decimal(str(float(value)))==value and len(value.normalize().as_tuple().digits)<=15 else str(value)
    if isinstance(value,date):return value.isoformat()
    if value=='':return None
    return value


def _verify_summary_sheet(sheet,expected,digits):
    # Compare to the approved amounts independently from the writer's rows.
    seen=set()
    style='#,##0'+('.'+'0'*digits if digits else '')
    for cells in sheet.iter_rows(min_row=2):
        label=cells[0].value
        if label not in expected:continue
        cell=cells[1]
        try:amount=Decimal(str(cell.value))
        except InvalidOperation:amount=None
        require(label not in seen and amount is not None and amount.is_finite()
                and amount==Decimal(expected[label]),f'汇总表的“{label}”有重复或与核验金额不符。',owner='export')
        if cell.data_type=='n':
            require(cell.number_format==style,f'汇总表的“{label}”未按约定精度显示。',owner='export')
        seen.add(label)
    missing=set(expected)-seen
    require(not missing,'汇总表缺少已确认金额：'+'、'.join(sorted(missing)),owner='export')


def _verify_projection(data,basis,settlement,*,parts=None):
    """The workbook writer and readback must not agree on a silently shortened table."""
    references,index=_source_index(basis)
    require(data.get('来源清单')==(index if references else None),
            '来源清单与本版逐笔原件位置不一致。',owner='export')
    detail=data.get('计算明细',[])
    require(len(detail)==len(basis['projects'])+1,'计算明细没有列出所有核算对象。',owner='export')
    header,keys,fields=detail_columns(parts or {},basis)
    require(detail[0]==header,'计算明细表头与本次复核的明细列不一致。',owner='export')
    for n,(key,project) in enumerate(basis['projects'].items(),1):
        source=references[key] if key in references else '\n'.join(project['sources'])
        group=[_cell(project['key_values'][k]) for k in keys]
        amounts=[_cell(project['metrics'][k]) for k in fields]
        require(detail[n]==[key,source,*group,*amounts,_cell(project['alloc'])],
                f'计算明细第{n+1}行核算对象、分组、来源或指标不一致。',owner='export')
    if settlement is None or settlement.get('summary_only'):
        return
    for sheet,items,fields in (
        ('人员汇总',settlement['people'],('id','name','raw','amount','destination')),
        ('逐笔归属',settlement['rows'],('project','person_id','name','share','raw','source')),
    ):
        records=data.get(sheet,[])
        require(len(records)==len(items)+1,f'{sheet}的行数与已复核人员明细不一致。',owner='export')
        for n,item in enumerate(items,1):
            require(records[n]==[_display_source(item,references,basis) if k=='source' else _cell(item[k]) for k in fields],
                    f'{sheet}第{n+1}行与已核对的人员、来源或金额不一致。',owner='export')


def _date_cell(value):
    # Avoid the incompatible 1900 leap day and never truncate a time of day.
    return type(value) is date and value >= date(1900,3,1)


def _guarded_queries(expr, guarded=False):
    """Only a conditionally skipped query may be absent in the execution trace."""
    if not isinstance(expr,dict):
        return
    if guarded and 'query' in expr:
        yield fingerprint(expr['query'])
    for i,child in enumerate(expr.get('args',[])):
        yield from _guarded_queries(child, guarded or (i>0 and expr.get('op') in ('if','and','or')))


def _check_limits(expression):
    """Reject a calculation Excel would repair or truncate on open."""
    if not expression or expression.startswith('=') or len(expression.encode('utf-16-le'))>16_380:
        raise _NotExcel('表达式长度或格式超出 Excel 限制')
    stack=[]
    for token in re.findall(r'"(?:[^"]|"")*"|[A-Z]+\(|[(),]',expression):
        if token.startswith('"'):
            if len(token[1:-1].replace('""','"').encode('utf-16-le'))>510:
                raise _NotExcel('公式中的文本常量超过 Excel 限制')
        elif token.endswith('('):
            stack.append(0 if token=='(' else 1)
            if len(stack)>64:
                raise _NotExcel('公式嵌套过深')
        elif token==')' and stack:
            stack.pop()
        elif token==',' and stack:
            stack[-1]+=1
            if stack[-1]>255:
                raise _NotExcel('公式参数过多')


class _Recalculation(ReportFormulaBook):
    """Excel companion to the approved snapshot. Never execute a model's expression text."""

    def __init__(self, tables, program, basis, plan):
        self.rows = {title: rows for title, rows, _ in tables}
        self.program, self.basis, self.plan = program, basis, plan
        self.digits = plan['digits']
        self.plans = defaultdict(dict)
        self.computed = {}
        self.frozen = 0
        self.expanded = 0
        self.aggregates = 0
        self.sources = {}
        self.inputs = [['核算对象', '指标', '原件位置', '采用值', '取数说明']]
        self.rows['复算取数'] = self.inputs
        self.metrics = list(basis['metric_fields'])
        self.columns = {k: i for i,k in enumerate(self.metrics,1)}
        self.single_row_inputs = {}
        self.guarded = {}
        for k,metric in program.metrics.items():
            self.single_row_inputs[k] = dict(self._direct_fields(metric['expr']))
            self.guarded[k] = set(_guarded_queries(metric['expr']))
        self.detail = [['核算对象', *[basis['metric_fields'][k]+' ('+k+')' for k in self.metrics], '计算说明']]
        self.rows['指标复算'] = self.detail
        self.projects = {}
        self.summary = [['金额项目或人员', '核算记录', 'Excel 复算', '差额', '依据与范围']]
        self.rows['金额复算'] = self.summary

    def value(self, sheet, coord):
        # Evaluate against the exact values the user will see, including the
        # actual previously computed floats rather than the formula cache.
        if (sheet,coord) in self.computed:
            return self.computed[sheet,coord]
        r, c = coordinate_to_tuple(coord)
        value = self.rows[sheet][r-1][c-1]
        if _date_cell(value):
            return to_excel(value)
        if isinstance(value, (Decimal, date)):
            if isinstance(value, date) or isinstance(_cell(value), str):
                raise _NotExcel('日期或超长小数采用原值')
        return _cell(value)

    def _put(self, sheet, col, expression, expected):
        row = len(self.rows[sheet])-1
        cell = get_column_letter(col+1)+str(row+1)
        cache = to_excel(expected) if _date_cell(expected) else _cell(expected)
        if (cache is None or (isinstance(expected,date) and not _date_cell(expected))
                or isinstance(expected, Decimal) and isinstance(cache, str)
                or isinstance(cache, str) and (len(cache)>255 or cache.startswith('#'))):
            raise _NotExcel('原值超出 Excel 可复算类型或精度')
        _check_limits(expression)
        try:
            actual = self.formula(expression, sheet)
        except (Unsupported, XlErr, OverflowError, RecursionError) as exc:
            raise _NotExcel('Excel 无等价算法') from exc
        if type(cache) in (int, float):
            if type(actual) not in (int, float) or Decimal(format(actual, '.15g')) != Decimal(str(cache)):
                raise _NotExcel('Excel 数值精度与原计算不一致')
        elif type(actual) is not type(cache) or actual != cache:
            raise _NotExcel('Excel 结果类型或文本与原计算不一致')
        self.computed[sheet,cell] = actual
        self.plans[sheet][cell] = ('='+expression, cache)

    def _input(self, key, metric, record):
        sig = record.get('id') if record.get('kind') == 'query_ref' else None
        trace = self.basis['trace_pool'][sig] if sig else record
        if trace.get('kind') != 'query':
            return None
        q = trace['query']
        if sig and sig in self.sources:
            return self.sources[sig]
        if len(self.inputs) >= 1_048_576:
            raise _NotExcel('取数依据超出工作表容量')
        # Source matches are established by the engine. An edit cannot be
        # allowed to move a row between customer groups or choose a new rate.
        field = (q.get('value') or {}).get('field') if isinstance(q.get('value'),dict) else None
        items = trace.get('items') or []
        first = items[0] if items else {}
        source = (first.get('cells') or {}).get(field) or first.get('source') or q['dataset']
        count = trace['selected']
        start = len(self.inputs)
        if (field and q['aggregate'] in ('sum','avg','min','max') and count==len(items)>0
                and start+count<1_048_576 and all(isinstance(item['value'],Decimal) for item in items)):
            for item in items:
                self.inputs.append([key,metric,item['cells'].get(field) or item['source'],
                                    item['value'],'本组已核验的匹配行'])
            source = f'取数行 {start+1}–{len(self.inputs)}'
            note = '对已匹配行复算，筛选条件保持原样'
        elif field and q['aggregate']=='unique' and count==1 and len(items)==1:
            note = '按原件绑定。匹配关系已固定'
        else:
            note = f"程序取数 · {q['aggregate']}，匹配 {count} 行。位置列展示首条来源或表编号"
        ref = _ref('复算取数',len(self.inputs),3)
        self.inputs.append([key,metric,source,trace['result'],note])
        if len(self.inputs)>start+1:
            span = _range('复算取数',start,len(self.inputs)-2,3)
            if q['aggregate'] in ('min','max'):
                expression = f"{q['aggregate'].upper()}({span})"
            else:
                expression,_ = decimal_range_formula(span,(item['value'] for item in items),
                                                      average=q['aggregate']=='avg')
            try:
                self._put('复算取数',3,expression,trace['result'])
                self.aggregates += 1
            except _NotExcel as exc:
                self.inputs[-1][-1] = f'程序汇总值（{exc}）'
                self.frozen += 1
        item = (fingerprint(q),ref)
        if sig:
            self.sources[sig] = item
        return item

    @staticmethod
    def _direct_fields(expr):
        """Only simple bound main-table cells may fill a short-circuited IF branch."""
        from bonus_core.engine.award_plan import query
        if not isinstance(expr,dict):
            return
        if 'query' in expr:
            q = expr['query']
            field = q.get('value')
            if isinstance(field,dict) and isinstance(field.get('field'),str):
                name = field['field']
                if expr == query('$project','unique',name,{}):
                    yield fingerprint(q),name
        for child in expr.get('args',[]):
            yield from _Recalculation._direct_fields(child)

    def _complete_inputs(self, key, project, name, queries):
        missing = self.single_row_inputs[name].keys()-queries.keys()
        if not missing or len(project['sources'])!=1:
            return
        context = self.program._contexts[key][0]
        if len(context.project_rows)!=1:
            return
        record = context.project_rows[0]
        require(record.source==project['sources'][0],'原件记录与项目来源不一致。',owner='export')
        for sig in sorted(missing):
            field = self.single_row_inputs[name][sig]
            value = record.values.get(field)
            cell = record.cells.get(field)
            if not cell or value is None or len(self.inputs)>=1_048_576:
                continue
            queries[sig] = _ref('复算取数',len(self.inputs),3)
            self.inputs.append([key,name,cell,value,'原条件未选中，复算时补列同一行的已绑定原值'])

    def _metrics(self):
        for key, project in self.basis['projects'].items():
            i = len(self.detail)
            self.projects[key] = i
            values = project['metrics']
            row = [key, *[values[k] for k in self.metrics], '']
            self.detail.append(row)
            refs = {('ref',k):_ref('指标复算',i,j) for j,k in enumerate(self.metrics,1)}
            queries = {}
            reasons = []
            guarded = []
            precise = {}
            expanded = []
            for name, events in project['traces'].items():
                for event in events:
                    try:
                        item = self._input(key,name,event)
                    except _NotExcel as exc:
                        if not reasons:
                            reasons.append(str(exc))
                        continue
                    if item:
                        sig,ref = item
                        queries[sig] = ref
            for k in self.program.order:
                j = self.columns[k]
                try:
                    self._complete_inputs(key,project,k,queries)
                    expr = self.program.metrics[k]['expr']
                    # An edit that enters an unobserved branch must yield an
                    # Excel error, never a guessed lookup or assumed zero.
                    absent = self.guarded[k].difference(queries)
                    inputs = {**dict.fromkeys(absent,'NA()'),**queries} if absent else queries
                    # Keep a long decimal as text. A later explicit ROUND can
                    # still use the unrounded expression rather than a
                    # truncated cell. The result must pass the same check.
                    inline = self.program.deps[k].intersection(precise) if (
                        isinstance(expr,dict) and expr.get('op')=='round') else set()
                    use = {**refs,**{('ref',r):precise[r] for r in inline}} if inline else refs
                    text = excel_expr(expr,use,{}, {},inputs,self.program.period.label)
                    if (isinstance(values[k],Decimal) and isinstance(_cell(values[k]),str)
                            and len(text)<8190 and k not in self.plan['outputs'] and k!='_sum'):
                        precise[k] = '('+text+')'
                    self._put('指标复算',j,text,values[k])
                    if inline:
                        self.expanded += 1
                        expanded.append(k)
                    if absent:
                        guarded.append(k)
                except _NotExcel as exc:
                    self.frozen += 1
                    reasons.append(f'{k}（{exc}）')
            row[-1] = '程序值，见规则和公式。'+'、'.join(reasons) if reasons else '按本批已匹配原值复算'
            if guarded:
                row[-1] += '。'+'、'.join(guarded)+' 如切换至未取数分支会显示 #N/A，请重新核算'
            if expanded:
                row[-1] += '。'+'、'.join(expanded)+' 直接代入未舍入的原式计算'

    def _summary_row(self, label, amount, sheet, start, stop, col, note):
        row = [label, amount, amount, None, note]
        self.summary.append(row)
        if start > stop:
            row[4] = '无对应明细，保留核算记录'
            row[2] = None
            return
        span = _range(sheet,start,stop,col)
        try:
            values = (r[col] for r in self.rows[sheet][start:stop+1])
            expression,_ = decimal_range_formula(span, values)
            self._put('金额复算',2,f'ROUND({expression},{self.digits})',amount)
            n = len(self.summary)
            self._put('金额复算',3,f'ROUND(C{n}-B{n},{self.digits})',0)
            row[3] = 0
        except _NotExcel as exc:
            row[4] = f'只保留核算记录。{exc}'
            row[2] = None
            self.plans['金额复算'].pop('C'+str(len(self.summary)),None)
            self.frozen += 1

    def _people(self, settlement):
        rows = [['人员标识', '去向', '核算对象', '应归属原值', '计算说明']]
        self.rows['归属复算'] = rows
        groups = defaultdict(list)
        for idx, item in enumerate(settlement['rows'],1):
            groups[item['destination'],item['person_id']].append((idx,item))
        amount_col = self.columns['_sum']
        require(settlement['rounding']['when']=='after_sum' and settlement['rounding']['digits']==self.digits,
                '人员复算需要按本批规定的精度在汇总后舍入。',owner='export')
        for person in settlement['people']:
            identity = person['destination'],person['id']
            start = len(rows)
            items = groups.pop(identity,[])
            require(bool(items),'人员汇总缺少对应的逐笔归属。',owner='export')
            for idx, item in items:
                key = item['project']
                require(item['role_rate']==1 and item['name']==person['name'] and key in self.projects,
                        '直接归属的角色、姓名或核算对象与明细不一致。',owner='export')
                rows.append([person['id'],person['destination'],key,item['raw'],'项目金额 × 已确认份额'])
                share = _ref('逐笔归属',idx,3)
                base = _ref('指标复算',self.projects[key],amount_col)
                try:
                    self._put('归属复算',3,f'{base}*{share}',item['raw'])
                except _NotExcel as exc:
                    rows[-1][-1] = f'程序值（{exc}）'
                    self.frozen += 1
            label = '待分配' if identity[0]=='pending' else '个人'
            self._summary_row(f"{label} · {person['name']}（{person['id']}）",person['amount'],
                              '归属复算',start,len(rows)-1,3,'按人员标识及去向汇总后舍入')
        require(not groups,'逐笔归属存在未列入人员汇总的记录。',owner='export')

    def prepare(self, settlement):
        self._metrics()
        for metric in [*self.plan['outputs'],'_sum']:
            label = self.basis['metric_fields'][metric]
            self._summary_row(label,self.basis['totals'][label],'指标复算',1,len(self.detail)-1,
                              self.columns[metric],'按原始精度逐行累计后舍入')
        if settlement and not settlement.get('summary_only'):
            self._people(settlement)
        yield '金额复算',self.summary,self.digits
        yield '指标复算',self.detail,None
        if '归属复算' in self.rows:
            yield '归属复算',self.rows['归属复算'],None
        yield '复算取数',self.inputs,None


def workbook(path,ev,state,basis,settlement,*,program):
    financial = list(tables(ev,state,basis,settlement))
    plan = state['adaptive_basis_contract']['parts']['formula']
    live = _Recalculation(financial,program,basis,plan)
    companions = list(live.prepare(settlement))
    formula_count = sum(map(len,live.plans.values()))
    data={}
    with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as book:
        head=book.add_format({'bold':True,'bg_color':'#135059','font_color':'#FFFFFF','valign':'vcenter'})
        formula_style=book.add_format({'font_color':'#074D61','bg_color':'#ECF6F7'})
        note=book.add_format({'text_wrap':True,'valign':'vcenter','font_color':'#425866'})
        variance=book.add_format({'font_color':'#912B1B','bg_color':'#FCE2DA','bold':True})
        date_style=book.add_format({'num_format':'yyyy-mm-dd'})
        live_date_style=book.add_format({'num_format':'yyyy-mm-dd','font_color':'#074D61','bg_color':'#ECF6F7'})
        money_style=book.add_format({'num_format':'#,##0'+('.'+'0'*live.digits if live.digits else ''),
                                    'font_color':'#074D61','bg_color':'#ECF6F7'})
        for title,rows,digits in [financial[0],companions[0],*financial[1:],*companions[1:]]:
            sheet=book.add_worksheet(title)
            sheet.freeze_panes(1,1)
            sheet.set_row(0,26)
            sheet.set_column(0,len(rows[0])-1,23)
            sheet.set_column(0,0,32)
            if title in ('核算汇总','计算明细','原文和字段','规则和公式','排除明细'):sheet.set_column(1,1,56)
            if title=='来源清单':sheet.set_column(2,2,82)
            if title=='逐笔归属':sheet.set_column(5,5,56)
            if title in ('原文和字段','规则和公式'):sheet.set_column(2,2,88)
            if title in ('金额复算','归属复算','指标复算','复算取数'):
                sheet.set_column(len(rows[0])-1,len(rows[0])-1,48)
                if title=='复算取数':sheet.set_column(2,2,64)
                sheet.set_tab_color('#18817A')
            if title=='金额复算' and len(rows)>1:
                sheet.conditional_format(1,3,len(rows)-1,3,{'type':'cell','criteria':'!=','value':0,'format':variance})
            formulas=live.plans.get(title,{})
            if title=='材料核对':
                sheet.set_column(1,1,58)
                sheet.set_column(2,2,38)
                sheet.set_column(3,3,80)
            fmt=book.add_format({'num_format':'#,##0'+('.'+'0'*digits if digits else '')}) if digits is not None else None
            data[title]=[]
            for i,row in enumerate(rows):
                actual=[to_excel(x) if title in ('指标复算','复算取数') and _date_cell(x) else _cell(x) for x in row]
                data[title].append(actual)
                for j,value in enumerate(actual):
                    style=head if i==0 else fmt if isinstance(row[j],Decimal) else None
                    if i and title=='人员汇总' and j==2:
                        style=None  # Show the unrounded amount before the rounded payment.
                    if (i and (title,j) in (('计算明细',1),('逐笔归属',5)) and isinstance(value,str)):
                        style=note
                        lines=sum(max(1,(len(part)+25)//26) for part in value.splitlines())
                        sheet.set_row(i,min(395,17*max(1,lines)))
                    if i and j==len(row)-1 and isinstance(value,str) and (
                        title in ('金额复算','指标复算','复算取数','归属复算') or
                        title=='核算汇总' and row[0] in ('如何复算','复算范围')):
                        style=note
                        if len(value)>22:
                            sheet.set_row(i,min(120,17*((len(value)+21)//22)))
                    typed_date=title in ('指标复算','复算取数') and _date_cell(row[j])
                    if typed_date:
                        style=date_style
                    cell=get_column_letter(j+1)+str(i+1)
                    if cell in formulas:
                        expr,cache=formulas[cell]
                        style=live_date_style if typed_date else money_style if title=='金额复算' else formula_style
                        result=sheet.write_formula(i,j,expr,style,cache)
                    else:
                        result=sheet.write(i,j,value,style)
                    if result!=0:
                        raise ProgramError(f'{title}第{i+1}行第{j+1}列超出 Excel 可写范围。',owner='export')
            if len(rows)>1 and title!='核算汇总':sheet.autofilter(0,0,len(rows)-1,len(rows[0])-1)
    book=load_workbook(path,read_only=True,data_only=True)
    cells=0
    try:
        require(book.sheetnames==list(data),'报表页签与实际交付清单不符。',owner='export')
        digits=plan['digits']
        expected=amount_text(basis['totals'],digits)
        display={**expected,**amount_text({COMPONENT_ROUNDING:basis['checks']['component_rounding']},digits)}
        _verify_projection(data,basis,settlement,parts=state['adaptive_basis_contract']['parts'])
        if settlement is not None:
            receipt=state['receipts'].get('settlement_review',{})
            if state['adaptive_basis_contract']['parts']['goal']['mode']=='summary':
                require(receipt.get('verified_totals')==expected,'汇总金额与交付核对记录不一致。',owner='export')
            else:
                display.update(amount_text({label:settlement[key] for label,key in _direct_totals(settlement).items()},digits))
        require('核算汇总' in book.sheetnames,'缺少核算汇总页。',owner='export')
        _verify_summary_sheet(book['核算汇总'],display,digits)
        for title,rows in data.items():
            sheet=book[title]
            require((sheet.max_row,sheet.max_column)==(len(rows),len(rows[0])),title+' 回读行列数不一致。',owner='export')
            for i,(got,want) in enumerate(zip(sheet.rows,rows),1):
                for j,(cell,expected) in enumerate(zip(got,want),1):
                    got_value=to_excel(cell.value) if isinstance(cell.value,date) else cell.value
                    if cell.data_type=='e' or got_value!=expected or isinstance(got_value,bool)!=isinstance(expected,bool):
                        raise ProgramError(f'{title} 第{i}行第{j}列与核算值不一致，未发布。',owner='export')
                    cells+=1
        checked=check_written_formulas(book,live.plans,list(data))
        require(checked==formula_count,'工作簿中公式数量与复算清单不一致。',owner='export')
    finally:
        book.close()
    return {'format':FORMAT,'projects':len(basis['projects']),'people':len(settlement['people']) if settlement else 0,
            'verified_cells':cells,'verified_formulas':checked,'frozen_metrics':live.frozen,
            'expanded_at_rounding':live.expanded,'verified_query_aggregates':live.aggregates,
            'sheets':list(data),'mode':state['adaptive_basis_contract']['parts']['goal']['mode']}
