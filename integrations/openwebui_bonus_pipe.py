"""
title: 奖金核算与独立复核
requirements: openpyxl~=3.1.5,python-docx~=1.1,python-pptx~=1.0
version: 1.1.8
description: 读取本次核算包，站内双模型编制和独立审核，交付本人可下载的 Excel。不发放。
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import json
import re
from pathlib import Path
import tempfile

from bonus_agent.agent_transport import TransportError
from bonus_agent.calculation_cli import conversation, manifest, run
from bonus_agent.calculation_dialog import Dialogue, WaitingForUser
from bonus_agent.calculation_feedback import describe
from bonus_agent.calculation_run import NeedEvidence, TechnicalStop, fingerprint
from bonus_agent.calculation_session import SessionStop
from bonus_agent.calculation_workflow import Journal, export, journal_path
from bonus_agent.webui_host import Models, ToolsClient, WebMeter as Meter, attachment, deliver, unpack
from bonus_agent.webui_intake import check_submission, receive, resolve_scope

WRITER = "gpt-6.2-sol"
REVIEWER = "gpt-6.3-astra"
CONNECTOR = "bonus_calculator"
WEBUI_ORIGIN = ""
LIMIT = 3000000
GRANT = None
CASE_BUDGET = None
HELP = ("请附上本批原件并写明想算什么，例如「算一下上季度工单奖金」。可直接上传多份原件或一个 ZIP。\n\n"
        "发送「检查连接」不会请求模型。"
        "每个对话只处理一批材料。回复「进度」查看状态，输入「继续」从已验证步骤恢复。"
        "遇到问题请按本条编号答复。筛选范围待查时可用「复查范围 问题编号」。原件已有答复时可用「复查原件 问题编号」，不会代替业务答复。"
        "只有明确确认本版总额才会进行人员试算。")


def latest(body):
    turns = body.get("messages") or []
    if not turns or turns[-1].get("role") != "user":
        return ""
    text = turns[-1].get("content")
    if isinstance(text, list):
        if any(not isinstance(x, dict) or x.get("type") != "text" or not isinstance(x.get("text"), str)
               for x in text):
            return ""
        text = "\n".join(x["text"] for x in text)
    return text.strip() if isinstance(text, str) else ""


def current_turn(body, meta, files, uid, chat):
    """Read the exact submit event, never commands in extracted text or older turns."""
    if not isinstance(meta, dict):
        meta = {}
    if meta.get("chat_id", chat) != chat or meta.get("user_id", uid) != uid:
        raise NeedEvidence("消息和当前用户或对话不一致，未执行。")
    turn = meta.get("user_message")
    if turn is None:
        if meta.get("user_message_id"):
            raise NeedEvidence("本次原始消息缺失，不能从附件内容推断操作。")
        # Never attribute inherited attachments to a natural-language turn.
        text = latest(body)
        if files and text not in {"开始核算", "检查附件"}:
            raise NeedEvidence("站点未提供当前消息的原始附件清单，不能混入旧文件。请在新对话提交。")
        return text, files or []
    if (not isinstance(turn, dict) or turn.get("role") != "user" or not turn.get("id")
            or turn["id"] != meta.get("user_message_id", turn["id"])
            or turn.get("user_id", uid) != uid):
        raise NeedEvidence("无法核对本条用户消息的编号，未执行。")
    text = latest({"messages": [turn]})
    selected = turn.get("files") or []
    if not isinstance(selected, list) or not all(isinstance(f, dict) for f in selected):
        raise NeedEvidence("本条消息附件格式无效。")
    # __files__ can include attachments inherited from earlier turns.
    if selected:
        check_submission(text)
    return text, selected


def missing_file(exc):
    """Report the failed operation, without sending the host's paths to chat."""
    frames = []
    tb = exc.__traceback__
    while tb:
        fn = tb.tb_frame.f_code
        if fn.co_filename == missing_file.__code__.co_filename or fn.co_name in {
            "put", "read", "_read", "_reply", "answer", "pending", "capture", "export"
        }:
            frames.append((fn.co_name, tb.tb_lineno - fn.co_firstlineno))
        tb = tb.tb_next
    kinds = {
        "interaction": "原问题", "test": "连接自检记录", "reply": "对本题的答复",
        "state": "对话进度", "package": "原件登记记录", "input": "本轮材料清单",
        "probe": "自检工作簿", "preview": "预核算表", "result": "人员表",
        "local-confirmation": "本版总额确认", "verified": "复核凭据",
    }
    filename = Path(exc.filename2 or exc.filename or "").name
    key = filename.split(".")[0]
    if key.startswith("reply-") or any(n == "answer" for n, _ in frames):
        key = "reply"
    what = kinds.get(key, "本步所需文件")
    op = "保存" if exc.filename2 or any(n == "put" for n, _ in frames) else "读取"
    where = " → ".join(f"{n}+{line}" for n, line in frames[-5:]) or "外部组件"
    return (f"在{op}“{what}”时找不到文件，已停止，未跳过审核。"
            f"请保留此对话，核对进度后再继续。定位记录 `{where}`。")


