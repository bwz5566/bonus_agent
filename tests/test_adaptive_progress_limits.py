from types import SimpleNamespace
from copy import deepcopy

from bonus_agent.adaptive_limits import request_allowance,next_output_floor,DEFAULT_MODEL_STEPS
from bonus_agent.adaptive_source_semantics import verified_report_formula_contexts
from bonus_agent.adaptive_rules import mark_contiguous_report_fields
import pytest
from bonus_agent.context import guard_packet,ContextBudgetError
from bonus_agent.adaptive_compiler import preflight_rule_candidate,canonicalize_reviewed_rule_proposals
from bonus_agent.adaptive_recovery import effective_repair_conflicts
from bonus_agent.commission_sources import Catalog


def test_wider_actual_output_and_wall_allowance_respects_known_provider_and_context():
    model=SimpleNamespace(think_max_tokens=16384,think_timeout=300,timeout=120,max_input_tokens=100000)
    packet={'messages':[{'role':'user','content':'实际公式独立核验'}]}
    wall,output=request_allowance(model,think=True,semantic=True,packet=packet)
    assert (wall,output)==(600,32768)
    assert request_allowance(model,think=True,semantic=True,packet=packet,length_floor=next_output_floor(output))[1]==65536
    model._max_output_tokens=20000
    assert request_allowance(model,think=True,semantic=True,packet=packet,length_floor=65536)[1]==20000
    model._ctx=10000
    _,limited=request_allowance(model,think=True,semantic=True,packet=packet,length_floor=65536)
    assert 0<limited<10000;guard_packet(packet,model,output_tokens=limited)
    model._ctx=2000
    _,too_small=request_allowance(model,think=True,semantic=True,packet=packet)
    with pytest.raises(ContextBudgetError):guard_packet(packet,model,output_tokens=too_small)
    assert DEFAULT_MODEL_STEPS==2000


def test_verified_report_expression_proof_is_scoped_to_actual_report_columns_and_standard_role_product():
    units={
        'H':{'file':'output.md','where':'第1行','text':'结果固定输出核算底稿和人员汇总'},
        'C':{'file':'output.md','where':'第2行','text':'计算列（每列写成Excel公式）：'},
        'D':{'file':'output.md','where':'第3行','text':'合同基数、原奖励金额、显示比率（原奖励金额÷合同基数）、'},
        'P':{'file':'output.md','where':'第4行','text':'分配列：人员姓名；金额写成公式（合同可分配奖金金额 × 岗位费率 × 个人份额）'},
        'Q':{'file':'output.md','where':'第5行','text':'分配列：金额写成公式（合同可分配奖金金额 × 岗位费率 × 个人份额 × 0.5）'},
        'X':{'file':'business.md','where':'第1行','text':'合同基数、原奖励金额、显示比率（原奖励金额÷合同基数）、'},
    }
    mark_contiguous_report_fields(units)
    proof=verified_report_formula_contexts(units)
    assert set(proof)=={'D','P'}
    assert proof['D']['execution']=='export_display_metric' and proof['D']['derived_columns'][0]['formula']=='原奖励金额÷合同基数'
    assert proof['P']['execution']=='export_verified_role_contribution'


def test_report_formula_review_kind_is_preserved_without_changing_actual_execution():
    quote='分配列：人员姓名；金额写成公式（合同可分配奖金金额 × 岗位费率 × 个人份额）'
    expression='金额写成公式（合同可分配奖金金额 × 岗位费率 × 个人份额）'
    units={'U':{'file':'output.md','where':'第3行','text':quote}}
    prior={'units':{'U':{'disposition':'output','reason':'实际输出',
        'clauses':[{'quote':'分配列：人员姓名','meaning':'原件人员列','kind':'output','level':'report','operation':'report'},
                   {'quote':expression,'meaning':'实际公式','kind':'policy','level':'report','operation':'report'}]}}}
    preflight_rule_candidate(units,prior);requested=deepcopy(prior);requested['units']['U']['clauses'][1]['kind']='formula'
    change=deepcopy(requested);w=preflight_rule_candidate(units,change)
    assert 'U' in w['verified_report_formula_contexts']
    assert change['units']['U']['clauses'][1]['kind']=='formula'
    assert not effective_repair_conflicts(prior,requested,change)
    again=deepcopy(change);preflight_rule_candidate(units,again);assert again==change
    ca,a,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,prior['units'])
    cb,b,_=canonicalize_reviewed_rule_proposals(Catalog([]),units,change['units'])
    assert ca==cb and a==b and all(r['phase']=='export' and not r.get('formula') for r in b.values())
    echo=deepcopy(change);echo['units']['U']['clauses'][1]['formula']='合同可分配奖金金额*岗位费率*个人份额'
    preflight_rule_candidate(units,echo);assert echo==change
