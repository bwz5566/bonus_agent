"""Install the local Agent alongside an existing Linux bonus-agent.service.

Run from the application's own checkout as its unprivileged service user.
No key file contents, service environment values or case inputs are read.
"""

from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


PROJECT = Path(__file__).resolve().parents[1]
UNITS = Path("/etc/systemd/system")
SERVER = "bonus-agent.service"
WORKER = "bonus-agent-worker.service"
THINKING_MODES = ("off", "repair", "adaptive")
HEADER = "# Managed by tools/deploy_agent_worker.py\n"


class Blocked(RuntimeError):
    pass


def run(*cmd):
    # Never forward systemctl properties, command lines or error output into chat/logs.
    result = subprocess.run(
        cmd, cwd=PROJECT, capture_output=True, timeout=120, text=True, check=False
    )
    if result.returncode:
        raise Blocked("命令未成功，请在服务器检查 systemd 状态、运行权限及依赖。")
    return result.stdout.strip()


def prop(service, key):
    return run("systemctl", "show", service, f"--property={key}", "--value")


def privileged(*cmd):
    run("sudo", "-n", "--", *cmd)


def check_local(user, data):
    import pwd

    if (
        sys.platform != "linux"
        or not os.geteuid()
        or pwd.getpwuid(os.geteuid()).pw_name != user
    ):
        raise Blocked("请以现有 bonus-agent 服务的普通运行账号执行脚本。")
    for p in [PROJECT, data]:
        if not re.fullmatch(r"/[\w./-]+", str(p), re.ASCII) or p.resolve() != p:
            raise Blocked("当前安装助手仅支持无空格、无符号链接的绝对目录。")
    env = data / ".mcp.env"
    if not env.is_file() or env.is_symlink() or env.stat().st_mode & 0o077:
        raise Blocked("请检查数据目录 .mcp.env 是否存在，并将权限设为 600。")
    state = data / "agent-state"
    if state.is_symlink() or (
        state.exists() and (not state.is_dir() or state.stat().st_mode & 0o077)
    ):
        raise Blocked("agent-state 应为服务账号独占目录，权限 700。")
    run(
        str(PROJECT / ".venv/bin/python"),
        "-B",
        "-c",
        "import mcp.client, httpx2, openai, bonus_agent.agent_worker, bonus_agent.mcp.server",
    )


def inspect_service():
    if prop(SERVER, "ActiveState") != "active":
        raise Blocked("原奖金服务尚未运行。请先确认原部署可用。")
    if Path(prop(SERVER, "WorkingDirectory")) != PROJECT:
        raise Blocked("当前脚本不在现有服务工作目录中，请检查部署路径。")
    user = prop(SERVER, "User")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user) or user == "root":
        raise Blocked("请核对服务运行账号。")
    cmd = prop(SERVER, "ExecStart")

    def flag(name):
        matches = re.findall(rf"(?:^|\s)--{name}(?:=|\s+)([^;\s]+)", cmd)
        if len(matches) != 1:
            raise Blocked(f"请核对原服务的 --{name} 参数。")
        return matches[0]

    if (
        f"{PROJECT}/.venv/bin/bonus-agent serve " not in cmd
        or flag("host") != "127.0.0.1"
        or flag("port") != "18080"
        or not flag("mcp-user")
    ):
        raise Blocked("仅支持已有 .venv、MCP 账号和 127.0.0.1:18080 的同机部署。")
    data = Path(flag("data"))
    paths = prop(SERVER, "EnvironmentFiles").split()
    if str(data / ".mcp.env") not in paths or not (data / "cases").is_dir():
        raise Blocked("原服务的数据目录、案卷目录及 .mcp.env 引用未能对应。")
    fragment = prop(WORKER, "FragmentPath")
    if (fragment and Path(fragment) != UNITS / WORKER) or prop(WORKER, "DropInPaths"):
        raise Blocked("发现自定义 worker 单元或覆盖配置，请先核对，未接管。")
    check_local(user, data)
    return user, data


def require_idle(data):
    for directory in (data / "cases").iterdir():
        if directory.is_symlink():
            raise Blocked("案卷目录含符号链接，无法安全核实任务。")
        record = directory / "task.json"
        if record.is_symlink():
            raise Blocked("任务回执指向符号链接，无法安全核实任务。")
        try:
            job = json.loads(record.read_text(encoding="utf8"))
        except FileNotFoundError:
            continue  # No job has run in this case.
        except ValueError:
            raise Blocked("任务回执无法解析，停止更新。") from None
        state = job.get("status") if isinstance(job, dict) else None
        if state not in ("done", "failed", "interrupted"):
            raise Blocked("仍有运行中的任务，或任务状态不明确。请核对后再更新。")


def units(user, data, limit, author_thinking="off"):
    if author_thinking not in THINKING_MODES:
        raise Blocked("编制思考模式无效，未修改服务。")
    # Keep the original ExecStart byte-for-byte when thinking is off.
    thinking = "" if author_thinking == "off" else f" --author-thinking {author_thinking}"
    dropin = UNITS / f"{SERVER}.d"
    dispatch = dropin / "worker-dispatch.env"
    # The last EnvironmentFile overrides any earlier opt-out without rewriting
    # the protected file. No decision credentials enter the worker environment.
    return {
        dispatch: HEADER + "BONUS_AGENT_DISPATCH=1\n",
        dropin / "99-bonus-agent-worker.conf": HEADER
        + f"[Service]\nEnvironmentFile={dispatch}\n",
        UNITS / WORKER: HEADER
        + f"""[Unit]
Description=Bonus Agent MCP worker
Wants={SERVER}
After={SERVER}

[Service]
Type=simple
User={user}
WorkingDirectory={PROJECT}
EnvironmentFile={data}/.mcp.env
UnsetEnvironment=BONUS_DECISION_TOKEN BONUS_OPENWEBUI_USER_ID
UMask=0077
ExecStart={PROJECT}/.venv/bin/python -m bonus_agent.agent_worker --watch --model deepseek-flash --author-limit {limit} --state-dir {data}/agent-state{thinking}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
""",
    }


