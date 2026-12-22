"""An aggregate cannot hide a missing row, an identity change or a cent."""
from copy import deepcopy
import json

import pytest

from evals.benchmark import historical, score, snapshot, run_suite, read_locked, validate_manifest


def _meter_case(tmp_path, author_used=None):
    out = tmp_path / "out"
    out.mkdir()
    meter = tmp_path / ".model_budget"
    meter.mkdir()
    service = dict(version=1, actual_used_tokens=80, unconfirmed_reserved_tokens=11,
                   inflight_reserved_tokens=4)
    (meter / "usage.json").write_text(json.dumps(service), encoding="utf8")
    budget = {} if author_used is None else {"author_used_tokens": author_used}
    rounds = [{"usage": {"secs": secs, "budget": budget}} for secs in (10, 0.5)]
    (out / "case.json").write_text(json.dumps({"rounds": rounds}), encoding="utf8")
    return out, meter


def test_historical_usage_matches_mcp_without_double_counting_snapshots(tmp_path):
    from bonus_agent.author_meter import update_meter
    from bonus_agent.case_service import read_case_budget
    out, meter = _meter_case(tmp_path, 20)
    args = dict(path=meter / "author.json", ledger_id="a" * 32, remaining=100)
    update_meter(**args, sequence=0, stage="sync", used=20, reserved=0, run_id="", node_id="")
    args.update(sequence=1, run_id="run", node_id="step")
    update_meter(**args, stage="reserve", used=20, reserved=7)
    for stage, used, held in (("reserve", 20, 7), ("settle", 26, 0)):
        if stage == "settle":
            update_meter(**args, stage=stage, used=used, reserved=held)
        before = {f: f.read_bytes() for f in meter.iterdir()}
        live = read_case_budget(tmp_path, None)["combined"]
        row = historical(out)
        assert row["confirmed_tokens"] == live["actual_used_tokens"] == 80 + used
        assert row["reserved_tokens"] == live["reserved_tokens"] == 15 + held
        assert row["round_seconds"] == 10.5
        assert row["author"] == dict(confirmed_tokens=used, reserved_tokens=held)
        assert {f: f.read_bytes() for f in meter.iterdir()} == before


def test_historical_usage_preserves_service_only_archives(tmp_path):
    out, meter = _meter_case(tmp_path)
    assert historical(out) == dict(confirmed_tokens=80, reserved_tokens=15, round_seconds=10.5)
    assert not (meter / "author.json").exists()


@pytest.mark.parametrize("problem", ["missing", "bad_version", "negative_tokens", "bad_seconds"])
def test_historical_usage_rejects_an_invalid_service_archive(tmp_path, problem):
    out, meter = _meter_case(tmp_path)
    path = meter / "usage.json"
    if problem == "missing":
        path.unlink()
    elif problem == "bad_seconds":
        (out / "case.json").write_text('{"rounds":[{"usage":{"secs":false}}]}', encoding="utf8")
    else:
        record = json.loads(path.read_bytes())
        record["version" if problem == "bad_version" else "actual_used_tokens"] = -1
        path.write_text(json.dumps(record), encoding="utf8")
    with pytest.raises(ValueError):
        historical(out)


@pytest.mark.parametrize("problem", ["missing", "corrupt", "regressed", "invalid_counter"])
def test_historical_usage_rejects_unverifiable_author_totals(tmp_path, problem):
    from bonus_agent.author_meter import update_meter
    out, meter = _meter_case(tmp_path, True if problem == "invalid_counter" else 20)
    path = meter / "author.json"
    if problem == "corrupt":
        path.write_text("{}", encoding="utf8")
    if problem in ("regressed", "invalid_counter"):
        update_meter(path, ledger_id="a" * 32, remaining=100, sequence=0, stage="sync",
                     used=19, reserved=0, run_id="", node_id="")
    with pytest.raises(ValueError):
        historical(out)


def sample():
    return {
        "period": "P", "file_signature": "a" * 64, "pool": "20.00",
        "projects": [["a|甲", "10.00"], ["b|乙", "10.00"]],
        "people": [
            {"name": "乔 Amy", "destination": "person", "amount": "15.00"},
            {"name": "乔 Lee", "destination": "person", "amount": "4.00"},
            {"name": "其他", "destination": "pending", "amount": "1.00"}],
        "residual": "0.00",
    }


def test_score_does_not_hide_cancelling_errors():
    expected = sample()
    actual = deepcopy(expected)
    actual["projects"] = [['["a","甲"]', "10.01"], ["b|乙", "9.99"]]
    actual["people"][0]["amount"], actual["people"][1]["amount"] = "4.00", "15.00"
    result = score(actual, expected)
    assert not result["match"]
    assert result["money"] == {"matched": 0, "total": 2}
    assert result["people"] == {"matched": 0, "total": 2}
    assert result["pending"] == {"matched": 1, "total": 1}


def test_missing_extra_and_zero_rows_are_all_counted():
    actual = sample()
    actual["projects"][0][0] = "z|甲"
    actual["people"].append({"destination": "person", "name": "张", "amount": "0.00"})
    result = score(actual, sample())
    assert result["money"] == {"matched": 1, "total": 3}
    assert result["people"] == {"matched": 2, "total": 3}
    assert not result["match"]


@pytest.mark.parametrize("fault", ["fraction", "infinity", "missing", "duplicated", "wrong_period",
                                    "wrong_source", "not_balanced", "person_twice", "bad_destination"])
