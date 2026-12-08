"""Only actual current-period missing-share branches may block finance."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bonus_agent.commission_sources import Sheet


QUOTE='《分配名单.xlsx》D列有文字时按姓名及比例，D列为空时按B/C中的现有姓名（单一姓名100%）；若D空且有多个不同姓名但没有比例，不猜测分配，及时向财务确认。'
QUESTION={'text':'D列为空且B/C列有多个不同姓名但没有比例时，应该如何确定各自分配比例？','decision_type':'identity',
          'options':['第一个姓名100%','两人均分','等待明确比例']}
EVIDENCE=[{'kind':'original_quote','ok':True,'file':'本期规则.md / 第4行','quote':'若D空且有多个不同姓名但没有比例，不猜测分配，及时向财务确认。'}]


def fixture(extra=()):
    rows=[('日期','参与人1','参与人2','角色分配比例','业务号'),
          (202701,'甲',None,None,'1'),(202701,'乙','乙',None,'2'),(202701,None,None,None,'3'),
          (202701,'甲','乙','甲50%，乙50%','4'),(202612,'甲','乙',None,'5'),*extra]
    sheet=Sheet('S1','分配名单.xlsx','名单',rows)
    unit={'file':'本期规则.md','where':'第4行','text':QUOTE}
    return SimpleNamespace(sheets={'S1':sheet},blocks={'R1':unit})


def test_untriggered_current_share_branch_is_proven_without_new_financial_answer():
    from bonus_agent.adaptive_questions import deferred_untriggered_recipient_share_question,annotate_recipient_share_branch_proofs
    cat=fixture();w=deferred_untriggered_recipient_share_question(cat,QUESTION,EVIDENCE,'2027-01')
    assert w['eligible_rows']==4 and w['missing_share_rows']==3 and w['one_name_rows']==2 and w['no_name_rows']==1 and w['triggered_rows']==0
    assert w['name_columns']==['B','C'] and w['share_column']=='D' and w['actual_pool_not_changed'] is True
    assert w['decision_confirmed'] is False and 'answer' not in w
    annotate_recipient_share_branch_proofs(cat,cat.blocks,'2027-01')
    assert cat.blocks['R1']['current_recipient_share_branch_proof']==w


@pytest.mark.parametrize('extra',[
    (202701,'甲','乙',None,'real_conflict'),
    (202701,'甲、乙',None,None,'multi_names_in_one_cell'),
    (202701,'甲 乙',None,None,'possibly_multi_names_in_one_cell'),
    (None,'甲','乙',None,'unknown_period'),
])
def test_real_or_unprovable_recipient_conflict_is_not_withdrawn(extra):
    from bonus_agent.adaptive_questions import deferred_untriggered_recipient_share_question
    assert deferred_untriggered_recipient_share_question(fixture([extra]),QUESTION,EVIDENCE,'2027-01') is None


def test_source_period_question_and_sheet_scope_must_all_be_actual_and_unique():
    from bonus_agent.adaptive_questions import deferred_untriggered_recipient_share_question
    fn=deferred_untriggered_recipient_share_question;cat=fixture()
    assert fn(cat,QUESTION,[{**EVIDENCE[0],'ok':False}],'2027-01') is None
    assert fn(cat,QUESTION,EVIDENCE,'2027-02') is None
    assert fn(cat,{**QUESTION,'text':QUESTION['text']+' 同时确认费率单位？'},EVIDENCE,'2027-01') is None
    assert fn(cat,{**QUESTION,'text':QUESTION['text']+' 同一项目多行的姓名也需处理吗？'},EVIDENCE,'2027-01') is None
    assert fn(cat,{**QUESTION,'text':'D列为空由哪个部门负责？'},EVIDENCE,'2027-01') is None
    duplicate=deepcopy(cat.sheets['S1']);duplicate.id='S2';duplicate.name='另一个名单';cat.sheets['S2']=duplicate
    assert fn(cat,QUESTION,EVIDENCE,'2027-01') is None
