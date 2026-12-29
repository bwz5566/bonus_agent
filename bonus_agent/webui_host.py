"""Adapter for the authenticated Open WebUI request. No provider keys or custom URLs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import re
from contextlib import closing
from pathlib import Path
from io import BytesIO
from zipfile import ZipFile

from .agent_transport import TransportError
from .calculation_cli import manifest
from .calculation_run import NeedEvidence
from .calculation_session import Meter, ModelSession, ReservationTooLarge, SessionStop, strict_object
from .web_links import public_origin
from .webui_receipts import chat_format, envelope, error_tag, token_receipt, verify_result


class WebMeter(Meter):
    """An operator can ring-fence an unresolved reservation, never spend or erase it."""

    def _limit(self, db, run):
        base = super()._limit(db, run)
        ident = getattr(self, "_campaign", None)
        if ident is None:
            return base
        row = db.execute(
            "SELECT ceiling FROM budget_grants JOIN budget_cases USING(grant_id) "
            "WHERE grant_id=? AND run=?", (ident, run)
        ).fetchone()
        return row[0] if row else base

    def ceiling(self, run):
        with closing(self._open()) as db:
            return self._limit(db, run)

    def campaign(self, grant, run, package, *, activate=False):
        """Bind a deployment-approved absolute cap to one old run and a finite number of new ones.

        The original cap and calls remain intact. Chat cannot supply a different cap, package,
        or grant. Reading state never consumes a new slot. All calls count against one ledger.
        """
        if not grant:
            if activate:
                raise SessionStop("当前部署未配置新增授权。")
            return
        data = json.dumps(grant, ensure_ascii=False, sort_keys=True, separators=(",",":"))
        ident = hashlib.sha256(data.encode()).hexdigest()
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS budget_grants (grant_id TEXT PRIMARY KEY, "
                       "ceiling INTEGER NOT NULL, scope TEXT NOT NULL, registered REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS budget_cases (grant_id TEXT NOT NULL, run TEXT NOT NULL, "
                       "package TEXT NOT NULL, initial INTEGER NOT NULL, PRIMARY KEY(grant_id,run))")
            active = db.execute("SELECT ceiling,scope FROM budget_grants WHERE grant_id=?", (ident,)).fetchone()
            if activate:
                if active:
                    raise SessionStop("本次额度已经登记，不能重复追加。")
                base = db.execute("SELECT MAX(ceiling) FROM budget_grants").fetchone()[0] or super()._limit(db,run)
                if package != grant["package"] or base != grant["previous"] or grant["ceiling"] <= base:
                    raise SessionStop("本次授权与原案、原上限或已有授权不符。")
                used, held, blocked = db.execute(
                    "SELECT COALESCE(SUM(consumed),0), COALESCE(SUM(CASE WHEN consumed IS NULL THEN "
                    "reserved ELSE 0 END),0), COUNT(CASE WHEN consumed IS NULL AND status!='withheld' THEN 1 END) FROM calls"
                ).fetchone()
                count = db.execute("SELECT COUNT(*) FROM calls WHERE run=?", (run,)).fetchone()[0]
                if blocked or not count or (used,held,count) != (grant["used"],grant["reserved"],grant["calls"]):
                    raise SessionStop("用量、原案请求数或预留不符，请重新核对，额度未改变。")
                db.execute("INSERT INTO budget_grants VALUES(?,?,?,?)",(ident,grant["ceiling"],data,time.time()))
                db.execute("INSERT INTO budget_cases VALUES(?,?,?,1)", (ident,run,package))
            elif not active:
                return
            elif active != (grant["ceiling"],data):
                raise SessionStop("额度登记与当前授权不一致。")
            else:
                assigned = db.execute("SELECT package FROM budget_cases WHERE grant_id=? AND run=?",
                                      (ident,run)).fetchone()
                if assigned:
                    if assigned[0] != package:
                        raise SessionStop("本案材料与额度登记不一致。")
                else:
                    slots = grant["next"].get(package,0)
                    n = db.execute("SELECT COUNT(*) FROM budget_cases WHERE grant_id=? AND package=? AND initial=0",
                                   (ident,package)).fetchone()[0]
                    if n >= slots or db.execute("SELECT 1 FROM calls WHERE run=?", (run,)).fetchone():
                        raise SessionStop("原件不在本次授权范围、不是空案卷或测试次数已用完。未发送请求。")
                    db.execute("INSERT INTO budget_cases VALUES(?,?,?,0)",(ident,run,package))
        self._campaign = ident

    def use_registered(self, grant):
        if grant:
            data = json.dumps(grant, ensure_ascii=False, sort_keys=True, separators=(",",":"))
            with closing(self._open()) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_grants'").fetchone():
                    self._campaign = hashlib.sha256(data.encode()).hexdigest()

    def blocked(self):
        with closing(self._open()) as db:
            return db.execute(
                "SELECT COUNT(*) FROM calls WHERE consumed IS NULL AND status!='withheld'"
            ).fetchone()[0] > 0

    def withhold(self, run, seq, amount, model):
        # This operation cannot confirm a result, invent a bill or trigger a model call.
        # Meter.reserve still counts the full reservation toward the campaign ceiling.
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM calls WHERE status IN ('pending','unknown')").fetchone() != (1,):
                raise SessionStop("未找到唯一的未核实请求，账本未修改。")
            row = db.execute(
                "UPDATE calls SET status='withheld' WHERE id=? AND run=? AND status='unknown' "
                "AND consumed IS NULL AND reserved=? AND model=?",
                (seq,run,amount,model),
            )
            if row.rowcount != 1:
                raise SessionStop("请求编号、模型、对话或预留量不符，账本未修改。")
            db.execute("CREATE TABLE IF NOT EXISTS held_calls (id INTEGER PRIMARY KEY, held_at REAL NOT NULL)")
            db.execute("INSERT INTO held_calls VALUES (?,?)", (seq, time.time()))


def compact_review(packet):
    """Share repeated headers in an audit view. Never shorten or coerce a cell."""
    if not isinstance(packet,dict):
        return packet
    if isinstance(packet.get("original_task"),dict):
        return dict(packet,original_task=compact_review(packet["original_task"]))
    view=dict(packet)
    rows=packet.get("examples")
    if (isinstance(rows,list) and len(rows)>1 and isinstance(rows[0],dict)
            and isinstance(rows[0].get("metrics"),dict) and rows[0]["metrics"]
            and all(isinstance(r,dict) and list(r)==list(rows[0]) and isinstance(r["metrics"],dict)
                    and list(r["metrics"])==list(rows[0]["metrics"]) for r in rows)):
        view["examples"]={
            name: ({k:[r[name][k] for r in rows] for k in rows[0][name]} if name=="metrics"
                   else [r[name] for r in rows]) for name in rows[0]
        }
    profiles=packet.get("value_samples")
    fields=["complete","distinct_count","nonempty","sample"]
    if (isinstance(profiles,dict) and profiles and all(isinstance(table,dict)
            and all(isinstance(v,dict) and list(v)==fields for v in table.values())
            for table in profiles.values())):
        tables={sheet:{label:list(v.values()) for label,v in table.items()}
                for sheet,table in profiles.items()}
        view["value_samples"]=dict(fields=fields,tables=tables)
    return view


class Models(ModelSession):
    agent_led = True
    verify_membership = True
    correct_structure_once = True

    def __init__(self, meter, run, complete, notify, tick, writer, verifier):
        if not writer.strip() or not verifier.strip() or writer.strip() == verifier.strip():
            raise SessionStop("编制和复核必须分别使用已配置的两个模型。")
        super().__init__(meter, run, on_tick=tick, retry_format_once=True)
        self.complete, self.notify = complete, notify
        self.models = (writer, verifier)

    async def _once(self, node, instruction, packet, review, maximum, think):
        if type(maximum) is not int or not 1 <= maximum <= 65536:
            raise SessionStop("无法核对本次输出限额。")
        if node.startswith(("independent_", "final_verdict_")) and not review:
            raise SessionStop("复核请求未交给独立模型。")
        model = self.models[int(review)]
        if node.startswith("independent_") and isinstance(packet,dict):
            reason=""
            if "source_evidence" in packet and "original_task" in packet:
                reason="已取得本步查证结果，交回原模型复核。"
            elif "source_observations" in packet:
                reason="已按复核意见核对原表字段，正在复核补查结果。"
            elif "forms" in packet and "unresolved" in packet:
                reason="正在核对原件中的题目和填写记录。"
            elif "format_feedback" in packet or "correction" in packet or "previous_error" in packet:
                reason="上一份复核答复未通过校验，正在核对修订内容。"
            if reason:
                self.on_tick(event="review_context",model=model,node=node,problem=reason)
        await self.notify(node, model)
        def encode(x):
            return json.dumps(x, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        # Never pass the parent conversation, attachments, MCP handles or credentials.
        # A closed verdict cannot carry a request to see evidence. Keep the
        # same local contract check for the final answer after investigation.
        open_reply = (node=="project_contract" and ('"evidence_request"' in instruction
                      or (isinstance(packet,dict) and {"unresolved","forms","prior_checks"}<=packet.keys())))
        fmt = {"type":"json_object"} if open_reply else chat_format(node)
        form = dict(model=model, stream=True, stream_options=dict(include_usage=True),
                    max_tokens=maximum, response_format=fmt,
                    messages=[dict(role="system", content=instruction + " 只输出单个 JSON 对象。"),
                              dict(role="user", content="JSON input:\n" + encode(packet))])
        body=encode(form).encode()
        try:
            seq = self.meter.reserve(self.run, node, model, body)
        except ReservationTooLarge:
            # The first form was never sent. Change only the wire layout of
            # repeated review fields. Re-reserve the exact body under the same cap.
            if node not in ("independent_basis","independent_allocation") or not review:
                raise
            view=compact_review(packet)
            if view==packet:
                raise
            legend=(" 若 examples 为对象，各列及 metrics 各指标按相同下标对应同一条样本，以 key 和 source 核对。"
                    "value_samples 若有 fields，tables 中每个字段的数组依 fields 顺序解释。样本不能代表全部。")
            system,user=form["messages"]
            smaller=dict(form,messages=[dict(system,content=system["content"]+legend),
                                        dict(user,content="JSON input:\n"+encode(view))])
            actual=encode(smaller).encode()
            if len(actual)>=len(body):
                raise
            seq=self.meter.reserve(self.run,node,model,actual)
            form=smaller
        start = time.monotonic()
        response, usage, info, failure = {}, None, "", ""
        try:
            answer = await self.complete(form)
            response = await envelope(answer)
            info = str(response.get("id") or "")[:120]
            if response.get("error") and not response.get("usage"):
                raise SessionStop(error_tag(response["error"]))
            usage = token_receipt(response.get("usage"))
        except SessionStop as exc:
            failure = str(exc)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            failure = type(exc).__name__ + (" " + error_tag(None, status) if status else "")
        finally:
            try:
                used = self.meter.finish(seq, usage, failure or info, time.monotonic() - start)
            except SessionStop as exc:
                self.on_tick(node=node, event="unknown", model=model, seq=seq)
                if failure:
                    raise SessionStop(f"第 {seq} 次 {model} 请求（{node}）未通过。{failure}。{exc}") from None
                raise
        self.on_tick(node=node, event="done", model=model, used=used, seq=seq)
        try:
            return verify_result(response, model)
        except SessionStop as exc:
            # The usage has already been reconciled. No raw reply or request in the journal.
            self.on_tick(node=node, event="response_rejected", model=model, seq=seq)
            raise SessionStop(f"账本第 {seq} 次 {model} 请求（{node}）已记录用量。{exc}") from None


class ToolsClient:
    """Only the user's chosen native MCP connection. No lookups by arbitrary tool name."""
    names = {"bonus_import", "bonus_inspect", "bonus_calculate", "bonus_allocate", "bonus_check_claims",
             "bonus_read", "bonus_capabilities", "bonus_export", "bonus_trace", "amount_reconcile", "bonus_simulate"}

    def __init__(self, tools, connector):
        self.methods = {}
        for name in self.names:
            tool = (tools or {}).get(connector + "_" + name) or {}
            if tool.get("type") == "mcp" and callable(tool.get("callable")):
                self.methods[name] = tool["callable"]
        if set(self.methods) != self.names:
            raise TransportError("本对话没有完整的奖金 MCP，请在“更多 → 工具”选中奖金核算后重试。")

    async def call(self, name, /, **params):
        if name not in self.methods:
            raise TransportError("未授权的工具。")
        try:
            data = await self.methods[name](**params)
            if isinstance(data, list) and len(data) == 1 and data[0].get("type") == "text":
                data = data[0]["text"]
            if isinstance(data, str):
                data = strict_object(data)
            if not isinstance(data, dict) or "isError" in data or data.get("reviewed") is True:
                raise ValueError()
            if name == "bonus_export" and data.get("result_id") != params["result_id"]:
                raise ValueError()
            return data
        except Exception as exc:
            raise TransportError(f"{name} 调用或回执校验失败（{type(exc).__name__}），没有改用其他数据。") from None


