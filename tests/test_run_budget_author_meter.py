"""Offline admission checks with independent server and external author ledgers."""
import json
from types import SimpleNamespace

import pytest

from bonus_agent import author_meter
from bonus_agent.llm import RunBudgetError
from bonus_agent.recovery import RunBudget


@pytest.fixture
def case(tmp_path):
    directory = tmp_path / ".model_budget"
    directory.mkdir()
    ledger = directory / "usage.json"
    author = directory / "author.json"
    llm = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0))
    return ledger, author, llm


def open_budget(ledger, limit=100, scope="case"):
    return RunBudget.for_case(ledger, ledger.parent.parent / "out", 0, limit, limit_scope=scope)


def post(path, used, reserved=0, seq=0):
    stage = "reserve" if reserved else "settle" if seq else "sync"
    return author_meter.update_meter(path, ledger_id="a" * 32, sequence=seq, stage=stage,
                                     used=used, reserved=reserved, run_id="run" if seq else "",
                                     node_id=f"node-{seq}" if seq else "", remaining=None)


def charge(budget, model, tokens):
    reservation = budget.reserve(model, tokens, 0)
    model.usage.prompt_tokens += tokens
    budget.settle(reservation, reported=True)
    budget.after_response()


def test_restart_counts_each_charge_once_and_never_writes_external_ledger(case):
    ledger, author, model = case
    post(author, 23)
    original = author.read_bytes()
    budget = open_budget(ledger)
    charge(budget, model, 19)
    charge(budget, model, 7)
    budget.reserve(model, 10, 5)
    before = budget.snapshot()
    assert before["actual_used_tokens"] == 26
    assert before["inflight_reserved_tokens"] == 15
    assert before["remaining_tokens"] == 59 and before["combined_remaining_tokens"] == 36
    for _ in range(2):
        state = open_budget(ledger).snapshot()
        assert state["author_used_tokens"] == 23 and state["author_reserved_tokens"] == 0
        assert state["combined_used_tokens"] == 49 and state["combined_remaining_tokens"] == 36
        assert json.loads(ledger.read_bytes()) == dict(version=1, actual_used_tokens=26,
            inflight_reserved_tokens=0, unconfirmed_reserved_tokens=15)
    assert author.read_bytes() == original


def test_late_meter_and_exact_limit(case):
    ledger, author, model = case
    budget = open_budget(ledger)
    assert "combined_remaining_tokens" not in budget.snapshot()
    post(author, 19, 2, seq=1)
    post(author, 21, seq=1)
    charge(budget, model, 79)
    assert budget.snapshot()["remaining_tokens"] == 21
    assert budget.snapshot()["combined_remaining_tokens"] == 0
    assert "编制" in budget.check(model)
    with pytest.raises(RunBudgetError, match="编制"):
        budget.reserve(model, 1, 0)


def test_combined_preflight_stops_before_reserving(case):
    ledger, author, model = case
    post(author, 91)
    budget = open_budget(ledger)
    with pytest.raises(RunBudgetError, match="编制.*剩余额度 9"):
        budget.reserve(model, 4, 6)
    assert json.loads(ledger.read_bytes())["inflight_reserved_tokens"] == 0


@pytest.mark.parametrize("limit", [None, 100])
def test_author_hold_blocks_only_new_requests_and_does_not_poison_settlement(case, limit):
    ledger, author, model = case
    budget = open_budget(ledger, limit)
    reservation = budget.reserve(model, 5, 10)
    post(author, 7, 100_000, seq=1)
    assert "编制" in budget.check(model)
    with pytest.raises(RunBudgetError, match="编制.*在途"):
        budget.reserve(model, 1, 0)
    model.usage.prompt_tokens += 8
    budget.settle(reservation, reported=True)
    budget.after_response()
    state = budget.snapshot()
    assert state["author_reserved_tokens"] == 100_000
    assert state["inflight_reserved_tokens"] == 0 and state["combined_used_tokens"] == 15
    assert state["combined_remaining_tokens"] == (None if limit is None else 0)
    post(author, 11, seq=1)
    assert not budget.check(model)
    charge(budget, model, 4)
    assert budget.snapshot()["combined_used_tokens"] == 23


