from decimal import Decimal as D

import pytest
from openpyxl import Workbook

from tools.verify_monthly_commission import check_book


def test_verify_workbook_distinguishes_debt_from_net_and_detects_a_cent(tmp_path):
    workbook = Workbook()
    main = workbook.active
    main.title = '提成奖核算底稿'
    main.append(['键', '提成总额','呆滞+逾期暂扣','应发提成总额','欠款不发放','分配提成金额','项目舍入差额'])
    main.append(['frozen',100,15,85,85,0,0])
    main.append(['available',200,50,150,0,150,0])
    summary = workbook.create_sheet('核算汇总')
    summary.append(['类别','金额','去向'])
    totals = {'分配':D(150),'风险':D(65),'欠款':D(85),'合计':D(300)}
    for key,amount in totals.items():
        summary.append([key,amount])
    summary.append(['项目舍入原值差额',0])
    summary['A9']='甲'
    summary['B9']=150
    summary['C9']='实名人员'
    path = tmp_path/'result.xlsx'
    workbook.save(path)
    basis = {'totals':totals, 'pool':D(150), 'projects':{
        'frozen':dict(total=D(100),hold=D(15),payable=D(0),debt=D(85),alloc=D(0),round_delta=D(0)),
        'available':dict(total=D(200),hold=D(50),payable=D(150),debt=D(0),alloc=D(150),round_delta=D(0))}}
    settlement = {'people':[dict(name='甲',amount=D(150),destination='person')],
                  'rows':[dict(project='available', raw=D(150)),dict(project='frozen',raw=D(0))],
                  'residual':D(0)}
    summary['A10']='舍入尾差（不转加个人）'
    summary['B10']=0
    workbook.save(path)
    assert check_book(path,basis,settlement)==12
    for cell, label in [('B6','项目舍入'), ('B10','舍入尾差')]:
        summary[cell]=0.01
        workbook.save(path)
        with pytest.raises(ValueError,match=label):
            check_book(path,basis,settlement)
        summary[cell]=0
    summary['B9']=150.01
    workbook.save(path)
    with pytest.raises(ValueError,match='人员'):
        check_book(path,basis,settlement)
    summary['B9']=150
    main['D2']=0
    workbook.save(path)
    with pytest.raises(ValueError,match='应发提成总额'):
        check_book(path,basis,settlement)


@pytest.mark.parametrize('sign', [1,-1])
def test_project_rounding_reconciles_before_individual_rounding(sign):
    from tools.verify_monthly_commission import project_rounding
    # Per-project rounding may add or subtract a cent even if every row is correct.
    projects={k:dict(total=sign*D('13.005'),hold=sign*D(3),debt=D(0),
                     payable=sign*D('10.005'),alloc=sign*D('10.01'),round_delta=sign*D('0.005'))
              for k in ('first','second')}
    basis=dict(projects=projects,pool=sign*D('20.02'))
    assert project_rounding(basis)==(sign*D('20.01'),sign*D('0.01'))
    projects['first']['round_delta']=D(0)
    projects['second']['round_delta']=sign*D('0.01')
    with pytest.raises(ValueError, match='first.*项目舍入'):
        project_rounding(basis)
