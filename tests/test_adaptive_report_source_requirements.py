from copy import deepcopy

from hypothesis import given, strategies as st
import pytest

from bonus_agent.adaptive_compiler import preflight_rule_candidate
from bonus_agent.adaptive_review_packets import project_program_owned_review,validate_projected_review_patch
from bonus_agent.adaptive_rules import mark_contiguous_report_fields,verified_report_field_requirements,verified_rule_route_review_fields
from bonus_agent.adaptive_source_semantics import source_rule_review_instructions
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def source(text,line):return {'file':'new_department_report.md','where':f'第{line}行','text':text}


def report_units(header):
    units={'A':source('一、奖金核算底稿',1),'B':source(header,2),
           'C':source('业务编号、应发金额、部门名称、人员编号、',3),
           'D':source('归属金额、待分配余额、备注。',4)}
    mark_contiguous_report_fields(units)
    return units


def context():return {'disposition':'context','reason':'模型误认作标题','clauses':[]}


@given(st.sampled_from(['每列都写成 Excel 公式','所有计算列必须使用Excel公式','各字段均保留Excel公式','每个单元格都写为Excel公式']),
       st.sampled_from(['','，引用本行单元格、参数表和参考数据表','，能看出计算过程','，不要只写结果值']))
def test_explicit_format_heading_has_its_own_proved_output_responsibility(directive,suffix):
    text=f'2. 计算列（{directive}{suffix}）：';units=report_units(text)
    assert 'report_field_list' in units['B']
    proof=verified_report_field_requirements(units)
    req=proof['B'];assert req['requirement_type']=='formula_column_format'
    assert req['actual_quote']==text and req['actual_source_digest']==fingerprint(text)
    assert req['does_not_add_money_or_new_formula']
    assert set(req['linked_physical_field_units'])=={'C','D'}
    packet={'units':{k:context() for k in units}}
    preflight_rule_candidate(units,packet)
    assert packet['units']['B']['disposition']=='output'
    assert packet['units']['B']['clauses'][0]['quote']==text
    fields=verified_rule_route_review_fields(units,packet,report_requirements=proof)
    view,projection=project_program_owned_review(packet,fields)
    assert view['units']['B']=={} and projection['full_candidate_digest']==fingerprint(packet)
    assert {f['path'][-1] for f in fields if f['path'][:2]==['units','B']}=={'disposition','reason','clauses'}
    bad={'status':'REVISE','patches':[{'op':'set','path':['units','B','clauses'],'value':[]}]}
    with pytest.raises(ProgramError) as ex:validate_projected_review_patch(bad,projection,owner='scope_mapping',task='rule',candidate=packet)
    assert ex.value.details['actual_program_owned_field']['source']['actual_quote']==text
    assert '父标题并非纯标题' in source_rule_review_instructions({'units':units,'program_verified_report_field_requirements':proof})


def test_pure_heading_is_not_an_independent_output_requirement_and_child_is():
    units=report_units('2. 计算列：')
    proof=verified_report_field_requirements(units)
    assert 'B' not in proof
    assert proof['C']['requirement_type']=='report_field_names'
    assert proof['C']['actual_report_heading']['where']=='第2行'
    assert proof['C']['actual_quote']==units['C']['text']
    assert verified_report_field_requirements({'C':units['C']})=={}
    assert verified_report_field_requirements({'C':units['C']},all_units=units)['C']==proof['C']


@pytest.mark.parametrize('heading',[
    '2. 计算列（每列都写成 Excel 公式，项目额外扣减50元）：',
    '2. 计算列（每列都写成 Excel 公式，按实际系数支付）：',
    '2. 计算列（每列都写成 Excel 公式，含税金额=销售额*费率）：',
    '2. 计算列（Excel公式示意，仅供参考）：',
    '2. 计算列（每列都写成 Excel 公式）：金额=销售额*费率、姓名',
])
def test_mixed_or_unsupported_heading_not_frozen_as_display_only(heading):
    units=report_units(heading)
    assert 'B' not in verified_report_field_requirements(units)


def test_readonly_proof_requires_exact_canonical_candidate_and_current_source():
    units=report_units('2. 计算列（每列都写成 Excel 公式，能看出计算过程）：')
    proof=verified_report_field_requirements(units)
    packet={'units':{k:context() for k in units}};preflight_rule_candidate(units,packet)
    altered=deepcopy(packet);altered['units']['B']['clauses'][0]['meaning']='未审核的新计算条件'
    fields=verified_rule_route_review_fields(units,altered,report_requirements=proof)
    assert not any(f['path'][:2]==['units','B'] and f['source']['kind']=='actual_report_field_requirement' for f in fields)
    changed=deepcopy(units);changed['B']['text']+='新条件'
    fields=verified_rule_route_review_fields(changed,packet,report_requirements=proof)
    assert not any(f['path'][:2]==['units','B'] and f['source']['kind']=='actual_report_field_requirement' for f in fields)
