"""Distinguish an input checklist from arithmetic on the values it names."""
from __future__ import annotations

from datetime import datetime
import re
from unicodedata import normalize

from bonus_core.data.period import Period


def _compact(text):
    return re.sub(r'\s+', '', normalize('NFKC', text)).replace('–', '-').replace('−', '-')


_LABEL = re.compile(r'(?:(?:获取|提取|采集|收集|导入|准备|读取)(?:原始|业务)?(?:数据|资料|材料|文件)|'
                    r'(?:原始|业务|输入)?(?:数据|资料|材料|文件)(?:来源|清单|准备|获取|采集)|数据源|取数(?:来源|清单|说明)?)')
_OBJECT = re.compile(r'(?:表|单|清单|明细|台账|台帐|名册|文件|报文|记录|数据集|档案)$')
_VALUE = re.compile(r'金额|余额|单价|数量|销量|销售额|回款额|应收额|净额|收入|成本|利润|税额|折扣|'
                    r'补贴|费用|奖金|佣金|提成|比例|费率|汇率|基数|天数|日期|系数|合计|小计|总计|总额|扣减')


def named_category_labels(cells):
    if len(cells) < 3 or cells[0] not in {'岗位', '角色', '职级', '类别', '类型', '品类', '部门'}:
        return False
    labels = cells[1:]
    return len(set(labels)) == len(labels) and all(
        re.fullmatch(r'[\u3400-\u9fff]+(?:/[A-Z]{2,12})?', label) and not _VALUE.search(label)
        for label in labels)


def named_category_axis(cells, following):
    """Only a labeled category axis backed by multiple dense percentage rows."""
    if len(following) < 2 or not named_category_labels(cells):
        return False
    return all(len(row) == len(cells) and str(row[0] or '').strip()
               and all(re.fullmatch(r'\d+(?:\.\d+)?%', _compact(str(v))) for v in row[1:])
               for row in following[:2])


_TIMESTAMP = re.compile(r'(\d{4}-\d{2}-\d{2})(?:T?(\d{2}:\d{2}:\d{2}(?:\.\d+)?))?')
_CELL_DATES = re.compile(r'(?:[\w]{0,24}(?:第\d+(?:-\d+)?行)?[A-Z]{1,3}\d*:'
                         r'\d{4}-\d{2}-\d{2}){1,4}')
_UNIT_VALUE = re.compile(r'\d+(?:,\d{3})*(?:\.\d+)?(?:万|千)?(?:元|支|件|套|台|个|吨|公斤|箱|笔|次)/(?:人|年|季|月|日|天|件|支|小时)')
_DURATION_PAIR = re.compile(r'(?:\d+(?:\.\d+)?%)?[\u3400-\u9fff]{1,10}\d+(?:-\d+)?天/'
                            r'[\u3400-\u9fff]{1,10}\d+(?:-\d+)?天(?:\(\w+\))?')


def document_literal(value):
    """Full, whitespace-normalized values only. Never remove an operand."""
    if m := _TIMESTAMP.fullmatch(value):
        try:
            datetime.fromisoformat(m[1] + ('T' + m[2] if m[2] else ''))
            return True
        except ValueError:
            return False
    return bool(_CELL_DATES.fullmatch(value) or _UNIT_VALUE.fullmatch(value)
                or _DURATION_PAIR.fullmatch(value)
                or re.fullmatch(r'第\d+(?:-\d+)?行(?:[A-Z]{1,3}列\d{2}-\d{2})?', value)
                or re.fullmatch(r'(?:签名|签字|填写\w{1,15})/日期', value)
                or re.fullmatch(r'[#\w][\w.#()-]*\.(?:xlsx?|xlsm|csv|docx?|pptx?|pdf)', value, re.I))


def literal_fragment(proposed, raw):
    """A cropped citation cannot turn a date or a file name into a formula."""
    return any(proposed in field and document_literal(field)
               for field in re.split(r'[|=。;；\n]', raw))