def unpack(data: bytes, folder: Path):
    """Read only explicit flat files. Never extract paths supplied by the user."""
    if len(data) > 64 * 1024**2:
        raise NeedEvidence("附件超过 64 MiB。")
    with ZipFile(BytesIO(data)) as z:
        files = z.infolist()
        if (not 2 <= len(files) <= 101 or sum(i.file_size for i in files) > 96 * 1024**2
                or len(set(i.filename.casefold() for i in files)) != len(files)):
            raise NeedEvidence("输入包内容重复或超出大小限制。")
        for item in files:
            if (re.search(r'[/\\:\x00-\x1f]', item.filename) or item.filename.startswith(".")
                    or item.filename != item.filename.strip() or item.file_size < 1 or item.flag_bits & 1):
                raise NeedEvidence("请只提交无目录、无重复文件名的原件和 input.json。")
        spec = strict_object(z.read("input.json").decode("utf-8-sig"))
        hashes = spec.pop("sha256")
        if (not isinstance(hashes, dict) or sorted(spec["files"]) != sorted(hashes)
                or sorted(z.namelist()) != sorted(["input.json", *hashes])):
            raise NeedEvidence("原件列表和清单不一致。")
        for name in hashes:
            path = Path(name)
            if (path.name != name or path.suffix.lower() not in {".md", ".txt", ".docx", ".pptx", ".xlsx", ".csv"}
                    or path.stem.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL"}
                    or re.match(r"^(COM|LPT)[0-9]\.", name, re.I)):
                raise NeedEvidence("请仅上传原始制度和数据文件。")
        folder.mkdir(mode=0o700)
        for name, expected in hashes.items():
            raw = z.read(name)
            if hashlib.sha256(raw).hexdigest() != expected:
                raise NeedEvidence(f"《{name}》和登记指纹不同，请核实原件。")
            if name.lower().endswith((".xlsx", ".pptx", ".docx")):
                with ZipFile(BytesIO(raw)) as doc:
                    if sum(x.file_size for x in doc.infolist()) > 256 * 1024**2:
                        raise NeedEvidence("Office 文件解压后过大。")
            (folder / name).write_bytes(raw)
        target = folder / "input.json"
        target.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf8")
        manifest(target)
        return hashlib.sha256(data).hexdigest()