def test_invalid_or_stale_evidence_is_not_a_pass(fault):
    row = sample()
    if fault == "fraction":
        row["people"][0]["amount"] = "15.001"
    if fault == "infinity":
        row["pool"] = "NaN"
    if fault == "missing":
        row["projects"][0][1] = None
    if fault == "duplicated":
        row["projects"][0][0] = '["b","乙"]'
    if fault == "wrong_period":
        row["period"] = "other"
    if fault == "wrong_source":
        row["file_signature"] = "b" * 64
    if fault == "not_balanced":
        row["residual"] = "0.01"
    if fault == "person_twice":
        row["people"][1]["name"] = "乔 Amy"
    if fault == "bad_destination":
        row["people"][1]["destination"] = "other"
    with pytest.raises(ValueError):
        score(row, sample())



def funded():
    return dict(sample(), funding=[
        [k, {"total": "14.002", "payable": "10.002", "risk": "3", "debt": "1"}]
        for k, _ in sample()["projects"]])


def test_component_checks_catch_offsetting_holds_despite_matching_final_amounts():
    expected = funded()
    actual = deepcopy(expected)
    actual["funding"][0][1].update(risk="2", debt="2")
    actual["funding"][1][1].update(risk="4", debt="0")
    report = score(actual, expected)
    assert report["money"]["matched"] == report["people"]["matched"] == 2
    assert report["funding"] == dict(matched=4, total=8)
    assert report["funding_totals"] == dict(matched=4, total=4)
    assert not report["match"]
    with pytest.raises(ValueError):
        score(sample(), expected)
    with pytest.raises(ValueError):
        score(dict(actual, funding=actual["funding"][:-1]), expected)


def test_component_totals_use_full_precision_and_only_explicit_aliases():
    actual = funded()
    expected = dict(funded(), funding_aliases={"保留金额": "risk"})
    for _, row in actual["funding"]:
        row["保留金额"] = row.pop("risk")
    assert score(actual, expected)["match"]
    assert not score(actual, funded())["match"]
    for _, row in actual["funding"]:
        row.update(total="14.004", payable="10.004")
    result = score(actual, expected)
    assert result["funding"] == dict(matched=8, total=8)
    assert result["funding_totals"] == dict(matched=2, total=4)
    assert not result["match"]
    with pytest.raises(ValueError):
        score(actual, dict(expected, funding_aliases={"保留金额": "debt"}))
    with pytest.raises(ValueError):
        score(actual, dict(expected, funding_aliases={"debt": "payable"}))


def test_packages_do_not_earn_a_fictitious_person_match():
    pack = dict(period="Q", file_signature="b" * 64, pool="30", packages=[["a", "10"], ["b", "20"]])
    outcome = score(pack, pack)
    assert outcome["match"] and outcome["people"] is None
    assert outcome["money"]["total"] == 2
    with pytest.raises(ValueError):
        score(dict(pack, people=[]), pack)


@pytest.mark.parametrize("condition", ["missing", "code", "runtime", "ok"])
def test_report_requires_readable_and_unchanged_source_and_runtime(tmp_path, monkeypatch, condition):
    from bonus_agent import commission_chain as chain
    from evals import benchmark

    manifest = tmp_path / "manifest.json"
    report = tmp_path / "report.json"
    manifest.write_bytes(b"[]")
    visited = False

    def replay(items):
        nonlocal visited
        visited = True
        return {"passed": True}

    def source():
        if condition == "missing":
            return None
        return "a" * 64 if not visited or condition != "code" else "b" * 64

    def profile(mode):
        assert mode == chain.ADAPTIVE_MODE
        return "c" * 64 if not visited or condition != "runtime" else "d" * 64

    monkeypatch.setattr(benchmark, "run_suite", replay)
    monkeypatch.setattr(chain, "source_release", source)
    monkeypatch.setattr(chain, "execution_profile", profile)
    args = [str(manifest), str(report)]
    if condition == "ok":
        assert benchmark.main(args) == 0
        data = json.loads(report.read_bytes())
        assert data["source"] == "a" * 64 and data["execution_profile"] == "c" * 64
    else:
        with pytest.raises(RuntimeError):
            benchmark.main(args)
        assert not report.exists()
        assert visited == (condition != "missing")


def test_source_lock_and_case_manifest(tmp_path):
    ref = tmp_path / "ref"
    ref.write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        read_locked(ref, "0" * 64)
    with pytest.raises(ValueError):
        validate_manifest([])
    with pytest.raises(ValueError):
        validate_manifest([{"name": "x", "out": str(tmp_path)}] * 5)


def test_one_failure_never_skips_the_rest_or_reports_a_release(tmp_path, monkeypatch):
    import evals.benchmark as bench
    visited = []
    def replay(spec):
        visited.append(spec["name"])
        if len(visited) == 1:
            raise PermissionError("private/path")
        return dict(delivery="MATCH", **score(sample(), sample()))
    monkeypatch.setattr(bench, "replay_case", replay)
    items = [{"name": f"case{n}", "out": str(tmp_path / str(n))} for n in range(5)]
    report = run_suite(items)
    assert len(visited) == 5 and not report["passed"]
    assert report["cases"][0]["error"] == "PermissionError"
    assert "private" not in json.dumps(report)
    assert report["tokens"] == 0 and report["mode"] == "archive"
    assert not report["release_eligible"]


def test_missing_workbook_blocks_even_when_math_matches(tmp_path, monkeypatch):
    import evals.benchmark as bench
    monkeypatch.setattr(bench, "replay_case", lambda _: dict(delivery="UNVERIFIED", **score(sample(), sample())))
    items = [{"name": f"case{n}", "out": str(tmp_path / str(n))} for n in range(5)]
    result = run_suite(items)
    assert not result["passed"] and not result["release_eligible"]
    assert all(row["match"] for row in result["cases"])