def test_after_response_rechecks_newly_settled_author_usage(case):
    ledger, author, model = case
    budget = open_budget(ledger)
    reservation = budget.reserve(model, 5, 10)
    post(author, 10, 40, seq=1)
    post(author, 96, seq=1)
    model.usage.prompt_tokens = 5
    budget.settle(reservation, reported=True)
    with pytest.raises(RunBudgetError, match="编制"):
        budget.after_response()
    assert budget.snapshot()["combined_used_tokens"] == 101
    assert json.loads(ledger.read_bytes())["actual_used_tokens"] == 5


def test_window_excludes_both_opening_totals_but_retains_cumulative_counters(case):
    ledger, author, model = case
    post(author, 70)
    charge(open_budget(ledger, 200), model, 31)
    window = open_budget(ledger, 15, "window")
    model.usage.prompt_tokens = 0
    assert window.max_tokens == 46 and window.snapshot()["combined_remaining_tokens"] == 15
    post(author, 70, 10, seq=1)
    post(author, 74, seq=1)
    post(author, 74, 5, seq=2)
    post(author, 76, seq=2)
    assert window.snapshot()["combined_remaining_tokens"] == 9
    charge(window, model, 9)
    state = window.snapshot()
    assert state["combined_used_tokens"] == 116 and state["remaining_tokens"] == 6
    assert state["combined_remaining_tokens"] == 0 and "编制" in window.check(model)
    assert open_budget(ledger, 200).snapshot()["combined_remaining_tokens"] == 84


def test_legacy_case_ignores_other_paths_and_never_creates_meter(case):
    ledger, author, model = case
    charge(open_budget(ledger), model, 7)
    assert not author.exists()
    assert set(open_budget(ledger).snapshot()).isdisjoint({
        "author_used_tokens", "author_reserved_tokens", "combined_used_tokens", "combined_remaining_tokens"})
    for path in (ledger.with_name("audit.json"), ledger.parent.parent / "usage.json"):
        path.with_name("author.json").write_text("invalid", encoding="utf8")
        assert open_budget(path).snapshot()["remaining_tokens"] == 100


def test_corrupt_ledger_at_start_blocks_before_server_write(case):
    ledger, author, _ = case
    author.write_text("not-json", encoding="utf8")
    with pytest.raises(ValueError, match="编制"):
        open_budget(ledger)
    assert not ledger.exists() and author.read_text(encoding="utf8") == "not-json"


@pytest.mark.parametrize("change", ["corrupt", "deleted", "rollback"])
def test_damaged_live_meter_cannot_hide_service_settlement(case, change):
    ledger, author, model = case
    post(author, 30)
    budget = open_budget(ledger)
    reservation = budget.reserve(model, 2, 3)
    if change == "deleted":
        author.unlink()
    elif change == "rollback":
        data = json.loads(author.read_bytes())
        author.write_text(json.dumps(dict(data, used=10)), encoding="utf8")
    else:
        author.write_text("broken", encoding="utf8")
    model.usage.prompt_tokens = 3
    budget.settle(reservation, reported=True)
    assert "编制" in budget.check(model)
    with pytest.raises(RunBudgetError, match="编制"):
        budget.reserve(model, 1, 0)
    with pytest.raises(RunBudgetError, match="编制"):
        budget.after_response()
    assert json.loads(ledger.read_bytes())["actual_used_tokens"] == 3


def test_snapshot_reuses_unchanged_receipt_while_admission_rereads(case, monkeypatch):
    ledger, author, model = case
    post(author, 9)
    calls = []
    read = author_meter.read_meter

    def tracked(path):
        calls.append(path)
        return read(path)

    monkeypatch.setattr(author_meter, "read_meter", tracked)
    budget = open_budget(ledger)
    for _ in range(100):
        assert budget.snapshot()["combined_remaining_tokens"] == 91
    assert calls == [author]
    assert not budget.check(model)
    assert calls == [author, author]
    post(author, 9, 95, seq=1)
    assert budget.snapshot()["author_reserved_tokens"] == 95