async def attachment(item, user):
    from open_webui.models.files import Files
    from open_webui.storage.provider import Storage
    key = item.get("id") or (item.get("file") or {}).get("id")
    if not key or item.get("machine_id") or item.get("type") == "filesystem":
        raise NeedEvidence("请选择本人在这条消息上传的文件。")
    record = await Files.get_file_by_id(key)
    if not record or record.user_id != user.id or record.id != key or not record.filename:
        raise NeedEvidence("无法确认本条消息附件的归属，请使用本人上传的原件。")
    if not record.filename.lower().endswith(".zip"):
        from .webui_intake import safe_name
        safe_name(record.filename)
    path = Path(await asyncio.to_thread(Storage.get_file, record.path))
    with path.open("rb") as fp:
        return record.filename, fp.read(64 * 1024**2 + 1)


def attachment_origin(request, configured=""):
    """Use the WebUI deployment's browser origin, never an MCP URL or a request header."""
    config = getattr(getattr(getattr(request, "app", None), "state", None), "config", None)
    raw = configured or getattr(config, "WEBUI_URL", "")
    try:
        origin = public_origin(raw) if isinstance(raw, str) else ""
    except ValueError:
        origin = ""
    if not origin:
        raise NeedEvidence("请配置 Open WebUI 的完整访问地址（含 http 或 https 及端口），再导出附件。")
    return origin


