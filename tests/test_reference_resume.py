from copy import deepcopy

import pytest

from bonus_agent.adaptive_questions import (
    attach_question_authority, decision_identity, question_scope, verified_question_evidence,
)
from bonus_agent.adaptive_recovery import candidate_progress, remember_rejected_candidate
from bonus_agent.commission_chain import source_binding_epoch
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.recovery import fingerprint
from bonus_agent.reference_resume import answered_lookup


TASK = "reference_mapping"


def example(code="lookup_duplicate", *, with_trial=False):
    cat = Catalog([])
    cat.sheets["S8"] = Sheet("S8", "工单.xlsx", "派工", [("班组",), ("甲",), ("乙",)])
    files = {"工单.xlsx": "original-hash"}
    scope = question_scope(files, "2030-04", [], "rev")
    question = dict(decision_type="binding", text="按哪个班组归属？", missing="班组记录的适用范围",
                    options=["全部记录", "仅生效记录"], source=dict(sheet="S8", column="A", row=2, value="甲"))
    if with_trial:
        from tests.test_reference_trial import case
        cat, mapping, rules, period, record = case()
        question["source"].update(value="晚班")
        instruction = cat.blocks.pop("Rans_new")["text"]
        scope = question_scope(files, period, [], "rev")
    evidence = verified_question_evidence(cat, question["source"])
    key = decision_identity(TASK, scope, question, evidence)
    pending = dict(id="q-" + key[:12], text=question["text"], decision_owner=TASK, related=TASK, round=4,
                   decision_type="binding", decision_key=key, scope_fingerprint=scope, evidence=evidence,
                   diagnosis={"missing": question["missing"]}, options=question["options"], answer=None)
    query = {"dataset": "teams", "aggregate": "unique", "match": {"job": {"key": "job"}}}
    draft = dict(datasets={"teams": {"sources": [{"sheet": "S8"}]}},
                 checks=[dict(id="check_team", owner=TASK, expr={"op": "eq", "args": [{"query": query}, "甲"]})])
    if with_trial:
        draft = record["candidate"]
        query = draft["checks"][0]["expr"]["args"][1]["query"]
    digest = fingerprint(draft)
    stored = dict(files=files, source_order=list(files), mode="adaptive", period="2030-04", active_rules=[],
                  revision_id="rev", model_route_fingerprint="same-models", profile="exe-1", question_scope=scope,
                  questions=[dict(id="older", answer="已有决定"), pending], status="NEEDS_CONFIRMATION",
                  pending_node=TASK, task_inputs={TASK: "input"}, task_owners={TASK: TASK})
    if with_trial:
        stored["period"] = period
    epoch = source_binding_epoch(stored)
    diag = dict(owner=TASK, kind="duplicate" if code == "lookup_duplicate" else "data",
                dataset=query["dataset"], metric="check_team", identified="真实查找异常",
                details=dict(observed_task=TASK, failure_code=code, query=query, raw_candidate_digest=digest,
                             candidate_progress=candidate_progress(draft)))
    remember_rejected_candidate(stored, TASK, draft, diag, inputs="input", epoch=epoch, round_number=4, raw_digest=digest)
    common = dict(round=4, status="PASS", task_input_fingerprint="input", source_binding_epoch=epoch)
    stored["events"] = [
        dict(common, node=TASK + "/解析", model="author", result=deepcopy(draft)),
        dict(common, node=TASK + "/独立复核", model="review", request={"thinking": True}, review_base=deepcopy(draft),
             review_base_digest=digest, result={"questions": [deepcopy(question)]}),
    ]
    state = deepcopy(stored)
    state.update(profile="exe-2", status="RUNNING", events=[], task_inputs={}, adaptive_rejected_candidates={})
    state["questions"][1].update(answer="按工单生效日期取当期班组", answered_by="test", answered_at="recorded")
    if with_trial:
        state["questions"][1]["answer"] = instruction
        state.update(specs={"scope_mapping": mapping}, adaptive_rule_obligation_index=rules)
    attach_question_authority(cat, state["questions"], scope)
    return stored, state, cat


@pytest.mark.parametrize("code", ["lookup_duplicate", "lookup_empty"])
def test_only_original_rejected_bytes_for_one_answer(code):
    old, now, catalog = example(code)
    snapshot = deepcopy((old, now, catalog.blocks))
    draft = old["events"][0]["result"]
    assert source_binding_epoch(old) != source_binding_epoch(now)
    result = answered_lookup(old, now, catalog, "review")
    assert result == {"candidate": draft, "answer_id": now["questions"][1]["id"], "digest": fingerprint(draft),
                      "round": 4, "dataset": "teams", "check_id": "check_team"}
    result["candidate"]["checks"].clear()
    assert (old, now, catalog.blocks) == snapshot


