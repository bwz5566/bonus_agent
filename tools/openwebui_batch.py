"""Send only a preselected batch to one Open WebUI case, then follow its real jobs.

The CLI never calls bonus_start, bonus_resume, or an approval endpoint. The
chat owns scheduling, and the existing agent_worker owns the sole model loop.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from dataclasses import dataclass
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

from bonus_agent.agent_transport import MCPTransport, TransportError
from bonus_agent.agent_worker import ACTIVE, HUMAN, Pause, event, safe_session
from bonus_agent.infra.execution import release_label


class Problem(ValueError):
    pass


@dataclass(frozen=True)
class Batch:
    root: Path
    scope: dict[str, str]
    hashes: dict[str, str]


LIMIT = 4 * 1024 * 1024
ALLOWED = {
    ".xlsx",
    ".xls",
    ".csv",
    ".txt",
    ".md",
    ".docx",
    ".pptx",
    ".pdf",
    ".png",
    ".jpeg",
    ".jpg",
}
SCOPE = ("period", "scenario", "organization", "award")
BEFORE = {"NEEDS_MATERIALS", "NEEDS_MATERIAL_CONFIRMATION", "READY"}


def _name_key(name):
    if not isinstance(name, str):
        raise Problem("原件名称必须为文本。")
    normal = unicodedata.normalize("NFKC", name).casefold().strip()
    if (
        not normal
        or normal.startswith((".", "~"))
        or normal.endswith((".", " "))
        or re.search(r'[\\/:*?"<>|\x00-\x1f]', normal)
        or Path(normal).suffix not in ALLOWED
        or name != name.strip()
        or re.search(
            "参考答案|验收答案|期望结果|结果参考|不要上传|标准答案|历史备份", normal
        )
    ):
        raise Problem("清单中有不安全的文件名、答案或不支持的格式。请只选择本次原件。")
    return normal


def _read(root, name):
    _name_key(name)
    f = root / name
    try:
        info = f.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 1024
            or f.resolve().parent != root.resolve()
            or not 0 < info.st_size <= LIMIT
        ):
            raise Problem(
                f"{name} 不是普通原件、为空或超过 MCP 的 4 MiB 上限。大文件请用聊天附件直传。"
            )
        with f.open("rb") as h:
            if not os.path.samestat(info, os.fstat(h.fileno())):
                raise Problem("读取时原件已变化，请重新核对。")
            data = h.read(LIMIT + 1)
        if len(data) != info.st_size:
            raise Problem("上传前文件大小发生变化。")
    except OSError as exc:
        raise Problem(f"无法读取清单原件 {name}。") from exc
    return data


def _input_dir(root):
    if (
        not root.is_dir()
        or root.is_symlink()
        or getattr(root.lstat(), "st_file_attributes", 0) & 1024
    ):
        raise Problem("必须指定明确的原件目录和非空清单。")
    if any(
        re.search("验收答案|不要上传|历史备份|参考答案", part)
        for part in root.resolve().parts
    ):
        raise Problem("不能从参考答案或历史目录取数。")


def local_files(batch):
    _input_dir(batch.root)
    if (
        not isinstance(batch.scope, dict)
        or set(batch.scope) != set(SCOPE)
        or not all(isinstance(v, str) and v.strip() == v for v in batch.scope.values())
        or not batch.scope["period"]
        or not batch.scope["scenario"]
        or not isinstance(batch.hashes, dict)
        or not batch.hashes
    ):
        raise Problem("清单必须提供期间、场景、组织及奖项字段和已选原件。")
    seen, files = set(), []
    for name, want in batch.hashes.items():
        key = _name_key(name)
        if key in seen:
            raise Problem("有同名或等价文件名，无法唯一匹配。")
        seen.add(key)
        data = _read(batch.root, name)
        sha = hashlib.sha256(data).hexdigest()
        if sha != want:
            raise Problem(f"{name} 与已选清单内容不同，未继续上传。")
        files.append(dict(name=name, sha256=sha, bytes=len(data)))
    return files


def save_manifest(path, root, scope, names):
    """Build an offline allow-list. Never scan or include the rest of a folder."""
    _input_dir(root)
    if not names or len({_name_key(n) for n in names}) != len(names):
        raise Problem("请逐一明确选择原件，避免空清单或重复项。")
    hashes = {name: hashlib.sha256(_read(root, name)).hexdigest() for name in names}
    local_files(Batch(root, scope, hashes))
    try:
        with path.open("x", encoding="utf-8") as dest:
            json.dump(
                dict(scope=scope, hashes=hashes), dest, indent=2, ensure_ascii=False
            )
    except OSError as exc:
        raise Problem("无法新建清单。请使用尚未占用的文件名和可写目录。") from exc


def load_manifest(path, root):
    def unique(entries):
        value = dict(entries)
        if len(value) != len(entries):
            raise Problem("清单中有重复项，请重新选择。")
        return value

    try:
        plan = json.loads(
            path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique
        )
        if not isinstance(plan, dict) or set(plan) != {"scope", "hashes"}:
            raise Problem("选择清单应只包含 scope 和 hashes。")
        batch = Batch(root, plan["scope"], plan["hashes"])
        local_files(batch)
        return batch
    except (json.JSONDecodeError, UnicodeError, OSError) as exc:
        raise Problem("无法读取选择清单，请重新生成后核对。") from exc


def scope_check(st, cid, scope, release):
    if (
        st.get("case_id") != cid
        or st.get("controller") != "external"
        or not release
        or st.get("source_release") != release
        or set(scope) != set(SCOPE)
        or any(st.get(k, "") != scope[k] for k in SCOPE)
    ):
        raise Problem("案号、期间、事业部、奖项、编制方或运行代码版本不匹配。")


async def prepare(call, cid, batch, release):
    wanted = local_files(batch)
    by_name = {item["name"]: item for item in wanted}

    async def inspect():
        st = await call("bonus_inspect_materials", case_id=cid)
        scope_check(st, cid, batch.scope, release)
        if (
            st.get("status") not in BEFORE
            or not st.get("version")
            or st.get("task")
            or st.get("round")
            or not isinstance(st.get("files"), list)
        ):
            raise Problem("只向未执行的初始案卷上传。已启动的任务请用单案跟随。")
        seen = set()
        for f in st["files"]:
            name = f.get("name")
            if (
                name in seen
                or name not in by_name
                or any(f.get(k) != v for k, v in by_name[name].items())
            ):
                raise Problem("服务端存在重复、多余或内容不同的文件，保留现状待核对。")
            seen.add(name)
        if st["status"] == "READY" and seen != set(by_name):
            raise Problem("已封存的清单不完整。")
        return st, seen

    st, seen = await inspect()
    for f in wanted:
        name = f["name"]
        if name in seen:
            continue
        data = _read(batch.root, name)
        if hashlib.sha256(data).hexdigest() != f["sha256"]:
            raise Problem(f"{name} 已变化。")
        try:
            await call(
                "bonus_attach_materials",
                case_id=cid,
                version=st["version"],
                name=name,
                content_base64=base64.b64encode(data).decode("ascii"),
            )
        except TransportError as exc:
            if not exc.retryable:
                raise
        st, after = await inspect()
        if name not in after or not seen.issubset(after):
            raise Problem("未收到完整上传回执。下次将按原清单核实，仅补缺件。")
        seen = after
        event(case=cid, verified=len(seen), expected=len(wanted))
    if seen != set(by_name):
        raise Problem("材料不全，未封存。")
    if st["status"] != "READY":
        try:
            await call(
                "bonus_finalize_materials",
                case_id=cid,
                version=st["version"],
                expected_files=wanted,
            )
        except TransportError as exc:
            if not exc.retryable:
                raise
        st, seen = await inspect()
    if st["status"] != "READY" or seen != set(by_name):
        raise Problem("未取得材料确认回执。请核对清单，禁止启动。")
    return st


def chat_request(ready):
    """Emit only opaque identifiers, never a filename or user-controlled prose."""
    cid = ready.get("case_id")
    version = ready.get("version")
    if (
        not isinstance(cid, str)
        or not re.fullmatch("[a-f0-9]{12}", cid)
        or not isinstance(version, str)
        or not re.fullmatch("[a-f0-9]{64}", version)
        or ready.get("status") != "READY"
    ):
        raise Problem("未取得有效的材料版本，不生成启动指令。")
    return (
        f"仅处理案卷 {cid}，单案跟进已就绪。查询 bonus_status，仅当状态为 READY 且版本完全等于 "
        f"{version} 时调用一次 bonus_start。版本变化先停止核对，运行中只查进度。"
        "编制交给跟进进程或服务端常驻 Agent，聊天禁止领取或提交编制节点。"
        "业务问题和总额通过 bonus_user_decision 由本人确认。完成后核对本版实名人员、待分配、尾差和 Excel 链接。"
    )


async def launch_follower(call, cid, ready, follow, poll=3):
    scope = {k: ready.get(k, "") for k in SCOPE}
    retries = 0
    while True:
        try:
            st = await call("bonus_status", case_id=cid)
        except TransportError as exc:
            if not exc.retryable or retries >= 3:
                raise
            await asyncio.sleep(poll * 2**retries)
            retries += 1
            continue
        retries = 0
        scope_check(st, cid, scope, ready["source_release"])
        if st.get("agent_dispatch"):
            event(case=cid, status="SERVER_WORKER")
            return "SERVER_WORKER"
        if st["status"] in ACTIVE | HUMAN | {"READY_TO_RESUME", "APPROVED", "OK"}:
            # The server locks inventory during a job. The chat launches with
            # the verified READY version, and the driver re-reads the live run.
            task = st.get("task") or {}
            if (
                not ready["files"]
                or not task.get("run_id")
                or task.get("cancelled")
                or task.get("canceled")
            ):
                raise Problem("缺少已核实的材料清单或运行编号，或任务已经取消。")
            return await follow()
        if st["status"] != "READY" or st.get("version") != ready["version"]:
            raise Problem("案卷已变化或停止，不启动新任务。")
        await asyncio.sleep(poll)


async def run(args):
    import bonus_agent

    release = release_label(Path(bonus_agent.__file__).resolve().parent.parent)
    batch = load_manifest(args.manifest, args.folder)
    key = "BONUS_CASE_BRIDGE_TOKEN" if args.url.endswith("/internal/cases/mcp") else "BONUS_MCP_TOKEN"
    if not os.getenv(key):
        os.environ[key] = getpass.getpass(
            f"{key} (hidden): "
        ).strip()
    async with MCPTransport(args.url, allow_lan=args.allow_lan) as client:
        ready = await prepare(client.call, args.case, batch, release)
        event(
            case=args.case,
            status="MATERIALS_VERIFIED",
            version=ready["version"],
            files=len(ready["files"]),
        )
        if not args.follow:
            return "READY"
        event(
            case=args.case, status="WAITING_FOR_CHAT", chat_request=chat_request(ready)
        )
        return await launch_follower(
            client.call,
            args.case,
            ready,
            lambda: safe_session(args, args.case),
            args.poll,
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--case")
    mode.add_argument(
        "--create-manifest",
        action="store_true",
        help="仅生成本地清单，不连接服务或模型。",
    )
    for field in SCOPE:
        p.add_argument("--" + field)
    p.add_argument(
        "--file", action="append", help="只指定文件名。每份输入各写一次 --file。"
    )
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--folder", type=Path, required=True)
    p.add_argument("--url", default="http://127.0.0.1:18080/internal/cases/mcp")
    p.add_argument("--allow-lan", action="store_true")
    p.add_argument("--follow", action="store_true")
    p.add_argument("--author-limit", type=int)
    p.add_argument(
        "--author-thinking", choices=("off", "repair", "adaptive"), default="repair"
    )
    p.add_argument("--model", default="deepseek-flash")
    p.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".bonus-agent" / "workers"
    )
    p.set_defaults(poll=3, start=False, resume=False, stay=False, watch=False)
    args = p.parse_args()
    try:
        if args.create_manifest:
            if not args.period or not args.scenario or args.follow:
                p.error("生成清单需要 --period 和 --scenario，不允许同时启动跟进。")
            save_manifest(
                args.manifest,
                args.folder,
                {k: getattr(args, k) or "" for k in SCOPE},
                args.file,
            )
            event(status="MANIFEST_SAVED", files=len(args.file))
            return 0
        if args.file or any(getattr(args, k) is not None for k in SCOPE):
            p.error("上传只读取已核实的清单，请勿同时提供其他原件或业务范围。")
        if (
            not re.fullmatch("[0-9a-f]{12}", args.case)
            or args.follow
            and (args.author_limit or 0) < 1
        ):
            p.error("请提供准确案号，持续跟进还需指定编制额度。")
        return 0 if asyncio.run(run(args)) in ("OK", "READY", "SERVER_WORKER") else 2
    except (Problem, Pause, TransportError) as exc:
        event(status="PAUSED", reason=str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
