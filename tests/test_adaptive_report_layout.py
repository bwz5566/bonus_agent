from decimal import Decimal as D

import pytest

from bonus_agent.adaptive_report_layout import report_plan,normalize_aliases,build_report_layout,display_value
from bonus_agent.adaptive_export import validate_layout
from bonus_agent.adaptive_rules import explicit_formulas
from bonus_core.engine.adaptive import ProgramError


def test_report_formula_and_identity_only_read_approved_values():
    rules={
        'a':{'quote':'原始列：合同号、基数（本币，合计）、税前金额','phase':'export'},
        'b':{'quote':'适用比例（税前金额÷基数（本币，合计））、另一个字段','phase':'export'},
        'c':{'quote':'备注列：未回款标记、匹配列（项目编号）','phase':'export'},
        'd':{'quote':'每个角色一组「人名 / 金额」（执行人、支持人）','phase':'export'},
        'e':{'quote':'这两个模块放在最前面；问题、计算链等其他工作表放在后面','phase':'export'},
    }
    # The independent formula parser handles literal labels, including their
    # source qualifiers. Use simple aliases for the actual expression case.
    rules['a']['quote']='原始列：合同号、计算基数、销售金额（本币，合计）、税前金额'
    rules['b']['quote']='适用比例（税前金额÷计算基数）、另一个字段'
    plan=report_plan(rules);assert plan
    assert [x['label'] for x in plan['derived']]==['适用比例']
    assert [x['label'] for x in plan['identity']]==['匹配列（项目编号）']
    assert '销售金额（本币，合计）' in {x['label'] for x in plan['base']}
    basis={'key_fields':['id'],'metric_fields':{'base':'实际计算基数','sale':'销售金额','gross':'实际税前金额','other':'其他','flag':'回款标记'}}
    aliases={'合同号':{'key':'id'},'计算基数':{'ref':'base'},'销售金额（本币，合计）':{'ref':'sale'},
             '税前金额':{'ref':'gross'},'另一个字段':{'ref':'other'},'未回款标记':{'ref':'flag'}}
    layout=build_report_layout(plan,rules,normalize_aliases({'aliases':aliases},plan,basis),basis,None)
    validate_layout(layout,basis)
    expr=next(iter(layout['display_metrics'].values()))['expr']
    p={'metrics':{'base':D('250'),'gross':D('-1.5')},'key_values':{'id':'A'}}
    assert display_value(expr,p)==D('-.006')
    p['metrics']['base']=D(0);assert display_value(expr,p) is None
    assert explicit_formulas('核算类别 | 提成金额：正常奖金、库存+欠款暂扣、合计。')==[]
    assert explicit_formulas('奖金金额 | 销售额*费率')==['销售额*费率']
    bad={'aliases':{**aliases,'合同号':{'ref':'invented'}}}
    with pytest.raises(ProgramError,match='不存在'):
        normalize_aliases(bad,plan,basis)
def test_contiguous_actual_report_field_lists_cannot_be_discarded_as_context():
    from bonus_agent.adaptive_rules import mark_contiguous_report_fields,validate_clause_chunk
    from bonus_agent.adaptive_report_layout import report_plan
    units={f'R{i}':{'file':'output.md','where':f'第{i}行','text':text} for i,text in enumerate([
        '结果固定输出项目核算底稿。',
        '2. 计算列（每列都写成 Excel 公式）：',
        '原始净额、达成比例、达成系数、',
        '计奖金额、待分配金额。',
        '3. 其他业务说明：',
        '附注名称、背景类别'],1)}
    mark_contiguous_report_fields(units)
    assert {k for k,v in units.items() if v.get('report_field_list')}=={'R2','R3','R4'}
    proposals={'units':{k:{'disposition':'context','reason':'模型未识别续行','clauses':[]} for k in units}}
    obligations,_=validate_clause_chunk(units,proposals)
    plan=report_plan(obligations)
    assert {v['label'] for v in plan['base']}=={'原始净额','达成比例','达成系数','计奖金额','待分配金额'}


def test_traceability_and_authorization_sentences_are_not_column_names():
    rules={
        'actual':{'quote':'原始列：任务号、税前金额、进度','phase':'export'},
        'formula':{'quote':'计算列：合计（税前金额×进度）、匹配列（项目编号）','phase':'export'},
        'audit':{'quote':'输出结构以《验收规范.md》原文为准。每项计算公式、参数来源及任务、人员、对账结果均需可追查。上述口径不授权使用参考金额，也不允许跳过结果复核。','phase':'export'},
        'audit_single':{'quote':'记录来源、计算依据、人员及资金结果均需可追溯。','phase':'export'},
    }
    plan=report_plan(rules);assert {c['label'] for c in plan['base']}=={'任务号','税前金额','进度'}
    assert [x['label'] for x in plan['derived']]==['合计']
    assert [x['label'] for x in plan['identity']]==['匹配列（项目编号）']
    basis={'key_fields':['task'],'metric_fields':{'amount':'税前金额','stage':'进度'}}
    candidate={'aliases':{'任务号':{'key':'task'},'税前金额':{'ref':'amount'},'进度':{'ref':'stage'},
        '匹配列（项目编号）':{'key':'invented_id'},'合计':{'ref':'unused'}}}
    repairs=[];aliases=normalize_aliases(candidate,plan,basis,repairs=repairs)
    assert set(aliases)=={'任务号','税前金额','进度'} and len(repairs)==2
    layout=build_report_layout(plan,rules,aliases,basis,None);validate_layout(layout,basis)
    assert {'audit','audit_single'}<=set(layout['rules']) and 'audit' in layout['sections']['trace']['rules']
    assert len(layout['columns'])==5 and all('授权' not in c['label'] for c in layout['columns'])