def previous(files):
    saved = {}
    for path in files:
        if path.is_symlink() or path.parent.is_symlink():
            raise Blocked("部署路径含符号链接，请先检查 systemd 配置。")
        if not path.exists():
            saved[path] = None
            continue
        with path.open(encoding="utf8") as stream:
            if stream.readline() != HEADER:
                raise Blocked(
                    "发现手工维护的部署文件。为保留原有设置，请使用手工更新方式。"
                )
            saved[path] = HEADER + stream.read()
    return saved


def installed_thinking(user, data, worker):
    """Inherit only a mode from an exact unit generated by this installer."""
    if worker is None:
        return "off"
    limit = re.search(r" --author-limit ([1-9][0-9]*) ", worker)
    if limit:
        for mode in THINKING_MODES:
            if worker == units(user, data, limit[1], mode)[UNITS / WORKER]:
                return mode
    raise Blocked("现有常驻单元与托管配置不符，无法核实编制思考模式。请先检查手工改动。")


def replace(path, content):
    if content is None:
        if path.exists():
            privileged("unlink", str(path))
        return
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder) / "unit"
        temp.write_text(content, encoding="utf8")
        privileged("install", "-D", "-m", "0644", str(temp), str(path))


def wait_ready(service):
    pid = prop(service, "MainPID")
    for _ in range(5):
        time.sleep(1)
        if (
            pid in ("", "0")
            or prop(service, "ActiveState") != "active"
            or prop(service, "MainPID") != pid
        ):
            raise Blocked("服务启动不稳定，请在服务器查看对应单元日志。")
    if service == SERVER:
        # Allow a cold interpreter to import the app. No token or RPC is sent.
        for _ in range(25):
            conn = HTTPConnection("127.0.0.1", 18080, timeout=2)
            try:
                conn.request("POST", "/mcp", body=b"")
                if conn.getresponse().status != 401:
                    raise Blocked("未检测到原服务的 MCP 鉴权入口。")
                return
            except (OSError, HTTPException):
                time.sleep(1)
            finally:
                conn.close()
        raise Blocked("等待本机服务就绪超时。")


def apply(data, files, saved):
    if subprocess.run(["sudo", "-v"], check=False).returncode:
        raise Blocked("未获得安装 systemd 单元的 sudo 权限。")
    if previous(files) != saved:
        raise Blocked("部署期间单元配置发生了变化，请重新检查后再应用。")
    was_active = prop(WORKER, "ActiveState") == "active"
    enabled = prop(WORKER, "UnitFileState") == "enabled"
    require_idle(data)
    restarted = False
    try:
        for path, content in files.items():
            if content != saved[path]:
                replace(path, content)
        privileged("systemctl", "daemon-reload")
        require_idle(data)
        restarted = True
        privileged("systemctl", "restart", SERVER)
        wait_ready(SERVER)
        require_idle(data)
        privileged("systemctl", "restart", WORKER)
        wait_ready(WORKER)
        if not enabled:
            privileged("systemctl", "enable", WORKER)
    except (
        Blocked,
        OSError,
        subprocess.SubprocessError,
        HTTPException,
        KeyboardInterrupt,
    ):
        if restarted:
            require_idle(data)
            privileged("systemctl", "stop", WORKER)
        for path, content in saved.items():
            if files[path] != content:
                replace(path, content)
        privileged("systemctl", "daemon-reload")
        if restarted:
            privileged("systemctl", "restart", SERVER)
            if was_active:
                privileged("systemctl", "restart", WORKER)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="同机常驻奖金 Agent 部署检查，默认不作修改。"
    )
    parser.add_argument("--apply", action="store_true", help="安装托管单元并重启服务")
    parser.add_argument(
        "--author-limit", type=int, help="每案累计编制 tokens 上限，应用时必填"
    )
    parser.add_argument(
        "--author-thinking", choices=THINKING_MODES,
        help="编制思考模式。首次部署默认 off，升级时省略则保留原模式。启用思考可能增加用量。",
    )
    args = parser.parse_args(argv)
    if (args.apply and args.author_limit is None) or (
        args.author_limit is not None and args.author_limit < 1
    ):
        parser.error("应用部署需要明确提供正整数 --author-limit。")
    try:
        user, data = inspect_service()
        require_idle(data)
        saved = previous(units(user, data, args.author_limit))
        current = installed_thinking(user, data, saved[UNITS / WORKER])
        mode = args.author_thinking or current
        files = units(user, data, args.author_limit, mode)
        print(f"编制思考模式 {mode}。" + ("启用思考可能增加模型用量。" if mode != "off" else ""))
        print("服务目录、MCP 配置路径和程序依赖检查通过，未发现运行中案卷。")
        if not args.apply:
            print("仅检查，未重启或写入。常驻单元状态为", prop(WORKER, "ActiveState"))
            return 0
        apply(data, files, saved)
        print(
            "部署完成，服务进程通过启动检查。请在首个授权案卷核对节点提交和复核结果。"
        )
        return 0
    except Blocked as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError, HTTPException):
        print("更新未完成，请检查系统服务、任务状态、依赖和文件权限。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
