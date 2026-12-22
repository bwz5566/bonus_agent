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
