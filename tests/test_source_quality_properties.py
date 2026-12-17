"""Core invariants and source adapters for local calculation reviews."""
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from hypothesis import given, strategies as st
from bonus_core.engine.source_quality import SourceLine, inspect_lines, unknown_marker
from bonus_core.engine.amounts import verify_amounts
from bonus_agent.commission_grid import bind, header_row
from bonus_agent.commission_sources import Sheet
from bonus_agent.source_quality import (
    resolve, SourceDecisionRequired, record_quality, KEEP, ONCE, EXCLUDE, INCLUDE, report_rows,
)


def line(n, value, marker=''):
    return SourceLine(f'原单.xlsx/业务!{n}', ('编号','净额'), (value, 10), marker)


@given(st.lists(st.integers(-3,3),min_size=1,max_size=40))
def test_exact_repeats_never_discard_a_distinct_line(values):
    rows=[line(i+2,x) for i,x in enumerate(values)]
    assert inspect_lines(rows)==inspect_lines(reversed(rows))
    omit={loc for issue in inspect_lines(rows) for loc in issue.candidates}
    assert len(omit)==len(values)-len(set(values))
    assert [r.cells[0] for r in rows if r.source not in omit]==list(dict.fromkeys(values))


@given(st.lists(st.integers(-10**8,10**8),max_size=120))
def test_signed_allocations_cannot_hide_a_cent(values):
    series=[Decimal(x)/100 for x in values]
    correct=sum(series,Decimal(0))
    verify_amounts(series,correct,digits=2)
    with pytest.raises(ValueError):
        verify_amounts(series,correct+Decimal('.01'),digits=2)


def test_ids_and_nonfinancial_columns_matter():
    assert not inspect_lines([line(1,'01'),line(2,'1'),line(3,1),line(4,True)])
    assert not inspect_lines([line(1,'A'),replace(line(2,'A'),schema=('地点','单价'))])
    with pytest.raises(ValueError,match='同一来源'):
        inspect_lines([line(1,'A'),line(1,'A')])


@pytest.mark.parametrize('value',[0,0.3,'','  ','-1.3201','1E+4',None,'剔除'])
def test_numeric_or_known_markers_do_not_prompt(value):
    assert unknown_marker(value,['剔除'])==''


def test_status_outside_policy_cannot_silently_count():
    assert unknown_marker('待核实',['剔除'])=='待核实'


def test_titles_rebind_but_ambiguous_headers_fail_closed():
    s=Sheet('S1','新材料.xlsx','销售',[(None,),('年度销售明细表',),('汇率','销售金额'),(7,100)])
    assert bind(s,['fx','amount'])=={'sheet':'S1','header_row':3,'columns':{'fx':'A','amount':'B'}}
    s.rows=[('仅限本月销售明细表',),*s.rows[2:]]
    assert header_row(s)==1
    with pytest.raises(ValueError):
        bind(s,['amount'])
    s.rows=[('销售金额','销售金额(本位币)'),(1,2)]
    with pytest.raises(ValueError):
        bind(s,['amount'])


def simulate(rows, questions=(), scope='current', expected=None, rejected=False):
    def run(removed):
        if removed and rejected:raise ValueError('外部对账不一致')
        included={r.source:{'alloc':Decimal(10)} for r in rows if r.source not in removed}
        pool=Decimal(len(included)*10)
        return None,{'projects':included,'pool':pool,'totals':{'本批':pool}}
    return resolve(rows,run(set()),run,scope=scope,questions=questions,expected=expected)


def pending(rows,**kwargs):
    with pytest.raises(SourceDecisionRequired) as ask:
        simulate(rows,**kwargs)
    return ask.value.question


def test_exclusion_applies_before_duplicate_grouping_and_does_not_leak():
    rows=[line(2,'A','待核实'),line(3,'A','待核实'),line(4,'B')]
    q=pending(rows)
    assert q['options']==[INCLUDE,EXCLUDE]
    keep=dict(q,answer=INCLUDE)
    ask=pending(rows,questions=[keep])
    assert ask['options']==[KEEP,ONCE]
    (_,b),proof=simulate(rows,[dict(q,answer=EXCLUDE)])
    assert b['pool']==10 and len(proof['excluded'])==2
    other=pending(rows,questions=[keep],scope='other')
    assert other['id']!=q['id']
    (_,b),proof=simulate(rows,[keep,dict(ask,answer=ONCE)])
    assert b['pool']==20 and len(proof['excluded'])==1
    with pytest.raises(ValueError):
        simulate(rows,[keep,dict(ask,answer=KEEP)],expected=proof)
    with pytest.raises(ValueError):
        simulate(rows,[],expected=proof)


def test_rejected_recomputation_does_not_authorize_removal():
    rows=[line(2,'A'),line(3,'A')]
    q=pending(rows,rejected=True)
    assert q['options']==[KEEP] and '外部对账不一致' in q['diagnosis']['impact']
    assert pending(rows,questions=[dict(q,answer='同意')],rejected=True)['id']==q['id']
    changed=pending(rows,questions=[dict(q,answer=KEEP)])
    assert changed['id']!=q['id'] and changed['options']==[KEEP,ONCE]
    assert pending(rows,questions=[dict(changed,answer=ONCE,withdrawn='过期')])['id']==changed['id']


def test_negative_date_interval_is_visible_without_changing_any_money():
    state={'adaptive_basis_contract':{'parts':{}}}
    basis={'projects':{'x':{'metrics':{'age':-2,'cost':-9},'sources':['单据!17'],'alloc':Decimal(-9)}}}
    program=SimpleNamespace(metrics={'age':{'label':'合同天数','expr':{'op':'days_between'}},
                                     'cost':{'label':'成本','expr':{'op':'sub'}}})
    record_quality(state,basis,program)
    info=report_rows(state)
    assert len(info)==2 and '合同天数 -2 天' in info[1][-1] and '成本' not in info[1][-1]
    assert basis['projects']['x']['alloc']==-9


def test_web_displays_case_local_details_and_requires_an_explicit_choice():
    from bonus_agent.web import render_business_question_details, _answer_updates, IncompleteAnswer
    q=pending([line(2,'A','<待核实>'),line(3,'B')])
    html=render_business_question_details(q)
    assert '第2行' in html and '10.00' in html and '<待核实>' not in html
    with pytest.raises(IncompleteAnswer):
        _answer_updates([q],{'text_'+q['id']:'随便'},'离线')
    _answer_updates([q],{'ans_'+q['id']:'1'},'离线')
    assert q['answer']==EXCLUDE
