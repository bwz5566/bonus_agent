"""Exact native interval-bound ownership and executable edge witnesses."""
from __future__ import annotations

import re
from decimal import Decimal
from bonus_core.engine.intervals import parse_interval
from bonus_core.engine.commission import bracket
from bonus_core.engine.adaptive import ProgramError


def native_interval_layouts(catalog):
    """Discover unambiguous native interval axes; retain actual coordinates.

    No rate or boundary value is manufactured from a model response. The
    model subsequently resolves only the financial method/endpoint policy.
    """
    from bonus_agent.adaptive_rules import normalized
    from bonus_core.dsl.models import to_decimal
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
    from bonus_agent.recovery import fingerprint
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


def _cell_position(catalog, source, *, physical=False):
    """Use canonical coordinates after read_literal has verified the reference."""
    if "sheet" in source:
        from openpyxl.utils import column_index_from_string
        col = source["column"]
        return ("sheet", source["sheet"]), source["row"], column_index_from_string(col) if isinstance(col, str) else col
    if "table" in source:
        t = catalog.table(source["table"])
        if physical and t.physical_sheet is not None:
            return ("sheet", t.physical_sheet.id), source["row"] + t.row_offset, source["column"] + t.col_offset
        return ("table", source["table"]), source["row"], source["column"]
    return None


def _headings(catalog, grid, axis, first, label, rate):
    # A PPT/Word parameter grid owns its first row/column. A sheet can hold
    # several unrelated sections. Never look through other data for a unit.
    kind, name = grid
    header = 1 if kind == "table" else first - 1
    if first <= 1:
        return None, None

    def heading(index):
        row, col = (header, index) if axis == 1 else (index, header)
        if kind == "table":
            return catalog.table(name).cell(row, col)
        sheet = catalog.sheets[name]
        if col > len(sheet.rows[row - 1]):
            return None
        return sheet.literal(row, col, display=True, merge="header")

    return heading(label), heading(rate)


def band_headers(catalog, bands, cells, *, owner, metric):
    """Validate a real grid before pairing sorted bounds with financial values.

    The pair order is immaterial. Repair is possible only for a permutation
    of the complete selected rate references on one unambiguous axis.
    """
    result = [(None, None)] * len(bands)
    groups = {}
    for i, band in enumerate(bands):
        same_table = "table" in band["label"] and band["label"]["table"] == band["rate"].get("table")
        label, rate = (_cell_position(catalog, band[k], physical=not same_table) for k in ("label", "rate"))
        if label and rate and label[0] == rate[0]:
            groups.setdefault(label[0], []).append((i, label, rate))

    for grid, pairs in groups.items():
        # Coordinates are (grid, row, column). Find the axis along which the
        # labels vary. A single pair must share exactly one coordinate.
        axes = [axis for axis in (1, 2)
                if len({a[3-axis] for _, a, _ in pairs}) == 1
                and (len({a[axis] for _, a, _ in pairs}) > 1
                     or all(a[axis] == b[axis] and a[3-axis] != b[3-axis] for _, a, b in pairs))]
        if len(axes) != 1:
            # Nonrectangular bands may be assembled from separate blocks.
            # Check each aligned pair without guessing a common table axis.
            if len(pairs) > 1:
                for i, _, _ in pairs:
                    result[i], = band_headers(catalog, [bands[i]], [cells[i]], owner=owner, metric=metric)
                continue
            axis = None
        else:
            axis, = axes
        wrong = next((i for i, a, b in pairs if not axis or a[axis] != b[axis] or a[3-axis] == b[3-axis]), None)
        if wrong is not None:
            label, loc1, raw, loc2 = cells[wrong]
            details = dict(failure_code="physical_band_pair", label_source=loc1, rate_source=loc2,
                           actual_label=str(label), actual_raw=str(raw), band_index=wrong)
            if axis and len(pairs) == len(bands) and len({b[3-axis] for _, _, b in pairs}) == 1:
                rates = {b[axis]: i for i, _, b in pairs}
                if (len(rates) == len(pairs) == len({a[axis] for _, a, _ in pairs})
                        and set(rates) == {a[axis] for _, a, _ in pairs}
                        and all(a[3-axis] != b[3-axis] for _, a, b in pairs)
                        and not any("line" in band[k] for band in bands for k in ("label", "rate"))):
                    details["rate_order"] = [rates[a[axis]] for _, a, _ in pairs]
            raise ProgramError(
                f"档位「{label}」在 {loc1}，引用的费率「{raw}」在 {loc2}，两个位置没有对齐。"
                "请核对各档对应的费率，竖表按同一行配对，横表按同一列配对。",
                owner=owner, metric=metric, kind="binding", location=loc2, details=details)
        first = min(a[axis] for _, a, _ in pairs)
        for i, a, b in pairs:
            result[i] = _headings(catalog, grid, axis, first, a[3-axis], b[3-axis])
    return result


