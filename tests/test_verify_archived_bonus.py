import pytest

from tools import verify_archived_bonus as audit


def test_aggregate_does_not_hide_an_unchecked_archive(monkeypatch, capsys):
    def check(out):
        if out.name == "changed":
            raise ValueError("人员结果不同")
        return dict(calculation="MATCH", delivery="MATCH" if out.name == "good" else "UNVERIFIED")
    monkeypatch.setattr(audit, "verify", check)
    assert audit.main(["changed", "good"]) == 1
    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 2 and "人员结果不同" in rows[0] and "good" in rows[1]
    assert audit.main(["unreadable", "good"]) == 1
    assert audit.main(["good"]) == 0


def test_rehearsal_never_upgrades_a_failed_live_delivery(monkeypatch, capsys):
    import json
    monkeypatch.setattr(audit, "verify", lambda _: dict(calculation="MATCH", delivery="UNVERIFIED", archive="MATCH"))
    monkeypatch.setattr(audit, "rehearse_delivery", lambda _: {"status": "MATCH"})
    assert audit.main(["--rehearse-delivery", "private"]) == 1
    row = json.loads(capsys.readouterr().out)
    assert row["drill"]["status"] == "MATCH" and row["delivery"] == "UNVERIFIED"
    monkeypatch.setattr(audit, "verify", lambda _: dict(calculation="MATCH", delivery="MATCH", archive="UNVERIFIED"))
    assert audit.main(["--rehearse-delivery", "private"]) == 1
    assert json.loads(capsys.readouterr().out)["drill"]["status"] == "SKIPPED"


def test_incomplete_archive_is_not_a_result(tmp_path):
    with pytest.raises(ValueError, match="没有当前完整案卷"):
        audit.verify(tmp_path)
    (tmp_path / "case.json").write_text('{"rounds":[{"status":"AWAITING_TOTAL_CONFIRMATION"}]}', encoding="utf8")
    with pytest.raises(ValueError, match="没有已确认总额"):
        audit.verify(tmp_path)


@pytest.mark.parametrize("issue", ["missing", "changed", "read_error", "access_denied"])
def test_all_registered_workbooks_must_be_available(tmp_path, monkeypatch, issue):
    from pathlib import Path
    cs = audit.cs
    excel = tmp_path / "result.xlsx"
    excel.write_bytes(b"approved")
    total = tmp_path / "totals.xlsx"
    total.write_bytes(b"totals")
    files = {"excel": [excel.name, cs.sha256(excel)], "basis": [total.name, cs.sha256(total)]}
    assert cs.check_output_files(tmp_path, files, capture=excel.name) == b"approved"
    original = Path.open

    def broken(path, *args, **kwargs):
        if path == total:
            raise {"missing": FileNotFoundError, "read_error": OSError, "access_denied": PermissionError}[issue](
                "private server path")
        return original(path, *args, **kwargs)
    if issue == "changed":
        total.write_bytes(b"modified")
    else:
        monkeypatch.setattr(Path, "open", broken)
    info = cs.delivery_status(tmp_path, files)
    assert info["status"] == "UNVERIFIED" and info["reason"] == issue and info["file"] == total.name
    assert "private server path" not in info["message"]
    with pytest.raises(cs.DeliveryError) as err:
        cs.check_output_files(tmp_path, files, capture=excel.name)
    assert err.value.reason == issue


@pytest.mark.parametrize("entry", [None, ["a"], ["../a", "a"*64], ["C:\\other", "a"*64],
                                   ["", "a"*64], ["result.xlsx", "no-hash"]])
def test_bad_records_never_offer_a_workbook(tmp_path, entry):
    assert audit.cs.delivery_status(tmp_path, {"excel": entry})["reason"] == "invalid_record"


def test_lightweight_status_is_never_final_validation(tmp_path):
    cs = audit.cs
    report = tmp_path / "result.xlsx"
    report.write_bytes(b"verified")
    details = tmp_path / "details.json"
    details.write_bytes(b"first")
    files = {"excel": [report.name, cs.sha256(report)], "details": [details.name, cs.sha256(details)]}
    details.write_bytes(b"second")
    assert cs.delivery_status(tmp_path, files)["status"] == "READABLE"
    with pytest.raises(cs.DeliveryError, match="不一致"):
        cs.check_output_files(tmp_path, files, capture=report.name)



def test_matching_history_is_independent_of_current_delivery_and_never_substituted(tmp_path, monkeypatch):
    import json
    cs = audit.cs
    out = tmp_path / "out"
    saved = out / "history" / "第3轮"
    saved.mkdir(parents=True)
    archive = saved / "result.xlsx"
    archive.write_bytes(b"original")
    outputs = {"excel": [archive.name, cs.sha256(archive)]}
    rnd = {"n": 3, "status": "OK", "outputs": outputs}
    (saved / cs.CASE_FILE).write_text(json.dumps({"rounds":[rnd]}), encoding="utf-8")
    receipt = {"status": "PASS"}
    state = {"period": "P", "adaptive_report_validation": receipt}
    monkeypatch.setattr(audit, "replay", lambda _: (state, rnd, receipt, {"pool": 0, "projects": {}},
                                                     {"summary_only": True}, None, None))
    monkeypatch.setattr(cs, "_load_verified_round", lambda _: ({}, rnd, outputs))
    monkeypatch.setattr(audit.rv, "state_of", lambda _: state)
    result = audit.verify(out)
    assert result["delivery_issue"] == "missing" and result["delivery"] == "UNVERIFIED"
    assert result["archive"] == "MATCH" and result["archive_files"] == 1
    (out / archive.name).write_bytes(b"original")
    archive.write_bytes(b"tampered")
    result = audit.verify(out)
    assert result["delivery"] == "MATCH" and result["archive"] == "UNVERIFIED"
    archive.write_bytes(b"original")
    (saved / cs.CASE_FILE).write_text(json.dumps({"rounds":[dict(rnd,n=4)]}), encoding="utf-8")
    assert audit.verify(out)["archive"] == "UNVERIFIED"


def test_recovery_copy_does_not_make_a_stale_result_current(tmp_path):
    import json
    cs = audit.cs
    xlsx = tmp_path / "result.xlsx"
    xlsx.write_bytes(b"previous")
    outputs = {"excel": [xlsx.name, cs.sha256(xlsx)]}
    record = json.dumps({"rounds":[{"n": 1, "status": "OK", "outputs": outputs}]})
    path = tmp_path / cs.CASE_FILE
    path.write_text(record, encoding="utf8")
    assert cs.verified_workbook(tmp_path) == b"previous"
    path.with_suffix(".previous.json").write_text(record, encoding="utf8")
    path.write_text("{", encoding="utf8")
    assert cs.load_case(tmp_path)["_recovery"]["source"] == "previous"
    with pytest.raises(cs.ConfirmError, match="旧备份"):
        cs.verified_workbook(tmp_path)


def test_rebuild_cannot_write_into_case_or_existing_directory(tmp_path):
    out = tmp_path / "original" / "out"
    out.mkdir(parents=True)
    for bad in (out / "more", out.parent / "tmp", tmp_path):
        with pytest.raises(ValueError, match="全新目录"):
            audit.rebuild(out, bad)
    assert not (out / "more").exists()
