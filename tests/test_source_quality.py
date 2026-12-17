from decimal import Decimal
from openpyxl import load_workbook
import pytest
from tests.test_goal_award import launch, Script
from bonus_agent import case as cs, commission_revision as revision


class PerLine(Script):
    def __init__(self,total):
        super().__init__()
        self.total=total

    def respond(self,node,data):
        answer=super().respond(node,data)
        if node=='award/binding':
            answer['keys']=['ROW']
        if node=='basis_review':
            answer['checked_total']=self.total
        return answer


@pytest.mark.parametrize("option,amount,lines",[(0,'19.00',4),(1,'9.00',3)])
def test_exact_duplicate_requires_scoped_decision_then_replays(tmp_path,option,amount,lines):
    script=PerLine(amount)
    run,out=launch(tmp_path,script)
    src=tmp_path/'明细.xlsx'
    book=load_workbook(src)
    book.active.append(['A',100,'甲'])
    book.save(src)
    raw=src.read_bytes()
    first=run()
    assert first.status=='NEEDS_CONFIRMATION',first.error
    assert not (out/'总额预核算.xlsx').exists()
    q,=first.pending
    assert q['decision_type']=='source_quality'
    assert '19.00' in q['diagnosis']['impact'] and '9.00' in q['diagnosis']['impact']
    assert '第2' in q['text'] and '5' in q['text']
    seen=len(script.calls)
    assert run().status=='NEEDS_CONFIRMATION'
    assert len(script.calls)==seen
    resp=run(answers=[dict(id=q['id'],answer=option,answered_by='离线验收')])
    assert resp.status=='AWAITING_TOTAL_CONFIRMATION',resp.error
    state=revision.state_of(cs.load_case(out))
    assert Decimal(state['basis_view']['pool'])==Decimal(amount)
    assert state['basis_view']['checks']['population_rows']==lines
    assert script.calls.count('award/goal')==1
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'离线验收')
    final=run()
    assert final.status=='OK',final.error
    from bonus_agent.commission_report import reexport_fixed_case
    reexport_fixed_case(out,'离线验收')
    assert src.read_bytes()==raw
    w=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    assert len(list(w['计算明细'].values))==lines+1
    assert '材料核对' in w.sheetnames
    w.close()
