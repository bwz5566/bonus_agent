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


def _same_round(tmp_path):
    import json
    cs = audit.cs
    out = tmp_path / 'out'
    archive = out / 'history' / '第3轮'
    archive.mkdir(parents=True)
    (archive / 'result.xlsx').write_bytes(b'verified-round-3')
    (archive / 'detail.json').write_bytes(b'detail')
    files = {key:[name, cs.sha256(archive / name)] for key, name in [
        ('excel', 'result.xlsx'), ('detail', 'detail.json')]}
    last = {'n':3, 'status':'OK', 'outputs':files}
    data = json.dumps({'rounds':[last]})
    for folder in (out, archive):
        (folder / cs.CASE_FILE).write_text(data, encoding='utf-8')
    return out, archive, last, files['excel'][1]


def test_explicit_review_copy_does_not_change_active_delivery(tmp_path):
    cs = audit.cs
    out, saved, last, digest = _same_round(tmp_path)
    before = cs.sha256(out / cs.CASE_FILE)
    assert cs.verified_review_copy(out, 3, digest) == b'verified-round-3'
    assert cs.sha256(out / cs.CASE_FILE) == before
    assert not (out / 'result.xlsx').exists()
    with pytest.raises(cs.DeliveryError):
        cs.verified_workbook(out)
    assert audit._archive_receipt(out, last) == 2
    with pytest.raises(cs.ConfirmError):
        cs.verified_review_copy(out, 2, digest)
    with pytest.raises(cs.ConfirmError):
        cs.verified_review_copy(out, 3, 'f' * 64)


@pytest.mark.parametrize('fault', [
    'different_round', 'duplicate', 'wrong_version', 'wrong_excel', 'changed_detail',
    'missing_detail', 'missing_manifest', 'recovery', 'damaged_active', 'changed_output',
    'restored_current', 'invalid_record', 'unapproved', 'damaged_archive'])
def test_review_copy_requires_current_unique_round_and_entire_intact_archive(tmp_path, fault):
    import json
    cs = audit.cs
    out, saved, last, digest = _same_round(tmp_path)
    head = out / cs.CASE_FILE
    manifest = saved / cs.CASE_FILE
    data = {'rounds':[last]}
    if fault == 'different_round':
        manifest.write_text(json.dumps({'rounds':[dict(last,n=2)]}))
    elif fault == 'duplicate':
        head.write_text(json.dumps({'rounds':[last,last]}))
    elif fault == 'wrong_version':
        head.write_text(json.dumps({'rounds':[dict(last,revision_id='changed')]}))
    elif fault == 'wrong_excel':
        (saved / 'result.xlsx').write_bytes(b'changed')
    elif fault == 'changed_detail':
        (saved / 'detail.json').write_bytes(b'changed')
    elif fault == 'missing_detail':
        (saved / 'detail.json').unlink()
    elif fault == 'missing_manifest':
        manifest.unlink()
    elif fault == 'recovery':
        head.write_text(json.dumps(dict(data,_recovery={'source':'backup'})))
    elif fault == 'damaged_active':
        head.with_suffix('.previous.json').write_bytes(head.read_bytes())
        head.write_text('{')
    elif fault == 'damaged_archive':
        manifest.write_text('{')
    elif fault == 'changed_output':
        (out / 'result.xlsx').write_bytes(b'edited')
    elif fault == 'restored_current':
        for name in ('result.xlsx','detail.json'):
            (out / name).write_bytes((saved / name).read_bytes())
    elif fault == 'invalid_record':
        last['outputs']['excel'][0] = '../result.xlsx'
        head.write_text(json.dumps(data))
        manifest.write_text(json.dumps(data))
    elif fault == 'unapproved':
        head.write_text(json.dumps({'rounds':[dict(last,status='AWAITING_TOTAL_CONFIRMATION')]}))
    with pytest.raises(cs.ConfirmError):
        cs.verified_review_copy(out, 3, digest)


@pytest.mark.parametrize("filename", ["detail.json", "basis.xlsx"])
def test_missing_report_cannot_hide_a_second_mismatched_live_output(tmp_path, filename):
    import json
    cs = audit.cs
    out, saved, last, digest = _same_round(tmp_path)
    if filename != "detail.json":
        (saved / "detail.json").rename(saved / filename)
        last["outputs"]["detail"][0] = filename
        for folder in (out, saved):
            (folder / cs.CASE_FILE).write_text(json.dumps({"rounds":[last]}), encoding="utf8")
    (out / filename).write_bytes(b"unexpected live data")
    issue = cs.delivery_status(out, last["outputs"])
    assert issue["reason"] == "changed" and issue["file"] == filename
    assert cs.review_copy_info(out, {"rounds":[last]}, issue) is None
    with pytest.raises(cs.ConfirmError):
        cs.verified_review_copy(out, 3, digest)


def test_archived_snapshot_must_not_reference_another_directory(tmp_path, monkeypatch):
    out, saved, last, digest = _same_round(tmp_path)
    path = saved / 'case.json'
    ref = tmp_path / 'outside.json'
    path.rename(ref)
    try:
        path.symlink_to(ref)
    except OSError:
        # This Windows account cannot create a symlink. Model only the OS
        # path classification, leaving an otherwise valid snapshot in place.
        ref.rename(path)
        original = type(path).is_symlink
        monkeypatch.setattr(type(path), "is_symlink",
                            lambda candidate: candidate == path or original(candidate))
    assert audit._archive_receipt(out, last) == 0
    with pytest.raises(audit.cs.ConfirmError):
        audit.cs.verified_review_copy(out, 3, digest)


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
