from types import SimpleNamespace

from bonus_agent.adaptive_limits import request_allowance,next_output_floor,DEFAULT_MODEL_STEPS
from bonus_agent.adaptive_source_semantics import verified_report_formula_contexts
from bonus_agent.adaptive_rules import mark_contiguous_report_fields
from bonus_agent.context import guard_packet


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
