"""A prior column choice may inform one review. It never approves a binding."""

from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_questions import binding_answer_feedback, verified_question_evidence
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.extract_rules import Question


def example():
    cat = Catalog([])
    cat.sheets["S8"] = Sheet("S8", "维修记录.xlsx", "工单", [
        ("工单", "日期", "班组", "状态", "班组", "类别", "班组"),
        ("X01", "2027-05-03", "派修一组", "完成", "检修二组", "检修", "复查三组"),
    ])
    cells = verified_question_evidence(cat, [{"sheet": "S8", "row": 2, "column": "C", "value": "派修一组"}])
    assert len(cells) == 1
    options = ["取C列班组作为team_id/计奖班组", "取E列班组作为team_id/计奖班组"]
    answered = Question(
        id="q-maintenance", text="维修工单的两个班组字段中，哪个作为计奖班组？",
        related="reference_mapping", decision_owner="reference_mapping", decision_type="binding",
        scope_fingerprint="may-work-orders", decision_key="work-order-team",
        options=options, answer=options[1], answered_by="测试", evidence=deepcopy(cells),
    )
    request = {"decision_type": "binding", "text": "本批工单应按哪一列确定计奖班组？",
               "options": ["以S8的E列作为计奖班组", "以S8的C列作为计奖班组"]}
    return dict(questions=[request], citations=[cells], existing=[answered],
                scope=answered.scope_fingerprint, owner="scope_mapping")


def feedback(args):
    before = deepcopy(args)
    result = binding_answer_feedback(**args)
    assert args == before
    return result


@pytest.mark.parametrize("reverse, note, third", [
    (False, "", False),
    (True, "；补充说明：按完工时实际归属核对。", False),
    (False, "", True),
])
def test_already_answered_choice_is_only_read_only_review_evidence(reverse, note, third):
    args = example()
    old = args["existing"][0]
    if reverse:
        args["owner"] = "reference_mapping"
        old.decision_owner = old.related = "scope_mapping"
    if third:
        old.options.append("取G列班组作为team_id/计奖班组")
        args["questions"][0]["options"].insert(0, "以S8的G列作为计奖班组")
    old.answer += note
    result = feedback(args)
    assert isinstance(result, dict) and result
    rendered = json.dumps(result, ensure_ascii=False)
    assert old.text in rendered and old.answer in rendered
    assert not {"status", "patches", "replacement", "approved"}.intersection(result)


@pytest.mark.parametrize("change", [
    "another_owner", "wrong_previous_owner", "withdrawn", "new_scope", "empty_scope", "unanswered",
    "wrong_type", "wrong_previous_type", "extra_question", "no_question", "other_prior_choice", "free_text",
    "unmarked_appendix", "ambiguous_original",
])
def test_no_authority_from_unrelated_or_ambiguous_history(change):
    args = example()
    old = args["existing"][0]
    if change == "another_owner":
        args["owner"] = "project_policy"
    elif change == "wrong_previous_owner":
        old.decision_owner = "roster"
    elif change == "withdrawn":
        old.withdrawn = "更换材料"
    elif change == "new_scope":
        args["scope"] = "june-work-orders"
    elif change == "empty_scope":
        args["scope"] = old.scope_fingerprint = ""
    elif change == "unanswered":
        old.answer = None
    elif change == "wrong_type":
        args["questions"][0]["decision_type"] = "policy"
    elif change == "wrong_previous_type":
        old.decision_type = "identity"
    elif change == "extra_question":
        args["questions"] *= 2
        args["citations"] *= 2
    elif change == "no_question":
        args["questions"] = args["citations"] = []
    elif change == "other_prior_choice":
        args["existing"].append(old.model_copy(update={"id": "q-second", "answer": old.options[0]}))
    elif change == "free_text":
        old.answer = "一般看E列，但这批还需核实"
    elif change == "unmarked_appendix":
        old.answer += "或由负责人另定"
    elif change == "ambiguous_original":
        old.options[0] = "取C列或E列作为计奖班组"
    assert feedback(args) is None


@pytest.mark.parametrize("change", [
    "no_cells", "changed_cell", "changed_value", "additional_cell", "invalid_new", "invalid_old",
    "non_cell", "unpaired",
])
def test_only_the_same_verified_physical_evidence_is_eligible(change):
    args = example()
    previous, current = args["existing"][0].evidence, args["citations"][0]
    if change == "no_cells":
        previous.clear()
        current.clear()
    elif change == "changed_cell":
        current[0]["file"] = "维修记录.xlsx/工单!C3"
    elif change == "changed_value":
        current[0]["quote"] = "派修三组"
    elif change == "additional_cell":
        current.append({**current[0], "file": "维修记录.xlsx/工单!E2", "quote": "检修二组"})
    elif change == "invalid_new":
        current[0]["ok"] = False
    elif change == "invalid_old":
        previous[0]["ok"] = False
    elif change == "non_cell":
        current[0]["kind"] = previous[0]["kind"] = "original_quote"
    elif change == "unpaired":
        args["citations"].clear()
    assert feedback(args) is None


@pytest.mark.parametrize("options", [
    ["以S8的C列作为计奖班组"],
    ["以S8的C列作为计奖班组", "以S8的G列作为计奖班组"],
    ["以S8的C列作为计奖班组", "取C列班组作为计奖班组"],
    ["取C列或E列作为计奖班组", "取E列作为计奖班组"],
    ["取C列作为计奖班组", "另行核实"],
    ["取C列", "取E列"],
    ["取C列作为派单班组", "取E列作为派单班组"],
    ["取C列作为计奖班组", "取E列作为派单班组"],
])
def test_evidence_alone_does_not_resolve_a_different_target_or_choice(options):
    args = example()
    args["questions"][0]["options"] = options
    assert feedback(args) is None

@pytest.mark.parametrize("negative", [True, False])
def test_disjoint_cell_or_negative_choice(negative):
    args = example()
    if negative:
        args["questions"][0]["options"][0] = "不取E列作为计奖班组"
    else:
        other = {**args["citations"][0][0], "file": "维修记录.xlsx/工单!G2"}
        args["existing"][0].evidence = [other]
        args["citations"] = [[other]]
    assert feedback(args) is None
