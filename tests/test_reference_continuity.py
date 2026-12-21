"""Synthetic maintenance data. No prior values or people can be copied into hints."""
from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_audit import VERSION
from bonus_agent.commission_chain import source_binding_epoch
from bonus_agent.commission_sources import Catalog, Sheet
from bonus_agent.recovery import fingerprint
from bonus_agent.reference_continuity import reference_continuity


TASK = "reference_mapping"
METRIC = "adaptive/project_policy/calculated"
RULE = "R72:1"


def _example():
    cat = Catalog([])
    file = "work.xlsx"
    statement = "Apply the registered exception."
    for sid, title in (("S8", "cycles"), ("S17", "events"), ("S24", "rate card")):
        cat.sheets[sid] = Sheet(sid, file, title, [
            ("part", "203004", "203005", statement), ("private-name", 786654, 250, None)])
    cat.blocks["R72"] = dict(text="Apply the effective rate.", file="rules.txt", where="line 7")
    sources = deepcopy(cat.blocks)
    sources["S17CD1"] = dict(file=file, where="events!D1", text=statement)
    index = {uid + ":1": dict(source=dict(file=b["file"], where=b["where"]), unit=uid,
                              phase="project_policy", quote=b["text"]) for uid, b in sources.items()}
    inventory = {"sheets": {sid: dict(kind="data", rule_cells=[]) for sid in cat.sheets}}
    inventory["sheets"]["S17"].update(kind="mixed", rule_cells=["D1"])

    def dataset(sid, rules):
        return dict(label="private description", grain=dict(keys=["part"], kind="unique", duplicates="error"),
                    fields={"part": dict(kind="id", nullable=False), "amount": dict(kind="money", nullable=False)},
                    sources=[dict(sheet=sid, header_row=1, columns=dict(part="A", amount="B"))], rules=rules)

    direct = dataset("S8", [RULE])
    direct["fields"]["cycle"] = dict(kind="month", nullable=False)
    direct["sources"][0].update(columns=dict(part="A"),
                                unpivot=dict(columns=["B", "C"], label="cycle", value="amount"))
    ref = {"datasets": {"calendar": direct, "events": dataset("S17", []), "rates": dataset("S24", [])}}
    candidate = {"datasets": {"traces": {"sources": [{"sheet": "S10"}]}}}
    record = dict(digest=fingerprint(candidate), round=5, candidate=candidate)
    query = dict(dataset="rates", match={"part": {"key": "part"}}, value={"field": "amount"})
    metrics = {"metrics": {"rate": dict(expr={"query": query}, owner="project_policy", rules=[RULE])}}
    receipt = dict(reviewer="程序", status="PASS", output=fingerprint(metrics))
    approval = dict(status="PASS", inputs="packet", output=fingerprint(ref), reviewer="checker",
                    semantic_review=dict(semantic_review_policy=VERSION, thinking=True, decision="PASS", response_digest="d"))
    old = dict(mode="adaptive", files={file: "f", "rules.txt": "g"}, source_order=[file, "rules.txt"], period="2030-04",
               source_manifest={k: dict(file=file, coordinate=v.name, kind="sheet") for k, v in cat.sheets.items()},
               adaptive_rule_sources=sources, adaptive_rule_obligation_index=index,
               adaptive_rule_decisions={uid: dict(disposition="operative") for uid in sources},
               specs={TASK: ref, METRIC: metrics, "adaptive/source_inventory": inventory,
                      "scope_mapping": dict(population=dict(keys=["part"]), datasets={})},
               adaptive_rejected_candidates={TASK: dict(digest=record["digest"])},
               receipts={METRIC: receipt}, task_owners={METRIC: "project_policy"}, events=[dict(round=5, model="checker")])
    old["candidate_archive"] = [
        dict(round=4, status="PASS", node=TASK, source_binding_epoch=source_binding_epoch(old),
             task_input_fingerprint="packet", result=dict(receipt=approval)),
        dict(round=4, status="PASS", node=METRIC, result=dict(receipt=receipt, proof=metrics))]
    current = deepcopy(old)
    for task in (TASK, METRIC):
        current["specs"].pop(task)
    current["questions"] = [dict(id="new", answer="A newly verified answer")]
    return old, current, cat, record


