"""Exact native interval-bound ownership and executable edge witnesses."""
from __future__ import annotations

import re
from decimal import Decimal
from bonus_core.engine.intervals import parse_interval
from bonus_core.engine.commission import bracket
from bonus_core.engine.adaptive import ProgramError


def determined_native_bound_unit(form,percent_axis):
    from bonus_agent.adaptive_role_units import heading_unit
    from bonus_agent.adaptive_rules import normalized
    declared=heading_unit(form['axis'])
    if percent_axis:
        return 'permille' if declared=='permille' or declared is None and any('‰' in normalized(x) for x in form['labels']) and not any('%' in normalized(x) for x in form['labels']) else 'percent'
    if declared=='raw' or all(re.search(r'万|亿|元|萬|億',str(x)) for x in form['labels']):return 'raw'
    return None


def determined_native_rate_unit(form,*,raw_factor=False):
    """The actual value header/values have their own unit, never the axis's."""
    from bonus_agent.adaptive_role_units import heading_unit
    from bonus_agent.adaptive_rules import normalized
    if declared:=heading_unit(form['rate_label']):return declared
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
