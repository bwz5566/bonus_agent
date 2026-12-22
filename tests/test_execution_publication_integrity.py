"""Formal-entry and actual file publication regression tests (no provider calls)."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent import commission_chain as chain, adaptive_export
from bonus_agent.agent import run_agent
from bonus_agent.infra.atomic import publish_staged
from bonus_agent.llm import FakeLLM
from bonus_agent.recovery import fingerprint
from test_adaptive_commission_workflow import Contracts, _write_sources


def _deny(code):
    error = PermissionError("simulated output read")
    error.winerror = code
    raise error


def test_publication_retries_only_the_locked_read_not_promotion_or_review(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic
    pending = tmp_path / "stage"
    pending.mkdir()
    source = pending / "result.xlsx"
    source.write_bytes(b"original")
    target = tmp_path / source.name
    visits, reads, waits = [], [], []
    real_digest = atomic._digest

    def read(path):
        if path == target:
            reads.append(path)
            if len(reads) == 1:
                _deny(32)
        return real_digest(path)

    monkeypatch.setattr(atomic, "_digest", read)
    monkeypatch.setattr(atomic.time, "sleep", waits.append)
    publish_staged(pending, tmp_path, {"book": source}, lambda: visits.append(target.exists()))
    assert target.read_bytes() == b"original"
    assert visits == [False, True] and len(reads) == 2 and waits == [atomic._BACKOFF[0]]


def test_unreadable_existing_destination_cannot_replace_any_member(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic
    stage = tmp_path / "stage"
    stage.mkdir()
    files = {k:stage / k for k in ("book", "detail")}
    for src in files.values():
        src.write_bytes(b"new")
        (tmp_path / src.name).write_bytes(b"old")
    real_open = Path.open
    promotions, waits = [], []
    def guard(path, *args, **kwargs):
        if path == tmp_path / "detail":
            _deny(5)
        return real_open(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guard)
        patch.setattr(atomic.time, "sleep", waits.append)
        patch.setattr(atomic, "_promote", lambda *args: promotions.append(args))
        with pytest.raises(PermissionError, match="detail"):
            publish_staged(stage, tmp_path, files, lambda: None)
    assert not waits and not promotions
    assert all((tmp_path / k).read_bytes() == b"old" for k in files)


def test_changed_workpaper_after_successful_readback_cannot_be_registered(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic
    out = tmp_path / "out"
    paths = _write_sources(tmp_path / "materials")
    fixture = Contracts()
    fixture.bad_gross = False
    llm = FakeLLM(fixture.primary, name="fixture-flash")
    llm.checker_llm = FakeLLM(fixture.reviewer, name="fixture-pro")
    sc = SimpleNamespace(execution=chain.ADAPTIVE_MODE, files=[], rule_store=None)
    real_publish = atomic.publish_staged
    edits = []
    def replace_after_publication(*args, **kwargs):
        result = real_publish(*args, **kwargs)
        if "basis" in result:
            edits.append(result["basis"])
            result["basis"].write_bytes(b"modified after the successful readback")
        return result
    monkeypatch.setattr(atomic, "publish_staged", replace_after_publication)
    with pytest.raises(ValueError, match="总额预核算.xlsx.*变"):
        run_agent(llm, paths, out, scenario=sc, period="2027-01", max_steps=250)
    assert edits == [out / "总额预核算.xlsx"]
    assert not (out / cs.CASE_FILE).exists()


def test_round_copy_retries_transient_read_and_never_overwrites_history(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic
    import shutil
    item = tmp_path / "result.xlsx"
    item.write_bytes(b"confirmed")
    copy = shutil.copy2
    waits = []
    def copy_locked(source, target):
        if not waits:
            _deny(33)
        return copy(source, target)
    monkeypatch.setattr(shutil, "copy2", copy_locked)
    monkeypatch.setattr(atomic.time, "sleep", waits.append)
    saved = cs.archive(tmp_path, 2, {"book": item})
    assert waits == [atomic._BACKOFF[0]]
    item.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="第2轮"):
        cs.archive(tmp_path, 2, {"book": item})
    assert (saved / item.name).read_bytes() == b"confirmed"


def test_permanent_denial_does_not_publish_a_partial_archive(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic
    import shutil
    a, b = tmp_path / "one", tmp_path / "two"
    for item in (a, b):
        item.write_bytes(b"original")
    copy = shutil.copy2
    waits = []
    def copy_blocked(source, target):
        if source == b:
            _deny(5)
        return copy(source, target)
    monkeypatch.setattr(shutil, "copy2", copy_blocked)
    monkeypatch.setattr(atomic.time, "sleep", waits.append)
    with pytest.raises(PermissionError):
        cs.archive(tmp_path, 2, {"a":a, "b":b})
    assert waits == []
    assert not (tmp_path / "history" / "第2轮").exists()
    assert a.read_bytes() == b.read_bytes() == b"original"


def test_round_number_collision_is_detected_before_model_calls(tmp_path):
    out = tmp_path / "out"
    previous = out / "history" / "第1轮" / "result.xlsx"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"keep")
    primary = FakeLLM([], name="fixture-flash")
    primary.checker_llm = FakeLLM([], name="fixture-pro")
    sc = SimpleNamespace(execution=chain.ADAPTIVE_MODE, files=[], rule_store=None)
    paths = _write_sources(tmp_path / "materials")
    with pytest.raises(ValueError, match="第1轮已有留档"):
        run_agent(primary, paths, out, scenario=sc, period="2027-01", max_steps=250)
    assert primary.usage.calls == primary.checker_llm.usage.calls == 0
    assert previous.read_bytes() == b"keep"


def test_corrupt_copy_has_no_archive_link_and_preserves_the_model_checkpoint(tmp_path, monkeypatch):
    from bonus_agent.infra.atomic import is_pending_artifact
    import shutil
    item = tmp_path / "result.xlsx"
    item.write_bytes(b"original")
    outputs = {"excel": item}
    rnd = {"n": 1, "status": "OK", "outputs": cs.output_manifest(outputs, {})}
    copy = shutil.copy2
    def change_copy(source, dest):
        assert is_pending_artifact(dest.relative_to(tmp_path))
        copy(source, dest)
        if source == item:
            dest.write_bytes(b"other bytes")
    monkeypatch.setattr(shutil, "copy2", change_copy)
    with pytest.raises(ValueError, match="第1轮.*result.xlsx"):
        cs.save_round(tmp_path, {"rounds": [rnd]}, outputs)
    assert cs.load_case(tmp_path)["rounds"][-1] == rnd
    assert not list((tmp_path / "history").iterdir())
    assert item.read_bytes() == b"original"


def test_newly_published_group_cannot_change_between_readback_and_registration(tmp_path):
    staging = tmp_path / "stage"
    staging.mkdir()
    verified = {}
    files = {key: staging / name for key, name in (("excel", "book.xlsx"), ("rows", "rows.json"))}
    for p in files.values():
        p.write_bytes(b"before")
    paths = publish_staged(staging, tmp_path, files, lambda: None, verified=verified)
    assert set(cs.output_manifest(paths, verified)) == set(files)
    paths["rows"].write_bytes(b"during")
    with pytest.raises(ValueError, match="rows.json.*变化"):
        cs.output_manifest(paths, verified)


@pytest.mark.parametrize('changed_at',['settlement_review','workbook','model_route'])
def test_formal_route_stops_if_execution_version_changes_after_approval(tmp_path,monkeypatch,changed_at):
    out=tmp_path/'out';paths=_write_sources(tmp_path/'materials')
    fixture=Contracts();fixture.bad_gross=False
    changed=False
    actual_profile=chain.execution_profile
    # Use the real workflow, and inject only the observation of a changed
    # executable fingerprint. A separate release probe mutates actual bytes.
    def profile(mode=chain.MODE):
        p=actual_profile(mode)
        return fingerprint([p,'new version']) if changed and changed_at!='model_route' else p
    monkeypatch.setattr(chain,'execution_profile',profile)
    llm=FakeLLM(fixture.primary,name='fixture-flash')
    def reviewer(messages):
        nonlocal changed
        packet=json.loads(messages[-1]['content'])
        if packet.get('current_node')=='settlement_review' and changed_at in ('settlement_review','model_route'):
            changed=True
            if changed_at=='model_route':llm.checker_llm.think_timeout=987654
        return fixture.reviewer(messages)
    llm.checker_llm=FakeLLM(reviewer,name='fixture-pro')
    sc=SimpleNamespace(execution=chain.ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(llm,paths,out,scenario=sc,period='2027-01',max_steps=250)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    stored=rv.state_of(cs.load_case(out))
    cs.confirm_totals(out,chain.SCHEME,rv.receipt_token(stored),'fictional test approval')
    before=cs.load_case(out)['total_confirmations']
    if changed_at=='workbook':
        real_write=adaptive_export.write_adaptive_workbook
        def write(*args,**kwargs):
            nonlocal changed
            result=real_write(*args,**kwargs)
            if args[2] is not None:changed=True
            return result
        monkeypatch.setattr(adaptive_export,'write_adaptive_workbook',write)
    # Ensure the regression also preserves an existing, already displayed
    # workbook rather than overwriting it with the rejected candidate.
    old=(out/'总额预核算.xlsx').read_bytes()
    (out/'result.xlsx').write_bytes(old)
    final=run();case=cs.load_case(out);state=rv.state_of(case)
    assert changed and final.status=='FAILED',final.error
    assert state['adaptive_diagnostic']['details']['failure_code']=='execution_version_changed'
    assert case['total_confirmations']==before
    assert (out/'result.xlsx').read_bytes()==old
    assert 'excel' not in final.outputs
    assert not (out/'engine_results.json').exists()


def test_group_publication_rolls_back_existing_bytes_when_postcheck_fails(tmp_path):
    out=tmp_path/'out';out.mkdir();staged=out/'candidate';staged.mkdir()
    old=out/'result.xlsx';old.write_bytes(b'old approved bytes')
    a=staged/'result.xlsx';a.write_bytes(b'new candidate bytes')
    b=staged/'results.json';b.write_bytes(b'new metadata')
    checks=[]
    def verify():
        checks.append(True)
        if len(checks)==2:raise ValueError('execution version changed')
    with pytest.raises(ValueError,match='execution version changed'):
        publish_staged(staged,out,{'excel':a,'json':b},verify)
    assert old.read_bytes()==b'old approved bytes'
    assert not (out/'results.json').exists()


def test_reserved_backup_names_do_not_overwrite_valid_candidates(tmp_path):
    out = tmp_path / "out"
    staged = out / "candidate"
    staged.mkdir(parents=True)
    (out / "book").write_bytes(b"old")
    book, extra = staged / "book", staged / "book.previous"
    book.write_bytes(b"new")
    extra.write_bytes(b"other")
    items = publish_staged(staged, out, {"a": book, "b": extra}, lambda: None)
    assert items["a"].read_bytes() == b"new"
    assert items["b"].read_bytes() == b"other"


@pytest.mark.skipif(os.name != "nt", reason="Windows staging ACL inheritance")
def test_private_staging_file_is_not_moved_into_publication(tmp_path):
    import tempfile

    out = tmp_path / "out"
    out.mkdir()
    (out / "report.xlsx").write_bytes(b"old")
    with tempfile.TemporaryDirectory(dir=out) as directory:
        stage = Path(directory)
        files = {"new": stage / "result.xlsx", "existing": stage / "report.xlsx"}
        for key, path in files.items():
            path.write_bytes(key.encode())
        original = {key: path.stat().st_ino for key, path in files.items()}
        ready = publish_staged(stage, out, files, lambda: None)
        for key, path in ready.items():
            assert path.read_bytes() == key.encode()
            # NTFS rename preserves the private file identity, including its
            # staging ACL. The promoted file must instead be created in out.
            assert path.stat().st_ino != original[key]
    assert {p.name for p in out.iterdir()} == {"result.xlsx", "report.xlsx"}


@pytest.mark.skipif(os.name != "nt", reason="Windows file access control")
def test_published_access_follows_output_directory_and_preserves_prior_file(tmp_path):
    """A new file ID alone does not prove the web account can read the file."""
    import subprocess
    import tempfile

    # Use only disposable files. Return equality flags, never account names
    # or machine security descriptors in CI output. Do not change any ACLs.
    def check_policies():
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = """
        $ErrorActionPreference = 'Stop'
        function Read-TestFilePolicy($name) {
            $acl = [IO.File]::GetAccessControl([IO.Path]::GetFullPath($name))
            $sddl = $acl.GetSecurityDescriptorSddlForm([Security.AccessControl.AccessControlSections]::Access)
            # ReplaceFile can mark inheritance as processed (D:AI).
            # Compare protection and the complete ordered access entries.
            $first = $sddl.IndexOf('(')
            if ($first -lt 0) { exit 12 }
            return $acl.AreAccessRulesProtected.ToString() + $sddl.Substring($first)
        }
        if ((Read-TestFilePolicy 'first.xlsx') -ne (Read-TestFilePolicy 'ordinary.xlsx')) { exit 10 }
        if ((Read-TestFilePolicy 'existing.xlsx') -ne (Read-TestFilePolicy 'original.xlsx')) { exit 11 }
        """
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                                cwd=tmp_path, capture_output=True, timeout=30)
        assert result.returncode == 0

    (tmp_path / "ordinary.xlsx").write_bytes(b"control")
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        stage = Path(directory)
        # Same-volume renames retain the original staging policy. Keep one
        # reference and check the other after successful replacement and rollback.
        for name in ("existing.xlsx", "original.xlsx"):
            (stage / name).write_bytes(b"old")
            os.replace(stage / name, tmp_path / name)
        for payload in (b"approved", b"reject"):
            files = {name: stage / name for name in ("first.xlsx", "existing.xlsx")}
            for f in files.values():
                f.write_bytes(payload)
            if payload == b"approved":
                publish_staged(stage, tmp_path, files, lambda: None)
            else:
                def reject_new_version():
                    if (tmp_path / "existing.xlsx").read_bytes() == b"reject":
                        raise ValueError("postcheck")
                with pytest.raises(ValueError, match="postcheck"):
                    publish_staged(stage, tmp_path, files, reject_new_version)
            assert all((tmp_path / name).read_bytes() == b"approved" for name in files)
            check_policies()


def test_postcheck_must_verify_bytes_and_restore_the_whole_group(tmp_path):
    staged = tmp_path / "candidate"
    staged.mkdir()
    book = tmp_path / "result.xlsx"
    book.write_bytes(b"prior")
    files = {"workbook": staged / book.name, "detail": staged / "details.json"}
    for file in files.values():
        file.write_bytes(b"verified")

    def after_promotion():
        if (tmp_path / "details.json").exists():
            book.write_bytes(b"not the original candidate")

    with pytest.raises(ValueError, match="发布后的内容"):
        publish_staged(staged, tmp_path, files, after_promotion)
    assert book.read_bytes() == b"prior"
    assert set(tmp_path.iterdir()) == {book, staged}


def test_restore_failure_preserves_prior_copy_and_restores_other_files(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic

    staged = tmp_path / "candidate"
    staged.mkdir()
    files = {"a": staged / "a", "b": staged / "b", "c": staged / "c"}
    for key, file in files.items():
        file.write_bytes(b"new")
        if key != "c":
            (tmp_path / key).write_bytes(b"old")
    original = atomic._replace

    def fail_only_one_restore(source, target):
        if target.name == "b" and source.parent.name.startswith(".bonus-rollback-"):
            raise PermissionError("busy")
        return original(source, target)

    def gate():
        if (tmp_path / "c").exists():
            raise ValueError("postcheck failed")

    monkeypatch.setattr(atomic, "_replace", fail_only_one_restore)
    with pytest.raises(OSError, match="恢复上版文件未完成"):
        publish_staged(staged, tmp_path, files, gate)
    backups = list(tmp_path.glob(".bonus-rollback-*"))
    assert len(backups) == 1 and (backups[0] / "b").read_bytes() == b"old"
    assert not (tmp_path / "c").exists() and (tmp_path / "a").read_bytes() == b"old"
    assert not list(tmp_path.glob(".bonus-publish-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows ReplaceFileW failure mode")
def test_windows_partial_replace_restores_original(tmp_path, monkeypatch):
    from bonus_agent.infra import atomic

    staged = tmp_path / "candidate"
    staged.mkdir()
    old = tmp_path / "book"
    old.write_bytes(b"approved")
    new = staged / "book"
    new.write_bytes(b"pending")

    def partial(source, target, backup):
        assert source.parent == target.parent
        target.rename(backup)
        failure = OSError("original moved, replacement not installed")
        failure.winerror = 1177
        raise failure

    monkeypatch.setattr(atomic, "_preserve_destination", partial)
    with pytest.raises(OSError, match="original moved"):
        publish_staged(staged, tmp_path, {"excel": new}, lambda: None)
    assert old.read_bytes() == b"approved" and set(tmp_path.iterdir()) == {old, staged}


def test_staging_cannot_be_the_published_directory(tmp_path):
    p = tmp_path / "result.xlsx"
    p.write_bytes(b"approved")
    with pytest.raises(ValueError):
        publish_staged(tmp_path, tmp_path, {"excel": p}, lambda: None)
    assert p.read_bytes() == b"approved"
