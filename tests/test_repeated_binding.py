"""Real answers may resolve a repeated check, never a different decision."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bonus_agent.adaptive_questions import (
    attach_question_authority, decision_identity, verified_question_evidence,
)
from bonus_agent.commission_sources import Sheet


def example():
    cat = SimpleNamespace(blocks={}, sheets={
        "S2": Sheet("S2", "shifts.xlsx", "排班", [("区域", "时长"), ("南区", 0)])})
    scope = "current-quarter"
    owner = "reference_mapping"
    question = {"text": "时长为零的第二行是否参加区域核对？", "decision_type": "binding",
                "missing": "未说明时长等于零的记录是否参与本次区域核对。",
                "options": ["纳入核对", "排除后核对"],
                "source": {"sheet": "S2", "column": "B", "row": 2, "value": 0}}
    cells = verified_question_evidence(cat, [question["source"]])
    decision = decision_identity(owner, scope, question, cells)
    answer = {"id": "q-work", "related": owner, "scope_fingerprint": scope, "decision_owner": owner,
              "text": question["text"], "decision_key": decision, "decision_type": "binding",
              "diagnosis": {"missing": question["missing"]}, "options": question["options"].copy(),
              "answer": "排除时长为零的行，负数仍参加核对。", "evidence": deepcopy(cells)}
    attach_question_authority(cat, [answer], scope)
    return cat, question, cells, answer, scope, owner


def test_repeated_row_decision_returns_exact_answer_to_reviewer_only():
    from bonus_agent.adaptive_questions import repeated_binding_feedback
    cat, question, cells, answer, scope, owner = example()
    before = deepcopy(cat.blocks)
    question["options"].reverse()
    result = repeated_binding_feedback(cat, question, cells, [answer], scope=scope, owner=owner)
    assert result["prior_binding"]["answer"] == answer["answer"]
    assert result["prior_binding"]["question"] == answer["text"]
    assert result["source_cells"] == cells and cat.blocks == before
    assert not {"status", "replacement", "patches", "approved", "selected_column"} & result.keys()


@pytest.mark.parametrize("change", ["stale", "superseded", "partial", "message", "withdrawn", "missing",
                                    "decision", "extra", "ambiguous", "owner", "new_scope", "options",
                                    "blank", "missing_original", "different_cell", "different_quote"])
def test_new_decisions_and_superseded_evidence_are_never_answered(change):
    from bonus_agent.adaptive_questions import repeated_binding_feedback
    cat, question, cells, answer, scope, owner = example()
    items = [answer]
    block = cat.blocks["Rans_q-work"]
    if change == "stale":
        block["authority"]["value"] = "已变更"
    elif change == "superseded":
        block["superseded_entirely"] = True
    elif change == "partial":
        block["active_text"] = "仅处理北区"
    elif change == "message":
        question["text"] += "还需要确认按工时折算吗？"
    elif change == "withdrawn":
        answer["withdrawn"] = "原件更新"
    elif change == "missing":
        question["missing"] += "另有以前按全部记录计算的情况。"
    elif change == "decision":
        question["decision_type"] = "identity"
    elif change == "extra":
        cells.append({**cells[0], "file": "shifts.xlsx/排班!B3"})
    elif change == "ambiguous":
        items.append({**answer, "id": "q-other", "answer": "全部参与。"})
    elif change == "owner":
        owner = "scope_mapping"
    elif change == "new_scope":
        scope = "next-quarter"
    elif change == "options":
        question["options"] = ["不纳入核对", "另外核对"]
    elif change == "blank":
        answer["answer"] = " "
    elif change == "missing_original":
        del cat.blocks["Rans_q-work"]
    elif change == "different_cell":
        cells[0]["file"] = "shifts.xlsx/排班!B3"
    elif change == "different_quote":
        cells[0]["quote"] = "-0"
    assert repeated_binding_feedback(cat, question, cells, items, scope=scope, owner=owner) is None