def acquisition_list(text):
    """Recognize only complete labelled rows with documentary operands.

    A source verb alone cannot exempt an expression. Require a physical
    list, no assignment, condition or numeric operands, and at least one
    document name in the joined group. Keep the original source immutable.
    """
    if '|' not in text or '\n' in text.strip() or not any(x in text for x in '+-＋－–−'):
        return None
    raw = _compact(text).rstrip('。')
    if raw.count('|') != 1:
        return None
    label, body = raw.split('|')
    if not _LABEL.fullmatch(label) or not re.fullmatch(r'[\w:、,+-]+', body):
        return None
    if re.search(r'公式|计算|核算基数|相减|合并金额|求和|取差|若|除外|剔除|不含|排除|仅限|'
                 r'同比|环比|对比|增量|扣除|减去|减免|不计|分摊|汇总|筛选|仅取|只取|不参与|按比例', body):
        return None
    prefix, sep, items = body.rpartition(':')
    if sep and (not prefix or not re.fullmatch(r'\w+', prefix)):
        return None
    entries = re.split('[,、]', items)
    joined = False
    for entry in entries:
        parts = re.split(r'[+-]', entry)
        if any(not re.fullmatch(r'[^\W\d_][\w]{0,48}', p) for p in parts):
            return None
        if len(parts) == 1:
            continue
        # A bare difference between two collections may express exclusion.
        if '-' in entry and ('+' not in entry or re.search(r'[上本当下前后去](?:期|年|月|季)', entry)):
            return None
        documents = [p for p in parts if _OBJECT.search(p)]
        if (not documents or any(_VALUE.search(p) for p in parts if p not in documents)
                or any(not re.search(r'[\u3400-\u9fff]', p) for p in parts)):
            return None
        if len(documents) != len(parts) and (not prefix or len(entries) < 2):
            return None
        joined = True
    if not joined:
        return None
    return {'source_description': prefix, 'entries': entries}


def _declared_period(text):
    # Only a leading scope declaration. A date in an example, a shipping
    # history or an eligibility window is not an accounting period.
    m = re.match(r'^(?:本次|本批)?(?:核算|统计|计奖|考核)?(?:范围|期间|周期)[:为]'
                 r'(\d{4})(?:年?([Qq][1-4])|年(\d{1,2})月?(?:[-~至到](\d{1,2})月)?)'
                 r'(?=$|[,。;])', _compact(text))
    if not m:
        return None
    try:
        year, quarter, start, end = m.groups()
        return Period.parse(year + quarter if quarter else f'{year}-{start}~{year}-{end or start}')
    except ValueError:
        return None


def annotate_acquisitions(units, period):
    """Attach only active, case-local scope evidence to relative intake notes."""
    lists = {}
    declarations = []
    for uid, unit in units.items():
        unit.pop('input_checklist', None)
        if any(unit.get(k) for k in ('structural_header','administrative_preamble','superseded_entirely',
                                     'illustrative_example','report_field_list','report_declaration')):
            continue
        raw = unit.get('active_text',unit['text'])
        if not unit.get('authority') and (proof := acquisition_list(raw)):
            lists[uid] = proof
        if period and (declared := _declared_period(raw)):
            declarations.append((uid, declared, raw))
    if not lists:
        return
    window = period if isinstance(period, Period) else Period.parse(period)
    for uid, proof in lists.items():
        units[uid]['input_checklist'] = proof
        if not re.search(r'上(?:一)?(?:季度?|个月|月|年度?|期)', proof['source_description']):
            continue
        if not window or not declarations:
            continue
        if all(d.start == window.start and d.end == window.end for _,d,_ in declarations):
            sid, _, quote = declarations[0]
            proof['accounting_scope'] = {'unit':sid, 'file':units[sid]['file'], 'where':units[sid]['where'],
                                         'quote':quote, 'start':window.start.isoformat(), 'end':window.end.isoformat()}


def input_clause(source, listing):
    raw = source.get('active_text', source['text'])
    meaning = '按原件获取和关联资料，清单中的连接符不用于数值计算。取数要求为' + raw
    scope = source.get('input_checklist', {}).get('accounting_scope')
    if scope and listing['source_description']:
        meaning += (f"。本批核算范围另见{scope['file']}第{scope['where']}处，"
                    f"从{scope['start']}到{scope['end']}。取数说明不能单独改变这个期间，另有明确历史数据要求的仍须核对。")
    return {'quote':raw, 'kind':'policy', 'level':'source', 'operation':'binding', 'meaning':meaning}