async def deliver(request, user, data, expected, filename, *, webui_url=""):
    """Publish an owner-authenticated attachment on the WebUI that stored it."""
    from open_webui.routers.files import upload_file_handler
    from open_webui.models.files import Files
    from open_webui.storage.provider import Storage
    from starlette.datastructures import Headers, UploadFile
    origin = attachment_origin(request, webui_url)
    if hashlib.sha256(data).hexdigest() != expected:
        raise NeedEvidence("下载文件和独立审核的版本不同。")
    preview = re.fullmatch(r"source-[a-f0-9]{16}\.(png|jpg)", filename)
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if preview:
        mime = "image/png" if preview[1] == "png" else "image/jpeg"
    elif not filename.endswith(".xlsx"):
        raise NeedEvidence("不支持该附件格式。")
    upload = UploadFile(BytesIO(data), filename=filename, size=len(data), headers=Headers({"content-type": mime}))
    obj = await upload_file_handler(request=request, file=upload, metadata={}, process=False,
                                    process_in_background=False, user=user, background_tasks=None, db=None)
    key = obj.get("id") if isinstance(obj, dict) else obj.id
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,120}", key):
        raise NeedEvidence("未取得附件的文件编号。")
    saved = await Files.get_file_by_id(key)
    if not saved or saved.id != key or saved.user_id != user.id:
        raise NeedEvidence("无法确认导出文件的归属。")
    path = Path(await asyncio.to_thread(Storage.get_file, saved.path))
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise NeedEvidence("站点保存的附件和发送前的内容不一致。")
    if preview:
        url = f"{origin}/api/v1/files/{key}/content"
        return f"![原件图片]({url})\n\n[打开原图]({url})"
    return f"[下载 {filename}]({origin}/api/v1/files/{key}/content?attachment=true)"
