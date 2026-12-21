"""Recover one rejected lookup for re-authoring, never a prior verdict."""
from __future__ import annotations

from bonus_agent.adaptive_questions import repeated_binding_feedback, verified_question_evidence
from bonus_agent.adaptive_recovery import candidate_progress, current_rejected_candidate
from bonus_agent.adaptive_rules import _walk
from bonus_agent.recovery import fingerprint

_TASK = "reference_mapping"


def _new_answer(stored, state, catalog, question, turn):
    before, after = stored["questions"], state["questions"]
    if len(before) != len(after) or len({q["id"] for q in after}) != len(after):
        return None
    changed = [(x, y) for x, y in zip(before, after) if x != y]
    if len(changed) != 1:
        return None
    old, new = changed[0]
    updates = {k: new[k] for k in ("answer", "answered_at", "answered_by") if k in new}
    if (old.get("answer") or old.get("withdrawn") or old["round"] != turn
            or old["related"] != _TASK or old["decision_owner"] != _TASK or {**old, **updates} != new
            or state.get("question_owner_overrides", {}).get(old["id"], _TASK) != _TASK):
        return None
    # Re-read the original cell(s), then require the same decision key and
    # actual active answer authority. Do not infer consent from an option.
    claims = question.get("evidence") or question.get("source")
    if isinstance(claims, dict):
        claims = [claims]
    evidence = verified_question_evidence(catalog, claims)
    if not evidence or len(evidence) != len(claims):
        return None
    proof = repeated_binding_feedback(catalog, question, evidence, after,
                                      scope=state["question_scope"], owner=_TASK)
    if proof and proof["prior_binding"]["id"] == new["id"]:
        return new["id"]


def answered_lookup(stored, state, catalog, reviewer) -> dict | None:
    """A code upgrade is OK. The only business change may be the pending answer."""
    from bonus_agent.commission_chain import checkpoint_matches_source, scheme_name

    try:
        if (not reviewer or stored["status"] != "NEEDS_CONFIRMATION" or stored["pending_node"] != _TASK
                or stored["question_scope"] != state["question_scope"] or stored["task_owners"][_TASK] != _TASK
                or not checkpoint_matches_source(stored, mode=state["mode"], files=state["files"],
                    source_order=state["source_order"], period=state["period"], parent_period=state.get("partition_parent_period"),
                    scheme=scheme_name(state), route=state["model_route_fingerprint"], revision_id=state.get("revision_id", ""),
                    active_rules=state["active_rules"], business_scope=state.get("business_scope"), award_target=state.get("award_target", ""))):
            return None
        diag = stored["adaptive_rejected_candidates"][_TASK]["diagnostic"]
        record = current_rejected_candidate(stored, _TASK, diag)  # deep copy, validated against the OLD epoch
        if not record or not record.get("profile") or record.get("review"):
            return None
        detail = diag["details"]
        digest, turn, draft = record["digest"], record["round"], record["candidate"]
        dataset, check_id = diag["dataset"], diag["metric"]
        if (type(turn) is not int or turn < 1 or stored.get("receipts", {}).get(_TASK, {}).get("output") == digest
                or record["task"] != _TASK or record["owner"] != _TASK or diag["owner"] != _TASK
                or detail["observed_task"] != _TASK or detail["failure_code"] not in ("lookup_duplicate", "lookup_empty")
                or not dataset or dataset not in draft["datasets"] or not check_id or detail["query"]["dataset"] != dataset
                or record["raw_candidate_digest"] != digest or detail["raw_candidate_digest"] != digest
                or detail["candidate_progress"] != candidate_progress(draft)
                or draft.keys() - {"datasets", "checks", "source_checks", "structural_checks"}):
            return None
        (check,) = [c for c in draft["checks"] if c["id"] == check_id]
        if check["owner"] != _TASK or not any(node == {"query": detail["query"]} for _, node in _walk(check["expr"])):
            return None

        # Event PASS means a response was received. Require a question only,
        # on exactly the rejected bytes, never a PASS or REVISE decision.
        authored, reviewed = stored["events"][-2:]
        if (authored["node"] != _TASK + "/解析" or not authored["model"] or fingerprint(authored["result"]) != digest
                or reviewed["node"] != _TASK + "/独立复核" or reviewed["model"] != reviewer
                or reviewed["request"].get("thinking") is not True
                or reviewed["review_base_digest"] != digest or fingerprint(reviewed["review_base"]) != digest
                or set(reviewed["result"]) != {"questions"}):
            return None
        for event in (authored, reviewed):
            if (event["round"] != turn or event["status"] != "PASS" or event["source_binding_epoch"] != record["epoch"]
                    or not record["inputs"] or event["task_input_fingerprint"] != record["inputs"]):
                return None
        (question,) = reviewed["result"]["questions"]
        qid = _new_answer(stored, state, catalog, question, turn)
        if qid:
            return {"candidate": draft, "answer_id": qid, "digest": digest, "round": turn,
                    "dataset": dataset, "check_id": check_id}
    except (AttributeError, LookupError, TypeError, ValueError):
        # Malformed/legacy evidence simply cannot seed the next author.
        return None
    return None
