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