def physical_heading_unit(heading):
    """Recognize a stated scale, never infer one from the numeric values."""
    from bonus_agent.adaptive_role_units import heading_unit
    from bonus_agent.adaptive_rules import normalized
    if heading is None:
        return None
    if unit := heading_unit(heading):
        return unit
    text = normalized(heading).replace("萬", "万").replace("億", "亿")
    m = re.search(r"(?:^|\(|单位:|單位:)(万元|亿元|万|亿|元)\)?$", text)
    if m:
        return {"万": "wan", "亿": "yi", "元": "raw"}[m[1][0]]
    return None


def parameter_headings(catalog, source):
    """Only physical axis labels can declare a numeric parameter's scale."""
    address = _cell_position(catalog, source)
    if address is None or "line" in source:
        return []
    (kind, name), row, col = address
    evidence = []
    if kind == "table":
        tab = catalog.table(name)
        if row > 1 and col <= len(tab.rows[0]):
            evidence.append((tab.cell(1, col), tab.location(1, col)))
        if col > 1:
            evidence.append((tab.cell(row, 1), tab.location(row, 1)))
    else:
        from openpyxl.utils import get_column_letter
        sheet = catalog.sheets[name]
        # No search for percent signs elsewhere in the sheet. A title,
        # blank separator or unrelated section is not a parameter header.
        def add(r, c):
            if c <= len(sheet.rows[r-1]):
                label = sheet.preview_cell(r, c, display=True, merge="header")
                if physical_heading_unit(label):
                    evidence.append((sheet.literal(r, c, display=True, merge="header"),
                                     f"{sheet.file}/{sheet.name}!{get_column_letter(c)}{r}"))

        if row > 1:
            h = max((r for r in sheet.header_candidates(8) if r < row), default=row-1)
            if (row - h <= 200 and all(len(sheet.rows[r-1]) >= col and sheet.rows[r-1][col-1] not in (None, "")
                                       for r in range(h+1, row))):
                add(h, col)
        if col > 1:
            add(row, 1)
    return [dict(label=str(value), location=location, unit=unit)
            for value, location in evidence if (unit := physical_heading_unit(value))]


def wrong_bound_dimension(label, declared, candidate, interpretation):
    """A written suffix sets its own scale, but intervals must parse in the right dimension."""
    from bonus_agent.adaptive_rules import normalized
    if not declared or declared == candidate:
        return False
    text = normalized(label)
    if not re.search(r"[%‰万亿元萬億]", text):
        return True
    if interpretation != "intervals":
        return False
    ratios = ("percent", "permille")
    label_is_ratio = bool(re.search(r"[%‰]", text))
    return (declared in ratios) == label_is_ratio and (candidate in ratios) != label_is_ratio


def native_form_key(schedule):
    """Match the same native cells independently of representation and order."""
    layout = schedule.get("layout")
    try:
        if isinstance(layout, dict) and "table" in layout:
            if layout["orientation"] == "rows":
                return tuple(sorted((layout["table"], r, layout["band_column"], r, layout["rate_column"])
                                    for r in layout["rows"]))
            if layout["orientation"] == "columns":
                return tuple(sorted((layout["table"], layout["band_row"], c, layout["rate_row"], c)
                                    for c in layout["columns"]))
        if "bands" in schedule:
            pairs = []
            for item in schedule["bands"]:
                a, b = item["label"], item["rate"]
                if a["table"] != b["table"] or "line" in a or "line" in b:
                    return None
                pairs.append((a["table"], a["row"], a["column"], b["row"], b["column"]))
            return tuple(sorted(pairs)) or None
    except (KeyError, TypeError):
        # read_schedules validates malformed or non-table references.
        return None
    return None


def determined_native_bound_unit(form,percent_axis):
    from bonus_agent.adaptive_rules import normalized
    declared=physical_heading_unit(form['axis'])
    if declared in ('wan','yi') and not percent_axis:return declared
    if percent_axis:
        return 'permille' if declared=='permille' or declared is None and any('‰' in normalized(x) for x in form['labels']) and not any('%' in normalized(x) for x in form['labels']) else 'percent'
    if declared=='raw' or all(re.search(r'万|亿|元|萬|億',str(x)) for x in form['labels']):return 'raw'
    return None


def determined_native_rate_unit(form,*,raw_factor=False):
    """The actual value header/values have their own unit, never the axis's."""
    from bonus_agent.adaptive_rules import normalized
    if declared:=physical_heading_unit(form['rate_label']):return declared
    if all('%' in normalized(x) for x in form['rates']):return 'percent'
    if all('‰' in normalized(x) for x in form['rates']):return 'permille'
    if raw_factor:return 'raw'
    return None