@pytest.mark.parametrize(("target", "changes"), [
    ("old", {"status": "FAILED"}), ("old", {"pending_node": "scope_mapping"}), ("old", {"events": []}),
    ("now", {"files": {"工单.xlsx": "other"}}), ("now", {"active_rules": [{"id": "new"}]}),
    ("now", {"revision_id": "changed"}), ("now", {"period": "2030-05"}),
    ("now", {"model_route_fingerprint": "new route"}), ("now", {"question_scope": "changed"}),
    ("old_q", {"answer": "already answered"}), ("earlier", {"answer": "another change"}),
    ("new_q", {"answer": None}), ("new_q", {"answer": "other answer"}), ("new_q", {"withdrawn": "replaced"}),
    ("authority", {"superseded_entirely": True}), ("authority", {"authority": {}}),
    ("issue", {"missing": "另一项"}), ("issue", {"source": {"sheet": "S8", "column": "A", "row": 3, "value": "甲"}}),
    ("diagnostic", {"metric": "other_check"}), ("query", {"aggregate": "sum"}),
    ("draft", {"checks": []}), ("author", {"checks": []}), ("base", {"datasets": {}}),
    ("event", {"model": "other"}), ("event", {"request": {"thinking": False}}), ("event", {"round": 3}),
    ("event", {"task_input_fingerprint": "other"}), ("event", {"source_binding_epoch": "other"}),
    ("rejection", {"profile": "foreign"}), ("result", {"status": "PASS"}),
])
def test_refuse_unrelated_or_incomplete_history(target, changes):
    old, now, cat = example()
    q = now["questions"][1]
    rejected = old["adaptive_rejected_candidates"][TASK]
    event = old["events"][-1]
    objects = {
        "old": old, "now": now, "old_q": old["questions"][1], "new_q": q, "earlier": now["questions"][0],
        "authority": cat.blocks["Rans_" + q["id"]], "issue": event["result"]["questions"][0],
        "diagnostic": rejected["diagnostic"], "query": rejected["diagnostic"]["details"]["query"],
        "draft": rejected["candidate"], "author": old["events"][0]["result"], "base": event["review_base"],
        "event": event, "rejection": rejected, "result": event["result"],
    }
    objects[target].update(changes)
    assert answered_lookup(old, now, cat, "review") is None


@pytest.mark.parametrize("change", ["another_question", "duplicate_id", "approved", "rerouted", "other_failure"])
def test_no_ambiguity_or_old_approval(change):
    old, now, cat = example("lookup_key_null" if change == "other_failure" else "lookup_empty")
    if change == "another_question":
        old["events"][-1]["result"]["questions"] *= 2
    elif change == "duplicate_id":
        for state in (old, now):
            state["questions"].append(deepcopy(old["questions"][1]))
    elif change == "approved":
        digest = old["adaptive_rejected_candidates"][TASK]["digest"]
        old["receipts"] = {TASK: {"output": digest, "status": "PASS"}}
    elif change == "rerouted":
        now["question_owner_overrides"] = {now["questions"][1]["id"]: "project_policy"}
    assert answered_lookup(old, now, cat, "review") is None


@pytest.mark.parametrize("mode,expected", [("off", "fast"), ("repair", "deep"), ("adaptive", "deep")])
def test_answered_lookup_rehearsal_routes_only_the_current_repair(tmp_path, monkeypatch, mode, expected):
    import asyncio
    from bonus_agent.agent_worker import Journal
    from bonus_agent.reference_trial import answered_trial
    from tests.test_author_thinking import provider, task
    from tests.test_node_author import no_read

    stored, state, cat = example(with_trial=True)
    original = deepcopy((stored, state, cat.blocks))
    trace = answered_trial(stored, state, cat, "review", state["period"])
    assert trace and trace["objects"] == 2 and trace["prior_round"] == 4
    assert trace["prior_candidate_digest"] == stored["events"][-1]["review_base_digest"]
    assert trace["current_answer_id"] == state["questions"][-1]["id"]
    data = {"answered_reference_trial": trace}
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, *(['{"ok":1}'] * 3), mode=mode)
        for node in (task(data=data), task("scope_mapping", data=data), task(data={"material":data})):
            assert asyncio.run(author(node, no_read)) == {"ok": 1}
        assert [c["model"] for c in calls] == [expected, "fast", "fast"]
        assert "answered_reference_trial" in str(calls[0]["messages"])
        assert "unrelated private comment" not in str(calls[0]["messages"])
    assert (stored, state, cat.blocks) == original
    # Keep the old scope intact and remove the new one. A trial must not
    # silently fall back to the previous rules or the previous mappings.
    stored["specs"] = state.pop("specs")
    assert answered_trial(stored, state, cat, "review", state["period"]) is None
