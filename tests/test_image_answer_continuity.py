"""Carry only an already verified physical decoration across a policy edit."""

from copy import deepcopy
import hashlib
from types import SimpleNamespace

import pytest

from bonus_agent.adaptive_questions import decision_identity, question_scope, attach_question_authority
from bonus_agent.adaptive_rules import attach_image_authority
from bonus_agent.extract_rules import Question
from bonus_agent.image_answer_continuity import retain_image_confirmations
from bonus_agent.parsing.docs import CURRENT_SOURCE_READER
from bonus_agent.source_integrity import material_source_proof


YES = "确认列出的图像仅为装饰或说明，不含核算规则"
NO = "包含或可能包含规则，需要补充可读取原件"
EXPIRED = "本批材料、核算期间或适用规则已变化，原答复保留历史；须按新版本重新核对"


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def question(scope, evidence, *, answered):
    q = Question(text="请核对这组图像是否含有实际核算规则", options=[YES, NO],
                 decision_owner="scope_mapping", related="scope_mapping", decision_type="material",
                 scope_fingerprint=scope, evidence=evidence, diagnosis={"missing": "核实图像用途"})
    q.decision_key = decision_identity(q.related, scope, {**q.model_dump(), **q.diagnosis}, evidence)
    q.id = "q-" + q.decision_key[:12]
    if answered:
        q.answer, q.answered_by, q.answered_at = YES, "当班审核人", "2027-06-01"
    return q


def fixture(*, resumed=False):
    filename = "外勤制度.pptx"
    files = {filename: digest(b"deck"), "工单.xlsx": digest(b"orders")}
    period = "2027-05"
    old_scope = question_scope(files, period, [], "")
    rules = [{"owner": "coefficient_policy", "kind": "adaptive_clause", "statement": "本期无预算按零计"}]
    new_scope = question_scope(files, period, rules, "new")
    blob = b"decorative-mark"
    images = [{"file": filename, "where": f"第{i}页/图", "digest": digest(blob)} for i in range(1, 4)]
    catalog = SimpleNamespace(reader_version=CURRENT_SOURCE_READER, physical_source_digest=digest(b"sources"),
                              physical_images=tuple(deepcopy(images)), blocks={}, decorative_blocks=[],
                              image_sources={(i["file"], i["where"]): (blob, "image/png") for i in images},
                              unreadable_blocks=deepcopy(images), authorized_image_exclusions={})
    evidence = [{"file": i["file"] + "/" + i["where"], "quote": "程序核对图像位置", "kind": "program_observation",
                 "ok": True, "image_digest": i["digest"]} for i in images]
    old = question(old_scope, evidence, answered=True)
    # Generate the original receipt through the real strict integrity gate.
    attach_image_authority(catalog, [old], old_scope)
    proof = material_source_proof(catalog)
    attach_image_authority(catalog, [], new_scope)
    previous = {"files": files, "period": period, "source_order": list(files), "mode": "sales_commission_v2",
                "source_reader_version": CURRENT_SOURCE_READER, "material_source_proof": proof,
                "active_rules": [], "question_scope": old_scope, "questions": [old.model_dump()]}
    state = deepcopy(previous)
    state.update(active_rules=rules, question_scope=new_scope, revision_id="new")
    old.withdrawn = EXPIRED
    questions = [old]
    if resumed:
        questions.append(question(new_scope, evidence, answered=False))
        state["questions"] = [q.model_dump() for q in questions]
        previous = deepcopy(state)
    return catalog, questions, previous, state


@pytest.mark.parametrize("resumed", [False, True])
def test_same_files_and_images_keep_the_actual_confirmation_only(resumed):
    catalog, questions, previous, state = fixture(resumed=resumed)
    old = deepcopy(previous)
    original = questions[0].model_dump(exclude={"scope_fingerprint", "withdrawn"})
    records = retain_image_confirmations(catalog, questions, previous=previous, state=state)
    assert len(records) == 1 and previous == old
    assert not questions[0].withdrawn and questions[0].scope_fingerprint == state["question_scope"]
    assert questions[0].model_dump(exclude={"scope_fingerprint", "withdrawn"}) == original
    if resumed:
        assert questions[1].withdrawn and questions[1].answer is None
    assert not retain_image_confirmations(catalog, questions, previous=previous, state=state)
    attach_image_authority(catalog, questions, state["question_scope"])
    assert len(material_source_proof(catalog)["images"]) == 3 and not catalog.unreadable_blocks
    assert not attach_question_authority(catalog, questions, state["question_scope"])
    assert not catalog.blocks and "approval" not in state