def native_rate_floor_evidence(boundary,rule_quotes):
    """A proved lowest-factor lookup, not a negative monetary amount policy."""
    if not boundary or not boundary['rows'] or not rule_quotes:return None
    row=boundary['rows'][0];anchor=Decimal(row['lower']) if row['lower'] is not None else Decimal(0)
    probe=min(Decimal('-0.01'),anchor-Decimal('0.01'))
    return {'rule_quotes':dict(rule_quotes),'first_actual_label':row['original_label'],'first_actual_raw_rate':row['raw_physical_rate'],
        'normalized_below_first_probe':str(probe),'lookup_below':'first',
        'amount_negative':'error','meaning':'output=rate按below选档；低于首档（包括实际适用的负观测）仍取首档系数。negative仅控制output=amount时的负金额乘算。此费率表没有授权负金额乘算，使用合法error值而非null；不影响任何rate查表。查不到观测值的业务兜底另在实际指标公式执行。'}


def verify_native_rate_floor_execution(schedule,proof,*,owner,schedule_id):
    if not proof:return
    probe=Decimal(proof['normalized_below_first_probe'])
    if schedule.method!='whole' or schedule.below!='first' or schedule.negative!='error' or not probe<schedule.steps[0][0] or bracket(probe,schedule.steps)!=schedule.steps[0]:
        raise ProgramError('原文已确定的最低系数取档与实际查表合同不一致',owner=owner,kind='binding',metric=schedule_id,
            details={'failure_code':'native_lowest_rate_execution','actual_floor':proof,'actual_steps':schedule.steps})


def native_boundary_evidence(form,bound_unit,*,endpoint=None,continuous_amount=False):
    """Actual lower-index semantics, not a model-generated upper-flag list.

    Unknown shared whole-rate endpoints remain editable and require actual
    authority. The unbounded first band has no lower endpoint to decide.
    Explicit marks on either adjacent row always outrank the default.
    """
    units={'raw':'元','wan':'万','yi':'亿','percent':'%','permille':'‰'}
    if bound_unit not in units:return None
    try:
        physical=[(parse_interval(label,percent=bound_unit in ('percent','permille'),unit=units[bound_unit]),rate,index)
            for index,(label,rate) in enumerate(zip(form['labels'],form['rates']))]
        physical.sort(key=lambda x:(x[0].lower is not None,x[0].lower or Decimal(0)))
    except (ValueError,TypeError):return None
    rows=[];fixed=[];probes=[]
    for i,(iv,rate,physical_index) in enumerate(physical):
        prev=physical[i-1][0] if i else None
        marks=[x for x in (iv.include_lower,not prev.include_upper if prev and prev.include_upper is not None else None) if x is not None]
        if marks and any(x!=marks[0] for x in marks):return None  # real validator reports the physical conflict
        if i==0 and iv.lower is None:flag=True;reason='首档无实际下界；该布尔值只是内部统一表示'
        elif marks:flag=marks[0];reason='本档明确下界或前一档明确上界确定'
        elif i and endpoint is not None:flag=endpoint['default_shared'];reason='当前实际授权的共享端点规则'
        elif continuous_amount:flag=True;reason='原文超额累进连续金额的确定性共享端点表示'
        else:flag=None;reason='真实原文尚未确定此下界归属；需要核对业务口径'
        fixed.append(flag)
        rows.append({'sorted_index':i,'physical_index':physical_index,'original_label':iv.label,'lower':str(iv.lower) if iv.lower is not None else None,
          'upper':str(iv.upper) if iv.upper is not None else None,'explicit_lower_inclusive':iv.include_lower,
          'explicit_upper_inclusive':iv.include_upper,'program_lower_inclusive':flag,'raw_physical_rate':str(rate),'reason':reason})
        if i and flag is not None and iv.lower is not None:
            owner=i if flag else i-1;chosen=physical[owner]
            probes.append({'lower_includes_index':i,'exact_normalized_boundary':str(iv.lower),'lower_inclusive_of_current_row':flag,
                'selected_sorted_row_index':owner,'selected_original_label':chosen[0].label,'selected_physical_raw_rate':str(chosen[1]),
                'previous_original_label':prev.label,'current_original_label':iv.label,'reason':reason})
    return {'meaning':'includes[i]表示按下界升序的本档是否包含其下界；不是本档上界。false时恰好等于本档下界由前一档承担。首档无界的布尔值只作内部表示。',
        'bound_unit':bound_unit,'fixed_lower_inclusions':fixed,'rows':rows,'exact_boundary_probes':probes,
        'all_lower_flags_determined':all(type(x) is bool for x in fixed),
        'actual_endpoint_rule_ids':list(endpoint.get('rules',[])) if endpoint else []}


def verify_native_boundary_execution(schedule,proof,*,owner,schedule_id):
    """Recheck fixed physical boundaries with the actual compiled lookup."""
    if proof is None:return
    steps=schedule.steps
    for item in proof['exact_boundary_probes']:
        boundary=Decimal(item['exact_normalized_boundary']);index=item['selected_sorted_row_index']
        if not 0<=index<len(steps) or bracket(boundary,steps)!=steps[index]:
            raise ProgramError('原文已确定的实际阶梯端点与编译后的真实选档不一致',owner=owner,kind='binding',metric=schedule_id,
                details={'failure_code':'native_boundary_execution','actual_boundary':item,'actual_steps':steps})
