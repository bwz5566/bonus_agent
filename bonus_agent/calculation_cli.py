"""Opt-in Agent client for a dedicated bonus-mcp endpoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import uuid
from pathlib import Path

from .agent_transport import MCPTransport, TransportError
from .calculation_dialog import WaitingForUser
from .calculation_run import NeedEvidence, TechnicalStop, fingerprint
from .calculation_session import DeepSeekSession, Meter, SessionStop
from .calculation_workflow import Workflow, digest
from .llm import load_config


def manifest(path):
    """Only the operator chooses readable files. No globbing or model-provided paths."""
    path = Path(path).resolve(strict=True)
    data = json.loads(path.read_text("utf-8-sig"))
    if not isinstance(data, dict) or set(data) - {"files", "scope", "decorative"}:
        raise ValueError("输入清单只接受 files、scope 与 decorative。")
    names = data.get("files")
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names):
        raise ValueError("请逐份列出本次授权给 Agent 的输入文件。")
    files = []
    for name in names:
        file = (path.parent / name).resolve(strict=True)
        if (
            not file.is_relative_to(path.parent)
            or not file.is_file()
            or file.suffix.lower() not in {".md", ".txt", ".docx", ".pptx", ".xlsx", ".csv"}
        ):
            raise ValueError("仅接受清单目录内的制度和业务表格。")
        files.append(file)
    if len({p.name.casefold() for p in files}) != len(files):
        raise ValueError("清单不能有同名原件或重复文件。")
    scope = data.get("scope")
    if (
        not isinstance(scope, dict)
        or not isinstance(scope.get("period"), str)
        or not scope["period"].strip()
    ):
        raise ValueError("请明确 scope.period。")
    decorative = data.get("decorative", [])
    if not isinstance(decorative, list) or not all(
        isinstance(x, str) and re.fullmatch(r"[a-f0-9]{64}", x) for x in decorative
    ):
        raise ValueError("装饰图需要给出已核对的 SHA-256。")
    return files, scope, decorative


async def run(host, approved_id=None):
    """A separate, explicit call is required to approve a reviewed version."""
    root = host.j.root
    preview = root / "basis" / "preview.xlsx"
    if getattr(host,"dependencies",None):
        host.check_basis_dependency()
        if not approved_id:
            approved_id=host.j.read("local-confirmation")["basis_id"]
    if not approved_id:
        calc = await host.calculate()
        rec = calc["receipt"]
        result = await host.review()
        if (
            result["result_id"] != rec["result_id"]
            or result.get("status") != "agent_reviewed"
            or digest(preview) != calc["preview"]
        ):
            raise NeedEvidence("预核算表、计算结果与独立复核版本不符。")
        host.verify_sources()
        return host.j.put(
            "awaiting-confirmation",
            dict(
                status="awaiting_confirmation",
                basis_id=rec["result_id"],
                total=rec["total"],
                file=str(preview),
                sha256=calc["preview"],
            ),
        )
    host.verify_sources()
    if not host.j.has("awaiting-confirmation"):
        raise NeedEvidence("请先完成预核算和独立复核。")
    fact = host.j.read("awaiting-confirmation")
    if fact.get("basis_id") != approved_id or not preview.exists() or fact.get("sha256") != digest(preview):
        raise NeedEvidence("已确认编号或预核算表发生变化，无法继续人员分配。")
    host.j.put(
        "local-confirmation", dict(basis_id=approved_id, sha256=fact["sha256"], kind="explicit_cli_request")
    )
    calc = await host.allocate(approved_id)
    rec = calc["receipt"]
    result = await host.review(allocation=True)
    file = host.distribution_root / "basis" / "personnel" / "result.xlsx"
    if (
        rec["basis_id"] != approved_id
        or result["result_id"] != rec["result_id"]
        or result["status"] != "agent_reviewed"
        or digest(file) != calc["workbook"]
    ):
        raise NeedEvidence("分配版本、复核结果或导出文件已经发生变化。")
    host.verify_sources()
    return host.model.journal.put(
        "delivery",
        dict(
            status="reviewed",
            basis_id=approved_id,
            result_id=result["result_id"],
            file=str(file),
            sha256=calc["workbook"],
        ),
    )


def conversation(client, session, root, files, scope, decorative, *, issue=None, choice=None, note="", recheck=None,
                 report_recheck=None, allocation_only=False, recheck_layout=False):
    """Walk operator-supplied revisions. Keep all versions on the original budget ledger."""
    if (bool(issue) != bool(choice) or (note and not choice) or sum(map(bool,(recheck,report_recheck,issue)))>1
            or (allocation_only and choice!="amend") or (recheck_layout and not recheck)):
        raise NeedEvidence("请同时提供本次待答复的 --issue 和 --choice。")
    folder = Path(root)
    host=None
    while True:
        if host is None:
            host = Workflow(client, session, folder, files, scope, decorative=decorative)
            host.identify()
        dialogue = host.model.dialogue
        try:
            revision = dialogue.pending()
        except WaitingForUser:
            if report_recheck:
                host.recheck_report(report_recheck)
                return host
            if recheck:
                host.recheck_sources(recheck,recheck_layout=recheck_layout)
                return host
            if not issue:
                raise
            if allocation_only:
                host.check_basis_dependency()
            dialogue.answer(issue, choice, note,allocation_only=allocation_only)
            issue, choice, note = None, None, ""
            revision = dialogue.pending()
        if not revision:
            if issue or recheck or report_recheck:
                raise NeedEvidence("当前版本没有这条待确认问题，不能重复提交。")
            return host
        card = dialogue.j.read("interaction")
        # Preserve the question in its original journal. Do not present the
        # reviewer's unverified claim as part of the operator's statement.
        context = f"「{card['stage']}」问题 {revision['issue_id'][:12]} 经办人答复：{revision['note']}"
        scope = dict(scope, answer=(str(scope.get("answer", "")) + "\n" + context).strip())
        if revision.get("allocation_only"):
            host.distribution_version(revision,scope)
            continue
        folder = Path(root) / "versions" / fingerprint([dialogue.context, revision])
        host=None


async def execute(args):
    files, scope, decorative = manifest(args.manifest)
    root = Path(args.work).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    meter = Meter(args.ledger or root / "usage.sqlite", args.limit)

    def progress(**kw):
        print(json.dumps(kw, ensure_ascii=False), file=sys.stderr, flush=True)

    provider = getattr(args, "provider", "deepseek")
    adapter = DeepSeekSession
    if provider == "openai":
        from .calculation_openai import OpenAISession
        adapter = OpenAISession
    binding = root / "provider.txt"
    if not binding.exists():
        with binding.open("x", encoding="ascii") as f:
            f.write("deepseek" if (root / "originals.json").exists() else provider)
    if binding.read_text(encoding="ascii") != provider:
        raise SessionStop("更换服务商请使用新工作目录，避免复用其他模型的审核记录。")
    session = adapter(
        meter, str(root), load_config(), on_tick=progress, stop=lambda: (root / "STOP").exists(),
        retry_format_once=getattr(args, "retry_format_once", False),
    )
    async with MCPTransport(args.url, allow_lan=args.allow_lan, timeout=args.timeout) as c:
        try:
            if args.confirm and args.issue:
                raise NeedEvidence("答复问题和确认总额须分别提交。")
            host = conversation(
                c,
                session,
                root,
                files,
                scope,
                decorative,
                issue=args.issue,
                choice=args.choice,
                note=args.note,
            )
            approved = args.confirm
            if args.issue and args.choice == "accept" and host.j.has("local-confirmation"):
                approved = host.j.read("local-confirmation")["basis_id"]
            try:
                return await run(host, approved)
            except NeedEvidence as error:
                host.model.dialogue.ask("核算核对", str(error), subject=[host.scope, str(error)])
            except (TransportError, SessionStop) as error:
                # A retry that fails again is a new incident, even when the tool
                # never received the request and the token ledger is unchanged.
                host.model.dialogue.ask(
                    "调用中止",
                    str(error),
                    subject=[uuid.uuid4().hex, host.scope, str(error)],
                    allow_amend=False,
                    details={"budget": meter.summary(), "impact": "本次调用未完成，尚未采用其结果。"},
                    suggestion="核对连接与账本后，从已保存进度重试，保留原额度保护",
                )
        except WaitingForUser as pause:
            return pause.card
        finally:
            progress(budget=meter.summary())


def main():
    parser = argparse.ArgumentParser(
        description="由本机 Agent 读取本批材料并使用通用计算 MCP。需明确授权所选服务商。"
    )
    parser.add_argument("--provider", choices=("deepseek", "openai"), default="deepseek")
    parser.add_argument("--manifest", required=True, help="输入 JSON 清单，不能放入参考答案")
    parser.add_argument("--work", required=True, help="一个批次一个受保护目录，续算沿用")
    parser.add_argument("--url", default="http://127.0.0.1:18080/mcp")
    parser.add_argument("--allow-lan", action="store_true")
    parser.add_argument("--timeout", type=float, default=600, help="单次 MCP 操作超时秒数")
    parser.add_argument("--ledger", help="多个批次共用的用量账本路径")
    parser.add_argument("--limit", type=int, required=True, help="模型累计 token 上限")
    parser.add_argument("--retry-format-once", action="store_true",
                        help="仅在获得授权时使用。通知后自动重试一次截断或 JSON 语法错误，不代答业务问题。")
    parser.add_argument("--confirm", help="明确确认预核算版本并要求计算人员，填写完整 basis_id")
    parser.add_argument("--issue", help="本次待答复的完整 issue_id")
    parser.add_argument("--choice", choices=("accept", "amend", "pause"), help="采纳建议、补充或暂停")
    parser.add_argument("--note", default="", help="仅补充或更正时使用，按本批新版本重算")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(execute(args)), ensure_ascii=False))
    except (ValueError, TechnicalStop, SessionStop, TransportError, FileNotFoundError) as e:
        print(json.dumps(dict(status="paused", reason=str(e)), ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
