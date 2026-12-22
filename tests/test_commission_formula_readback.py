"""Workbook publication must check all recorded formulas and cached results."""
from decimal import Decimal
from pathlib import Path

import pytest
import xlsxwriter
from openpyxl import load_workbook

from openpyxl.utils import get_column_letter
from bonus_agent.commission_export import _checked_cached_rows, _checked_people_rows, _require_calculations
from bonus_agent.adaptive_report_eval import check_written_formulas


def build(path: Path, *, fault=""):
    plan = {
        "角色分配": {(2, 8): ("=E2*F2*G2", 5), (3, 8): ("=E3*F3*G3", -7.1)},
        "项目": {(2, 1): ('=IF(A1=0,"",A1)', ""), (2, 2): ('="一组"', "一组")},
        "分月核对": {(2, 3): ("=SUM(A2:B2)", 0.01)},
    }
    with xlsxwriter.Workbook(path) as wb:
        sheet = wb.add_worksheet("角色分配")
        sheet.write_row(1, 4, [10, 0.5, 1])
        sheet.write_formula("H2", "=E2*F2*G2", None, 5)
        if fault != "missing":
            sheet.write_row(2, 4, [-14.2, 0.5, 1])
            if fault == "literal":
                sheet.write_number("H3", -7.1)
            else:
                sheet.write_formula("H3", "=E2*F2*G2" if fault=="formula" else "=E3*F3*G3",
                                    None, 7.1 if fault=="cache" else -7.1)
        if fault == "extra":
            sheet.write_formula("I3", "=H3", None, -7.1)
        sheet = wb.add_worksheet("项目")
        sheet.write_formula("A2", '=IF(A1=0,"",A1)', None, 0 if fault=="zero" else "")
        sheet.write_formula("B2", '="一组"', None, "二组" if fault=="label" else "一组")
        sheet = wb.add_worksheet("分月核对")
        sheet.write_formula("C2", "=SUM(A2:B2)", None, 0.02 if fault=="month" else 0.01)
        plain = wb.add_worksheet("来源")
        plain.write("A1", "基数")
        if fault=="literal_sheet":
            plain.write_formula("A2", "=0", None, 0)
    return {title:{get_column_letter(c)+str(r):value for (r,c),value in grid.items()}
            for title,grid in plan.items()}


@pytest.mark.parametrize("fault,location", [
    ("missing","角色分配!H3"), ("literal","角色分配!H3"),
    ("formula","角色分配!H3"), ("cache","角色分配!H3"),
    ("zero","项目!A2"), ("label","项目!B2"),
    ("literal_sheet","来源!A2"),("extra","角色分配!I3"), ("month","分月核对!C2"),
    ("",""),
])
def test_readback_checks_every_coordinate_including_last_row(tmp_path, fault, location):
    path = tmp_path / "fixture.xlsx"
    plan = build(path, fault=fault)

    def read():
        wb=load_workbook(path,read_only=True,data_only=True)
        try:
            for title,expected in plan.items():
                assert list(_checked_cached_rows(wb[title],expected))
            assert check_written_formulas(wb,plan,["角色分配","项目","分月核对","来源"])==5
        finally:
            wb.close()

    if location:
        with pytest.raises(ValueError, match=location):
            read()
    else:
        read()


@pytest.mark.parametrize("fault,location", [
    ("category", "A9:C9"), ("name", "A10:C10"), ("amount", "B9"),
    ("extra", "A11"), ("missing", "A10:C10"), ("", ""),
])
def test_people_rows_check_recipients_and_sumif_categories(fault, location):
    people = [
        dict(name="测试员工", destination="person", amount=Decimal("12.34")),
        dict(name="待分组", destination="group", amount=Decimal("-1.20")),
    ]
    rows = [("测试员工", 12.34, "实名人员"), ("待分组", -1.2, "待分配")]
    if fault == "category":
        rows[0] = ("测试员工", 12.34, "待分配")
    if fault == "name":
        rows[1] = ("另一组", -1.2, "待分配")
    if fault == "amount":
        rows[0] = ("测试员工", 12.35, "实名人员")
    if fault == "extra":
        rows.append(rows[0])
    if fault == "missing":
        rows.pop()
    summary = [()] * 8 + rows + [("实名人员合计", 12.34)]
    if location:
        with pytest.raises(ValueError, match="核算汇总!" + location):
            _checked_people_rows(summary, people)
    else:
        assert _checked_people_rows(summary, people) == rows


@pytest.mark.parametrize('sheet,address', [('提成奖核算底稿','C3'),('核算汇总','B5'),('核算汇总','B10'),('角色分配','H2')])
def test_required_plan_cannot_drop_project_summary_or_person_formulas(sheet,address):
    summary=[('标题',)]+[('指标',)]*4+[(name,) for name in
        ('实名人员合计','待分配合计','舍入尾差（不转加个人）','分配合计（含待分配及尾差）','可分配金额核对差额')]
    planned={'提成奖核算底稿':{'C2','C3'},'核算汇总':{f'B{i}' for i in range(2,11)},'角色分配':{'H2'}}
    _require_calculations(planned,2,{2},summary,True)
    planned[sheet].remove(address)
    with pytest.raises(ValueError):
        _require_calculations(planned,2,{2},summary,True)