@contextmanager
def campaign_lock(root):
    # An interrupted request with no receipt must be resolved before another run.
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(root / "running.sqlite", timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise NeedEvidence("已有核算正在运行，未重复提交。") from None
        yield


@contextmanager
def track_progress(state):
    """Only the current lock holder may replace its own unfinished status."""
    active = False
    def publish(message):
        nonlocal active
        state.put("state", dict(message=message, running=True))
        active = True
    try:
        yield publish
    except (Exception, asyncio.CancelledError) as exc:
        if active:
            reason = "上次请求中断，请先检查用量记录。"
            if isinstance(exc, (TransportError, SessionStop, NeedEvidence, TechnicalStop)):
                reason = str(exc)
            elif isinstance(exc, FileNotFoundError):
                reason = missing_file(exc)
            elif isinstance(exc, SyntaxError):
                from bonus_agent.calculation_tariffs import syntax_location
                reason = syntax_location(exc)
            elif isinstance(exc, Exception):
                reason = type(exc).__name__ + "。请核对连接、附件和当前步骤。"
            state.put("state", dict(message="已暂停，未自动重试。" + reason, running=False))
        raise


def usage(meter, case):
    own, all_runs = meter.summary(case), meter.summary()
    limit = meter.ceiling(case)
    return (f"本案 {own['calls']} 次模型请求，{own['used']:,} tokens。"
            f"当前账本累计 {all_runs['used']:,}，预留 {all_runs['reserved']:,}，上限 {limit:,}。"
            f"可用 {max(0,limit-all_runs['used']-all_runs['reserved']):,}。")


def budget(owner, chat=None):
    if CASE_BUDGET and chat and CASE_BUDGET["chat"] == fingerprint(chat):
        # Separate, durable ledger for one explicitly budgeted trial. No reset on upgrade.
        meter = Meter(owner / ("case-"+CASE_BUDGET["chat"]+".sqlite"), CASE_BUDGET["tokens"])
        meter.use_registered(GRANT)
        return meter
    meter = Meter(owner / "budget.sqlite", LIMIT)
    if not CASE_BUDGET:
        meter.use_registered(GRANT)
    return meter


def question(card):
    options = {"accept": "采纳", "amend": "补充", "pause": "暂停"}
    lines = ["**等待本人答复，尚未放行**", card["message"]]
    if card["stage"] in ("人员与角色分配","人员分配","人员分配独立复核") and "amend" in card["choices"]:
        lines.append(f"已确认项目总额且仅调整人员时，回复 `仅改分配 {card['issue_id']} 具体分配依据`。"
                     "涉及项目、期间、总额、规则适用范围变化时请用补充重算。")
    for key in card["choices"]:
        extra = " 请在此写明适用口径" if key == "amend" else ""
        lines.append(f"回复 `{options[key]} {card['issue_id']}{extra}`")
    return "\n\n".join(lines)


def action(text):
    revision = re.fullmatch(r"修订总额\s+([a-f0-9]{64})\s+(.+)",text,re.S)
    if revision and revision[2].strip():
        return dict(basis_revision=(revision[1],revision[2].strip())),None
    layout=re.fullmatch(r"复查结构 ([a-f0-9]{64})",text)
    if layout:
        return dict(recheck=layout[1],recheck_layout=True),None
    report=re.fullmatch(r"复查报表 ([a-f0-9]{64})",text)
    if report:
        return dict(report_recheck=report[1]),None
    personnel=re.fullmatch(r"仅改分配 ([a-f0-9]{64}) (.+)",text,re.S)
    if personnel and personnel[2].strip():
        return dict(issue=personnel[1],choice="amend",note=personnel[2].strip(),allocation_only=True),None
    recheck = re.fullmatch(r"复查(?:原件|范围) ([a-f0-9]{64})", text)
    if recheck:
        return dict(recheck=recheck[1]), None
    answer = re.fullmatch(r"(采纳|暂停|补充) ([a-f0-9]{64})(?: (.+))?", text, re.S)
    if answer:
        tag, ident, note = answer.groups()
        if (tag == "补充") != bool((note or "").strip()):
            raise NeedEvidence("补充时请写明依据，采纳或暂停只需附上问题编号。")
        return dict(issue=ident, choice={"采纳":"accept","补充":"amend","暂停":"pause"}[tag],
                    note=note or ""), None
    approval = re.fullmatch(r"确认总额 ([a-f0-9]{64})", text)
    if approval:
        return {}, approval[1]
    if text not in {"开始核算", "继续", "虚构试算"}:
        raise NeedEvidence(HELP)
    return {}, None


async def check(client, send, root, text):
    # No model request or private material in this check. Include a known counterexample.
    import docx
    import pptx
    import openpyxl
    probe = Journal(root / "probe")
    if text.startswith("验证答复 "):
        if not probe.has("test"):
            raise NeedEvidence("该对话尚未进行连接检查。")
        dialog = Dialogue(probe, probe.read("test"))
        ident = text.split(" ", 1)[1]
        recorded = dialog.answer(ident, "accept")
        if dialog.pending() or probe.read("reply-" + ident) != recorded:
            raise NeedEvidence("未能从本对话读回应答，已停止。")
        return "已验证本条虚构答复，未确认总额。重复或其他对话的问题编号无效。"
    spec = await client.call("bonus_capabilities")
    if spec.get("protocol") != "bonus-calculator/1" or spec.get("model_calls") is not False:
        raise NeedEvidence("奖金计算器协议不一致。")
    plan = spec["example"]
    total = await client.call("bonus_calculate", plan=plan)
    rid = total["result_id"]
    if total["total"] != "28.00":
        raise NeedEvidence("虚构示例金额未通过核对。")
    witness=await client.call("bonus_check_claims",result_id=rid,claims=[],view="population")
    from bonus_core.calculator.membership import Selection
    if witness!=dict(Selection(plan,None).proof,result_id=rid):
        raise TechnicalStop("MCP 未通过范围复演，检查服务提交和工具版本。")
    claim = spec["claim_check"]["example"]
    wrong = dict(claim, id="negative", expected={"num": "27.99"})
    test = await client.call("bonus_check_claims", result_id=rid, claims=[wrong, claim], view="objects")
    reports = {x["id"]: x for x in test["reports"]}
    if (reports["negative"]["mismatched"] != 1 or reports[claim["id"]]["status"] != "matched"
            or reports[claim["id"]]["tested"] != 1):
        raise NeedEvidence("反例未被拦截或正确示例未通过。")
    path = probe.root / "probe.xlsx"
    sha = await export(client, rid, path)
    link = await send(path.read_bytes(), sha, "MCP-test.xlsx")
    dialog = Dialogue(probe, probe.put("test", {"version": rid, "sha256": sha, "chat": root.name}))
    try:
        dialog.ask("虚构交互", "例表中 8 分按每分 3.50 元计算。对照值 27.99 元少了 0.01 元。",
                   subject=[rid, sha, root.name], suggestion="依照原费率重新核实 28.00 元")
    except WaitingForUser as exc:
        return ("**连接检查通过，尚未执行模型审核**\n\n"
                "MCP 实际拦截 27.99 元并核实 28.00 元。未审批或发放。\n\n" + link +
                f"\n\n仅测试答复与本题绑定，回复 `验证答复 {exc.card['issue_id']}`")
    return "连接和虚构答复已核实。\n\n" + link


def sample(folder):
    folder.mkdir(mode=0o700)
    files = {"rules.md": "2030年第四季度积分奖励。只计算团队奖金合计，不分配个人。"
             "明细全部为本季度有效积分，逐组汇总积分再乘3.50元。组奖金四舍五入到分，再合计。"
             "输出组名、积分、奖金与总额。无暂扣和其他条件。",
             "points.csv": "team,points\nA,8\nA,4\nB,5\n"}
    for name, content in files.items():
        (folder / name).write_text(content, encoding="utf8")
    (folder / "input.json").write_text(json.dumps(dict(
        files=list(files), scope=dict(period="2030Q4", scenario="other_bonus",
                                     organization="虚构组", award="团队积分奖",
                                     answer="只核算团队包，不做人员分配。"))), encoding="utf8")
    return fingerprint(files)


def amend_reviewed_basis(host, rid, note):
    """Bind a user's correction to the exact unapproved, reviewed Excel version."""
    host.verify_sources()
    if (not note.strip() or host.dependencies or not host.j.has("awaiting-confirmation")
            or any(host.j.has(k) for k in ("local-confirmation","delivery"))):
        raise NeedEvidence("仅可修订已独立复核、尚未确认的当前总额版本。")
    prior = host.j.read("awaiting-confirmation")
    if prior.get("status") != "awaiting_confirmation" or prior.get("basis_id") != rid:
        raise NeedEvidence("修订编号不是当前待确认版本，未更改任何结果。")
    host.recall()
    read_report(host, prior)
    dialog=host.model.dialogue
    try:
        dialog.ask("总额口径修订", "经办人要求修订本版，保留原报表，不沿用原版审核。",
                   subject=[rid,prior["sha256"],note],announce=False)
    except WaitingForUser as pending:
        card=pending.card
        if (card["stage"] != "总额口径修订" or card["subject"]!=fingerprint([rid,prior["sha256"],note])
                or dialog._reply(card)):
            raise
        dialog.answer(card["issue_id"],"amend",note)
        return
    raise NeedEvidence("修订未登记，未使用旧版结果。")


def read_report(host, outcome):
    allocated = outcome["status"] == "reviewed"
    if outcome["status"] not in ("reviewed", "awaiting_confirmation"):
        raise NeedEvidence("没有可交付的已复核底稿。")
    j = Journal(host.j.root / "basis")
    rid = outcome.get("result_id") or outcome["basis_id"]
    folder = Journal(getattr(host,"distribution_root",host.j.root) / "basis" / "personnel") if allocated else j
    proof = folder.read("verified")
    data = (folder.root / ("result.xlsx" if allocated else "preview.xlsx")).read_bytes()
    if (proof.get("status") != "agent_reviewed" or proof.get("result_id") != rid
            or proof.get("stage") != ("allocation" if allocated else "basis")
            or not isinstance(proof.get("evidence"), list) or len(proof["evidence"]) < 3
            or proof.get("workbook_sha256") != outcome["sha256"]
            or hashlib.sha256(data).hexdigest() != outcome["sha256"]):
        raise NeedEvidence("本次审核与附件版本不一致。")
    base = j.read("basis")
    if outcome["basis_id"] != base["result_id"]:
        raise NeedEvidence("人员归属的总额版本发生变化。")
    lines = [f"**{base['period']} · {'人员分配' if allocated else '总额'}独立复核通过**",
             f"可分配或应计合计 **{base['total']} 元**，共 {base['checks']['projects']} 个核算对象。",
             f"复核模型 {REVIEWER}。以下为本次复核依据。"]
    lines.extend(str(v) for v in proof["evidence"])
    if allocated:
        rec = folder.read("distribution")
        if rec["basis_id"] != base["result_id"] or rec["result_id"] != rid:
            raise NeedEvidence("分配明细与已审核版本不一致。")
        a = rec["distribution"]
        lines.append(f"已归属 {a['allocated']} 元，待分配 {a['pending']} 元，舍入尾差 {a['residual']} 元。")
        people = folder.read("people")
        lines.append("\n".join(f"- {row['name']}　{row['amount']} 元" for row in people[:100]))
        if len(people) > 100:
            lines.append("仅列前 100 项，全部明细见工作簿。")
        if folder.has("display"):
            trace=folder.read("display")
            if trace["display_only"]:
                lines.append("报表另列零金额去向，不增加实际分配记录。"+ "、".join(trace["display_only"]))
                lines.append("MCP 源表 SHA-256 `"+trace["source_sha256"]+"`")
    lines.extend([f"版本 `{rid}`", f"附件 SHA-256 `{outcome['sha256']}`", "仅供核算，未审批或发放。"])
    if not allocated:
        lines.append(f"计算口径需要更正时，回复 `修订总额 {rid} 具体更正内容`。保留旧版，重新计算并独立复核。")
        lines.append(f"只算团队奖可在此结束。如需个人试算，请核对附件后回复 `确认总额 {rid}`。")
    return lines, data, ("allocation" if allocated else "basis") + "-" + rid[:12] + ".xlsx"


async def handle(text, root, owner, client, files, get_file, send, complete, progress, *, chat=None):
    case = root.name
    if text=="诊断公式":
        from bonus_agent.calculation_tariffs import diagnose_formulas
        if files or not (root/"run"/"originals.json").is_file():
            raise NeedEvidence("仅能在原核算对话中单独输入诊断公式。")
        if Journal(root).read("state").get("running"):
            raise NeedEvidence("当前有任务运行中，请等本次请求返回。")
        lines=await diagnose_formulas(Journal(root/"run"))
        last_node = None
        if (root/"timeline.jsonl").is_file():
            with (root/"timeline.jsonl").open(encoding="utf8") as stream:
                for line in stream:
                    entry=json.loads(line)
                    if entry.get("node") and re.fullmatch("[a-z0-9_]+",str(entry["node"])):
                        last_node=entry["node"]
            if last_node:
                lines+="\n最后记录的模型节点为 "+last_node+"。"
        return lines
    meter = budget(owner,chat)
    state = Journal(root)
    if text == "进度":
        saved = state.read("state") if state.has("state") else {"message": "尚未开始。"}
        if saved.get("running"):
            try:
                with campaign_lock(owner):
                    saved = state.read("state")
                    if saved.get("running"):
                        saved = {"message":"上次核算已中断，请先检查用量和最后一步。未自动重试。"}
            except NeedEvidence:
                pass  # Another request still holds the lock.
        return saved["message"] + "\n\n" + usage(meter, case)
    with campaign_lock(owner), track_progress(state) as publish:
        if text.startswith("登记额度"):
            if (not GRANT or text != f"登记额度 {GRANT['ceiling']}" or files or not chat
                    or GRANT["chat"] != fingerprint(chat) or not state.has("package")):
                raise SessionStop("额度指令、对话或部署授权不匹配，未变更用量。")
            meter.campaign(GRANT,case,state.read("package")["sha256"],activate=True)
            return ("本批额度已登记，保留原用量和预留。未调用模型，未确认金额。"
                    "请核对余额后单独发送「继续」。\n\n"+usage(meter,case))
        if text == "检查附件":
            with tempfile.TemporaryDirectory(dir=owner) as tmp:
                received = await receive(files,get_file,Path(tmp)/"probe",text,unpack)
            return "已核实本条消息的附件及清单，未启动核算。SHA-256 " + received["sha256"] + "\n\n" + usage(meter, case)
        hold = re.fullmatch(r"保留预留 ([1-9][0-9]{0,8}) ([1-9][0-9]{0,8}) ([a-z0-9.-]+)", text)
        if hold and hold[3] in {WRITER, REVIEWER}:
            meter.withhold(case, int(hold[1]), int(hold[2]), hold[3])
            return ("已保留整笔预留，实际用量仍未知。未改写用量或重发请求。\n\n" + usage(meter, case))
        if text == "检查连接" or re.fullmatch("验证答复 [0-9a-f]{64}", text):
            return await check(client, send, root, text)
        starting = bool(files) and not state.has("package")
        if starting:
            check_submission(text)
            args, approved = {}, None
        else:
            args, approved = action(text)
        if meter.blocked():
            raise SessionStop("有尚未核实用量的请求，请先查验账本。")
        if isinstance(client,ToolsClient):
            spec=await client.call("bonus_capabilities")
            if (spec.get("membership") or {}).get("protocol")!="population/1":
                raise TechnicalStop("奖金 MCP 尚不支持范围查证，请更新服务并刷新工具。未发送任何模型请求。")
        folder = root / "input"
        if not state.has("package"):
            if not starting and text != "虚构试算":
                raise NeedEvidence("还没收到原件。请在一条消息里附上材料和核算需求。")
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                tmpdir = Path(tmp) / "input"
                if text == "虚构试算":
                    received = dict(sha256=sample(tmpdir), command=text)
                else:
                    received = await receive(files,get_file,tmpdir,text,unpack)
                tmpdir.rename(folder)
            state.put("package",received)
        else:
            if text in ("开始核算", "虚构试算"):
                raise NeedEvidence("已有批次。要从头核算请新开对话，恢复原案请发送“继续”。")
            if files:
                registered = state.read("package")
                with tempfile.TemporaryDirectory(dir=root) as tmp:
                    repeated = await receive(files,get_file,Path(tmp)/"probe",text,unpack)
                if registered["sha256"] != repeated["sha256"]:
                    raise NeedEvidence("续算附件与原批次不同，已停止。换材料请新开对话。")
        registered = state.read("package")
        if GRANT and (not CASE_BUDGET or GRANT["chat"]==fingerprint(chat)):
            package=state.read("package")["sha256"]
            if GRANT["chat"]==fingerprint(chat) or starting or meter.ceiling(case)>LIMIT:
                meter.campaign(GRANT,case,package)
        queued = []

        def tick(**event):
            if event.get("event") in {"issue_detected", "output_correction", "format_correction", "review_context"}:
                queued.append(str(event.get("problem") or event.get("field") or "正在核对修订内容")[:240])
            logged = {k: event[k] for k in ("event", "model", "node", "used", "stage", "attempt", "seq") if k in event}
            with (root / "timeline.jsonl").open("a", encoding="utf8") as fp:
                fp.write(json.dumps(logged, ensure_ascii=False) + "\n")

        async def notify(node, model):
            line = f"{model} · {describe(node)} · {usage(meter, case)}"
            if queued:
                line = "；".join(queued) + "\n" + line
                queued.clear()
            publish(line)
            await progress(line)

        session = Models(meter, case, complete, notify, tick, WRITER, REVIEWER)
        if registered.get("kind") == "originals":
            if approved and not state.has("intake"):
                raise NeedEvidence("还没有可确认的总额。")
            publish(f"已收到 {len(registered['files'])} 份原件，正在核实本次请求和材料。")
            resolved = await resolve_scope(session,state,folder,registered,args,send=send)
            if isinstance(resolved,str):
                state.put("state",dict(message=resolved))
                return resolved + "\n\n" + usage(meter,case)
            paths,scope,decorative = resolved
        else:
            paths,scope,decorative = manifest(folder / "input.json")
            if registered.get("kind")=="manifest" and registered["command"]!="开始核算":
                scope=dict(scope,request=registered["command"])
        host = None
        try:
            publish("正在核对原件和已完成步骤。")
            revision = args.pop("basis_revision",None)
            host = conversation(client, session, root / "run", paths, scope, decorative, **args)
            if revision:
                amend_reviewed_basis(host,*revision)
                host = conversation(client,session,root / "run",paths,scope,decorative)
            if host.j.has("local-confirmation") and not approved:
                approved = host.j.read("local-confirmation")["basis_id"]
            if not approved and host.j.has("awaiting-confirmation"):
                host.verify_sources()
                output = host.j.read("awaiting-confirmation")
            else:
                output = await run(host, approved)
            lines, data, name = read_report(host, output)
            findings = getattr(host.model,"findings",[])
            if findings:
                lines.append("原件查证记录")
                for item in findings:
                    label = "分配前须核实" if item["action"]=="defer" else "已核查"
                    if item["action"]=="defer" and output.get("result_id"):
                        label = "已于分配前复查"
                    lines.append(f"· {label}　{item['review'][:200]}")
                for item in getattr(host.model,"settled",{}).values():
                    lines.append("· 人员核查　"+item["review"][:200])
            publish("审核通过，正在保存附件。")
            link = await send(data, output["sha256"], name)
            lines.insert(2, link)
            lines.append("原件包 SHA-256 `" + state.read("package")["sha256"] + "`")
            lines.append("本案答复 SHA-256 `" + fingerprint(host.effective_scope.get("answer","")) + "`")
            message = "\n\n".join(lines)
            evidence = host.j.root / "basis"
            if output.get("result_id"):
                evidence = host.distribution_root / "basis" / "personnel"
            journal = Journal(evidence)
            if journal.has("source-observations"):
                proof = journal.read("source-observations")
                if proof["result_id"] == (output.get("result_id") or output["basis_id"]):
                    message += "\n\n已按原件查证并重新独立复核。"
                    for obs in proof["observations"]:
                        message += (f"\n\n《{obs['file']}》{obs['sheet']}第{obs['column']}列"
                                    f"核对了{obs['scanned']}行，有{obs['distinct_count']}种非空取值。")
                        for role, stats in obs.get("role_checks", {}).items():
                            message += f"「{role}」按原行核对{stats['checked']}条姓名，未发现差异。"
        except WaitingForUser as exc:
            message = question(exc.card)
            if host and getattr(host.model,"probe_retry",None)==exc.card:
                message += "\n\n原件复查记录　" + (host.model.probe_status or "仍未核实原读取错误，未使用新的业务口径。")
            if (host and getattr(host.model,"form_retry",None)==exc.card
                    and host.model.form_status and host.model.form_status not in message):
                message += "\n\n原件复查记录　" + host.model.form_status
        # Include actual read-only investigations in the receipt, never infer
        # Python use from a proposal or display raw customer/employee rows.
        scripts = {}
        active = getattr(getattr(getattr(host,"model",None),"journal",None),"root",root/"run")
        for path in sorted(active.glob("form-evidence-*-verified.json")):
            proof=json.loads(path.read_bytes())
            message += (f"\n\n已回查《{proof['source']}》的原题。"
                        f"原答复为「{proof['exchange'][proof['resolution']['ref']]}」。未新增用户答复。")
        for path in active.glob("probe-*-observations.json"):
            for entry in json.loads(path.read_bytes()):
                if entry.get("reads") and entry.get("code"):
                    who = entry["requested_by"]
                    scripts[who]=scripts.get(who,0)+1
        for path in active.glob("source-facts-*-observed.json"):
            proof=json.loads(path.read_bytes()).get("python",{})
            if proof.get("code") and proof.get("reads"):
                who=proof["requested_by"]
                scripts[who]=scripts.get(who,0)+1
        if scripts:
            message += "\n\n本版原表或报表 Python 查证记录已保存，" + "、".join(
                f"{who} {n} 次" for who,n in sorted(scripts.items())) + "。"
        state.put("state", {"message": message})
        return message + "\n\n" + usage(meter, case)


class Pipe:
    """Run only as an explicitly selected model, never as a global filter or background agent."""

    def __init__(self):
        self.name = "奖金核算与独立复核"
        self.file_handler = True

    async def pipe(self, body: dict, __user__: dict, __request__, __chat_id__=None,
                   __tools__=None, __files__=None, __task__=None, __event_emitter__=None, __metadata__=None):
        if __task__:
            return "奖金核算"
        from open_webui.env import DATA_DIR
        from open_webui.models.users import Users
        from open_webui.utils.chat import generate_chat_completion
        from starlette.requests import Request

        if (not __chat_id__ or not __user__ or __user__.get("role") != "admin"
                or not __user__.get("id") or str(__chat_id__).startswith("local:")):
            return "请使用已授权管理员的非临时对话。"
        user = await Users.get_user_by_id(__user__["id"])
        if not user or user.role != "admin" or user.id != __user__["id"]:
            return "无法核对当前用户。"
        owner = Path(DATA_DIR) / "bonus-reviewed" / fingerprint(user.id)
        owner.mkdir(parents=True, exist_ok=True, mode=0o700)
        root = journal_path(owner / fingerprint([user.id, __chat_id__]))
        async def complete(form):
            # Keep the authenticated identity and normal access checks. Don't inherit
            # parent tool handles or model settings when opening an independent call.
            scope = dict(__request__.scope)
            state = dict(scope.get("state") or {})
            state.pop("metadata", None)
            scope["state"] = state
            return await generate_chat_completion(Request(scope), form, user)

        async def send(data, sha, name):
            return await deliver(__request__, user, data, sha, name, webui_url=WEBUI_ORIGIN)

        async def progress(line, done=False):
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": line, "done": done}})

        try:
            metadata = __metadata__ or getattr(__request__.state, "metadata", None)
            text, files = current_turn(body, metadata, __files__, user.id, __chat_id__)
            result = await handle(text, root, owner, ToolsClient(__tools__, CONNECTOR),
                                  files, lambda item: attachment(item, user), send, complete, progress,chat=__chat_id__)
        except (TransportError, SessionStop, NeedEvidence, TechnicalStop) as exc:
            result = "**已暂停**\n\n" + str(exc) + "\n\n" + usage(budget(owner,__chat_id__), root.name)
        except FileNotFoundError as exc:
            result = "**已暂停，未自动重试**\n\n" + missing_file(exc) + "\n\n" + usage(
                budget(owner,__chat_id__), root.name)
        except SyntaxError as exc:
            from bonus_agent.calculation_tariffs import syntax_location
            result = "**已暂停，未自动重试**\n\n" + syntax_location(exc) + "\n\n" + usage(budget(owner,__chat_id__), root.name)
        except Exception as exc:
            result = ("**已暂停，未自动重试**\n\n" + type(exc).__name__ + "。请核对连接、附件和当前步骤。"
                      + "\n\n" + usage(budget(owner,__chat_id__), root.name))
            if isinstance(exc, ImportError) and re.fullmatch(r"[a-zA-Z_0-9.]+", exc.name or ""):
                result += " 缺少依赖 " + exc.name
        await progress("已返回本次核算状态。", True)
        return result
