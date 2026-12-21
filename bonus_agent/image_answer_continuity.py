"""Continuity of verified, non-business image answers within one case.

An edit to a financial rule invalidates the general answer scope. A confirmed
decoration can survive that edit only by re-proving the complete physical
receipt. No approval, transcription, spreadsheet choice or rule is transferred.
"""

from copy import deepcopy
from hashlib import sha256

from bonus_agent.adaptive_questions import decision_identity, question_scope
from bonus_agent.parsing.docs import CURRENT_SOURCE_READER
from bonus_agent.recovery import fingerprint


# The general invalidation marker is the *only* reversible withdrawal. A
# user withdrawal, an explicit revision of this question or a legacy record
# without a verified scope always requires a fresh decision.
_EXPIRED = "本批材料、核算期间或适用规则已变化，原答复保留历史；须按新版本重新核对"
_DECORATION = "确认列出的图像仅为装饰或说明，不含核算规则"
_OPTIONS = [_DECORATION, "包含或可能包含规则，需要补充可读取原件"]


def _verified_images(catalog, previous):
    """Check every placement and the bytes, including repeated placements."""
    proof = previous.get("material_source_proof") or {}
    if (catalog.reader_version != CURRENT_SOURCE_READER
            or previous.get("source_reader_version") != CURRENT_SOURCE_READER
            or proof.get("reader") != CURRENT_SOURCE_READER
            or not proof.get("physical_source_digest")
            or proof["physical_source_digest"] != catalog.physical_source_digest):
        return {}
    images = proof.get("images") or []
    if not images or len(images) != len(catalog.physical_images):
        return {}
    by_location = {}
    for saved, current in zip(images, catalog.physical_images):
        if any(saved.get(k) != current.get(k) for k in ("file", "where", "digest")):
            return {}
        key = current["file"], current["where"]
        location = "/".join(key)
        actual = catalog.image_sources.get(key)
        if location in by_location or not actual or sha256(actual[0]).hexdigest() != current["digest"]:
            return {}
        by_location[location] = saved
    return by_location


def _group(q, images):
    if (q.related != "scope_mapping" or q.decision_owner != "scope_mapping"
            or q.decision_type != "material" or q.options != _OPTIONS or not q.evidence
            or not q.decision_key or q.id != "q-" + q.decision_key[:12]):
        return None
    locations = set()
    digests = set()
    for e in q.evidence:
        loc = e.get("file")
        if (e.get("ok") is not True or e.get("kind") != "program_observation"
                or loc not in images or loc in locations or e.get("image_digest") != images[loc]["digest"]):
            return None
        locations.add(loc)
        digests.add(e["image_digest"])
    if len(digests) != 1 or locations != {loc for loc, item in images.items() if item["digest"] in digests}:
        return None
    return locations


def retain_image_confirmations(catalog, questions, *, previous, state):
    """Recheck before attach_image_authority, after generic scope invalidation.

    The original answer, author, decision ID and date remain unchanged.
    Only a verified duplicate waiting for a reply can be closed, unanswered.
    The normal physical validator still has to issue the new material proof.
    """
    if (not previous or state is previous or state.get("approval") or state.get("prior_approved_basis")
            or not state.get("period") or not state.get("files") or not state.get("active_rules")
            or not any(q.withdrawn == _EXPIRED and q.answer == _DECORATION for q in questions)):
        return []
    if any(previous.get(k) != state.get(k) for k in (
        "files", "source_order", "period", "partition_parent_period", "mode", "scheme", "business_scope", "award_target"
    )):
        return []
    files, period = state["files"], state["period"]
    current = question_scope(files, period, state["active_rules"], state.get("revision_id", ""))
    if current != state.get("question_scope"):
        return []
    # The first run after the rule edit can itself have stopped on a repeated
    # question. The empty-rule origin must still hash to this file set/period.
    prior_scopes = {question_scope(files, period, rules, "") for rules in (previous.get("active_rules", []), [])}
    images = _verified_images(catalog, previous)
    if not images:
        return []
    records = []
    for q in questions:
        if (q.withdrawn != _EXPIRED or q.answer != _DECORATION or q.scope_fingerprint == current
                or q.scope_fingerprint not in prior_scopes):
            continue
        locations = _group(q, images)
        if not locations or any(
            images[loc].get("kind") != "finance_excluded" or images[loc].get("authority") != q.id
            or images[loc].get("source_scope") != q.scope_fingerprint for loc in locations
        ):
            continue
        old = [x for x in previous.get("questions", []) if x.get("id") == q.id]
        if len(old) != 1 or old[0].get("withdrawn", "") not in ("", _EXPIRED):
            continue
        if {**old[0], "withdrawn": _EXPIRED} != q.model_dump(mode="json"):
            continue
        history = previous.get("image_confirmation_history", {}).get(q.id, {})
        origin = history.get("original_scope", q.scope_fingerprint)
        key = decision_identity(q.related, origin, {**old[0], **q.diagnosis}, q.evidence)
        if key != q.decision_key:
            continue
        others = [other for other in questions if other is not q and not other.withdrawn
                  and any(e.get("file") in locations for e in other.evidence)]
        if len(others) > 1:
            continue
        if others:
            duplicate = others[0]
            if (duplicate.answer or duplicate.scope_fingerprint != current
                    or _group(duplicate, images) != locations or duplicate.evidence != q.evidence):
                continue
        record = {"question_id": q.id, "old_scope": q.scope_fingerprint, "new_scope": current,
                  "physical_source_digest": catalog.physical_source_digest,
                  "evidence_digest": fingerprint(q.evidence), "occurrences": len(locations)}
        if others:
            duplicate.withdrawn = "同批原件、全部图片位置与内容逐一核验一致，已有财务确认 " + q.id
            record["duplicate_question_id"] = duplicate.id
        q.scope_fingerprint = current
        q.withdrawn = ""
        entry = deepcopy(history) or {"original_scope": origin, "transitions": []}
        entry["transitions"].append(record)
        state.setdefault("image_confirmation_history", {})[q.id] = entry
        records.append(deepcopy(record))
    return records
