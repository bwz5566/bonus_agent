from copy import deepcopy

import pytest


def fixture():
    # No expected money or fixture-specific metric IDs are used as evidence.
    plan={'gross':'g','risk':'r','normal':'n','labels':{'gross':'提成总金额','risk':'呆滞+逾期暂扣'},'ids':{'gross':'new_total'}}
    rules={
        'g':{'quote':'提成总金额 | 阶梯提成*渠道系数*客户系数*质量系数','formula':'阶梯提成*渠道系数*客户系数*质量系数'},
        'r':{'quote':'每个项目先算呆滞+逾期暂扣=提成总额×(1−库存系数)+提成总额×(1−逾期系数)','formula':'提成总额*(1-库存系数)+提成总额*(1-逾期系数)'},
        'n':{'quote':'没有欠款的项目：正常分配=提成总额-呆滞+逾期暂扣','formula':'提成总额-呆滞+逾期暂扣'},
        'base':{'quote':'阶梯提成 | 按区域对应超额累进阶梯比例计算'},
    }
    metrics={'base_m':{'label':'阶梯提成（原文超额累进）','type':'number','expr':{'tier':{'output':'amount','schedule':'s','value':{'ref':'base'}}},'rules':['base']}}
    for key,label in [('channel','渠道达成'),('client','客户达成'),('quality','质量率'),('inventory','呆滞库存'),('overdue','逾期应收款')]:
        rid='src_'+key
        field=label if label.endswith('率') else label+'比例'
        rules[rid]={'quote':field+' | 取实际比例，缺值匹配系数指定1'}
        tier={'tier':{'output':'rate','schedule':key,'value':{'ref':key+'_ratio'}}}
        metrics[key]={'label':label+'系数','type':'number','rules':[rid],
                      'expr':{'op':'if','args':[{'op':'is_missing','args':[{'ref':key+'_ratio'}]},{'num':'1'},tier]}}
        metrics[key+'_ratio']={'label':label+'比例','type':'number','rules':[rid],'expr':{'op':'div','args':[{'ref':'a'},{'ref':'b'}]}}
    return plan,rules,{'metrics':metrics}


def test_source_operand_contract_repairs_result_self_reference_and_separates_formulas():
    from bonus_agent.adaptive_funding import residual_operand_contract, normalize_residual_operand_binding, residual_operand_review_fields
    from bonus_agent.adaptive_rules import parse_literal_formula

    p,r,a=fixture();proof=residual_operand_contract(p,r,a)
    assert proof['gross_symbols']['required_names']==['阶梯提成','渠道系数','客户系数','质量系数']
    assert proof['risk_symbols']['required_names']==['提成总额','库存系数','逾期系数']
    v={'gross_symbols':{'提成总金额':{'ref':'new_total'}},'risk_symbols':{'提成总额':{'ref':'new_total'},'库存系数':{'ref':'inventory_ratio'},'逾期系数':{'ref':'overdue'}},'freeze_flag':'bool'}
    normalize_residual_operand_binding(v,proof)
    assert v['gross_symbols']=={n:{'ref':m} for n,m in [('阶梯提成','base_m'),('渠道系数','channel'),('客户系数','client'),('质量系数','quality')]}
    assert v['risk_symbols']=={n:{'ref':m} for n,m in [('提成总额','new_total'),('库存系数','inventory'),('逾期系数','overdue')]}
    assert v['freeze_flag']=='bool' and parse_literal_formula(r['g']['formula'],v['gross_symbols'])
    assert parse_literal_formula(r['r']['formula'],v['risk_symbols'])
    fields=residual_operand_review_fields(proof)
    assert set(tuple(f['path']) for f in fields)=={('gross_symbols',),('risk_symbols',)}
    again=deepcopy(v);normalize_residual_operand_binding(again,proof);assert again==v
    # Program-owned complete maps may be omitted from the model response.
    empty={};normalize_residual_operand_binding(empty,proof);assert empty=={k:v[k] for k in ('gross_symbols','risk_symbols')}


def test_ambiguous_subject_or_rate_not_proved_is_not_forced():
    from bonus_agent.adaptive_funding import residual_operand_contract, normalize_residual_operand_binding, residual_operand_review_fields

    p,r,a=fixture();r['extra']={'quote':'渠道特殊比例 | 按实际特殊比例匹配系数'}
    a['metrics']['extra']={**a['metrics']['channel'],'label':'渠道特殊系数','rules':['extra']}
    proof=residual_operand_contract(p,r,a);assert '渠道系数' not in proof['gross_symbols']['fixed']
    assert len(proof['gross_symbols']['candidates']['渠道系数'])==2
    v={'gross_symbols':{'渠道系数':{'ref':'extra'},'编造结果':{'ref':'new_total'}},'risk_symbols':{}}
    normalize_residual_operand_binding(v,proof)
    assert v['gross_symbols']['渠道系数']=={'ref':'extra'} and '编造结果' not in v['gross_symbols']
    assert ('gross_symbols','渠道系数') not in {tuple(f['path']) for f in residual_operand_review_fields(proof)}
    from bonus_core.engine.adaptive import ProgramError
    ambiguous={'gross_symbols':{'渠道系数':{'ref':'extra'},'渠道 系数':{'ref':'channel'}}}
    with pytest.raises(ProgramError,match='互相冲突'):normalize_residual_operand_binding(ambiguous,proof)
    # Even the only actual candidate may have a concrete scope qualifier.
    # A generic channel factor cannot be silently bound to "special".
    stronger=deepcopy(a);stronger['metrics'].pop('channel')
    scoped=residual_operand_contract(p,r,stronger)['gross_symbols']
    assert len(scoped['candidates']['渠道系数'])==1 and '渠道系数' not in scoped['fixed']
    # A ratio or amount with a similar display name is not an actual rate.
    a['metrics'].pop('extra');a['metrics']['channel']['expr']={'op':'div','args':[{'ref':'m'},{'ref':'n'}]}
    assert '渠道系数' not in residual_operand_contract(p,r,a)['gross_symbols']['fixed']
    a['metrics']['channel']['expr']={'tier':{'output':'amount','schedule':'s','value':{'ref':'ratio'}}}
    assert '渠道系数' not in residual_operand_contract(p,r,a)['gross_symbols']['fixed']


def test_literal_operand_names_handle_function_and_numeric_constants_without_guessed_values():
    from bonus_agent.adaptive_funding import literal_operand_names
    assert literal_operand_names('ROUND(销售额*费率-手续费,2)')==['销售额','费率','手续费']
    assert literal_operand_names('IF(总额<=0,0,总额*1.2%)')==['总额']
    assert literal_operand_names('总额*(1-系数)（补充规则说明第13行）')==['总额','系数']
    assert literal_operand_names('总额*') is None
