import sys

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


@pytest.mark.parametrize("replacement", [b"first!", b"fIRST", b""])
def test_status_detects_changed_details_and_download_still_rechecks(tmp_path, replacement):
    import os
    cs = audit.cs
    report = tmp_path / "result.xlsx"
    report.write_bytes(b"verified")
    details = tmp_path / "details.json"
    details.write_bytes(b"first")
    files = {"excel": [report.name, cs.sha256(report)], "details": [details.name, cs.sha256(details)]}
    stat = details.stat()
    assert cs.delivery_status(tmp_path, files)["status"] == "READABLE"
    details.write_bytes(replacement)
    os.utime(details, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    info = cs.delivery_status(tmp_path, files)
    assert (info["status"], info["reason"], info["file"]) == ("UNVERIFIED", "changed", details.name)
    with pytest.raises(cs.DeliveryError, match="不一致"):
        cs.check_output_files(tmp_path, files, capture=report.name)
    details.write_bytes(b"first")
    assert cs.delivery_status(tmp_path, files)["status"] == "READABLE"
    details.write_bytes(b"later")
    with pytest.raises(cs.DeliveryError, match="不一致"):
        cs.check_output_files(tmp_path, files, capture=report.name)


def test_status_does_not_hide_a_second_issue_behind_a_changed_workbook(tmp_path):
    cs = audit.cs
    files = {"excel": ["result.xlsx", "f" * 64], "details": ["commission_details.json", "1" * 64]}
    (tmp_path / "result.xlsx").write_bytes(b"other")
    info = cs.delivery_status(tmp_path, files)
    assert info["reason"] == "changed"
    assert [item["reason"] for item in info["issues"]] == ["changed", "missing"]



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
    (out / cs.CASE_FILE).write_text(json.dumps({"rounds": [rnd]}), encoding="utf-8")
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


def test_diagnose_all_files_without_revealing_server_paths(tmp_path,monkeypatch):
    from pathlib import Path
    from bonus_agent.infra import atomic
    cs=audit.cs
    names=["result.xlsx","summary.json","missing.json","unavailable.log"]
    for name in names:
        (tmp_path/name).write_bytes(b"x")
    outputs={k:[n,cs.sha256(tmp_path/n)] for k,n in zip(("excel","details","summary","log"),names)}
    (tmp_path/names[2]).unlink()
    orig=Path.open
    def read(path,*args,**kwargs):
        if path.name in names[:2]:
            ex=PermissionError(13,"Private storage reason",str(path))
            ex.winerror=5
            raise ex
        if path.name==names[-1]:
            raise OSError("Private storage reason")
        return orig(path,*args,**kwargs)
    def no_wait(_):
        pytest.fail("permanent errors cannot consume a retry")
    monkeypatch.setattr(atomic.time,"sleep",no_wait)
    monkeypatch.setattr(Path,"open",read)
    report=cs.delivery_status(tmp_path,outputs)
    assert report["status"]=="UNVERIFIED" and report["reason"]=="access_denied"
    assert [(item["file"],item["reason"]) for item in report["issues"]]==list(zip(
        names,["access_denied","access_denied","missing","read_error"]))
    assert report['issues'][1]['winerror']==5 and "拒绝访问" in report["message"]
    assert str(tmp_path) not in str(report) and "Private storage" not in str(report)
    assert "无需重新核算" in report["message"]


@pytest.mark.parametrize("code", [32,33])
@pytest.mark.parametrize("change", [True,False])
def test_recover_transient_delivery_locks_and_recheck_changed_content(tmp_path,monkeypatch,code,change):
    from pathlib import Path
    from bonus_agent.infra import atomic
    cs=audit.cs
    file=tmp_path/"result.xlsx"
    file.write_bytes(b"original")
    files={"excel":[file.name,cs.sha256(file)]}
    calls=[]
    orig=Path.open
    def locked(path,*args,**kwargs):
        if path==file:
            calls.append(1)
            if len(calls)<=2:
                ex=PermissionError("sharing")
                ex.winerror=code
                raise ex
            if change:
                with orig(file,"wb") as stream:
                    stream.write(b"changed")
        return orig(path,*args,**kwargs)
    waits=[]
    monkeypatch.setattr(atomic.time,"sleep",waits.append)
    monkeypatch.setattr(Path,"open",locked)
    if change:
        with pytest.raises(cs.DeliveryError) as err:
            cs.check_output_files(tmp_path,files,capture=file.name)
        assert err.value.reason=="changed"
    else:
        assert cs.check_output_files(tmp_path,files,capture=file.name)==b"original"
    assert len(calls)==3 and len(waits)==2


def test_many_locked_exports_share_one_small_wait_budget(tmp_path,monkeypatch):
    from pathlib import Path
    from bonus_agent.infra import atomic
    cs=audit.cs
    files={}
    for i in range(18):
        name=f"row{i}.json" if i else "result.xlsx"
        (tmp_path/name).write_bytes(b"contents")
        files[str(i) if i else "excel"]=[name,cs.sha256(tmp_path/name)]
    waits=[]
    def locked(path,*args,**kwargs):
        ex=PermissionError("sharing")
        ex.winerror=32
        raise ex
    monkeypatch.setattr(atomic.time,"sleep",waits.append)
    monkeypatch.setattr(Path,"open",locked)
    info=cs.delivery_status(tmp_path,files)
    assert 0<sum(waits)<=.8
    assert "占用" in info["message"] and len(info["issues"])==18
    assert all(x["reason"]=="in_use" for x in info["issues"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shared file handles")
@pytest.mark.parametrize("operation", ["download", "publication", "registration", "archive", "state"])
def test_windows_real_lock_and_release(tmp_path, monkeypatch, operation):
    from ctypes import WinDLL, get_last_error
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID
    from bonus_agent.infra import atomic

    kernel = WinDLL("kernel32", use_last_error=True)
    lock = kernel.CreateFileW
    lock.argtypes = LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE
    lock.restype = HANDLE
    close = kernel.CloseHandle
    close.argtypes = (HANDLE,)
    close.restype = BOOL
    file = tmp_path / "result.xlsx"
    file.write_bytes(b"example")
    files = {"excel": [file.name, audit.cs.sha256(file)]}
    handle = lock(str(file), 0x80000000, 0, None, 3, 0, None)
    assert handle != HANDLE(-1).value, get_last_error()
    waits = []

    def release(delay):
        nonlocal handle
        assert handle and close(handle)
        handle = None

    try:
        monkeypatch.setattr(atomic.time, "sleep", waits.append)
        info = audit.cs.delivery_status(tmp_path, files)
        assert info["reason"] == "in_use" and info["issues"][0]["winerror"] == 32
        assert waits == list(atomic._BACKOFF)
        monkeypatch.setattr(atomic.time, "sleep", release)
        if operation == "state":
            assert atomic.read_state_text(file) == "example"
        elif operation == "download":
            assert audit.cs.check_output_files(tmp_path, files, capture=file.name) == b"example"
        elif operation == "registration":
            assert audit.cs.output_manifest({"excel": file}, {}) == files
        elif operation == "archive":
            folder = audit.cs.archive(tmp_path, 1, {"excel":file}, registered=files)
            assert (folder / file.name).read_bytes() == b"example"
        else:
            stage = tmp_path / "stage"
            stage.mkdir()
            new = stage / file.name
            new.write_bytes(b"updated")
            verified = {}
            outputs = atomic.publish_staged(stage, tmp_path, {"excel":new}, lambda: None, verified=verified)
            files = audit.cs.output_manifest(outputs, verified)
            assert file.read_bytes() == b"updated"
        assert handle is None and audit.cs.delivery_status(tmp_path, files)["status"] == "READABLE"
    finally:
        if handle:
            close(handle)


def test_changed_archive_detail_never_offers_unusable_link(tmp_path):
    cs = audit.cs
    out, saved, last, _ = _same_round(tmp_path)
    issue = cs.delivery_status(out, last["outputs"])
    case = {"rounds": [last]}
    assert cs.review_copy_info(out, case, issue)
    (saved / "detail.json").write_bytes(b"different")
    assert cs.review_copy_info(out, case, issue) is None


@pytest.mark.parametrize("bad", [
    "pool", "pending", "person", "version", "pages", "summary_only", "count", "misassigned",
    "swapped_amounts", "swapped_projects", "wrong_role", "dropped_row", "wrong_view", "rows_version", None])
def test_mcp_transport_checked_against_verified_amounts_and_people(bad):
    individuals = [dict(id=str(i), name=f"员工{i}", amount=str(i), destination="person") for i in range(52)]
    waiting = [dict(id="P", name="留存", amount="2", destination="pending")]
    people = individuals[:3] + waiting + individuals[3:]
    projects = [dict(key=f"P{i:03}", amount=p["amount"]) for i, p in enumerate(people)]
    details = [dict(project=k["key"], person_id=p["id"], name=p["name"], role="分配", raw=p["amount"],
                    destination=p["destination"]) for k, p in zip(projects, people, strict=True)]
    basis = {"pool": "1328", "totals": {"入账": "1328"},
             "projects": {p["key"]: {"alloc": p["amount"]} for p in projects}}
    settlement = dict(people=people, allocated="1326", pending="2", residual="0", rows=details)
    calls = []

    def read(tool, **params):
        assert tool == "bonus_result" and params["version"] == "v1"
        view = params["view"]
        calls.append((view, params.get("offset")))
        if view == "summary":
            return dict(version="v1", pool="123" if bad == "pool" else "1328", projects=len(projects),
                        totals=basis["totals"], summary_only=bad == "summary_only",
                        people_count=53 if bad == "count" else 52, pending_category_count=1, recipient_count=53,
                        settlement=dict(allocated="1326", pending="0" if bad == "pending" else "2", residual="0"))
        offset = params["offset"]
        assert params["limit"] == 50
        selected = {"people": people, "individuals": individuals, "pending": waiting,
                    "projects": projects, "rows": details}[view]
        rows = [dict(p) for p in selected[offset:offset+50]]
        if bad == "person" and offset:
            rows[-1]["amount"] = "99"
        if bad == "misassigned" and view == "pending":
            rows[0]["destination"] = "person"
        # Keep all summary totals and person balances intact. Mutate only
        # the second detail page, where first-page-only checks cannot see it.
        if offset == 50 and view == "projects" and bad == "swapped_amounts":
            rows[0]["amount"], rows[1]["amount"] = rows[1]["amount"], rows[0]["amount"]
        if offset == 50 and view == "rows":
            if bad == "swapped_projects":
                rows[0]["project"], rows[1]["project"] = rows[1]["project"], rows[0]["project"]
            elif bad == "wrong_role":
                rows[-1]["role"] = "复核"
            elif bad == "dropped_row":
                rows.pop()
        wrong_version = bad == "version" or (bad == "rows_version" and view == "rows" and offset == 50)
        label = "projects" if bad == "wrong_view" and view == "rows" else view
        return dict(version="v2" if wrong_version else "v1", view=label, items=rows, count=len(selected),
                    offset=offset, next_offset=50 if len(selected)>50 and not offset and bad != "pages" else None)

    if bad:
        with pytest.raises(ValueError, match="MCP"):
            audit._check_result_values(read, "v1", basis, settlement)
    else:
        result = audit._check_result_values(read, "v1", basis, settlement)
        assert result["mcp_people"] == 52 and result["mcp_pending_categories"] == 1
        assert result["mcp_projects"] == result["mcp_allocation_rows"] == 53
        assert calls == [("summary", None), ("people", 0), ("people", 50),
                         ("individuals", 0), ("individuals", 50), ("pending", 0),
                         ("projects", 0), ("projects", 50), ("rows", 0), ("rows", 50)]


def test_summary_only_mcp_still_checks_empty_allocation_list():
    basis = dict(pool="3", totals={"应计": "3"}, projects={"a": {"alloc": "3"}})
    settlement = dict(summary_only=True, people=[], rows=[])
    visited = []

    def call(tool, *, view, version, **params):
        visited.append(view)
        if view == "summary":
            return dict(version=version, pool="3", totals=basis["totals"], projects=1, settlement={},
                        summary_only=True, people_count=0, pending_category_count=0, recipient_count=0)
        items = [{"key": "a", "amount": "3"}] if view == "projects" else []
        return dict(version=version, view=view, offset=0, count=len(items), items=items, next_offset=None)

    result = audit._check_result_values(call, "v1", basis, settlement)
    assert "rows" in visited and result["mcp_allocation_rows"] == 0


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
