"""Root evidence may use the exact path shown in the producer packet."""
from copy import deepcopy

import pytest

from bonus_agent.adaptive_recovery import root_diagnostic_packet, validate_root_selection


TASK = "scope_mapping"
ABSOLUTE = ["actual_producers", TASK, "contract"]
FIELD = ["datasets", "orders", "rules"]


@pytest.fixture
def packet():
    state = {"specs": {TASK: {"datasets": {"orders": {"rules": ["U:1", "U:3"]}}}}, "task_owners": {}}
    diagnostic = {"owner": "reference_mapping", "kind": "coverage", "dataset": "orders",
                  "rules": ["U:2"], "details": {"missing": ["U:2"], "local_attempts_exhausted": True}}
    return root_diagnostic_packet(state, diagnostic)


def selection(path):
    return {"status": "ROOT", "task": TASK, "path": path, "actual": ["U:1", "U:3"],
            "reason": "原始列已登记，字段来源依据仍需复核。"}


def test_packet_address_preserves_the_same_relative_evidence_and_does_not_edit(packet):
    response = selection(ABSOLUTE + FIELD)
    original = deepcopy((packet, response))
    selected = validate_root_selection(packet, response)
    assert selected == validate_root_selection(packet, selection(FIELD))
    assert selected == validate_root_selection(packet, selection(["contract"] + FIELD))
    assert selected["path"] == FIELD and selected["tasks"] == [TASK]
    assert selected["actual"] == response["actual"]
    assert (packet, response) == original


@pytest.mark.parametrize("override", [
    {"path": ["actual_producers", "reference_mapping", "contract"] + FIELD},
    {"path": ["actual_producers", TASK] + FIELD},
    {"path": ABSOLUTE, "actual": {"datasets": {"orders": {"rules": ["U:1", "U:3"]}}}},
    {"path": ABSOLUTE + ["contract"] + FIELD},
    {"path": ABSOLUTE + FIELD + ["0"], "actual": "U:1"},
    {"path": ABSOLUTE + FIELD + [False], "actual": "U:1"},
    {"path": ABSOLUTE + ["datasets", "orders", "missing"]},
    {"task": ["scope_mapping"]},
    {"reason": " "},
    {"actual": ["U:1", "U:2", "U:3"]},
])
def test_packet_address_cannot_substitute_a_task_path_or_value(packet, override):
    # Both producers exist and even expose the same value.
    packet["actual_producers"]["reference_mapping"] = deepcopy(packet["actual_producers"][TASK])
    assert validate_root_selection(packet, {**selection(ABSOLUTE + FIELD), **override}) is None


@pytest.mark.parametrize("omission", [FIELD, FIELD[:-1], FIELD + [1]])
def test_packet_address_cannot_bypass_omissions(packet, omission):
    packet["actual_producers"][TASK]["omitted_paths"] = [omission]
    assert validate_root_selection(packet, selection(ABSOLUTE + FIELD)) is None


def test_source_address_preserves_only_the_selected_unit():
    task = "adaptive/rules/demo"
    contract = {"units": {"U": {"clauses": [{"quote": "source"}]}, "V": {}}}
    packet = {"actual_producers": {task: {"owner": TASK, "source_units": ["U", "V"], "contract": contract}}}
    path = ["units", "U", "clauses", 0, "quote"]
    answer = {**selection(["actual_producers", task, "contract"] + path), "task": task, "actual": "source"}
    result = validate_root_selection(packet, answer)
    assert result["path"] == path and result["source_units"] == ["U"]


def test_relative_key_named_like_the_wrapper_is_not_reinterpreted(packet):
    contract = packet["actual_producers"][TASK]["contract"]
    contract["actual_producers"] = {TASK: {"contract": {"datasets": {"orders": {"rules": ["U:4"]}}}}}
    path = ABSOLUTE + FIELD
    assert validate_root_selection(packet, selection(path)) is None
    result = validate_root_selection(packet, {**selection(path), "actual": ["U:4"]})
    assert result["path"] == path