def test_returns_only_current_physical_hints_not_proposals_or_values():
    old, current, cat, record = _example()
    before = deepcopy((old, current, record))
    hints = reference_continuity(old, current, cat, record)
    assert hints == [
        dict(sheet="S8", prior_dataset="calendar", rules=[RULE], columns=["A", "B", "C"], basis="prior_binding"),
        dict(sheet="S17", prior_dataset="events", rules=["S17CD1:1"], columns=["A", "B"], basis="sheet_rule"),
        dict(sheet="S24", prior_dataset="rates", rules=[RULE], columns=["A", "B"], basis="downstream_query")]
    assert not any(value in json.dumps(hints) for value in ("786654", "private", "PASS", "Apply"))
    hints[0]["columns"].clear()
    assert before == (old, current, record)


@pytest.mark.parametrize("change", ["file", "revision", "record", "review", "epoch", "owner"])
def test_no_unverified_historical_proposal(change):
    old, current, cat, record = _example()
    first = old["candidate_archive"][0]
    if change == "file":
        current["files"]["rules.txt"] = "new"
    elif change == "revision":
        current["revision_id"] = "later"
    elif change == "record":
        record["candidate"]["datasets"].clear()
    elif change == "review":
        first["result"]["receipt"]["output"] = "other"
    elif change == "epoch":
        first["source_binding_epoch"] = "other answers"
    elif change == "owner":
        first["result"]["receipt"]["reviewer"] = "other"
    assert reference_continuity(old, current, cat, record) == []


@pytest.mark.parametrize("change", ["binding", "unknown_field", "no_header", "ambiguous_header", "stale_pivot",
                                    "phase", "quote", "withdrawn", "changed_source", "answer", "bad_sheet"])
def test_drop_unverifiable_or_rebound_source(change):
    old, current, cat, record = _example()
    target = old["specs"][TASK]["datasets"]["calendar"]
    src = target["sources"][0]
    if change == "binding":
        current["specs"]["scope_mapping"]["datasets"]["new"] = dict(sources=[dict(sheet="S8")])
    elif change == "unknown_field":
        src["columns"] = dict(ghost="A")
    elif change == "no_header":
        src["columns"]["part"] = "AZ"
    elif change == "ambiguous_header":
        cat.sheets["S8"].rows[0] += ("part",)
    elif change == "stale_pivot":
        src["unpivot"]["columns"] = ["B", "K"]
    elif change == "phase":
        current["adaptive_rule_obligation_index"][RULE]["phase"] = "coefficient_policy"
    elif change == "quote":
        current["adaptive_rule_obligation_index"][RULE]["quote"] = "Apply"
    elif change == "withdrawn":
        cat.blocks["R72"]["superseded_entirely"] = True
    elif change == "changed_source":
        cat.blocks["R72"]["text"] += " Except on weekends."
    elif change == "answer":
        target["rules"] = ["Rans_override:1"]
    elif change == "bad_sheet":
        current["source_manifest"]["S8"]["coordinate"] = "other"
    old["candidate_archive"][0]["result"]["receipt"]["output"] = fingerprint(old["specs"][TASK])
    found = {h["sheet"] for h in reference_continuity(old, current, cat, record)}
    assert "S8" not in found and "S17" in found


def test_mixed_and_query_evidence_are_independent_and_optional():
    old, current, cat, record = _example()
    old["candidate_archive"].pop()
    cat.sheets["S17"].rows[0] = ("part", "amount", "next", "A different rule")
    assert [v["sheet"] for v in reference_continuity(old, current, cat, record)] == ["S8"]
    record["candidate"]["datasets"]["traces"]["sources"] = [{"sheet": "S8"}]
    old["adaptive_rejected_candidates"][TASK]["digest"] = record["digest"] = fingerprint(record["candidate"])
    assert reference_continuity(old, current, cat, record) == []