def test_report_aliases_repair_all_protocol_references_and_actual_requirements_before_review():
    rules={'out':{'quote':'原始列：人员编号、部门、姓名、资格、应发原值、本期实发','phase':'export'}}
    plan=report_plan(rules)
    basis={'key_fields':['recipient'],'metric_fields':{'source:staff:department':'department','source:staff:label':'display_name',
        'eligible':'资格校验（真实原文）','pay_before':'应发原值','pay_final':'本期实发'}}
    requirements={'bindings':[{'label':'本期实发','source':{'ref':'pay_final'},'rules':['out'],'kind':'actual_metric_label'}]}
    candidate={'aliases':{'人员编号':{'ref':'recipient'},'部门':{'key':'department'},'姓名':{'key':'display_name'},
                           '资格':{'key':'eligible'},'应发原值':{'key':'pay_before'}}}
    changes=[];normalized=normalize_aliases(candidate,plan,basis,requirements=requirements,repairs=changes)
    assert normalized=={'人员编号':{'key':'recipient'},'部门':{'ref':'source:staff:department'},'姓名':{'ref':'source:staff:label'},
        '资格':{'ref':'eligible'},'应发原值':{'ref':'pay_before'},'本期实发':{'ref':'pay_final'}}
    assert len(changes)==6
    # The exact same common reference repair also protects the unrestricted
    # layout path, rather than being baked into one scoped report prompt.
    layout=build_report_layout(plan,rules,normalized,basis,None)
    layout['columns'][1]['source']={'key':'department'};validate_layout(layout,basis)
    assert layout['columns'][1]['source']=={'ref':'source:staff:department'}


def test_proved_scalar_intermediate_is_readonly_alias_not_a_display_expression():
    from copy import deepcopy
    from bonus_agent.adaptive_report_layout import verified_alias_review_fields
    from bonus_agent.adaptive_review_packets import project_program_owned_review
    from bonus_agent.recovery import fingerprint

    rules={'out':{'quote':'计算列：应发奖励总额、服务费、订单编号','phase':'export'}}
    plan=report_plan(rules)
    basis={'key_fields':['order'],'metric_fields':{'gross':'奖励总额','pre_debt':'风险后已核算余额','fee':'费用来源'}}
    requirements={'bindings':[{'label':'应发奖励总额','source':{'ref':'pre_debt'},'rules':['out'],
                               'kind':'verified_intermediate_balance','total':'gross','prior_deductions':['risk']},
                              {'label':'订单编号','source':{'key':'order'},'rules':['out'],'kind':'actual_key_label'}]}
    # The real reviewer tried to remove a correct deterministic alias. Its
    # absence must normalize to the same full contract, but the independent
    # editable packet must not invite an edit to that program-owned value.
    candidate={'aliases':{'服务费':{'ref':'fee'}}}
    actual=normalize_aliases(candidate,plan,basis,requirements=requirements)
    fields=verified_alias_review_fields(plan,basis,requirements)
    assert {tuple(f['path']) for f in fields}=={('aliases','应发奖励总额'),('aliases','订单编号')}
    visible,projection=project_program_owned_review(candidate,fields)
    assert visible['aliases']=={'服务费':{'ref':'fee'}}
    assert projection['full_candidate_digest']==fingerprint(candidate)
    assert actual['应发奖励总额']=={'ref':'pre_debt'}
    layout=build_report_layout(plan,rules,actual,basis,None)
    assert next(c for c in layout['columns'] if c['label']=='应发奖励总额')['source']=={'ref':'pre_debt'}
    assert not layout.get('display_metrics')
    invalid=deepcopy(requirements);invalid['bindings'][0]['source']={'ref':'not_a_metric'}
    assert {tuple(f['path']) for f in verified_alias_review_fields(plan,basis,invalid)}=={('aliases','订单编号')}


def test_report_aliases_reject_ambiguous_names_and_return_all_bad_columns():
    rules={'out':{'quote':'原始列：项目号、原始金额、实际金额、说明','phase':'export'}};plan=report_plan(rules)
    basis={'key_fields':['id','same'],'metric_fields':{'one':'same','two':'same','money':'真实金额'}}
    candidate={'aliases':{'项目号':{'ref':'id'},'原始金额':{'ref':'unknown'},'实际金额':{'ref':'same'}}}
    with pytest.raises(ProgramError) as caught:normalize_aliases(candidate,plan,basis)
    detail=caught.value.details
    assert {x['column'] for x in detail['invalid_columns']}=={'原始金额','实际金额'} and detail['missing']==['说明']
    assert candidate['aliases']['项目号']=={'key':'id'}
    assert len(next(x['actual_candidates'] for x in detail['invalid_columns'] if x['column']=='实际金额'))==3
    candidate={'aliases':{'项目号':{'key':'id'},'原始金额':{'ref':'money'},'实际金额':{'ref':'money'},'说明':{'key':'same'},'杜撰列':{'ref':'money'}}}
    with pytest.raises(ProgramError) as caught:normalize_aliases(candidate,plan,basis)
    assert caught.value.details['extra']==['杜撰列']
