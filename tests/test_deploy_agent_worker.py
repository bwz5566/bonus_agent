"""The deployment tests never touch real services, credentials or case data."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from tools import deploy_agent_worker as deploy


@pytest.fixture
def site(monkeypatch, tmp_path):
    project = tmp_path / "app"
    data = tmp_path / "data"
    units = tmp_path / "units"
    (project / ".venv/bin").mkdir(parents=True)
    (project / ".venv/bin/python").touch()
    (data / "cases").mkdir(parents=True)
    (data / ".mcp.env").touch()
    units.mkdir()
    props = dict(
        User="ai",
        WorkingDirectory=str(project),
        ActiveState="active",
        MainPID="902",
        EnvironmentFiles=f"{data / '.mcp.env'} (ignore_errors=no)",
        ExecStart=f"{{ path={project}/.venv/bin/bonus-agent ; argv[]={project}/.venv/bin/bonus-agent "
        f"serve --data {data} --host 127.0.0.1 --port 18080 --mcp-user ops ; }}",
    )
    commands = []

    def prop(service, key):
        if service == deploy.WORKER:
            return {
                "FragmentPath": "",
                "DropInPaths": "",
                "ActiveState": "inactive",
                "UnitFileState": "",
            }[key]
        return props[key]

    def invoke(*cmd):
        commands.append(cmd)
        if cmd[0] == "install":
            f = Path(cmd[-1])
            f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cmd[-2], f)
        if cmd[0] == "unlink":
            Path(cmd[-1]).unlink()

    monkeypatch.setattr(
        deploy.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0)
    )
    monkeypatch.setattr(deploy, "prop", prop)
    monkeypatch.setattr(deploy, "privileged", invoke)
    monkeypatch.setattr(deploy, "check_local", lambda *args: None)
    monkeypatch.setattr(deploy, "wait_ready", lambda service: None)
    monkeypatch.setattr(deploy, "require_release", lambda: "1" * 40)
    monkeypatch.setattr(deploy, "PROJECT", project)
    monkeypatch.setattr(deploy, "UNITS", units)
    return data, units, props, commands


def test_check_only_and_apply(site, monkeypatch, capsys):
    data, units, props, commands = site
    read = Path.read_text

    def deny_secret(self, *args, **kwargs):
        assert self.name != ".mcp.env"
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_secret)
    assert deploy.main([]) == 0
    assert not commands and not list(units.iterdir())
    assert deploy.main(["--apply", "--author-limit", "120000"]) == 0
    service = (units / deploy.WORKER).read_text(encoding="utf8")
    assert (
        "User=ai" in service
        and "--watch" in service
        and "--author-limit 120000" in service
        and "--author-thinking" not in service
    )
    assert "UnsetEnvironment=BONUS_DECISION_TOKEN BONUS_OPENWEBUI_USER_ID" in service
    assert "18081" not in service and "listen" not in service.lower()
    assert f"EnvironmentFile={data}/.mcp.env" in service
    assert (data / ".mcp.env").stat().st_size == 0
    assert not (units / deploy.SERVER).exists()
    assert ("systemctl", "restart", deploy.SERVER) in commands
    assert ("systemctl", "restart", deploy.WORKER) in commands
    assert "argv[]" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "record", [{"status": "running"}, {"status": "other"}, "malformed"]
)
def test_no_changes_if_running_or_uncertain(site, record):
    data, units, _, commands = site
    case = data / "cases" / "0123456789ab"
    case.mkdir()
    (case / "task.json").write_text(
        json.dumps(record) if isinstance(record, dict) else record
    )
    assert deploy.main(["--apply", "--author-limit", "200"]) != 0
    assert not commands and not list(units.iterdir())


def test_refuses_existing_custom_service(site):
    _, units, _, commands = site
    worker = units / deploy.WORKER
    worker.write_text("handwritten")
    assert deploy.main(["--apply", "--author-limit", "200"]) != 0
    assert not commands and worker.read_text() == "handwritten"


def test_wrong_port_and_directory_fail_closed(site):
    _, _, props, commands = site
    props["ExecStart"] = props["ExecStart"].replace("18080", "8000")
    assert deploy.main(["--apply", "--author-limit", "200"]) != 0
    props["WorkingDirectory"] += "-elsewhere"
    assert deploy.main([]) != 0
    assert not commands


def test_failure_restores_previous_unit_files(site, monkeypatch):
    _, units, _, _ = site
    assert deploy.main(["--apply", "--author-limit", "300", "--author-thinking", "repair"]) == 0
    before = {p: p.read_bytes() for p in units.rglob("*") if p.is_file()}

    def fail(service):
        if service == deploy.WORKER:
            raise deploy.Blocked("worker unavailable")

    monkeypatch.setattr(deploy, "wait_ready", fail)
    assert deploy.main(["--apply", "--author-limit", "400", "--author-thinking", "adaptive"]) != 0
    assert {p: p.read_bytes() for p in units.rglob("*") if p.is_file()} == before


def test_command_failure_does_not_log_process_output(monkeypatch, capsys):
    def fail(*args, **kwargs):
        return subprocess.CompletedProcess([], 1, "private", "secret")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(deploy.Blocked) as exc:
        deploy.prop(deploy.SERVER, "ExecStart")
    assert "private" not in str(exc.value) and "secret" not in str(exc.value)
    assert not capsys.readouterr().out


def test_new_job_during_sudo_prevents_restart(site, monkeypatch):
    data, units, _, commands = site

    def authenticate(*args, **kwargs):
        case = data / "cases" / "0123456789ab"
        case.mkdir()
        (case / "task.json").write_text('{"status":"running"}')
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(subprocess, "run", authenticate)
    assert deploy.main(["--apply", "--author-limit", "200"]) != 0
    assert not commands and not list(units.iterdir())


def test_explicit_limit_and_repeat_update(site):
    data, units, _, commands = site
    with pytest.raises(SystemExit):
        deploy.main(["--apply"])
    assert not commands
    case = data / "cases" / "0123456789ab"
    case.mkdir()
    (case / "task.json").write_text('{"status":"done"}')
    for _ in range(2):
        assert deploy.main(["--apply", "--author-limit", "12345"]) == 0
    assert len([cmd for cmd in commands if cmd[0] == "install"]) == 3
    dispatch = units / (deploy.SERVER + ".d") / "worker-dispatch.env"
    assert "BONUS_AGENT_DISPATCH=1" in dispatch.read_text()


@pytest.mark.parametrize("mode", ["repair", "adaptive"])
def test_preserve_explicit_thinking_on_upgrade_until_disabled(site, mode, capsys):
    data, units, _, commands = site
    worker = units / deploy.WORKER
    apply = ["--apply", "--author-limit", "300"]
    assert deploy.main(["--author-thinking", mode]) == 0
    assert not commands and not worker.exists()
    assert deploy.main(apply + ["--author-thinking", mode]) == 0
    first = worker.read_bytes()
    assert f"--author-thinking {mode}".encode() in first
    commands.clear()
    capsys.readouterr()
    assert deploy.main([]) == 0
    assert not commands and mode in capsys.readouterr().out
    assert deploy.main(apply) == 0
    assert worker.read_bytes() == first
    assert not any(c[0] == "install" for c in commands)
    assert deploy.main(["--apply", "--author-limit", "600"]) == 0
    assert worker.read_bytes() == first.replace(b"--author-limit 300", b"--author-limit 600")
    assert deploy.main(apply + ["--author-thinking", "off"]) == 0
    assert worker.read_text(encoding="utf8") == deploy.units("ai", data, 300)[worker]
    assert deploy.main(apply) == 0
    assert "--author-thinking" not in worker.read_text(encoding="utf8")


def test_reject_unrecognized_thinking_and_edited_managed_unit(site, capsys):
    data, units, _, commands = site
    worker = units / deploy.WORKER
    apply = ["--apply", "--author-limit", "300"]
    with pytest.raises(SystemExit):
        deploy.main(apply + ["--author-thinking", "always"])
    with pytest.raises(deploy.Blocked):
        deploy.units("ai", data, 300, "off\nExecStart=unexpected")
    assert not commands and not worker.exists()
    edited = deploy.units("ai", data, 300)[worker].replace(
        "--watch", "--watch --author-thinking repair --author-thinking private"
    )
    worker.write_text(edited, encoding="utf8")
    assert deploy.main(apply) == 1
    assert not commands and worker.read_text(encoding="utf8") == edited
    captured = capsys.readouterr()
    assert "private" not in captured.err + captured.out


def test_concurrent_thinking_change_during_sudo_is_not_overwritten(site, monkeypatch):
    data, units, _, commands = site
    worker = units / deploy.WORKER
    apply = ["--apply", "--author-limit", "300"]
    assert deploy.main(apply) == 0
    commands.clear()
    newer = deploy.units("ai", data, 300, "adaptive")[worker]

    def authenticate(*args, **kwargs):
        worker.write_text(newer, encoding="utf8")
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(subprocess, "run", authenticate)
    assert deploy.main(apply) == 1
    assert not commands and worker.read_text(encoding="utf8") == newer


def test_detached_tag_and_main_ancestry_required(monkeypatch):
    sha = "1" * 40
    answers = {"branch": "", "status": "", "rev-parse": sha, "tag": "v2.0.0",
               "cat-file": "tag", "merge-base": sha}
    monkeypatch.setattr(deploy, "run", lambda *cmd: answers[cmd[1]])
    for key, value in [("branch", "main"), ("status", "M a"), ("tag", "wip"),
                       ("cat-file", "commit"), ("merge-base", "2"*40)]:
        with monkeypatch.context() as m:
            m.setitem(answers, key, value)
            with pytest.raises(deploy.Blocked):
                deploy.require_release()
    assert deploy.require_release() == sha


def test_rotation_keeps_the_user_and_budget_and_never_prints_tokens(capsys):
    plain = ("BONUS_MCP_TOKEN=old1\nBONUS_DECISION_TOKEN=old2\n"
             "BONUS_OPENWEBUI_USER_ID=u45\nBONUS_CASE_TOKEN_LIMITS=case=1200\n")
    result = deploy.rotated_env(plain)
    first, second, *others = result.splitlines()
    assert first.split("=")[1] != second.split("=")[1] and "old" not in result
    assert others == plain.splitlines()[2:]
    assert not capsys.readouterr().out
    for bad in ("", plain + "BONUS_MCP_TOKEN=double\n", plain.replace("=u45", "=")):
        with pytest.raises(deploy.Blocked):
            deploy.rotated_env(bad)


def test_proxy_accepts_only_two_paths_and_never_overwrites(tmp_path):
    target = tmp_path / "candidate"
    deploy.write_proxy(target)
    raw = target.read_text(encoding="utf8")
    assert raw.count("proxy_pass ") == 2 and "listen 127.0.0.1:18081;" in raw
    assert "location = /decision " in raw and "location = /mcp " in raw
    assert "/integrations/openwebui/decision;" in raw and "location / { return 404; }" in raw
    assert "proxy_buffering off" in raw and "if ($http_origin" in raw
    with pytest.raises(FileExistsError):
        deploy.write_proxy(target)


def test_rotation_undo_before_server_rollback(site, monkeypatch):
    data, _, _, _ = site
    old = "BONUS_MCP_TOKEN=original\n"
    env = data / ".mcp.env"
    env.write_text(old, encoding="utf8")
    monkeypatch.setattr(deploy, "stage_rotation", lambda p: (old, "candidate"))
    monkeypatch.setattr(deploy, "replace_private", lambda p, v: p.write_text(v, encoding="utf8"))
    def fail_once(service):
        assert env.read_text(encoding="utf8") == "candidate"
        raise deploy.Blocked("restart failed")
    monkeypatch.setattr(deploy, "wait_ready", fail_once)
    assert deploy.main(["--apply", "--author-limit", "300", "--rotate-tokens"]) == 1
    assert env.read_text(encoding="utf8") == old