@pytest.mark.parametrize("case", [
    "period", "files", "order", "scope", "approval", "withdrawal", "other_answer", "business_rule",
    "bytes", "digest", "moved", "missing", "extra", "proof", "evidence", "forged", "legacy",
    "fresh_contradiction", "prior_approval", "unsupported_source", "explicit_recheck",
])
def test_incomplete_or_mismatched_authority_reopens_the_image(case):
    catalog, questions, previous, state = fixture(resumed=True)
    old, pending = questions
    if case == "period":
        state["period"] = "2027-06"
    elif case == "files":
        state["files"]["工单.xlsx"] = digest(b"changed")
    elif case == "order":
        state["source_order"].reverse()
    elif case == "scope":
        state["business_scope"] = {"department": "另一组织"}
    elif case == "approval":
        state["approval"] = {"approved": True}
    elif case == "prior_approval":
        state["prior_approved_basis"] = {"approved": True}
    elif case == "withdrawal":
        old.withdrawn = "审核人撤回"
    elif case == "other_answer":
        old.answer = NO
    elif case == "business_rule":
        old.decision_type = "policy"
    elif case == "bytes":
        catalog.image_sources[next(iter(catalog.image_sources))] = (b"changed", "image/png")
    elif case == "digest":
        catalog.physical_images[0]["digest"] = digest(b"changed")
    elif case == "moved":
        catalog.physical_images[0]["where"] = "移到第7页"
    elif case == "missing":
        catalog.physical_images = catalog.physical_images[:-1]
    elif case == "extra":
        catalog.physical_images += ({**catalog.physical_images[0], "where": "第9页/图"},)
    elif case == "proof":
        previous["material_source_proof"]["images"][1]["kind"] = "transcribed"
    elif case == "evidence":
        old.evidence[0]["ok"] = False
    elif case == "forged":
        old.scope_fingerprint = "other"
    elif case == "legacy":
        del previous["material_source_proof"]
    elif case == "fresh_contradiction":
        pending.answer = NO
    elif case == "unsupported_source":
        catalog.reader_version = "legacy"
    elif case == "explicit_recheck":
        previous["questions"][0]["withdrawn"] = "旧图确认已作废"
    before = deepcopy((questions, state))
    assert not retain_image_confirmations(catalog, questions, previous=previous, state=state)
    assert (questions, state) == before



def test_two_consecutive_edits_keep_the_original_identity_and_separate_history():
    catalog, questions, previous, state = fixture()
    first_id = questions[0].id
    origin = questions[0].scope_fingerprint
    assert retain_image_confirmations(catalog, questions, previous=previous, state=state)
    attach_image_authority(catalog, questions, state["question_scope"])
    state["material_source_proof"] = material_source_proof(catalog)
    state["questions"] = [q.model_dump() for q in questions]
    previous = deepcopy(state)
    state["active_rules"].append({"owner": "hold_policy", "statement": "按已核实的结算日期归期"})
    state["question_scope"] = question_scope(state["files"], state["period"], state["active_rules"], "next")
    questions[0].withdrawn = EXPIRED
    attach_image_authority(catalog, [], state["question_scope"])
    assert len(retain_image_confirmations(catalog, questions, previous=previous, state=state)) == 1
    history = state["image_confirmation_history"][first_id]
    assert history["original_scope"] == origin and len(history["transitions"]) == 2
    assert len(previous["image_confirmation_history"][first_id]["transitions"]) == 1
    assert questions[0].id == first_id and questions[0].scope_fingerprint == state["question_scope"]


@pytest.mark.parametrize("replacement", [YES, NO])
def test_current_decision_is_never_superseded_by_an_old_one(replacement):
    catalog, questions, previous, state = fixture(resumed=True)
    questions[-1].answer = replacement
    before = deepcopy(questions)
    assert not retain_image_confirmations(catalog, questions, previous=previous, state=state)
    assert questions == before


def test_recomputed_new_scope_cannot_recover_an_image_from_another_batch():
    catalog, questions, previous, state = fixture(resumed=True)
    # Only a spreadsheet changes. The image bytes and locations still match.
    for snapshot in (previous, state):
        snapshot["files"]["工单.xlsx"] = digest(b"another file")
        snapshot["question_scope"] = question_scope(snapshot["files"], snapshot["period"],
                                                    snapshot["active_rules"], "")
    questions[1].scope_fingerprint = state["question_scope"]
    assert not retain_image_confirmations(catalog, questions, previous=previous, state=state)
    assert questions[0].withdrawn and not questions[1].withdrawn
